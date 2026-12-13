"""Pure Rejection and Acceptance candidate generation for the isolated ``core`` brain."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from core.types import AuctionState, Bar, BrainState, Candidate, EdgeKind, Side

EPS = 1e-12


@dataclass(frozen=True, slots=True)
class _SetupConfig:
    """Validated mode-specific parameters governing Rejection and Acceptance setups."""

    allow_rejection: bool
    allow_acceptance: bool
    accept_closes: int
    reject_stop_extra_atr: float
    reject_t1_mode: str
    reject_t1_r: float | None
    min_t1_r: float
    accept_stop_atr: float
    accept_t1_r: float
    accept_t2_r: float
    accept_limit_ttl_bars: int


def _require_bool(value: Any, name: str) -> bool:
    """Validate that ``value`` is strictly a boolean."""
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be a bool, got {value!r}")
    return value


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


def _parse_config(mode_cfg: Mapping[str, Any]) -> _SetupConfig:
    """Extract and validate required setup configuration for the active mode."""
    reject_t1_mode = mode_cfg["reject_t1_mode"]
    if reject_t1_mode not in ("poc", "r_mult"):
        raise ValueError(
            f"reject_t1_mode must be 'poc' or 'r_mult', got {reject_t1_mode!r}"
        )
    reject_t1_r = (
        _require_positive_finite(mode_cfg["reject_t1_r"], "reject_t1_r")
        if reject_t1_mode == "r_mult"
        else None
    )

    return _SetupConfig(
        allow_rejection=_require_bool(mode_cfg["allow_rejection"], "allow_rejection"),
        allow_acceptance=_require_bool(mode_cfg["allow_acceptance"], "allow_acceptance"),
        accept_closes=_require_positive_int(mode_cfg["accept_closes"], "accept_closes"),
        reject_stop_extra_atr=_require_non_negative_finite(
            mode_cfg["reject_stop_extra_atr"],
            "reject_stop_extra_atr",
        ),
        reject_t1_mode=reject_t1_mode,
        reject_t1_r=reject_t1_r,
        min_t1_r=_require_non_negative_finite(mode_cfg["min_t1_r"], "min_t1_r"),
        accept_stop_atr=_require_non_negative_finite(
            mode_cfg["accept_stop_atr"],
            "accept_stop_atr",
        ),
        accept_t1_r=_require_positive_finite(mode_cfg["accept_t1_r"], "accept_t1_r"),
        accept_t2_r=_require_positive_finite(mode_cfg["accept_t2_r"], "accept_t2_r"),
        accept_limit_ttl_bars=_require_positive_int(
            mode_cfg["accept_limit_ttl_bars"],
            "accept_limit_ttl_bars",
        ),
    )


def _find_rejection_candidate(
    auction_state: AuctionState,
    *,
    edge: EdgeKind,
    attempts: int,
    cfg: _SetupConfig,
) -> Candidate | None:
    """Evaluate one value-area edge for a Market Rejection setup candidate."""
    if attempts != 0:
        return None

    ref = auction_state.ref_profile
    bar = auction_state.trigger_bar
    atr = auction_state.atr
    spread = auction_state.spread

    if edge == "vah":
        excursion = auction_state.excursion_high
        if excursion is None or not (excursion > ref.vah):
            return None
        if not (bar.close < ref.vah):
            return None
        if not (bar.close > ref.poc > ref.val):
            return None
        side: Side = "short"
        sign = -1.0
        entry = bar.close
        stop = excursion + spread + cfg.reject_stop_extra_atr * atr
        t2 = ref.val
        excursion_atr = (excursion - ref.vah) / atr
    else:
        excursion = auction_state.excursion_low
        if excursion is None or not (excursion < ref.val):
            return None
        if not (bar.close > ref.val):
            return None
        if not (bar.close < ref.poc < ref.vah):
            return None
        side = "long"
        sign = 1.0
        entry = bar.close + spread
        stop = excursion - cfg.reject_stop_extra_atr * atr
        t2 = ref.vah
        excursion_atr = (ref.val - excursion) / atr

    r_distance = sign * (entry - stop)
    if r_distance <= 0.0:
        return None

    if cfg.reject_t1_mode == "poc":
        t1 = ref.poc
    else:
        assert cfg.reject_t1_r is not None
        t1 = entry + sign * cfg.reject_t1_r * r_distance

    if sign * (t1 - entry) + EPS < cfg.min_t1_r * r_distance:
        return None
    if sign * (t2 - t1) <= EPS:
        return None

    return Candidate(
        pair=auction_state.pair,
        mode=auction_state.mode,
        setup="rejection",
        side=side,
        edge=edge,
        order_type="market",
        bar_close_utc=auction_state.bar_close_utc,
        entry=entry,
        stop=stop,
        t1=t1,
        t2=t2,
        r_distance=r_distance,
        excursion_atr=excursion_atr,
        limit_ttl_bars=None,
    )


def _find_acceptance_candidate(
    auction_state: AuctionState,
    recent_accept_bars: Sequence[Bar],
    *,
    edge: EdgeKind,
    attempts: int,
    cfg: _SetupConfig,
) -> Candidate | None:
    """Evaluate one value-area edge for a Limit Acceptance setup candidate."""
    if attempts != 0:
        return None

    ref = auction_state.ref_profile
    atr = auction_state.atr
    spread = auction_state.spread

    if edge == "vah":
        if not all(b.close > ref.vah for b in recent_accept_bars):
            return None
        side: Side = "long"
        sign = 1.0
        entry = ref.vah + spread
        stop = ref.vah - cfg.accept_stop_atr * atr
        excursion_atr = min(b.close - ref.vah for b in recent_accept_bars) / atr
    else:
        if not all(b.close < ref.val for b in recent_accept_bars):
            return None
        side = "short"
        sign = -1.0
        entry = ref.val
        stop = ref.val + spread + cfg.accept_stop_atr * atr
        excursion_atr = min(ref.val - b.close for b in recent_accept_bars) / atr

    r_distance = sign * (entry - stop)
    if r_distance <= 0.0:
        return None

    t1 = entry + sign * cfg.accept_t1_r * r_distance
    t2 = entry + sign * cfg.accept_t2_r * r_distance

    return Candidate(
        pair=auction_state.pair,
        mode=auction_state.mode,
        setup="acceptance",
        side=side,
        edge=edge,
        order_type="limit",
        bar_close_utc=auction_state.bar_close_utc,
        entry=entry,
        stop=stop,
        t1=t1,
        t2=t2,
        r_distance=r_distance,
        excursion_atr=excursion_atr,
        limit_ttl_bars=cfg.accept_limit_ttl_bars,
    )


def find(
    auction_state: AuctionState,
    brain_state: BrainState,
    config: Mapping[str, Any],
) -> tuple[Candidate, ...]:
    """Generate unscored Rejection and Acceptance candidates from frozen auction state."""
    cfg = _parse_config(config[auction_state.mode])
    if not math.isfinite(auction_state.atr):
        raise ValueError(f"atr must be finite, got {auction_state.atr!r}")
    _require_non_negative_finite(auction_state.spread, "spread")

    if (
        not auction_state.is_frozen
        or auction_state.atr <= 0.0
        or auction_state.both_edges_hit
    ):
        return ()

    edge_attempts: tuple[tuple[EdgeKind, int], ...] = (
        ("vah", brain_state.attempts_vah),
        ("val", brain_state.attempts_val),
    )
    candidates: list[Candidate] = []

    if cfg.allow_rejection:
        for edge, attempts in edge_attempts:
            candidate = _find_rejection_candidate(
                auction_state,
                edge=edge,
                attempts=attempts,
                cfg=cfg,
            )
            if candidate is not None:
                candidates.append(candidate)

    if (
        cfg.allow_acceptance
        and len(auction_state.accept_bars) >= cfg.accept_closes
        and auction_state.accept_bars[-1].close_time_utc == auction_state.bar_close_utc
    ):
        recent = auction_state.accept_bars[-cfg.accept_closes :]
        for edge, attempts in edge_attempts:
            candidate = _find_acceptance_candidate(
                auction_state,
                recent,
                edge=edge,
                attempts=attempts,
                cfg=cfg,
            )
            if candidate is not None:
                candidates.append(candidate)

    return tuple(candidates)


__all__ = ["find"]
