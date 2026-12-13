"""Deterministic 30-minute Steidlmayer TPO Profile builder for the isolated ``core`` brain."""

from __future__ import annotations

from collections.abc import Sequence

from core.types import Bar, Profile
from core.volume_profile import (
    _bar_bin_range,
    _finalize_profile,
    _validate_profile_inputs,
)


def build_tpo(
    bracket_bars: Sequence[Bar],
    bin_size: float,
    value_area_pct: float = 0.70,
) -> Profile:
    """Build a Steidlmayer TPO Profile counting one unit per bracket per touched bin."""
    step, pct = _validate_profile_inputs(bracket_bars, bin_size, value_area_pct)
    bin_counts: dict[int, float] = {}

    for bar in bracket_bars:
        low_idx, high_idx = _bar_bin_range(bar, step)
        for idx in range(low_idx, high_idx + 1):
            bin_counts[idx] = bin_counts.get(idx, 0.0) + 1.0

    return _finalize_profile(bin_counts, step, pct)


__all__ = ["build_tpo"]
