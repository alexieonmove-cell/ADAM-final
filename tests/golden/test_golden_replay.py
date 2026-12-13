"""Brain gate unit/integration tests and 10-day golden replay tests (Task 9)."""

from __future__ import annotations

from collections import Counter
import csv
from datetime import UTC, datetime, timedelta
import gzip
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from core import brain
from core.brain import evaluate
from core.lifecycle import check_exits, is_weekend_no_new_utc
from core.risk import approve
from core.types import (
    AccountState,
    Bar,
    BrainState,
    Candidate,
    OpenTrade,
    OrderPlan,
    PendingOrder,
    Reject,
    ScoreResult,
    SizedOrderPlan,
    Snapshot,
    SymbolSpec,
)

TICK_SIZE = 0.00001
PIP_SIZE = 0.0001
DEFAULT_SPREAD = 0.00005
START_MON = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = REPO_ROOT / "config.yaml"
GOLDEN_DIR = Path(__file__).resolve().parent
FIXTURE_CSV_GZ = GOLDEN_DIR / "eurusd_10d_m1.csv.gz"
EXPECTED_JSON_PATH = GOLDEN_DIR / "expected_golden.json"


def _make_config() -> dict[str, Any]:
    """Return a clean test config matching ``config.yaml`` structure with fast scalp window."""
    return {
        "pairs": ["EUR_USD"],
        "data_source": "oanda",
        "guards": {
            "weekend_no_new_utc": "19:30",
            "weekend_flat_utc": "20:45",
            "max_basis_pips": 1.0,
        },
        "profile": {
            "atr_period": 14,
            "bin_atr_div": 8,
            "value_area_pct": 0.70,
            "tpo_bracket_min": 30,
            "unfreeze_closes": 6,
            "unfreeze_outside_closes": 12,
            "unfreeze_outside_atr": 1.0,
            "poc_migration_bars": 12,
        },
        "scalp": {
            "enabled": True,
            "allow_rejection": True,
            "allow_acceptance": True,
            "decision_tf_min": 5,
            "window_bars": 24,
            "accept_tf_min": 15,
            "accept_closes": 2,
            "reject_stop_extra_atr": 0.5,
            "reject_t1_mode": "poc",
            "min_t1_r": 1.0,
            "accept_stop_atr": 2.0,
            "accept_t1_r": 1.5,
            "accept_t2_r": 3.0,
            "accept_limit_ttl_bars": 12,
            "max_hold_bars": 48,
            "spike_range_mult": 3.0,
        },
        "swing": {
            "enabled": True,
            "allow_rejection": True,
            "allow_acceptance": True,
            "decision_tf_min": 15,
            "window_bars": 500,
            "accept_tf_min": 240,
            "accept_closes": 2,
            "reject_stop_extra_atr": 0.5,
            "reject_t1_mode": "r_mult",
            "reject_t1_r": 1.5,
            "min_t1_r": 1.0,
            "accept_stop_atr": 2.0,
            "accept_t1_r": 1.5,
            "accept_t2_r": 3.0,
            "accept_limit_ttl_bars": 16,
            "max_hold_bars": 288,
            "spike_range_mult": 3.0,
        },
        "score": {
            "threshold": 70,
            "weights": {
                "value": 30,
                "poc": 20,
                "agreement": 20,
                "participation": 15,
                "cost_room": 15,
            },
        },
        "risk": {
            "scalp_pct": 0.25,
            "swing_pct": 0.50,
            "scale_at_70": 0.50,
            "scale_at_90": 1.00,
            "max_open_pct": 1.50,
            "max_per_currency": 2,
            "daily_loss_pct": 1.50,
            "max_spread_pips": 1.5,
        },
    }


def _m1_bar(
    open_time: datetime,
    open_p: float,
    high_p: float,
    low_p: float,
    close_p: float,
    volume: int = 20,
) -> Bar:
    """Create a validated 1-minute UTC Bid bar."""
    return Bar(
        open_time_utc=open_time,
        close_time_utc=open_time + timedelta(minutes=1),
        open=round(open_p, 6),
        high=round(high_p, 6),
        low=round(low_p, 6),
        close=round(close_p, 6),
        volume=volume,
    )


def _m5_bar_m1s(
    bar_idx: int,
    open_p: float,
    high_p: float,
    low_p: float,
    close_p: float,
    *,
    poc_anchor: float | None = None,
    anchor_vol: int = 80,
    edge_vol: int = 20,
    start_time: datetime = START_MON,
) -> tuple[Bar, ...]:
    """Build 5 M1 bars forming one M5 bar while anchoring volume inside [low, high]."""
    base_t = start_time + timedelta(minutes=5 * bar_idx)
    o = round(open_p, 6)
    h = round(high_p, 6)
    lo = round(low_p, 6)
    c = round(close_p, 6)
    mid = round((o + c) / 2.0, 6)
    a = mid if poc_anchor is None else round(min(h, max(lo, poc_anchor)), 6)
    return (
        _m1_bar(base_t + timedelta(minutes=0), o, h, lo, a, edge_vol),
        _m1_bar(base_t + timedelta(minutes=1), a, a, a, a, anchor_vol),
        _m1_bar(base_t + timedelta(minutes=2), a, a, a, a, anchor_vol),
        _m1_bar(base_t + timedelta(minutes=3), a, a, a, a, anchor_vol),
        _m1_bar(base_t + timedelta(minutes=4), a, max(a, c), min(a, c), c, edge_vol),
    )


def _build_balanced_scalp_history(
    num_m5_bars: int = 36,
    *,
    start_time: datetime = START_MON,
    flat: bool = False,
) -> list[Bar]:
    """Create a multi-bar M1 stream forming a balanced ~38-pip range around 1.10200."""
    m1s: list[Bar] = []
    quiet_start = max(24, num_m5_bars - 6)
    for idx in range(num_m5_bars):
        if flat:
            m1s.extend(
                _m5_bar_m1s(
                    idx,
                    1.10200,
                    1.10200,
                    1.10200,
                    1.10200,
                    poc_anchor=1.10200,
                    anchor_vol=20,
                    edge_vol=20,
                    start_time=start_time,
                )
            )
            continue

        if idx < quiet_start:
            mod = idx % 4
            if mod == 0:
                hi, lo, op, cl = 1.10390, 1.10350, 1.10360, 1.10380
                anchor, a_vol, e_vol = 1.10370, 40, 20
            elif mod == 1:
                hi, lo, op, cl = 1.10050, 1.10010, 1.10040, 1.10020
                anchor, a_vol, e_vol = 1.10030, 40, 20
            else:
                hi, lo, op, cl = 1.10220, 1.10180, 1.10190, 1.10210
                anchor, a_vol, e_vol = 1.10200, 45, 15
        else:
            if idx % 2 == 0:
                hi, lo, op, cl = 1.10220, 1.10180, 1.10190, 1.10210
                anchor, a_vol, e_vol = 1.10200, 20, 10
            else:
                hi, lo, op, cl = 1.10230, 1.10190, 1.10200, 1.10220
                anchor, a_vol, e_vol = 1.10210, 20, 10

        m1s.extend(
            _m5_bar_m1s(
                idx,
                op,
                hi,
                lo,
                cl,
                poc_anchor=anchor,
                anchor_vol=a_vol,
                edge_vol=e_vol,
                start_time=start_time,
            )
        )
    return m1s


def _step_bars(
    m1s: list[Bar],
    cfg: dict[str, Any],
    *,
    mode: str = "scalp",
    spread: float = DEFAULT_SPREAD,
) -> tuple[list[tuple[Any, BrainState]], BrainState]:
    """Step ``evaluate`` sequentially across every closed decision bar boundary."""
    tf = int(cfg[mode]["decision_tf_min"])
    first_open = m1s[0].open_time_utc
    last_close = m1s[-1].close_time_utc
    results: list[tuple[Any, BrainState]] = []
    state = BrainState.initial()
    cursor = first_open + timedelta(minutes=tf)
    while cursor <= last_close:
        prefix = tuple(b for b in m1s if b.close_time_utc <= cursor)
        snap = Snapshot(
            pair="EUR_USD",
            mode=mode,  # type: ignore[arg-type]
            now_utc=cursor,
            m1_bars=prefix,
            spread=spread,
            tick_size=TICK_SIZE,
            pip_size=PIP_SIZE,
        )
        decision, state = evaluate(snap, state, cfg)
        results.append((decision, state))
        cursor += timedelta(minutes=tf)
    return results, state


def test_brain_mode_disabled_returns_reject_and_preserves_state() -> None:
    """Disabled mode rejects immediately with MODE_DISABLED without touching BrainState."""
    cfg = _make_config()
    cfg["scalp"]["enabled"] = False
    m1s = tuple(_build_balanced_scalp_history(5))
    prev = BrainState(inside_close_count=3, attempts_vah=1)
    snap = Snapshot(
        pair="EUR_USD",
        mode="scalp",
        now_utc=m1s[-1].close_time_utc,
        m1_bars=m1s,
        spread=DEFAULT_SPREAD,
        tick_size=TICK_SIZE,
        pip_size=PIP_SIZE,
    )

    decision, next_state = evaluate(snap, prev, cfg)

    assert decision == Reject("EUR_USD", "scalp", None, "MODE_DISABLED")
    assert next_state == prev


def test_brain_empty_or_unclosed_m1_returns_not_mature_preserving_state() -> None:
    """Empty M1 feed or unclosed initial bar rejects with NOT_MATURE and leaves state unchanged."""
    cfg = _make_config()
    prev = BrainState.initial()
    empty_snap = Snapshot(
        pair="EUR_USD",
        mode="scalp",
        now_utc=START_MON + timedelta(minutes=5),
        m1_bars=(),
        spread=DEFAULT_SPREAD,
        tick_size=TICK_SIZE,
        pip_size=PIP_SIZE,
    )
    decision, next_state = evaluate(empty_snap, prev, cfg)
    assert decision == Reject("EUR_USD", "scalp", None, "NOT_MATURE")
    assert next_state == prev

    partial_m1s = tuple(_build_balanced_scalp_history(1)[:4])
    partial_snap = Snapshot(
        pair="EUR_USD",
        mode="scalp",
        now_utc=START_MON + timedelta(minutes=4),
        m1_bars=partial_m1s,
        spread=DEFAULT_SPREAD,
        tick_size=TICK_SIZE,
        pip_size=PIP_SIZE,
    )
    decision2, next_state2 = evaluate(partial_snap, prev, cfg)
    assert decision2 == Reject("EUR_USD", "scalp", None, "NOT_MATURE")
    assert next_state2 == prev


def test_brain_duplicate_and_stale_bar_returns_duplicate_bar_preserving_state() -> None:
    """Calling evaluate twice on the same bar_close_utc returns DUPLICATE_BAR and keeps BrainState."""
    cfg = _make_config()
    m1s = _build_balanced_scalp_history(26)
    _, state = _step_bars(m1s, cfg)
    assert state.last_bar_utc is not None

    snap = Snapshot(
        pair="EUR_USD",
        mode="scalp",
        now_utc=state.last_bar_utc + timedelta(minutes=2),
        m1_bars=tuple(m1s),
        spread=DEFAULT_SPREAD,
        tick_size=TICK_SIZE,
        pip_size=PIP_SIZE,
    )
    decision, next_state = evaluate(snap, state, cfg)

    assert decision == Reject("EUR_USD", "scalp", state.last_bar_utc, "DUPLICATE_BAR")
    assert next_state == state


def test_brain_zero_range_guard_returns_zero_range_and_advances_state() -> None:
    """Mature series with zero ATR returns ZERO_RANGE while advancing BrainState."""
    cfg = _make_config()
    m1s = _build_balanced_scalp_history(36, flat=True)
    results, final_state = _step_bars(m1s, cfg)
    last_decision, _ = results[-1]

    assert isinstance(last_decision, Reject)
    assert last_decision.reason == "ZERO_RANGE"
    assert last_decision.bar_close_utc == m1s[-1].close_time_utc
    assert final_state.last_bar_utc == m1s[-1].close_time_utc
    assert len(final_state.poc_history) == 12


def test_brain_both_edges_hit_returns_reject_and_keeps_unfrozen() -> None:
    """Single bar piercing both prev_dev_vah and prev_dev_val returns BOTH_EDGES_HIT."""
    cfg = _make_config()
    m1s = _build_balanced_scalp_history(36)
    _, state = _step_bars(m1s, cfg)
    assert state.prev_dev_profile is not None
    assert not state.is_frozen

    ref = state.prev_dev_profile
    bar_idx = 36
    m1s_with_both = m1s + list(
        _m5_bar_m1s(
            bar_idx,
            ref.poc,
            ref.vah + 0.00050,
            ref.val - 0.00050,
            ref.poc,
            poc_anchor=ref.poc,
        )
    )
    close_t = m1s_with_both[-1].close_time_utc
    snap = Snapshot(
        pair="EUR_USD",
        mode="scalp",
        now_utc=close_t,
        m1_bars=tuple(m1s_with_both),
        spread=DEFAULT_SPREAD,
        tick_size=TICK_SIZE,
        pip_size=PIP_SIZE,
    )
    decision, next_state = evaluate(snap, state, cfg)

    assert decision == Reject("EUR_USD", "scalp", close_t, "BOTH_EDGES_HIT")
    assert next_state.last_bar_utc == close_t
    assert next_state.is_frozen is False


def test_brain_weekend_no_new_rejects_but_advances_brain_state() -> None:
    """At Friday 19:30 UTC, evaluate rejects with WEEKEND_NO_NEW yet still advances BrainState."""
    cfg = _make_config()
    friday_start = datetime(2026, 1, 9, 16, 25, tzinfo=UTC)  # 37 bars -> 19:30 UTC
    m1s = _build_balanced_scalp_history(37, start_time=friday_start)
    results, final_state = _step_bars(m1s[:-5], cfg)
    assert results[-1][0].reason == "NO_SETUP"

    # First verify now_utc == 19:30 UTC blocks even if bar_close < 19:30 (with a synthetic new bar)
    assert final_state.prev_dev_profile is not None
    poke_high = final_state.prev_dev_profile.vah + 0.00040
    m1s_poke = m1s[:-5] + list(
        _m5_bar_m1s(
            36,
            final_state.prev_dev_profile.vah - 0.00010,
            poke_high,
            final_state.prev_dev_profile.poc + 0.00010,
            poke_high - 0.00005,
            poc_anchor=final_state.prev_dev_profile.poc,
            start_time=friday_start,
        )
    )
    close_t = m1s_poke[-1].close_time_utc
    assert close_t == datetime(2026, 1, 9, 19, 30, tzinfo=UTC)

    snap = Snapshot(
        pair="EUR_USD",
        mode="scalp",
        now_utc=close_t,
        m1_bars=tuple(m1s_poke),
        spread=DEFAULT_SPREAD,
        tick_size=TICK_SIZE,
        pip_size=PIP_SIZE,
    )
    decision, next_state = evaluate(snap, final_state, cfg)

    assert decision == Reject("EUR_USD", "scalp", close_t, "WEEKEND_NO_NEW")
    assert next_state.last_bar_utc == close_t
    assert next_state.is_frozen is True
    assert next_state.excursion_high == pytest.approx(poke_high)

    # Also verify snapshot.now_utc >= 19:30 blocks an earlier bar_close
    early_close = m1s[:-5][-1].close_time_utc
    assert early_close == datetime(2026, 1, 9, 19, 25, tzinfo=UTC)
    early_decision, early_next = evaluate(
        Snapshot(
            pair="EUR_USD",
            mode="scalp",
            now_utc=close_t,
            m1_bars=tuple(m1s[:-5]),
            spread=DEFAULT_SPREAD,
            tick_size=TICK_SIZE,
            pip_size=PIP_SIZE,
        ),
        results[-2][1],
        cfg,
    )
    assert early_decision == Reject("EUR_USD", "scalp", early_close, "WEEKEND_NO_NEW")
    assert early_next.last_bar_utc == early_close


def test_brain_spike_bar_rejects_with_telemetry_and_no_attempt_increment() -> None:
    """Trigger bar exceeding spike_range_mult * median_bar_range returns SPIKE_BAR with telemetry."""
    cfg = _make_config()
    m1s = _build_balanced_scalp_history(36)
    _, state = _step_bars(m1s, cfg)
    assert state.prev_dev_profile is not None
    ref = state.prev_dev_profile

    m1s.extend(
        _m5_bar_m1s(
            36,
            ref.vah - 0.00010,
            ref.vah + 0.00025,
            ref.vah - 0.00015,
            ref.vah + 0.00010,
            poc_anchor=ref.poc,
        )
    )
    close_36 = m1s[-1].close_time_utc
    _, state_36 = evaluate(
        Snapshot("EUR_USD", "scalp", close_36, tuple(m1s), DEFAULT_SPREAD, TICK_SIZE, PIP_SIZE),
        state,
        cfg,
    )
    assert state_36.is_frozen is True

    spike_bar_high = ref.vah + 0.00020
    spike_bar_low = ref.val + 0.00005
    spike_close = ref.vah - 0.00005
    m1s.extend(
        _m5_bar_m1s(
            37,
            ref.vah - 0.00005,
            spike_bar_high,
            spike_bar_low,
            spike_close,
            poc_anchor=ref.poc,
        )
    )
    close_37 = m1s[-1].close_time_utc
    decision, state_37 = evaluate(
        Snapshot("EUR_USD", "scalp", close_37, tuple(m1s), DEFAULT_SPREAD, TICK_SIZE, PIP_SIZE),
        state_36,
        cfg,
    )

    assert isinstance(decision, Reject)
    assert decision.reason == "SPIKE_BAR"
    assert decision.bar_close_utc == close_37
    assert decision.candidate is not None
    assert decision.score is not None
    assert state_37.attempts_vah == 0
    assert state_37.attempts_val == 0


def test_brain_weak_score_does_not_burn_episode_and_subsequent_strong_setup_fires() -> None:
    """SCORE_BELOW_THRESHOLD attaches telemetry, leaves attempts=0, and lets a later >=70 setup fire."""
    cfg = _make_config()
    m1s = _build_balanced_scalp_history(36)
    _, state = _step_bars(m1s, cfg)
    assert state.prev_dev_profile is not None
    ref = state.prev_dev_profile

    tiny_poke_high = ref.vah + 0.00002
    m1s_freeze = list(m1s) + list(
        _m5_bar_m1s(
            36,
            ref.vah - 0.00002,
            tiny_poke_high,
            ref.vah - 0.00002,
            ref.vah + 0.00001,
            poc_anchor=ref.poc,
            anchor_vol=1,
            edge_vol=1,
        )
    )
    close_36 = m1s_freeze[-1].close_time_utc
    dec_36, state_36 = evaluate(
        Snapshot(
            "EUR_USD", "scalp", close_36, tuple(m1s_freeze), 0.00012, TICK_SIZE, PIP_SIZE
        ),
        state,
        cfg,
    )
    assert dec_36 == Reject("EUR_USD", "scalp", close_36, "NO_SETUP")
    assert state_36.is_frozen is True

    weak_close = ref.vah - 0.00005
    m1s_weak = list(m1s_freeze) + list(
        _m5_bar_m1s(
            37,
            ref.vah - 0.00002,
            ref.vah,
            weak_close - 0.00005,
            weak_close,
            poc_anchor=ref.poc,
            anchor_vol=1,
            edge_vol=1,
        )
    )
    close_37 = m1s_weak[-1].close_time_utc
    dec_37, state_37 = evaluate(
        Snapshot(
            "EUR_USD", "scalp", close_37, tuple(m1s_weak), 0.00014, TICK_SIZE, PIP_SIZE
        ),
        state_36,
        cfg,
    )
    assert isinstance(dec_37, Reject)
    assert dec_37.reason == "SCORE_BELOW_THRESHOLD"
    assert dec_37.candidate is not None
    assert dec_37.score is not None
    assert dec_37.score.total < 70.0
    assert state_37.attempts_vah == 0

    m1s_deep = m1s_weak + list(
        _m5_bar_m1s(
            38,
            ref.vah - 0.00010,
            ref.vah + 0.00065,
            ref.vah - 0.00010,
            ref.vah + 0.00015,
            poc_anchor=ref.poc,
            anchor_vol=60,
            edge_vol=20,
        )
    )
    close_38 = m1s_deep[-1].close_time_utc
    _, state_38 = evaluate(
        Snapshot(
            "EUR_USD", "scalp", close_38, tuple(m1s_deep), DEFAULT_SPREAD, TICK_SIZE, PIP_SIZE
        ),
        state_37,
        cfg,
    )
    assert state_38.is_frozen is True

    m1s_fire = m1s_deep + list(
        _m5_bar_m1s(
            39,
            ref.vah - 0.00002,
            ref.vah,
            ref.vah - 0.00010,
            ref.vah - 0.00005,
            poc_anchor=ref.poc,
            anchor_vol=200,
            edge_vol=40,
        )
    )
    close_39 = m1s_fire[-1].close_time_utc
    dec_39, state_39 = evaluate(
        Snapshot(
            "EUR_USD", "scalp", close_39, tuple(m1s_fire), DEFAULT_SPREAD, TICK_SIZE, PIP_SIZE
        ),
        state_38,
        cfg,
    )
    assert isinstance(dec_39, OrderPlan)
    assert dec_39.edge == "vah"
    assert dec_39.score.total >= 70.0
    assert state_39.attempts_vah == 1

    m1s_second = m1s_fire + list(
        _m5_bar_m1s(
            40,
            ref.vah - 0.00010,
            ref.vah - 0.00005,
            ref.vah - 0.00030,
            ref.vah - 0.00025,
            poc_anchor=ref.poc,
            anchor_vol=200,
            edge_vol=40,
        )
    )
    close_40 = m1s_second[-1].close_time_utc
    dec_40, state_40 = evaluate(
        Snapshot(
            "EUR_USD", "scalp", close_40, tuple(m1s_second), DEFAULT_SPREAD, TICK_SIZE, PIP_SIZE
        ),
        state_39,
        cfg,
    )
    assert dec_40 == Reject("EUR_USD", "scalp", close_40, "NO_SETUP")
    assert state_40.attempts_vah == 1


def test_brain_val_order_plan_increments_attempts_val_and_blocks_repeat() -> None:
    """Qualifying VAL Acceptance OrderPlan increments attempts_val to 1 and blocks a 2nd VAL signal."""
    cfg = _make_config()
    m1s = _build_balanced_scalp_history(36)  # closes at 03:00 UTC (M15 boundary)
    _, state = _step_bars(m1s, cfg)
    assert state.prev_dev_profile is not None
    ref = state.prev_dev_profile

    # Two consecutive M15 bars (6 M5 bars: idx 36..41) closing ~0.00040 below ref.val
    # First M5 bar pokes below ref.val to freeze VA; bars 36..41 stay within 1.0*ATR so no zombie unfreeze.
    stream = list(m1s)
    for idx in range(36, 42):
        lo_p = ref.val - 0.00045
        hi_p = ref.val - 0.00010
        op_p = ref.val - 0.00020
        cl_p = ref.val - 0.00040
        a_vol = 200 if idx == 41 else 40
        stream.extend(
            _m5_bar_m1s(
                idx,
                op_p,
                hi_p,
                lo_p,
                cl_p,
                anchor_vol=a_vol,
                edge_vol=20,
            )
        )
        close_t = stream[-1].close_time_utc
        dec, state = evaluate(
            Snapshot("EUR_USD", "scalp", close_t, tuple(stream), DEFAULT_SPREAD, TICK_SIZE, PIP_SIZE),
            state,
            cfg,
        )

    assert state.is_frozen is True
    assert isinstance(dec, OrderPlan)
    assert dec.setup == "acceptance"
    assert dec.edge == "val"
    assert dec.side == "short"
    assert dec.order_type == "limit"
    assert dec.limit_ttl_bars == 12
    assert state.attempts_val == 1
    assert state.attempts_vah == 0

    # Bar 42: bounce back above ref.val (would otherwise be VAL Rejection) is blocked by attempts_val == 1
    stream.extend(
        _m5_bar_m1s(
            42,
            ref.val - 0.00010,
            ref.val + 0.00025,
            ref.val - 0.00010,
            ref.val + 0.00015,
            anchor_vol=200,
            edge_vol=40,
        )
    )
    close_42 = stream[-1].close_time_utc
    dec_42, state_42 = evaluate(
        Snapshot("EUR_USD", "scalp", close_42, tuple(stream), DEFAULT_SPREAD, TICK_SIZE, PIP_SIZE),
        state,
        cfg,
    )
    assert dec_42 == Reject("EUR_USD", "scalp", close_42, "NO_SETUP")
    assert state_42.attempts_val == 1


def test_brain_selects_highest_scoring_candidate_and_breaks_ties_by_find_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multiple candidates pick max score, with ties broken deterministically by setups.find order."""
    cfg = _make_config()
    m1s = _build_balanced_scalp_history(36)
    _, state = _step_bars(m1s, cfg)
    bar_36 = _m5_bar_m1s(36, 1.10200, 1.10220, 1.10180, 1.10210)
    m1s_36 = tuple(m1s + list(bar_36))
    close_36 = m1s_36[-1].close_time_utc

    cand_vah = Candidate(
        pair="EUR_USD",
        mode="scalp",
        setup="rejection",
        side="short",
        edge="vah",
        order_type="market",
        bar_close_utc=close_36,
        entry=1.10350,
        stop=1.10450,
        t1=1.10200,
        t2=1.10050,
        r_distance=0.00100,
        excursion_atr=0.5,
    )
    cand_val = Candidate(
        pair="EUR_USD",
        mode="scalp",
        setup="rejection",
        side="long",
        edge="val",
        order_type="market",
        bar_close_utc=close_36,
        entry=1.10050,
        stop=1.09950,
        t1=1.10200,
        t2=1.10350,
        r_distance=0.00100,
        excursion_atr=0.5,
    )

    def _score_result(total: float) -> ScoreResult:
        return ScoreResult(
            total=total,
            factors=(("value", 1.0),),
            weighted_points=(("value", total),),
            raw_metrics=(("spread_r_ratio", 0.05),),
        )

    monkeypatch.setattr(brain.setups, "find", lambda *_args, **_kwargs: (cand_vah, cand_val))

    # Case 1: second candidate scores strictly higher -> wins
    monkeypatch.setattr(
        brain.scoring,
        "score",
        lambda cand, *_args, **_kwargs: _score_result(75.0 if cand.edge == "vah" else 90.0),
    )
    snap = Snapshot("EUR_USD", "scalp", close_36, m1s_36, DEFAULT_SPREAD, TICK_SIZE, PIP_SIZE)
    dec_higher, state_higher = evaluate(snap, state, cfg)
    assert isinstance(dec_higher, OrderPlan)
    assert dec_higher.edge == "val"
    assert dec_higher.score.total == 90.0
    assert state_higher.attempts_val == 1
    assert state_higher.attempts_vah == 0

    # Case 2: exact tie -> first candidate in setups.find order wins
    monkeypatch.setattr(
        brain.scoring,
        "score",
        lambda *_args, **_kwargs: _score_result(80.0),
    )
    dec_tie, state_tie = evaluate(snap, state, cfg)
    assert isinstance(dec_tie, OrderPlan)
    assert dec_tie.edge == "vah"
    assert dec_tie.score.total == 80.0
    assert state_tie.attempts_vah == 1
    assert state_tie.attempts_val == 0


# ---------------------------------------------------------------------------
# PART B: 10-Day Golden Fixture Replay Tests (using actual config.yaml)
# ---------------------------------------------------------------------------


def _load_real_config() -> dict[str, Any]:
    """Load the project's canonical ``config.yaml``."""
    with CONFIG_PATH.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    assert isinstance(data, dict)
    return data


def _load_golden_m1_bars() -> tuple[Bar, ...]:
    """Load compressed 10-day M1 Bid bars from ``tests/golden/eurusd_10d_m1.csv.gz``."""
    bars: list[Bar] = []
    with gzip.open(FIXTURE_CSV_GZ, "rt", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            open_dt = datetime.fromisoformat(row["open_time_utc"])
            bars.append(
                Bar(
                    open_time_utc=open_dt,
                    close_time_utc=open_dt + timedelta(minutes=1),
                    open=float(row["open"]),
                    high=float(row["high"]),
                    low=float(row["low"]),
                    close=float(row["close"]),
                    volume=int(row["volume"]),
                )
            )
    return tuple(bars)


def _serialize_plan(plan: OrderPlan) -> dict[str, Any]:
    """Serialize an ``OrderPlan`` into the exact schema stored in ``expected_golden.json``."""
    return {
        "bar_close_utc": plan.bar_close_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "mode": plan.mode,
        "setup": plan.setup,
        "side": plan.side,
        "edge": plan.edge,
        "order_type": plan.order_type,
        "entry": plan.entry,
        "stop": plan.stop,
        "t1": plan.t1,
        "t2": plan.t2,
        "r_distance": plan.r_distance,
        "score_total": plan.score.total,
        "limit_ttl_bars": plan.limit_ttl_bars,
    }


def _run_golden_mode(
    bars: tuple[Bar, ...],
    cfg: dict[str, Any],
    expected: dict[str, Any],
    mode: str,
    *,
    capture_samples: bool = False,
) -> dict[str, Any]:
    """Replay all closed decision bars for ``mode`` using an exact rolling M1 slice."""
    tf = int(cfg[mode]["decision_tf_min"])
    lookback = (
        int(cfg[mode]["window_bars"]) * tf
        + int(cfg[mode]["accept_closes"]) * int(cfg[mode]["accept_tf_min"])
    )
    spread = float(expected["spread"])
    tick_size = float(expected["tick_size"])
    pip_size = float(expected["pip_size"])
    pair = str(expected["pair"])

    state = BrainState.initial()
    plans: list[OrderPlan] = []
    reasons: Counter[str] = Counter()
    samples: list[tuple[int, BrainState, Any, BrainState]] = []

    sample_targets = {
        tf * 10,  # early warmup
        tf * (int(cfg[mode]["window_bars"]) + 15),  # early mature
    }

    for end_idx in range(tf, len(bars) + 1, tf):
        bar_close = bars[end_idx - 1].close_time_utc
        if bar_close.minute % tf != 0:
            continue
        prev_state = state
        m1_slice = bars[max(0, end_idx - lookback) : end_idx]
        snap = Snapshot(
            pair=pair,
            mode=mode,  # type: ignore[arg-type]
            now_utc=bar_close,
            m1_bars=m1_slice,
            spread=spread,
            tick_size=tick_size,
            pip_size=pip_size,
        )
        decision, state = evaluate(snap, prev_state, cfg)
        if isinstance(decision, OrderPlan):
            plans.append(decision)
            reasons["ORDER_PLAN"] += 1
        else:
            reasons[decision.reason] += 1

        if capture_samples and (
            end_idx in sample_targets
            or isinstance(decision, OrderPlan)
            or (
                bar_close.weekday() == 0
                and bar_close.hour == 0
                and bar_close.minute == 0
            )
            or (
                bar_close.weekday() == 4
                and bar_close.hour == 19
                and bar_close.minute == 30
            )
        ):
            samples.append((end_idx, prev_state, decision, state))

    return {
        "plans": tuple(plans),
        "reasons": dict(sorted(reasons.items())),
        "final_state": state,
        "samples": tuple(samples),
    }


@pytest.fixture(scope="module")
def golden_context() -> dict[str, Any]:
    """Load config/fixture/expected JSON and execute the 10-day Scalp + Swing replay once."""
    cfg = _load_real_config()
    bars = _load_golden_m1_bars()
    expected = json.loads(EXPECTED_JSON_PATH.read_text(encoding="utf-8"))
    scalp_run = _run_golden_mode(bars, cfg, expected, "scalp", capture_samples=True)
    swing_run = _run_golden_mode(bars, cfg, expected, "swing", capture_samples=True)
    return {
        "cfg": cfg,
        "bars": bars,
        "expected": expected,
        "scalp": scalp_run,
        "swing": swing_run,
    }


def test_golden_replay_matches_expected_snapshot_bit_for_bit(
    golden_context: dict[str, Any],
) -> None:
    """10-day Scalp and Swing replays mature, emit qualifying OrderPlans, and match JSON bit-for-bit."""
    bars = golden_context["bars"]
    expected = golden_context["expected"]
    assert len(bars) == expected["total_m1_bars"]

    actual_summary: dict[str, Any] = {
        "fixture": "eurusd_10d_m1.csv.gz",
        "pair": expected["pair"],
        "spread": expected["spread"],
        "tick_size": expected["tick_size"],
        "pip_size": expected["pip_size"],
        "total_m1_bars": len(bars),
    }

    for mode in ("scalp", "swing"):
        run = golden_context[mode]
        plans: tuple[OrderPlan, ...] = run["plans"]
        reasons: dict[str, int] = run["reasons"]
        final_state: BrainState = run["final_state"]
        tf = int(golden_context["cfg"][mode]["decision_tf_min"])

        # Both Scalp (100 M5 + 12 POC) and Swing (500 M15 + 12 POC) must mature and emit >= 1 plan
        assert reasons["NOT_MATURE"] == int(golden_context["cfg"][mode]["window_bars"]) + int(
            golden_context["cfg"]["profile"]["poc_migration_bars"]
        ) - 1
        assert len(plans) >= 1
        assert all(p.score.total >= float(golden_context["cfg"]["score"]["threshold"]) for p in plans)

        actual_summary[mode] = {
            "total_decision_bars": len(bars) // tf,
            "order_plan_count": len(plans),
            "reason_counts": reasons,
            "final_last_bar_utc": (
                final_state.last_bar_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
                if final_state.last_bar_utc
                else None
            ),
            "order_plans": [_serialize_plan(p) for p in plans],
        }

    assert actual_summary == expected
    assert json.dumps(actual_summary, indent=2) + "\n" == EXPECTED_JSON_PATH.read_text(
        encoding="utf-8"
    )


def test_golden_replay_is_deterministic(golden_context: dict[str, Any]) -> None:
    """Running the full 10-day Scalp + Swing replay twice produces identical plans and final state."""
    cfg = golden_context["cfg"]
    bars = golden_context["bars"]
    expected = golden_context["expected"]

    for mode in ("scalp", "swing"):
        first = golden_context[mode]
        second = _run_golden_mode(bars, cfg, expected, mode, capture_samples=False)
        assert second["plans"] == first["plans"]
        assert second["reasons"] == first["reasons"]
        assert second["final_state"] == first["final_state"]


def test_golden_replay_zero_lookahead_rolling_slice_equivalence(
    golden_context: dict[str, Any],
) -> None:
    """Feeding the full M1 prefix up to now_utc equals the rolling lookback slice bit-for-bit."""
    cfg = golden_context["cfg"]
    bars = golden_context["bars"]
    expected = golden_context["expected"]
    spread = float(expected["spread"])
    tick_size = float(expected["tick_size"])
    pip_size = float(expected["pip_size"])
    pair = str(expected["pair"])

    for mode in ("scalp", "swing"):
        samples = golden_context[mode]["samples"]
        # Bound full-prefix sample count to keep test fast while still checking warmup,
        # post-weekend Monday, every OrderPlan bar, and Friday 19:30 UTC.
        checked = 0
        for end_idx, prev_state, rolling_decision, rolling_next_state in samples:
            if mode == "scalp" and checked >= 8 and not isinstance(rolling_decision, OrderPlan):
                continue
            full_prefix = bars[:end_idx]
            snap = Snapshot(
                pair=pair,
                mode=mode,  # type: ignore[arg-type]
                now_utc=full_prefix[-1].close_time_utc,
                m1_bars=full_prefix,
                spread=spread,
                tick_size=tick_size,
                pip_size=pip_size,
            )
            full_decision, full_next_state = evaluate(snap, prev_state, cfg)
            assert full_decision == rolling_decision
            assert full_next_state == rolling_next_state
            checked += 1
        assert checked >= 5


def test_golden_replay_weekend_discipline_and_lifecycle_flat(
    golden_context: dict[str, Any],
) -> None:
    """Zero OrderPlans fire after Friday 19:30 UTC and lifecycle fires WEEKEND_FLAT at 20:45 UTC."""
    cfg = golden_context["cfg"]
    bars = golden_context["bars"]
    expected = golden_context["expected"]
    spread = float(expected["spread"])

    for mode in ("scalp", "swing"):
        plans: tuple[OrderPlan, ...] = golden_context[mode]["plans"]
        reasons: dict[str, int] = golden_context[mode]["reasons"]
        assert reasons["WEEKEND_NO_NEW"] > 0
        assert all(not is_weekend_no_new_utc(p.bar_close_utc, cfg) for p in plans)

    for fri_flat_utc in (
        datetime(2026, 1, 9, 20, 45, tzinfo=UTC),
        datetime(2026, 1, 16, 20, 45, tzinfo=UTC),
    ):
        snap_m1s = tuple(b for b in bars if b.close_time_utc <= fri_flat_utc)[-100:]
        for mode in ("scalp", "swing"):
            open_trade = OpenTrade(
                idea_id=f"{mode}-open-1",
                pair="EUR_USD",
                mode=mode,  # type: ignore[arg-type]
                side="long",
                opened_bar_utc=fri_flat_utc - timedelta(minutes=30),
                bars_held=2,
                risk_pct=0.25,
            )
            pending_limit = PendingOrder(
                idea_id=f"{mode}-limit-1",
                pair="EUR_USD",
                mode=mode,  # type: ignore[arg-type]
                side="short",
                placed_bar_utc=fri_flat_utc - timedelta(minutes=30),
                bars_elapsed=2,
                ttl_bars=12,
                entry=1.10400,
                t1=1.10200,
                risk_pct=0.25,
            )
            snap = Snapshot(
                pair="EUR_USD",
                mode=mode,  # type: ignore[arg-type]
                now_utc=fri_flat_utc,
                m1_bars=snap_m1s,
                spread=spread,
                tick_size=TICK_SIZE,
                pip_size=PIP_SIZE,
            )
            actions = check_exits(
                (open_trade,),
                (pending_limit,),
                snap,
                BrainState(is_frozen=True, last_bar_utc=fri_flat_utc),
                cfg,
            )
            assert [(a.idea_id, a.action, a.reason) for a in actions] == [
                (f"{mode}-open-1", "close_market", "WEEKEND_FLAT"),
                (f"{mode}-limit-1", "cancel_limit", "WEEKEND_FLAT"),
            ]


def test_golden_replay_full_pipeline_risk_compatibility(
    golden_context: dict[str, Any],
) -> None:
    """Every golden Scalp and Swing OrderPlan clears core.risk.approve into a valid SizedOrderPlan."""
    cfg = golden_context["cfg"]
    expected = golden_context["expected"]
    spread = float(expected["spread"])
    account = AccountState(
        equity=10_000.0,
        utc_day_start_equity=10_000.0,
        realized_pnl_utc_today=0.0,
        floating_pnl=0.0,
    )
    spec = SymbolSpec(
        pair="EUR_USD",
        tick_size=TICK_SIZE,
        tick_value=1.0,
        pip_size=PIP_SIZE,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=100.0,
    )

    for mode in ("scalp", "swing"):
        plans: tuple[OrderPlan, ...] = golden_context[mode]["plans"]
        assert plans
        for plan in plans:
            result = approve(
                plan,
                account,
                (),
                (),
                spec,
                cfg,
                live_spread=spread,
            )
            assert isinstance(result, SizedOrderPlan)
            assert result.plan == plan
            assert result.lot_t1 == result.lot_t2 >= spec.volume_min
            assert result.total_risk_pct > 0.0
            assert result.risk_money > 0.0
