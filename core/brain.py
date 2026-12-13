"""Pure top-level decision engine combining auction, setups, scoring, and guards."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
import math
from typing import Any

from core import auction, scoring, setups
from core.lifecycle import is_weekend_no_new_utc
from core.resample import aggregate_bars
from core.types import BrainState, Decision, OrderPlan, Reject, Snapshot

EPS = 1e-12


def _require_positive_int(value: Any, field: str) -> int:
    """Validate that ``value`` is a non-boolean integer strictly greater than zero."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field} must be an integer > 0, got {value!r}")
    return value


def _require_non_negative_finite(value: Any, field: str) -> float:
    """Validate that ``value`` is a finite real number greater than or equal to zero."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0.0
    ):
        raise ValueError(f"{field} must be a finite number >= 0, got {value!r}")
    return float(value)


def _reject(
    snapshot: Snapshot,
    bar_close_utc: Any,
    reason: str,
    *,
    candidate: Any = None,
    score: Any = None,
) -> Reject:
    """Construct a structured ``Reject`` preserving snapshot pair and mode."""
    return Reject(
        pair=snapshot.pair,
        mode=snapshot.mode,
        bar_close_utc=bar_close_utc,
        reason=reason,
        candidate=candidate,
        score=score,
    )


def evaluate(
    snapshot: Snapshot,
    prev_state: BrainState,
    config: Mapping[str, Any],
) -> tuple[Decision, BrainState]:
    """Evaluate one market snapshot through the pure ADAM V7 decision pipeline."""
    if not isinstance(config, Mapping):
        raise ValueError("config must be a mapping")
    if snapshot.mode not in ("scalp", "swing"):
        raise ValueError(f"unsupported snapshot.mode: {snapshot.mode!r}")

    mode_cfg = config[snapshot.mode]
    if not isinstance(mode_cfg, Mapping):
        raise ValueError(f"config[{snapshot.mode!r}] must be a mapping")

    decision_tf_min = _require_positive_int(
        mode_cfg["decision_tf_min"],
        f"{snapshot.mode}.decision_tf_min",
    )
    spike_range_mult = _require_non_negative_finite(
        mode_cfg["spike_range_mult"],
        f"{snapshot.mode}.spike_range_mult",
    )
    score_cfg = config["score"]
    if not isinstance(score_cfg, Mapping):
        raise ValueError("config['score'] must be a mapping")
    threshold = _require_non_negative_finite(
        score_cfg["threshold"],
        "score.threshold",
    )
    if threshold > 100.0:
        raise ValueError(f"score.threshold must be <= 100.0, got {threshold!r}")

    # 2. Mode toggle gate
    if not bool(mode_cfg["enabled"]):
        return _reject(snapshot, None, "MODE_DISABLED"), prev_state

    # 3. Closed-bar & idempotency pre-checks before advancing auction state
    closed_decision_bars = aggregate_bars(
        snapshot.m1_bars,
        decision_tf_min,
        snapshot.now_utc,
    )
    if not closed_decision_bars:
        return _reject(snapshot, None, "NOT_MATURE"), prev_state

    latest_close = closed_decision_bars[-1].close_time_utc
    if prev_state.last_bar_utc is not None and latest_close <= prev_state.last_bar_utc:
        return _reject(snapshot, latest_close, "DUPLICATE_BAR"), prev_state

    # 4. Pure auction state transition (always advances on every new closed bar)
    auction_state, next_state = auction.update_state(snapshot, prev_state, config)
    bar_close = auction_state.bar_close_utc

    # 5. Ordered pre-setup gates (always return next_state so state stays current)
    if not auction_state.is_mature:
        return _reject(snapshot, bar_close, "NOT_MATURE"), next_state
    if auction_state.atr <= 0.0 or auction_state.bin_size <= 0.0:
        return _reject(snapshot, bar_close, "ZERO_RANGE"), next_state
    if auction_state.both_edges_hit:
        return _reject(snapshot, bar_close, "BOTH_EDGES_HIT"), next_state
    if is_weekend_no_new_utc(snapshot.now_utc, config) or is_weekend_no_new_utc(
        bar_close,
        config,
    ):
        return _reject(snapshot, bar_close, "WEEKEND_NO_NEW"), next_state

    # 6. Candidate detection, scoring, and deterministic selection
    candidates = setups.find(auction_state, next_state, config)
    if not candidates:
        return _reject(snapshot, bar_close, "NO_SETUP"), next_state

    scored = tuple((cand, scoring.score(cand, auction_state, config)) for cand in candidates)
    best_candidate, best_score = max(scored, key=lambda item: item[1].total)

    # 7. Post-candidate gates (attach telemetry, never increment attempt counts)
    if (
        auction_state.median_bar_range > 0.0
        and auction_state.trigger_bar.range
        > spike_range_mult * auction_state.median_bar_range + EPS
    ):
        return (
            _reject(
                snapshot,
                bar_close,
                "SPIKE_BAR",
                candidate=best_candidate,
                score=best_score,
            ),
            next_state,
        )

    if best_score.total + EPS < threshold:
        return (
            _reject(
                snapshot,
                bar_close,
                "SCORE_BELOW_THRESHOLD",
                candidate=best_candidate,
                score=best_score,
            ),
            next_state,
        )

    # 8. Qualifying OrderPlan & episode attempt increment
    plan = OrderPlan(
        pair=best_candidate.pair,
        mode=best_candidate.mode,
        setup=best_candidate.setup,
        side=best_candidate.side,
        edge=best_candidate.edge,
        order_type=best_candidate.order_type,
        bar_close_utc=best_candidate.bar_close_utc,
        entry=best_candidate.entry,
        stop=best_candidate.stop,
        t1=best_candidate.t1,
        t2=best_candidate.t2,
        r_distance=best_candidate.r_distance,
        score=best_score,
        limit_ttl_bars=best_candidate.limit_ttl_bars,
    )

    if best_candidate.edge == "vah":
        updated_state = replace(next_state, attempts_vah=next_state.attempts_vah + 1)
    elif best_candidate.edge == "val":
        updated_state = replace(next_state, attempts_val=next_state.attempts_val + 1)
    else:
        raise ValueError(f"unsupported edge: {best_candidate.edge!r}")

    return plan, updated_state


__all__ = ["EPS", "evaluate"]
