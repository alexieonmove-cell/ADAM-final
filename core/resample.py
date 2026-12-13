"""Strict 00:00 UTC-aligned M1-to-HTF bar resampling for the isolated ``core`` brain."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone

from core.types import Bar

_MINUTES_PER_DAY = 1440
_M1_DURATION = timedelta(minutes=1)
_ZERO_OFFSET = timedelta(0)


def _validate_utc(dt: datetime, field: str) -> None:
    """Ensure ``dt`` is timezone-aware and anchored at UTC (offset 0)."""
    if (
        not isinstance(dt, datetime)
        or dt.tzinfo is None
        or dt.utcoffset() != _ZERO_OFFSET
    ):
        raise ValueError(f"{field} must be a timezone-aware UTC datetime, got {dt!r}")


def _validate_tf_minutes(tf_minutes: int) -> None:
    """Ensure ``tf_minutes`` is a positive integer evenly dividing 1440."""
    if (
        isinstance(tf_minutes, bool)
        or not isinstance(tf_minutes, int)
        or tf_minutes <= 0
        or _MINUTES_PER_DAY % tf_minutes != 0
    ):
        raise ValueError(
            f"tf_minutes must be a positive integer dividing 1440, got {tf_minutes!r}"
        )


def _validate_and_filter_m1_bars(
    m1_bars: Sequence[Bar],
    now_utc: datetime,
) -> list[Bar]:
    """Validate M1 bar durations and unique timestamps, then keep closed bars."""
    seen_opens: set[datetime] = set()
    eligible: list[Bar] = []

    for bar in m1_bars:
        if bar.close_time_utc - bar.open_time_utc != _M1_DURATION:
            raise ValueError(
                f"Every input bar must be a 1-minute bar, got "
                f"{bar.open_time_utc!r} -> {bar.close_time_utc!r}"
            )
        if bar.open_time_utc in seen_opens:
            raise ValueError(
                f"Duplicate open_time_utc in m1_bars: {bar.open_time_utc!r}"
            )
        seen_opens.add(bar.open_time_utc)

        if bar.close_time_utc <= now_utc:
            eligible.append(bar)

    eligible.sort(key=lambda b: b.open_time_utc)
    return eligible


def _aggregate_bucket(
    bucket_start: datetime,
    bucket_end: datetime,
    bars: Sequence[Bar],
) -> Bar:
    """Aggregate a non-empty, ascending-sorted slice of M1 bars into one HTF Bar."""
    return Bar(
        open_time_utc=bucket_start,
        close_time_utc=bucket_end,
        open=bars[0].open,
        high=max(b.high for b in bars),
        low=min(b.low for b in bars),
        close=bars[-1].close,
        volume=sum(b.volume for b in bars),
    )


def aggregate_bars(
    m1_bars: Sequence[Bar],
    tf_minutes: int,
    now_utc: datetime,
) -> tuple[Bar, ...]:
    """Aggregate M1 Bid bars into strict 00:00 UTC-aligned closed HTF bars."""
    _validate_utc(now_utc, "now_utc")
    _validate_tf_minutes(tf_minutes)

    eligible = _validate_and_filter_m1_bars(m1_bars, now_utc)
    if not eligible:
        return ()

    tf_sec = tf_minutes * 60
    tf_delta = timedelta(minutes=tf_minutes)
    buckets: dict[datetime, list[Bar]] = {}

    for bar in eligible:
        open_epoch = int(bar.open_time_utc.timestamp())
        bucket_start = datetime.fromtimestamp(
            (open_epoch // tf_sec) * tf_sec,
            tz=timezone.utc,
        )
        bucket_end = bucket_start + tf_delta
        if bucket_end > now_utc:
            continue
        bucket = buckets.get(bucket_start)
        if bucket is None:
            buckets[bucket_start] = [bar]
        else:
            bucket.append(bar)

    return tuple(
        _aggregate_bucket(bucket_start, bucket_start + tf_delta, bars)
        for bucket_start, bars in sorted(buckets.items())
    )


__all__ = ["aggregate_bars"]
