"""Scenario tests for ``core/lifecycle.py`` and ``core/risk.py`` (Task 8)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from core.lifecycle import check_exits, is_weekend_flat_utc, is_weekend_no_new_utc
from core.risk import approve
from core.types import (
    AccountState,
    Bar,
    BrainState,
    LifecycleAction,
    Mode,
    OpenTrade,
    OrderPlan,
    PendingOrder,
    Reject,
    ScoreResult,
    Side,
    SizedOrderPlan,
    Snapshot,
    SymbolSpec,
)

TICK_SIZE = 0.00001
PIP_SIZE = 0.0001

THURSDAY_UTC = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
FRIDAY_DATE = (2026, 12, 11)
SATURDAY_UTC = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
SUNDAY_UTC = datetime(2026, 12, 13, 22, 0, tzinfo=UTC)
MONDAY_UTC = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)


def _make_config() -> dict[str, Any]:
    """Return a clean config matching ``config.yaml`` defaults."""
    return {
        "guards": {
            "weekend_no_new_utc": "19:30",
            "weekend_flat_utc": "20:45",
            "max_basis_pips": 1.0,
        },
        "scalp": {
            "decision_tf_min": 5,
            "accept_limit_ttl_bars": 12,
            "max_hold_bars": 48,
        },
        "swing": {
            "decision_tf_min": 15,
            "accept_limit_ttl_bars": 16,
            "max_hold_bars": 288,
        },
        "score": {
            "threshold": 70,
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


def _make_m1_for_htf_bar(
    start_utc: datetime,
    tf_min: int,
    open_p: float,
    high_p: float,
    low_p: float,
    close_p: float,
    volume: int = 100,
) -> tuple[Bar, ...]:
    """Build ``tf_min`` 1-minute bars aggregating to a single closed HTF bar."""
    bars: list[Bar] = [
        Bar(
            open_time_utc=start_utc,
            close_time_utc=start_utc + timedelta(minutes=1),
            open=open_p,
            high=high_p,
            low=low_p,
            close=close_p,
            volume=volume,
        )
    ]
    for offset in range(1, tf_min):
        t0 = start_utc + timedelta(minutes=offset)
        bars.append(
            Bar(
                open_time_utc=t0,
                close_time_utc=t0 + timedelta(minutes=1),
                open=close_p,
                high=close_p,
                low=close_p,
                close=close_p,
                volume=volume,
            )
        )
    return tuple(bars)


def _snapshot(
    *,
    pair: str = "EUR_USD",
    mode: Mode = "scalp",
    now_utc: datetime = THURSDAY_UTC,
    m1_bars: tuple[Bar, ...] = (),
    spread: float = 0.00012,
) -> Snapshot:
    """Construct a Snapshot with EUR/USD defaults."""
    return Snapshot(
        pair=pair,
        mode=mode,
        now_utc=now_utc,
        m1_bars=m1_bars,
        spread=spread,
        tick_size=TICK_SIZE,
        pip_size=PIP_SIZE,
    )


def _open_trade(
    idea_id: str,
    *,
    pair: str = "EUR_USD",
    mode: Mode = "scalp",
    side: Side = "long",
    bars_held: int = 0,
    risk_pct: float = 0.25,
    opened_bar_utc: datetime = THURSDAY_UTC,
) -> OpenTrade:
    """Construct an OpenTrade fixture."""
    return OpenTrade(
        idea_id=idea_id,
        pair=pair,
        mode=mode,
        side=side,
        opened_bar_utc=opened_bar_utc,
        bars_held=bars_held,
        risk_pct=risk_pct,
    )


def _pending_order(
    idea_id: str,
    *,
    pair: str = "EUR_USD",
    mode: Mode = "scalp",
    side: Side = "long",
    placed_bar_utc: datetime = THURSDAY_UTC,
    bars_elapsed: int = 0,
    ttl_bars: int | None = None,
    entry: float = 1.10200,
    t1: float = 1.10500,
    risk_pct: float = 0.25,
) -> PendingOrder:
    """Construct a PendingOrder fixture."""
    resolved_ttl = ttl_bars if ttl_bars is not None else (12 if mode == "scalp" else 16)
    return PendingOrder(
        idea_id=idea_id,
        pair=pair,
        mode=mode,
        side=side,
        placed_bar_utc=placed_bar_utc,
        bars_elapsed=bars_elapsed,
        ttl_bars=resolved_ttl,
        entry=entry,
        t1=t1,
        risk_pct=risk_pct,
    )


def _score_result(
    total: float = 90.0,
    *,
    spread_r_ratio: float | None = 0.05,
) -> ScoreResult:
    """Construct a ScoreResult fixture with optional spread_r_ratio raw metric."""
    raw_metrics: tuple[tuple[str, float], ...] = (
        (("spread_r_ratio", spread_r_ratio),) if spread_r_ratio is not None else ()
    )
    return ScoreResult(
        total=total,
        factors=(
            ("value", 1.0),
            ("poc", 1.0),
            ("agreement", 1.0),
            ("participation", 1.0),
            ("cost_room", 1.0),
        ),
        weighted_points=(
            ("value", total * 0.30),
            ("poc", total * 0.20),
            ("agreement", total * 0.20),
            ("participation", total * 0.15),
            ("cost_room", total * 0.15),
        ),
        raw_metrics=raw_metrics,
    )


def _order_plan(
    *,
    pair: str = "EUR_USD",
    mode: Mode = "swing",
    side: Side = "long",
    entry: float = 1.10200,
    stop: float = 1.10000,
    t1: float = 1.10500,
    t2: float = 1.10800,
    r_distance: float = 0.00200,
    score_total: float = 90.0,
    spread_r_ratio: float | None = 0.05,
) -> OrderPlan:
    """Construct an OrderPlan fixture."""
    return OrderPlan(
        pair=pair,
        mode=mode,
        setup="acceptance",
        side=side,
        edge="vah" if side == "long" else "val",
        order_type="limit",
        bar_close_utc=THURSDAY_UTC,
        entry=entry,
        stop=stop,
        t1=t1,
        t2=t2,
        r_distance=r_distance,
        score=_score_result(score_total, spread_r_ratio=spread_r_ratio),
        limit_ttl_bars=12 if mode == "scalp" else 16,
    )


def _symbol_spec(
    *,
    pair: str = "EUR_USD",
    tick_size: float = TICK_SIZE,
    tick_value: float = 1.0,
    pip_size: float = PIP_SIZE,
    volume_min: float = 0.01,
    volume_step: float = 0.01,
    volume_max: float = 50.0,
) -> SymbolSpec:
    """Construct a SymbolSpec fixture."""
    return SymbolSpec(
        pair=pair,
        tick_size=tick_size,
        tick_value=tick_value,
        pip_size=pip_size,
        volume_min=volume_min,
        volume_step=volume_step,
        volume_max=volume_max,
    )


def _account(
    *,
    equity: float = 10_000.0,
    utc_day_start_equity: float = 10_000.0,
    realized_pnl_utc_today: float = 0.0,
    floating_pnl: float = 0.0,
) -> AccountState:
    """Construct an AccountState fixture."""
    return AccountState(
        equity=equity,
        utc_day_start_equity=utc_day_start_equity,
        realized_pnl_utc_today=realized_pnl_utc_today,
        floating_pnl=floating_pnl,
    )


# ---------------------------------------------------------------------------
# 1. Lifecycle — Max Hold & Mode/Pair Isolation
# ---------------------------------------------------------------------------


def test_lifecycle_scalp_max_hold_boundary_and_mode_pair_isolation() -> None:
    """Scalp holds at 47 bars, closes at 48, and ignores other modes/pairs."""
    cfg = _make_config()
    frozen = BrainState(is_frozen=True)
    snap = _snapshot(pair="EUR_USD", mode="scalp", now_utc=THURSDAY_UTC, m1_bars=())

    trades = (
        _open_trade("sc_47", pair="EUR_USD", mode="scalp", bars_held=47),
        _open_trade("sc_48", pair="EUR_USD", mode="scalp", bars_held=48),
        _open_trade("sw_288_ignored", pair="EUR_USD", mode="swing", bars_held=288),
        _open_trade("gbp_48_ignored", pair="GBP_USD", mode="scalp", bars_held=48),
    )
    orders = (
        _pending_order("sw_ord_ignored", pair="EUR_USD", mode="swing", bars_elapsed=20),
        _pending_order("gbp_ord_ignored", pair="GBP_USD", mode="scalp", bars_elapsed=20),
    )

    actions = check_exits(trades, orders, snap, frozen, cfg)
    assert actions == (LifecycleAction("sc_48", "close_market", "MAX_HOLD"),)


def test_lifecycle_swing_max_hold_boundary() -> None:
    """Swing holds at 287 bars and closes at 288 with MAX_HOLD."""
    cfg = _make_config()
    frozen = BrainState(is_frozen=True)
    snap = _snapshot(pair="EUR_USD", mode="swing", now_utc=THURSDAY_UTC, m1_bars=())

    trades = (
        _open_trade("sw_287", pair="EUR_USD", mode="swing", bars_held=287),
        _open_trade("sw_288", pair="EUR_USD", mode="swing", bars_held=288),
        _open_trade("sc_48_ignored", pair="EUR_USD", mode="scalp", bars_held=48),
    )

    actions = check_exits(trades, (), snap, frozen, cfg)
    assert actions == (LifecycleAction("sw_288", "close_market", "MAX_HOLD"),)


# ---------------------------------------------------------------------------
# 2. Lifecycle — Weekend Clocks & Priorities
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dt_utc", "want_no_new", "want_flat"),
    [
        (THURSDAY_UTC, False, False),
        (datetime(*FRIDAY_DATE, 19, 29, tzinfo=UTC), False, False),
        (datetime(*FRIDAY_DATE, 19, 30, tzinfo=UTC), True, False),
        (datetime(*FRIDAY_DATE, 20, 44, tzinfo=UTC), True, False),
        (datetime(*FRIDAY_DATE, 20, 45, tzinfo=UTC), True, True),
        (SATURDAY_UTC, True, True),
        (SUNDAY_UTC, True, True),
        (MONDAY_UTC, False, False),
    ],
)
def test_weekend_clock_helpers_exact_boundaries(
    dt_utc: datetime,
    want_no_new: bool,
    want_flat: bool,
) -> None:
    """Weekend clock helpers match exact Friday 19:30 / 20:45 UTC and weekend rules."""
    cfg = _make_config()
    assert is_weekend_no_new_utc(dt_utc, cfg) is want_no_new
    assert is_weekend_flat_utc(dt_utc, cfg) is want_flat


@pytest.mark.parametrize(
    "bad_dt",
    [
        datetime(2026, 12, 14, 10, 0),
        datetime(2026, 12, 14, 10, 0, tzinfo=timezone(timedelta(hours=2))),
    ],
)
def test_weekend_clock_helpers_reject_non_utc_datetimes(bad_dt: datetime) -> None:
    """Naive or non-UTC datetimes raise ValueError even on Monday."""
    cfg = _make_config()
    with pytest.raises(ValueError):
        is_weekend_no_new_utc(bad_dt, cfg)
    with pytest.raises(ValueError):
        is_weekend_flat_utc(bad_dt, cfg)


@pytest.mark.parametrize(
    "bad_time_str",
    ["24:00", "19:60", "9:30", "19:30:00", " 19:30", "-01:00", "", "ab:cd", 1930],
)
def test_weekend_clock_helpers_reject_malformed_hhmm_strings(bad_time_str: Any) -> None:
    """Malformed HH:MM config strings raise ValueError."""
    cfg_no_new = {"guards": {"weekend_no_new_utc": bad_time_str, "weekend_flat_utc": "20:45"}}
    cfg_flat = {"guards": {"weekend_no_new_utc": "19:30", "weekend_flat_utc": bad_time_str}}

    with pytest.raises(ValueError):
        is_weekend_no_new_utc(MONDAY_UTC, cfg_no_new)
    with pytest.raises(ValueError):
        is_weekend_flat_utc(MONDAY_UTC, cfg_flat)


def test_lifecycle_weekend_flat_closes_and_cancels_with_priority_and_empty_m1() -> None:
    """Friday 20:45 UTC and Saturday emit WEEKEND_FLAT over MAX_HOLD/TTL/unfrozen."""
    cfg = _make_config()
    unfrozen = BrainState(is_frozen=False)

    # At Friday 20:44 UTC, WEEKEND_FLAT has not fired yet (so MAX_HOLD and UNFROZEN fire).
    fri_2044 = datetime(*FRIDAY_DATE, 20, 44, tzinfo=UTC)
    snap_2044 = _snapshot(pair="EUR_USD", mode="scalp", now_utc=fri_2044, m1_bars=())
    trades = (
        _open_trade("t_alive", bars_held=5),
        _open_trade("t_max", bars_held=48),
    )
    orders = (
        _pending_order("o_alive_when_frozen", bars_elapsed=1),
        _pending_order("o_expired", bars_elapsed=12),
    )
    assert check_exits(trades, orders, snap_2044, BrainState(is_frozen=True), cfg) == (
        LifecycleAction("t_max", "close_market", "MAX_HOLD"),
        LifecycleAction("o_expired", "cancel_limit", "LIMIT_TTL_EXPIRED"),
    )

    # At Friday 20:45 UTC and Saturday, WEEKEND_FLAT takes top priority on all matching items.
    for flat_dt in (datetime(*FRIDAY_DATE, 20, 45, tzinfo=UTC), SATURDAY_UTC):
        snap_flat = _snapshot(pair="EUR_USD", mode="scalp", now_utc=flat_dt, m1_bars=())
        other_trade = _open_trade("other_swing", mode="swing", bars_held=10)
        actions = check_exits((*trades, other_trade), orders, snap_flat, unfrozen, cfg)
        assert actions == (
            LifecycleAction("t_alive", "close_market", "WEEKEND_FLAT"),
            LifecycleAction("t_max", "close_market", "WEEKEND_FLAT"),
            LifecycleAction("o_alive_when_frozen", "cancel_limit", "WEEKEND_FLAT"),
            LifecycleAction("o_expired", "cancel_limit", "WEEKEND_FLAT"),
        )


# ---------------------------------------------------------------------------
# 3. Lifecycle — Pending Limit Invalidations (TTL, Unfrozen, T1 Runaway)
# ---------------------------------------------------------------------------


def test_lifecycle_pending_limit_ttl_scalp_and_swing() -> None:
    """Pending limit expires at 12 scalp / 16 swing bars, alive at 11 / 15."""
    cfg = _make_config()
    frozen = BrainState(is_frozen=True)

    scalp_snap = _snapshot(mode="scalp", now_utc=THURSDAY_UTC, m1_bars=())
    scalp_orders = (
        _pending_order("sc_11", mode="scalp", bars_elapsed=11, ttl_bars=12),
        _pending_order("sc_12", mode="scalp", bars_elapsed=12, ttl_bars=12),
    )
    assert check_exits((), scalp_orders, scalp_snap, frozen, cfg) == (
        LifecycleAction("sc_12", "cancel_limit", "LIMIT_TTL_EXPIRED"),
    )

    swing_snap = _snapshot(mode="swing", now_utc=THURSDAY_UTC, m1_bars=())
    swing_orders = (
        _pending_order("sw_15", mode="swing", bars_elapsed=15, ttl_bars=16),
        _pending_order("sw_16", mode="swing", bars_elapsed=16, ttl_bars=16),
    )
    assert check_exits((), swing_orders, swing_snap, frozen, cfg) == (
        LifecycleAction("sw_16", "cancel_limit", "LIMIT_TTL_EXPIRED"),
    )


def test_lifecycle_pending_limit_cancels_immediately_when_va_unfrozen() -> None:
    """Unfrozen BrainState cancels matching pending orders with LIMIT_VA_UNFROZEN."""
    cfg = _make_config()
    unfrozen = BrainState(is_frozen=False)
    placed_at = THURSDAY_UTC
    later = placed_at + timedelta(minutes=5)
    # Also construct a runaway bar and expired TTL to verify LIMIT_VA_UNFROZEN priority.
    m1_bars = _make_m1_for_htf_bar(
        start_utc=placed_at,
        tf_min=5,
        open_p=1.10250,
        high_p=1.10600,
        low_p=1.10200,
        close_p=1.10550,
    )
    snap = _snapshot(mode="scalp", now_utc=later, m1_bars=m1_bars)
    orders = (
        _pending_order("ord_fresh", mode="scalp", placed_bar_utc=later, bars_elapsed=0, t1=1.10500),
        _pending_order("ord_expired", mode="scalp", placed_bar_utc=placed_at, bars_elapsed=12, t1=1.10500),
        _pending_order("ord_other_mode", mode="swing", placed_bar_utc=placed_at, bars_elapsed=0),
    )

    assert check_exits((), orders, snap, unfrozen, cfg) == (
        LifecycleAction("ord_fresh", "cancel_limit", "LIMIT_VA_UNFROZEN"),
        LifecycleAction("ord_expired", "cancel_limit", "LIMIT_VA_UNFROZEN"),
    )


def test_lifecycle_long_limit_t1_runaway_on_bid_and_ignores_prior_bars() -> None:
    """Long limit cancels on Bid high >= t1 strictly after placed_bar_utc."""
    cfg = _make_config()
    frozen = BrainState(is_frozen=True)
    placed_at = datetime(2026, 12, 10, 12, 5, tzinfo=UTC)

    # Bar [12:00, 12:05) closes AT placed_bar_utc with high above t1 -> must NOT cancel.
    bar_at_placed = _make_m1_for_htf_bar(
        start_utc=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
        tf_min=5,
        open_p=1.10100,
        high_p=1.10600,
        low_p=1.10050,
        close_p=1.10200,
    )
    # Bar [12:05, 12:10) closes AFTER placed_bar_utc, high=1.10499 (< t1=1.10500) -> stays alive.
    bar_below_t1 = _make_m1_for_htf_bar(
        start_utc=datetime(2026, 12, 10, 12, 5, tzinfo=UTC),
        tf_min=5,
        open_p=1.10200,
        high_p=1.10499,
        low_p=1.10150,
        close_p=1.10400,
    )
    # Unclosed bar [12:10, 12:13) at now_utc=12:13 with high >= t1 -> ignored (not closed).
    unclosed_m1 = _make_m1_for_htf_bar(
        start_utc=datetime(2026, 12, 10, 12, 10, tzinfo=UTC),
        tf_min=3,
        open_p=1.10400,
        high_p=1.10700,
        low_p=1.10380,
        close_p=1.10650,
    )
    order = _pending_order(
        "long_limit",
        mode="scalp",
        side="long",
        placed_bar_utc=placed_at,
        bars_elapsed=1,
        entry=1.10200,
        t1=1.10500,
    )

    snap_alive = _snapshot(
        mode="scalp",
        now_utc=datetime(2026, 12, 10, 12, 13, tzinfo=UTC),
        m1_bars=bar_at_placed + bar_below_t1 + unclosed_m1,
    )
    assert check_exits((), (order,), snap_alive, frozen, cfg) == ()

    # Now complete the [12:10, 12:15) bar at exact t1=1.10500 (also set bars_elapsed=12 to test priority).
    bar_hits_t1 = _make_m1_for_htf_bar(
        start_utc=datetime(2026, 12, 10, 12, 10, tzinfo=UTC),
        tf_min=5,
        open_p=1.10400,
        high_p=1.10500,
        low_p=1.10380,
        close_p=1.10480,
    )
    expired_order = _pending_order(
        "long_limit",
        mode="scalp",
        side="long",
        placed_bar_utc=placed_at,
        bars_elapsed=12,
        entry=1.10200,
        t1=1.10500,
    )
    snap_hit = _snapshot(
        mode="scalp",
        now_utc=datetime(2026, 12, 10, 12, 15, tzinfo=UTC),
        m1_bars=bar_at_placed + bar_below_t1 + bar_hits_t1,
    )
    assert check_exits((), (expired_order,), snap_hit, frozen, cfg) == (
        LifecycleAction("long_limit", "cancel_limit", "LIMIT_T1_RUNAWAY"),
    )


def test_lifecycle_short_limit_t1_runaway_uses_ask_not_bid() -> None:
    """Short limit T1 runaway checks Ask (bar.low + spread <= t1), not Bid alone."""
    cfg = _make_config()
    frozen = BrainState(is_frozen=True)
    placed_at = datetime(2026, 12, 10, 12, 5, tzinfo=UTC)
    spread = 0.00020  # 2.0 pips
    t1 = 1.09700

    # Prior bar at placed_bar_utc has Ask low well below t1 -> must NOT trigger.
    bar_at_placed = _make_m1_for_htf_bar(
        start_utc=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
        tf_min=5,
        open_p=1.09800,
        high_p=1.09850,
        low_p=1.09600,
        close_p=1.09800,
    )
    # Next bar has Bid low = 1.09690 (<= t1=1.09700!), but Ask low = 1.09710 (> t1) -> NO runaway!
    bar_bid_only = _make_m1_for_htf_bar(
        start_utc=datetime(2026, 12, 10, 12, 5, tzinfo=UTC),
        tf_min=5,
        open_p=1.09800,
        high_p=1.09820,
        low_p=1.09690,
        close_p=1.09750,
    )
    order = _pending_order(
        "short_limit",
        mode="scalp",
        side="short",
        placed_bar_utc=placed_at,
        bars_elapsed=1,
        entry=1.10000,
        t1=t1,
    )

    snap_bid_only = _snapshot(
        mode="scalp",
        now_utc=datetime(2026, 12, 10, 12, 10, tzinfo=UTC),
        m1_bars=bar_at_placed + bar_bid_only,
        spread=spread,
    )
    assert check_exits((), (order,), snap_bid_only, frozen, cfg) == ()

    # Next bar has Bid low = 1.09680 -> Ask low = 1.09680 + 0.00020 = 1.09700 <= t1 -> runaway!
    bar_ask_hit = _make_m1_for_htf_bar(
        start_utc=datetime(2026, 12, 10, 12, 10, tzinfo=UTC),
        tf_min=5,
        open_p=1.09750,
        high_p=1.09780,
        low_p=1.09680,
        close_p=1.09720,
    )
    snap_ask_hit = _snapshot(
        mode="scalp",
        now_utc=datetime(2026, 12, 10, 12, 15, tzinfo=UTC),
        m1_bars=bar_at_placed + bar_bid_only + bar_ask_hit,
        spread=spread,
    )
    assert check_exits((), (order,), snap_ask_hit, frozen, cfg) == (
        LifecycleAction("short_limit", "cancel_limit", "LIMIT_T1_RUNAWAY"),
    )


# ---------------------------------------------------------------------------
# 4. Risk — Score Scaling & 50/50 Lot Sizing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("score_total", "want_lot", "want_risk_money", "want_risk_pct"),
    [
        # Equity=10,000, Swing (0.50%), R=20p (loss_per_lot=200):
        # 70 -> 0.50x = 0.25% ($25 total, $12.5/leg) -> raw=0.0625 -> floor 0.06 -> $24.0 (0.24%)
        (70.0, 0.06, 24.0, 0.24),
        # 80 -> 0.75x = 0.375% ($37.5 total, $18.75/leg) -> raw=0.09375 -> floor 0.09 -> $36.0 (0.36%)
        (80.0, 0.09, 36.0, 0.36),
        # 90 -> 1.00x = 0.50% ($50 total, $25/leg) -> raw=0.125 -> floor 0.12 -> $48.0 (0.48%)
        (90.0, 0.12, 48.0, 0.48),
        # 100 -> clamped to 90 -> identical to 90
        (100.0, 0.12, 48.0, 0.48),
    ],
)
def test_risk_score_scaling_and_50_50_lot_sizing(
    score_total: float,
    want_lot: float,
    want_risk_money: float,
    want_risk_pct: float,
) -> None:
    """Verify linear score scaling (70/80/90/100) and 50/50 floored lot sizing."""
    cfg = _make_config()
    plan = _order_plan(mode="swing", r_distance=0.00200, score_total=score_total)
    res = approve(plan, _account(equity=10_000.0), (), (), _symbol_spec(), cfg)

    assert isinstance(res, SizedOrderPlan)
    assert res.lot_t1 == want_lot
    assert res.lot_t2 == want_lot
    assert res.risk_money == want_risk_money
    assert res.total_risk_pct == want_risk_pct


def test_risk_lot_floor_never_rounds_up_and_caps_at_volume_max() -> None:
    """0.129 floors to 0.12 (never 0.13), 0.130 stays 0.13, and volume_max caps."""
    cfg = _make_config()
    spec = _symbol_spec()

    # 10,320 * 0.50% = $51.60 -> $25.80/leg / 200 = 0.129 -> MUST floor to 0.12.
    plan_90 = _order_plan(mode="swing", r_distance=0.00200, score_total=90.0)
    res_floor = approve(plan_90, _account(equity=10_320.0), (), (), spec, cfg)
    assert isinstance(res_floor, SizedOrderPlan)
    assert res_floor.lot_t1 == 0.12
    assert res_floor.lot_t2 == 0.12
    assert res_floor.risk_money == 48.0
    assert res_floor.risk_money < 51.60

    # 10,400 * 0.50% = $52.00 -> $26.00/leg / 200 = 0.130 -> exact step stays 0.13.
    res_exact = approve(plan_90, _account(equity=10_400.0), (), (), spec, cfg)
    assert isinstance(res_exact, SizedOrderPlan)
    assert res_exact.lot_t1 == 0.13
    assert res_exact.lot_t2 == 0.13
    assert res_exact.risk_money == 52.0
    assert res_exact.total_risk_pct == 0.50

    # Scalp scaling: 16,000 * 0.25% = $40.00 -> $20.00/leg / 200 = 0.10.
    plan_scalp_90 = _order_plan(mode="scalp", r_distance=0.00200, score_total=90.0)
    res_scalp = approve(plan_scalp_90, _account(equity=16_000.0), (), (), spec, cfg)
    assert isinstance(res_scalp, SizedOrderPlan)
    assert res_scalp.lot_t1 == 0.10
    assert res_scalp.lot_t2 == 0.10
    assert res_scalp.risk_money == 40.0
    assert res_scalp.total_risk_pct == 0.25

    # volume_max capping (also floored to volume_step if non-multiple).
    capped_spec = _symbol_spec(volume_max=0.105, volume_step=0.01)
    res_capped = approve(plan_90, _account(equity=10_400.0), (), (), capped_spec, cfg)
    assert isinstance(res_capped, SizedOrderPlan)
    assert res_capped.lot_t1 == 0.10
    assert res_capped.lot_t2 == 0.10
    assert res_capped.risk_money == 40.0


# ---------------------------------------------------------------------------
# 5. Risk — LOT_TOO_SMALL Guard
# ---------------------------------------------------------------------------


def test_risk_rejects_lot_too_small_without_rounding_up() -> None:
    """raw_lot=0.009 < 0.01 returns LOT_TOO_SMALL instead of rounding up to 0.01."""
    cfg = _make_config()
    plan = _order_plan(mode="swing", r_distance=0.00200, score_total=90.0)
    # 720 * 0.50% = $3.60 -> $1.80/leg / 200 = 0.009 < 0.01.
    res = approve(plan, _account(equity=720.0, utc_day_start_equity=720.0), (), (), _symbol_spec(), cfg)
    assert res == Reject("EUR_USD", "swing", THURSDAY_UTC, "LOT_TOO_SMALL", score=plan.score)

    # Zero equity also rejects cleanly as LOT_TOO_SMALL.
    res_zero = approve(plan, _account(equity=0.0, utc_day_start_equity=10_000.0), (), (), _symbol_spec(), cfg)
    assert res_zero == Reject("EUR_USD", "swing", THURSDAY_UTC, "LOT_TOO_SMALL", score=plan.score)


# ---------------------------------------------------------------------------
# 6. Risk — Exposure & Currency Caps
# ---------------------------------------------------------------------------


def test_risk_max_open_risk_cap_boundary() -> None:
    """MAX_OPEN_RISK_CAP passes at exact 1.50% and rejects above 1.50%."""
    cfg = _make_config()
    plan = _order_plan(mode="scalp", r_distance=0.00200, score_total=90.0)  # target_risk_pct = 0.25%
    acc = _account(equity=16_000.0, utc_day_start_equity=16_000.0)
    spec = _symbol_spec()

    open_pos = (_open_trade("id_1", pair="GBP_JPY", risk_pct=0.50),)
    pending_exact = (_pending_order("id_2", pair="AUD_CHF", risk_pct=0.75),)
    res_ok = approve(plan, acc, open_pos, pending_exact, spec, cfg)
    assert isinstance(res_ok, SizedOrderPlan)

    pending_over = (_pending_order("id_2", pair="AUD_CHF", risk_pct=0.76),)
    res_reject = approve(plan, acc, open_pos, pending_over, spec, cfg)
    assert res_reject == Reject(
        "EUR_USD",
        "scalp",
        THURSDAY_UTC,
        "MAX_OPEN_RISK_CAP",
        score=plan.score,
    )


def test_risk_currency_overlap_cap_blocks_and_allows_correctly() -> None:
    """CURRENCY_CAP blocks when 2 active/pending ideas share base or quote currency."""
    cfg = _make_config()
    plan_eurusd = _order_plan(pair="EUR_USD", mode="scalp", score_total=90.0)
    acc = _account(equity=16_000.0, utc_day_start_equity=16_000.0)
    spec_eurusd = _symbol_spec(pair="EUR_USD")

    # GBP_USD open + USD_JPY pending -> 2 USD ideas -> blocks EUR_USD.
    res_blocked = approve(
        plan_eurusd,
        acc,
        (_open_trade("id_1", pair="GBP_USD", risk_pct=0.25),),
        (_pending_order("id_2", pair="USD_JPY", risk_pct=0.25),),
        spec_eurusd,
        cfg,
    )
    assert res_blocked == Reject(
        "EUR_USD",
        "scalp",
        THURSDAY_UTC,
        "CURRENCY_CAP",
        score=plan_eurusd.score,
    )

    # 1 GBP_USD + 1 AUD_JPY -> only 1 USD -> allows EUR_USD.
    res_allowed_1 = approve(
        plan_eurusd,
        acc,
        (_open_trade("id_1", pair="GBP_USD", risk_pct=0.25),),
        (_pending_order("id_2", pair="AUD_JPY", risk_pct=0.25),),
        spec_eurusd,
        cfg,
    )
    assert isinstance(res_allowed_1, SizedOrderPlan)

    # Non-overlapping EUR_GBP + AUD_JPY -> allows USD_CHF (also test 6-letter pair format!).
    plan_usdchf = _order_plan(pair="USDCHF", mode="scalp", score_total=90.0)
    res_allowed_2 = approve(
        plan_usdchf,
        acc,
        (_open_trade("id_1", pair="EURGBP", risk_pct=0.25),),
        (_pending_order("id_2", pair="AUDJPY", risk_pct=0.25),),
        _symbol_spec(pair="USDCHF"),
        cfg,
    )
    assert isinstance(res_allowed_2, SizedOrderPlan)


# ---------------------------------------------------------------------------
# 7. Risk — Daily Loss Cap
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("realized", "floating", "want_blocked"),
    [
        (-100.0, -50.0, True),   # -1.0% + -0.5% = -1.5% -> halted
        (-150.0, 80.0, True),    # -1.5% + +0.8% -> STILL halted (positive floating ignored)
        (-50.0, -90.0, False),   # -0.5% + -0.9% = -1.4% -> allowed
        (50.0, -200.0, True),    # +0.5% + -2.0% = -1.5% -> halted
    ],
)
def test_risk_daily_loss_cap_realized_plus_non_positive_floating(
    realized: float,
    floating: float,
    want_blocked: bool,
) -> None:
    """Daily loss cap counts realized + min(0, floating) against utc_day_start_equity."""
    cfg = _make_config()
    plan = _order_plan(mode="swing", score_total=90.0)
    acc = _account(
        equity=10_000.0 + realized + floating,
        utc_day_start_equity=10_000.0,
        realized_pnl_utc_today=realized,
        floating_pnl=floating,
    )
    res = approve(plan, acc, (), (), _symbol_spec(), cfg)

    if want_blocked:
        assert res == Reject("EUR_USD", "swing", THURSDAY_UTC, "DAILY_LOSS_CAP", score=plan.score)
    else:
        assert isinstance(res, SizedOrderPlan)


# ---------------------------------------------------------------------------
# 8. Risk — Spread Cap, Score Threshold, & Input Validation
# ---------------------------------------------------------------------------


def test_risk_spread_cap_from_raw_metrics_and_live_spread_override() -> None:
    """Spread cap checks derived spread_r_ratio or explicit live_spread override."""
    cfg = _make_config()
    acc = _account(equity=10_000.0)
    spec = _symbol_spec()

    # Exact 1.5 pips (0.00015 / 0.00200 = 0.075) passes.
    plan_ok = _order_plan(r_distance=0.00200, spread_r_ratio=0.075)
    assert isinstance(approve(plan_ok, acc, (), (), spec, cfg), SizedOrderPlan)

    # > 1.5 pips (0.000151 / 0.00200 = 0.0755) rejects.
    plan_wide = _order_plan(r_distance=0.00200, spread_r_ratio=0.0755)
    assert approve(plan_wide, acc, (), (), spec, cfg) == Reject(
        "EUR_USD",
        "swing",
        THURSDAY_UTC,
        "SPREAD_TOO_WIDE",
        score=plan_wide.score,
    )

    # live_spread overrides wide raw_metrics (and even missing raw_metrics).
    plan_missing_metric = _order_plan(r_distance=0.00200, spread_r_ratio=None)
    assert isinstance(
        approve(plan_wide, acc, (), (), spec, cfg, live_spread=0.00015),
        SizedOrderPlan,
    )
    assert isinstance(
        approve(plan_missing_metric, acc, (), (), spec, cfg, live_spread=0.00010),
        SizedOrderPlan,
    )
    assert approve(plan_ok, acc, (), (), spec, cfg, live_spread=0.00016) == Reject(
        "EUR_USD",
        "swing",
        THURSDAY_UTC,
        "SPREAD_TOO_WIDE",
        score=plan_ok.score,
    )


def test_risk_score_threshold_and_gate_priority() -> None:
    """Risk gates evaluate in strict order 1 -> 2 -> 3 -> 4 -> 5 -> 6."""
    cfg = _make_config()
    spec = _symbol_spec()
    wide_plan = _order_plan(score_total=69.9, spread_r_ratio=0.20)
    halted_acc = _account(
        equity=8_500.0,
        utc_day_start_equity=10_000.0,
        realized_pnl_utc_today=-200.0,
    )
    two_usd_open = (
        _open_trade("id_1", pair="GBP_USD", risk_pct=0.70),
        _open_trade("id_2", pair="USD_JPY", risk_pct=0.70),
    )

    # Gate 1 (SCORE_BELOW_THRESHOLD) beats Gate 2..6.
    assert approve(wide_plan, halted_acc, two_usd_open, (), spec, cfg) == Reject(
        "EUR_USD",
        "swing",
        THURSDAY_UTC,
        "SCORE_BELOW_THRESHOLD",
        score=wide_plan.score,
    )

    # Gate 2 (SPREAD_TOO_WIDE) beats Gate 3..6.
    plan_wide_only = _order_plan(score_total=90.0, spread_r_ratio=0.20)
    assert approve(plan_wide_only, halted_acc, two_usd_open, (), spec, cfg) == Reject(
        "EUR_USD",
        "swing",
        THURSDAY_UTC,
        "SPREAD_TOO_WIDE",
        score=plan_wide_only.score,
    )

    # Gate 3 (DAILY_LOSS_CAP) beats Gate 4..6.
    plan_ok = _order_plan(score_total=90.0, spread_r_ratio=0.05)
    assert approve(plan_ok, halted_acc, two_usd_open, (), spec, cfg) == Reject(
        "EUR_USD",
        "swing",
        THURSDAY_UTC,
        "DAILY_LOSS_CAP",
        score=plan_ok.score,
    )

    # Gate 4 (CURRENCY_CAP) beats Gate 5..6.
    ok_acc = _account(equity=100.0, utc_day_start_equity=100.0)
    assert approve(plan_ok, ok_acc, two_usd_open, (), spec, cfg) == Reject(
        "EUR_USD",
        "swing",
        THURSDAY_UTC,
        "CURRENCY_CAP",
        score=plan_ok.score,
    )

    # Gate 5 (MAX_OPEN_RISK_CAP) beats Gate 6 (LOT_TOO_SMALL on tiny equity=100).
    non_overlapping_high_risk = (_open_trade("id_3", pair="AUD_CHF", risk_pct=1.40),)
    assert approve(plan_ok, ok_acc, non_overlapping_high_risk, (), spec, cfg) == Reject(
        "EUR_USD",
        "swing",
        THURSDAY_UTC,
        "MAX_OPEN_RISK_CAP",
        score=plan_ok.score,
    )


def test_risk_respects_custom_tick_value_and_volume_step() -> None:
    """Lot sizing scales with arbitrary tick_value, pip_size, volume_step, and volume_min."""
    cfg = _make_config()
    # Non-EURUSD spec: tick_size=0.001, tick_value=2.0, pip_size=0.01, step=0.05, min=0.10.
    jpy_spec = _symbol_spec(
        pair="AUD_JPY",
        tick_size=0.001,
        tick_value=2.0,
        pip_size=0.01,
        volume_min=0.10,
        volume_step=0.05,
        volume_max=10.0,
    )
    # R = 0.250 (25 pips = 250 ticks) -> loss_per_lot = 250 * 2.0 = 500.0.
    # Equity = 25,000, Swing score 90 (0.50%) -> $125 total -> $62.5/leg -> raw = 0.125 -> floor 0.10.
    plan = _order_plan(
        pair="AUD_JPY",
        mode="swing",
        entry=95.500,
        stop=95.250,
        t1=95.875,
        t2=96.250,
        r_distance=0.250,
        score_total=90.0,
        spread_r_ratio=0.04,  # 0.04 * 0.250 = 0.010 = 1.0 pip <= 1.5 pips
    )
    res = approve(plan, _account(equity=25_000.0, utc_day_start_equity=25_000.0), (), (), jpy_spec, cfg)
    assert isinstance(res, SizedOrderPlan)
    assert res.lot_t1 == 0.10
    assert res.lot_t2 == 0.10
    assert res.risk_money == 100.0
    assert res.total_risk_pct == 0.40

    # With equity = 18,000 -> $90 total -> $45/leg -> raw = 0.09 -> floor 0.05 < volume_min 0.10.
    res_small = approve(
        plan,
        _account(equity=18_000.0, utc_day_start_equity=18_000.0),
        (),
        (),
        jpy_spec,
        cfg,
    )
    assert res_small == Reject(
        "AUD_JPY",
        "swing",
        THURSDAY_UTC,
        "LOT_TOO_SMALL",
        score=plan.score,
    )


def test_lifecycle_deterministic_order_and_single_action_per_idea_id() -> None:
    """check_exits emits open_trades then pending_orders in order, max 1 per idea_id."""
    cfg = _make_config()
    frozen = BrainState(is_frozen=True)
    snap = _snapshot(pair="EUR_USD", mode="scalp", now_utc=THURSDAY_UTC, m1_bars=())

    trades = (
        _open_trade("t1", bars_held=48),
        _open_trade("t1", bars_held=49),
        _open_trade("t2", bars_held=48),
    )
    orders = (
        _pending_order("o1", bars_elapsed=12),
        _pending_order("o2", bars_elapsed=12),
        _pending_order("o1", bars_elapsed=13),
    )
    assert check_exits(trades, orders, snap, frozen, cfg) == (
        LifecycleAction("t1", "close_market", "MAX_HOLD"),
        LifecycleAction("t2", "close_market", "MAX_HOLD"),
        LifecycleAction("o1", "cancel_limit", "LIMIT_TTL_EXPIRED"),
        LifecycleAction("o2", "cancel_limit", "LIMIT_TTL_EXPIRED"),
    )


def test_risk_input_validation_errors() -> None:
    """Mismatched pair, duplicate idea_id, invalid pairs, and bad spread raise ValueError."""
    cfg = _make_config()
    acc = _account()
    spec = _symbol_spec(pair="EUR_USD")
    plan = _order_plan(pair="EUR_USD")

    # Pair mismatch with symbol_spec.
    with pytest.raises(ValueError):
        approve(plan, acc, (), (), _symbol_spec(pair="GBP_USD"), cfg)

    # Duplicate idea_id across open_positions and pending_orders.
    with pytest.raises(ValueError):
        approve(
            plan,
            acc,
            (_open_trade("dup_id", pair="GBP_JPY"),),
            (_pending_order("dup_id", pair="AUD_CHF"),),
            spec,
            cfg,
        )

    # Duplicate idea_id within open_positions.
    with pytest.raises(ValueError):
        approve(
            plan,
            acc,
            (_open_trade("dup_open", pair="GBP_JPY"), _open_trade("dup_open", pair="AUD_CHF")),
            (),
            spec,
            cfg,
        )

    # Invalid pair formats.
    for bad_pair in ("EUR/USD", "EUR_US", "USD", "EUR_USD_JPY", "123456", ""):
        bad_plan = _order_plan(pair=bad_pair)
        with pytest.raises(ValueError):
            approve(bad_plan, acc, (), (), _symbol_spec(pair=bad_pair), cfg)

    # Missing spread_r_ratio without live_spread.
    no_metric_plan = _order_plan(spread_r_ratio=None)
    with pytest.raises(ValueError):
        approve(no_metric_plan, acc, (), (), spec, cfg)

    # Invalid live_spread values.
    for bad_spread in (-0.0001, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            approve(plan, acc, (), (), spec, cfg, live_spread=bad_spread)
