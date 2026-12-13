"""Pure 0-100 confluence scoring and dynamic weight rescaling for the isolated ``core`` brain."""

from __future__ import annotations

from collections.abc import Mapping
import math
from typing import Any

from core.types import AuctionState, Candidate, EdgeKind, Profile, ScoreResult, SetupKind

EPS = 1e-12
SCORE_KEYS: tuple[str, ...] = (
    "value",
    "poc",
    "agreement",
    "participation",
    "cost_room",
)


def _require_finite(value: Any, name: str) -> float:
    """Validate that ``value`` is a finite real number (excluding booleans)."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return float(value)


def _require_non_negative_finite(value: Any, name: str) -> float:
    """Validate that ``value`` is a finite real number >= 0.0."""
    num = _require_finite(value, name)
    if num < 0.0:
        raise ValueError(f"{name} must be >= 0.0, got {value!r}")
    return 0.0 if num == 0.0 else num


def _require_positive_finite(value: Any, name: str) -> float:
    """Validate that ``value`` is a finite real number > 0.0."""
    num = _require_finite(value, name)
    if num <= 0.0:
        raise ValueError(f"{name} must be > 0.0, got {value!r}")
    return num


def _parse_weights(config: Mapping[str, Any]) -> tuple[dict[str, float], float]:
    """Validate score weights and return normalized weights with active weight sum."""
    score_cfg = config.get("score")
    if not isinstance(score_cfg, Mapping):
        raise ValueError("config['score'] must be a mapping")
    weights_cfg = score_cfg.get("weights")
    if not isinstance(weights_cfg, Mapping):
        raise ValueError("config['score']['weights'] must be a mapping")

    weights: dict[str, float] = {}
    for key in SCORE_KEYS:
        if key not in weights_cfg:
            raise ValueError(f"missing required score weight key: {key!r}")
        weights[key] = _require_non_negative_finite(weights_cfg[key], f"weights[{key!r}]")

    active_weight_sum = sum(weights[key] for key in SCORE_KEYS if weights[key] > 0.0)
    if active_weight_sum <= 0.0:
        raise ValueError("at least one score weight must be positive")
    return weights, active_weight_sum


def _score_value(setup: SetupKind, excursion_atr: float) -> float:
    """Return normalized ``value`` factor in {0.0, 0.5, 1.0}."""
    if setup == "rejection":
        if excursion_atr + EPS >= 0.4:
            return 1.0
        if excursion_atr + EPS >= 0.15:
            return 0.5
        return 0.0
    if setup == "acceptance":
        if excursion_atr + EPS >= 0.25:
            return 1.0
        if excursion_atr > 0.0:
            return 0.5
        return 0.0
    raise ValueError(f"unsupported setup: {setup!r}")


def _score_poc(
    setup: SetupKind,
    poc_mig: float,
    directional_poc_mig: float,
) -> float:
    """Return normalized ``poc`` factor in {0.0, 0.5, 1.0}."""
    if setup == "rejection":
        abs_mig = abs(poc_mig)
        if abs_mig <= 2.0 + EPS:
            return 1.0
        if abs_mig <= 4.0 + EPS:
            return 0.5
        return 0.0
    if setup == "acceptance":
        if directional_poc_mig + EPS >= 3.0:
            return 1.0
        if directional_poc_mig + EPS >= 1.0:
            return 0.5
        return 0.0
    raise ValueError(f"unsupported setup: {setup!r}")


def _score_agreement(
    vol_profile: Profile,
    tpo_profile: Profile,
    edge: EdgeKind,
    bin_size: float,
) -> tuple[float, float, float]:
    """Return ``(factor, poc_diff_bins, edge_diff_bins)`` for Volume vs TPO agreement."""
    poc_diff_bins = abs(vol_profile.poc - tpo_profile.poc) / bin_size
    if edge == "vah":
        vol_edge = vol_profile.vah
        tpo_edge = tpo_profile.vah
    elif edge == "val":
        vol_edge = vol_profile.val
        tpo_edge = tpo_profile.val
    else:
        raise ValueError(f"unsupported edge: {edge!r}")

    edge_diff_bins = abs(vol_edge - tpo_edge) / bin_size
    poc_ok = poc_diff_bins <= 2.0 + EPS
    edge_ok = edge_diff_bins <= 2.0 + EPS
    if poc_ok and edge_ok:
        factor = 1.0
    elif poc_ok:
        factor = 0.5
    else:
        factor = 0.0
    return factor, poc_diff_bins, edge_diff_bins


def _score_participation(
    trigger_volume: float,
    mean_bar_volume: float,
) -> tuple[float, float]:
    """Return ``(factor, rel_volume)`` for trigger-bar tick volume participation."""
    rel_volume = (trigger_volume / mean_bar_volume) if mean_bar_volume > 0.0 else 0.0
    if rel_volume + EPS >= 1.2:
        factor = 1.0
    elif rel_volume + EPS >= 1.0:
        factor = 0.5
    else:
        factor = 0.0
    return factor, rel_volume


def _score_cost_room(
    spread: float,
    entry: float,
    t1: float,
    r_distance: float,
) -> tuple[float, float, float]:
    """Return ``(factor, spread_r_ratio, t1_r)`` for spread cost and T1 distance."""
    spread_r_ratio = spread / r_distance
    t1_r = abs(t1 - entry) / r_distance
    cost_ok = spread_r_ratio <= 0.08 + EPS
    room_ok = t1_r + EPS >= 1.5
    if cost_ok and room_ok:
        factor = 1.0
    elif cost_ok != room_ok:
        factor = 0.5
    else:
        factor = 0.0
    return factor, spread_r_ratio, t1_r


def score(
    candidate: Candidate,
    auction_state: AuctionState,
    config: Mapping[str, Any],
) -> ScoreResult:
    """Compute a 0-100 confluence ``ScoreResult`` with automatic zero-weight rescaling."""
    weights, active_weight_sum = _parse_weights(config)
    bin_size = _require_positive_finite(auction_state.bin_size, "bin_size")

    excursion_atr = _require_finite(candidate.excursion_atr, "excursion_atr")
    entry = _require_finite(candidate.entry, "entry")
    t1 = _require_finite(candidate.t1, "t1")
    r_distance = _require_positive_finite(candidate.r_distance, "r_distance")
    poc_mig = _require_finite(auction_state.poc_migration, "poc_migration")
    spread = _require_finite(auction_state.spread, "spread")
    trigger_volume = _require_finite(auction_state.trigger_bar.volume, "trigger_bar.volume")
    mean_bar_volume = _require_finite(auction_state.mean_bar_volume, "mean_bar_volume")

    if candidate.side == "long":
        directional_poc_mig = poc_mig
    elif candidate.side == "short":
        directional_poc_mig = 0.0 if poc_mig == 0.0 else -poc_mig
    else:
        raise ValueError(f"unsupported side: {candidate.side!r}")

    value_factor = _score_value(candidate.setup, excursion_atr)
    poc_factor = _score_poc(candidate.setup, poc_mig, directional_poc_mig)
    agreement_factor, poc_diff_bins, edge_diff_bins = _score_agreement(
        auction_state.vol_profile,
        auction_state.tpo_profile,
        candidate.edge,
        bin_size,
    )
    participation_factor, rel_volume = _score_participation(
        trigger_volume,
        mean_bar_volume,
    )
    cost_room_factor, spread_r_ratio, t1_r = _score_cost_room(
        spread,
        entry,
        t1,
        r_distance,
    )

    factors_map = {
        "value": value_factor,
        "poc": poc_factor,
        "agreement": agreement_factor,
        "participation": participation_factor,
        "cost_room": cost_room_factor,
    }
    weighted_points_map = {
        key: (
            0.0
            if weights[key] == 0.0
            else 100.0 * factors_map[key] * (weights[key] / active_weight_sum)
        )
        for key in SCORE_KEYS
    }
    total = min(100.0, max(0.0, round(sum(weighted_points_map.values()), 10)))

    return ScoreResult(
        total=total,
        factors=tuple((key, factors_map[key]) for key in SCORE_KEYS),
        weighted_points=tuple((key, weighted_points_map[key]) for key in SCORE_KEYS),
        raw_metrics=(
            ("excursion_atr", excursion_atr),
            ("poc_migration", poc_mig),
            ("directional_poc_mig", directional_poc_mig),
            ("poc_diff_bins", poc_diff_bins),
            ("edge_diff_bins", edge_diff_bins),
            ("rel_volume", rel_volume),
            ("spread_r_ratio", spread_r_ratio),
            ("t1_r", t1_r),
        ),
    )


__all__ = ["EPS", "SCORE_KEYS", "score"]
