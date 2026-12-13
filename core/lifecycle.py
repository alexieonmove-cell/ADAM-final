"""Pure weekend-clock and open-trade/pending-limit exit evaluation for ``core``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
import math
from typing import Any

from core.resample import aggregate_bars
from core.types import (
    Bar,
    BrainState,
    LifecycleAction,
    OpenTrade,
    PendingOrder,
    Snapshot,
)

EPS = 1e-12
_ZERO_OFFSET = timedelta(0)


def _validate_utc(dt: datetime, field: str) -> None:
    """Ensure ``dt`` is timezone-aware and anchored at UTC (offset 0)."""
    if (
        not isinstance(dt, datetime)
        or dt.tzinfo is None
        or dt.utcoffset() != _ZERO_OFFSET
    ):
        raise ValueError(f"{field} must be a timezone-aware UTC datetime, got {dt!r}")


def _parse_hhmm(raw: Any, field: str) -> tuple[int, int]:
    """Strictly parse a 24-hour ``'HH:MM'`` UTC time string."""
    if (
        not isinstance(raw, str)
        or len(raw) != 5
        or raw[2] != ":"
        or not (raw[:2].isascii() and raw[:2].isdigit())
        or not (raw[3:].isascii() and raw[3:].isdigit())
    ):
        raise ValueError(f"{field} must be strictly formatted as 'HH:MM', got {raw!r}")

    hour = int(raw[:2])
    minute = int(raw[3:])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"{field} out of 24-hour range '00:00'-'23:59', got {raw!r}")
    return hour, minute


def _require_positive_int(value: Any, field: str) -> int:
    """Validate that ``value`` is a non-boolean integer strictly greater than zero."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field} must be an integer > 0, got {value!r}")
    return value


def _is_weekend_after_utc(
    now_utc: datetime,
    config: Mapping[str, Any],
    guard_key: str,
) -> bool:
    """Return True on Sat/Sun UTC or Friday at/after ``config['guards'][guard_key]``."""
    _validate_utc(now_utc, "now_utc")
    guards = config.get("guards") if isinstance(config, Mapping) else None
    if not isinstance(guards, Mapping) or guard_key not in guards:
        raise ValueError(f"missing config['guards'][{guard_key!r}]")

    cutoff_h, cutoff_m = _parse_hhmm(guards[guard_key], f"guards.{guard_key}")
    weekday = now_utc.weekday()
    if weekday in (5, 6):
        return True
    return weekday == 4 and (now_utc.hour, now_utc.minute) >= (cutoff_h, cutoff_m)


def is_weekend_no_new_utc(now_utc: datetime, config: Mapping[str, Any]) -> bool:
    """Return True when new entries are blocked by the Friday/weekend guard."""
    return _is_weekend_after_utc(now_utc, config, "weekend_no_new_utc")


def is_weekend_flat_utc(now_utc: datetime, config: Mapping[str, Any]) -> bool:
    """Return True when all open trades and pending limits must flatten for the weekend."""
    return _is_weekend_after_utc(now_utc, config, "weekend_flat_utc")


def _has_t1_runaway(
    order: PendingOrder,
    decision_bars: Sequence[Bar],
    spread: float,
) -> bool:
    """Return True if any closed decision bar after placement reached ``order.t1``."""
    if not math.isfinite(order.t1):
        raise ValueError(f"order.t1 must be finite, got {order.t1!r}")
    if order.side not in ("long", "short"):
        raise ValueError(f"unsupported order side: {order.side!r}")

    for bar in decision_bars:
        if bar.close_time_utc <= order.placed_bar_utc:
            continue
        if order.side == "long":
            if bar.high + EPS >= order.t1:
                return True
        elif bar.low + spread <= order.t1 + EPS:
            return True
    return False


def check_exits(
    open_trades: Sequence[OpenTrade],
    pending_orders: Sequence[PendingOrder],
    snapshot: Snapshot,
    brain_state: BrainState,
    config: Mapping[str, Any],
) -> tuple[LifecycleAction, ...]:
    """Evaluate weekend-flat, max-hold, VA-unfreeze, T1-runaway, and TTL exits/cancels."""
    if not math.isfinite(snapshot.spread):
        raise ValueError(f"snapshot.spread must be finite, got {snapshot.spread!r}")

    weekend_flat = is_weekend_flat_utc(snapshot.now_utc, config)

    mode_cfg = config.get(snapshot.mode) if isinstance(config, Mapping) else None
    if not isinstance(mode_cfg, Mapping):
        raise ValueError(f"config[{snapshot.mode!r}] must be a mapping")
    if "decision_tf_min" not in mode_cfg or "max_hold_bars" not in mode_cfg:
        raise ValueError(
            f"config[{snapshot.mode!r}] must define 'decision_tf_min' and 'max_hold_bars'"
        )

    decision_tf_min = _require_positive_int(
        mode_cfg["decision_tf_min"],
        f"{snapshot.mode}.decision_tf_min",
    )
    max_hold_bars = _require_positive_int(
        mode_cfg["max_hold_bars"],
        f"{snapshot.mode}.max_hold_bars",
    )

    decision_bars: tuple[Bar, ...] = (
        aggregate_bars(snapshot.m1_bars, decision_tf_min, snapshot.now_utc)
        if snapshot.m1_bars
        else ()
    )

    actions: list[LifecycleAction] = []
    emitted_ids: set[str] = set()

    for trade in open_trades:
        if trade.pair != snapshot.pair or trade.mode != snapshot.mode:
            continue
        if trade.idea_id in emitted_ids:
            continue
        if weekend_flat:
            actions.append(LifecycleAction(trade.idea_id, "close_market", "WEEKEND_FLAT"))
            emitted_ids.add(trade.idea_id)
        elif trade.bars_held >= max_hold_bars:
            actions.append(LifecycleAction(trade.idea_id, "close_market", "MAX_HOLD"))
            emitted_ids.add(trade.idea_id)

    for order in pending_orders:
        if order.pair != snapshot.pair or order.mode != snapshot.mode:
            continue
        if order.idea_id in emitted_ids:
            continue
        if weekend_flat:
            actions.append(LifecycleAction(order.idea_id, "cancel_limit", "WEEKEND_FLAT"))
            emitted_ids.add(order.idea_id)
        elif not brain_state.is_frozen:
            actions.append(
                LifecycleAction(order.idea_id, "cancel_limit", "LIMIT_VA_UNFROZEN")
            )
            emitted_ids.add(order.idea_id)
        elif _has_t1_runaway(order, decision_bars, snapshot.spread):
            actions.append(
                LifecycleAction(order.idea_id, "cancel_limit", "LIMIT_T1_RUNAWAY")
            )
            emitted_ids.add(order.idea_id)
        elif order.bars_elapsed >= order.ttl_bars:
            actions.append(
                LifecycleAction(order.idea_id, "cancel_limit", "LIMIT_TTL_EXPIRED")
            )
            emitted_ids.add(order.idea_id)

    return tuple(actions)


__all__ = [
    "EPS",
    "check_exits",
    "is_weekend_flat_utc",
    "is_weekend_no_new_utc",
]
