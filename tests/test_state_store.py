"""Offline tests for ``execution/state_store.py`` (Task 15)."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from core.lifecycle import check_exits
from core.risk import approve
from core.types import (
    AccountState,
    Bar,
    BrainState,
    OrderPlan,
    Profile,
    Reject,
    ScoreResult,
    SizedOrderPlan,
    Snapshot,
    SymbolSpec,
)
from execution.mt5_worker import (
    DEFAULT_MT5_MAGIC_BASE,
    ORDER_TYPE_BUY_LIMIT,
    ORDER_TYPE_SELL_LIMIT,
    BrokerPendingOrder,
    BrokerPosition,
    encode_leg_comment,
    magic_for_mode,
)
from execution.state_store import (
    SCHEMA_VERSION,
    ReconciliationReport,
    ReconciliationWarning,
    RuntimeState,
    StateStore,
    TrackedIdea,
    compute_config_hash,
    reconcile_with_broker,
    roll_utc_day_if_needed,
    to_core_open_trades,
    to_core_pending_orders,
)

BASE_UTC = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
FRIDAY_FLAT_UTC = datetime(2026, 12, 18, 20, 45, tzinfo=UTC)


def _load_repo_config() -> dict[str, Any]:
    cfg_path = Path(__file__).resolve().parent.parent / "config.yaml"
    loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def _sample_profile(poc: float = 1.1010, total_volume: float = 1200.0) -> Profile:
    return Profile(
        poc=poc,
        vah=1.1025,
        val=1.0995,
        bin_size=0.0002,
        total_volume=total_volume,
        bins=(
            (1.0995, 250.0),
            (1.1005, 350.0),
            (poc, 400.0),
            (1.1025, 200.0),
        ),
    )


def _sample_frozen_brain_state() -> BrainState:
    return BrainState(
        ref_profile=_sample_profile(poc=1.1010, total_volume=1200.0),
        is_frozen=True,
        excursion_high=1.1042,
        excursion_low=1.0991,
        inside_close_count=2,
        outside_displace_count=1,
        attempts_vah=1,
        attempts_val=0,
        poc_history=(1.1004, 1.1006, 1.1008, 1.1010),
        prev_dev_profile=_sample_profile(poc=1.1012, total_volume=1250.0),
        last_bar_utc=datetime(2026, 12, 15, 10, 5, 0, 123456, tzinfo=UTC),
    )


def _make_tracked_idea(
    idea_id: str = "EURUSD_sc_1765793100",
    *,
    pair: str = "EUR_USD",
    mode: str = "scalp",
    setup: str = "acceptance",
    side: str = "long",
    edge: str = "vah",
    order_type: str = "limit",
    entry: float = 1.1026,
    stop: float = 1.1006,
    t1: float = 1.1056,
    t2: float = 1.1086,
    lot_t1: float = 0.05,
    lot_t2: float = 0.05,
    opened_bar_close_utc: datetime = BASE_UTC,
    bars_held: int = 0,
    bars_elapsed: int = 0,
    limit_ttl_bars: int | None = 12,
    t1_ticket: int | None = 1001,
    t2_ticket: int | None = 1002,
    status: str = "PENDING_LIMIT",
    risk_pct: float = 0.25,
) -> TrackedIdea:
    return TrackedIdea(
        idea_id=idea_id,
        pair=pair,
        mode=mode,  # type: ignore[arg-type]
        setup=setup,  # type: ignore[arg-type]
        side=side,  # type: ignore[arg-type]
        edge=edge,  # type: ignore[arg-type]
        order_type=order_type,  # type: ignore[arg-type]
        entry=entry,
        stop=stop,
        t1=t1,
        t2=t2,
        lot_t1=lot_t1,
        lot_t2=lot_t2,
        opened_bar_close_utc=opened_bar_close_utc,
        bars_held=bars_held,
        bars_elapsed=bars_elapsed,
        limit_ttl_bars=limit_ttl_bars,
        t1_ticket=t1_ticket,
        t2_ticket=t2_ticket,
        status=status,  # type: ignore[arg-type]
        risk_pct=risk_pct,
    )


def _broker_position(
    ticket: int,
    idea_id: str,
    leg: str,
    *,
    pair: str | None = "EUR_USD",
    symbol: str = "EURUSD",
    side: str = "long",
    volume: float = 0.05,
    open_price: float = 1.1026,
    sl: float = 1.1006,
    tp: float = 1.1056,
    mode: str | None = "scalp",
    magic: int | None = None,
    comment: str | None = None,
    time_utc: datetime | None = BASE_UTC,
) -> BrokerPosition:
    eff_magic = (
        magic
        if magic is not None
        else magic_for_mode("scalp" if mode is None else mode, DEFAULT_MT5_MAGIC_BASE)  # type: ignore[arg-type]
    )
    eff_comment = encode_leg_comment(idea_id, leg) if comment is None else comment  # type: ignore[arg-type]
    return BrokerPosition(
        ticket=ticket,
        symbol=symbol,
        pair=pair,
        side=side,  # type: ignore[arg-type]
        volume=volume,
        open_price=open_price,
        sl=sl,
        tp=tp,
        profit=0.0,
        swap=0.0,
        magic=eff_magic,
        mode=mode,  # type: ignore[arg-type]
        comment=eff_comment,
        idea_id=idea_id if comment is None else None,
        leg=leg if comment is None else None,  # type: ignore[arg-type]
        time_utc=time_utc,
    )


def _broker_order(
    ticket: int,
    idea_id: str,
    leg: str,
    *,
    pair: str = "EUR_USD",
    symbol: str = "EURUSD",
    side: str = "long",
    volume: float = 0.05,
    price: float = 1.1026,
    sl: float = 1.1006,
    tp: float = 1.1056,
    mode: str | None = "scalp",
    magic: int | None = None,
    comment: str | None = None,
    time_utc: datetime | None = BASE_UTC,
) -> BrokerPendingOrder:
    eff_magic = (
        magic
        if magic is not None
        else magic_for_mode("scalp" if mode is None else mode, DEFAULT_MT5_MAGIC_BASE)  # type: ignore[arg-type]
    )
    eff_comment = encode_leg_comment(idea_id, leg) if comment is None else comment  # type: ignore[arg-type]
    return BrokerPendingOrder(
        ticket=ticket,
        symbol=symbol,
        pair=pair,
        side=side,  # type: ignore[arg-type]
        order_type=ORDER_TYPE_BUY_LIMIT if side == "long" else ORDER_TYPE_SELL_LIMIT,
        volume=volume,
        price=price,
        sl=sl,
        tp=tp,
        magic=eff_magic,
        mode=mode,  # type: ignore[arg-type]
        comment=eff_comment,
        idea_id=idea_id if comment is None else None,
        leg=leg if comment is None else None,  # type: ignore[arg-type]
        time_utc=time_utc,
    )


# ---------------------------------------------------------------------------
# 1. Round-trip persistence & config hash tests
# ---------------------------------------------------------------------------


def test_runtime_state_full_round_trip_preserves_all_fields_and_utc_fidelity(
    tmp_path: Path,
) -> None:
    """Save and load RuntimeState preserving BrainState profiles, bins, UTC timestamps, and TrackedIdeas."""
    cfg = _load_repo_config()
    cfg_hash = compute_config_hash(cfg)
    frozen_brain = _sample_frozen_brain_state()
    initial_brain = BrainState.initial()

    idea_pending = _make_tracked_idea(
        "EURUSD_sc_1765793100",
        status="PENDING_LIMIT",
        bars_held=0,
        bars_elapsed=4,
        limit_ttl_bars=12,
        t1_ticket=2001,
        t2_ticket=2002,
        risk_pct=0.21,
    )
    idea_open = _make_tracked_idea(
        "EURUSD_sw_1765792800",
        mode="swing",
        setup="rejection",
        side="short",
        edge="vah",
        order_type="market",
        entry=1.1040,
        stop=1.1065,
        t1=1.10025,
        t2=1.0985,
        lot_t1=0.10,
        lot_t2=0.10,
        opened_bar_close_utc=datetime(2026, 12, 15, 9, 45, 0, 654321, tzinfo=UTC),
        bars_held=17,
        bars_elapsed=0,
        limit_ttl_bars=None,
        t1_ticket=None,
        t2_ticket=3002,
        status="OPEN",
        risk_pct=0.45,
    )

    original = RuntimeState(
        schema_version=SCHEMA_VERSION,
        config_hash=cfg_hash,
        utc_day="2026-12-15",
        utc_day_start_equity=10_250.75,
        last_evaluated_bar_close_utc={
            "EUR_USD:scalp": "2026-12-15T10:05:00+00:00",
            "EUR_USD:swing": "2026-12-15T10:00:00+00:00",
        },
        brain_states={
            "EUR_USD:scalp": frozen_brain,
            "EUR_USD:swing": initial_brain,
        },
        tracked_ideas={
            idea_pending.idea_id: idea_pending,
            idea_open.idea_id: idea_open,
        },
    )

    state_path = tmp_path / "runtime" / "state.json"
    store = StateStore(state_path)
    store.save(original)

    assert state_path.is_file()
    assert not state_path.with_name("state.json.tmp").exists()

    restored = store.load(expected_config_hash=cfg_hash)

    assert restored.schema_version == 1
    assert restored.config_hash == cfg_hash
    assert restored.utc_day == "2026-12-15"
    assert restored.utc_day_start_equity == pytest.approx(10_250.75)
    assert restored.last_evaluated_bar_close_utc == original.last_evaluated_bar_close_utc

    restored_scalp = restored.brain_states["EUR_USD:scalp"]
    assert restored_scalp == frozen_brain
    assert restored_scalp.last_bar_utc is not None
    assert restored_scalp.last_bar_utc.tzinfo == UTC
    assert restored_scalp.last_bar_utc == frozen_brain.last_bar_utc
    assert restored_scalp.ref_profile is not None
    assert restored_scalp.ref_profile.bins == frozen_brain.ref_profile.bins
    assert restored_scalp.prev_dev_profile == frozen_brain.prev_dev_profile
    assert restored.brain_states["EUR_USD:swing"] == initial_brain

    assert restored.tracked_ideas == original.tracked_ideas
    restored_open = restored.tracked_ideas[idea_open.idea_id]
    assert restored_open.opened_bar_close_utc == idea_open.opened_bar_close_utc
    assert restored_open.opened_bar_close_utc.tzinfo == UTC
    assert restored_open.limit_ttl_bars is None
    assert restored_open.t1_ticket is None
    assert restored_open.t2_ticket == 3002


def test_compute_config_hash_is_order_independent_and_detects_changes() -> None:
    """Canonical config hashing ignores dict key ordering and detects parameter edits."""
    cfg_a = {"risk": {"scalp_pct": 0.25, "swing_pct": 0.50}, "pairs": ["EUR_USD"]}
    cfg_b = {"pairs": ["EUR_USD"], "risk": {"swing_pct": 0.50, "scalp_pct": 0.25}}
    cfg_changed = {"pairs": ["EUR_USD"], "risk": {"swing_pct": 0.50, "scalp_pct": 0.30}}

    hash_a = compute_config_hash(cfg_a)
    assert len(hash_a) == 64
    assert hash_a == compute_config_hash(cfg_b)
    assert hash_a != compute_config_hash(cfg_changed)


# ---------------------------------------------------------------------------
# 2. Atomic write Windows PermissionError retry & .tmp cleanup
# ---------------------------------------------------------------------------


def test_atomic_save_retries_permission_error_up_to_five_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """os.replace PermissionError retries up to 5 attempts and succeeds on the 5th."""
    state_path = tmp_path / "state.json"
    sleeps: list[float] = []
    store = StateStore(state_path, sleep_fn=sleeps.append)

    import os as real_os

    attempts = 0
    real_replace = real_os.replace

    def flaky_replace(src: Any, dst: Any) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 5:
            raise PermissionError(f"locked attempt {attempts}")
        real_replace(src, dst)

    fsync_calls: list[int] = []
    real_fsync = real_os.fsync

    def spy_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr("execution.state_store.os.replace", flaky_replace)
    monkeypatch.setattr("execution.state_store.os.fsync", spy_fsync)

    state = RuntimeState(utc_day="2026-12-15", utc_day_start_equity=10_000.0)
    store.save(state)

    assert attempts == 5
    assert len(sleeps) == 4
    assert len(fsync_calls) == 1
    assert state_path.is_file()
    assert not state_path.with_name("state.json.tmp").exists()
    assert store.load().utc_day_start_equity == pytest.approx(10_000.0)


def test_atomic_save_cleans_tmp_and_preserves_previous_file_when_retries_exhausted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After 5 PermissionErrors, save raises, deletes .tmp, and leaves original file intact."""
    state_path = tmp_path / "state.json"
    sleeps: list[float] = []
    store = StateStore(state_path, sleep_fn=sleeps.append)

    initial_state = RuntimeState(utc_day="2026-12-15", utc_day_start_equity=10_000.0)
    store.save(initial_state)

    attempts = 0

    def always_locked(src: Any, dst: Any) -> None:
        nonlocal attempts
        attempts += 1
        raise PermissionError("file held by scanner reader")

    monkeypatch.setattr("execution.state_store.os.replace", always_locked)

    new_state = RuntimeState(utc_day="2026-12-16", utc_day_start_equity=9_500.0)
    with pytest.raises(PermissionError):
        store.save(new_state)

    assert attempts == 5
    assert len(sleeps) == 4
    assert not state_path.with_name("state.json.tmp").exists()

    # Original file remains readable and untouched
    recovered = StateStore(state_path).load()
    assert recovered.utc_day == "2026-12-15"
    assert recovered.utc_day_start_equity == pytest.approx(10_000.0)


# ---------------------------------------------------------------------------
# 3. Corrupt JSON / invalid schema quarantine & recovery
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_content",
    [
        "",
        '{"schema_version": 1, "utc_day":',  # truncated JSON
        "[]",  # non-object JSON
        json.dumps({"schema_version": 99, "config_hash": "x"}),  # unsupported version
        json.dumps(
            {
                "schema_version": 1,
                "config_hash": "abc",
                "utc_day": "2026-12-15",
                "utc_day_start_equity": 10000.0,
                "last_evaluated_bar_close_utc": {},
                "brain_states": {
                    "EUR_USD:scalp": {
                        "ref_profile": None,
                        "is_frozen": True,  # invalid: frozen without ref_profile
                        "excursion_high": None,
                        "excursion_low": None,
                        "inside_close_count": 0,
                        "outside_displace_count": 0,
                        "attempts_vah": 0,
                        "attempts_val": 0,
                        "poc_history": [],
                        "prev_dev_profile": None,
                        "last_bar_utc": None,
                    }
                },
                "tracked_ideas": {},
            }
        ),
        json.dumps(
            {
                "schema_version": 1,
                "config_hash": "abc",
                "utc_day": "2026-12-15",
                "utc_day_start_equity": 10000.0,
                "last_evaluated_bar_close_utc": {
                    "EUR_USD:scalp": "2026-12-15T10:05:00",  # naive timestamp rejected
                },
                "brain_states": {},
                "tracked_ideas": {},
            }
        ),
    ],
)
def test_corrupt_or_invalid_state_quarantines_and_returns_clean_state(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    bad_content: str,
) -> None:
    """Truncated, non-JSON, or schema-invalid files are renamed to .corrupt.<epoch> and reset."""
    state_path = tmp_path / "state.json"
    state_path.write_text(bad_content, encoding="utf-8")

    fixed_epoch = 1_765_800_123.0
    store = StateStore(state_path, clock_fn=lambda: fixed_epoch)

    with caplog.at_level(logging.WARNING):
        loaded = store.load(expected_config_hash="cfg_sha_123")

    quarantined = tmp_path / f"state.json.corrupt.{int(fixed_epoch)}"
    assert not state_path.exists()
    assert quarantined.is_file()
    assert quarantined.read_text(encoding="utf-8") == bad_content

    assert loaded.schema_version == 1
    assert loaded.config_hash == "cfg_sha_123"
    assert loaded.utc_day == ""
    assert loaded.utc_day_start_equity == 0.0
    assert loaded.brain_states == {}
    assert loaded.tracked_ideas == {}
    assert any("corrupt" in rec.message.lower() for rec in caplog.records)


def test_missing_state_file_returns_clean_initial_state(tmp_path: Path) -> None:
    """Cold boot with no state file returns an empty RuntimeState without warnings."""
    store = StateStore(tmp_path / "missing.json")
    loaded = store.load(expected_config_hash="hash_0")
    assert loaded.schema_version == 1
    assert loaded.config_hash == "hash_0"
    assert loaded.tracked_ideas == {}
    assert loaded.brain_states == {}


def test_config_hash_mismatch_logs_warning_and_preserves_state(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Changing config.yaml logs a config-change warning on boot without wiping open ideas."""
    state_path = tmp_path / "state.json"
    store = StateStore(state_path)
    idea = _make_tracked_idea("EURUSD_sc_1", status="OPEN", t1_ticket=11, t2_ticket=12)
    store.save(
        RuntimeState(
            config_hash="old_hash",
            utc_day="2026-12-15",
            utc_day_start_equity=9900.0,
            tracked_ideas={idea.idea_id: idea},
        )
    )

    with caplog.at_level(logging.WARNING):
        loaded = store.load(expected_config_hash="new_hash")

    assert loaded.config_hash == "old_hash"
    assert idea.idea_id in loaded.tracked_ideas
    assert loaded.utc_day_start_equity == pytest.approx(9900.0)
    assert any("config" in rec.message.lower() for rec in caplog.records)


# ---------------------------------------------------------------------------
# 4. All 6 broker reconciliation cases + magic/comment isolation
# ---------------------------------------------------------------------------


def test_reconcile_case_1_pending_limit_filled_while_offline() -> None:
    """PENDING_LIMIT absent from pending orders and present as open positions promotes to OPEN."""
    idea = _make_tracked_idea(
        "EURUSD_sc_101",
        status="PENDING_LIMIT",
        bars_held=0,
        bars_elapsed=3,
        t1_ticket=501,
        t2_ticket=502,
        risk_pct=0.25,
    )
    state = RuntimeState(tracked_ideas={idea.idea_id: idea})
    pos_t1 = _broker_position(601, idea.idea_id, "T1", open_price=1.1026, sl=1.1006, tp=1.1056)
    pos_t2 = _broker_position(602, idea.idea_id, "T2", open_price=1.1026, sl=1.1006, tp=1.1086)

    reconciled, report = reconcile_with_broker(state, [pos_t1, pos_t2], [], BASE_UTC)

    assert isinstance(report, ReconciliationReport)
    assert report.limits_filled == 1
    assert report.warnings == ()

    updated = reconciled.tracked_ideas[idea.idea_id]
    assert updated.status == "OPEN"
    assert updated.bars_held == 0
    assert updated.t1_ticket == 601
    assert updated.t2_ticket == 602
    assert updated.risk_pct == pytest.approx(0.25)
    # Input state not mutated
    assert state.tracked_ideas[idea.idea_id].status == "PENDING_LIMIT"


def test_reconcile_case_2_pending_limit_gone_external() -> None:
    """PENDING_LIMIT absent from both pending orders and open positions is removed and recorded."""
    idea = _make_tracked_idea("EURUSD_sc_102", status="PENDING_LIMIT", t1_ticket=511, t2_ticket=512)
    state = RuntimeState(tracked_ideas={idea.idea_id: idea})

    reconciled, report = reconcile_with_broker(state, [], [], BASE_UTC)

    assert idea.idea_id not in reconciled.tracked_ideas
    assert report.limits_gone_external == 1
    assert any(ev.event == "LIMIT_GONE_EXTERNAL" and ev.idea_id == idea.idea_id for ev in report.events)


def test_reconcile_case_3_t1_closed_offline_preserves_t2_and_bars_held() -> None:
    """OPEN trade with T1 closed offline clears t1_ticket, keeps status=OPEN and bars_held."""
    idea = _make_tracked_idea(
        "EURUSD_sw_103",
        mode="swing",
        setup="rejection",
        order_type="market",
        limit_ttl_bars=None,
        bars_held=42,
        t1_ticket=701,
        t2_ticket=702,
        lot_t1=0.10,
        lot_t2=0.10,
        status="OPEN",
        risk_pct=0.50,
    )
    state = RuntimeState(tracked_ideas={idea.idea_id: idea})
    pos_t2 = _broker_position(
        702,
        idea.idea_id,
        "T2",
        mode="swing",
        volume=0.10,
        open_price=1.1026,
        sl=1.1006,
        tp=1.1086,
    )

    reconciled, report = reconcile_with_broker(state, [pos_t2], [], BASE_UTC)

    assert report.t1_closed_offline == 1
    assert report.warnings == ()

    updated = reconciled.tracked_ideas[idea.idea_id]
    assert updated.status == "OPEN"
    assert updated.t1_ticket is None
    assert updated.t2_ticket == 702
    assert updated.bars_held == 42
    assert updated.risk_pct == pytest.approx(0.25)

    # Re-running reconciliation stays idempotent (risk_pct not halved again)
    reconciled_2, report_2 = reconcile_with_broker(reconciled, [pos_t2], [], BASE_UTC)
    assert report_2.t1_closed_offline == 0
    assert report_2.unchanged_open == 1
    assert reconciled_2.tracked_ideas[idea.idea_id].risk_pct == pytest.approx(0.25)


def test_reconcile_case_4_all_legs_closed_offline() -> None:
    """OPEN and PARTIAL_FILL ideas with no broker legs are removed with CLOSED_EXTERNAL."""
    idea_open = _make_tracked_idea(
        "EURUSD_sc_104", status="OPEN", order_type="market", limit_ttl_bars=None, t1_ticket=801, t2_ticket=802
    )
    idea_partial = _make_tracked_idea(
        "EURUSD_sw_105",
        mode="swing",
        status="PARTIAL_FILL",
        order_type="market",
        limit_ttl_bars=None,
        t1_ticket=803,
        t2_ticket=None,
    )
    state = RuntimeState(
        tracked_ideas={idea_open.idea_id: idea_open, idea_partial.idea_id: idea_partial}
    )

    reconciled, report = reconcile_with_broker(state, [], [], BASE_UTC)

    assert reconciled.tracked_ideas == {}
    assert report.closed_external == 2
    closed_ids = {ev.idea_id for ev in report.events if ev.event == "CLOSED_EXTERNAL"}
    assert closed_ids == {idea_open.idea_id, idea_partial.idea_id}


def test_reconcile_case_5_adopts_orphan_open_position_and_orphan_pending_order() -> None:
    """Orphan V7 open positions and pending orders missing from state are adopted conservatively."""
    state = RuntimeState()

    orphan_open_id = "EURUSD_sw_1765790000"
    pos_t1 = _broker_position(
        901,
        orphan_open_id,
        "T1",
        mode="swing",
        side="short",
        volume=0.08,
        open_price=1.1050,
        sl=1.1070,
        tp=1.1020,
        time_utc=BASE_UTC - timedelta(minutes=30),
    )
    pos_t2 = _broker_position(
        902,
        orphan_open_id,
        "T2",
        mode="swing",
        side="short",
        volume=0.08,
        open_price=1.1050,
        sl=1.1070,
        tp=1.0990,
        time_utc=BASE_UTC - timedelta(minutes=30),
    )

    orphan_lim_id = "GBPUSD_custom_99"
    ord_t1 = _broker_order(
        911,
        orphan_lim_id,
        "T1",
        pair="GBP_USD",
        symbol="GBPUSD",
        side="long",
        volume=0.04,
        price=1.2700,
        sl=1.2680,
        tp=1.2730,
        mode=None,
        magic=DEFAULT_MT5_MAGIC_BASE,
        time_utc=None,
    )
    ord_t2 = _broker_order(
        912,
        orphan_lim_id,
        "T2",
        pair="GBP_USD",
        symbol="GBPUSD",
        side="long",
        volume=0.04,
        price=1.2700,
        sl=1.2680,
        tp=1.2760,
        mode=None,
        magic=DEFAULT_MT5_MAGIC_BASE,
        time_utc=None,
    )

    reconciled, report = reconcile_with_broker(
        state,
        [pos_t1, pos_t2],
        [ord_t1, ord_t2],
        BASE_UTC,
        default_mode="scalp",
    )

    assert report.adopted_orphans == 2
    orphan_warn_ids = {w.idea_id for w in report.warnings if w.code == "ADOPTED_ORPHAN"}
    assert orphan_warn_ids == {orphan_open_id, orphan_lim_id}
    assert not any(w.code == "SINGLE_LEG_ACTIVE" for w in report.warnings)

    adopted_open = reconciled.tracked_ideas[orphan_open_id]
    assert adopted_open.pair == "EUR_USD"
    assert adopted_open.mode == "swing"
    assert adopted_open.side == "short"
    assert adopted_open.status == "OPEN"
    assert adopted_open.bars_held == 0
    assert adopted_open.bars_elapsed == 0
    assert adopted_open.entry == pytest.approx(1.1050)
    assert adopted_open.stop == pytest.approx(1.1070)
    assert adopted_open.t1 == pytest.approx(1.1020)
    assert adopted_open.t2 == pytest.approx(1.0990)
    assert adopted_open.lot_t1 == pytest.approx(0.08)
    assert adopted_open.lot_t2 == pytest.approx(0.08)
    assert adopted_open.t1_ticket == 901
    assert adopted_open.t2_ticket == 902
    assert adopted_open.risk_pct > 0.0

    adopted_lim = reconciled.tracked_ideas[orphan_lim_id]
    assert adopted_lim.pair == "GBP_USD"
    assert adopted_lim.mode == "scalp"  # fell back to default_mode
    assert adopted_lim.side == "long"
    assert adopted_lim.order_type == "limit"
    assert adopted_lim.status == "PENDING_LIMIT"
    assert adopted_lim.bars_held == 0
    assert adopted_lim.bars_elapsed == 0
    assert adopted_lim.opened_bar_close_utc == BASE_UTC
    assert adopted_lim.limit_ttl_bars == 12
    assert adopted_lim.t1_ticket == 911
    assert adopted_lim.t2_ticket == 912


def test_reconcile_case_6_partial_fill_and_single_leg_orphan_emit_single_leg_active() -> None:
    """Persisted PARTIAL_FILL and single-leg orphans preserve/adopt live leg with SINGLE_LEG_ACTIVE."""
    partial_idea = _make_tracked_idea(
        "EURUSD_sc_201",
        status="PARTIAL_FILL",
        order_type="market",
        limit_ttl_bars=None,
        bars_held=5,
        t1_ticket=1101,
        t2_ticket=None,
        lot_t1=0.05,
        lot_t2=0.0,
        risk_pct=0.125,
    )
    state = RuntimeState(tracked_ideas={partial_idea.idea_id: partial_idea})

    pos_partial = _broker_position(1101, partial_idea.idea_id, "T1", mode="scalp")
    orphan_single_id = "EURUSD_sc_202"
    pos_orphan_single = _broker_position(1102, orphan_single_id, "T1", mode="scalp")

    reconciled, report = reconcile_with_broker(
        state, [pos_partial, pos_orphan_single], [], BASE_UTC
    )

    assert partial_idea.idea_id in reconciled.tracked_ideas
    assert reconciled.tracked_ideas[partial_idea.idea_id].status == "PARTIAL_FILL"
    assert reconciled.tracked_ideas[partial_idea.idea_id].bars_held == 5
    assert orphan_single_id in reconciled.tracked_ideas
    assert reconciled.tracked_ideas[orphan_single_id].t1_ticket == 1102
    assert reconciled.tracked_ideas[orphan_single_id].t2_ticket is None

    single_leg_ids = {
        w.idea_id for w in report.warnings if w.code == "SINGLE_LEG_ACTIVE"
    }
    assert single_leg_ids == {partial_idea.idea_id, orphan_single_id}
    assert any(
        w.code == "ADOPTED_ORPHAN" and w.idea_id == orphan_single_id
        for w in report.warnings
    )


def test_reconcile_ignores_foreign_magic_and_warns_on_unrecognized_adam_comment() -> None:
    """Unrelated magic numbers are ignored; ADAM magic with bad comment emits ReconciliationWarning."""
    foreign_pos = _broker_position(
        1,
        "FOREIGN",
        "T1",
        magic=999999,
        mode=None,
        comment="V7:FAKE_ID:T1",
    )
    manual_ord = _broker_order(
        2,
        "MANUAL",
        "T1",
        magic=0,
        mode=None,
        comment="manual limit",
    )
    bad_adam_pos = _broker_position(
        3,
        "BAD",
        "T1",
        magic=magic_for_mode("scalp", DEFAULT_MT5_MAGIC_BASE),
        mode="scalp",
        comment="corrupted_comment_without_v7_prefix",
    )
    bad_adam_ord = _broker_order(
        4,
        "BAD2",
        "T1",
        magic=magic_for_mode("swing", DEFAULT_MT5_MAGIC_BASE),
        mode="swing",
        comment="V7:missing_leg",
    )

    reconciled, report = reconcile_with_broker(
        RuntimeState(),
        [foreign_pos, bad_adam_pos],
        [manual_ord, bad_adam_ord],
        BASE_UTC,
    )

    assert reconciled.tracked_ideas == {}
    assert report.adopted_orphans == 0
    assert report.unrecognized_comments == 2
    bad_tickets = {
        w.ticket for w in report.warnings if isinstance(w, ReconciliationWarning) and w.code == "UNRECOGNIZED_COMMENT"
    }
    assert bad_tickets == {3, 4}


# ---------------------------------------------------------------------------
# 5. UTC Day Anchor Helper
# ---------------------------------------------------------------------------


def test_roll_utc_day_if_needed_preserves_intraday_anchor_and_rolls_at_midnight() -> None:
    """UTC day anchor persists through mid-day equity drops and rolls at 00:00 UTC."""
    state = RuntimeState(utc_day="2026-12-15", utc_day_start_equity=10_000.0)

    # Same UTC day after a mid-day equity drop -> must NOT reset to 9,850
    midday = datetime(2026, 12, 15, 23, 59, tzinfo=UTC)
    same_day = roll_utc_day_if_needed(state, 9_850.0, midday)
    assert same_day.utc_day == "2026-12-15"
    assert same_day.utc_day_start_equity == pytest.approx(10_000.0)

    # Exact 00:00 UTC rollover -> updates day and anchors equity
    midnight = datetime(2026, 12, 16, 0, 0, tzinfo=UTC)
    rolled = roll_utc_day_if_needed(same_day, 9_850.0, midnight)
    assert rolled.utc_day == "2026-12-16"
    assert rolled.utc_day_start_equity == pytest.approx(9_850.0)

    # Naive datetime rejected
    with pytest.raises(ValueError, match="UTC"):
        roll_utc_day_if_needed(rolled, 9_850.0, datetime(2026, 12, 16, 1, 0))


# ---------------------------------------------------------------------------
# 6. Converters feeding directly into core.lifecycle and core.risk
# ---------------------------------------------------------------------------


def test_converters_feed_directly_into_core_lifecycle_and_core_risk() -> None:
    """Reconciled OpenTrades and PendingOrders work directly with check_exits and approve."""
    cfg = _load_repo_config()

    # Create persisted state with:
    # 1) scalp open trade that already held 48 bars -> should trigger MAX_HOLD
    # 2) pending limit order whose TTL expired (12 bars) -> should trigger LIMIT_TTL_EXPIRED
    # Plus an adopted swing orphan from broker -> pushes EUR currency count to 2 for CURRENCY_CAP
    open_scalp = _make_tracked_idea(
        "EURUSD_sc_maxhold",
        mode="scalp",
        setup="rejection",
        order_type="market",
        limit_ttl_bars=None,
        bars_held=48,
        t1_ticket=101,
        t2_ticket=102,
        status="OPEN",
        risk_pct=0.25,
    )
    pending_scalp = _make_tracked_idea(
        "EURUSD_sc_ttl",
        mode="scalp",
        setup="acceptance",
        order_type="limit",
        bars_elapsed=12,
        limit_ttl_bars=12,
        t1_ticket=201,
        t2_ticket=202,
        status="PENDING_LIMIT",
        risk_pct=0.25,
    )
    state = RuntimeState(
        utc_day="2026-12-15",
        utc_day_start_equity=10_000.0,
        tracked_ideas={
            open_scalp.idea_id: open_scalp,
            pending_scalp.idea_id: pending_scalp,
        },
    )

    reconciled, _ = reconcile_with_broker(
        state,
        [
            _broker_position(101, open_scalp.idea_id, "T1", mode="scalp"),
            _broker_position(102, open_scalp.idea_id, "T2", mode="scalp"),
            _broker_position(301, "EURUSD_sw_orphan", "T1", mode="swing"),
            _broker_position(302, "EURUSD_sw_orphan", "T2", mode="swing"),
        ],
        [
            _broker_order(201, pending_scalp.idea_id, "T1", mode="scalp"),
            _broker_order(202, pending_scalp.idea_id, "T2", mode="scalp"),
        ],
        BASE_UTC,
    )

    open_trades = to_core_open_trades(reconciled)
    pending_orders = to_core_pending_orders(reconciled)
    assert len(open_trades) == 2
    assert len(pending_orders) == 1

    # Feed into core.lifecycle.check_exits (Tuesday normal hours)
    m1_bar = Bar(
        open_time_utc=BASE_UTC - timedelta(minutes=5),
        close_time_utc=BASE_UTC - timedelta(minutes=4),
        open=1.1020,
        high=1.1025,
        low=1.1015,
        close=1.1022,
        volume=100,
    )
    snap = Snapshot(
        pair="EUR_USD",
        mode="scalp",
        now_utc=BASE_UTC,
        m1_bars=(m1_bar,),
        spread=0.00010,
        tick_size=0.00001,
        pip_size=0.0001,
    )
    actions = check_exits(
        open_trades,
        pending_orders,
        snap,
        BrainState(is_frozen=True, last_bar_utc=BASE_UTC - timedelta(minutes=5)),
        cfg,
    )
    action_map = {a.idea_id: (a.action, a.reason) for a in actions}
    assert action_map["EURUSD_sc_maxhold"] == ("close_market", "MAX_HOLD")
    assert action_map["EURUSD_sc_ttl"] == ("cancel_limit", "LIMIT_TTL_EXPIRED")

    # Weekend flat check picks up the adopted swing orphan too
    swing_snap = Snapshot(
        pair="EUR_USD",
        mode="swing",
        now_utc=FRIDAY_FLAT_UTC,
        m1_bars=(),
        spread=0.00010,
        tick_size=0.00001,
        pip_size=0.0001,
    )
    weekend_actions = check_exits(
        open_trades,
        pending_orders,
        swing_snap,
        BrainState(is_frozen=True, last_bar_utc=FRIDAY_FLAT_UTC - timedelta(minutes=15)),
        cfg,
    )
    assert any(
        a.idea_id == "EURUSD_sw_orphan" and a.action == "close_market" and a.reason == "WEEKEND_FLAT"
        for a in weekend_actions
    )

    # Feed into core.risk.approve -> 3 EUR_USD items already open/pending exceeds max_per_currency=2
    plan = OrderPlan(
        pair="EUR_USD",
        mode="scalp",
        setup="rejection",
        side="long",
        edge="val",
        order_type="market",
        bar_close_utc=BASE_UTC,
        entry=1.1010,
        stop=1.0990,
        t1=1.1040,
        t2=1.1070,
        r_distance=0.0020,
        score=ScoreResult(
            total=85.0,
            factors=(("value", 1.0),),
            weighted_points=(("value", 30.0),),
            raw_metrics=(("spread_r_ratio", 0.05),),
        ),
    )
    account = AccountState(
        equity=10_000.0,
        utc_day_start_equity=10_000.0,
        realized_pnl_utc_today=0.0,
        floating_pnl=0.0,
    )
    spec = SymbolSpec(
        pair="EUR_USD",
        tick_size=0.00001,
        tick_value=1.0,
        pip_size=0.0001,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=100.0,
    )
    risk_res = approve(
        plan,
        account,
        open_trades,
        pending_orders,
        spec,
        cfg,
        live_spread=0.00010,
    )
    assert isinstance(risk_res, Reject)
    assert risk_res.reason == "CURRENCY_CAP"

    # With only 1 open trade (e.g. after close/cancel), risk.approve returns SizedOrderPlan
    single_open = (open_trades[0],)
    sized_res = approve(
        plan,
        account,
        single_open,
        (),
        spec,
        cfg,
        live_spread=0.00010,
    )
    assert isinstance(sized_res, SizedOrderPlan)


def test_atomic_save_cleans_tmp_on_fsync_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mid-write fsync failure cleans up .tmp and preserves prior persisted state."""
    state_path = tmp_path / "state.json"
    store = StateStore(state_path)
    store.save(RuntimeState(utc_day="2026-12-15", utc_day_start_equity=10_000.0))

    def broken_fsync(fd: int) -> None:
        raise OSError("disk I/O failure")

    monkeypatch.setattr("execution.state_store.os.fsync", broken_fsync)

    with pytest.raises(OSError, match="disk I/O failure"):
        store.save(RuntimeState(utc_day="2026-12-16", utc_day_start_equity=9_000.0))

    assert not state_path.with_name("state.json.tmp").exists()
    monkeypatch.undo()
    assert store.load().utc_day == "2026-12-15"


def test_corrupt_nan_constant_and_collision_suffix_quarantine(tmp_path: Path) -> None:
    """Non-standard JSON NaN constant is quarantined, and same-epoch quarantines never collide."""
    state_path = tmp_path / "state.json"
    fixed_epoch = 1_765_800_500.0
    store = StateStore(state_path, clock_fn=lambda: fixed_epoch)

    state_path.write_text('{"schema_version": 1, "utc_day_start_equity": NaN}', encoding="utf-8")
    store.load()
    state_path.write_text('{"bad": true}', encoding="utf-8")
    store.load()

    first_quarantine = tmp_path / f"state.json.corrupt.{int(fixed_epoch)}"
    second_quarantine = tmp_path / f"state.json.corrupt.{int(fixed_epoch)}.1"
    assert first_quarantine.is_file()
    assert second_quarantine.is_file()
    assert "NaN" in first_quarantine.read_text(encoding="utf-8")
    assert second_quarantine.read_text(encoding="utf-8") == '{"bad": true}'


def test_reconcile_ticket_fallback_preserves_state_and_brief_magics() -> None:
    """Broker comment overwrite on a known ticket preserves live trade, state fields, and BRIEF magics."""
    cfg = _load_repo_config()
    brain = _sample_frozen_brain_state()
    tracked = _make_tracked_idea(
        "EURUSD_sw_555",
        mode="swing",
        setup="rejection",
        order_type="market",
        limit_ttl_bars=None,
        bars_held=10,
        t1_ticket=4001,
        t2_ticket=4002,
        status="OPEN",
        risk_pct=0.50,
    )
    state = RuntimeState(
        config_hash="cfg_abc",
        utc_day="2026-12-15",
        utc_day_start_equity=10_500.0,
        last_evaluated_bar_close_utc={"EUR_USD:swing": "2026-12-15T10:00:00+00:00"},
        brain_states={"EUR_USD:swing": brain},
        tracked_ideas={tracked.idea_id: tracked},
    )

    # Known ticket 4001 had its comment overwritten by broker; 4002 closed; plus BRIEF-magic orphan 7301
    pos_overwritten = _broker_position(
        4001,
        tracked.idea_id,
        "T1",
        mode="swing",
        magic=7301,
        comment="[sl 1.1000]",
    )
    pos_brief_orphan = _broker_position(
        4099,
        "GBPUSD_sw_600",
        "T1",
        pair=None,  # test symbol-to-pair inference
        symbol="GBPUSDm",
        mode=None,
        magic=7301,
    )

    reconciled, report = reconcile_with_broker(
        state,
        [pos_overwritten, pos_brief_orphan],
        [],
        BASE_UTC,
        config=cfg,
    )

    # Metadata & brain state preserved identically
    assert reconciled.config_hash == "cfg_abc"
    assert reconciled.utc_day == "2026-12-15"
    assert reconciled.utc_day_start_equity == pytest.approx(10_500.0)
    assert reconciled.last_evaluated_bar_close_utc == state.last_evaluated_bar_close_utc
    assert reconciled.brain_states == state.brain_states

    # Known ticket 4001 survived comment overwrite with SINGLE_LEG_ACTIVE (missing T2) + UNRECOGNIZED_COMMENT
    assert reconciled.tracked_ideas[tracked.idea_id].t1_ticket == 4001
    assert reconciled.tracked_ideas[tracked.idea_id].t2_ticket is None
    assert reconciled.tracked_ideas[tracked.idea_id].bars_held == 10
    assert report.unrecognized_comments == 1
    assert report.adopted_orphans == 1

    orphan = reconciled.tracked_ideas["GBPUSD_sw_600"]
    assert orphan.pair == "GBP_USD"
    assert orphan.mode == "swing"
    assert orphan.risk_pct == pytest.approx(0.25)  # half of swing_pct=0.50 for 1 leg


def test_tracked_idea_breakeven_flag_persistence_and_backward_compatibility(
    tmp_path: Path,
) -> None:
    """t2_breakeven_applied persists cleanly and defaults to False for legacy state JSON files."""
    idea = _make_tracked_idea(
        "EURUSD_sc_legacy",
        mode="scalp",
        order_type="market",
        limit_ttl_bars=None,
        t1_ticket=None,
        t2_ticket=9002,
        lot_t1=0.0,
        lot_t2=0.10,
        status="OPEN",
        risk_pct=0.125,
    )
    assert idea.t2_breakeven_applied is False

    state_path = tmp_path / "runtime_state_117248676.json"
    store = StateStore(state_path)
    store.save(RuntimeState(tracked_ideas={idea.idea_id: idea}))
    legacy_payload = json.loads(state_path.read_text(encoding="utf-8"))
    # Simulate an existing V7 state file created before t2_breakeven_applied existed
    assert legacy_payload["tracked_ideas"][idea.idea_id]["t2_breakeven_applied"] is False
    legacy_payload["tracked_ideas"][idea.idea_id].pop("t2_breakeven_applied")
    state_path.write_text(json.dumps(legacy_payload, indent=2), encoding="utf-8")

    loaded_legacy = store.load()
    assert loaded_legacy.tracked_ideas[idea.idea_id].t2_breakeven_applied is False

    # Persisting t2_breakeven_applied=True survives save/load and reconciliation STILL_OPEN
    updated_idea = TrackedIdea(
        idea_id=idea.idea_id,
        pair=idea.pair,
        mode=idea.mode,
        setup=idea.setup,
        side=idea.side,
        edge=idea.edge,
        order_type=idea.order_type,
        entry=idea.entry,
        stop=1.10212,
        t1=idea.t1,
        t2=idea.t2,
        lot_t1=0.0,
        lot_t2=0.10,
        opened_bar_close_utc=idea.opened_bar_close_utc,
        bars_held=idea.bars_held,
        bars_elapsed=idea.bars_elapsed,
        limit_ttl_bars=None,
        t1_ticket=None,
        t2_ticket=9002,
        status="OPEN",
        risk_pct=0.125,
        t2_breakeven_applied=True,
    )
    store.save(RuntimeState(tracked_ideas={idea.idea_id: updated_idea}))
    reloaded = store.load()
    assert reloaded.tracked_ideas[idea.idea_id].t2_breakeven_applied is True

    pos_t2 = _broker_position(9002, idea.idea_id, "T2", sl=1.10212, tp=idea.t2)
    reconciled, report = reconcile_with_broker(reloaded, [pos_t2], [], BASE_UTC)
    assert report.unchanged_open == 1
    assert reconciled.tracked_ideas[idea.idea_id].t2_breakeven_applied is True


