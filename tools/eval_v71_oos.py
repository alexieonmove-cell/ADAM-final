"""Stage 2B-3: IS parity lock + SINGLE sealed 4-pair OOS Promotion Gate for ADAM V7.1.

Strict discipline (``docs/V71_RULEBOOK.md``):
- STEP 1 runs ``core.v71_candidate`` on cached IS streams (``< 2025-12-13`` UTC) and
  aborts immediately if parity differs by even 1 trade, 0.01 PF, 0.01% return, or 0.01% DD.
- STEP 2 runs the sealed OOS window (``2025-12-13 .. 2026-12-11`` UTC) with causal 30-day
  trailing IS warmup (``2025-11-13 .. 2025-12-12``) so Day 1 has full H4/D1/H1 context
  while counting trades/PnL strictly for signals ``>= 2025-12-13 00:00:00Z``.
- Zero parameter tweaks after touching OOS. Judges strictly at ``$7/lot`` (``$0/lot`` ref).
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
import math
from pathlib import Path
import statistics
import sys
import time
from typing import Any

from core.types import Decision, Mode, OrderPlan, SymbolSpec
from core.v71_candidate import (
    SCALP_MAX_SPREAD_PIPS,
    build_v71_scalp_config,
    classify_htf_trend_d1_poc,
    filter_v71_decision,
    precompute_htf_trend_state,
)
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
    DecisionStep,
    DecisionStream,
    ExitOverrideConfig,
    TradeRecord,
    _ensure_ascending_m1,
    build_decision_stream,
    default_symbol_spec,
    load_decision_stream,
    resolve_worker_count,
    save_decision_stream,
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
from tools.replay import load_config

WARMUP_START = date(2025, 11, 13)  # 30 calendar days strictly < 2025-12-13
OOS_START = DEFAULT_OOS_START  # 2025-12-13
OOS_START_UTC = datetime(2025, 12, 13, 0, 0, tzinfo=UTC)
OOS_END = date(2026, 12, 11)  # exact Friday FX close in dataset
AUTO_BE_BUFFER_PIPS = 0.2
OOS_RETENTION_MIN = 0.70

# Exact Stage 2B-2c IS parity locks (@ $7/lot)
IS_PARITY_LOCKS: dict[str, tuple[int, float, float, float]] = {
    "SWING_V71_REJ_1P5": (93, 1.33, 1.64, 0.95),
    "SCALP_H1M15_REJ_07_1630_RAW": (73, 1.42, 0.57, 0.20),
}
IS_PF_BY_MODE: dict[Mode, float] = {
    "swing": 1.33,
    "scalp": 1.42,
}
IS_TRADES_BY_MODE: dict[Mode, int] = {
    "swing": 93,
    "scalp": 73,
}
OOS_QUARTER_LABELS: tuple[str, ...] = (
    "2025-12..2026-03",
    "2026-03..2026-06",
    "2026-06..2026-09",
    "2026-09..2026-12",
)


@dataclass(frozen=True, slots=True)
class PairRow:
    pair: str
    trades: int
    win_rate: float
    pf_7: float
    net_pnl_7: float
    avg_r_7: float
    avg_sl_pips: float


@dataclass(frozen=True, slots=True)
class QuarterRow:
    quarter: str
    trades: int
    win_rate: float
    pf_7: float
    net_pnl_7: float
    avg_r_7: float


@dataclass(frozen=True, slots=True)
class EvalSummary:
    name: str
    mode: Mode | str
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
    pair_rows: tuple[PairRow, ...]
    quarter_rows: tuple[QuarterRow, ...]
    trades_7: tuple[TradeRecord, ...]
    trades_0: tuple[TradeRecord, ...]


@dataclass(frozen=True, slots=True)
class OosReport:
    pairs: tuple[str, ...]
    warmup_start: date
    oos_start: date
    oos_end: date
    initial_equity: float
    workers_used: int
    total_elapsed_seconds: float
    spec_notes: tuple[str, ...]
    is_parity_lines: tuple[str, ...]
    swing_v71: EvalSummary
    swing_v71_be: EvalSummary
    scalp_v71: EvalSummary
    scalp_v71_be: EvalSummary
    dual_combined: EvalSummary
    swing_v7_base: EvalSummary
    scalp_v7_base: EvalSummary


def oos_quarter_for_date(d: date) -> str:
    """Partition OOS dates ``2025-12-13..2026-12-11`` into 4 quarterly buckets."""
    if d < date(2026, 3, 13):
        return "2025-12..2026-03"
    if d < date(2026, 6, 13):
        return "2026-03..2026-06"
    if d < date(2026, 9, 13):
        return "2026-06..2026-09"
    return "2026-09..2026-12"


def _pf(trades: Sequence[TradeRecord]) -> float:
    gw = sum(t.net_pnl for t in trades if t.net_pnl > 0.0)
    gl = abs(sum(t.net_pnl for t in trades if t.net_pnl <= 0.0))
    if gl > 0.0:
        return gw / gl
    return math.inf if gw > 0.0 else 0.0


def _derive_oos_symbol_spec(pair: str, oos_bars: Sequence[M1BidAskBar]) -> SymbolSpec:
    base = default_symbol_spec(pair)
    if base.pair.endswith("_JPY"):
        med = float(statistics.median(b.bid_c for b in oos_bars))
        if not (math.isfinite(med) and med > 0.0):
            raise ValueError(f"Invalid OOS median bid for {pair}: {med!r}")
        tick_value = 100.0 / med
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


def _apply_v71_stream_filter(
    stream: DecisionStream,
    *,
    trend_state: Any | None,
) -> DecisionStream:
    steps: list[DecisionStep] = []
    for st in stream.steps:
        if not isinstance(st.decision, OrderPlan):
            steps.append(st)
            continue
        trend = "NEUTRAL"
        if st.mode == "swing":
            assert trend_state is not None
            trend = classify_htf_trend_d1_poc(trend_state, st.bar_close_utc)
        dec: Decision = filter_v71_decision(
            st.decision,
            spread=st.spread,
            pip_size=stream.pip_size,
            trend=trend,  # type: ignore[arg-type]
        )
        steps.append(DecisionStep(st.mode, st.bar_close_utc, st.spread, st.is_frozen, dec))
    return DecisionStream(
        stream.config_hash, stream.pair, stream.modes, stream.start_date, stream.end_date,
        stream.tick_size, stream.pip_size, stream.m1_count, tuple(steps)
    )


def _summarize_results(
    name: str,
    mode: Mode | str,
    pairs: Sequence[str],
    res7: Mapping[str, BacktestResult],
    res0: Mapping[str, BacktestResult],
    sym_specs: Mapping[str, SymbolSpec],
    initial_equity: float,
) -> EvalSummary:
    trades7: list[TradeRecord] = []
    trades0: list[TradeRecord] = []
    pair_rows: list[PairRow] = []
    net7 = 0.0
    pos_pairs = 0
    for pair in pairs:
        r7 = res7[pair]
        r0 = res0[pair]
        eq_d = r7.final_equity - r7.initial_equity
        net7 += eq_d
        if eq_d > 0.0:
            pos_pairs += 1
        trades7.extend(r7.trades)
        trades0.extend(r0.trades)
        n_p = len(r7.trades)
        pip = sym_specs[pair].pip_size
        pair_rows.append(
            PairRow(
                pair=pair,
                trades=n_p,
                win_rate=(sum(1 for t in r7.trades if t.net_pnl > 0.0) / n_p) if n_p > 0 else 0.0,
                pf_7=_pf(r7.trades),
                net_pnl_7=eq_d,
                avg_r_7=(sum(t.net_r for t in r7.trades) / n_p) if n_p > 0 else 0.0,
                avg_sl_pips=statistics.mean(abs(t.entry - t.stop) / pip for t in r7.trades) if n_p > 0 else 0.0,
            )
        )
    q_rows: list[QuarterRow] = []
    for ql in OOS_QUARTER_LABELS:
        qt = [t for t in trades7 if oos_quarter_for_date(t.signal_bar_utc.astimezone(UTC).date()) == ql]
        nq = len(qt)
        q_rows.append(
            QuarterRow(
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
    return EvalSummary(
        name=name,
        mode=mode,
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
        quarter_rows=tuple(q_rows),
        trades_7=tuple(trades7),
        trades_0=tuple(trades0),
    )


def _summarize_combined_dual(
    swing: EvalSummary,
    scalp: EvalSummary,
    pairs: Sequence[str],
    initial_equity: float,
) -> EvalSummary:
    trades7 = sorted((*swing.trades_7, *scalp.trades_7), key=lambda t: (t.exit_time_utc, t.pair, t.idea_id))
    trades0 = sorted((*swing.trades_0, *scalp.trades_0), key=lambda t: (t.exit_time_utc, t.pair, t.idea_id))
    n7 = len(trades7)
    net7 = swing.net_pnl_7 + scalp.net_pnl_7
    start_eq = initial_equity * len(pairs)
    pos_pairs = sum(
        1
        for p in pairs
        if (
            next(r.net_pnl_7 for r in swing.pair_rows if r.pair == p)
            + next(r.net_pnl_7 for r in scalp.pair_rows if r.pair == p)
        )
        > 0.0
    )
    return EvalSummary(
        name="DUAL_V71_SWING_PLUS_SCALP",
        mode="dual",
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
        pair_rows=(),
        quarter_rows=(),
        trades_7=tuple(trades7),
        trades_0=tuple(trades0),
    )


def verify_is_parity_gate(
    *,
    config_path: Path,
    data_dir: Path,
    cache_dir: Path,
    pairs: Sequence[str],
    initial_equity: float,
) -> tuple[str, ...]:
    """STEP 1: Strictly verify core.v71_candidate IS parity before unlocking OOS."""
    validate_oos_guard(DEFAULT_IS_END, allow_oos=False)
    base_cfg = load_config(config_path)
    scalp_cfg = build_v71_scalp_config(base_cfg)

    sw_r7: dict[str, BacktestResult] = {}
    sw_r0: dict[str, BacktestResult] = {}
    sc_r7: dict[str, BacktestResult] = {}
    sc_r0: dict[str, BacktestResult] = {}
    specs: dict[str, SymbolSpec] = {}

    for pair in pairs:
        is_bars, _ = load_date_range(data_dir, pair, DEFAULT_IS_START, DEFAULT_IS_END)
        ordered = _ensure_ascending_m1(is_bars)
        spec = resolve_pair_symbol_spec(pair, ordered)
        specs[pair] = spec

        sw_path = stream_cache_path(cache_dir, pair, "swing", start_date=DEFAULT_IS_START, end_date=DEFAULT_IS_END)
        sc_path = Path(cache_dir) / f"v71_is_{pair}_p1_h1m15_w48.jsonl.gz"
        sw_raw = load_decision_stream(
            sw_path, expected_config=base_cfg, expected_pair=pair, expected_modes=("swing",),
            expected_start_date=DEFAULT_IS_START, expected_end_date=DEFAULT_IS_END,
            expected_tick_size=spec.tick_size, expected_pip_size=spec.pip_size, expected_m1_count=len(ordered),
        )
        sc_raw = load_decision_stream(
            sc_path, expected_config=scalp_cfg, expected_pair=pair, expected_modes=("scalp",),
            expected_start_date=DEFAULT_IS_START, expected_end_date=DEFAULT_IS_END,
            expected_tick_size=spec.tick_size, expected_pip_size=spec.pip_size, expected_m1_count=len(ordered),
        )

        trend_state = precompute_htf_trend_state(
            tuple(b.to_bid_bar() for b in ordered),
            bin_atr_div=int(base_cfg["profile"]["bin_atr_div"]),
            tick_size=spec.tick_size,
            value_area_pct=float(base_cfg["profile"]["value_area_pct"]),
        )
        sw_f = _apply_v71_stream_filter(sw_raw, trend_state=trend_state)
        sc_f = _apply_v71_stream_filter(sc_raw, trend_state=None)

        sw_r7[pair] = simulate_stream(sw_f, ordered, base_cfg, symbol_spec=spec, initial_equity=initial_equity, commission_per_lot=7.0)
        sw_r0[pair] = simulate_stream(sw_f, ordered, base_cfg, symbol_spec=spec, initial_equity=initial_equity, commission_per_lot=0.0)
        sc_r7[pair] = simulate_stream(sc_f, ordered, scalp_cfg, symbol_spec=spec, initial_equity=initial_equity, commission_per_lot=7.0)
        sc_r0[pair] = simulate_stream(sc_f, ordered, scalp_cfg, symbol_spec=spec, initial_equity=initial_equity, commission_per_lot=0.0)

    sw_sum = _summarize_results("SWING_V71_REJ_1P5", "swing", pairs, sw_r7, sw_r0, specs, initial_equity)
    sc_sum = _summarize_results("SCALP_H1M15_REJ_07_1630_RAW", "scalp", pairs, sc_r7, sc_r0, specs, initial_equity)

    lines: list[str] = []
    for summary in (sw_sum, sc_sum):
        exp_t, exp_pf, exp_ret, exp_dd = IS_PARITY_LOCKS[summary.name]
        got_pf = round(summary.pf_7, 2)
        got_ret = round(summary.return_pct_7, 2)
        got_dd = round(summary.max_dd_pct_7, 2)
        if (
            summary.trades != exp_t
            or got_pf != exp_pf
            or got_ret != exp_ret
            or got_dd != exp_dd
        ):
            raise RuntimeError(
                f"IS PARITY GATE FAILED for {summary.name}: expected trades={exp_t}, "
                f"PF={exp_pf:.2f}, ret={exp_ret:+.2f}%, DD={exp_dd:.2f}%; got "
                f"trades={summary.trades}, PF={got_pf:.2f}, ret={got_ret:+.2f}%, DD={got_dd:.2f}%. "
                "Aborting before unlocking sealed OOS."
            )
        lines.append(
            f"- `{summary.name}`: **EXACT PARITY** — trades=`{summary.trades}`, "
            f"PF=`{got_pf:.2f}`, ret=`{got_ret:+.2f}%`, DD=`{got_dd:.2f}%` @ `$7/lot`"
        )
    return tuple(lines)


def _build_or_load_oos_stream_task(
    task: tuple[str, str, Mode, Path, Path, Path],
) -> tuple[str, str, int, float]:
    """Top-level picklable worker building one warmed-up OOS stream (cached under data/backtest/)."""
    pair, tag, mode, data_dir, config_path, cache_dir = task
    t0 = time.perf_counter()
    base_cfg = load_config(config_path)
    eff_cfg = build_v71_scalp_config(base_cfg) if tag == "p1_h1m15_w48" else base_cfg

    warm_bars, _ = load_date_range(data_dir, pair, WARMUP_START, OOS_END)
    ordered_warm = _ensure_ascending_m1(warm_bars)
    oos_bars = tuple(b for b in ordered_warm if b.open_time_utc >= OOS_START_UTC)
    spec = _derive_oos_symbol_spec(pair, oos_bars)
    out_path = Path(cache_dir) / f"v71_oos_{pair}_{tag}.jsonl.gz"

    if out_path.exists():
        try:
            loaded = load_decision_stream(
                out_path,
                expected_config=eff_cfg,
                expected_pair=pair,
                expected_modes=(mode,),
                expected_start_date=OOS_START,
                expected_end_date=OOS_END,
                expected_tick_size=spec.tick_size,
                expected_pip_size=spec.pip_size,
                expected_m1_count=len(oos_bars),
            )
            return (pair, tag, len(loaded.steps), time.perf_counter() - t0)
        except ValueError:
            pass

    full_stream = build_decision_stream(
        ordered_warm,
        pair,
        (mode,),
        eff_cfg,
        start_date=WARMUP_START,
        end_date=OOS_END,
        tick_size=spec.tick_size,
        pip_size=spec.pip_size,
        workers=1,
    )
    oos_steps = tuple(s for s in full_stream.steps if s.bar_close_utc >= OOS_START_UTC)
    oos_stream = DecisionStream(
        config_hash=full_stream.config_hash,
        pair=pair,
        modes=(mode,),
        start_date=OOS_START,
        end_date=OOS_END,
        tick_size=spec.tick_size,
        pip_size=spec.pip_size,
        m1_count=len(oos_bars),
        steps=oos_steps,
    )
    save_decision_stream(out_path, oos_stream)
    return (pair, tag, len(oos_steps), time.perf_counter() - t0)


def run_oos_evaluation(
    *,
    config_path: Path = DEFAULT_CONFIG_PATH,
    data_dir: Path = DEFAULT_DATA_DIR,
    cache_dir: Path = DEFAULT_BACKTEST_DIR,
    pairs: Sequence[str] = DEFAULT_PAIRS,
    initial_equity: float = DEFAULT_INITIAL_EQUITY,
    workers: int = 0,
) -> OosReport:
    """Execute Step 1 IS parity lock, then Step 2 single sealed 4-pair OOS gate."""
    t0 = time.perf_counter()
    clean_pairs = tuple(validate_pair(p) for p in pairs)
    eff_workers = resolve_worker_count(workers)

    # STEP 1 — HARD IS PARITY LOCK BEFORE TOUCHING ANY OOS DATA
    is_parity_lines = verify_is_parity_gate(
        config_path=config_path,
        data_dir=data_dir,
        cache_dir=cache_dir,
        pairs=clean_pairs,
        initial_equity=initial_equity,
    )
    print("IS PARITY GATE PASSED — unlocking single sealed OOS run...", flush=True)
    for ln in is_parity_lines:
        print(ln, flush=True)

    # STEP 2 — BUILD/LOAD 12 WARMED-UP OOS STREAMS IN PARALLEL (explicitly unsealed)
    tasks: list[tuple[str, str, Mode, Path, Path, Path]] = []
    for pair in clean_pairs:
        tasks.append((pair, "swing", "swing", Path(data_dir), Path(config_path), Path(cache_dir)))
        tasks.append((pair, "p1_h1m15_w48", "scalp", Path(data_dir), Path(config_path), Path(cache_dir)))
        tasks.append((pair, "scalp_v7", "scalp", Path(data_dir), Path(config_path), Path(cache_dir)))

    if eff_workers > 1:
        with ProcessPoolExecutor(max_workers=min(eff_workers, len(tasks))) as pool:
            for pair, tag, n_steps, el in pool.map(_build_or_load_oos_stream_task, tasks):
                print(f"  OOS stream ready: {pair}/{tag} steps={n_steps:,} ({el:.1f}s)", flush=True)
    else:
        for task in tasks:
            pair, tag, n_steps, el = _build_or_load_oos_stream_task(task)
            print(f"  OOS stream ready: {pair}/{tag} steps={n_steps:,} ({el:.1f}s)", flush=True)

    base_cfg = load_config(config_path)
    scalp_v71_cfg = build_v71_scalp_config(base_cfg)
    be_override = ExitOverrideConfig(move_t2_be_on_t1_fill=True, be_buffer_pips=AUTO_BE_BUFFER_PIPS)
    noop_override = ExitOverrideConfig()

    oos_specs: dict[str, SymbolSpec] = {}
    spec_notes: list[str] = []
    sw_v71_7: dict[str, BacktestResult] = {}
    sw_v71_0: dict[str, BacktestResult] = {}
    sw_be_7: dict[str, BacktestResult] = {}
    sw_be_0: dict[str, BacktestResult] = {}
    sc_v71_7: dict[str, BacktestResult] = {}
    sc_v71_0: dict[str, BacktestResult] = {}
    sc_be_7: dict[str, BacktestResult] = {}
    sc_be_0: dict[str, BacktestResult] = {}
    sw_base_7: dict[str, BacktestResult] = {}
    sw_base_0: dict[str, BacktestResult] = {}
    sc_base_7: dict[str, BacktestResult] = {}
    sc_base_0: dict[str, BacktestResult] = {}

    for pair in clean_pairs:
        warm_bars, _ = load_date_range(data_dir, pair, WARMUP_START, OOS_END)
        ordered_warm = _ensure_ascending_m1(warm_bars)
        oos_bars = tuple(b for b in ordered_warm if b.open_time_utc >= OOS_START_UTC)
        spec = _derive_oos_symbol_spec(pair, oos_bars)
        oos_specs[pair] = spec
        spec_notes.append(
            f"`{pair}` (tick={spec.tick_size}, pip={spec.pip_size}, "
            f"tick_value=${spec.tick_value:.6f}, oos_m1={len(oos_bars):,})"
        )

        trend_state = precompute_htf_trend_state(
            tuple(b.to_bid_bar() for b in ordered_warm),
            bin_atr_div=int(base_cfg["profile"]["bin_atr_div"]),
            tick_size=spec.tick_size,
            value_area_pct=float(base_cfg["profile"]["value_area_pct"]),
        )
        sw_raw = load_decision_stream(
            Path(cache_dir) / f"v71_oos_{pair}_swing.jsonl.gz",
            expected_config=base_cfg, expected_pair=pair, expected_modes=("swing",),
            expected_start_date=OOS_START, expected_end_date=OOS_END,
            expected_tick_size=spec.tick_size, expected_pip_size=spec.pip_size, expected_m1_count=len(oos_bars),
        )
        sc_p1_raw = load_decision_stream(
            Path(cache_dir) / f"v71_oos_{pair}_p1_h1m15_w48.jsonl.gz",
            expected_config=scalp_v71_cfg, expected_pair=pair, expected_modes=("scalp",),
            expected_start_date=OOS_START, expected_end_date=OOS_END,
            expected_tick_size=spec.tick_size, expected_pip_size=spec.pip_size, expected_m1_count=len(oos_bars),
        )
        sc_base_raw = load_decision_stream(
            Path(cache_dir) / f"v71_oos_{pair}_scalp_v7.jsonl.gz",
            expected_config=base_cfg, expected_pair=pair, expected_modes=("scalp",),
            expected_start_date=OOS_START, expected_end_date=OOS_END,
            expected_tick_size=spec.tick_size, expected_pip_size=spec.pip_size, expected_m1_count=len(oos_bars),
        )

        sw_v71 = _apply_v71_stream_filter(sw_raw, trend_state=trend_state)
        sc_v71 = _apply_v71_stream_filter(sc_p1_raw, trend_state=None)

        sw_v71_7[pair] = simulate_stream(sw_v71, oos_bars, base_cfg, symbol_spec=spec, initial_equity=initial_equity, commission_per_lot=7.0, exit_override=noop_override)
        sw_v71_0[pair] = simulate_stream(sw_v71, oos_bars, base_cfg, symbol_spec=spec, initial_equity=initial_equity, commission_per_lot=0.0, exit_override=noop_override)
        sw_be_7[pair] = simulate_stream(sw_v71, oos_bars, base_cfg, symbol_spec=spec, initial_equity=initial_equity, commission_per_lot=7.0, exit_override=be_override)
        sw_be_0[pair] = simulate_stream(sw_v71, oos_bars, base_cfg, symbol_spec=spec, initial_equity=initial_equity, commission_per_lot=0.0, exit_override=be_override)

        sc_v71_7[pair] = simulate_stream(sc_v71, oos_bars, scalp_v71_cfg, symbol_spec=spec, initial_equity=initial_equity, commission_per_lot=7.0, exit_override=noop_override)
        sc_v71_0[pair] = simulate_stream(sc_v71, oos_bars, scalp_v71_cfg, symbol_spec=spec, initial_equity=initial_equity, commission_per_lot=0.0, exit_override=noop_override)
        sc_be_7[pair] = simulate_stream(sc_v71, oos_bars, scalp_v71_cfg, symbol_spec=spec, initial_equity=initial_equity, commission_per_lot=7.0, exit_override=be_override)
        sc_be_0[pair] = simulate_stream(sc_v71, oos_bars, scalp_v71_cfg, symbol_spec=spec, initial_equity=initial_equity, commission_per_lot=0.0, exit_override=be_override)

        sw_base_7[pair] = simulate_stream(sw_raw, oos_bars, base_cfg, symbol_spec=spec, initial_equity=initial_equity, commission_per_lot=7.0, exit_override=noop_override)
        sw_base_0[pair] = simulate_stream(sw_raw, oos_bars, base_cfg, symbol_spec=spec, initial_equity=initial_equity, commission_per_lot=0.0, exit_override=noop_override)
        sc_base_7[pair] = simulate_stream(sc_base_raw, oos_bars, base_cfg, symbol_spec=spec, initial_equity=initial_equity, commission_per_lot=7.0, exit_override=noop_override)
        sc_base_0[pair] = simulate_stream(sc_base_raw, oos_bars, base_cfg, symbol_spec=spec, initial_equity=initial_equity, commission_per_lot=0.0, exit_override=noop_override)

    sw_sum = _summarize_results("SWING_V71_REJ_1P5", "swing", clean_pairs, sw_v71_7, sw_v71_0, oos_specs, initial_equity)
    sw_be_sum = _summarize_results("SWING_V71_REJ_1P5_AUTO_BE", "swing", clean_pairs, sw_be_7, sw_be_0, oos_specs, initial_equity)
    sc_sum = _summarize_results("SCALP_H1M15_REJ_07_1630_RAW", "scalp", clean_pairs, sc_v71_7, sc_v71_0, oos_specs, initial_equity)
    sc_be_sum = _summarize_results("SCALP_H1M15_REJ_07_1630_RAW_AUTO_BE", "scalp", clean_pairs, sc_be_7, sc_be_0, oos_specs, initial_equity)
    dual_sum = _summarize_combined_dual(sw_sum, sc_sum, clean_pairs, initial_equity)
    sw_base_sum = _summarize_results("V7_BASELINE_SWING", "swing", clean_pairs, sw_base_7, sw_base_0, oos_specs, initial_equity)
    sc_base_sum = _summarize_results("V7_BASELINE_SCALP", "scalp", clean_pairs, sc_base_7, sc_base_0, oos_specs, initial_equity)

    return OosReport(
        pairs=clean_pairs,
        warmup_start=WARMUP_START,
        oos_start=OOS_START,
        oos_end=OOS_END,
        initial_equity=initial_equity,
        workers_used=min(eff_workers, len(tasks)),
        total_elapsed_seconds=time.perf_counter() - t0,
        spec_notes=tuple(spec_notes),
        is_parity_lines=is_parity_lines,
        swing_v71=sw_sum,
        swing_v71_be=sw_be_sum,
        scalp_v71=sc_sum,
        scalp_v71_be=sc_be_sum,
        dual_combined=dual_sum,
        swing_v7_base=sw_base_sum,
        scalp_v7_base=sc_base_sum,
    )


def _fmt_pf(val: float) -> str:
    return "inf" if math.isinf(val) else f"{val:.2f}"


def _gate_verdict(summary: EvalSummary, is_pf: float, is_trades: int) -> tuple[float, str]:
    ret_ratio = (summary.pf_7 / is_pf) * 100.0 if is_pf > 0.0 and not math.isinf(summary.pf_7) else 0.0
    if math.isinf(summary.pf_7):
        ret_ratio = 999.0
    ok = (
        summary.pf_7 >= GATE_MIN_PF
        and ret_ratio >= OOS_RETENTION_MIN * 100.0
        and summary.pos_pairs_7 >= GATE_MIN_POS_PAIRS
        and summary.max_dd_pct_7 <= GATE_MAX_DD_PCT
        and (summary.trades + is_trades) >= GATE_MIN_BASKET_TRADES
    )
    return (ret_ratio, "**PASS**" if ok else "**FAIL**")


def _format_pair_and_quarter_block(s: EvalSummary) -> list[str]:
    lines = [
        f"### {s.name} (`$7/lot`)",
        "",
        "| Pair | Trades | WR % | PF ($7) | Net PnL ($) | Avg R | Avg SL (pips) |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for p in s.pair_rows:
        lines.append(
            f"| `{p.pair}` | {p.trades} | {p.win_rate * 100:.2f}% | {_fmt_pf(p.pf_7)} | "
            f"${p.net_pnl_7:+,.2f} | {p.avg_r_7:+.3f}R | {p.avg_sl_pips:.2f} |"
        )
    lines.extend([
        "",
        "| OOS Quarter | Trades | WR % | PF ($7) | Net PnL ($) | Avg R |",
        "|---|---:|---:|---:|---:|---:|",
    ])
    for q in s.quarter_rows:
        lines.append(
            f"| `{q.quarter}` | {q.trades} | {q.win_rate * 100:.2f}% | {_fmt_pf(q.pf_7)} | "
            f"${q.net_pnl_7:+,.2f} | {q.avg_r_7:+.3f}R |"
        )
    lines.append("")
    return lines


def format_markdown_report(report: OosReport) -> str:
    """Render full Stage 2B-3 sealed OOS Promotion Gate report."""
    lines: list[str] = [
        "# ADAM V7.1 — Stage 2B-3 Sealed 4-Pair OOS Promotion Gate Report",
        "",
        f"- **Warmup Window (UTC, zero PnL):** `{report.warmup_start.isoformat()}` .. `{DEFAULT_IS_END.isoformat()}`",
        f"- **Sealed OOS Window (UTC):** `{report.oos_start.isoformat()}` .. `{report.oos_end.isoformat()}` (single shot, ZERO post-OOS tweaks)",
        f"- **Starting Equity:** `${report.initial_equity:,.2f}`/pair (`${report.initial_equity * len(report.pairs):,.2f}` 4-pair basket)",
        f"- **Workers Used:** `{report.workers_used}` | **Total Wall Time:** `{report.total_elapsed_seconds:.2f}s`",
        f"- **OOS Symbol Specs (USD/lot, USD_JPY derived from OOS median Bid):** {'; '.join(report.spec_notes)}",
        "",
        "## Step 1 — IS Parity Lock (Pre-OOS Gate)",
        "",
        *report.is_parity_lines,
        "",
        "## Law 6 Promotion Gate Scorecard (`$7/lot` Primary, `$0/lot` Ref)",
        "",
        "| Mode / Candidate | IS PF | OOS PF ($7) | OOS PF ($0) | OOS/IS Retention | OOS Net Ret % | OOS Max DD % | Max Consec | Pos Pairs (X/4) | OOS Trades | 2-Yr Trades | Gate Verdict |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for s, mode_key in (
        (report.swing_v71, "swing"),
        (report.scalp_v71, "scalp"),
    ):
        is_pf = IS_PF_BY_MODE[mode_key]  # type: ignore[index]
        is_tr = IS_TRADES_BY_MODE[mode_key]  # type: ignore[index]
        ret_pct, verdict = _gate_verdict(s, is_pf, is_tr)
        lines.append(
            f"| `{s.name}` | {is_pf:.2f} | {_fmt_pf(s.pf_7)} | {_fmt_pf(s.pf_0)} | "
            f"{ret_pct:.1f}% | {s.return_pct_7:+.2f}% | {s.max_dd_pct_7:.2f}% | "
            f"{s.max_consec_7} | {s.pos_pairs_7}/4 | {s.trades} | {s.trades + is_tr} | {verdict} |"
        )
    lines.extend([
        "",
        "*(Note: Law 6 requires PF >= 1.20 @ $7/lot, OOS/IS retention >= 70%, positive pairs >= 3/4, Max DD <= 10.0%, and >= 100 trades.)*",
        "",
        "## Per-Pair & Quarter-by-Quarter OOS Breakdown",
        "",
    ])
    lines.extend(_format_pair_and_quarter_block(report.swing_v71))
    lines.extend(_format_pair_and_quarter_block(report.scalp_v71))

    lines.extend([
        "## Combined Dual-Mode Portfolio, Auto-BE Overlays & V7 Baseline Comparison (OOS)",
        "",
        "| Variant | Mode | Trades | WR % | PF ($7) | PF ($0) | Net PnL ($) | Net Ret % | Max DD % | Max Consec | Avg R | Pos Pairs (X/4) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ])
    for s in (
        report.dual_combined,
        report.swing_v71,
        report.swing_v71_be,
        report.scalp_v71,
        report.scalp_v71_be,
        report.swing_v7_base,
        report.scalp_v7_base,
    ):
        lines.append(
            f"| `{s.name}` | `{s.mode}` | {s.trades} | {s.win_rate * 100:.2f}% | "
            f"{_fmt_pf(s.pf_7)} | {_fmt_pf(s.pf_0)} | ${s.net_pnl_7:+,.2f} | "
            f"{s.return_pct_7:+.2f}% | {s.max_dd_pct_7:.2f}% | {s.max_consec_7} | "
            f"{s.avg_r_7:+.3f}R | {s.pos_pairs_7}/4 |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``python -m tools.eval_v71_oos``."""
    parser = argparse.ArgumentParser(description="Stage 2B-3 IS parity + single sealed OOS gate.")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_BACKTEST_DIR)
    parser.add_argument("--initial-equity", type=float, default=DEFAULT_INITIAL_EQUITY)
    parser.add_argument("--workers", type=int, default=0)
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.workers < 0:
        parser.error("--workers must be >= 0")
    try:
        report = run_oos_evaluation(
            config_path=args.config,
            data_dir=args.data_dir,
            cache_dir=args.cache_dir,
            initial_equity=args.initial_equity,
            workers=args.workers,
        )
        print(format_markdown_report(report))
        return 0
    except (FileNotFoundError, OSError, RuntimeError, TypeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
