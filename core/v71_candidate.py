"""Isolated, pure, strictly causal V7.1 candidate wrapper over frozen ``core/`` modules.

Obeys ``docs/V71_RULEBOOK.md`` and ``tests/test_import_isolation.py``:
- Stdlib + ``core.*`` only (zero OS, filesystem, network, clock, YAML, or MT5 imports).
- Uses frozen ``core.brain.evaluate``, ``core.tpo_profile.build_tpo``,
  ``core.auction.compute_wilder_atr``, and ``core.resample.aggregate_bars`` read-only.
- Exact ``core.risk.py`` spread comparison (``spread > max_spread_pips * pip_size + EPS``).
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping, Sequence
import copy
from dataclasses import dataclass, field
from datetime import UTC, datetime
import math
import statistics
from typing import Any, Literal

from core import brain
from core.auction import compute_wilder_atr
from core.resample import aggregate_bars
from core.tpo_profile import build_tpo
from core.types import Bar, BrainState, Decision, Mode, OrderPlan, Reject, Snapshot

EPS = 1e-12
SWING_MAX_SPREAD_PIPS = 1.5
SCALP_MAX_SPREAD_PIPS = 2.0
SCALP_MAX_SPREAD_RATIO = 0.12

HTF_MINUTES = 240
HTF_EMA_PERIOD = 50
POC_TPO_BRACKET_MIN = 30
POC_WINDOW_BRACKETS = 48  # 24h rolling window in M30 brackets

SCALP_H1M15_DECISION_TF_MIN = 15
SCALP_H1M15_WINDOW_BARS = 48  # 12h rolling profile
SCALP_H1M15_ACCEPT_TF_MIN = 60
SCALP_H1M15_LIMIT_TTL_BARS = 8
SCALP_H1M15_MAX_HOLD_BARS = 32

TrendLabel = Literal["UP", "DOWN", "NEUTRAL"]


@dataclass(frozen=True, slots=True)
class HtfTrendState:
    """Strictly causal cache of completed H4 bars, EMA(50), and M30 TPO brackets."""

    htf_bars: tuple[Bar, ...]
    htf_closes: tuple[datetime, ...]
    htf_ema: tuple[float | None, ...]
    m30_bars: tuple[Bar, ...]
    m30_closes: tuple[datetime, ...]
    poc_window_brackets: int
    bin_atr_div: int
    tick_size: float
    value_area_pct: float
    _poc_cache: dict[int, tuple[float, float] | None] = field(default_factory=dict, repr=False, compare=False)


def _compute_ema_series(values: Sequence[float], period: int) -> tuple[float | None, ...]:
    """Compute causal EMA seeded with SMA(``period``)."""
    if period <= 0:
        raise ValueError(f"period must be > 0, got {period!r}")
    n = len(values)
    out: list[float | None] = [None] * n
    if n < period:
        return tuple(out)
    seed = sum(values[:period]) / period
    out[period - 1] = seed
    k = 2.0 / (period + 1.0)
    prev = seed
    for i in range(period, n):
        prev = k * values[i] + (1.0 - k) * prev
        out[i] = prev
    return tuple(out)


def precompute_htf_trend_state(
    m1_bars: Sequence[Bar],
    *,
    bin_atr_div: int,
    tick_size: float,
    value_area_pct: float = 0.70,
    htf_minutes: int = HTF_MINUTES,
    poc_window_brackets: int = POC_WINDOW_BRACKETS,
    ema_period: int = HTF_EMA_PERIOD,
) -> HtfTrendState:
    """Precompute completed HTF bars, EMA(50), and M30 TPO brackets from Bid M1 bars."""
    if not m1_bars:
        return HtfTrendState(
            (), (), (), (), (), poc_window_brackets, bin_atr_div, tick_size, value_area_pct
        )
    ordered = (
        tuple(m1_bars)
        if all(m1_bars[i].open_time_utc <= m1_bars[i + 1].open_time_utc for i in range(len(m1_bars) - 1))
        else tuple(sorted(m1_bars, key=lambda b: b.open_time_utc))
    )
    end_utc = ordered[-1].close_time_utc
    htf_bars = aggregate_bars(ordered, htf_minutes, end_utc)
    htf_closes = tuple(b.close_time_utc for b in htf_bars)
    htf_ema = _compute_ema_series([b.close for b in htf_bars], ema_period)
    m30_bars = aggregate_bars(ordered, POC_TPO_BRACKET_MIN, end_utc)
    m30_closes = tuple(b.close_time_utc for b in m30_bars)
    return HtfTrendState(
        htf_bars=htf_bars,
        htf_closes=htf_closes,
        htf_ema=htf_ema,
        m30_bars=m30_bars,
        m30_closes=m30_closes,
        poc_window_brackets=poc_window_brackets,
        bin_atr_div=bin_atr_div,
        tick_size=tick_size,
        value_area_pct=value_area_pct,
    )


def _poc_pair_at_m30_idx(state: HtfTrendState, m30_idx: int) -> tuple[float, float] | None:
    if m30_idx in state._poc_cache:
        return state._poc_cache[m30_idx]
    w = state.poc_window_brackets
    needed = 2 * w
    if m30_idx + 1 < needed:
        state._poc_cache[m30_idx] = None
        return None
    curr = state.m30_bars[m30_idx - w + 1 : m30_idx + 1]
    prev = state.m30_bars[m30_idx - needed + 1 : m30_idx - w + 1]
    combined = prev + curr
    atr = compute_wilder_atr(combined, 14)
    if atr > 0.0:
        bin_size = max(state.tick_size, round(atr / state.bin_atr_div, 10))
    else:
        med = statistics.median(b.high - b.low for b in combined)
        if med <= 0.0:
            state._poc_cache[m30_idx] = None
            return None
        bin_size = max(state.tick_size, round(med / state.bin_atr_div, 10))

    prev_prof = build_tpo(prev, bin_size, state.value_area_pct)
    curr_prof = build_tpo(curr, bin_size, state.value_area_pct)
    res = (curr_prof.poc, prev_prof.poc)
    state._poc_cache[m30_idx] = res
    return res


def classify_htf_trend_d1_poc(
    state: HtfTrendState,
    bar_close_utc: datetime,
) -> TrendLabel:
    """Return strictly causal ``UP`` / ``DOWN`` / ``NEUTRAL`` at ``bar_close_utc``."""
    htf_idx = bisect_right(state.htf_closes, bar_close_utc) - 1
    if htf_idx < 0:
        return "NEUTRAL"
    ema_val = state.htf_ema[htf_idx]
    if ema_val is None:
        return "NEUTRAL"

    m30_idx = bisect_right(state.m30_closes, bar_close_utc) - 1
    if m30_idx < 0:
        return "NEUTRAL"
    pocs = _poc_pair_at_m30_idx(state, m30_idx)
    if pocs is None:
        return "NEUTRAL"

    poc_curr, poc_prev = pocs
    close_htf = state.htf_bars[htf_idx].close
    if close_htf > ema_val and poc_curr >= poc_prev:
        return "UP"
    if close_htf < ema_val and poc_curr <= poc_prev:
        return "DOWN"
    return "NEUTRAL"


def v71_session_allows(mode: Mode, bar_close_utc: datetime) -> bool:
    """Enforce exact frozen V7.1 session gates in UTC."""
    utc_dt = bar_close_utc.astimezone(UTC)
    if mode == "swing":
        return utc_dt.hour < 16
    if mode == "scalp":
        minutes = utc_dt.hour * 60 + utc_dt.minute
        return 7 * 60 <= minutes <= 16 * 60 + 30
    raise ValueError(f"Unsupported mode: {mode!r}")


def build_v71_scalp_config(base_config: Mapping[str, Any]) -> dict[str, Any]:
    """Return deep-copied config configured for ``SCALP_H1M15_REJ_07_1630_RAW``."""
    cfg = copy.deepcopy(dict(base_config))
    cfg["scalp"]["decision_tf_min"] = SCALP_H1M15_DECISION_TF_MIN
    cfg["scalp"]["window_bars"] = SCALP_H1M15_WINDOW_BARS
    cfg["scalp"]["accept_tf_min"] = SCALP_H1M15_ACCEPT_TF_MIN
    cfg["scalp"]["accept_limit_ttl_bars"] = SCALP_H1M15_LIMIT_TTL_BARS
    cfg["scalp"]["max_hold_bars"] = SCALP_H1M15_MAX_HOLD_BARS
    cfg["risk"]["max_spread_pips"] = SCALP_MAX_SPREAD_PIPS
    return cfg


def filter_v71_decision(
    decision: Decision,
    *,
    spread: float,
    pip_size: float,
    trend: TrendLabel = "NEUTRAL",
) -> Decision:
    """Apply frozen V7.1 post-brain guards matching ``core.risk.py`` IEEE-754 parity."""
    if not isinstance(decision, OrderPlan):
        return decision
    if not (math.isfinite(spread) and spread >= 0.0):
        raise ValueError(f"spread must be finite and >= 0, got {spread!r}")
    if not (math.isfinite(pip_size) and pip_size > 0.0):
        raise ValueError(f"pip_size must be finite and > 0, got {pip_size!r}")

    reason: str | None = None
    if decision.setup != "rejection":
        reason = "ACCEPT_DROPPED"
    elif not v71_session_allows(decision.mode, decision.bar_close_utc):
        reason = "SESSION_GATE"
    elif decision.mode == "swing":
        if spread > SWING_MAX_SPREAD_PIPS * pip_size + EPS:
            reason = "SPREAD_TOO_WIDE"
        elif (decision.side == "long" and trend == "DOWN") or (
            decision.side == "short" and trend == "UP"
        ):
            reason = "COUNTER_TREND"
    elif decision.mode == "scalp":
        sl_dist = abs(decision.entry - decision.stop)
        if spread > SCALP_MAX_SPREAD_PIPS * pip_size + EPS:
            reason = "SPREAD_TOO_WIDE"
        elif sl_dist > EPS and (spread / sl_dist) > SCALP_MAX_SPREAD_RATIO + EPS:
            reason = "COST_RATIO"
    else:
        raise ValueError(f"Unsupported mode: {decision.mode!r}")

    if reason is not None:
        return Reject(
            pair=decision.pair,
            mode=decision.mode,
            bar_close_utc=decision.bar_close_utc,
            reason=reason,
        )
    return decision


def evaluate_v71(
    snapshot: Snapshot,
    prev_state: BrainState,
    config: Mapping[str, Any],
    *,
    htf_trend_state: HtfTrendState | None = None,
) -> tuple[Decision, BrainState]:
    """Evaluate one market snapshot through frozen ``core.brain.evaluate`` plus V7.1 gates."""
    eff_cfg: Mapping[str, Any] = (
        build_v71_scalp_config(config) if snapshot.mode == "scalp" else config
    )
    decision, next_state = brain.evaluate(snapshot, prev_state, eff_cfg)
    if not isinstance(decision, OrderPlan):
        return (decision, next_state)

    trend: TrendLabel = "NEUTRAL"
    if snapshot.mode == "swing":
        state = (
            htf_trend_state
            if htf_trend_state is not None
            else precompute_htf_trend_state(
                snapshot.m1_bars,
                bin_atr_div=int(config["profile"]["bin_atr_div"]),
                tick_size=snapshot.tick_size,
                value_area_pct=float(config["profile"]["value_area_pct"]),
            )
        )
        trend = classify_htf_trend_d1_poc(state, decision.bar_close_utc)

    filtered = filter_v71_decision(
        decision,
        spread=snapshot.spread,
        pip_size=snapshot.pip_size,
        trend=trend,
    )
    return (filtered, next_state)


__all__ = [
    "EPS",
    "HTF_EMA_PERIOD",
    "HTF_MINUTES",
    "POC_TPO_BRACKET_MIN",
    "POC_WINDOW_BRACKETS",
    "SCALP_H1M15_ACCEPT_TF_MIN",
    "SCALP_H1M15_DECISION_TF_MIN",
    "SCALP_H1M15_LIMIT_TTL_BARS",
    "SCALP_H1M15_MAX_HOLD_BARS",
    "SCALP_H1M15_WINDOW_BARS",
    "SCALP_MAX_SPREAD_PIPS",
    "SCALP_MAX_SPREAD_RATIO",
    "SWING_MAX_SPREAD_PIPS",
    "HtfTrendState",
    "TrendLabel",
    "build_v71_scalp_config",
    "classify_htf_trend_d1_poc",
    "evaluate_v71",
    "filter_v71_decision",
    "precompute_htf_trend_state",
    "v71_session_allows",
]
