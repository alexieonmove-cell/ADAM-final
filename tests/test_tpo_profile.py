"""Tests for deterministic 30-min Steidlmayer TPO Profile construction in ``core/tpo_profile.py``."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from core.tpo_profile import build_tpo
from core.types import Bar, Profile

UTC = timezone.utc
T0 = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)


def _bracket(
    bracket_idx: int,
    low: float,
    high: float,
    volume: int = 100,
    *,
    open_price: float | None = None,
    close_price: float | None = None,
) -> Bar:
    open_t = T0 + timedelta(minutes=30 * bracket_idx)
    o = low if open_price is None else open_price
    c = high if close_price is None else close_price
    return Bar(
        open_time_utc=open_t,
        close_time_utc=open_t + timedelta(minutes=30),
        open=o,
        high=high,
        low=low,
        close=c,
        volume=volume,
    )


def test_build_tpo_hand_worked_symmetric_tie_fallback_example() -> None:
    """Verify exact TPO bins, total_volume, POC, VAL, and VAH against manual calculation."""
    brackets = (
        _bracket(0, low=1.1000, high=1.1025, volume=5000),
        _bracket(1, low=1.1012, high=1.1038, volume=0),
        _bracket(2, low=1.1020, high=1.1045, volume=42),
        _bracket(3, low=1.1022, high=1.1028, volume=9999),
        _bracket(4, low=1.1015, high=1.1032, volume=1),
    )

    profile = build_tpo(brackets, bin_size=0.0010)

    assert isinstance(profile, Profile)
    assert profile.bin_size == 0.0010
    assert profile.bins == (
        (1.1000, 1.0),
        (1.1010, 3.0),
        (1.1020, 5.0),
        (1.1030, 3.0),
        (1.1040, 1.0),
    )
    assert profile.total_volume == 13.0
    assert profile.poc == 1.1020
    assert profile.val == 1.1000
    assert profile.vah == 1.1040


def test_build_tpo_hand_worked_strict_subset_value_area() -> None:
    """Verify TPO Value Area stops strictly inside [min_price, max_price] when 70% is met."""
    brackets = (
        _bracket(0, low=1.1000, high=1.1070),  # 1100..1107 (+1 all)
        _bracket(1, low=1.1010, high=1.1050),  # 1101..1105 (+1)
        _bracket(2, low=1.1020, high=1.1040),  # 1102..1104 (+1)
        _bracket(3, low=1.1030, high=1.1030),  # 1103 (+1)
    )

    profile = build_tpo(brackets, bin_size=0.0010)

    assert profile.bins == (
        (1.1000, 1.0),
        (1.1010, 2.0),
        (1.1020, 3.0),
        (1.1030, 4.0),
        (1.1040, 3.0),
        (1.1050, 2.0),
        (1.1060, 1.0),
        (1.1070, 1.0),
    )
    assert profile.total_volume == 17.0
    assert profile.poc == 1.1030
    assert profile.val == 1.1010
    assert profile.vah == 1.1050


def test_tpo_ignores_bar_volume_completely() -> None:
    """Changing bar.volume (0 vs 5000 vs mixed) produces the exact same TPO profile."""
    zero_vol = (
        _bracket(0, low=1.1000, high=1.1020, volume=0),
        _bracket(1, low=1.1010, high=1.1030, volume=0),
        _bracket(2, low=1.1015, high=1.1025, volume=0),
    )
    high_vol = (
        _bracket(0, low=1.1000, high=1.1020, volume=5000),
        _bracket(1, low=1.1010, high=1.1030, volume=1),
        _bracket(2, low=1.1015, high=1.1025, volume=99999),
    )

    p_zero = build_tpo(zero_vol, bin_size=0.0005)
    p_high = build_tpo(high_vol, bin_size=0.0005)

    assert p_zero == p_high
    assert p_zero.total_volume > 0.0


def test_tpo_eurusd_boundary_prices_without_drift() -> None:
    """EUR/USD boundary prices 1.1000, 1.1005, 1.1010 land on exact bins without truncation."""
    brackets = (
        _bracket(0, low=1.1000, high=1.1010),
        _bracket(1, low=1.1005, high=1.1005),
    )

    profile = build_tpo(brackets, bin_size=0.0005)

    assert profile.bins == (
        (1.1000, 1.0),
        (1.1005, 2.0),
        (1.1010, 1.0),
    )
    assert profile.total_volume == 4.0
    assert profile.poc == 1.1005
    assert profile.val == 1.1005
    assert profile.vah == 1.1010


def test_tpo_flat_bar_touches_single_bin() -> None:
    """A flat bracket bar (high == low) increments exactly one bin by 1.0."""
    flat = _bracket(0, low=1.1020, high=1.1020, volume=0)

    profile = build_tpo((flat,), bin_size=0.0005)

    assert profile.bins == ((1.1020, 1.0),)
    assert profile.total_volume == 1.0
    assert profile.poc == 1.1020
    assert profile.val == 1.1020
    assert profile.vah == 1.1020


def test_tpo_poc_tie_breaking_midpoint_and_lower_index() -> None:
    """TPO POC uses identical midpoint preference and lower-index tie-breaker."""
    # Span 1.1000..1.1040 (midpoint 1.1020). Tied max=2.0 at 1.1000 (dist 2) and 1.1030 (dist 1).
    brackets_midpoint = (
        _bracket(0, low=1.1000, high=1.1000),
        _bracket(1, low=1.1000, high=1.1000),
        _bracket(2, low=1.1030, high=1.1030),
        _bracket(3, low=1.1030, high=1.1030),
        _bracket(4, low=1.1040, high=1.1040),
    )
    assert build_tpo(brackets_midpoint, bin_size=0.0010).poc == 1.1030

    # Symmetric ties around midpoint 1.1020 at 1.1010 and 1.1030 -> lower bin 1.1010 wins.
    brackets_sym = (
        _bracket(0, low=1.1000, high=1.1000),
        _bracket(1, low=1.1010, high=1.1010),
        _bracket(2, low=1.1010, high=1.1010),
        _bracket(3, low=1.1030, high=1.1030),
        _bracket(4, low=1.1030, high=1.1030),
        _bracket(5, low=1.1040, high=1.1040),
    )
    assert build_tpo(brackets_sym, bin_size=0.0010).poc == 1.1010


def test_tpo_value_area_tie_breaking_closer_to_poc() -> None:
    """TPO Value Area expands the boundary closer to POC on equal 2-bin candidate sums."""
    # Bins 1100..1105 with counts: 1100:2, 1101:1, 1102:4(POC), 1103:2, 1104:2, 1105:2
    # Wait: Iter 1 up=[1103,1104] sum=4, down=[1101,1100] sum=3 -> up wins (va_high=1104, accum=8).
    # Iter 2 (if target > 8, e.g. 13*0.7=9.1) up=[1105] sum=2, down=[1101,1100] sum=3 -> down wins.
    # Instead construct exact tie on Iter 2:
    # 1100:1, 1101:2, 1102:1, 1103:5(POC), 1104:3, 1105:1, 1106:2, 1107:1 (total=16, target=11.2)
    # Iter 1: up=[1104,1105] sum=4, down=[1102,1101] sum=3 -> expand UP (va_high=1105, accum=9.0 < 11.2)
    # Iter 2: up=[1106,1107] sum=3, down=[1102,1101] sum=3 -> tie -> down closer (0 < 2) -> expand DOWN (va_low=1101, accum=12.0).
    brackets = (
        _bracket(0, low=1.1000, high=1.1070),  # +1 to 1100..1107
        _bracket(1, low=1.1010, high=1.1010),  # +1 to 1101 (now 2)
        _bracket(2, low=1.1030, high=1.1040),  # +1 to 1103, 1104
        _bracket(3, low=1.1030, high=1.1040),  # +1 to 1103, 1104 (now 1104=3)
        _bracket(4, low=1.1030, high=1.1030),  # +1 to 1103
        _bracket(5, low=1.1030, high=1.1030),  # +1 to 1103 (now 1103=5)
        _bracket(6, low=1.1060, high=1.1060),  # +1 to 1106 (now 1106=2)
    )
    profile = build_tpo(brackets, bin_size=0.0010)
    assert profile.total_volume == 16.0
    assert profile.poc == 1.1030
    assert profile.val == 1.1010
    assert profile.vah == 1.1050


def test_tpo_gap_between_two_bracket_clusters() -> None:
    """Untouched gap bins between bracket clusters are omitted from bins while VA spans properly."""
    brackets = (
        _bracket(0, low=1.1000, high=1.1010),  # 1100:1, 1101:1
        _bracket(1, low=1.1010, high=1.1010),  # 1101:2
        _bracket(2, low=1.1010, high=1.1010),  # 1101:3
        _bracket(3, low=1.1040, high=1.1050),  # 1104:1, 1105:1
    )

    profile = build_tpo(brackets, bin_size=0.0010)

    assert profile.bins == (
        (1.1000, 1.0),
        (1.1010, 3.0),
        (1.1040, 1.0),
        (1.1050, 1.0),
    )
    assert profile.total_volume == 6.0
    assert profile.poc == 1.1010
    assert profile.val == 1.1000
    assert profile.vah == 1.1050


def test_tpo_custom_value_area_pct_and_dominant_poc() -> None:
    """Custom value_area_pct adjusts Value Area breadth for TPO profiles."""
    brackets = (
        _bracket(0, low=1.1000, high=1.1030),  # 1 each on 1100..1103
        _bracket(1, low=1.1010, high=1.1010),  # 1101=2
        _bracket(2, low=1.1010, high=1.1010),  # 1101=3
        _bracket(3, low=1.1010, high=1.1010),  # 1101=4
        _bracket(4, low=1.1010, high=1.1010),  # 1101=5 (5/8 = 62.5%)
    )

    p50 = build_tpo(brackets, bin_size=0.0010, value_area_pct=0.50)
    assert (p50.val, p50.poc, p50.vah) == (1.1010, 1.1010, 1.1010)

    p100 = build_tpo(brackets, bin_size=0.0010, value_area_pct=1.0)
    assert (p100.val, p100.poc, p100.vah) == (1.1000, 1.1010, 1.1030)


def test_tpo_order_and_sequence_type_invariance() -> None:
    """Input bracket bar order and container type do not affect result or mutate input."""
    brackets_tuple = (
        _bracket(0, low=1.1000, high=1.1020),
        _bracket(1, low=1.1010, high=1.1030),
        _bracket(2, low=1.1015, high=1.1025),
    )
    scrambled_list = [brackets_tuple[2], brackets_tuple[0], brackets_tuple[1]]
    snapshot_list = list(scrambled_list)

    expected = build_tpo(brackets_tuple, bin_size=0.0005)
    actual = build_tpo(scrambled_list, bin_size=0.0005)

    assert scrambled_list == snapshot_list
    assert actual == expected


def test_tpo_invalid_inputs_raise_value_error() -> None:
    """Empty bars, invalid bin_size, and invalid value_area_pct raise ValueError."""
    valid_bracket = (_bracket(0, low=1.1000, high=1.1020),)

    with pytest.raises(ValueError):
        build_tpo((), bin_size=0.0010)
    with pytest.raises(ValueError):
        build_tpo([], bin_size=0.0010)

    for bad_bin in (0.0, -0.0010, float("nan"), float("inf"), float("-inf"), True, False):
        with pytest.raises(ValueError):
            build_tpo(valid_bracket, bin_size=bad_bin)  # type: ignore[arg-type]

    for bad_pct in (0.0, -0.25, 1.01, float("nan"), float("inf"), float("-inf"), True, False):
        with pytest.raises(ValueError):
            build_tpo(valid_bracket, bin_size=0.0010, value_area_pct=bad_pct)  # type: ignore[arg-type]
