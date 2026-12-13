"""Tests for strict UTC M1-to-HTF bar resampling in ``core/resample.py``."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any

import pytest

from core.resample import aggregate_bars
from core.types import Bar

UTC = timezone.utc
UTC_ZERO_OFFSET = timezone(timedelta(0))
NON_UTC_TZ = timezone(timedelta(hours=5))


class _NoneOffsetTz(tzinfo):
    """Timezone stub returning None from utcoffset() to test UTC validation."""

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return None

    def dst(self, dt: datetime | None) -> timedelta | None:
        return None

    def tzname(self, dt: datetime | None) -> str | None:
        return "UNKNOWN"


def _dt(
    hour: int,
    minute: int,
    *,
    day: int = 10,
    second: int = 0,
    tz: tzinfo = UTC,
) -> datetime:
    return datetime(2026, 12, day, hour, minute, second, tzinfo=tz)


def _m1(
    open_time: datetime,
    open_price: float,
    high: float,
    low: float,
    close: float,
    volume: int,
    *,
    duration_minutes: int = 1,
) -> Bar:
    return Bar(
        open_time_utc=open_time,
        close_time_utc=open_time + timedelta(minutes=duration_minutes),
        open=open_price,
        high=high,
        low=low,
        close=close,
        volume=volume,
    )


def test_aggregate_m5_exact_ohlcv() -> None:
    """M5 aggregation computes exact open, max high, min low, last close, and volume sum."""
    bars = (
        _m1(_dt(0, 0), 1.1000, 1.1012, 1.0998, 1.1005, 10),
        _m1(_dt(0, 1), 1.1005, 1.1030, 1.1001, 1.1020, 25),
        _m1(_dt(0, 2), 1.1020, 1.1022, 1.0985, 1.0992, 15),
        _m1(_dt(0, 3), 1.0992, 1.1010, 1.0990, 1.1008, 30),
        _m1(_dt(0, 4), 1.1008, 1.1018, 1.1000, 1.1015, 20),
        _m1(_dt(0, 5), 1.1015, 1.1025, 1.1011, 1.1022, 12),
        _m1(_dt(0, 6), 1.1022, 1.1028, 1.1014, 1.1019, 18),
        _m1(_dt(0, 7), 1.1019, 1.1035, 1.1018, 1.1031, 22),
        _m1(_dt(0, 8), 1.1031, 1.1033, 1.1009, 1.1012, 14),
        _m1(_dt(0, 9), 1.1012, 1.1020, 1.1010, 1.1017, 16),
    )

    result = aggregate_bars(bars, tf_minutes=5, now_utc=_dt(0, 10))

    assert isinstance(result, tuple)
    assert result == (
        Bar(
            open_time_utc=_dt(0, 0),
            close_time_utc=_dt(0, 5),
            open=1.1000,
            high=1.1030,
            low=1.0985,
            close=1.1015,
            volume=100,
        ),
        Bar(
            open_time_utc=_dt(0, 5),
            close_time_utc=_dt(0, 10),
            open=1.1015,
            high=1.1035,
            low=1.1009,
            close=1.1017,
            volume=82,
        ),
    )


def test_aggregate_m15_and_m30_exact_ohlcv() -> None:
    """M15 and M30 aggregate across exact 00:00 UTC aligned quarter/half-hour buckets."""
    bars = (
        _m1(_dt(1, 0), 1.1000, 1.1010, 1.0995, 1.1005, 11),
        _m1(_dt(1, 14), 1.1005, 1.1040, 1.1000, 1.1025, 19),
        _m1(_dt(1, 15), 1.1025, 1.1030, 1.0980, 1.0990, 23),
        _m1(_dt(1, 29), 1.0990, 1.1015, 1.0988, 1.1011, 27),
        _m1(_dt(1, 30), 1.1011, 1.1020, 1.1005, 1.1018, 31),
        _m1(_dt(1, 44), 1.1018, 1.1050, 1.1012, 1.1042, 29),
    )
    now_utc = _dt(1, 45)

    m15 = aggregate_bars(bars, tf_minutes=15, now_utc=now_utc)
    assert m15 == (
        Bar(_dt(1, 0), _dt(1, 15), 1.1000, 1.1040, 1.0995, 1.1025, 30),
        Bar(_dt(1, 15), _dt(1, 30), 1.1025, 1.1030, 1.0980, 1.1011, 50),
        Bar(_dt(1, 30), _dt(1, 45), 1.1011, 1.1050, 1.1005, 1.1042, 60),
    )

    # At 01:45, [01:00, 01:30) is closed while [01:30, 02:00) is still open.
    m30 = aggregate_bars(bars, tf_minutes=30, now_utc=now_utc)
    assert m30 == (
        Bar(_dt(1, 0), _dt(1, 30), 1.1000, 1.1040, 1.0980, 1.1011, 80),
    )


def test_aggregate_h4_strict_utc_alignment_not_ny1700() -> None:
    """H4 aligns strictly to 00:00, 04:00, 08:00, 12:00, 16:00, 20:00 UTC across day boundary."""
    # Bars span 16:00 -> 04:00 UTC, crossing NY 17:00 (21:00/22:00 UTC) and UTC midnight.
    bars = (
        _m1(_dt(16, 0, day=10), 1.1000, 1.1010, 1.0990, 1.1004, 10),
        _m1(_dt(19, 59, day=10), 1.1004, 1.1020, 1.1001, 1.1015, 15),
        _m1(_dt(20, 0, day=10), 1.1015, 1.1030, 1.1012, 1.1022, 20),
        _m1(_dt(21, 0, day=10), 1.1022, 1.1028, 1.0998, 1.1009, 25),
        _m1(_dt(22, 0, day=10), 1.1009, 1.1045, 1.1005, 1.1038, 30),
        _m1(_dt(23, 59, day=10), 1.1038, 1.1040, 1.1025, 1.1030, 35),
        _m1(_dt(0, 0, day=11), 1.1030, 1.1035, 1.1010, 1.1018, 40),
        _m1(_dt(3, 59, day=11), 1.1018, 1.1055, 1.1015, 1.1048, 45),
    )

    result = aggregate_bars(bars, tf_minutes=240, now_utc=_dt(4, 0, day=11))

    assert result == (
        Bar(
            open_time_utc=_dt(16, 0, day=10),
            close_time_utc=_dt(20, 0, day=10),
            open=1.1000,
            high=1.1020,
            low=1.0990,
            close=1.1015,
            volume=25,
        ),
        Bar(
            open_time_utc=_dt(20, 0, day=10),
            close_time_utc=_dt(0, 0, day=11),
            open=1.1015,
            high=1.1045,
            low=1.0998,
            close=1.1030,
            volume=110,
        ),
        Bar(
            open_time_utc=_dt(0, 0, day=11),
            close_time_utc=_dt(4, 0, day=11),
            open=1.1030,
            high=1.1055,
            low=1.1010,
            close=1.1048,
            volume=85,
        ),
    )


def test_aggregate_m1_h1_and_d1_valid_timeframes() -> None:
    """M1 (1), H1 (60), and D1 (1440) aggregate on exact UTC boundaries."""
    bars = (
        _m1(_dt(23, 58, day=10), 1.1000, 1.1010, 1.0995, 1.1005, 10),
        _m1(_dt(23, 59, day=10), 1.1005, 1.1020, 1.1000, 1.1015, 20),
        _m1(_dt(0, 0, day=11), 1.1015, 1.1025, 1.1010, 1.1022, 30),
    )
    now_utc = _dt(0, 1, day=11)

    m1 = aggregate_bars(bars, tf_minutes=1, now_utc=now_utc)
    assert m1 == bars

    h1 = aggregate_bars(bars, tf_minutes=60, now_utc=now_utc)
    assert h1 == (
        Bar(_dt(23, 0, day=10), _dt(0, 0, day=11), 1.1000, 1.1020, 1.0995, 1.1015, 30),
    )

    d1 = aggregate_bars(bars, tf_minutes=1440, now_utc=now_utc)
    assert d1 == (
        Bar(_dt(0, 0, day=10), _dt(0, 0, day=11), 1.1000, 1.1020, 1.0995, 1.1015, 30),
    )


def test_drops_unclosed_bucket_until_bucket_close_reached() -> None:
    """At 00:09 UTC only [00:00, 00:05) emits; at 00:10 UTC [00:05, 00:10) also emits."""
    bars = (
        _m1(_dt(0, 0), 1.1000, 1.1010, 1.0995, 1.1006, 10),
        _m1(_dt(0, 4), 1.1006, 1.1015, 1.1002, 1.1011, 15),
        _m1(_dt(0, 5), 1.1011, 1.1018, 1.1008, 1.1014, 20),
        _m1(_dt(0, 6), 1.1014, 1.1022, 1.1010, 1.1019, 25),
        _m1(_dt(0, 7), 1.1019, 1.1025, 1.1015, 1.1021, 30),
        _m1(_dt(0, 8), 1.1021, 1.1024, 1.1017, 1.1020, 35),
    )

    at_0009 = aggregate_bars(bars, tf_minutes=5, now_utc=_dt(0, 9))
    assert at_0009 == (
        Bar(_dt(0, 0), _dt(0, 5), 1.1000, 1.1015, 1.0995, 1.1011, 25),
    )

    at_0010 = aggregate_bars(bars, tf_minutes=5, now_utc=_dt(0, 10))
    assert at_0010 == (
        Bar(_dt(0, 0), _dt(0, 5), 1.1000, 1.1015, 1.0995, 1.1011, 25),
        Bar(_dt(0, 5), _dt(0, 10), 1.1011, 1.1025, 1.1008, 1.1020, 110),
    )


def test_drops_future_and_unclosed_m1_bars_zero_lookahead() -> None:
    """M1 bars with close_time_utc > now_utc are ignored even inside a closed bucket."""
    bars = (
        _m1(_dt(0, 0), 1.1000, 1.1010, 1.0995, 1.1004, 10),
        # Unaligned M1 bar whose bucket_end (00:05) <= now_utc (00:05), yet close_time (00:05:30) > now_utc.
        _m1(_dt(0, 4, second=30), 1.1004, 1.1099, 1.0900, 1.1080, 999),
        # Future M1 bar beyond now_utc.
        _m1(_dt(0, 5), 1.1080, 1.1090, 1.1070, 1.1085, 50),
    )

    result = aggregate_bars(bars, tf_minutes=5, now_utc=_dt(0, 5))
    assert result == (
        Bar(_dt(0, 0), _dt(0, 5), 1.1000, 1.1010, 1.0995, 1.1004, 10),
    )

    # When all M1 bars have close_time_utc > now_utc, return empty tuple.
    future_only = aggregate_bars(bars, tf_minutes=5, now_utc=_dt(0, 0, second=59))
    assert future_only == ()


def test_missing_m1_minutes_inside_bucket_still_emits_valid_bar() -> None:
    """Missing M1 minutes inside a closed bucket aggregate cleanly using present bars."""
    # Case 1: 00:00, 00:02, 00:04 present; 00:01 and 00:03 missing.
    bars_sparse = (
        _m1(_dt(0, 0), 1.1000, 1.1010, 1.0998, 1.1005, 10),
        _m1(_dt(0, 2), 1.1007, 1.1025, 1.0990, 1.1012, 25),
        _m1(_dt(0, 4), 1.1012, 1.1019, 1.1005, 1.1016, 15),
    )
    res_sparse = aggregate_bars(bars_sparse, tf_minutes=5, now_utc=_dt(0, 5))
    assert res_sparse == (
        Bar(_dt(0, 0), _dt(0, 5), 1.1000, 1.1025, 1.0990, 1.1016, 50),
    )

    # Case 2: First and last M1 minutes missing; bucket timestamps remain UTC-aligned.
    bars_inner = (
        _m1(_dt(0, 1), 1.1002, 1.1015, 1.0999, 1.1009, 12),
        _m1(_dt(0, 3), 1.1010, 1.1020, 1.1001, 1.1014, 18),
    )
    res_inner = aggregate_bars(bars_inner, tf_minutes=5, now_utc=_dt(0, 5))
    assert res_inner == (
        Bar(_dt(0, 0), _dt(0, 5), 1.1002, 1.1020, 1.0999, 1.1014, 30),
    )


def test_weekend_gap_produces_no_synthetic_bars() -> None:
    """Empty buckets across a multi-day weekend gap are skipped without synthetic bars."""
    friday_last = _m1(_dt(20, 55, day=11), 1.1000, 1.1012, 1.0996, 1.1008, 40)
    sunday_first = _m1(_dt(22, 0, day=13), 1.1015, 1.1025, 1.1010, 1.1020, 55)

    m5 = aggregate_bars((friday_last, sunday_first), tf_minutes=5, now_utc=_dt(22, 5, day=13))
    assert m5 == (
        Bar(_dt(20, 55, day=11), _dt(21, 0, day=11), 1.1000, 1.1012, 1.0996, 1.1008, 40),
        Bar(_dt(22, 0, day=13), _dt(22, 5, day=13), 1.1015, 1.1025, 1.1010, 1.1020, 55),
    )

    h4 = aggregate_bars((friday_last, sunday_first), tf_minutes=240, now_utc=_dt(0, 0, day=14))
    assert h4 == (
        Bar(_dt(20, 0, day=11), _dt(0, 0, day=12), 1.1000, 1.1012, 1.0996, 1.1008, 40),
        Bar(_dt(20, 0, day=13), _dt(0, 0, day=14), 1.1015, 1.1025, 1.1010, 1.1020, 55),
    )


def test_unsorted_m1_input_sorts_buckets_and_preserves_open_close_order() -> None:
    """Unsorted M1 list does not mutate input and produces chronologically ordered OHLCV."""
    scrambled = [
        _m1(_dt(0, 7), 1.1050, 1.1060, 1.1045, 1.1055, 20),
        _m1(_dt(0, 4), 1.1012, 1.1020, 1.1008, 1.1018, 15),
        _m1(_dt(0, 0), 1.1000, 1.1015, 1.0995, 1.1010, 10),
        _m1(_dt(0, 5), 1.1018, 1.1052, 1.1016, 1.1050, 25),
        _m1(_dt(0, 2), 1.1010, 1.1030, 1.0990, 1.1012, 12),
    ]
    original_order = list(scrambled)

    result = aggregate_bars(scrambled, tf_minutes=5, now_utc=_dt(0, 10))

    assert scrambled == original_order
    assert result == (
        Bar(_dt(0, 0), _dt(0, 5), 1.1000, 1.1030, 1.0990, 1.1018, 37),
        Bar(_dt(0, 5), _dt(0, 10), 1.1018, 1.1060, 1.1016, 1.1055, 45),
    )


def test_empty_input_returns_empty_tuple() -> None:
    """Empty input sequence returns an empty tuple."""
    assert aggregate_bars((), tf_minutes=5, now_utc=_dt(0, 5)) == ()
    assert aggregate_bars([], tf_minutes=15, now_utc=_dt(0, 15)) == ()


def test_accepts_zero_offset_utc_timezone() -> None:
    """Aware datetimes with explicit timedelta(0) offset are treated as valid UTC."""
    bar = _m1(
        datetime(2026, 12, 10, 0, 0, tzinfo=UTC_ZERO_OFFSET),
        1.1000,
        1.1010,
        1.0990,
        1.1005,
        10,
    )
    now_utc = datetime(2026, 12, 10, 0, 5, tzinfo=UTC_ZERO_OFFSET)

    result = aggregate_bars((bar,), tf_minutes=5, now_utc=now_utc)
    assert result == (
        Bar(_dt(0, 0), _dt(0, 5), 1.1000, 1.1010, 1.0990, 1.1005, 10),
    )


@pytest.mark.parametrize(
    "bad_now",
    [
        datetime(2026, 12, 10, 0, 5),
        datetime(2026, 12, 10, 0, 5, tzinfo=NON_UTC_TZ),
        datetime(2026, 12, 10, 0, 5, tzinfo=_NoneOffsetTz()),
    ],
    ids=["naive", "plus5-offset", "none-utcoffset"],
)
def test_invalid_now_utc_raises_value_error(bad_now: datetime) -> None:
    """Naive or non-UTC now_utc raises ValueError even on empty input."""
    with pytest.raises(ValueError):
        aggregate_bars((), tf_minutes=5, now_utc=bad_now)


@pytest.mark.parametrize(
    "bad_tf",
    [0, -5, 7, 25, 1441, True, False, 5.0],
    ids=["zero", "negative", "non-divisor-7", "non-divisor-25", "gt-1440", "bool-true", "bool-false", "float"],
)
def test_invalid_tf_minutes_raises_value_error(bad_tf: Any) -> None:
    """Invalid tf_minutes (non-positive, non-divisor of 1440, bool, float) raises ValueError."""
    with pytest.raises(ValueError):
        aggregate_bars((), tf_minutes=bad_tf, now_utc=_dt(0, 5))


@pytest.mark.parametrize(
    ("duration_seconds", "now_utc"),
    [
        (300, _dt(0, 5)),     # 5-minute bar instead of M1
        (120, _dt(0, 5)),     # 2-minute bar
        (30, _dt(0, 5)),      # 30-second bar
        (300, _dt(0, 1)),     # non-M1 bar even when close_time_utc > now_utc
    ],
    ids=["m5-bar", "m2-bar", "30s-bar", "m5-bar-after-now"],
)
def test_non_m1_bar_raises_value_error(duration_seconds: int, now_utc: datetime) -> None:
    """Any input bar whose span != 1 minute raises ValueError."""
    open_t = _dt(0, 0)
    bad_bar = Bar(
        open_time_utc=open_t,
        close_time_utc=open_t + timedelta(seconds=duration_seconds),
        open=1.1000,
        high=1.1010,
        low=1.0990,
        close=1.1005,
        volume=10,
    )
    with pytest.raises(ValueError):
        aggregate_bars((bad_bar,), tf_minutes=5, now_utc=now_utc)


def test_duplicate_open_time_utc_raises_value_error() -> None:
    """Duplicate open_time_utc timestamps raise ValueError across all input bars."""
    b1 = _m1(_dt(0, 0), 1.1000, 1.1010, 1.0995, 1.1005, 10)
    b2 = _m1(_dt(0, 0, tz=UTC_ZERO_OFFSET), 1.1000, 1.1012, 1.0998, 1.1008, 20)

    with pytest.raises(ValueError):
        aggregate_bars((b1, b2), tf_minutes=5, now_utc=_dt(0, 5))

    # Even if the duplicate bars have close_time_utc > now_utc, validation must still catch them.
    future_1 = _m1(_dt(0, 10), 1.1000, 1.1010, 1.0995, 1.1005, 10)
    future_2 = _m1(_dt(0, 10), 1.1005, 1.1012, 1.0998, 1.1008, 15)
    with pytest.raises(ValueError):
        aggregate_bars((future_1, future_2), tf_minutes=5, now_utc=_dt(0, 5))
