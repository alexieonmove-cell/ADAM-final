"""Fast 4-pair In-Sample V7.1 ablation matrix harness (Stage 2B-2).

Strict research discipline (``docs/V71_RULEBOOK.md``):
- Runs strictly inside the In-Sample window (``end_date < 2025-12-13`` UTC); sealed OOS is forbidden.
- Reuses cached Stage 2B-1 IS streams under ``data/backtest/v71_is_<PAIR>_<MODE>.jsonl.gz``.
- Judges all rankings strictly at ``$7/lot`` round-turn commission (``$0/lot`` reference for top 3 only).
- Uses frozen ``core.tpo_profile.build_tpo`` and ``core.resample.aggregate_bars`` with zero lookahead.
"""

from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import Counter
from collections.abc import Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
import copy
from dataclasses import dataclass
from datetime import UTC, date, datetime
import math
from pathlib import Path
import statistics
import sys
import time
from typing import Any, Literal

from core import lifecycle, risk
from core.auction import compute_wilder_atr
from core.resample import aggregate_bars
from core.tpo_profile import build_tpo
from core.types import (
    AccountState,
    Bar,
    BrainState,
    Decision,
    Mode,
    OrderPlan,
    Reject,
    Snapshot,
    SymbolSpec,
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
    EPS,
    BacktestResult,
    DecisionStep,
    DecisionStream,
    ExitOverrideConfig,
    TradeRecord,
    _ActiveIdea,
    _OpenLeg,
    _PendingLimitIdea,
    _apply_exit_overrides_after_bar,
    _apply_target_overrides,
    _check_open_legs_on_m1,
    _close_leg,
    _compute_backtest_metrics,
    _compute_diagnostic_slices,
    _ensure_ascending_m1,
    _finalize_trade,
    load_decision_stream,
    resolve_worker_count,
    simulate_stream,
    validate_oos_guard,
)
from tools.bench_v71_baseline import (
    DEFAULT_IS_END,
    DEFAULT_IS_START,
    DEFAULT_PAIRS,
    compute_max_consecutive_losses,
    compute_realized_drawdown_pct,
    resolve_pair_symbol_spec,
    stream_cache_path,
)
from tools.replay import load_config

RegimeLabel = Literal["balance", "imbalance_up", "imbalance_down", "neutral", "unknown"]
CostMode = Literal["none", "keep_cap", "open_cap"]

# Structural parameters (max 2-3 per lever, zero per-pair magic numbers — Law 5)
COST_MAX_SPREAD_RATIO = 0.12
OPEN_CAP_MAX_SPREAD_PIPS = 2.5
MIN_SL_PIPS_BY_MODE: dict[Mode, float] = {"swing": 12.0, "scalp": 10.0}

TPO_BRACKET_MIN = 30
TPO_WINDOW_BRACKETS_BY_MODE: dict[Mode, int] = {"swing": 48, "scalp": 12}  # 24h / 6h
VA_BALANCE_MIN_OVERLAP = 0.35
VA_BALANCE_MAX_MID_DRIFT = 0.50

MOC_MAX_T1_PROGRESS = 0.50
MOC_T1_R = 1.5
MOC_T2_R = 3.0

SHOCK_ATR_PERIOD = 20
SHOCK_ATR_MULT = 2.5

STAGE1_BE_BUFFER_PIPS = 0.2

# Exact Stage 2B-1 baseline parity gates (at $7/lot, full 4-pair IS window)
STAGE2B1_PARITY: dict[Mode, tuple[int, float, float]] = {
    "swing": (324, 1.01, 0.20),
    "scalp": (644, 0.54, -7.10),
}

SINGLE_LEVER_NAMES: tuple[str, ...] = (
    "A1a_COST_RATIO_KEEP_CAP",
    "A1b_COST_RATIO_OPEN_CAP",
    "A2_REGIME_MIGRATION",
    "A3_ACCEPT_MOC_ENTRY",
    "A4_ATR_SHOCK_GUARD",
    "A5_SESSION_GATE",
    "A6_PORTFOLIO_SCORE_CAP1",
)


@dataclass(frozen=True, slots=True)
class AblationSpec:
    """Declarative configuration for one V7.1 ablation variant."""

    name: str
    cost_mode: CostMode = "none"
    regime_gate: bool = False
    accept_moc: bool = False
    atr_shock_guard: bool = False
    session_gate: bool = False
    portfolio_ccy_dir_cap: int | None = None
    move_t2_be_on_t1_fill: bool = False


@dataclass(frozen=True, slots=True)
class PairMetricsRow:
    """Single-pair summary metrics for one ablation variant."""

    pair: str
    trades: int
    win_rate: float
    profit_factor: float
    net_pnl: float
    return_pct: float
    max_drawdown_pct: float
    mean_r: float
    reject_counts: tuple[tuple[str, int], ...]


@dataclass(frozen=True, slots=True)
class SetupSplit:
    """Rejection vs Acceptance trade count and PF breakdown."""

    rej_trades: int
    rej_pf: float
    rej_pnl: float
    acc_trades: int
    acc_pf: float
    acc_pnl: float


@dataclass(frozen=True, slots=True)
class VariantOutcome:
    """Complete 4-pair result for one ``(mode, variant)`` at ``$7/lot`` (+ optional ``$0`` ref)."""

    name: str
    mode: Mode
    trades: int
    win_rate: float
    profit_factor: float
    net_pnl: float
    return_pct: float
    max_drawdown_pct: float
    max_consec_losses: int
    mean_r: float
    pos_pairs: int
    pairs_improved_vs_a0: int
    pair_rows: tuple[PairMetricsRow, ...]
    setup_split: SetupSplit
    zero_comm_pf: float | None = None
    selected_c5_base: str | None = None


@dataclass(frozen=True, slots=True)
class ModeAblationReport:
    """All ranked ablation outcomes for one trading mode."""

    mode: Mode
    outcomes: tuple[VariantOutcome, ...]
    c5_base_variant: str
    elapsed_seconds: float


@dataclass(frozen=True, slots=True)
class AblationReport:
    """Combined Stage 2B-2 report for Swing and Scalp."""

    pairs: tuple[str, ...]
    start_date: date
    end_date: date
    initial_equity: float
    workers_used: int
    total_elapsed_seconds: float
    mode_reports: tuple[ModeAblationReport, ...]


@dataclass(slots=True)
class _PrecomputedPairData:
    pair: str
    mode: Mode
    stream: DecisionStream
    m1_bars: tuple[M1BidAskBar, ...]
    m1_closes: list[datetime]
    spec: SymbolSpec
    m30_bars: tuple[Bar, ...]
    m30_closes: list[datetime]
    tf_closes: list[datetime]
    tf_ranges: list[float]
    tf_atrs: list[float]


@dataclass(slots=True)
class _PairSimState:
    pair: str
    stream: DecisionStream
    ordered_m1: tuple[M1BidAskBar, ...]
    bid_bars: tuple[Bar, ...]
    m1_open_times: list[datetime]
    m1_close_times: list[datetime]
    spec: SymbolSpec
    cfg: Mapping[str, Any]
    decision_bars_by_mode: dict[Mode, tuple[Bar, ...]]
    decision_closes_by_mode: dict[Mode, list[datetime]]
    window_bars_by_mode: dict[Mode, int]
    steps_by_ts: dict[datetime, list[DecisionStep]]
    equity: float
    peak_equity: float
    max_drawdown_pct: float
    utc_day_start_equity: float
    realized_pnl_utc_today: float
    current_utc_day: date | None
    active_ideas: list[_ActiveIdea]
    pending_limits: list[_PendingLimitIdea]
    closed_trades: list[TradeRecord]
    ideas_generated: int
    risk_rejected: int
    orders_placed: int
    orders_filled: int
    limit_cancelled: int
    reject_reasons: Counter[str]
    cancel_reasons: Counter[str]
    m1_idx: int


def precompute_tpo_brackets(
    m1_bars: Sequence[M1BidAskBar],
    *,
    bracket_min: int = TPO_BRACKET_MIN,
) -> tuple[tuple[Bar, ...], list[datetime]]:
    """Aggregate completed M1 Bid bars into aligned 30-min TPO brackets."""
    ordered = _ensure_ascending_m1(m1_bars)
    if not ordered:
        return ((), [])
    bid_bars = tuple(b.to_bid_bar() for b in ordered)
    m30_bars = aggregate_bars(bid_bars, bracket_min, ordered[-1].close_time_utc)
    return (m30_bars, [b.close_time_utc for b in m30_bars])


def regime_at_bar_close(
    brackets: tuple[tuple[Bar, ...], list[datetime]],
    bar_close_utc: datetime,
    *,
    window_brackets: int,
    bin_atr_div: int,
    tick_size: float,
    value_area_pct: float = 0.70,
    atr_period: int = 14,
) -> RegimeLabel:
    """Classify causal Balance vs Imbalance using two completed rolling TPO windows.

    Strictly uses brackets with ``close_time_utc <= bar_close_utc``.
    """
    m30_bars, m30_closes = brackets
    idx = bisect_right(m30_closes, bar_close_utc) - 1
    needed = 2 * window_brackets
    if idx + 1 < needed:
        return "unknown"

    curr = m30_bars[idx - window_brackets + 1 : idx + 1]
    prev = m30_bars[idx - needed + 1 : idx - window_brackets + 1]
    combined = prev + curr

    atr = compute_wilder_atr(combined, atr_period)
    if atr > 0.0:
        bin_size = max(tick_size, round(atr / bin_atr_div, 10))
    else:
        med_range = statistics.median(b.high - b.low for b in combined)
        if med_range <= 0.0:
            return "unknown"
        bin_size = max(tick_size, round(med_range / bin_atr_div, 10))

    prev_prof = build_tpo(prev, bin_size, value_area_pct)
    curr_prof = build_tpo(curr, bin_size, value_area_pct)

    va_width_prev = max(prev_prof.vah - prev_prof.val, bin_size)
    overlap_lo = max(curr_prof.val, prev_prof.val)
    overlap_hi = min(curr_prof.vah, prev_prof.vah)
    overlap_ratio = max(0.0, overlap_hi - overlap_lo) / va_width_prev

    curr_mid = 0.5 * (curr_prof.vah + curr_prof.val)
    prev_mid = 0.5 * (prev_prof.vah + prev_prof.val)
    mid_drift = curr_mid - prev_mid
    abs_drift_ratio = abs(mid_drift) / va_width_prev
    close_price = m30_bars[idx].close

    if overlap_ratio >= VA_BALANCE_MIN_OVERLAP and abs_drift_ratio <= VA_BALANCE_MAX_MID_DRIFT:
        return "balance"
    if (mid_drift > 0.0 and overlap_ratio < VA_BALANCE_MIN_OVERLAP) or (
        close_price > prev_prof.vah and mid_drift > 0.0
    ):
        return "imbalance_up"
    if (mid_drift < 0.0 and overlap_ratio < VA_BALANCE_MIN_OVERLAP) or (
        close_price < prev_prof.val and mid_drift < 0.0
    ):
        return "imbalance_down"
    return "neutral"


def precompute_decision_tf_atr(
    m1_bars: Sequence[M1BidAskBar],
    *,
    tf_minutes: int,
    atr_period: int = SHOCK_ATR_PERIOD,
) -> tuple[list[datetime], list[float], list[float]]:
    """Precompute causal bar closes, ranges, and Wilder ATR(``atr_period``) on ``tf_minutes``."""
    ordered = _ensure_ascending_m1(m1_bars)
    if not ordered:
        return ([], [], [])
    bid_bars = tuple(b.to_bid_bar() for b in ordered)
    tf_bars = aggregate_bars(bid_bars, tf_minutes, ordered[-1].close_time_utc)
    n = len(tf_bars)
    closes = [b.close_time_utc for b in tf_bars]
    ranges = [b.high - b.low for b in tf_bars]
    atrs = [0.0] * n
    if n <= atr_period:
        return (closes, ranges, atrs)

    trs: list[float] = [0.0] * n
    for i in range(1, n):
        trs[i] = max(
            tf_bars[i].high - tf_bars[i].low,
            abs(tf_bars[i].high - tf_bars[i - 1].close),
            abs(tf_bars[i].low - tf_bars[i - 1].close),
        )
    seed = sum(trs[1 : atr_period + 1]) / atr_period
    atrs[atr_period] = seed
    prev_atr = seed
    for i in range(atr_period + 1, n):
        prev_atr = (prev_atr * (atr_period - 1) + trs[i]) / atr_period
        atrs[i] = prev_atr
    return (closes, ranges, atrs)


def is_atr_shock_at(
    tf_closes: Sequence[datetime],
    tf_ranges: Sequence[float],
    tf_atrs: Sequence[float],
    bar_close_utc: datetime,
    *,
    mult: float = SHOCK_ATR_MULT,
) -> bool:
    """Return True if signal bar ``t`` or prior bar ``t-1`` exceeds ``mult * prior Wilder ATR``."""
    idx = bisect_right(tf_closes, bar_close_utc) - 1
    if idx < 1:
        return False
    for check_idx in (idx, idx - 1):
        prior_idx = check_idx - 1
        if prior_idx >= 0:
            prior_atr = tf_atrs[prior_idx]
            if prior_atr > 0.0 and tf_ranges[check_idx] > mult * prior_atr:
                return True
    return False


def transform_acceptance_moc_plan(
    plan: OrderPlan,
    *,
    bid_c: float,
    ask_c: float,
    max_t1_progress: float = MOC_MAX_T1_PROGRESS,
    t1_r: float = MOC_T1_R,
    t2_r: float = MOC_T2_R,
) -> OrderPlan | None:
    """Convert an Acceptance plan into a Market-on-Close order at live Bid/Ask close.

    Returns ``None`` if price already crossed SL or moved beyond ``max_t1_progress`` toward T1.
    """
    if plan.side == "long":
        moc_entry = float(ask_c)
        if moc_entry <= plan.stop:
            return None
        planned_t1_dist = plan.t1 - plan.entry
        if planned_t1_dist <= EPS:
            return None
        if (moc_entry - plan.entry) > max_t1_progress * planned_t1_dist + EPS:
            return None
        sl_dist = moc_entry - plan.stop
        new_t1 = moc_entry + t1_r * sl_dist
        new_t2 = moc_entry + t2_r * sl_dist
    else:
        moc_entry = float(bid_c)
        if moc_entry >= plan.stop:
            return None
        planned_t1_dist = plan.entry - plan.t1
        if planned_t1_dist <= EPS:
            return None
        if (plan.entry - moc_entry) > max_t1_progress * planned_t1_dist + EPS:
            return None
        sl_dist = plan.stop - moc_entry
        new_t1 = moc_entry - t1_r * sl_dist
        new_t2 = moc_entry - t2_r * sl_dist

    if sl_dist <= EPS:
        return None
    return OrderPlan(
        pair=plan.pair,
        mode=plan.mode,
        setup=plan.setup,
        side=plan.side,
        edge=plan.edge,
        order_type="market",
        bar_close_utc=plan.bar_close_utc,
        entry=moc_entry,
        stop=plan.stop,
        t1=new_t1,
        t2=new_t2,
        r_distance=sl_dist,
        score=plan.score,
        limit_ttl_bars=None,
    )


def session_allows(mode: Mode, bar_close_utc: datetime) -> bool:
    """Apply A5 UTC session gate: Swing ``[00:00, 16:00)``, Scalp ``[07:00, 16:30]``."""
    utc_dt = bar_close_utc.astimezone(UTC)
    if mode == "swing":
        return utc_dt.hour < 16
    minutes = utc_dt.hour * 60 + utc_dt.minute
    return 7 * 60 <= minutes <= 16 * 60 + 30


def currency_direction_tags(pair: str, side: str) -> tuple[tuple[str, int], tuple[str, int]]:
    """Return signed currency exposure tags for ``pair`` and trade ``side``."""
    clean = validate_pair(pair)
    base, quote = clean.split("_", 1)
    if side == "long":
        return ((base, 1), (quote, -1))
    if side == "short":
        return ((base, -1), (quote, 1))
    raise ValueError(f"Unsupported side {side!r}")


def _effective_config_for_spec(
    base_cfg: Mapping[str, Any],
    spec: AblationSpec,
) -> dict[str, Any]:
    cfg = copy.deepcopy(dict(base_cfg))
    if spec.cost_mode == "open_cap":
        cfg["risk"]["max_spread_pips"] = OPEN_CAP_MAX_SPREAD_PIPS
    return cfg


def apply_ablation_to_stream(
    stream: DecisionStream,
    m1_bars: Sequence[M1BidAskBar],
    base_cfg: Mapping[str, Any],
    spec: AblationSpec,
    *,
    tpo_brackets: tuple[tuple[Bar, ...], list[datetime]] | None = None,
    tf_atr: tuple[list[datetime], list[float], list[float]] | None = None,
    m1_closes: list[datetime] | None = None,
) -> tuple[DecisionStream, dict[str, Any]]:
    """Apply causal entry/filter ablation rules to one ``DecisionStream``."""
    eff_cfg = _effective_config_for_spec(base_cfg, spec)
    ordered_m1 = _ensure_ascending_m1(m1_bars)
    closes = (
        [b.close_time_utc for b in ordered_m1] if m1_closes is None else m1_closes
    )

    is_noop = (
        spec.cost_mode == "none"
        and not spec.regime_gate
        and not spec.accept_moc
        and not spec.atr_shock_guard
        and not spec.session_gate
    )
    if is_noop:
        return (stream, eff_cfg)

    mode = stream.modes[0]
    brackets = (
        precompute_tpo_brackets(ordered_m1)
        if spec.regime_gate and tpo_brackets is None
        else tpo_brackets
    )
    atr_data = (
        precompute_decision_tf_atr(
            ordered_m1,
            tf_minutes=int(base_cfg[mode]["decision_tf_min"]),
            atr_period=SHOCK_ATR_PERIOD,
        )
        if spec.atr_shock_guard and tf_atr is None
        else tf_atr
    )
    bin_atr_div = int(base_cfg["profile"]["bin_atr_div"])
    va_pct = float(base_cfg["profile"]["value_area_pct"])
    window_brackets = TPO_WINDOW_BRACKETS_BY_MODE[mode]
    min_sl_pips = MIN_SL_PIPS_BY_MODE[mode]

    new_steps: list[DecisionStep] = []
    for step in stream.steps:
        if not isinstance(step.decision, OrderPlan):
            new_steps.append(step)
            continue

        plan = step.decision
        rej_reason: str | None = None

        if spec.session_gate and not session_allows(step.mode, step.bar_close_utc):
            rej_reason = "ABLA_SESSION_GATE"

        if rej_reason is None and spec.atr_shock_guard and plan.setup == "rejection":
            assert atr_data is not None
            if is_atr_shock_at(
                atr_data[0],
                atr_data[1],
                atr_data[2],
                step.bar_close_utc,
                mult=SHOCK_ATR_MULT,
            ):
                rej_reason = "ABLA_ATR_SHOCK"

        if rej_reason is None and spec.regime_gate:
            assert brackets is not None
            regime = regime_at_bar_close(
                brackets,
                step.bar_close_utc,
                window_brackets=window_brackets,
                bin_atr_div=bin_atr_div,
                tick_size=stream.tick_size,
                value_area_pct=va_pct,
            )
            if plan.setup == "rejection":
                if regime != "balance":
                    rej_reason = "ABLA_REGIME_NOT_BALANCE"
            else:
                if not (
                    (regime == "imbalance_up" and plan.side == "long")
                    or (regime == "imbalance_down" and plan.side == "short")
                ):
                    rej_reason = "ABLA_REGIME_NOT_ALIGNED"

        if rej_reason is None and spec.accept_moc and plan.setup == "acceptance":
            m1_pos = bisect_right(closes, step.bar_close_utc) - 1
            if m1_pos < 0:
                rej_reason = "ABLA_NO_M1_FILL"
            else:
                bar = ordered_m1[m1_pos]
                moc_plan = transform_acceptance_moc_plan(
                    plan,
                    bid_c=bar.bid_c,
                    ask_c=bar.ask_c,
                )
                if moc_plan is None:
                    rej_reason = "ABLA_MOC_SKIP"
                else:
                    plan = moc_plan

        if rej_reason is None and spec.cost_mode in ("keep_cap", "open_cap"):
            sl_pips = abs(plan.entry - plan.stop) / stream.pip_size
            spread_pips = step.spread / stream.pip_size
            if sl_pips < min_sl_pips - EPS:
                rej_reason = "ABLA_MIN_SL"
            elif (spread_pips / sl_pips) > COST_MAX_SPREAD_RATIO + EPS:
                rej_reason = "ABLA_COST_RATIO"

        if rej_reason is not None:
            decision: Decision = Reject(
                pair=stream.pair,
                mode=step.mode,
                bar_close_utc=step.bar_close_utc,
                reason=rej_reason,
            )
            new_steps.append(
                DecisionStep(
                    mode=step.mode,
                    bar_close_utc=step.bar_close_utc,
                    spread=step.spread,
                    is_frozen=step.is_frozen,
                    decision=decision,
                )
            )
        else:
            new_steps.append(
                DecisionStep(
                    mode=step.mode,
                    bar_close_utc=step.bar_close_utc,
                    spread=step.spread,
                    is_frozen=step.is_frozen,
                    decision=plan,
                )
            )

    transformed = DecisionStream(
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
    return (transformed, eff_cfg)


def _init_pair_sim_state(
    stream: DecisionStream,
    m1_bars: Sequence[M1BidAskBar],
    spec: SymbolSpec,
    cfg: Mapping[str, Any],
    initial_equity: float,
) -> _PairSimState:
    ordered_m1 = _ensure_ascending_m1(m1_bars)
    bid_bars = tuple(b.to_bid_bar() for b in ordered_m1)
    m1_open_times = [b.open_time_utc for b in ordered_m1]
    m1_close_times = [b.close_time_utc for b in ordered_m1]
    end_now_utc = m1_close_times[-1] if m1_close_times else None

    decision_bars_by_mode: dict[Mode, tuple[Bar, ...]] = {}
    decision_closes_by_mode: dict[Mode, list[datetime]] = {}
    window_bars_by_mode: dict[Mode, int] = {}
    if end_now_utc is not None:
        for m in stream.modes:
            tf = int(cfg[m]["decision_tf_min"])
            wb = int(cfg[m]["window_bars"])
            dbars = aggregate_bars(bid_bars, tf, end_now_utc)
            decision_bars_by_mode[m] = dbars
            decision_closes_by_mode[m] = [b.close_time_utc for b in dbars]
            window_bars_by_mode[m] = wb

    steps_by_ts: dict[datetime, list[DecisionStep]] = {}
    for st in stream.steps:
        steps_by_ts.setdefault(st.bar_close_utc, []).append(st)

    eq = float(initial_equity)
    return _PairSimState(
        pair=stream.pair,
        stream=stream,
        ordered_m1=ordered_m1,
        bid_bars=bid_bars,
        m1_open_times=m1_open_times,
        m1_close_times=m1_close_times,
        spec=spec,
        cfg=cfg,
        decision_bars_by_mode=decision_bars_by_mode,
        decision_closes_by_mode=decision_closes_by_mode,
        window_bars_by_mode=window_bars_by_mode,
        steps_by_ts=steps_by_ts,
        equity=eq,
        peak_equity=eq,
        max_drawdown_pct=0.0,
        utc_day_start_equity=eq,
        realized_pnl_utc_today=0.0,
        current_utc_day=None,
        active_ideas=[],
        pending_limits=[],
        closed_trades=[],
        ideas_generated=0,
        risk_rejected=0,
        orders_placed=0,
        orders_filled=0,
        limit_cancelled=0,
        reject_reasons=Counter(),
        cancel_reasons=Counter(),
        m1_idx=0,
    )


def _update_pair_dd(st: _PairSimState, mark_eq: float) -> None:
    if mark_eq > st.peak_equity:
        st.peak_equity = mark_eq
    elif st.peak_equity > 0.0:
        dd = ((st.peak_equity - mark_eq) / st.peak_equity) * 100.0
        if dd > st.max_drawdown_pct:
            st.max_drawdown_pct = dd


def _roll_pair_utc_day(st: _PairSimState, dt_day: date) -> None:
    if st.current_utc_day is None:
        st.current_utc_day = dt_day
    elif dt_day > st.current_utc_day:
        st.current_utc_day = dt_day
        st.utc_day_start_equity = st.equity
        st.realized_pnl_utc_today = 0.0


def _open_pair_active_idea(
    st: _PairSimState,
    *,
    idea_id: str,
    plan: OrderPlan,
    sized: Any,
    entry_price: float,
    entry_time_utc: datetime,
    opened_bar_utc: datetime,
    stop_price: float,
    t1_price: float,
    t2_price: float,
    spread: float,
    commission_per_lot: float,
) -> _ActiveIdea:
    entry_comm = 0.5 * commission_per_lot * (sized.lot_t1 + sized.lot_t2)
    st.equity -= entry_comm
    st.realized_pnl_utc_today -= entry_comm
    st.orders_filled += 1
    rel_vol = float(dict(plan.score.raw_metrics).get("rel_volume", 0.0))
    return _ActiveIdea(
        idea_id=idea_id,
        pair=plan.pair,
        mode=plan.mode,
        setup=plan.setup,
        side=plan.side,
        edge=plan.edge,
        order_type=plan.order_type,
        signal_bar_utc=plan.bar_close_utc,
        entry_time_utc=entry_time_utc,
        opened_bar_utc=opened_bar_utc,
        bars_held=0,
        initial_risk_pct=sized.total_risk_pct,
        risk_money=sized.risk_money,
        r_distance=plan.r_distance,
        entry=entry_price,
        stop=stop_price,
        t1=t1_price,
        t2=t2_price,
        score_total=plan.score.total,
        raw_rel_volume=rel_vol,
        spread=spread,
        basis=0.0,
        t1_leg=_OpenLeg("T1", sized.lot_t1, entry_price, stop_price, t1_price),
        t2_leg=_OpenLeg("T2", sized.lot_t2, entry_price, stop_price, t2_price),
        entry_commission=entry_comm,
    )


def _advance_pair_m1_to(
    st: _PairSimState,
    cutoff_utc: datetime,
    *,
    commission_per_lot: float,
    exit_override: ExitOverrideConfig | None,
) -> None:
    n_m1 = len(st.ordered_m1)
    while st.m1_idx < n_m1 and st.ordered_m1[st.m1_idx].close_time_utc <= cutoff_utc:
        m1 = st.ordered_m1[st.m1_idx]
        _roll_pair_utc_day(st, m1.open_time_utc.astimezone(UTC).date())

        still_active: list[_ActiveIdea] = []
        for idea in st.active_ideas:
            delta = _check_open_legs_on_m1(
                idea, m1, st.spec, commission_per_lot, just_entered=False
            )
            if delta != 0.0:
                st.equity += delta
                st.realized_pnl_utc_today += delta
            if (
                idea.t1_leg.exit_time_utc is not None
                and idea.t2_leg.exit_time_utc is not None
            ):
                st.closed_trades.append(_finalize_trade(idea))
            else:
                _apply_exit_overrides_after_bar(idea, m1, st.spec, exit_override)
                still_active.append(idea)
        st.active_ideas[:] = still_active

        if st.pending_limits:
            remaining_limits: list[_PendingLimitIdea] = []
            for lim in st.pending_limits:
                if m1.open_time_utc < lim.placed_bar_utc:
                    remaining_limits.append(lim)
                    continue
                filled = False
                fill_price = 0.0
                if lim.side == "long":
                    if m1.ask_l <= lim.entry:
                        filled = True
                        fill_price = min(m1.ask_o, lim.entry)
                else:
                    if m1.bid_h >= lim.entry:
                        filled = True
                        fill_price = max(m1.bid_o, lim.entry)
                if not filled:
                    remaining_limits.append(lim)
                    continue

                from core.types import ScoreResult, SizedOrderPlan

                lim_plan = OrderPlan(
                    pair=lim.pair,
                    mode=lim.mode,
                    setup=lim.setup,
                    side=lim.side,
                    edge=lim.edge,
                    order_type="limit",
                    bar_close_utc=lim.placed_bar_utc,
                    entry=lim.entry,
                    stop=lim.stop,
                    t1=lim.t1,
                    t2=lim.t2,
                    r_distance=lim.r_distance,
                    score=ScoreResult(
                        total=lim.score_total,
                        factors=(),
                        weighted_points=(),
                        raw_metrics=(("rel_volume", lim.raw_rel_volume),),
                    ),
                    limit_ttl_bars=lim.ttl_bars,
                )
                lim_sized = SizedOrderPlan(
                    plan=lim_plan,
                    total_risk_pct=lim.risk_pct,
                    risk_money=lim.risk_money,
                    lot_t1=lim.lot_t1,
                    lot_t2=lim.lot_t2,
                )
                new_idea = _open_pair_active_idea(
                    st,
                    idea_id=lim.idea_id,
                    plan=lim_plan,
                    sized=lim_sized,
                    entry_price=fill_price,
                    entry_time_utc=m1.close_time_utc,
                    opened_bar_utc=lim.placed_bar_utc,
                    stop_price=lim.stop,
                    t1_price=lim.t1,
                    t2_price=lim.t2,
                    spread=lim.spread,
                    commission_per_lot=commission_per_lot,
                )
                delta = _check_open_legs_on_m1(
                    new_idea, m1, st.spec, commission_per_lot, just_entered=True
                )
                if delta != 0.0:
                    st.equity += delta
                    st.realized_pnl_utc_today += delta
                if (
                    new_idea.t1_leg.exit_time_utc is not None
                    and new_idea.t2_leg.exit_time_utc is not None
                ):
                    st.closed_trades.append(_finalize_trade(new_idea))
                else:
                    _apply_exit_overrides_after_bar(new_idea, m1, st.spec, exit_override)
                    st.active_ideas.append(new_idea)
            st.pending_limits[:] = remaining_limits

        _update_pair_dd(st, st.equity)
        st.m1_idx += 1


def _run_pair_lifecycle_step(
    st: _PairSimState,
    step: DecisionStep,
    *,
    commission_per_lot: float,
) -> tuple[float, float, int]:
    _roll_pair_utc_day(st, step.bar_close_utc.astimezone(UTC).date())
    mark_idx = st.m1_idx - 1
    mark_bid = st.ordered_m1[mark_idx].bid_c if mark_idx >= 0 else 0.0
    mark_ask = st.ordered_m1[mark_idx].ask_c if mark_idx >= 0 else 0.0

    for idea in st.active_ideas:
        if idea.mode == step.mode:
            idea.bars_held += 1
    for lim in st.pending_limits:
        if lim.mode == step.mode:
            lim.bars_elapsed += 1

    if st.active_ideas or st.pending_limits:
        has_mode_pending = any(lim.mode == step.mode for lim in st.pending_limits)
        if has_mode_pending and step.mode in st.decision_closes_by_mode:
            d_closes = st.decision_closes_by_mode[step.mode]
            d_idx = bisect_right(d_closes, step.bar_close_utc) - 1
            if d_idx >= 0:
                win_idx = max(0, d_idx - st.window_bars_by_mode[step.mode] + 1)
                win_open = st.decision_bars_by_mode[step.mode][win_idx].open_time_utc
                from bisect import bisect_left

                lo = bisect_left(st.m1_open_times, win_open)
                hi = bisect_right(st.m1_close_times, step.bar_close_utc)
                lc_m1s = st.bid_bars[lo:hi]
            else:
                lc_m1s = ()
        else:
            lc_m1s = ()

        lc_snap = Snapshot(
            pair=st.pair,
            mode=step.mode,
            now_utc=step.bar_close_utc,
            m1_bars=lc_m1s,
            spread=step.spread,
            tick_size=st.spec.tick_size,
            pip_size=st.spec.pip_size,
        )
        lc_state = BrainState(is_frozen=step.is_frozen, last_bar_utc=step.bar_close_utc)
        actions = lifecycle.check_exits(
            tuple(idea.to_open_trade() for idea in st.active_ideas),
            tuple(lim.to_pending_order() for lim in st.pending_limits),
            lc_snap,
            lc_state,
            st.cfg,
        )
        if actions:
            close_actions = {a.idea_id: a.reason for a in actions if a.action == "close_market"}
            cancel_actions = {a.idea_id: a.reason for a in actions if a.action == "cancel_limit"}
            if close_actions:
                kept_active: list[_ActiveIdea] = []
                for idea in st.active_ideas:
                    reason = close_actions.get(idea.idea_id)
                    if reason is None:
                        kept_active.append(idea)
                        continue
                    exit_p = mark_bid if idea.side == "long" else mark_ask
                    for leg in (idea.t1_leg, idea.t2_leg):
                        if leg.exit_time_utc is None:
                            delta = _close_leg(
                                idea,
                                leg,
                                exit_price=exit_p,
                                exit_time_utc=step.bar_close_utc,
                                exit_reason=reason,
                                spec=st.spec,
                                commission_per_lot=commission_per_lot,
                            )
                            st.equity += delta
                            st.realized_pnl_utc_today += delta
                    st.closed_trades.append(_finalize_trade(idea))
                st.active_ideas[:] = kept_active
            if cancel_actions:
                kept_limits: list[_PendingLimitIdea] = []
                for lim in st.pending_limits:
                    reason = cancel_actions.get(lim.idea_id)
                    if reason is None:
                        kept_limits.append(lim)
                        continue
                    st.limit_cancelled += 1
                    st.cancel_reasons[reason] += 1
                st.pending_limits[:] = kept_limits

    return (mark_bid, mark_ask, mark_idx)


def _portfolio_ccy_dir_counts(states: Sequence[_PairSimState]) -> Counter[tuple[str, int]]:
    counts: Counter[tuple[str, int]] = Counter()
    for st in states:
        for idea in st.active_ideas:
            for tag in currency_direction_tags(idea.pair, idea.side):
                counts[tag] += 1
        for lim in st.pending_limits:
            for tag in currency_direction_tags(lim.pair, lim.side):
                counts[tag] += 1
    return counts


def simulate_portfolio_stream(
    pair_inputs: Mapping[str, tuple[DecisionStream, Sequence[M1BidAskBar], SymbolSpec, Mapping[str, Any]]],
    *,
    initial_equity: float = DEFAULT_INITIAL_EQUITY,
    commission_per_lot: float = 7.0,
    max_per_currency_dir: int | None = None,
    exit_override: ExitOverrideConfig | None = None,
) -> dict[str, BacktestResult]:
    """Chronologically replay multiple pairs with optional score-ranked directed currency cap."""
    pair_order = list(pair_inputs.keys())
    states_by_pair: dict[str, _PairSimState] = {}
    all_ts_set: set[datetime] = set()
    for pair in pair_order:
        stream, m1_bars, spec, cfg = pair_inputs[pair]
        st = _init_pair_sim_state(stream, m1_bars, spec, cfg, initial_equity)
        states_by_pair[pair] = st
        all_ts_set.update(st.steps_by_ts.keys())

    states_list = [states_by_pair[p] for p in pair_order]
    pair_rank = {p: idx for idx, p in enumerate(pair_order)}
    all_ts = sorted(all_ts_set)

    for ts in all_ts:
        # 1. Advance ALL pairs' M1 bars up to ts so exits/fills free slots before new signals
        for st in states_list:
            _advance_pair_m1_to(
                st,
                ts,
                commission_per_lot=commission_per_lot,
                exit_override=exit_override,
            )

        # 2. Run lifecycle checks on pairs having a decision step at ts
        marks: dict[tuple[str, int], tuple[float, float, int]] = {}
        pending_candidates: list[tuple[float, int, str, DecisionStep, OrderPlan, int]] = []
        active_pair_marks: list[tuple[_PairSimState, float, float, int]] = []

        for st in states_list:
            step_list = st.steps_by_ts.get(ts)
            if not step_list:
                continue
            for s_idx, step in enumerate(step_list):
                m_bid, m_ask, m_idx = _run_pair_lifecycle_step(
                    st, step, commission_per_lot=commission_per_lot
                )
                marks[(st.pair, s_idx)] = (m_bid, m_ask, m_idx)
                active_pair_marks.append((st, m_bid, m_ask, m_idx))
                if isinstance(step.decision, OrderPlan):
                    pending_candidates.append(
                        (
                            -step.decision.score.total,
                            pair_rank[st.pair],
                            st.pair,
                            step,
                            step.decision,
                            s_idx,
                        )
                    )

        # 3. Rank simultaneous OrderPlans by Confluence Score descending (tie: pair order)
        if pending_candidates:
            pending_candidates.sort(key=lambda item: (item[0], item[1], item[5]))
            for _, _, pair, step, plan, s_idx in pending_candidates:
                st = states_by_pair[pair]
                st.ideas_generated += 1

                if max_per_currency_dir is not None:
                    ccy_counts = _portfolio_ccy_dir_counts(states_list)
                    tags = currency_direction_tags(pair, plan.side)
                    if any(ccy_counts[tag] >= max_per_currency_dir for tag in tags):
                        st.risk_rejected += 1
                        st.reject_reasons["PORTFOLIO_CCY_DIR_CAP"] += 1
                        continue

                mark_bid, mark_ask, mark_idx = marks[(pair, s_idx)]
                floating_pnl = (
                    sum(idea.floating_pnl(mark_bid, mark_ask, st.spec) for idea in st.active_ideas)
                    if mark_idx >= 0
                    else 0.0
                )
                account = AccountState(
                    equity=max(0.0, st.equity),
                    utc_day_start_equity=st.utc_day_start_equity,
                    realized_pnl_utc_today=st.realized_pnl_utc_today,
                    floating_pnl=floating_pnl,
                )
                risk_decision = risk.approve(
                    plan,
                    account,
                    tuple(idea.to_open_trade() for idea in st.active_ideas),
                    tuple(lim.to_pending_order() for lim in st.pending_limits),
                    st.spec,
                    st.cfg,
                    live_spread=step.spread,
                )
                if isinstance(risk_decision, Reject):
                    st.risk_rejected += 1
                    st.reject_reasons[risk_decision.reason] += 1
                    continue

                sized = risk_decision
                st.orders_placed += 1
                idea_id = f"V7_{step.mode}_{st.orders_placed}"
                t1_p, t2_p = _apply_target_overrides(
                    entry=plan.entry,
                    stop=plan.stop,
                    t1=plan.t1,
                    t2=plan.t2,
                    side=plan.side,
                    exit_override=exit_override,
                )
                if plan.order_type == "market":
                    st.active_ideas.append(
                        _open_pair_active_idea(
                            st,
                            idea_id=idea_id,
                            plan=plan,
                            sized=sized,
                            entry_price=plan.entry,
                            entry_time_utc=step.bar_close_utc,
                            opened_bar_utc=step.bar_close_utc,
                            stop_price=plan.stop,
                            t1_price=t1_p,
                            t2_price=t2_p,
                            spread=step.spread,
                            commission_per_lot=commission_per_lot,
                        )
                    )
                else:
                    ttl = (
                        int(st.cfg[step.mode]["accept_limit_ttl_bars"])
                        if plan.limit_ttl_bars is None
                        else plan.limit_ttl_bars
                    )
                    rel_vol = float(dict(plan.score.raw_metrics).get("rel_volume", 0.0))
                    st.pending_limits.append(
                        _PendingLimitIdea(
                            idea_id=idea_id,
                            pair=plan.pair,
                            mode=plan.mode,
                            setup=plan.setup,
                            side=plan.side,
                            edge=plan.edge,
                            placed_bar_utc=step.bar_close_utc,
                            bars_elapsed=0,
                            ttl_bars=ttl,
                            entry=plan.entry,
                            stop=plan.stop,
                            t1=t1_p,
                            t2=t2_p,
                            r_distance=plan.r_distance,
                            lot_t1=sized.lot_t1,
                            lot_t2=sized.lot_t2,
                            risk_pct=sized.total_risk_pct,
                            risk_money=sized.risk_money,
                            score_total=plan.score.total,
                            raw_rel_volume=rel_vol,
                            spread=step.spread,
                            basis=0.0,
                        )
                    )

        # 4. Mark-to-market drawdown check for pairs stepping at ts
        for st, mark_bid, mark_ask, mark_idx in active_pair_marks:
            if mark_idx >= 0 and st.active_ideas:
                fl = sum(
                    idea.floating_pnl(mark_bid, mark_ask, st.spec) for idea in st.active_ideas
                )
                _update_pair_dd(st, st.equity + fl)
            else:
                _update_pair_dd(st, st.equity)

    results: dict[str, BacktestResult] = {}
    for pair in pair_order:
        st = states_by_pair[pair]
        metrics = _compute_backtest_metrics(
            st.closed_trades,
            ideas_generated=st.ideas_generated,
            risk_rejected=st.risk_rejected,
            orders_placed=st.orders_placed,
            orders_filled=st.orders_filled,
            limit_cancelled=st.limit_cancelled,
            initial_equity=float(initial_equity),
            final_equity=st.equity,
            max_drawdown_pct=st.max_drawdown_pct,
        )
        results[pair] = BacktestResult(
            pair=st.pair,
            modes=st.stream.modes,
            start_date=st.stream.start_date,
            end_date=st.stream.end_date,
            initial_equity=float(initial_equity),
            final_equity=st.equity,
            commission_per_lot=float(commission_per_lot),
            metrics=metrics,
            slices=_compute_diagnostic_slices(st.closed_trades),
            trades=tuple(st.closed_trades),
            reject_reason_counts=tuple(sorted(st.reject_reasons.items())),
            cancel_reason_counts=tuple(sorted(st.cancel_reasons.items())),
        )
    return results


def _profit_factor(trades: Sequence[TradeRecord]) -> float:
    gw = sum(t.net_pnl for t in trades if t.net_pnl > 0.0)
    gl = abs(sum(t.net_pnl for t in trades if t.net_pnl <= 0.0))
    if gl > 0.0:
        return gw / gl
    return math.inf if gw > 0.0 else 0.0


def _build_variant_outcome(
    spec: AblationSpec,
    mode: Mode,
    pairs: Sequence[str],
    results_by_pair: Mapping[str, BacktestResult],
    initial_equity: float,
    a0_rows: Mapping[str, PairMetricsRow] | None,
    *,
    selected_c5_base: str | None = None,
) -> VariantOutcome:
    pair_rows: list[PairMetricsRow] = []
    all_trades: list[TradeRecord] = []
    basket_net = 0.0
    pos_pairs = 0
    improved_pairs = 0

    for pair in pairs:
        res = results_by_pair[pair]
        eq_delta = res.final_equity - res.initial_equity
        basket_net += eq_delta
        if eq_delta > 0.0:
            pos_pairs += 1
        all_trades.extend(res.trades)
        row = PairMetricsRow(
            pair=pair,
            trades=res.metrics.trades_closed,
            win_rate=res.metrics.win_rate,
            profit_factor=res.metrics.profit_factor,
            net_pnl=eq_delta,
            return_pct=res.metrics.return_pct,
            max_drawdown_pct=res.metrics.max_drawdown_pct,
            mean_r=res.metrics.mean_r,
            reject_counts=res.reject_reason_counts,
        )
        pair_rows.append(row)
        if a0_rows is not None and row.trades > 0:
            base = a0_rows[pair]
            if (
                row.profit_factor > base.profit_factor + 1e-9
                or row.mean_r > base.mean_r + 1e-9
            ):
                improved_pairs += 1

    n_trades = len(all_trades)
    wins = sum(1 for t in all_trades if t.net_pnl > 0.0)
    wr = (wins / n_trades) if n_trades > 0 else 0.0
    pf = _profit_factor(all_trades)
    mean_r = (sum(t.net_r for t in all_trades) / n_trades) if n_trades > 0 else 0.0
    basket_start = initial_equity * len(pairs)
    ret_pct = (basket_net / basket_start * 100.0) if basket_start > 0.0 else 0.0
    basket_dd = compute_realized_drawdown_pct(all_trades, basket_start)
    max_cl = compute_max_consecutive_losses(all_trades)

    rej_trades = [t for t in all_trades if t.setup == "rejection"]
    acc_trades = [t for t in all_trades if t.setup == "acceptance"]
    split = SetupSplit(
        rej_trades=len(rej_trades),
        rej_pf=_profit_factor(rej_trades),
        rej_pnl=sum(t.net_pnl for t in rej_trades),
        acc_trades=len(acc_trades),
        acc_pf=_profit_factor(acc_trades),
        acc_pnl=sum(t.net_pnl for t in acc_trades),
    )

    return VariantOutcome(
        name=spec.name,
        mode=mode,
        trades=n_trades,
        win_rate=wr,
        profit_factor=pf,
        net_pnl=basket_net,
        return_pct=ret_pct,
        max_drawdown_pct=basket_dd,
        max_consec_losses=max_cl,
        mean_r=mean_r,
        pos_pairs=pos_pairs,
        pairs_improved_vs_a0=improved_pairs,
        pair_rows=tuple(pair_rows),
        setup_split=split,
        selected_c5_base=selected_c5_base,
    )


def _evaluate_spec(
    spec: AblationSpec,
    precomputed: Mapping[str, _PrecomputedPairData],
    pairs: Sequence[str],
    base_cfg: Mapping[str, Any],
    initial_equity: float,
    commission_per_lot: float,
) -> dict[str, BacktestResult]:
    exit_override = (
        ExitOverrideConfig(
            move_t2_be_on_t1_fill=True,
            be_buffer_pips=STAGE1_BE_BUFFER_PIPS,
        )
        if spec.move_t2_be_on_t1_fill
        else ExitOverrideConfig()
    )

    transformed_inputs: dict[
        str, tuple[DecisionStream, Sequence[M1BidAskBar], SymbolSpec, Mapping[str, Any]]
    ] = {}
    for pair in pairs:
        pd = precomputed[pair]
        t_stream, eff_cfg = apply_ablation_to_stream(
            pd.stream,
            pd.m1_bars,
            base_cfg,
            spec,
            tpo_brackets=(pd.m30_bars, pd.m30_closes),
            tf_atr=(pd.tf_closes, pd.tf_ranges, pd.tf_atrs),
            m1_closes=pd.m1_closes,
        )
        transformed_inputs[pair] = (t_stream, pd.m1_bars, pd.spec, eff_cfg)

    if spec.portfolio_ccy_dir_cap is not None:
        return simulate_portfolio_stream(
            transformed_inputs,
            initial_equity=initial_equity,
            commission_per_lot=commission_per_lot,
            max_per_currency_dir=spec.portfolio_ccy_dir_cap,
            exit_override=exit_override,
        )

    out: dict[str, BacktestResult] = {}
    for pair in pairs:
        t_stream, m1_bars, sym_spec, eff_cfg = transformed_inputs[pair]
        out[pair] = simulate_stream(
            t_stream,
            m1_bars,
            eff_cfg,
            symbol_spec=sym_spec,
            initial_equity=initial_equity,
            commission_per_lot=commission_per_lot,
            exit_override=exit_override,
        )
    return out


def _pf_sort_key(outcome: VariantOutcome) -> tuple[float, float, float]:
    pf = 1e9 if math.isinf(outcome.profit_factor) else outcome.profit_factor
    return (pf if outcome.trades > 0 else -1.0, outcome.return_pct, -outcome.max_drawdown_pct)


def _run_mode_worker(
    task: tuple[Mode, tuple[str, ...], Path, Path, Path, date, date, float],
) -> ModeAblationReport:
    """Top-level picklable worker executing all Stage 2B-2 variants for one mode."""
    mode, pairs, data_dir, config_path, cache_dir, start_date, end_date, initial_equity = task
    validate_oos_guard(end_date, allow_oos=False)
    t0 = time.perf_counter()
    base_cfg = load_config(config_path)
    tf_min = int(base_cfg[mode]["decision_tf_min"])

    precomputed: dict[str, _PrecomputedPairData] = {}
    for pair in pairs:
        m1_bars, _ = load_date_range(data_dir, pair, start_date, end_date)
        ordered_m1 = _ensure_ascending_m1(m1_bars)
        sym_spec = resolve_pair_symbol_spec(pair, ordered_m1)
        sp = stream_cache_path(cache_dir, pair, mode, start_date=start_date, end_date=end_date)
        stream = load_decision_stream(
            sp,
            expected_config=base_cfg,
            expected_pair=pair,
            expected_modes=(mode,),
            expected_start_date=start_date,
            expected_end_date=end_date,
            expected_tick_size=sym_spec.tick_size,
            expected_pip_size=sym_spec.pip_size,
            expected_m1_count=len(ordered_m1),
        )
        m30_bars, m30_closes = precompute_tpo_brackets(ordered_m1)
        tf_closes, tf_ranges, tf_atrs = precompute_decision_tf_atr(
            ordered_m1, tf_minutes=tf_min, atr_period=SHOCK_ATR_PERIOD
        )
        precomputed[pair] = _PrecomputedPairData(
            pair=pair,
            mode=mode,
            stream=stream,
            m1_bars=ordered_m1,
            m1_closes=[b.close_time_utc for b in ordered_m1],
            spec=sym_spec,
            m30_bars=m30_bars,
            m30_closes=m30_closes,
            tf_closes=tf_closes,
            tf_ranges=tf_ranges,
            tf_atrs=tf_atrs,
        )

    spec_map: dict[str, AblationSpec] = {}
    outcomes_by_name: dict[str, VariantOutcome] = {}

    # A0_BASELINE first (verify Stage 2B-1 parity strictly on full 4-pair IS window)
    a0_spec = AblationSpec(name="A0_BASELINE")
    spec_map[a0_spec.name] = a0_spec
    a0_res = _evaluate_spec(a0_spec, precomputed, pairs, base_cfg, initial_equity, 7.0)
    a0_out = _build_variant_outcome(a0_spec, mode, pairs, a0_res, initial_equity, None)
    outcomes_by_name[a0_spec.name] = a0_out
    a0_rows = {r.pair: r for r in a0_out.pair_rows}

    if (
        tuple(pairs) == DEFAULT_PAIRS
        and start_date == DEFAULT_IS_START
        and end_date == DEFAULT_IS_END
        and math.isclose(initial_equity, DEFAULT_INITIAL_EQUITY, abs_tol=1e-6)
    ):
        exp_trades, exp_pf, exp_ret = STAGE2B1_PARITY[mode]
        got_pf = round(a0_out.profit_factor, 2)
        got_ret = round(a0_out.return_pct, 2)
        if a0_out.trades != exp_trades or got_pf != exp_pf or got_ret != exp_ret:
            raise RuntimeError(
                f"Stage 2B-1 parity failed for {mode}: expected trades={exp_trades}, "
                f"PF={exp_pf:.2f}, ret={exp_ret:+.2f}%; got trades={a0_out.trades}, "
                f"PF={got_pf:.2f}, ret={got_ret:+.2f}%"
            )

    single_specs = [
        AblationSpec(name="A1a_COST_RATIO_KEEP_CAP", cost_mode="keep_cap"),
        AblationSpec(name="A1b_COST_RATIO_OPEN_CAP", cost_mode="open_cap"),
        AblationSpec(name="A2_REGIME_MIGRATION", regime_gate=True),
        AblationSpec(name="A3_ACCEPT_MOC_ENTRY", accept_moc=True),
        AblationSpec(name="A4_ATR_SHOCK_GUARD", atr_shock_guard=True),
        AblationSpec(name="A5_SESSION_GATE", session_gate=True),
        AblationSpec(name="A6_PORTFOLIO_SCORE_CAP1", portfolio_ccy_dir_cap=1),
    ]
    for sp_cfg in single_specs:
        spec_map[sp_cfg.name] = sp_cfg
        res = _evaluate_spec(sp_cfg, precomputed, pairs, base_cfg, initial_equity, 7.0)
        outcomes_by_name[sp_cfg.name] = _build_variant_outcome(
            sp_cfg, mode, pairs, res, initial_equity, a0_rows
        )

    combo_specs = [
        AblationSpec(name="C1_REGIME_PLUS_MOC", regime_gate=True, accept_moc=True),
        AblationSpec(name="C2_COST_OPEN_PLUS_REGIME", cost_mode="open_cap", regime_gate=True),
        AblationSpec(
            name="C3_CORE_TRIO",
            cost_mode="open_cap",
            regime_gate=True,
            accept_moc=True,
        ),
        AblationSpec(
            name="C4_TRIO_PLUS_ATR",
            cost_mode="open_cap",
            regime_gate=True,
            accept_moc=True,
            atr_shock_guard=True,
        ),
    ]
    a1a_pf = outcomes_by_name["A1a_COST_RATIO_KEEP_CAP"].profit_factor
    a1b_pf = outcomes_by_name["A1b_COST_RATIO_OPEN_CAP"].profit_factor
    if a1a_pf > a1b_pf + 1e-9:
        combo_specs.insert(
            3,
            AblationSpec(
                name="C3_A1A",
                cost_mode="keep_cap",
                regime_gate=True,
                accept_moc=True,
            ),
        )

    for sp_cfg in combo_specs:
        spec_map[sp_cfg.name] = sp_cfg
        res = _evaluate_spec(sp_cfg, precomputed, pairs, base_cfg, initial_equity, 7.0)
        outcomes_by_name[sp_cfg.name] = _build_variant_outcome(
            sp_cfg, mode, pairs, res, initial_equity, a0_rows
        )

    c5_candidates = [
        name for name in ("C3_CORE_TRIO", "C3_A1A", "C4_TRIO_PLUS_ATR") if name in outcomes_by_name
    ]
    best_base_name = max(c5_candidates, key=lambda n: _pf_sort_key(outcomes_by_name[n]))
    best_base = spec_map[best_base_name]

    c5_spec = AblationSpec(
        name="C5_TRIO_SESSION_CAP",
        cost_mode=best_base.cost_mode,
        regime_gate=best_base.regime_gate,
        accept_moc=best_base.accept_moc,
        atr_shock_guard=best_base.atr_shock_guard,
        session_gate=True,
        portfolio_ccy_dir_cap=1,
    )
    c5_be_spec = AblationSpec(
        name="C5_PLUS_STAGE1_BE",
        cost_mode=best_base.cost_mode,
        regime_gate=best_base.regime_gate,
        accept_moc=best_base.accept_moc,
        atr_shock_guard=best_base.atr_shock_guard,
        session_gate=True,
        portfolio_ccy_dir_cap=1,
        move_t2_be_on_t1_fill=True,
    )
    for sp_cfg in (c5_spec, c5_be_spec):
        spec_map[sp_cfg.name] = sp_cfg
        res = _evaluate_spec(sp_cfg, precomputed, pairs, base_cfg, initial_equity, 7.0)
        outcomes_by_name[sp_cfg.name] = _build_variant_outcome(
            sp_cfg,
            mode,
            pairs,
            res,
            initial_equity,
            a0_rows,
            selected_c5_base=best_base_name,
        )

    # Rank strictly at $7/lot (PF desc, return % desc, max DD asc)
    ranked = sorted(outcomes_by_name.values(), key=_pf_sort_key, reverse=True)

    # Compute secondary $0/lot reference PF for TOP 3 variants only
    enriched: list[VariantOutcome] = []
    for idx, item in enumerate(ranked):
        if idx < 3:
            zero_res = _evaluate_spec(
                spec_map[item.name], precomputed, pairs, base_cfg, initial_equity, 0.0
            )
            zero_trades = [t for p in pairs for t in zero_res[p].trades]
            zero_pf = _profit_factor(zero_trades)
            enriched.append(
                VariantOutcome(
                    name=item.name,
                    mode=item.mode,
                    trades=item.trades,
                    win_rate=item.win_rate,
                    profit_factor=item.profit_factor,
                    net_pnl=item.net_pnl,
                    return_pct=item.return_pct,
                    max_drawdown_pct=item.max_drawdown_pct,
                    max_consec_losses=item.max_consec_losses,
                    mean_r=item.mean_r,
                    pos_pairs=item.pos_pairs,
                    pairs_improved_vs_a0=item.pairs_improved_vs_a0,
                    pair_rows=item.pair_rows,
                    setup_split=item.setup_split,
                    zero_comm_pf=zero_pf,
                    selected_c5_base=item.selected_c5_base,
                )
            )
        else:
            enriched.append(item)

    return ModeAblationReport(
        mode=mode,
        outcomes=tuple(enriched),
        c5_base_variant=best_base_name,
        elapsed_seconds=time.perf_counter() - t0,
    )


def run_ablation(
    *,
    config_path: Path = DEFAULT_CONFIG_PATH,
    data_dir: Path = DEFAULT_DATA_DIR,
    cache_dir: Path = DEFAULT_BACKTEST_DIR,
    pairs: Sequence[str] = DEFAULT_PAIRS,
    modes: Sequence[Mode] = ("swing", "scalp"),
    start_date: date = DEFAULT_IS_START,
    end_date: date = DEFAULT_IS_END,
    initial_equity: float = DEFAULT_INITIAL_EQUITY,
    workers: int = 0,
) -> AblationReport:
    """Run the full Stage 2B-2 4-pair IS ablation matrix reusing cached Stage 2B-1 streams."""
    validate_oos_guard(end_date, allow_oos=False)
    eff_workers = min(resolve_worker_count(workers), max(1, len(modes)))
    clean_pairs = tuple(validate_pair(p) for p in pairs)
    clean_modes = tuple(modes)
    tasks = [
        (m, clean_pairs, Path(data_dir), Path(config_path), Path(cache_dir), start_date, end_date, initial_equity)
        for m in clean_modes
    ]
    t0 = time.perf_counter()
    if eff_workers > 1 and len(tasks) > 1:
        with ProcessPoolExecutor(max_workers=eff_workers) as pool:
            reports = tuple(pool.map(_run_mode_worker, tasks))
    else:
        reports = tuple(_run_mode_worker(t) for t in tasks)
    return AblationReport(
        pairs=clean_pairs,
        start_date=start_date,
        end_date=end_date,
        initial_equity=initial_equity,
        workers_used=eff_workers,
        total_elapsed_seconds=time.perf_counter() - t0,
        mode_reports=reports,
    )


def _fmt_pf(val: float | None) -> str:
    if val is None:
        return "—"
    return "inf" if math.isinf(val) else f"{val:.2f}"


def format_markdown_report(report: AblationReport) -> str:
    """Render ranked Markdown ablation tables, top-3 splits, and Rule 3 Keep/Drop verdicts."""
    lines: list[str] = [
        "# ADAM V7.1 — Stage 2B-2 4-Pair In-Sample Ablation Matrix (`$7/lot` Commission)",
        "",
        f"- **In-Sample Window (UTC):** `{report.start_date.isoformat()}` .. `{report.end_date.isoformat()}` "
        f"(OOS sealed `>= {DEFAULT_OOS_START.isoformat()}` untouched)",
        f"- **Pairs:** `{', '.join(report.pairs)}` | **Starting Equity:** `${report.initial_equity:,.2f}`/pair (`${report.initial_equity * len(report.pairs):,.2f}` basket)",
        f"- **Workers Used:** `{report.workers_used}` | **Total Wall Time:** `{report.total_elapsed_seconds:.2f}s`",
        "- **Rule 3 Improvement Metric:** Pair counts as improved vs `A0_BASELINE` if `trades > 0` AND (`PF > A0 PF` or `Avg R > A0 Avg R`).",
        "",
    ]

    for mr in report.mode_reports:
        a0 = next(o for o in mr.outcomes if o.name == "A0_BASELINE")
        lines.append(f"## {mr.mode.capitalize()} — Ranked Ablation Matrix (`$7/lot`, {mr.elapsed_seconds:.1f}s)")
        lines.append(f"- **`C5` Base Selected:** `{mr.c5_base_variant}`")
        lines.append(
            f"- **`A0_BASELINE` Parity:** `trades={a0.trades}`, `PF={_fmt_pf(a0.profit_factor)}`, `ret={a0.return_pct:+.2f}%`"
        )
        lines.append("")
        lines.append(
            "| Variant | Trades | WR % | PF | Net Ret % | Max DD % | Max Consec Losses | Avg R | Pos Pairs (X/4) | Pairs Improved vs A0 (X/4) | EUR PF | GBP PF | USDJPY PF | AUD PF |"
        )
        lines.append(
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"
        )
        for out in mr.outcomes:
            pmap = {r.pair: r for r in out.pair_rows}
            lines.append(
                f"| `{out.name}` | {out.trades} | {out.win_rate * 100:.2f}% | "
                f"{_fmt_pf(out.profit_factor)} | {out.return_pct:+.2f}% | "
                f"{out.max_drawdown_pct:.2f}% | {out.max_consec_losses} | "
                f"{out.mean_r:+.3f}R | {out.pos_pairs}/{len(report.pairs)} | "
                f"{out.pairs_improved_vs_a0}/{len(report.pairs)} | "
                f"{_fmt_pf(pmap['EUR_USD'].profit_factor)} | "
                f"{_fmt_pf(pmap['GBP_USD'].profit_factor)} | "
                f"{_fmt_pf(pmap['USD_JPY'].profit_factor)} | "
                f"{_fmt_pf(pmap['AUD_USD'].profit_factor)} |"
            )
        lines.append("")

        lines.append(f"### Top 3 {mr.mode.capitalize()} Variants — Setup Split & `$0/lot` Reference")
        lines.append("")
        lines.append("| Rank | Variant | `$7/lot` PF | `$0/lot` Ref PF | Rej Trades | Rej PF | Rej PnL ($) | Acc Trades | Acc PF | Acc PnL ($) |")
        lines.append("|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|")
        for rank, out in enumerate(mr.outcomes[:3], start=1):
            sp = out.setup_split
            lines.append(
                f"| {rank} | `{out.name}` | {_fmt_pf(out.profit_factor)} | {_fmt_pf(out.zero_comm_pf)} | "
                f"{sp.rej_trades} | {_fmt_pf(sp.rej_pf)} | ${sp.rej_pnl:+,.2f} | "
                f"{sp.acc_trades} | {_fmt_pf(sp.acc_pf)} | ${sp.acc_pnl:+,.2f} |"
            )
        lines.append("")

        lines.append(f"### Rule 3 Keep / Drop Verdicts — {mr.mode.capitalize()} Single Levers")
        lines.append("")
        lines.append("| Lever | Trades | Basket PF (vs A0) | Improved Pairs | Verdict | Note |")
        lines.append("|---|---:|---|---:|---|---|")
        by_name = {o.name: o for o in mr.outcomes}
        for lname in SINGLE_LEVER_NAMES:
            out = by_name[lname]
            beats_pf = out.profit_factor > a0.profit_factor + 1e-9
            keep = out.pairs_improved_vs_a0 >= 3 and beats_pf and out.trades > 0
            verdict = "**KEEP**" if keep else "DROP"
            note = (
                "Improved >=3/4 pairs and basket PF"
                if keep
                else (
                    "Did not beat A0 basket PF"
                    if out.pairs_improved_vs_a0 >= 3
                    else f"Improved only {out.pairs_improved_vs_a0}/4 pairs"
                )
            )
            lines.append(
                f"| `{lname}` | {out.trades} | {_fmt_pf(out.profit_factor)} (vs {_fmt_pf(a0.profit_factor)}) | "
                f"{out.pairs_improved_vs_a0}/4 | {verdict} | {note} |"
            )
        lines.append("")

        if mr.mode == "scalp":
            best = mr.outcomes[0]
            if best.profit_factor < 1.0:
                lines.append(
                    f"> **SCALP ESCALATION FLAG:** Best M5/M15 Scalp variant (`{best.name}`) stayed at "
                    f"**PF `{_fmt_pf(best.profit_factor)}` (< 1.00)** at `$7/lot` → **TRIGGER Stage 2B-2b (H1→M15 Scalp test)**."
                )
            else:
                lines.append(
                    f"> **SCALP STATUS:** Best M5/M15 Scalp variant (`{best.name}`) reached "
                    f"**PF `{_fmt_pf(best.profit_factor)}` (>= 1.00)** at `$7/lot`."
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
        description="Run Stage 2B-2 4-pair In-Sample V7.1 ablation matrix (OOS strictly sealed)."
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_BACKTEST_DIR)
    parser.add_argument("--start", type=_parse_date, default=DEFAULT_IS_START)
    parser.add_argument("--end", type=_parse_date, default=DEFAULT_IS_END)
    parser.add_argument("--initial-equity", type=float, default=DEFAULT_INITIAL_EQUITY)
    parser.add_argument("--workers", type=int, default=0)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``python -m tools.bench_v71_ablation``."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.workers < 0:
        parser.error("--workers must be >= 0")

    try:
        report = run_ablation(
            config_path=args.config,
            data_dir=args.data_dir,
            cache_dir=args.cache_dir,
            start_date=args.start,
            end_date=args.end,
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
