"""Stage 2B-2c fast candidate freeze on already-cached IS streams (Swing & H1->M15 Scalp).

Strict research discipline (``docs/V71_RULEBOOK.md``):
- Reuses already-cached IS streams under ``data/backtest/`` (ZERO stream rebuilds).
- Enforces the OOS seal strictly (``end_date < 2025-12-13`` UTC); never touches ``>= 2025-12-13``.
- Zero parameter grid search or SL-bucket cherry-picking (Law 5).
- Judges strictly at ``$7/lot`` commission (``$0/lot`` printed as reference).
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import copy
from dataclasses import dataclass
from datetime import UTC, date
import math
from pathlib import Path
import statistics
import sys
import time
from typing import Any

from core.types import Decision, Mode, OrderPlan, Reject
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
    EPS,
    BacktestResult,
    DecisionStep,
    DecisionStream,
    ExitOverrideConfig,
    TradeRecord,
    _ensure_ascending_m1,
    load_decision_stream,
    simulate_stream,
    validate_oos_guard,
)
from tools.bench_v71_baseline import (
    DEFAULT_IS_END,
    DEFAULT_IS_START,
    DEFAULT_PAIRS,
    GATE_MAX_DD_PCT,
    GATE_MIN_BASKET_TRADES,
    GATE_MIN_PF,
    GATE_MIN_POS_PAIRS,
    compute_max_consecutive_losses,
    compute_realized_drawdown_pct,
    resolve_pair_symbol_spec,
    stream_cache_path,
)
from tools.bench_v71_signal_lab import (
    DEFAULT_MAX_SPREAD_RATIO,
    SWING_POC_WINDOW_BRACKETS,
    HtfTrendCache,
    SessionMode,
    TrendLabel,
    build_p1_config,
    precompute_htf_trend_cache,
    session_allows_mode,
    trend_at_bar_close,
)
from tools.replay import load_config

QUARTER_LABELS: tuple[str, ...] = (
    "2024-12..2025-03",
    "2025-03..2025-06",
    "2025-06..2025-09",
    "2025-09..2025-12",
)
AUTO_BE_BUFFER_PIPS = 0.2


@dataclass(frozen=True, slots=True)
class FreezeCandidateSpec:
    """Declarative specification for one frozen Stage 2B-2c candidate."""

    name: str
    mode: Mode
    session_mode: SessionMode
    max_spread_pips: float
    max_spread_ratio: float | None = None
    include_passive_accept: bool = False
    block_counter_trend: bool = False
    move_t2_be_on_t1_fill: bool = False


@dataclass(frozen=True, slots=True)
class PairStabilityRow:
    """Per-pair breakdown for a winning candidate at ``$7/lot``."""

    pair: str
    trades: int
    win_rate: float
    pf_7: float
    net_pnl_7: float
    avg_r_7: float
    avg_sl_pips: float


@dataclass(frozen=True, slots=True)
class QuarterStabilityRow:
    """Quarter-by-quarter IS stability row at ``$7/lot``."""

    quarter: str
    trades: int
    win_rate: float
    pf_7: float
    net_pnl_7: float
    avg_r_7: float


@dataclass(frozen=True, slots=True)
class FreezeCandidateResult:
    """Complete 4-pair result for one frozen candidate."""

    name: str
    mode: Mode
    trades: int
    win_rate: float
    pf_7: float
    pf_0: float
    net_pnl_7: float
    return_pct_7: float
    max_dd_pct_7: float
    max_consec_7: int
    avg_r_7: float
    pos_pairs_7: int
    pair_rows: tuple[PairStabilityRow, ...]
    quarter_rows: tuple[QuarterStabilityRow, ...]
    auto_be_base: str | None = None


@dataclass(frozen=True, slots=True)
class CandidateFreezeReport:
    """Full Stage 2B-2c report."""

    pairs: tuple[str, ...]
    start_date: date
    end_date: date
    initial_equity: float
    elapsed_seconds: float
    swing_results: tuple[FreezeCandidateResult, ...]
    scalp_results: tuple[FreezeCandidateResult, ...]
    top_swing: FreezeCandidateResult
    top_scalp: FreezeCandidateResult


def quarter_bucket_for_date(d: date) -> str:
    """Partition IS dates ``2024-12-13..2025-12-12`` into 4 quarterly buckets."""
    if d < date(2025, 3, 13):
        return "2024-12..2025-03"
    if d < date(2025, 6, 13):
        return "2025-03..2025-06"
    if d < date(2025, 9, 13):
        return "2025-06..2025-09"
    return "2025-09..2025-12"


def apply_freeze_filter(
    stream: DecisionStream,
    base_cfg: Mapping[str, Any],
    spec: FreezeCandidateSpec,
    *,
    trend_cache: HtfTrendCache | None = None,
    trend_override: Mapping[Any, TrendLabel] | None = None,
) -> tuple[DecisionStream, dict[str, Any]]:
    """Filter a cached stream strictly per ``FreezeCandidateSpec`` (zero MOC conversion)."""
    eff_cfg = copy.deepcopy(dict(base_cfg))
    eff_cfg["risk"]["max_spread_pips"] = float(spec.max_spread_pips)

    def _get_trend(ts: Any) -> TrendLabel:
        if trend_override is not None:
            return trend_override.get(ts, "NEUTRAL")
        assert trend_cache is not None
        return trend_at_bar_close(trend_cache, ts)

    new_steps: list[DecisionStep] = []
    for step in stream.steps:
        if not isinstance(step.decision, OrderPlan):
            new_steps.append(step)
            continue

        plan = step.decision
        reason: str | None = None

        if plan.setup == "acceptance" and not spec.include_passive_accept:
            reason = "ACCEPT_DROPPED"
        elif not session_allows_mode(spec.session_mode, step.bar_close_utc):
            reason = "SESSION_GATE"
        else:
            sl_dist = abs(plan.entry - plan.stop)
            if step.spread > spec.max_spread_pips * stream.pip_size + EPS:
                reason = "SPREAD_TOO_WIDE"
            elif (
                spec.max_spread_ratio is not None
                and sl_dist > EPS
                and (step.spread / sl_dist) > spec.max_spread_ratio + EPS
            ):
                reason = "COST_RATIO"
            elif spec.block_counter_trend:
                tr = _get_trend(step.bar_close_utc)
                if (plan.side == "long" and tr == "DOWN") or (
                    plan.side == "short" and tr == "UP"
                ):
                    reason = "COUNTER_TREND"

        if reason is not None:
            dec: Decision = Reject(
                pair=stream.pair,
                mode=step.mode,
                bar_close_utc=step.bar_close_utc,
                reason=reason,
            )
            new_steps.append(DecisionStep(step.mode, step.bar_close_utc, step.spread, step.is_frozen, dec))
        else:
            new_steps.append(step)

    filtered = DecisionStream(
        config_hash=stream.config_hash,
        pair=stream.pair,
        modes=stream.modes,
        start_date=stream.start_date,
        end_date=stream.end_date,
        tick_size=stream.tick_size,
        pip_size=stream.pip_size,
        m1_count=stream.m1_count,
        steps=tuple(new_steps),
    )
    return (filtered, eff_cfg)


def _pf(trades: Sequence[TradeRecord]) -> float:
    gw = sum(t.net_pnl for t in trades if t.net_pnl > 0.0)
    gl = abs(sum(t.net_pnl for t in trades if t.net_pnl <= 0.0))
    if gl > 0.0:
        return gw / gl
    return math.inf if gw > 0.0 else 0.0


def _score_key(res: FreezeCandidateResult) -> tuple[float, float, float]:
    pf_val = 1e9 if math.isinf(res.pf_7) else res.pf_7
    return (pf_val if res.trades > 0 else -1.0, res.return_pct_7, -res.max_dd_pct_7)


def select_best_candidate(
    candidates: Sequence[FreezeCandidateResult],
) -> FreezeCandidateResult:
    """Select top candidate by ``$7/lot`` PF, then return %, then lower max DD %."""
    if not candidates:
        raise ValueError("Cannot select best candidate from empty sequence")
    return max(candidates, key=_score_key)


def _evaluate_candidate(
    spec: FreezeCandidateSpec,
    *,
    pairs: Sequence[str],
    streams: Mapping[str, DecisionStream],
    m1_by_pair: Mapping[str, tuple[M1BidAskBar, ...]],
    sym_specs: Mapping[str, Any],
    base_cfg: Mapping[str, Any],
    trend_caches: Mapping[str, HtfTrendCache],
    initial_equity: float,
    auto_be_base: str | None = None,
) -> FreezeCandidateResult:
    exit_override = (
        ExitOverrideConfig(move_t2_be_on_t1_fill=True, be_buffer_pips=AUTO_BE_BUFFER_PIPS)
        if spec.move_t2_be_on_t1_fill
        else ExitOverrideConfig()
    )
    trades7: list[TradeRecord] = []
    trades0: list[TradeRecord] = []
    pair_rows: list[PairStabilityRow] = []
    net7 = 0.0
    pos_pairs = 0

    for pair in pairs:
        f_stream, eff_cfg = apply_freeze_filter(
            streams[pair], base_cfg, spec, trend_cache=trend_caches[pair]
        )
        r7: BacktestResult = simulate_stream(
            f_stream, m1_by_pair[pair], eff_cfg,
            symbol_spec=sym_specs[pair], initial_equity=initial_equity,
            commission_per_lot=7.0, exit_override=exit_override,
        )
        r0: BacktestResult = simulate_stream(
            f_stream, m1_by_pair[pair], eff_cfg,
            symbol_spec=sym_specs[pair], initial_equity=initial_equity,
            commission_per_lot=0.0, exit_override=exit_override,
        )
        eq_delta = r7.final_equity - r7.initial_equity
        net7 += eq_delta
        if eq_delta > 0.0:
            pos_pairs += 1
        trades7.extend(r7.trades)
        trades0.extend(r0.trades)
        pip_size = sym_specs[pair].pip_size
        n_p = len(r7.trades)
        pair_rows.append(
            PairStabilityRow(
                pair=pair,
                trades=n_p,
                win_rate=(sum(1 for t in r7.trades if t.net_pnl > 0.0) / n_p) if n_p > 0 else 0.0,
                pf_7=_pf(r7.trades),
                net_pnl_7=eq_delta,
                avg_r_7=(sum(t.net_r for t in r7.trades) / n_p) if n_p > 0 else 0.0,
                avg_sl_pips=statistics.mean(abs(t.entry - t.stop) / pip_size for t in r7.trades) if n_p > 0 else 0.0,
            )
        )

    quarter_rows: list[QuarterStabilityRow] = []
    for ql in QUARTER_LABELS:
        qt = [t for t in trades7 if quarter_bucket_for_date(t.signal_bar_utc.astimezone(UTC).date()) == ql]
        nq = len(qt)
        quarter_rows.append(
            QuarterStabilityRow(
                quarter=ql,
                trades=nq,
                win_rate=(sum(1 for t in qt if t.net_pnl > 0.0) / nq) if nq > 0 else 0.0,
                pf_7=_pf(qt),
                net_pnl_7=sum(t.net_pnl for t in qt),
                avg_r_7=(sum(t.net_r for t in qt) / nq) if nq > 0 else 0.0,
            )
        )

    n7 = len(trades7)
    start_eq = initial_equity * len(pairs)
    return FreezeCandidateResult(
        name=spec.name,
        mode=spec.mode,
        trades=n7,
        win_rate=(sum(1 for t in trades7 if t.net_pnl > 0.0) / n7) if n7 > 0 else 0.0,
        pf_7=_pf(trades7),
        pf_0=_pf(trades0),
        net_pnl_7=net7,
        return_pct_7=(net7 / start_eq * 100.0) if start_eq > 0.0 else 0.0,
        max_dd_pct_7=compute_realized_drawdown_pct(trades7, start_eq),
        max_consec_7=compute_max_consecutive_losses(trades7),
        avg_r_7=(sum(t.net_r for t in trades7) / n7) if n7 > 0 else 0.0,
        pos_pairs_7=pos_pairs,
        pair_rows=tuple(pair_rows),
        quarter_rows=tuple(quarter_rows),
        auto_be_base=auto_be_base,
    )


def run_candidate_freeze(
    *,
    config_path: Path = DEFAULT_CONFIG_PATH,
    data_dir: Path = DEFAULT_DATA_DIR,
    cache_dir: Path = DEFAULT_BACKTEST_DIR,
    pairs: Sequence[str] = DEFAULT_PAIRS,
    start_date: date = DEFAULT_IS_START,
    end_date: date = DEFAULT_IS_END,
    initial_equity: float = DEFAULT_INITIAL_EQUITY,
) -> CandidateFreezeReport:
    """Run all Stage 2B-2c candidates strictly on already-cached IS streams."""
    validate_oos_guard(end_date, allow_oos=False)
    t0 = time.perf_counter()
    clean_pairs = tuple(validate_pair(p) for p in pairs)
    base_cfg = load_config(config_path)
    p1_base_cfg = build_p1_config(base_cfg, window_bars=48, max_spread_pips=2.0)

    m1_by_pair: dict[str, tuple[M1BidAskBar, ...]] = {}
    sym_specs: dict[str, Any] = {}
    swing_streams: dict[str, DecisionStream] = {}
    scalp_streams: dict[str, DecisionStream] = {}
    trend_caches: dict[str, HtfTrendCache] = {}

    for pair in clean_pairs:
        bars, _ = load_date_range(data_dir, pair, start_date, end_date)
        ordered = _ensure_ascending_m1(bars)
        spec = resolve_pair_symbol_spec(pair, ordered)
        m1_by_pair[pair] = ordered
        sym_specs[pair] = spec

        sw_path = stream_cache_path(cache_dir, pair, "swing", start_date=start_date, end_date=end_date)
        sc_path = Path(cache_dir) / f"v71_is_{pair}_p1_h1m15_w48.jsonl.gz"
        if not sw_path.exists():
            raise FileNotFoundError(f"Required cached Swing stream missing: {sw_path}")
        if not sc_path.exists():
            raise FileNotFoundError(f"Required cached H1->M15 Scalp stream missing: {sc_path}")

        swing_streams[pair] = load_decision_stream(
            sw_path,
            expected_config=base_cfg,
            expected_pair=pair,
            expected_modes=("swing",),
            expected_start_date=start_date,
            expected_end_date=end_date,
            expected_tick_size=spec.tick_size,
            expected_pip_size=spec.pip_size,
            expected_m1_count=len(ordered),
        )
        scalp_streams[pair] = load_decision_stream(
            sc_path,
            expected_config=p1_base_cfg,
            expected_pair=pair,
            expected_modes=("scalp",),
            expected_start_date=start_date,
            expected_end_date=end_date,
            expected_tick_size=spec.tick_size,
            expected_pip_size=spec.pip_size,
            expected_m1_count=len(ordered),
        )
        trend_caches[pair] = precompute_htf_trend_cache(
            ordered,
            htf_minutes=240,
            poc_window_brackets=SWING_POC_WINDOW_BRACKETS,
            bin_atr_div=int(base_cfg["profile"]["bin_atr_div"]),
            tick_size=spec.tick_size,
            value_area_pct=float(base_cfg["profile"]["value_area_pct"]),
        )

    swing_base_specs = [
        FreezeCandidateSpec(
            name="SWING_V71_REJ_1P5",
            mode="swing",
            session_mode="00_16",
            max_spread_pips=1.5,
            max_spread_ratio=None,
            include_passive_accept=False,
            block_counter_trend=True,
        ),
        FreezeCandidateSpec(
            name="SWING_V71_REJ_2P0_RATIO",
            mode="swing",
            session_mode="00_16",
            max_spread_pips=2.0,
            max_spread_ratio=DEFAULT_MAX_SPREAD_RATIO,
            include_passive_accept=False,
            block_counter_trend=True,
        ),
        FreezeCandidateSpec(
            name="SWING_V71_REJ_LIMIT_2P0_RATIO",
            mode="swing",
            session_mode="00_16",
            max_spread_pips=2.0,
            max_spread_ratio=DEFAULT_MAX_SPREAD_RATIO,
            include_passive_accept=True,
            block_counter_trend=True,
        ),
    ]
    sw_res: list[FreezeCandidateResult] = [
        _evaluate_candidate(
            sp, pairs=clean_pairs, streams=swing_streams, m1_by_pair=m1_by_pair,
            sym_specs=sym_specs, base_cfg=base_cfg, trend_caches=trend_caches,
            initial_equity=initial_equity,
        )
        for sp in swing_base_specs
    ]
    sw_best_base = select_best_candidate(sw_res)
    sw_best_spec = next(sp for sp in swing_base_specs if sp.name == sw_best_base.name)
    sw_be_spec = FreezeCandidateSpec(
        name="SWING_V71_BEST_PLUS_AUTO_BE",
        mode="swing",
        session_mode=sw_best_spec.session_mode,
        max_spread_pips=sw_best_spec.max_spread_pips,
        max_spread_ratio=sw_best_spec.max_spread_ratio,
        include_passive_accept=sw_best_spec.include_passive_accept,
        block_counter_trend=sw_best_spec.block_counter_trend,
        move_t2_be_on_t1_fill=True,
    )
    sw_res.append(
        _evaluate_candidate(
            sw_be_spec, pairs=clean_pairs, streams=swing_streams, m1_by_pair=m1_by_pair,
            sym_specs=sym_specs, base_cfg=base_cfg, trend_caches=trend_caches,
            initial_equity=initial_equity, auto_be_base=sw_best_base.name,
        )
    )
    sw_res.sort(key=_score_key, reverse=True)

    scalp_base_specs = [
        FreezeCandidateSpec(
            name="SCALP_H1M15_REJ_00_16_RAW",
            mode="scalp",
            session_mode="00_16",
            max_spread_pips=2.0,
            max_spread_ratio=DEFAULT_MAX_SPREAD_RATIO,
            include_passive_accept=False,
            block_counter_trend=False,
        ),
        FreezeCandidateSpec(
            name="SCALP_H1M15_REJ_07_1630_RAW",
            mode="scalp",
            session_mode="07_1630",
            max_spread_pips=2.0,
            max_spread_ratio=DEFAULT_MAX_SPREAD_RATIO,
            include_passive_accept=False,
            block_counter_trend=False,
        ),
        FreezeCandidateSpec(
            name="SCALP_H1M15_REJ_00_16_NOTRENDFADE",
            mode="scalp",
            session_mode="00_16",
            max_spread_pips=2.0,
            max_spread_ratio=DEFAULT_MAX_SPREAD_RATIO,
            include_passive_accept=False,
            block_counter_trend=True,
        ),
        FreezeCandidateSpec(
            name="SCALP_H1M15_REJ_07_1630_NOTRENDFADE",
            mode="scalp",
            session_mode="07_1630",
            max_spread_pips=2.0,
            max_spread_ratio=DEFAULT_MAX_SPREAD_RATIO,
            include_passive_accept=False,
            block_counter_trend=True,
        ),
    ]
    sc_res: list[FreezeCandidateResult] = [
        _evaluate_candidate(
            sp, pairs=clean_pairs, streams=scalp_streams, m1_by_pair=m1_by_pair,
            sym_specs=sym_specs, base_cfg=p1_base_cfg, trend_caches=trend_caches,
            initial_equity=initial_equity,
        )
        for sp in scalp_base_specs
    ]
    sc_best_base = select_best_candidate(sc_res)
    sc_best_spec = next(sp for sp in scalp_base_specs if sp.name == sc_best_base.name)
    sc_be_spec = FreezeCandidateSpec(
        name="SCALP_H1M15_BEST_PLUS_AUTO_BE",
        mode="scalp",
        session_mode=sc_best_spec.session_mode,
        max_spread_pips=sc_best_spec.max_spread_pips,
        max_spread_ratio=sc_best_spec.max_spread_ratio,
        include_passive_accept=sc_best_spec.include_passive_accept,
        block_counter_trend=sc_best_spec.block_counter_trend,
        move_t2_be_on_t1_fill=True,
    )
    sc_res.append(
        _evaluate_candidate(
            sc_be_spec, pairs=clean_pairs, streams=scalp_streams, m1_by_pair=m1_by_pair,
            sym_specs=sym_specs, base_cfg=p1_base_cfg, trend_caches=trend_caches,
            initial_equity=initial_equity, auto_be_base=sc_best_base.name,
        )
    )
    sc_res.sort(key=_score_key, reverse=True)

    return CandidateFreezeReport(
        pairs=clean_pairs,
        start_date=start_date,
        end_date=end_date,
        initial_equity=initial_equity,
        elapsed_seconds=time.perf_counter() - t0,
        swing_results=tuple(sw_res),
        scalp_results=tuple(sc_res),
        top_swing=sw_res[0],
        top_scalp=sc_res[0],
    )


def _fmt_pf(val: float) -> str:
    return "inf" if math.isinf(val) else f"{val:.2f}"


def _passes_law6_is(r: FreezeCandidateResult) -> bool:
    return (
        r.pf_7 >= GATE_MIN_PF
        and r.pos_pairs_7 >= GATE_MIN_POS_PAIRS
        and r.max_dd_pct_7 <= GATE_MAX_DD_PCT
        and r.trades >= GATE_MIN_BASKET_TRADES
    )


def _format_ranked_table(rows: Sequence[FreezeCandidateResult]) -> list[str]:
    lines = [
        "| Variant | Trades | WR % | PF ($7) | PF ($0) | Net Ret % | Max DD % | Max Consec | Avg R | Pos Pairs (X/4) | EUR PF | GBP PF | USDJPY PF | AUD PF | Law 6 IS |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in rows:
        pm = {p.pair: p.pf_7 for p in r.pair_rows}
        gate = "**PASS**" if _passes_law6_is(r) else "FAIL"
        label = f"`{r.name}`" + (f" *(base: `{r.auto_be_base}`)*" if r.auto_be_base else "")
        lines.append(
            f"| {label} | {r.trades} | {r.win_rate * 100:.2f}% | "
            f"{_fmt_pf(r.pf_7)} | {_fmt_pf(r.pf_0)} | {r.return_pct_7:+.2f}% | "
            f"{r.max_dd_pct_7:.2f}% | {r.max_consec_7} | {r.avg_r_7:+.3f}R | "
            f"{r.pos_pairs_7}/4 | {_fmt_pf(pm['EUR_USD'])} | {_fmt_pf(pm['GBP_USD'])} | "
            f"{_fmt_pf(pm['USD_JPY'])} | {_fmt_pf(pm['AUD_USD'])} | {gate} |"
        )
    return lines


def _format_stability_block(r: FreezeCandidateResult) -> list[str]:
    lines = [
        f"### {r.mode.capitalize()} Winner Stability — `{r.name}` (`$7/lot`)",
        "",
        "| Pair | Trades | WR % | PF ($7) | Net PnL ($) | Avg R | Avg SL (pips) |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for pr in r.pair_rows:
        lines.append(
            f"| `{pr.pair}` | {pr.trades} | {pr.win_rate * 100:.2f}% | "
            f"{_fmt_pf(pr.pf_7)} | ${pr.net_pnl_7:+,.2f} | {pr.avg_r_7:+.3f}R | {pr.avg_sl_pips:.2f} |"
        )
    lines.extend([
        "",
        "| IS Quarter | Trades | WR % | PF ($7) | Net PnL ($) | Avg R |",
        "|---|---:|---:|---:|---:|---:|",
    ])
    for qr in r.quarter_rows:
        lines.append(
            f"| `{qr.quarter}` | {qr.trades} | {qr.win_rate * 100:.2f}% | "
            f"{_fmt_pf(qr.pf_7)} | ${qr.net_pnl_7:+,.2f} | {qr.avg_r_7:+.3f}R |"
        )
    lines.append("")
    return lines


def format_markdown_report(report: CandidateFreezeReport) -> str:
    """Render full Stage 2B-2c Markdown report."""
    lines: list[str] = [
        "# ADAM V7.1 — Stage 2B-2c Fast Candidate Freeze (IS Only, Zero Stream Rebuilds)",
        "",
        f"- **In-Sample Window (UTC):** `{report.start_date.isoformat()}` .. `{report.end_date.isoformat()}` "
        f"(OOS sealed `>= {DEFAULT_OOS_START.isoformat()}` untouched)",
        f"- **Pairs:** `{', '.join(report.pairs)}` | **Starting Equity:** `${report.initial_equity:,.2f}`/pair (`${report.initial_equity * len(report.pairs):,.2f}` basket)",
        f"- **Total Wall Time:** `{report.elapsed_seconds:.2f}s`",
        f"- **Law 6 IS Gate:** PF >= `{GATE_MIN_PF:.2f}` @ `$7/lot`, Positive pairs >= `{GATE_MIN_POS_PAIRS}/4`, Basket DD <= `{GATE_MAX_DD_PCT:.1f}%`, Trades >= `{GATE_MIN_BASKET_TRADES}`",
        "",
        "## A. Swing Candidates (`v71_is_<PAIR>_swing.jsonl.gz`, `00:00–16:00 UTC`, No-Counter-Trend-Fade)",
        "",
    ]
    lines.extend(_format_ranked_table(report.swing_results))
    lines.append("")
    lines.append("## B. H1→M15 Scalp Candidates (`v71_is_<PAIR>_p1_h1m15_w48.jsonl.gz`, Rejection-Only)")
    lines.append("")
    lines.extend(_format_ranked_table(report.scalp_results))
    lines.append("")
    lines.append("## C. Per-Pair & Quarter-by-Quarter IS Stability Check")
    lines.append("")
    lines.extend(_format_stability_block(report.top_swing))
    lines.extend(_format_stability_block(report.top_scalp))
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``python -m tools.bench_v71_candidate_freeze``."""
    parser = argparse.ArgumentParser(description="Run Stage 2B-2c candidate freeze (IS only).")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_BACKTEST_DIR)
    parser.add_argument("--initial-equity", type=float, default=DEFAULT_INITIAL_EQUITY)
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        report = run_candidate_freeze(
            config_path=args.config,
            data_dir=args.data_dir,
            cache_dir=args.cache_dir,
            initial_equity=args.initial_equity,
        )
        print(format_markdown_report(report))
        return 0
    except (FileNotFoundError, OSError, RuntimeError, TypeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
