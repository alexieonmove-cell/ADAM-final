"""Tests for immutable domain types and invariants in ``core/types.py``."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, get_args

import pytest

from core.types import (
    AccountState,
    AuctionState,
    Bar,
    BrainState,
    Candidate,
    Decision,
    EdgeKind,
    LifecycleAction,
    LifecycleActionKind,
    Mode,
    OpenTrade,
    OrderPlan,
    OrderType,
    PendingOrder,
    Profile,
    Reject,
    ScoreResult,
    SetupKind,
    Side,
    SizedOrderPlan,
    Snapshot,
    SymbolSpec,
)

UTC = timezone.utc
UTC_ZERO_OFFSET = timezone(timedelta(0))
NON_UTC_TZ = timezone(timedelta(hours=5))

T0 = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
T1 = datetime(2026, 12, 10, 10, 1, tzinfo=UTC)
T5 = datetime(2026, 12, 10, 10, 5, tzinfo=UTC)


class _NoneOffsetTz(tzinfo):
    """Timezone stub returning None from utcoffset() to test edge-case rejection."""

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return None

    def dst(self, dt: datetime | None) -> timedelta | None:
        return None

    def tzname(self, dt: datetime | None) -> str | None:
        return "UNKNOWN"


def _make_bar(
    open_time: datetime = T0,
    close_time: datetime = T1,
    open_price: float = 1.1000,
    high: float = 1.1020,
    low: float = 1.0990,
    close: float = 1.1010,
    volume: int = 120,
) -> Bar:
    return Bar(
        open_time_utc=open_time,
        close_time_utc=close_time,
        open=open_price,
        high=high,
        low=low,
        close=close,
        volume=volume,
    )


def _make_profile() -> Profile:
    return Profile(
        poc=1.1010,
        vah=1.1025,
        val=1.0995,
        bin_size=0.0005,
        total_volume=1000.0,
        bins=((1.0995, 200.0), (1.1010, 500.0), (1.1025, 300.0)),
    )


def _make_score(total: float = 82.5) -> ScoreResult:
    return ScoreResult(
        total=total,
        factors=(("value", 1.0), ("poc", 0.5)),
        weighted_points=(("value", 30.0), ("poc", 10.0)),
        raw_metrics=(("excursion_atr", 0.45),),
    )


def _make_candidate(bar_close_utc: datetime = T5) -> Candidate:
    return Candidate(
        pair="EUR_USD",
        mode="scalp",
        setup="rejection",
        side="short",
        edge="vah",
        order_type="market",
        bar_close_utc=bar_close_utc,
        entry=1.1020,
        stop=1.1040,
        t1=1.1000,
        t2=1.0980,
        r_distance=0.0020,
        excursion_atr=0.45,
        limit_ttl_bars=None,
    )


def _make_order_plan(bar_close_utc: datetime = T5) -> OrderPlan:
    return OrderPlan(
        pair="EUR_USD",
        mode="scalp",
        setup="rejection",
        side="short",
        edge="vah",
        order_type="market",
        bar_close_utc=bar_close_utc,
        entry=1.1020,
        stop=1.1040,
        t1=1.1000,
        t2=1.0980,
        r_distance=0.0020,
        score=_make_score(),
        limit_ttl_bars=None,
    )


def test_literal_type_aliases() -> None:
    """Verify Literal aliases expose the exact domain values."""
    assert set(get_args(Mode)) == {"scalp", "swing"}
    assert set(get_args(Side)) == {"long", "short"}
    assert set(get_args(SetupKind)) == {"rejection", "acceptance"}
    assert set(get_args(OrderType)) == {"market", "limit"}
    assert set(get_args(EdgeKind)) == {"vah", "val"}
    assert set(get_args(LifecycleActionKind)) == {"close_market", "cancel_limit"}


@pytest.mark.parametrize(
    ("instance_factory", "attr", "new_value"),
    [
        (lambda: _make_bar(), "close", 1.2),
        (lambda: _make_profile(), "poc", 1.2),
        (
            lambda: Snapshot(
                pair="EUR_USD",
                mode="scalp",
                now_utc=T5,
                m1_bars=(_make_bar(),),
                spread=0.0001,
                tick_size=0.00001,
                pip_size=0.0001,
            ),
            "spread",
            0.0002,
        ),
        (lambda: BrainState.initial(), "is_frozen", True),
        (
            lambda: AuctionState(
                pair="EUR_USD",
                mode="scalp",
                bar_close_utc=T5,
                decision_bars=(_make_bar(T0, T5),),
                accept_bars=(),
                trigger_bar=_make_bar(T0, T5),
                spread=0.0001,
                tick_size=0.00001,
                pip_size=0.0001,
                atr=0.0010,
                bin_size=0.00012,
                vol_profile=_make_profile(),
                tpo_profile=_make_profile(),
                ref_profile=_make_profile(),
                is_frozen=False,
                excursion_high=None,
                excursion_low=None,
                poc_migration=0.0,
                median_bar_range=0.0008,
                mean_bar_volume=100.0,
                is_mature=True,
                both_edges_hit=False,
            ),
            "is_frozen",
            True,
        ),
        (lambda: _make_candidate(), "entry", 1.2),
        (lambda: _make_score(), "total", 99.0),
        (lambda: _make_order_plan(), "entry", 1.2),
        (
            lambda: Reject(
                pair="EUR_USD",
                mode="scalp",
                bar_close_utc=T5,
                reason="LOW_SCORE",
            ),
            "reason",
            "OTHER",
        ),
        (
            lambda: SymbolSpec(
                pair="EUR_USD",
                tick_size=0.00001,
                tick_value=1.0,
                pip_size=0.0001,
                volume_min=0.01,
                volume_step=0.01,
                volume_max=100.0,
            ),
            "volume_min",
            0.05,
        ),
        (
            lambda: AccountState(
                equity=10000.0,
                utc_day_start_equity=10000.0,
                realized_pnl_utc_today=0.0,
                floating_pnl=0.0,
            ),
            "equity",
            5000.0,
        ),
        (
            lambda: OpenTrade(
                idea_id="id1",
                pair="EUR_USD",
                mode="scalp",
                side="long",
                opened_bar_utc=T5,
                bars_held=1,
                risk_pct=0.25,
            ),
            "bars_held",
            2,
        ),
        (
            lambda: PendingOrder(
                idea_id="id2",
                pair="EUR_USD",
                mode="scalp",
                side="long",
                placed_bar_utc=T5,
                bars_elapsed=0,
                ttl_bars=12,
                entry=1.1000,
                t1=1.1030,
                risk_pct=0.25,
            ),
            "bars_elapsed",
            1,
        ),
        (
            lambda: LifecycleAction(
                idea_id="id1",
                action="close_market",
                reason="MAX_HOLD",
            ),
            "reason",
            "WEEKEND_FLAT",
        ),
        (
            lambda: SizedOrderPlan(
                plan=_make_order_plan(),
                total_risk_pct=0.25,
                risk_money=25.0,
                lot_t1=0.10,
                lot_t2=0.10,
            ),
            "lot_t1",
            0.20,
        ),
    ],
)
def test_dataclasses_are_frozen_and_slotted(
    instance_factory: Any,
    attr: str,
    new_value: Any,
) -> None:
    """All domain dataclasses reject mutation and use __slots__."""
    obj = instance_factory()
    assert not hasattr(obj, "__dict__")
    with pytest.raises(FrozenInstanceError):
        setattr(obj, attr, new_value)


@pytest.mark.parametrize(
    "bad_dt",
    [
        datetime(2026, 12, 10, 10, 0),
        datetime(2026, 12, 10, 10, 0, tzinfo=NON_UTC_TZ),
        datetime(2026, 12, 10, 10, 0, tzinfo=_NoneOffsetTz()),
    ],
    ids=["naive", "plus5-offset", "none-utcoffset"],
)
def test_utc_enforcement_rejects_non_utc_datetimes(bad_dt: datetime) -> None:
    """Every datetime field across all dataclasses enforces UTC tzinfo."""
    with pytest.raises(ValueError):
        _make_bar(open_time=bad_dt, close_time=T1)

    with pytest.raises(ValueError):
        _make_bar(open_time=T0, close_time=bad_dt)

    with pytest.raises(ValueError):
        Snapshot(
            pair="EUR_USD",
            mode="scalp",
            now_utc=bad_dt,
            m1_bars=(),
            spread=0.0001,
            tick_size=0.00001,
            pip_size=0.0001,
        )

    with pytest.raises(ValueError):
        BrainState(last_bar_utc=bad_dt)

    with pytest.raises(ValueError):
        AuctionState(
            pair="EUR_USD",
            mode="scalp",
            bar_close_utc=bad_dt,
            decision_bars=(_make_bar(T0, T5),),
            accept_bars=(),
            trigger_bar=_make_bar(T0, T5),
            spread=0.0001,
            tick_size=0.00001,
            pip_size=0.0001,
            atr=0.0010,
            bin_size=0.00012,
            vol_profile=_make_profile(),
            tpo_profile=_make_profile(),
            ref_profile=_make_profile(),
            is_frozen=False,
            excursion_high=None,
            excursion_low=None,
            poc_migration=0.0,
            median_bar_range=0.0008,
            mean_bar_volume=100.0,
            is_mature=True,
            both_edges_hit=False,
        )

    with pytest.raises(ValueError):
        _make_candidate(bar_close_utc=bad_dt)

    with pytest.raises(ValueError):
        _make_order_plan(bar_close_utc=bad_dt)

    with pytest.raises(ValueError):
        Reject(
            pair="EUR_USD",
            mode="scalp",
            bar_close_utc=bad_dt,
            reason="NOT_MATURE",
        )

    with pytest.raises(ValueError):
        OpenTrade(
            idea_id="id1",
            pair="EUR_USD",
            mode="scalp",
            side="long",
            opened_bar_utc=bad_dt,
            bars_held=0,
            risk_pct=0.25,
        )

    with pytest.raises(ValueError):
        PendingOrder(
            idea_id="id2",
            pair="EUR_USD",
            mode="scalp",
            side="long",
            placed_bar_utc=bad_dt,
            bars_elapsed=0,
            ttl_bars=12,
            entry=1.1000,
            t1=1.1030,
            risk_pct=0.25,
        )


def test_utc_zero_offset_timezone_is_accepted() -> None:
    """A timezone with timedelta(0) offset is valid UTC."""
    t0 = datetime(2026, 12, 10, 10, 0, tzinfo=UTC_ZERO_OFFSET)
    t1 = datetime(2026, 12, 10, 10, 1, tzinfo=UTC_ZERO_OFFSET)
    bar = _make_bar(open_time=t0, close_time=t1)
    assert bar.open_time_utc == t0


def test_bar_range_and_valid_edge_cases() -> None:
    """Bar exposes range property and permits zero-range / zero-volume bars."""
    bar = _make_bar(
        open_price=1.1000,
        high=1.1050,
        low=1.0980,
        close=1.1020,
        volume=0,
    )
    assert bar.range == pytest.approx(0.0070)

    flat = _make_bar(
        open_price=1.1000,
        high=1.1000,
        low=1.1000,
        close=1.1000,
        volume=0,
    )
    assert flat.range == 0.0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"open_time": T1, "close_time": T1},
        {"open_time": T5, "close_time": T1},
        {"open_price": 1.1030, "high": 1.1020, "low": 1.0990, "close": 1.1010},
        {"open_price": 1.1000, "high": 1.1020, "low": 1.0990, "close": 1.1030},
        {"open_price": 1.0980, "high": 1.1020, "low": 1.0990, "close": 1.1010},
        {"open_price": 1.1000, "high": 1.1020, "low": 1.0990, "close": 1.0980},
        {"volume": -1},
        {"high": float("nan")},
        {"low": float("nan")},
    ],
    ids=[
        "equal-times",
        "reversed-times",
        "high-below-open",
        "high-below-close",
        "low-above-open",
        "low-above-close",
        "negative-volume",
        "nan-high",
        "nan-low",
    ],
)
def test_bar_invariants_reject_invalid_inputs(kwargs: dict[str, Any]) -> None:
    """Bar rejects invalid OHLC bounds, non-increasing times, and negative volume."""
    with pytest.raises(ValueError):
        _make_bar(**kwargs)


def test_profile_invariants() -> None:
    """Profile allows equal val/poc/vah and enforces ordering and positive bin_size."""
    single_bin = Profile(
        poc=1.1000,
        vah=1.1000,
        val=1.1000,
        bin_size=0.0001,
        total_volume=0.0,
        bins=((1.1000, 0.0),),
    )
    assert single_bin.poc == 1.1000

    base = _make_profile()
    bad_changes: list[dict[str, Any]] = [
        {"bin_size": 0.0},
        {"bin_size": -0.0001},
        {"bin_size": float("nan")},
        {"total_volume": -0.1},
        {"poc": 1.0990},  # poc < val
        {"poc": 1.1030},  # poc > vah
        {"val": 1.1020, "poc": 1.1010, "vah": 1.1025},
        {"val": 1.1030, "poc": 1.1010, "vah": 1.1000},
        {"poc": float("nan")},
    ]
    for changes in bad_changes:
        with pytest.raises(ValueError):
            replace(base, **changes)


def test_snapshot_invariants() -> None:
    """Snapshot validates spread >= 0, tick_size > 0, and pip_size > 0."""
    snap = Snapshot(
        pair="EUR_USD",
        mode="scalp",
        now_utc=T5,
        m1_bars=(),
        spread=0.0,
        tick_size=0.00001,
        pip_size=0.0001,
    )
    assert snap.spread == 0.0

    with pytest.raises(ValueError):
        replace(snap, spread=-0.0001)
    with pytest.raises(ValueError):
        replace(snap, tick_size=0.0)
    with pytest.raises(ValueError):
        replace(snap, tick_size=-0.00001)
    with pytest.raises(ValueError):
        replace(snap, pip_size=0.0)
    with pytest.raises(ValueError):
        replace(snap, pip_size=-0.0001)


def test_brain_state_initial_and_invariants() -> None:
    """BrainState.initial() returns empty default state and rejects negative counts."""
    state = BrainState.initial()
    assert state == BrainState()
    assert state.ref_profile is None
    assert state.is_frozen is False
    assert state.excursion_high is None
    assert state.excursion_low is None
    assert state.inside_close_count == 0
    assert state.outside_displace_count == 0
    assert state.attempts_vah == 0
    assert state.attempts_val == 0
    assert state.poc_history == ()
    assert state.prev_dev_profile is None
    assert state.last_bar_utc is None

    for field in (
        "inside_close_count",
        "outside_displace_count",
        "attempts_vah",
        "attempts_val",
    ):
        with pytest.raises(ValueError):
            BrainState(**{field: -1})


def test_candidate_order_plan_reject_and_decision_union() -> None:
    """Candidate/OrderPlan enforce r_distance > 0; Reject enforces non-empty reason."""
    cand = _make_candidate()
    assert cand.limit_ttl_bars is None
    with pytest.raises(ValueError):
        replace(cand, r_distance=0.0)
    with pytest.raises(ValueError):
        replace(cand, r_distance=-0.001)

    plan = _make_order_plan()
    assert plan.limit_ttl_bars is None
    with pytest.raises(ValueError):
        replace(plan, r_distance=0.0)
    with pytest.raises(ValueError):
        replace(plan, r_distance=-0.001)

    rej = Reject(pair="EUR_USD", mode="swing", bar_close_utc=None, reason="NOT_MATURE")
    assert rej.candidate is None
    assert rej.score is None
    with pytest.raises(ValueError):
        Reject(pair="EUR_USD", mode="swing", bar_close_utc=T5, reason="")
    with pytest.raises(ValueError):
        Reject(pair="EUR_USD", mode="swing", bar_close_utc=T5, reason="   ")

    assert set(get_args(Decision)) == {OrderPlan, Reject}
    assert isinstance(plan, Decision)
    assert isinstance(rej, Decision)
    assert not isinstance(cand, Decision)


def test_score_result_bounds() -> None:
    """ScoreResult allows [0.0, 100.0] inclusive and rejects out-of-range totals."""
    assert _make_score(0.0).total == 0.0
    assert _make_score(100.0).total == 100.0

    for bad_total in (-0.01, 100.01, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            _make_score(bad_total)


def test_symbol_spec_invariants() -> None:
    """SymbolSpec requires all numeric fields > 0 and volume_max >= volume_min."""
    spec = SymbolSpec(
        pair="EUR_USD",
        tick_size=0.00001,
        tick_value=1.0,
        pip_size=0.0001,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=0.01,
    )
    assert spec.volume_max == spec.volume_min

    for field in (
        "tick_size",
        "tick_value",
        "pip_size",
        "volume_min",
        "volume_step",
        "volume_max",
    ):
        with pytest.raises(ValueError):
            replace(spec, **{field: 0.0})
        with pytest.raises(ValueError):
            replace(spec, **{field: -1.0})

    with pytest.raises(ValueError):
        replace(spec, volume_min=1.0, volume_max=0.5)


def test_account_state_invariants() -> None:
    """AccountState permits negative PnL and zero equity, rejects invalid equity."""
    acct = AccountState(
        equity=0.0,
        utc_day_start_equity=10000.0,
        realized_pnl_utc_today=-200.0,
        floating_pnl=-50.0,
    )
    assert acct.equity == 0.0

    with pytest.raises(ValueError):
        replace(acct, equity=-0.01)
    with pytest.raises(ValueError):
        replace(acct, utc_day_start_equity=0.0)
    with pytest.raises(ValueError):
        replace(acct, utc_day_start_equity=-100.0)


def test_open_trade_and_pending_order_invariants() -> None:
    """OpenTrade and PendingOrder enforce non-negative counts/risk and ttl_bars > 0."""
    trade = OpenTrade(
        idea_id="id1",
        pair="EUR_USD",
        mode="scalp",
        side="long",
        opened_bar_utc=T5,
        bars_held=0,
        risk_pct=0.0,
    )
    assert trade.bars_held == 0
    with pytest.raises(ValueError):
        replace(trade, bars_held=-1)
    with pytest.raises(ValueError):
        replace(trade, risk_pct=-0.01)

    pending = PendingOrder(
        idea_id="id2",
        pair="EUR_USD",
        mode="swing",
        side="short",
        placed_bar_utc=T5,
        bars_elapsed=0,
        ttl_bars=1,
        entry=1.1000,
        t1=1.0970,
        risk_pct=0.0,
    )
    assert pending.ttl_bars == 1
    with pytest.raises(ValueError):
        replace(pending, bars_elapsed=-1)
    with pytest.raises(ValueError):
        replace(pending, ttl_bars=0)
    with pytest.raises(ValueError):
        replace(pending, ttl_bars=-5)
    with pytest.raises(ValueError):
        replace(pending, risk_pct=-0.01)


def test_sized_order_plan_invariants() -> None:
    """SizedOrderPlan enforces strictly positive risk and leg lot sizes."""
    sized = SizedOrderPlan(
        plan=_make_order_plan(),
        total_risk_pct=0.25,
        risk_money=25.0,
        lot_t1=0.10,
        lot_t2=0.10,
    )
    assert sized.lot_t1 == 0.10

    for field in ("total_risk_pct", "risk_money", "lot_t1", "lot_t2"):
        with pytest.raises(ValueError):
            replace(sized, **{field: 0.0})
        with pytest.raises(ValueError):
            replace(sized, **{field: -0.1})
