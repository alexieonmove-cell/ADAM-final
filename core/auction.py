"""Pure auction state, Wilder ATR, rolling profiles, and reference-VA freeze machine."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
import math
import statistics
from typing import Any

from core.resample import aggregate_bars
from core.tpo_profile import build_tpo
from core.types import AuctionState, Bar, BrainState, Profile, Snapshot
from core.volume_profile import build_profile

_BIN_SIZE_DECIMALS = 10


@dataclass(frozen=True, slots=True)
class _FreezeTransition:
    """Internal result of one step through the reference Value Area freeze machine."""

    is_frozen: bool
    ref_profile: Profile
    excursion_high: float | None
    excursion_low: float | None
    inside_close_count: int
    outside_displace_count: int
    attempts_vah: int
    attempts_val: int
    both_edges_hit: bool
    next_prev_dev: Profile | None


def _require_positive_int(value: Any, name: str) -> int:
    """Validate that ``value`` is a non-boolean integer strictly greater than zero."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be an integer > 0, got {value!r}")
    return value


def _require_positive_finite(value: Any, name: str) -> float:
    """Validate that ``value`` is a finite real number strictly greater than zero."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0.0
    ):
        raise ValueError(f"{name} must be a finite number > 0, got {value!r}")
    return float(value)


def _require_non_negative_finite(value: Any, name: str) -> float:
    """Validate that ``value`` is a finite real number greater than or equal to zero."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0.0
    ):
        raise ValueError(f"{name} must be a finite number >= 0, got {value!r}")
    return float(value)


def compute_wilder_atr(bars: Sequence[Bar], period: int) -> float:
    """Compute Wilder ATR(``period``) over closed ``bars``, returning 0.0 during warmup."""
    n_period = _require_positive_int(period, "period")
    if len(bars) <= n_period:
        return 0.0

    trs = [
        max(
            bars[i].high - bars[i].low,
            abs(bars[i].high - bars[i - 1].close),
            abs(bars[i].low - bars[i - 1].close),
        )
        for i in range(1, len(bars))
    ]
    atr = sum(trs[:n_period]) / n_period
    for tr in trs[n_period:]:
        atr = (atr * (n_period - 1) + tr) / n_period
    return float(atr)


def _compute_bin_size(atr: float, bin_atr_div: float, tick_size: float) -> float:
    """Scale profile bin size from ATR/div rounded to ticks, falling back to 1 tick."""
    if atr <= 0.0:
        return tick_size
    ticks = max(1, round((atr / bin_atr_div) / tick_size))
    return round(ticks * tick_size, _BIN_SIZE_DECIMALS)


def _build_window_profiles(
    m1_bars: Sequence[Bar],
    window_start: datetime,
    window_end: datetime,
    bin_size: float,
    value_area_pct: float,
    tpo_bracket_min: int,
) -> tuple[Profile, Profile, bool]:
    """Build Volume and TPO profiles for ``[window_start, window_end]`` dropping partial edges."""
    window_m1 = tuple(
        bar
        for bar in m1_bars
        if bar.open_time_utc >= window_start and bar.close_time_utc <= window_end
    )
    if not window_m1:
        raise ValueError("snapshot contains no closed M1 bars inside the decision window")

    vol_profile = build_profile(window_m1, bin_size, value_area_pct)
    raw_tpo_bars = aggregate_bars(window_m1, tpo_bracket_min, window_end)
    tpo_bars = tuple(
        bar
        for bar in raw_tpo_bars
        if bar.open_time_utc >= window_start and bar.close_time_utc <= window_end
    )
    has_tpo = bool(tpo_bars)
    tpo_profile = build_tpo(tpo_bars, bin_size, value_area_pct) if has_tpo else vol_profile
    return vol_profile, tpo_profile, has_tpo


def _unfrozen_transition(
    vol_profile: Profile,
    *,
    both_edges_hit: bool,
    next_prev_dev: Profile | None,
) -> _FreezeTransition:
    """Return an unfrozen transition following the developing Volume Profile."""
    return _FreezeTransition(
        is_frozen=False,
        ref_profile=vol_profile,
        excursion_high=None,
        excursion_low=None,
        inside_close_count=0,
        outside_displace_count=0,
        attempts_vah=0,
        attempts_val=0,
        both_edges_hit=both_edges_hit,
        next_prev_dev=next_prev_dev,
    )


def _step_freeze_state(
    trigger_bar: Bar,
    prev_state: BrainState,
    vol_profile: Profile,
    *,
    has_full_window: bool,
    atr: float,
    unfreeze_closes: int,
    unfreeze_outside_closes: int,
    unfreeze_outside_atr: float,
) -> _FreezeTransition:
    """Advance the reference Value Area freeze/unfreeze state machine by one decision bar."""
    if prev_state.is_frozen and prev_state.ref_profile is None:
        raise ValueError("frozen BrainState must contain a non-None ref_profile")

    if not has_full_window:
        return _unfrozen_transition(vol_profile, both_edges_hit=False, next_prev_dev=None)

    if prev_state.is_frozen:
        ref = prev_state.ref_profile
        assert ref is not None
        both_edges_hit = (trigger_bar.high > ref.vah) and (trigger_bar.low < ref.val)
        excursion_high = (
            max(prev_state.excursion_high, trigger_bar.high)
            if prev_state.excursion_high is not None
            else trigger_bar.high
        )
        excursion_low = (
            min(prev_state.excursion_low, trigger_bar.low)
            if prev_state.excursion_low is not None
            else trigger_bar.low
        )
        is_inside = ref.val <= trigger_bar.close <= ref.vah
        is_displaced = (atr > 0.0) and (
            trigger_bar.close > ref.vah + unfreeze_outside_atr * atr
            or trigger_bar.close < ref.val - unfreeze_outside_atr * atr
        )
        inside_close_count = prev_state.inside_close_count + 1 if is_inside else 0
        outside_displace_count = prev_state.outside_displace_count + 1 if is_displaced else 0

        if (
            inside_close_count >= unfreeze_closes
            or outside_displace_count >= unfreeze_outside_closes
        ):
            return _unfrozen_transition(
                vol_profile,
                both_edges_hit=both_edges_hit,
                next_prev_dev=vol_profile,
            )

        return _FreezeTransition(
            is_frozen=True,
            ref_profile=ref,
            excursion_high=excursion_high,
            excursion_low=excursion_low,
            inside_close_count=inside_close_count,
            outside_displace_count=outside_displace_count,
            attempts_vah=prev_state.attempts_vah,
            attempts_val=prev_state.attempts_val,
            both_edges_hit=both_edges_hit,
            next_prev_dev=vol_profile,
        )

    if prev_state.prev_dev_profile is None:
        return _unfrozen_transition(vol_profile, both_edges_hit=False, next_prev_dev=vol_profile)

    prev_dev = prev_state.prev_dev_profile
    poked_high = trigger_bar.high > prev_dev.vah
    poked_low = trigger_bar.low < prev_dev.val

    if poked_high and poked_low:
        return _unfrozen_transition(vol_profile, both_edges_hit=True, next_prev_dev=vol_profile)

    if poked_high or poked_low:
        return _FreezeTransition(
            is_frozen=True,
            ref_profile=prev_dev,
            excursion_high=trigger_bar.high,
            excursion_low=trigger_bar.low,
            inside_close_count=0,
            outside_displace_count=0,
            attempts_vah=0,
            attempts_val=0,
            both_edges_hit=False,
            next_prev_dev=vol_profile,
        )

    return _unfrozen_transition(vol_profile, both_edges_hit=False, next_prev_dev=vol_profile)


def update_state(
    snapshot: Snapshot,
    prev_state: BrainState,
    config: Mapping[str, Any],
) -> tuple[AuctionState, BrainState]:
    """Compute updated ``AuctionState`` and pure next ``BrainState`` from one closed bar."""
    mode_cfg = config[snapshot.mode]
    prof_cfg = config["profile"]

    decision_tf_min = _require_positive_int(mode_cfg["decision_tf_min"], "decision_tf_min")
    window_bars = _require_positive_int(mode_cfg["window_bars"], "window_bars")
    accept_tf_min = _require_positive_int(mode_cfg["accept_tf_min"], "accept_tf_min")

    atr_period = _require_positive_int(prof_cfg["atr_period"], "atr_period")
    bin_atr_div = _require_positive_finite(prof_cfg["bin_atr_div"], "bin_atr_div")
    value_area_pct = _require_positive_finite(prof_cfg["value_area_pct"], "value_area_pct")
    tpo_bracket_min = _require_positive_int(prof_cfg["tpo_bracket_min"], "tpo_bracket_min")
    unfreeze_closes = _require_positive_int(prof_cfg["unfreeze_closes"], "unfreeze_closes")
    unfreeze_outside_closes = _require_positive_int(
        prof_cfg["unfreeze_outside_closes"],
        "unfreeze_outside_closes",
    )
    unfreeze_outside_atr = _require_non_negative_finite(
        prof_cfg["unfreeze_outside_atr"],
        "unfreeze_outside_atr",
    )
    poc_migration_bars = _require_positive_int(
        prof_cfg["poc_migration_bars"],
        "poc_migration_bars",
    )

    all_decision_bars = aggregate_bars(snapshot.m1_bars, decision_tf_min, snapshot.now_utc)
    if not all_decision_bars:
        raise ValueError("snapshot contains no closed decision bars")

    decision_bars = all_decision_bars[-window_bars:]
    trigger_bar = decision_bars[-1]
    if prev_state.last_bar_utc is not None and trigger_bar.close_time_utc <= prev_state.last_bar_utc:
        raise ValueError("duplicate or stale decision bar")

    accept_bars = aggregate_bars(snapshot.m1_bars, accept_tf_min, snapshot.now_utc)

    atr = compute_wilder_atr(decision_bars, atr_period)
    bin_size = _compute_bin_size(atr, bin_atr_div, snapshot.tick_size)

    window_start = decision_bars[0].open_time_utc
    window_end = trigger_bar.close_time_utc
    vol_profile, tpo_profile, has_tpo = _build_window_profiles(
        snapshot.m1_bars,
        window_start,
        window_end,
        bin_size,
        value_area_pct,
        tpo_bracket_min,
    )

    has_full_window = len(decision_bars) >= window_bars
    has_poc_history = len(prev_state.poc_history) >= poc_migration_bars
    is_mature = has_full_window and has_poc_history and has_tpo

    if has_full_window and has_poc_history:
        poc_migration = (vol_profile.poc - prev_state.poc_history[-poc_migration_bars]) / bin_size
    else:
        poc_migration = 0.0

    if has_full_window:
        next_poc_history = (prev_state.poc_history + (vol_profile.poc,))[-poc_migration_bars:]
    else:
        next_poc_history = prev_state.poc_history

    transition = _step_freeze_state(
        trigger_bar,
        prev_state,
        vol_profile,
        has_full_window=has_full_window,
        atr=atr,
        unfreeze_closes=unfreeze_closes,
        unfreeze_outside_closes=unfreeze_outside_closes,
        unfreeze_outside_atr=unfreeze_outside_atr,
    )

    median_bar_range = float(statistics.median(bar.range for bar in decision_bars))
    mean_bar_volume = sum(bar.volume for bar in decision_bars) / len(decision_bars)

    auction_state = AuctionState(
        pair=snapshot.pair,
        mode=snapshot.mode,
        bar_close_utc=trigger_bar.close_time_utc,
        decision_bars=decision_bars,
        accept_bars=accept_bars,
        trigger_bar=trigger_bar,
        spread=snapshot.spread,
        tick_size=snapshot.tick_size,
        pip_size=snapshot.pip_size,
        atr=atr,
        bin_size=bin_size,
        vol_profile=vol_profile,
        tpo_profile=tpo_profile,
        ref_profile=transition.ref_profile,
        is_frozen=transition.is_frozen,
        excursion_high=transition.excursion_high,
        excursion_low=transition.excursion_low,
        poc_migration=poc_migration,
        median_bar_range=median_bar_range,
        mean_bar_volume=mean_bar_volume,
        is_mature=is_mature,
        both_edges_hit=transition.both_edges_hit,
    )

    next_state = BrainState(
        ref_profile=transition.ref_profile,
        is_frozen=transition.is_frozen,
        excursion_high=transition.excursion_high,
        excursion_low=transition.excursion_low,
        inside_close_count=transition.inside_close_count,
        outside_displace_count=transition.outside_displace_count,
        attempts_vah=transition.attempts_vah,
        attempts_val=transition.attempts_val,
        poc_history=next_poc_history,
        prev_dev_profile=transition.next_prev_dev,
        last_bar_utc=trigger_bar.close_time_utc,
    )

    return auction_state, next_state


__all__ = ["compute_wilder_atr", "update_state"]
