"""Tests for deterministic Steidlmayer Volume Profile construction in ``core/volume_profile.py``."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from core.types import Bar, Profile
from core.volume_profile import build_profile, price_to_bin_index

UTC = timezone.utc
T0 = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)


def _bar(
    minute_offset: int,
    low: float,
    high: float,
    volume: int,
    *,
    open_price: float | None = None,
    close_price: float | None = None,
) -> Bar:
    open_t = T0 + timedelta(minutes=minute_offset)
    o = low if open_price is None else open_price
    c = high if close_price is None else close_price
    return Bar(
        open_time_utc=open_t,
        close_time_utc=open_t + timedelta(minutes=1),
        open=o,
        high=high,
        low=low,
        close=c,
        volume=volume,
    )


def test_price_to_bin_index_floating_point_boundaries() -> None:
    """Exact decimal multiples do not truncate down due to float representation drift."""
    assert price_to_bin_index(1.1000, 0.0005) == 2200
    assert price_to_bin_index(1.1005, 0.0005) == 2201
    assert price_to_bin_index(1.1010, 0.0005) == 2202
    assert price_to_bin_index(1.10049, 0.0005) == 2200
    assert price_to_bin_index(1.10099, 0.0005) == 2201

    # 1.1003 / 0.0001 evaluates below 11003.0 in raw IEEE-754 float division.
    assert price_to_bin_index(1.1003, 0.0001) == 11003
    assert price_to_bin_index(1.1007, 0.0001) == 11007


@pytest.mark.parametrize(
    ("price", "bin_size"),
    [
        (1.1000, 0.0),
        (1.1000, -0.0005),
        (1.1000, float("nan")),
        (1.1000, float("inf")),
        (1.1000, float("-inf")),
        (1.1000, True),
        (1.1000, False),
        (float("nan"), 0.0005),
        (float("inf"), 0.0005),
        (float("-inf"), 0.0005),
    ],
)
def test_price_to_bin_index_rejects_invalid_inputs(price: float, bin_size: Any) -> None:
    """price_to_bin_index validates finite price and strictly positive finite bin_size."""
    with pytest.raises(ValueError):
        price_to_bin_index(price, bin_size)


def test_build_profile_hand_worked_multi_step_example() -> None:
    """Verify exact bins, total_volume, POC, VAL, and VAH against manual calculation."""
    bars = (
        _bar(0, low=1.1001, high=1.1004, open_price=1.1002, close_price=1.1003, volume=5),
        _bar(1, low=1.1011, high=1.1024, open_price=1.1012, close_price=1.1022, volume=24),
        _bar(2, low=1.1021, high=1.1034, open_price=1.1025, close_price=1.1030, volume=12),
        _bar(3, low=1.1030, high=1.1039, open_price=1.1032, close_price=1.1035, volume=19),
        _bar(4, low=1.1040, high=1.1059, open_price=1.1042, close_price=1.1055, volume=28),
        _bar(5, low=1.1060, high=1.1065, open_price=1.1061, close_price=1.1064, volume=12),
    )

    profile = build_profile(bars, bin_size=0.0010)

    assert isinstance(profile, Profile)
    assert profile.bin_size == 0.0010
    assert profile.total_volume == pytest.approx(100.0)
    assert profile.bins == (
        (1.1000, 5.0),
        (1.1010, 12.0),
        (1.1020, 18.0),
        (1.1030, 25.0),
        (1.1040, 14.0),
        (1.1050, 14.0),
        (1.1060, 12.0),
    )
    assert profile.poc == 1.1030
    assert profile.val == 1.1010
    assert profile.vah == 1.1050


def test_build_profile_eurusd_boundary_prices_without_drift() -> None:
    """Exact EUR/USD boundary prices land on canonical rounded bin prices without truncation."""
    bars = (
        _bar(0, low=1.1000, high=1.1000, volume=10),
        _bar(1, low=1.1005, high=1.1005, volume=30),
        _bar(2, low=1.1010, high=1.1010, volume=20),
    )

    profile = build_profile(bars, bin_size=0.0005)

    assert profile.bins == (
        (1.1000, 10.0),
        (1.1005, 30.0),
        (1.1010, 20.0),
    )
    assert profile.total_volume == 60.0
    assert profile.poc == 1.1005
    assert profile.val == 1.1005
    assert profile.vah == 1.1010


def test_volume_distribution_conservation_and_uniform_split() -> None:
    """Bar volume splits uniformly across touched bins and total volume is conserved."""
    # Bar 0: spans 3 bins [1.1000, 1.1005, 1.1010] -> 10/3 each
    # Bar 1: spans 7 bins [1.1005 .. 1.1035] -> 25/7 each
    bars = (
        _bar(0, low=1.1000, high=1.1010, volume=10),
        _bar(1, low=1.1005, high=1.1035, volume=25),
    )

    profile = build_profile(bars, bin_size=0.0005)

    expected_split_0 = 10.0 / 3.0
    expected_split_1 = 25.0 / 7.0
    expected_bins = [
        (1.1000, expected_split_0),
        (1.1005, expected_split_0 + expected_split_1),
        (1.1010, expected_split_0 + expected_split_1),
        (1.1015, expected_split_1),
        (1.1020, expected_split_1),
        (1.1025, expected_split_1),
        (1.1030, expected_split_1),
        (1.1035, expected_split_1),
    ]

    assert [p for p, _ in profile.bins] == [p for p, _ in expected_bins]
    for (_, actual_v), (_, expected_v) in zip(profile.bins, expected_bins, strict=True):
        assert actual_v == pytest.approx(expected_v)

    expected_total = sum(b.volume for b in bars)
    assert sum(v for _, v in profile.bins) == pytest.approx(expected_total)
    assert profile.total_volume == pytest.approx(expected_total)


def test_flat_bar_touches_single_bin() -> None:
    """A flat bar (high == low) assigns 100% of volume to a single bin."""
    flat = _bar(0, low=1.1025, high=1.1025, open_price=1.1025, close_price=1.1025, volume=75)

    profile = build_profile((flat,), bin_size=0.0005)

    assert profile.bins == ((1.1025, 75.0),)
    assert profile.total_volume == 75.0
    assert profile.poc == 1.1025
    assert profile.val == 1.1025
    assert profile.vah == 1.1025


def test_poc_tie_breaking_midpoint_preference_and_symmetric_lower_index() -> None:
    """POC ties prefer closest to midpoint, breaking exact symmetry to the lower bin."""
    # Case 1: Span 1.1000..1.1040 (midpoint 1.1020). Tied max=40 at 1.1000 (dist 2) and 1.1030 (dist 1).
    # 1.1030 is closer to midpoint -> POC must be 1.1030.
    bars_midpoint_pref = (
        _bar(0, low=1.1000, high=1.1000, volume=40),
        _bar(1, low=1.1030, high=1.1030, volume=40),
        _bar(2, low=1.1040, high=1.1040, volume=5),
    )
    p1 = build_profile(bars_midpoint_pref, bin_size=0.0010)
    assert p1.poc == 1.1030

    # Case 2: Span 1.1000..1.1040 (midpoint 1.1020). Tied max=40 at 1.1010 (dist 1) and 1.1030 (dist 1).
    # Symmetric distance -> lower bin 1.1010 wins.
    bars_sym_odd = (
        _bar(0, low=1.1000, high=1.1000, volume=5),
        _bar(1, low=1.1010, high=1.1010, volume=40),
        _bar(2, low=1.1030, high=1.1030, volume=40),
        _bar(3, low=1.1040, high=1.1040, volume=5),
    )
    p2 = build_profile(bars_sym_odd, bin_size=0.0010)
    assert p2.poc == 1.1010

    # Case 3: Even-count span 1.1000..1.1030 (midpoint 1.1015). Tied max=30 at 1.1010 and 1.1020 (both dist 0.5).
    # Symmetric distance -> lower bin 1.1010 wins.
    bars_sym_even = (
        _bar(0, low=1.1000, high=1.1000, volume=10),
        _bar(1, low=1.1010, high=1.1010, volume=30),
        _bar(2, low=1.1020, high=1.1020, volume=30),
        _bar(3, low=1.1030, high=1.1030, volume=10),
    )
    p3 = build_profile(bars_sym_even, bin_size=0.0010)
    assert p3.poc == 1.1010


def test_value_area_tie_breaking_equidistant_and_closer_to_poc() -> None:
    """VA ties expand up when equidistant from POC, otherwise expand the side closer to POC."""
    # Case 1: Equidistant tie on first expansion from POC (up_dist == down_dist == 0) -> expand UP.
    # Total=100, target=70. POC=1.1020 (50). up=[1103,1104] sum=25; down=[1101,1100] sum=25.
    bars_eq = (
        _bar(0, low=1.1000, high=1.1000, volume=10),
        _bar(1, low=1.1010, high=1.1010, volume=15),
        _bar(2, low=1.1020, high=1.1020, volume=50),
        _bar(3, low=1.1030, high=1.1030, volume=15),
        _bar(4, low=1.1040, high=1.1040, volume=10),
    )
    p_eq = build_profile(bars_eq, bin_size=0.0010)
    assert p_eq.poc == 1.1020
    assert p_eq.val == 1.1020
    assert p_eq.vah == 1.1040

    # Case 2: Iter 1 expands UP; Iter 2 ties (19 == 19), down boundary is closer (0 < 2) -> expand DOWN.
    bars_closer_down = (
        _bar(0, low=1.1000, high=1.1000, volume=1),
        _bar(1, low=1.1010, high=1.1010, volume=9),
        _bar(2, low=1.1020, high=1.1020, volume=10),
        _bar(3, low=1.1030, high=1.1030, volume=30),
        _bar(4, low=1.1040, high=1.1040, volume=12),
        _bar(5, low=1.1050, high=1.1050, volume=8),
        _bar(6, low=1.1060, high=1.1060, volume=10),
        _bar(7, low=1.1070, high=1.1070, volume=9),
    )
    p_down = build_profile(bars_closer_down, bin_size=0.0010)
    assert p_down.poc == 1.1030
    assert p_down.val == 1.1010
    assert p_down.vah == 1.1050

    # Case 3 (Mirror): Iter 1 expands DOWN; Iter 2 ties (19 == 19), up boundary is closer (0 < 2) -> expand UP.
    bars_closer_up = (
        _bar(0, low=1.1000, high=1.1000, volume=9),
        _bar(1, low=1.1010, high=1.1010, volume=10),
        _bar(2, low=1.1020, high=1.1020, volume=8),
        _bar(3, low=1.1030, high=1.1030, volume=12),
        _bar(4, low=1.1040, high=1.1040, volume=30),
        _bar(5, low=1.1050, high=1.1050, volume=10),
        _bar(6, low=1.1060, high=1.1060, volume=9),
        _bar(7, low=1.1070, high=1.1070, volume=1),
    )
    p_up = build_profile(bars_closer_up, bin_size=0.0010)
    assert p_up.poc == 1.1040
    assert p_up.val == 1.1020
    assert p_up.vah == 1.1060


def test_all_zero_volume_m1_bars_guard() -> None:
    """All-zero-volume bars return midpoint POC and full [min, max] Value Area and bins."""
    # Odd bin count: 2200..2204 -> poc_idx = (2200 + 2204) // 2 = 2202 (1.1010)
    bars_odd = (
        _bar(0, low=1.1000, high=1.1005, volume=0),
        _bar(1, low=1.1020, high=1.1020, volume=0),
    )
    p_odd = build_profile(bars_odd, bin_size=0.0005)
    assert p_odd.total_volume == 0.0
    assert p_odd.poc == 1.1010
    assert p_odd.val == 1.1000
    assert p_odd.vah == 1.1020
    assert p_odd.bins == (
        (1.1000, 0.0),
        (1.1005, 0.0),
        (1.1010, 0.0),
        (1.1015, 0.0),
        (1.1020, 0.0),
    )

    # Even bin count: 2200..2203 -> poc_idx = (2200 + 2203) // 2 = 2201 (1.1005)
    bars_even = (
        _bar(0, low=1.1000, high=1.1000, volume=0),
        _bar(1, low=1.1015, high=1.1015, volume=0),
    )
    p_even = build_profile(bars_even, bin_size=0.0005)
    assert p_even.total_volume == 0.0
    assert p_even.poc == 1.1005
    assert p_even.val == 1.1000
    assert p_even.vah == 1.1015


def test_gap_between_two_bar_clusters() -> None:
    """Untouched gap bins are omitted from bins when total_volume > 0 while VA spans cleanly."""
    bars = (
        _bar(0, low=1.1000, high=1.1000, volume=15),
        _bar(1, low=1.1010, high=1.1010, volume=40),
        _bar(2, low=1.1040, high=1.1040, volume=25),
        _bar(3, low=1.1050, high=1.1050, volume=20),
    )

    profile = build_profile(bars, bin_size=0.0010)

    assert profile.bins == (
        (1.1000, 15.0),
        (1.1010, 40.0),
        (1.1040, 25.0),
        (1.1050, 20.0),
    )
    assert profile.total_volume == 100.0
    assert profile.poc == 1.1010
    assert profile.val == 1.1000
    assert profile.vah == 1.1050


def test_custom_value_area_pct_and_dominant_poc() -> None:
    """Custom value_area_pct controls expansion breadth; dominant POC stops without expanding."""
    bars = (
        _bar(0, low=1.1000, high=1.1000, volume=5),
        _bar(1, low=1.1010, high=1.1010, volume=10),
        _bar(2, low=1.1020, high=1.1020, volume=60),
        _bar(3, low=1.1030, high=1.1030, volume=20),
        _bar(4, low=1.1040, high=1.1040, volume=5),
    )

    # POC alone has 60/100 = 60% -> with 0.50, stops at POC only.
    p50 = build_profile(bars, bin_size=0.0010, value_area_pct=0.50)
    assert (p50.val, p50.poc, p50.vah) == (1.1020, 1.1020, 1.1020)

    # With 0.70, expands up 2 bins (20+5=25 -> 85 >= 70).
    p70 = build_profile(bars, bin_size=0.0010, value_area_pct=0.70)
    assert (p70.val, p70.poc, p70.vah) == (1.1020, 1.1020, 1.1040)

    # With 1.00, expands all the way to cover [min, max].
    p100 = build_profile(bars, bin_size=0.0010, value_area_pct=1.0)
    assert (p100.val, p100.poc, p100.vah) == (1.1000, 1.1020, 1.1040)


def test_order_and_sequence_type_invariance() -> None:
    """Input bar order and container type do not affect result or mutate input."""
    bars_tuple = (
        _bar(0, low=1.1000, high=1.1015, volume=20),
        _bar(1, low=1.1010, high=1.1030, volume=45),
        _bar(2, low=1.1020, high=1.1040, volume=30),
    )
    scrambled_list = [bars_tuple[2], bars_tuple[0], bars_tuple[1]]
    snapshot_list = list(scrambled_list)

    expected = build_profile(bars_tuple, bin_size=0.0005)
    actual = build_profile(scrambled_list, bin_size=0.0005)

    assert scrambled_list == snapshot_list
    assert actual == expected


def test_invalid_inputs_raise_value_error() -> None:
    """Empty bars, non-positive/non-finite bin_size, and out-of-range value_area_pct raise ValueError."""
    valid_bar = (_bar(0, low=1.1000, high=1.1010, volume=10),)

    with pytest.raises(ValueError):
        build_profile((), bin_size=0.0005)
    with pytest.raises(ValueError):
        build_profile([], bin_size=0.0005)

    for bad_bin in (0.0, -0.0005, float("nan"), float("inf"), float("-inf"), True, False):
        with pytest.raises(ValueError):
            build_profile(valid_bar, bin_size=bad_bin)  # type: ignore[arg-type]

    for bad_pct in (0.0, -0.1, 1.0001, float("nan"), float("inf"), float("-inf"), True, False):
        with pytest.raises(ValueError):
            build_profile(valid_bar, bin_size=0.0005, value_area_pct=bad_pct)  # type: ignore[arg-type]


def test_value_area_single_bin_edge_and_one_sided_exhaustion() -> None:
    """VA expansion handles 1-bin remaining boundaries and stops expanding exhausted sides."""
    # Upper edge has only 1 bin above POC: tie on iter 1 expands up to max_idx, then iter 2 only has down.
    bars_upper_exhaust = (
        _bar(0, low=1.1000, high=1.1000, volume=20),
        _bar(1, low=1.1010, high=1.1010, volume=15),
        _bar(2, low=1.1020, high=1.1020, volume=10),
        _bar(3, low=1.1030, high=1.1030, volume=30),
        _bar(4, low=1.1040, high=1.1040, volume=25),
    )
    p_upper = build_profile(bars_upper_exhaust, bin_size=0.0010)
    assert (p_upper.val, p_upper.poc, p_upper.vah) == (1.1010, 1.1030, 1.1040)

    # Lower edge has only 1 bin below POC: iter 1 expands down to min_idx, then iter 2 only has up.
    bars_lower_exhaust = (
        _bar(0, low=1.1000, high=1.1000, volume=26),
        _bar(1, low=1.1010, high=1.1010, volume=30),
        _bar(2, low=1.1020, high=1.1020, volume=10),
        _bar(3, low=1.1030, high=1.1030, volume=14),
        _bar(4, low=1.1040, high=1.1040, volume=20),
    )
    p_lower = build_profile(bars_lower_exhaust, bin_size=0.0010)
    assert (p_lower.val, p_lower.poc, p_lower.vah) == (1.1000, 1.1010, 1.1030)


def test_mixed_zero_and_positive_volume_bars() -> None:
    """Zero-volume bar among positive-volume bars leaves zero bins out of profile.bins."""
    bars = (
        _bar(0, low=1.1000, high=1.1000, volume=0),
        _bar(1, low=1.1010, high=1.1010, volume=30),
        _bar(2, low=1.1020, high=1.1020, volume=70),
    )
    profile = build_profile(bars, bin_size=0.0010)
    assert profile.bins == ((1.1010, 30.0), (1.1020, 70.0))
    assert profile.total_volume == 100.0
    assert (profile.val, profile.poc, profile.vah) == (1.1020, 1.1020, 1.1020)


def test_poc_fractional_split_tie_within_epsilon() -> None:
    """Bins whose fractional splits match exact integer volume within 1e-12 tie on midpoint."""
    # Flat bar at 1.1000 gives 1.0; 7 bars across 1.1020..1.1080 give 7*(1/7) ~ 1.0 - 1.1e-16.
    # Span is 1100..1108 (midpoint 1104 = 1.1040), so 1.1040 must tie with 1.1000 and win.
    bars = [
        _bar(0, low=1.1000, high=1.1000, volume=1),
        *(_bar(i + 1, low=1.1020, high=1.1080, volume=1) for i in range(7)),
    ]
    profile = build_profile(bars, bin_size=0.0010)
    assert profile.poc == 1.1040

