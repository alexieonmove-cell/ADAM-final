"""Deterministic Steidlmayer Volume Profile builder for the isolated ``core`` brain."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math

from core.types import Bar, Profile

_BIN_INDEX_EPS = 1e-9
_TIE_EPS = 1e-12
_BIN_PRICE_DECIMALS = 10


def _validate_bin_size(bin_size: float) -> float:
    """Validate that ``bin_size`` is a finite, strictly positive real number."""
    if (
        isinstance(bin_size, bool)
        or not isinstance(bin_size, (int, float))
        or not math.isfinite(bin_size)
        or bin_size <= 0.0
    ):
        raise ValueError(f"bin_size must be a finite float > 0, got {bin_size!r}")
    return float(bin_size)


def _validate_value_area_pct(value_area_pct: float) -> float:
    """Validate that ``value_area_pct`` is finite and within ``(0.0, 1.0]``."""
    if (
        isinstance(value_area_pct, bool)
        or not isinstance(value_area_pct, (int, float))
        or not math.isfinite(value_area_pct)
        or not (0.0 < value_area_pct <= 1.0)
    ):
        raise ValueError(
            f"value_area_pct must be a finite float in (0.0, 1.0], got {value_area_pct!r}"
        )
    return float(value_area_pct)


def _validate_profile_inputs(
    bars: Sequence[Bar],
    bin_size: float,
    value_area_pct: float,
) -> tuple[float, float]:
    """Validate non-empty input bars, ``bin_size``, and ``value_area_pct``."""
    if not bars:
        raise ValueError("bars must not be empty")
    return _validate_bin_size(bin_size), _validate_value_area_pct(value_area_pct)


def price_to_bin_index(price: float, bin_size: float) -> int:
    """Map ``price`` to a deterministic integer bin index with epsilon-safe flooring."""
    if (
        isinstance(price, bool)
        or not isinstance(price, (int, float))
        or not math.isfinite(price)
    ):
        raise ValueError(f"price must be a finite float, got {price!r}")
    step = _validate_bin_size(bin_size)
    return math.floor((price / step) + _BIN_INDEX_EPS)


def _bin_price(idx: int, bin_size: float) -> float:
    """Return the canonical rounded bin price for integer bin ``idx``."""
    return float(round(idx * bin_size, _BIN_PRICE_DECIMALS))


def _bar_bin_range(bar: Bar, bin_size: float) -> tuple[int, int]:
    """Return inclusive ``(low_idx, high_idx)`` bin indices touched by ``bar``."""
    low_idx = price_to_bin_index(bar.low, bin_size)
    high_idx = price_to_bin_index(bar.high, bin_size)
    if high_idx < low_idx:
        raise ValueError(f"bar.high ({bar.high!r}) must be >= bar.low ({bar.low!r})")
    return low_idx, high_idx


def _select_poc_index(values: Sequence[float], min_idx: int, max_idx: int) -> int:
    """Select POC index: highest bin, breaking ties toward profile midpoint then lower index."""
    max_val = max(values)
    midpoint_doubled = min_idx + max_idx
    tied = [
        min_idx + offset
        for offset, val in enumerate(values)
        if max_val - val <= _TIE_EPS
    ]
    return min(tied, key=lambda idx: (abs(2 * idx - midpoint_doubled), idx))


def _expand_value_area(
    values: Sequence[float],
    min_idx: int,
    max_idx: int,
    poc_idx: int,
    target: float,
) -> tuple[int, int]:
    """Expand Value Area outward from ``poc_idx`` using Steidlmayer 2-bin comparisons."""
    va_low = poc_idx
    va_high = poc_idx
    accum = values[poc_idx - min_idx]

    while accum + _TIE_EPS < target and (va_low > min_idx or va_high < max_idx):
        up_indices = [i for i in (va_high + 1, va_high + 2) if i <= max_idx]
        down_indices = [i for i in (va_low - 1, va_low - 2) if i >= min_idx]

        up_sum = sum(values[i - min_idx] for i in up_indices)
        down_sum = sum(values[i - min_idx] for i in down_indices)

        if not down_indices:
            expand_up = True
        elif not up_indices:
            expand_up = False
        elif up_sum > down_sum + _TIE_EPS:
            expand_up = True
        elif down_sum > up_sum + _TIE_EPS:
            expand_up = False
        else:
            # Exact tie: expand the side closer to POC; if equidistant, expand up.
            expand_up = (va_high - poc_idx) <= (poc_idx - va_low)

        if expand_up:
            va_high = up_indices[-1]
            accum += up_sum
        else:
            va_low = down_indices[-1]
            accum += down_sum

    return va_low, va_high


def _finalize_profile(
    bin_counts: Mapping[int, float],
    bin_size: float,
    value_area_pct: float,
) -> Profile:
    """Compute deterministic POC, Steidlmayer Value Area, and canonical ``Profile``."""
    if not bin_counts:
        raise ValueError("bin_counts must not be empty")
    step = _validate_bin_size(bin_size)
    pct = _validate_value_area_pct(value_area_pct)

    min_idx = min(bin_counts)
    max_idx = max(bin_counts)
    values = [float(bin_counts.get(idx, 0.0)) for idx in range(min_idx, max_idx + 1)]
    for val in values:
        if not math.isfinite(val) or val < 0.0:
            raise ValueError(f"bin counts must be finite and >= 0, got {val!r}")

    total_volume = sum(values)
    if total_volume == 0.0:
        poc_idx = (min_idx + max_idx) // 2
        va_low = min_idx
        va_high = max_idx
    else:
        poc_idx = _select_poc_index(values, min_idx, max_idx)
        va_low, va_high = _expand_value_area(
            values=values,
            min_idx=min_idx,
            max_idx=max_idx,
            poc_idx=poc_idx,
            target=total_volume * pct,
        )

    bins = tuple(
        (_bin_price(min_idx + offset, step), val)
        for offset, val in enumerate(values)
        if val > 0.0 or total_volume == 0.0
    )
    return Profile(
        poc=_bin_price(poc_idx, step),
        vah=_bin_price(va_high, step),
        val=_bin_price(va_low, step),
        bin_size=step,
        total_volume=total_volume,
        bins=bins,
    )


def build_profile(
    m1_bars: Sequence[Bar],
    bin_size: float,
    value_area_pct: float = 0.70,
) -> Profile:
    """Build a Steidlmayer Volume Profile by splitting bar volume across touched bins."""
    step, pct = _validate_profile_inputs(m1_bars, bin_size, value_area_pct)
    bin_counts: dict[int, float] = {}

    for bar in m1_bars:
        low_idx, high_idx = _bar_bin_range(bar, step)
        touched_bins = high_idx - low_idx + 1
        per_bin = bar.volume / touched_bins
        for idx in range(low_idx, high_idx + 1):
            bin_counts[idx] = bin_counts.get(idx, 0.0) + per_bin

    return _finalize_profile(bin_counts, step, pct)


__all__ = ["build_profile", "price_to_bin_index"]
