"""Parallel 4-pair In-Sample V7.1 baseline benchmark and stream cache builder (Stage 2B-1).

Strict research discipline (``docs/V71_RULEBOOK.md``):
- Runs strictly inside the In-Sample window (``end_date < 2025-12-13`` UTC); sealed OOS is forbidden.
- Caches single-mode IS ``DecisionStream`` files under ``data/backtest/`` for Stage 2B-2 reuse.
- Evaluates Swing and Scalp independently at ``$7/lot`` (primary real-cost truth) and ``$0/lot`` (reference).
- Derives ``USD_JPY`` USD ``tick_value`` strictly from In-Sample ``USD_JPY`` median Bid close.
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, timedelta
import math
from pathlib import Path
import statistics
import sys
import time

from core.types import Mode, SymbolSpec
from execution.oanda_download import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_DATA_DIR,
    M1BidAskBar,
    load_date_range,
    validate_pair,
)
from tools.backtest import (
    DEFAULT_BACKTEST_DIR,
    DEFAULT_INITIAL_EQUITY,
    DEFAULT_OOS_START,
    BacktestResult,
    ExitOverrideConfig,
    TradeRecord,
    build_decision_stream,
    compute_config_hash,
    default_symbol_spec,
    load_decision_stream,
    resolve_worker_count,
    save_decision_stream,
    simulate_stream,
    validate_oos_guard,
)
from tools.replay import infer_date_range, load_config

DEFAULT_PAIRS: tuple[str, ...] = ("EUR_USD", "GBP_USD", "USD_JPY", "AUD_USD")
BENCH_MODES: tuple[Mode, ...] = ("swing", "scalp")
COMMISSIONS_PER_LOT: tuple[float, ...] = (7.0, 0.0)
DEFAULT_IS_START = date(2024, 12, 13)
DEFAULT_IS_END = DEFAULT_OOS_START - timedelta(days=1)
DEFAULT_CACHE_DIR = DEFAULT_BACKTEST_DIR

SESSION_BUCKETS: tuple[str, ...] = (
    "Asia (00-07)",
    "London (07-12)",
    "Overlap (12-16)",
    "NY/Late (16-24)",
)
LIMIT_CANCEL_KEYS: tuple[str, ...] = (
    "LIMIT_T1_RUNAWAY",
    "LIMIT_TTL_EXPIRED",
    "LIMIT_VA_UNFROZEN",
)
SETUP_KINDS: tuple[str, ...] = ("rejection", "acceptance")

# Promotion gate thresholds from docs/V71_RULEBOOK.md (Law 6 — IS half)
GATE_MIN_PF = 1.20
GATE_MIN_POS_PAIRS = 3
GATE_MAX_DD_PCT = 10.0
GATE_MIN_BASKET_TRADES = 100


@dataclass(frozen=True, slots=True)
class _PairModeTask:
    pair: str
    mode: Mode
    data_dir: Path
    config_path: Path
    cache_path: Path
    start_date: date
    end_date: date
    initial_equity: float
    commissions: tuple[float, ...]
    force_rebuild: bool


@dataclass(frozen=True, slots=True)
class PairModeOutcome:
    """Result and cache telemetry for one ``(pair, mode)`` IS baseline run."""

    pair: str
    mode: Mode
    cache_path: Path
    cache_hit: bool
    rebuild_reason: str | None
    tick_size: float
    pip_size: float
    tick_value: float
    m1_count: int
    step_count: int
    elapsed_seconds: float
    results_by_commission: tuple[tuple[float, BacktestResult], ...]

    def result_for(self, commission_per_lot: float) -> BacktestResult:
        """Return the ``BacktestResult`` matching ``commission_per_lot``."""
        for comm, res in self.results_by_commission:
            if math.isclose(comm, commission_per_lot, abs_tol=1e-9):
                return res
        raise KeyError(f"Commission {commission_per_lot} not found for {self.pair}/{self.mode}")


@dataclass(frozen=True, slots=True)
class SummaryStats:
    """Uniform metrics row for pair, basket, setup, and session tables."""

    label: str
    trades: int
    win_rate: float
    profit_factor: float
    net_pnl: float
    return_pct: float
    max_drawdown_pct: float
    max_consec_losses: int
    mean_r: float
    avg_sl_pips: float


@dataclass(frozen=True, slots=True)
class BaselineReport:
    """Complete Stage 2B-1 4-pair In-Sample baseline report."""

    pairs: tuple[str, ...]
    modes: tuple[Mode, ...]
    start_date: date
    end_date: date
    config_hash: str
    initial_equity: float
    workers_used: int
    total_elapsed_seconds: float
    outcomes: tuple[PairModeOutcome, ...]


def stream_cache_path(
    cache_dir: Path,
    pair: str,
    mode: Mode,
    *,
    start_date: date = DEFAULT_IS_START,
    end_date: date = DEFAULT_IS_END,
) -> Path:
    """Return deterministic IS stream cache path under ``data/backtest/``."""
    clean_pair = validate_pair(pair)
    if start_date == DEFAULT_IS_START and end_date == DEFAULT_IS_END:
        return Path(cache_dir) / f"v71_is_{clean_pair}_{mode}.jsonl.gz"
    return (
        Path(cache_dir)
        / f"v71_is_{clean_pair}_{mode}_{start_date.isoformat()}_{end_date.isoformat()}.jsonl.gz"
    )


def resolve_pair_symbol_spec(pair: str, is_bars: Sequence[M1BidAskBar]) -> SymbolSpec:
    """Return exact USD ``SymbolSpec`` using In-Sample median Bid for JPY quote pairs.

    For standard FX lot size (100,000 base units):
    - ``EUR_USD``, ``GBP_USD``, ``AUD_USD`` (tick ``0.00001``): ``1 tick = $1.00/lot``.
    - ``USD_JPY`` (tick ``0.001``): ``1 tick = 100 JPY = 100.0 / USDJPY`` USD/lot.
    """
    base = default_symbol_spec(pair)
    if base.pair.endswith("_JPY"):
        if not is_bars:
            raise ValueError(f"Cannot derive USD tick_value for {base.pair} with empty IS bars")
        median_bid = float(statistics.median(b.bid_c for b in is_bars))
        if not (math.isfinite(median_bid) and median_bid > 0.0):
            raise ValueError(f"Invalid median IS bid for {base.pair}: {median_bid!r}")
        tick_value = 100.0 / median_bid
    else:
        tick_value = base.tick_value

    return SymbolSpec(
        pair=base.pair,
        tick_size=base.tick_size,
        tick_value=tick_value,
        pip_size=base.pip_size,
        volume_min=base.volume_min,
        volume_step=base.volume_step,
        volume_max=base.volume_max,
    )


def session_bucket_for_hour(utc_hour: int) -> str:
    """Map UTC signal hour (0-23) to Stage 2B-1 session buckets."""
    if 0 <= utc_hour < 7:
        return "Asia (00-07)"
    if 7 <= utc_hour < 12:
        return "London (07-12)"
    if 12 <= utc_hour < 16:
        return "Overlap (12-16)"
    return "NY/Late (16-24)"


def compute_max_consecutive_losses(trades: Sequence[TradeRecord]) -> int:
    """Return longest chronological losing streak (``net_pnl <= 0.0``)."""
    ordered = sorted(trades, key=lambda t: (t.exit_time_utc, t.pair, t.idea_id))
    streak = 0
    max_streak = 0
    for tr in ordered:
        if tr.net_pnl <= 0.0:
            streak += 1
            if streak > max_streak:
                max_streak = streak
        else:
            streak = 0
    return max_streak


def compute_realized_drawdown_pct(
    trades: Sequence[TradeRecord],
    initial_equity: float,
) -> float:
    """Return closed-trade realized equity peak-to-trough max drawdown percentage."""
    if initial_equity <= 0.0 or not trades:
        return 0.0
    ordered = sorted(trades, key=lambda t: (t.exit_time_utc, t.pair, t.idea_id))
    equity = float(initial_equity)
    peak = equity
    max_dd = 0.0
    for tr in ordered:
        equity += tr.net_pnl
        if equity > peak:
            peak = equity
        elif peak > 0.0:
            dd = ((peak - equity) / peak) * 100.0
            if dd > max_dd:
                max_dd = dd
    return max_dd


def _summarize_trades(
    label: str,
    trades: Sequence[TradeRecord],
    *,
    pip_sizes: dict[str, float],
    initial_equity: float,
    net_pnl_override: float | None = None,
    max_dd_override: float | None = None,
) -> SummaryStats:
    count = len(trades)
    if count == 0:
        net_val = 0.0 if net_pnl_override is None else net_pnl_override
        ret_val = (net_val / initial_equity * 100.0) if initial_equity > 0.0 else 0.0
        return SummaryStats(
            label=label,
            trades=0,
            win_rate=0.0,
            profit_factor=0.0,
            net_pnl=net_val,
            return_pct=ret_val,
            max_drawdown_pct=0.0 if max_dd_override is None else max_dd_override,
            max_consec_losses=0,
            mean_r=0.0,
            avg_sl_pips=0.0,
        )

    wins = sum(1 for t in trades if t.net_pnl > 0.0)
    gross_win = sum(t.net_pnl for t in trades if t.net_pnl > 0.0)
    gross_loss = abs(sum(t.net_pnl for t in trades if t.net_pnl <= 0.0))
    if gross_loss > 0.0:
        pf = gross_win / gross_loss
    elif gross_win > 0.0:
        pf = math.inf
    else:
        pf = 0.0

    net_pnl = sum(t.net_pnl for t in trades) if net_pnl_override is None else net_pnl_override
    ret_pct = (net_pnl / initial_equity * 100.0) if initial_equity > 0.0 else 0.0
    mean_r = sum(t.net_r for t in trades) / count
    avg_sl_pips = statistics.mean(abs(t.entry - t.stop) / pip_sizes[t.pair] for t in trades)
    max_dd = (
        compute_realized_drawdown_pct(trades, initial_equity)
        if max_dd_override is None
        else max_dd_override
    )
    return SummaryStats(
        label=label,
        trades=count,
        win_rate=wins / count,
        profit_factor=pf,
        net_pnl=net_pnl,
        return_pct=ret_pct,
        max_drawdown_pct=max_dd,
        max_consec_losses=compute_max_consecutive_losses(trades),
        mean_r=mean_r,
        avg_sl_pips=avg_sl_pips,
    )


def _run_pair_mode_task(task: _PairModeTask) -> PairModeOutcome:
    """Top-level picklable worker: load/build one IS stream and run baseline simulations."""
    validate_oos_guard(task.end_date, allow_oos=False)
    t0 = time.perf_counter()
    cfg = load_config(task.config_path)
    m1_bars, _ = load_date_range(task.data_dir, task.pair, task.start_date, task.end_date)
    spec = resolve_pair_symbol_spec(task.pair, m1_bars)

    cache_hit = False
    rebuild_reason: str | None = None
    stream = None

    if not task.force_rebuild and task.cache_path.exists():
        try:
            stream = load_decision_stream(
                task.cache_path,
                expected_config=cfg,
                expected_pair=task.pair,
                expected_modes=(task.mode,),
                expected_start_date=task.start_date,
                expected_end_date=task.end_date,
                expected_tick_size=spec.tick_size,
                expected_pip_size=spec.pip_size,
                expected_m1_count=len(m1_bars),
            )
            cache_hit = True
        except ValueError as exc:
            rebuild_reason = str(exc)

    if stream is None:
        stream = build_decision_stream(
            m1_bars,
            task.pair,
            (task.mode,),
            cfg,
            start_date=task.start_date,
            end_date=task.end_date,
            tick_size=spec.tick_size,
            pip_size=spec.pip_size,
            workers=1,
        )
        save_decision_stream(task.cache_path, stream)

    baseline_override = ExitOverrideConfig()
    results: list[tuple[float, BacktestResult]] = []
    for comm in task.commissions:
        res = simulate_stream(
            stream,
            m1_bars,
            cfg,
            symbol_spec=spec,
            initial_equity=task.initial_equity,
            commission_per_lot=comm,
            exit_override=baseline_override,
        )
        results.append((comm, res))

    elapsed = time.perf_counter() - t0
    return PairModeOutcome(
        pair=task.pair,
        mode=task.mode,
        cache_path=task.cache_path,
        cache_hit=cache_hit,
        rebuild_reason=rebuild_reason,
        tick_size=spec.tick_size,
        pip_size=spec.pip_size,
        tick_value=spec.tick_value,
        m1_count=len(m1_bars),
        step_count=len(stream.steps),
        elapsed_seconds=elapsed,
        results_by_commission=tuple(results),
    )


def run_baseline(
    *,
    config_path: Path = DEFAULT_CONFIG_PATH,
    data_dir: Path = DEFAULT_DATA_DIR,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    pairs: Sequence[str] = DEFAULT_PAIRS,
    modes: Sequence[Mode] = BENCH_MODES,
    start_date: date = DEFAULT_IS_START,
    end_date: date = DEFAULT_IS_END,
    initial_equity: float = DEFAULT_INITIAL_EQUITY,
    workers: int = 0,
    force_rebuild: bool = False,
) -> BaselineReport:
    """Run the 4-pair In-Sample baseline benchmark strictly inside ``< 2025-12-13`` UTC."""
    validate_oos_guard(end_date, allow_oos=False)
    if start_date > end_date:
        raise ValueError(
            f"start_date ({start_date.isoformat()}) must be <= end_date ({end_date.isoformat()})"
        )

    eff_workers = resolve_worker_count(workers)
    cfg_path = Path(config_path)
    root_dir = Path(data_dir)
    out_cache_dir = Path(cache_dir)
    cfg = load_config(cfg_path)
    cfg_hash = compute_config_hash(cfg)
    clean_pairs = tuple(validate_pair(p) for p in pairs)
    clean_modes = tuple(modes)

    tasks: list[_PairModeTask] = []
    for pair in clean_pairs:
        inf_s, inf_e = infer_date_range(root_dir, pair)
        if start_date < inf_s or end_date > inf_e:
            raise ValueError(
                f"Requested window {start_date.isoformat()}..{end_date.isoformat()} "
                f"exceeds cached data for {pair} ({inf_s.isoformat()}..{inf_e.isoformat()})"
            )
        for mode in clean_modes:
            tasks.append(
                _PairModeTask(
                    pair=pair,
                    mode=mode,
                    data_dir=root_dir,
                    config_path=cfg_path,
                    cache_path=stream_cache_path(
                        out_cache_dir,
                        pair,
                        mode,
                        start_date=start_date,
                        end_date=end_date,
                    ),
                    start_date=start_date,
                    end_date=end_date,
                    initial_equity=initial_equity,
                    commissions=COMMISSIONS_PER_LOT,
                    force_rebuild=force_rebuild,
                )
            )

    t0 = time.perf_counter()
    if eff_workers > 1 and len(tasks) > 1:
        with ProcessPoolExecutor(max_workers=min(eff_workers, len(tasks))) as pool:
            outcomes = tuple(pool.map(_run_pair_mode_task, tasks))
    else:
        outcomes = tuple(_run_pair_mode_task(t) for t in tasks)
    total_elapsed = time.perf_counter() - t0

    return BaselineReport(
        pairs=clean_pairs,
        modes=clean_modes,
        start_date=start_date,
        end_date=end_date,
        config_hash=cfg_hash,
        initial_equity=initial_equity,
        workers_used=min(eff_workers, max(1, len(tasks))),
        total_elapsed_seconds=total_elapsed,
        outcomes=outcomes,
    )


def _fmt_pf(pf: float) -> str:
    return "inf" if math.isinf(pf) else f"{pf:.2f}"


def _format_mode_summary_table(
    rows: Sequence[SummaryStats],
) -> list[str]:
    lines = [
        "| Pair | Trades | Win Rate % | PF | Net Return % | Max DD % | Max Consec Losses | Avg R | Avg SL (pips) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in rows:
        label_fmt = f"**{row.label}**" if row.label.startswith("BASKET") else f"`{row.label}`"
        lines.append(
            f"| {label_fmt} | {row.trades} | {row.win_rate * 100:.2f}% | "
            f"{_fmt_pf(row.profit_factor)} | {row.return_pct:+.2f}% | "
            f"{row.max_drawdown_pct:.2f}% | {row.max_consec_losses} | "
            f"{row.mean_r:+.3f}R | {row.avg_sl_pips:.2f} |"
        )
    return lines


def _format_gate_verdict(
    mode: Mode,
    pair_rows: Sequence[SummaryStats],
    basket: SummaryStats,
) -> str:
    pos_pairs = sum(1 for r in pair_rows if r.net_pnl > 0.0)
    pf_ok = basket.profit_factor >= GATE_MIN_PF
    pairs_ok = pos_pairs >= GATE_MIN_POS_PAIRS
    dd_ok = basket.max_drawdown_pct <= GATE_MAX_DD_PCT
    trades_ok = basket.trades >= GATE_MIN_BASKET_TRADES
    passed = pf_ok and pairs_ok and dd_ok and trades_ok
    verdict = "PASS (IS)" if passed else "FAIL (IS)"
    return (
        f"> **IS Promotion Gate ({mode.capitalize()}, @ $7/lot):** **{verdict}** — "
        f"PF `{_fmt_pf(basket.profit_factor)}` (req `>= {GATE_MIN_PF:.2f}`), "
        f"Positive pairs `{pos_pairs}/{len(pair_rows)}` (req `>= {GATE_MIN_POS_PAIRS}`), "
        f"Basket DD `{basket.max_drawdown_pct:.2f}%` (req `<= {GATE_MAX_DD_PCT:.1f}%`), "
        f"Trades `{basket.trades}` (req `>= {GATE_MIN_BASKET_TRADES}`). "
        f"*(OOS sealed >= {DEFAULT_OOS_START.isoformat()} not evaluated in Stage 2B-1.)*"
    )


def format_markdown_report(report: BaselineReport) -> str:
    """Render complete Stage 2B-1 Baseline Markdown tables."""
    pip_sizes: dict[str, float] = {}
    spec_notes: list[str] = []
    seen_pairs: set[str] = set()
    for out in report.outcomes:
        pip_sizes[out.pair] = out.pip_size
        if out.pair not in seen_pairs:
            seen_pairs.add(out.pair)
            spec_notes.append(
                f"`{out.pair}` (tick={out.tick_size}, pip={out.pip_size}, "
                f"tick_value=${out.tick_value:.6f}, m1={out.m1_count:,})"
            )

    cache_hits = sum(1 for o in report.outcomes if o.cache_hit)
    lines: list[str] = [
        "# ADAM V7.1 — 4-Pair In-Sample Baseline (`V7_BASELINE`, Stage 2B-1)",
        "",
        f"- **In-Sample Window (UTC):** `{report.start_date.isoformat()}` .. `{report.end_date.isoformat()}` "
        f"(OOS sealed `>= {DEFAULT_OOS_START.isoformat()}` untouched)",
        f"- **Config Hash:** `{report.config_hash}`",
        f"- **Starting Equity:** `${report.initial_equity:,.2f}` per pair (`${report.initial_equity * len(report.pairs):,.2f}` 4-pair basket)",
        f"- **Workers Used:** `{report.workers_used}` | **Total Wall Time:** `{report.total_elapsed_seconds:.2f}s` | "
        f"**Cache Hits:** `{cache_hits}/{len(report.outcomes)}`",
        f"- **Symbol Specs (USD/lot, USD_JPY derived from IS median Bid):** {'; '.join(spec_notes)}",
        "",
        "> *Note:* Per-pair `Max DD %` uses intrabar mark-to-market equity drawdown from `tools.backtest.simulate_stream`. "
        "Combined `BASKET (4-PAIR)` `Max DD %` and `Max Consec Losses` are computed chronologically on closed trades across the combined starting equity.",
        "",
    ]

    for mode in report.modes:
        mode_outcomes = [o for o in report.outcomes if o.mode == mode]
        mode_outcomes.sort(key=lambda o: report.pairs.index(o.pair))

        for comm in COMMISSIONS_PER_LOT:
            is_primary = math.isclose(comm, 7.0, abs_tol=1e-9)
            tag = "Primary Real-Cost Truth" if is_primary else "Friction Diagnostic Reference Only"
            comm_lbl = f"${comm:.0f}/lot"
            lines.append(f"## {mode.capitalize()} — {comm_lbl} Commission ({tag})")
            lines.append("")

            pair_rows: list[SummaryStats] = []
            basket_trades: list[TradeRecord] = []
            basket_net_pnl = 0.0
            for out in mode_outcomes:
                res = out.result_for(comm)
                eq_delta = res.final_equity - res.initial_equity
                pair_rows.append(
                    _summarize_trades(
                        out.pair,
                        res.trades,
                        pip_sizes=pip_sizes,
                        initial_equity=res.initial_equity,
                        net_pnl_override=eq_delta,
                        max_dd_override=res.metrics.max_drawdown_pct,
                    )
                )
                basket_trades.extend(res.trades)
                basket_net_pnl += eq_delta

            basket_row = _summarize_trades(
                "BASKET (4-PAIR)",
                basket_trades,
                pip_sizes=pip_sizes,
                initial_equity=report.initial_equity * len(mode_outcomes),
                net_pnl_override=basket_net_pnl,
            )
            lines.extend(_format_mode_summary_table([*pair_rows, basket_row]))
            lines.append("")
            if is_primary:
                lines.append(_format_gate_verdict(mode, pair_rows, basket_row))
                lines.append("")

    # Setup breakdown & limit cancellation funnel at $7/lot
    lines.append("## Setup Breakdown & Execution Funnel (`$7/lot` Commission)")
    lines.append("")
    lines.append("| Mode | Setup | Trades | Win Rate % | PF | Net PnL ($) | Avg R | Avg SL (pips) |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|")
    for mode in report.modes:
        mode_outcomes = [o for o in report.outcomes if o.mode == mode]
        all_trades = [t for o in mode_outcomes for t in o.result_for(7.0).trades]
        for setup in SETUP_KINDS:
            s_trades = [t for t in all_trades if t.setup == setup]
            st = _summarize_trades(
                setup,
                s_trades,
                pip_sizes=pip_sizes,
                initial_equity=report.initial_equity * len(mode_outcomes),
            )
            lines.append(
                f"| `{mode}` | `{setup}` | {st.trades} | {st.win_rate * 100:.2f}% | "
                f"{_fmt_pf(st.profit_factor)} | ${st.net_pnl:+,.2f} | {st.mean_r:+.3f}R | {st.avg_sl_pips:.2f} |"
            )
    lines.append("")

    lines.append("### Limit Cancellations & Order Funnel (`$7/lot`)")
    lines.append("")
    lines.append(
        "| Mode | Pair | Ideas | Risk Rej | Placed | Filled | Cancelled | "
        "LIMIT_T1_RUNAWAY | LIMIT_TTL_EXPIRED | LIMIT_VA_UNFROZEN | Other Cancels |"
    )
    lines.append(
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"
    )
    for mode in report.modes:
        mode_outcomes = [o for o in report.outcomes if o.mode == mode]
        mode_outcomes.sort(key=lambda o: report.pairs.index(o.pair))
        totals = Counter[str]()
        fun_totals = [0, 0, 0, 0, 0]
        for out in mode_outcomes:
            res = out.result_for(7.0)
            m = res.metrics
            cancels = Counter(dict(res.cancel_reason_counts))
            t1_run = cancels.get("LIMIT_T1_RUNAWAY", 0)
            ttl_exp = cancels.get("LIMIT_TTL_EXPIRED", 0)
            va_unfr = cancels.get("LIMIT_VA_UNFROZEN", 0)
            other_c = sum(v for k, v in cancels.items() if k not in LIMIT_CANCEL_KEYS)
            totals.update(cancels)
            fun_totals[0] += m.ideas_generated
            fun_totals[1] += m.risk_rejected
            fun_totals[2] += m.orders_placed
            fun_totals[3] += m.orders_filled
            fun_totals[4] += m.limit_cancelled
            lines.append(
                f"| `{mode}` | `{out.pair}` | {m.ideas_generated} | {m.risk_rejected} | "
                f"{m.orders_placed} | {m.orders_filled} | {m.limit_cancelled} | "
                f"{t1_run} | {ttl_exp} | {va_unfr} | {other_c} |"
            )
        t_other = sum(v for k, v in totals.items() if k not in LIMIT_CANCEL_KEYS)
        lines.append(
            f"| `{mode}` | **TOTAL** | **{fun_totals[0]}** | **{fun_totals[1]}** | "
            f"**{fun_totals[2]}** | **{fun_totals[3]}** | **{fun_totals[4]}** | "
            f"**{totals.get('LIMIT_T1_RUNAWAY', 0)}** | **{totals.get('LIMIT_TTL_EXPIRED', 0)}** | "
            f"**{totals.get('LIMIT_VA_UNFROZEN', 0)}** | **{t_other}** |"
        )
    lines.append("")

    # Risk rejection breakdown
    lines.append("### Risk Reject Reasons (`$7/lot`)")
    lines.append("")
    lines.append("| Mode | Reason | Count |")
    lines.append("|---|---|---:|")
    for mode in report.modes:
        rej_counts = Counter[str]()
        for out in report.outcomes:
            if out.mode == mode:
                rej_counts.update(dict(out.result_for(7.0).reject_reason_counts))
        if not rej_counts:
            lines.append(f"| `{mode}` | `(none)` | 0 |")
        else:
            for reason, cnt in rej_counts.most_common():
                lines.append(f"| `{mode}` | `{reason}` | {cnt} |")
    lines.append("")

    # UTC Session breakdown at $7/lot
    lines.append("## UTC Session Breakdown & Avg SL Distance (`$7/lot` Commission)")
    lines.append("")
    for mode in report.modes:
        mode_outcomes = [o for o in report.outcomes if o.mode == mode]
        all_trades = [t for o in mode_outcomes for t in o.result_for(7.0).trades]
        lines.append(f"### {mode.capitalize()} Sessions")
        lines.append("")
        lines.append("| Session (UTC) | Trades | Win Rate % | PF | Net PnL ($) | Avg R | Avg SL (pips) |")
        lines.append("|---|---:|---:|---:|---:|---:|---:|")
        for bucket in SESSION_BUCKETS:
            b_trades = [
                t
                for t in all_trades
                if session_bucket_for_hour(t.signal_bar_utc.astimezone(UTC).hour) == bucket
            ]
            st = _summarize_trades(
                bucket,
                b_trades,
                pip_sizes=pip_sizes,
                initial_equity=report.initial_equity * len(mode_outcomes),
            )
            lines.append(
                f"| `{bucket}` | {st.trades} | {st.win_rate * 100:.2f}% | "
                f"{_fmt_pf(st.profit_factor)} | ${st.net_pnl:+,.2f} | {st.mean_r:+.3f}R | {st.avg_sl_pips:.2f} |"
            )
        lines.append("")

    # Cached stream index for Stage 2B-2
    lines.append("## Cached IS Decision Streams (for Stage 2B-2 Reuse)")
    lines.append("")
    for out in report.outcomes:
        status = "HIT" if out.cache_hit else ("REBUILT" if out.rebuild_reason else "BUILT")
        lines.append(
            f"- `{out.cache_path.as_posix()}` — `{status}` "
            f"(steps={out.step_count:,}, elapsed={out.elapsed_seconds:.1f}s)"
        )
    lines.append("")

    return "\n".join(lines)


def _parse_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid YYYY-MM-DD date: {raw!r}") from exc


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run Stage 2B-1 4-pair In-Sample V7.1 baseline benchmark (OOS strictly sealed)."
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    parser.add_argument("--pair", action="append", default=None)
    parser.add_argument("--start", type=_parse_date, default=DEFAULT_IS_START)
    parser.add_argument("--end", type=_parse_date, default=DEFAULT_IS_END)
    parser.add_argument("--initial-equity", type=float, default=DEFAULT_INITIAL_EQUITY)
    parser.add_argument(
        "--workers",
        type=int,
        default=0,
        help="Worker processes (0 = auto CPU-1 capped at 61, 1 = sequential).",
    )
    parser.add_argument(
        "--force-rebuild",
        action="store_true",
        help="Rebuild cached IS decision streams even if metadata matches.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``python -m tools.bench_v71_baseline``."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.workers < 0:
        parser.error("--workers must be >= 0")

    try:
        pairs = DEFAULT_PAIRS if not args.pair else tuple(validate_pair(p) for p in args.pair)
        report = run_baseline(
            config_path=args.config,
            data_dir=args.data_dir,
            cache_dir=args.cache_dir,
            pairs=pairs,
            start_date=args.start,
            end_date=args.end,
            initial_equity=args.initial_equity,
            workers=args.workers,
            force_rebuild=args.force_rebuild,
        )
        print(format_markdown_report(report))
        return 0
    except (FileNotFoundError, OSError, TypeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
