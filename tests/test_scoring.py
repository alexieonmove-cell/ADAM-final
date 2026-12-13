"""Unit tests for ``core/scoring.py`` (Task 7: Confluence scoring and weight rescaling)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import math
from typing import Any

import pytest

from core.scoring import score
from core.types import (
    AuctionState,
    Bar,
    Candidate,
    EdgeKind,
    Profile,
    ScoreResult,
    SetupKind,
    Side,
)

T0 = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
T5 = T0 + timedelta(minutes=5)
TICK_SIZE = 0.00001
PIP_SIZE = 0.0001
BIN_SIZE = 0.00020

EXPECTED_WEIGHT_KEYS = ("value", "poc", "agreement", "participation", "cost_room")
EXPECTED_METRIC_KEYS = (
    "excursion_atr",
    "poc_migration",
    "directional_poc_mig",
    "poc_diff_bins",
    "edge_diff_bins",
    "rel_volume",
    "spread_r_ratio",
    "t1_r",
)


def _make_config(
    *,
    weights_overrides: dict[str, Any] | None = None,
    weights: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build score configuration matching ``config.yaml`` defaults."""
    resolved_weights: dict[str, Any] = (
        dict(weights)
        if weights is not None
        else {
            "value": 30,
            "poc": 20,
            "agreement": 20,
            "participation": 15,
            "cost_room": 15,
        }
    )
    if weights_overrides:
        resolved_weights.update(weights_overrides)
    return {
        "score": {
            "threshold": 70,
            "weights": resolved_weights,
        }
    }


def _bar(volume: int = 120) -> Bar:
    """Create a valid 5-minute trigger Bar with the given tick volume."""
    return Bar(
        open_time_utc=T0,
        close_time_utc=T5,
        open=1.10100,
        high=1.10250,
        low=1.10050,
        close=1.10150,
        volume=volume,
    )


def _profile(
    val: float = 1.10000,
    poc: float = 1.10200,
    vah: float = 1.10400,
    bin_size: float = BIN_SIZE,
) -> Profile:
    """Create a valid Profile fixture."""
    return Profile(
        poc=poc,
        vah=vah,
        val=val,
        bin_size=bin_size,
        total_volume=1000.0,
        bins=((val, 250.0), (poc, 500.0), (vah, 250.0)),
    )


def _make_candidate(
    *,
    setup: SetupKind = "rejection",
    side: Side = "short",
    edge: EdgeKind = "vah",
    entry: float = 1.10300,
    stop: float = 1.10400,
    t1: float = 1.10150,
    t2: float = 1.10000,
    r_distance: float = 0.00100,
    excursion_atr: float = 0.40,
) -> Candidate:
    """Create a Candidate fixture with defaults yielding 1.0 on ``value`` and ``cost_room``."""
    return Candidate(
        pair="EUR_USD",
        mode="scalp",
        setup=setup,
        side=side,
        edge=edge,
        order_type="market" if setup == "rejection" else "limit",
        bar_close_utc=T5,
        entry=entry,
        stop=stop,
        t1=t1,
        t2=t2,
        r_distance=r_distance,
        excursion_atr=excursion_atr,
        limit_ttl_bars=None if setup == "rejection" else 12,
    )


def _make_auction_state(
    *,
    bin_size: float = BIN_SIZE,
    vol_profile: Profile | None = None,
    tpo_profile: Profile | None = None,
    ref_profile: Profile | None = None,
    poc_migration: float = 0.0,
    trigger_volume: int = 120,
    mean_bar_volume: float = 100.0,
    spread: float = 0.00008,
) -> AuctionState:
    """Create an AuctionState fixture with defaults yielding 1.0 on POC, agreement, participation."""
    default_prof = _profile(bin_size=bin_size if bin_size > 0.0 else BIN_SIZE)
    vp = vol_profile or default_prof
    tp = tpo_profile or default_prof
    rp = ref_profile or vp
    bar = _bar(volume=trigger_volume)
    return AuctionState(
        pair="EUR_USD",
        mode="scalp",
        bar_close_utc=T5,
        decision_bars=(bar,),
        accept_bars=(bar,),
        trigger_bar=bar,
        spread=spread,
        tick_size=TICK_SIZE,
        pip_size=PIP_SIZE,
        atr=0.00100,
        bin_size=bin_size,
        vol_profile=vp,
        tpo_profile=tp,
        ref_profile=rp,
        is_frozen=True,
        excursion_high=1.10450,
        excursion_low=1.10050,
        poc_migration=poc_migration,
        median_bar_range=bar.range,
        mean_bar_volume=mean_bar_volume,
        is_mature=True,
        both_edges_hit=False,
    )


def _factors(result: ScoreResult) -> dict[str, float]:
    return dict(result.factors)


def _points(result: ScoreResult) -> dict[str, float]:
    return dict(result.weighted_points)


def _metrics(result: ScoreResult) -> dict[str, float]:
    return dict(result.raw_metrics)


# ---------------------------------------------------------------------------
# Component 1: value (Rejection and Acceptance, all 3 tiers + boundaries)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("excursion_atr", "expected_factor"),
    [
        (0.55, 1.0),
        (0.4, 1.0),
        (0.39999999999999997, 1.0),  # float division noise for 0.4
        (0.4 - 5e-13, 1.0),  # within EPS = 1e-12
        ((1.10440 - 1.10400) / 0.00100, 1.0),  # realistic IEEE-754 price diff ratio
        (0.3999, 0.5),
        (0.25, 0.5),
        (0.15, 0.5),
        (0.15 - 5e-13, 0.5),  # within EPS = 1e-12
        (0.1499, 0.0),
        (0.0, 0.0),
    ],
)
def test_value_component_rejection_tiers_and_boundaries(
    excursion_atr: float,
    expected_factor: float,
) -> None:
    """Rejection ``value`` scores {1.0, 0.5, 0.0} at 0.4 and 0.15 ATR with EPS."""
    candidate = _make_candidate(setup="rejection", excursion_atr=excursion_atr)
    result = score(candidate, _make_auction_state(), _make_config())
    assert _factors(result)["value"] == expected_factor


@pytest.mark.parametrize(
    ("excursion_atr", "expected_factor"),
    [
        (0.40, 1.0),
        (0.25, 1.0),
        (0.25 - 5e-13, 1.0),  # within EPS = 1e-12
        ((1.10425 - 1.10400) / 0.00100, 1.0),
        (0.2499, 0.5),
        (0.05, 0.5),
        (1e-9, 0.5),
        (0.0, 0.0),  # strictly > 0.0 required for 0.5
        (-0.05, 0.0),
    ],
)
def test_value_component_acceptance_tiers_and_boundaries(
    excursion_atr: float,
    expected_factor: float,
) -> None:
    """Acceptance ``value`` scores {1.0, 0.5, 0.0} at >= 0.25 ATR and > 0.0."""
    candidate = _make_candidate(
        setup="acceptance",
        side="long",
        edge="vah",
        entry=1.10400,
        stop=1.10200,
        t1=1.10700,
        t2=1.11000,
        r_distance=0.00200,
        excursion_atr=excursion_atr,
    )
    result = score(
        candidate,
        _make_auction_state(poc_migration=3.0, spread=0.00010),
        _make_config(),
    )
    assert _factors(result)["value"] == expected_factor


# ---------------------------------------------------------------------------
# Component 2: poc (Rejection unsigned, Acceptance long/short directional)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("side", "poc_migration", "expected_factor"),
    [
        ("short", 0.0, 1.0),
        ("short", 2.0, 1.0),
        ("short", -2.0, 1.0),
        ("long", 2.0 + 5e-13, 1.0),
        ("long", -2.0 - 5e-13, 1.0),
        ("short", 2.01, 0.5),
        ("long", -3.5, 0.5),
        ("short", 4.0, 0.5),
        ("long", -4.0, 0.5),
        ("short", 4.0 + 5e-13, 0.5),
        ("long", -4.0 - 5e-13, 0.5),
        ("short", 4.01, 0.0),
        ("long", -4.01, 0.0),
    ],
)
def test_poc_component_rejection_unsigned_tiers_and_boundaries(
    side: Side,
    poc_migration: float,
    expected_factor: float,
) -> None:
    """Rejection ``poc`` uses abs(poc_migration) at <= 2.0 and <= 4.0 bins with EPS."""
    candidate = _make_candidate(
        setup="rejection",
        side=side,
        edge="vah" if side == "short" else "val",
        entry=1.10300,
        stop=1.10400 if side == "short" else 1.10200,
        t1=1.10150 if side == "short" else 1.10450,
        t2=1.10000 if side == "short" else 1.10600,
        r_distance=0.00100,
    )
    result = score(
        candidate,
        _make_auction_state(poc_migration=poc_migration),
        _make_config(),
    )
    assert _factors(result)["poc"] == expected_factor


@pytest.mark.parametrize(
    ("poc_migration", "expected_factor"),
    [
        (4.5, 1.0),
        (3.0, 1.0),
        (3.0 - 5e-13, 1.0),
        (2.99, 0.5),
        (1.0, 0.5),
        (1.0 - 5e-13, 0.5),
        (0.99, 0.0),
        (0.0, 0.0),
        (-3.0, 0.0),  # opposite direction on long break
    ],
)
def test_poc_component_acceptance_long_directional_tiers(
    poc_migration: float,
    expected_factor: float,
) -> None:
    """Long Acceptance ``poc`` requires positive migration >= 3.0 (1.0) or >= 1.0 (0.5)."""
    candidate = _make_candidate(
        setup="acceptance",
        side="long",
        edge="vah",
        entry=1.10400,
        stop=1.10200,
        t1=1.10700,
        t2=1.11000,
        r_distance=0.00200,
        excursion_atr=0.30,
    )
    result = score(
        candidate,
        _make_auction_state(poc_migration=poc_migration),
        _make_config(),
    )
    assert _factors(result)["poc"] == expected_factor


@pytest.mark.parametrize(
    ("poc_migration", "expected_factor"),
    [
        (-4.5, 1.0),
        (-3.0, 1.0),
        (-3.0 + 5e-13, 1.0),  # directional = +3.0 - 5e-13 >= 3.0 - EPS
        (-2.99, 0.5),
        (-1.0, 0.5),
        (-1.0 + 5e-13, 0.5),
        (-0.99, 0.0),
        (0.0, 0.0),
        (1.5, 0.0),  # positive migration opposes short break
        (3.0, 0.0),  # strongly positive migration scores 0.0 on short break
    ],
)
def test_poc_component_acceptance_short_requires_negative_migration(
    poc_migration: float,
    expected_factor: float,
) -> None:
    """Short Acceptance ``poc`` requires NEGATIVE migration <= -3.0 (1.0) or <= -1.0 (0.5)."""
    candidate = _make_candidate(
        setup="acceptance",
        side="short",
        edge="val",
        entry=1.10000,
        stop=1.10200,
        t1=1.09700,
        t2=1.09400,
        r_distance=0.00200,
        excursion_atr=0.30,
    )
    result = score(
        candidate,
        _make_auction_state(poc_migration=poc_migration),
        _make_config(),
    )
    assert _factors(result)["poc"] == expected_factor


# ---------------------------------------------------------------------------
# Component 3: agreement (Active edge selection, POC priority, EPS)
# ---------------------------------------------------------------------------


def test_agreement_component_edge_selection_and_poc_priority() -> None:
    """``agreement`` checks active edge only and requires POC agreement for >= 0.5."""
    # bin_size = 0.00020 -> 2 bins = 0.00040
    vol_prof = _profile(val=1.10000, poc=1.10200, vah=1.10400, bin_size=BIN_SIZE)

    # edge="vah": VAH agrees (1 bin), VAL disagrees (10 bins) -> 1.0
    tpo_vah_ok_val_far = _profile(val=1.09800, poc=1.10200, vah=1.10420, bin_size=BIN_SIZE)
    res_vah_ok = score(
        _make_candidate(edge="vah", side="short"),
        _make_auction_state(vol_profile=vol_prof, tpo_profile=tpo_vah_ok_val_far),
        _make_config(),
    )
    assert _factors(res_vah_ok)["agreement"] == 1.0
    assert _metrics(res_vah_ok)["edge_diff_bins"] == pytest.approx(1.0)

    # edge="vah": POC agrees (0 bins), VAH disagrees (2.5 bins), VAL agrees (0 bins) -> 0.5
    tpo_vah_far_val_ok = _profile(val=1.10000, poc=1.10200, vah=1.10450, bin_size=BIN_SIZE)
    res_vah_half = score(
        _make_candidate(edge="vah", side="short"),
        _make_auction_state(vol_profile=vol_prof, tpo_profile=tpo_vah_far_val_ok),
        _make_config(),
    )
    assert _factors(res_vah_half)["agreement"] == 0.5
    assert _metrics(res_vah_half)["edge_diff_bins"] == pytest.approx(2.5)

    # edge="val": VAL agrees (1 bin), VAH disagrees (10 bins) -> 1.0
    tpo_val_ok_vah_far = _profile(val=1.09980, poc=1.10200, vah=1.10600, bin_size=BIN_SIZE)
    res_val_ok = score(
        _make_candidate(edge="val", side="long", entry=1.10100, stop=1.10000, t1=1.10250, t2=1.10400),
        _make_auction_state(vol_profile=vol_prof, tpo_profile=tpo_val_ok_vah_far),
        _make_config(),
    )
    assert _factors(res_val_ok)["agreement"] == 1.0
    assert _metrics(res_val_ok)["edge_diff_bins"] == pytest.approx(1.0)

    # edge="val": POC agrees (0 bins), VAL disagrees (3 bins), VAH agrees (0 bins) -> 0.5
    tpo_val_far_vah_ok = _profile(val=1.09940, poc=1.10200, vah=1.10400, bin_size=BIN_SIZE)
    res_val_half = score(
        _make_candidate(edge="val", side="long", entry=1.10100, stop=1.10000, t1=1.10250, t2=1.10400),
        _make_auction_state(vol_profile=vol_prof, tpo_profile=tpo_val_far_vah_ok),
        _make_config(),
    )
    assert _factors(res_val_half)["agreement"] == 0.5
    assert _metrics(res_val_half)["edge_diff_bins"] == pytest.approx(3.0)

    # POC disagrees (2.5 bins) even though active edge agrees (0 bins) -> 0.0
    tpo_poc_far_edge_exact = _profile(val=1.10000, poc=1.10250, vah=1.10400, bin_size=BIN_SIZE)
    res_poc_bad = score(
        _make_candidate(edge="vah", side="short"),
        _make_auction_state(vol_profile=vol_prof, tpo_profile=tpo_poc_far_edge_exact),
        _make_config(),
    )
    assert _factors(res_poc_bad)["agreement"] == 0.0


def test_agreement_component_exact_and_fp_boundaries() -> None:
    """``agreement`` handles exact 2.0-bin diffs and IEEE-754 division noise."""
    vol_prof = _profile(val=1.10000, poc=1.10200, vah=1.10400, bin_size=BIN_SIZE)
    # 1.10240 - 1.10200 = 0.000400000000000178 in binary float -> / 0.00020 > 2.0 without EPS
    tpo_exact_2 = _profile(val=1.10000, poc=1.10240, vah=1.10440, bin_size=BIN_SIZE)
    res_exact = score(
        _make_candidate(edge="vah", side="short"),
        _make_auction_state(vol_profile=vol_prof, tpo_profile=tpo_exact_2),
        _make_config(),
    )
    assert _factors(res_exact)["agreement"] == 1.0

    # 2.01 bins fails 2.0 + EPS
    tpo_over = _profile(val=1.10000, poc=1.102402, vah=1.10400, bin_size=BIN_SIZE)
    res_over = score(
        _make_candidate(edge="vah", side="short"),
        _make_auction_state(vol_profile=vol_prof, tpo_profile=tpo_over),
        _make_config(),
    )
    assert _factors(res_over)["agreement"] == 0.0


# ---------------------------------------------------------------------------
# Component 4: participation (tiers, boundaries, zero mean_bar_volume guard)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("trigger_volume", "mean_bar_volume", "expected_factor"),
    [
        (150, 100.0, 1.0),
        (120, 100.0, 1.0),
        (12, 10.000000000004, 1.0),  # 1.19999999999952 -> within EPS of 1.2
        (119, 100.0, 0.5),
        (100, 100.0, 0.5),
        (10, 10.000000000005, 0.5),  # 0.99999999999950 -> within EPS of 1.0
        (99, 100.0, 0.0),
        (0, 100.0, 0.0),
    ],
)
def test_participation_component_tiers_and_boundaries(
    trigger_volume: int,
    mean_bar_volume: float,
    expected_factor: float,
) -> None:
    """``participation`` scores {1.0, 0.5, 0.0} at 1.2x and 1.0x relative volume with EPS."""
    result = score(
        _make_candidate(),
        _make_auction_state(trigger_volume=trigger_volume, mean_bar_volume=mean_bar_volume),
        _make_config(),
    )
    assert _factors(result)["participation"] == expected_factor


def test_participation_zero_mean_bar_volume_guard() -> None:
    """Zero (or non-positive) ``mean_bar_volume`` safely produces 0.0 without ZeroDivisionError."""
    result = score(
        _make_candidate(),
        _make_auction_state(trigger_volume=150, mean_bar_volume=0.0),
        _make_config(),
    )
    assert _factors(result)["participation"] == 0.0
    assert _metrics(result)["rel_volume"] == 0.0


# ---------------------------------------------------------------------------
# Component 5: cost_room (tiers, boundaries, long and short symmetry)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("side", "entry", "stop", "t1", "r_distance", "spread", "expected_factor"),
    [
        # Exact boundaries: spread/R = 0.08, t1/R = 1.5 -> both hold (1.0)
        ("short", 1.10300, 1.10400, 1.10150, 0.00100, 0.00008, 1.0),
        ("long", 1.10100, 1.10000, 1.10250, 0.00100, 0.00008, 1.0),
        # Realistic IEEE-754 subtraction noise from setups (spread/R > 0.08 on long, t1_r < 1.5 on short)
        ("long", 1.10100, 1.10000, 1.10250, 1.10100 - 1.10000, 0.00008, 1.0),
        ("short", 1.10300, 1.10400, 1.10150, 1.10400 - 1.10300, 0.00008, 1.0),
        # Both ratios slightly outside exact threshold within EPS (spread/R ~ 0.08 + 2e-15, t1_r ~ 1.5 - 9e-14)
        ("long", 1.10100, 1.10000, 1.10250, 0.0010000000000001, 0.00008000000000001, 1.0),
        # Cost OK, Room too small -> 0.5
        ("short", 1.10300, 1.10400, 1.10151, 0.00100, 0.00005, 0.5),
        # Cost too high, Room OK -> 0.5
        ("long", 1.10100, 1.10000, 1.10300, 0.00100, 0.000081, 0.5),
        # Neither holds -> 0.0
        ("short", 1.10300, 1.10400, 1.10160, 0.00100, 0.00010, 0.0),
    ],
)
def test_cost_room_component_tiers_boundaries_and_symmetry(
    side: Side,
    entry: float,
    stop: float,
    t1: float,
    r_distance: float,
    spread: float,
    expected_factor: float,
) -> None:
    """``cost_room`` scores 1.0 (both), 0.5 (exactly one), 0.0 (neither) with EPS."""
    candidate = _make_candidate(
        side=side,
        edge="vah" if side == "short" else "val",
        entry=entry,
        stop=stop,
        t1=t1,
        t2=1.10000 if side == "short" else 1.10400,
        r_distance=r_distance,
    )
    result = score(
        candidate,
        _make_auction_state(spread=spread),
        _make_config(),
    )
    assert _factors(result)["cost_room"] == expected_factor


# ---------------------------------------------------------------------------
# Weight rescaling, totals, tuple structure, and raw_metrics
# ---------------------------------------------------------------------------


def test_default_weights_all_one_all_zero_and_hand_worked_mixed() -> None:
    """Default weights (30, 20, 20, 15, 15) compute exact total and weighted points."""
    cfg = _make_config()

    # All 1.0 -> 100.0
    res_full = score(_make_candidate(), _make_auction_state(), cfg)
    assert res_full.total == 100.0
    assert res_full.factors == (
        ("value", 1.0),
        ("poc", 1.0),
        ("agreement", 1.0),
        ("participation", 1.0),
        ("cost_room", 1.0),
    )
    assert res_full.weighted_points == (
        ("value", 30.0),
        ("poc", 20.0),
        ("agreement", 20.0),
        ("participation", 15.0),
        ("cost_room", 15.0),
    )

    # All 0.0 -> 0.0
    vol_prof = _profile(val=1.10000, poc=1.10200, vah=1.10400, bin_size=BIN_SIZE)
    tpo_far = _profile(val=1.09900, poc=1.10300, vah=1.10500, bin_size=BIN_SIZE)
    cand_zero = _make_candidate(excursion_atr=0.10, t1=1.10180)
    state_zero = _make_auction_state(
        vol_profile=vol_prof,
        tpo_profile=tpo_far,
        poc_migration=5.0,
        trigger_volume=80,
        mean_bar_volume=100.0,
        spread=0.00010,
    )
    res_zero = score(cand_zero, state_zero, cfg)
    assert res_zero.total == 0.0
    assert res_zero.factors == (
        ("value", 0.0),
        ("poc", 0.0),
        ("agreement", 0.0),
        ("participation", 0.0),
        ("cost_room", 0.0),
    )
    assert res_zero.weighted_points == (
        ("value", 0.0),
        ("poc", 0.0),
        ("agreement", 0.0),
        ("participation", 0.0),
        ("cost_room", 0.0),
    )

    # Mixed hand-worked: value=1.0 (30), poc=0.5 (10), agreement=0.0 (0), participation=1.0 (15), cost_room=0.5 (7.5) -> 62.5
    cand_mixed = _make_candidate(excursion_atr=0.45, t1=1.10180)  # t1_r = 1.2 < 1.5, spread_r = 0.08 -> cost_room=0.5
    state_mixed = _make_auction_state(
        vol_profile=vol_prof,
        tpo_profile=tpo_far,  # agreement = 0.0
        poc_migration=3.0,  # poc = 0.5
        trigger_volume=130,  # participation = 1.0
        mean_bar_volume=100.0,
        spread=0.00008,
    )
    res_mixed = score(cand_mixed, state_mixed, cfg)
    assert res_mixed.factors == (
        ("value", 1.0),
        ("poc", 0.5),
        ("agreement", 0.0),
        ("participation", 1.0),
        ("cost_room", 0.5),
    )
    assert res_mixed.weighted_points == (
        ("value", 30.0),
        ("poc", 10.0),
        ("agreement", 0.0),
        ("participation", 15.0),
        ("cost_room", 7.5),
    )
    assert res_mixed.total == 62.5


def test_weight_rescaling_participation_zero_rescales_remaining_85() -> None:
    """Setting ``participation: 0`` rescales the remaining active weights (sum=85) to 0-100."""
    cfg = _make_config(weights_overrides={"participation": 0})

    # Even with trigger_volume=0 (factor=0.0), active components all 1.0 -> 100.0
    res_full = score(
        _make_candidate(),
        _make_auction_state(trigger_volume=0, mean_bar_volume=100.0),
        cfg,
    )
    assert res_full.total == 100.0
    pts_full = _points(res_full)
    assert pts_full["participation"] == 0.0
    assert pts_full["value"] == pytest.approx(100.0 * 30.0 / 85.0)
    assert pts_full["poc"] == pytest.approx(100.0 * 20.0 / 85.0)
    assert pts_full["agreement"] == pytest.approx(100.0 * 20.0 / 85.0)
    assert pts_full["cost_room"] == pytest.approx(100.0 * 15.0 / 85.0)

    # Mixed active factors: value=1.0, poc=0.5, agreement=1.0, cost_room=0.5 -> (30 + 10 + 20 + 7.5) / 85 * 100
    cand_mixed = _make_candidate(excursion_atr=0.45, t1=1.10180)
    state_mixed = _make_auction_state(
        poc_migration=3.0,  # poc = 0.5
        trigger_volume=150,  # factor=1.0, but weight=0 so points must be exact 0.0
        spread=0.00008,
    )
    res_mixed = score(cand_mixed, state_mixed, cfg)
    pts_mixed = _points(res_mixed)
    assert pts_mixed["participation"] == 0.0
    assert pts_mixed["value"] == pytest.approx(100.0 * 30.0 / 85.0)
    assert pts_mixed["poc"] == pytest.approx(100.0 * 0.5 * 20.0 / 85.0)
    assert pts_mixed["agreement"] == pytest.approx(100.0 * 20.0 / 85.0)
    assert pts_mixed["cost_room"] == pytest.approx(100.0 * 0.5 * 15.0 / 85.0)
    assert res_mixed.total == round(100.0 * 67.5 / 85.0, 10)


def test_weight_rescaling_single_active_component() -> None:
    """Turning off 4 weights leaves 1 active component scaling directly to {100.0, 50.0, 0.0}."""
    cfg = _make_config(
        weights={
            "value": 0,
            "poc": 0,
            "agreement": 20,
            "participation": 0,
            "cost_room": 0,
        }
    )
    vol_prof = _profile(val=1.10000, poc=1.10200, vah=1.10400, bin_size=BIN_SIZE)

    res_full = score(
        _make_candidate(),
        _make_auction_state(vol_profile=vol_prof, tpo_profile=vol_prof),
        cfg,
    )
    assert res_full.total == 100.0
    assert res_full.weighted_points == (
        ("value", 0.0),
        ("poc", 0.0),
        ("agreement", 100.0),
        ("participation", 0.0),
        ("cost_room", 0.0),
    )

    tpo_half = _profile(val=1.10000, poc=1.10200, vah=1.10500, bin_size=BIN_SIZE)
    res_half = score(
        _make_candidate(edge="vah"),
        _make_auction_state(vol_profile=vol_prof, tpo_profile=tpo_half),
        cfg,
    )
    assert res_half.total == 50.0
    assert _points(res_half)["agreement"] == 50.0

    tpo_zero = _profile(val=1.10000, poc=1.10300, vah=1.10400, bin_size=BIN_SIZE)
    res_zero = score(
        _make_candidate(edge="vah"),
        _make_auction_state(vol_profile=vol_prof, tpo_profile=tpo_zero),
        cfg,
    )
    assert res_zero.total == 0.0
    assert _points(res_zero)["agreement"] == 0.0


def test_weight_rescaling_custom_non_100_weight_sums() -> None:
    """Arbitrary positive weight sums (e.g., 1,1,1,1,1 or 1,1,1,0,0) rescale cleanly to 0-100."""
    equal_cfg = _make_config(
        weights={
            "value": 1,
            "poc": 1,
            "agreement": 1,
            "participation": 1,
            "cost_room": 1,
        }
    )
    res_equal_full = score(_make_candidate(), _make_auction_state(), equal_cfg)
    assert res_equal_full.total == 100.0
    assert res_equal_full.weighted_points == (
        ("value", 20.0),
        ("poc", 20.0),
        ("agreement", 20.0),
        ("participation", 20.0),
        ("cost_room", 20.0),
    )

    # Mixed under equal weights: 1.0, 0.5, 1.0, 0.0, 0.5 -> (1 + 0.5 + 1 + 0 + 0.5) / 5 * 100 = 60.0
    res_equal_mixed = score(
        _make_candidate(excursion_atr=0.45, t1=1.10180),
        _make_auction_state(poc_migration=3.0, trigger_volume=50, spread=0.00008),
        equal_cfg,
    )
    assert res_equal_mixed.total == 60.0

    # Sum=3 triggers repeating thirds; round(..., 10) keeps total exactly 100.0
    thirds_cfg = _make_config(
        weights={
            "value": 1,
            "poc": 1,
            "agreement": 1,
            "participation": 0,
            "cost_room": 0,
        }
    )
    res_thirds = score(_make_candidate(), _make_auction_state(), thirds_cfg)
    assert res_thirds.total == 100.0


def test_raw_metrics_contains_all_eight_keys_and_exact_values() -> None:
    """``raw_metrics`` emits all 8 keys in deterministic order with exact computed values."""
    vol_prof = _profile(val=1.10000, poc=1.10200, vah=1.10400, bin_size=0.00050)
    tpo_prof = _profile(val=1.10025, poc=1.10275, vah=1.10500, bin_size=0.00050)
    candidate = _make_candidate(
        setup="acceptance",
        side="short",
        edge="val",
        entry=1.10000,
        stop=1.10200,
        t1=1.09700,
        t2=1.09400,
        r_distance=0.00200,
        excursion_atr=0.35,
    )
    state = _make_auction_state(
        bin_size=0.00050,
        vol_profile=vol_prof,
        tpo_profile=tpo_prof,
        poc_migration=-2.5,
        trigger_volume=150,
        mean_bar_volume=100.0,
        spread=0.00010,
    )

    result = score(candidate, state, _make_config())
    assert tuple(k for k, _ in result.factors) == EXPECTED_WEIGHT_KEYS
    assert tuple(k for k, _ in result.weighted_points) == EXPECTED_WEIGHT_KEYS
    assert tuple(k for k, _ in result.raw_metrics) == EXPECTED_METRIC_KEYS

    metrics = _metrics(result)
    assert metrics["excursion_atr"] == pytest.approx(0.35)
    assert metrics["poc_migration"] == pytest.approx(-2.5)
    assert metrics["directional_poc_mig"] == pytest.approx(2.5)
    assert metrics["poc_diff_bins"] == pytest.approx(1.5)
    assert metrics["edge_diff_bins"] == pytest.approx(0.5)
    assert metrics["rel_volume"] == pytest.approx(1.5)
    assert metrics["spread_r_ratio"] == pytest.approx(0.05)
    assert metrics["t1_r"] == pytest.approx(1.5)


# ---------------------------------------------------------------------------
# Config & Input Validation Errors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("missing_key", EXPECTED_WEIGHT_KEYS)
def test_missing_weight_key_raises_value_error(missing_key: str) -> None:
    """Missing any required weight key raises ``ValueError``."""
    cfg = _make_config()
    del cfg["score"]["weights"][missing_key]
    with pytest.raises(ValueError, match=missing_key):
        score(_make_candidate(), _make_auction_state(), cfg)


@pytest.mark.parametrize(
    "bad_weight",
    [-1, -0.0001, True, False, math.nan, math.inf, -math.inf, "30", None],
)
def test_invalid_weight_value_raises_value_error(bad_weight: Any) -> None:
    """Negative, boolean, non-finite, or non-numeric weights raise ``ValueError``."""
    cfg = _make_config(weights_overrides={"value": bad_weight})
    with pytest.raises(ValueError):
        score(_make_candidate(), _make_auction_state(), cfg)


def test_all_zero_weights_raise_value_error() -> None:
    """All-zero weights raise ``ValueError``."""
    cfg = _make_config(weights={k: 0 for k in EXPECTED_WEIGHT_KEYS})
    with pytest.raises(ValueError, match="positive"):
        score(_make_candidate(), _make_auction_state(), cfg)


@pytest.mark.parametrize("bad_bin_size", [0.0, -0.0002, math.nan, math.inf])
def test_non_positive_or_non_finite_bin_size_raises_value_error(bad_bin_size: float) -> None:
    """``auction_state.bin_size <= 0`` or non-finite raises ``ValueError``."""
    with pytest.raises(ValueError):
        score(
            _make_candidate(),
            _make_auction_state(bin_size=bad_bin_size),
            _make_config(),
        )


def test_missing_score_or_weights_section_raises_value_error() -> None:
    """Missing ``score`` or ``weights`` mapping in config raises ``ValueError``."""
    with pytest.raises(ValueError):
        score(_make_candidate(), _make_auction_state(), {})
    with pytest.raises(ValueError):
        score(_make_candidate(), _make_auction_state(), {"score": {"threshold": 70}})


def test_short_zero_poc_migration_does_not_emit_negative_zero() -> None:
    """Short candidate with zero ``poc_migration`` emits positive 0.0 for ``directional_poc_mig``."""
    result = score(
        _make_candidate(side="short", edge="vah"),
        _make_auction_state(poc_migration=0.0),
        _make_config(),
    )
    val = _metrics(result)["directional_poc_mig"]
    assert val == 0.0
    assert math.copysign(1.0, val) == 1.0

