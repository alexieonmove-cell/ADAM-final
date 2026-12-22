"""Offline TDD tests for isolated ``core.v71_candidate`` (causal, IEEE-754, boundaries)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from core.types import Bar, OrderPlan, Reject, ScoreResult
from core.v71_candidate import (
    SCALP_MAX_SPREAD_PIPS,
    SCALP_MAX_SPREAD_RATIO,
    SWING_MAX_SPREAD_PIPS,
    build_v71_scalp_config,
    classify_htf_trend_d1_poc,
    filter_v71_decision,
    precompute_htf_trend_state,
    v71_session_allows,
)
from execution.oanda_download import DEFAULT_CONFIG_PATH
from tools.replay import load_config


def _make_m1_bars(
    start_utc: datetime,
    count: int,
    *,
    base_price: float = 1.1000,
    drift_per_bar: float = 0.0,
    half_range: float = 0.0002,
) -> tuple[Bar, ...]:
    out: list[Bar] = []
    for i in range(count):
        ot = start_utc + timedelta(minutes=i)
        ct = ot + timedelta(minutes=1)
        mid = base_price + i * drift_per_bar
        bo = mid
        bc = mid + drift_per_bar * 0.5
        out.append(
            Bar(
                open_time_utc=ot,
                close_time_utc=ct,
                open=bo,
                high=max(bo, bc) + half_range,
                low=min(bo, bc) - half_range,
                close=bc,
                volume=100,
            )
        )
    return tuple(out)


def _plan(
    *,
    pair: str = "EUR_USD",
    mode: str = "swing",
    setup: str = "rejection",
    side: str = "long",
    bar_close_utc: datetime,
    entry: float = 1.1000,
    stop: float = 1.0980,
) -> OrderPlan:
    sign = 1.0 if side == "long" else -1.0
    r = abs(entry - stop)
    return OrderPlan(
        pair=pair,
        mode=mode,  # type: ignore[arg-type]
        setup=setup,  # type: ignore[arg-type]
        side=side,  # type: ignore[arg-type]
        edge="val" if side == "long" else "vah",
        order_type="market" if setup == "rejection" else "limit",
        bar_close_utc=bar_close_utc,
        entry=entry,
        stop=stop,
        t1=entry + sign * 1.5 * r,
        t2=entry + sign * 3.0 * r,
        r_distance=r,
        score=ScoreResult(
            total=80.0,
            factors=(("value", 1.0),),
            weighted_points=(("value", 80.0),),
            raw_metrics=(("rel_volume", 1.2),),
        ),
        limit_ttl_bars=None if setup == "rejection" else 16,
    )


def _cfg() -> dict[str, Any]:
    return load_config(DEFAULT_CONFIG_PATH)


def test_session_boundaries_exact() -> None:
    """Swing [00:00, 16:00) UTC; Scalp [07:00, 16:30] UTC inclusive."""
    assert v71_session_allows("swing", datetime(2025, 1, 6, 0, 0, tzinfo=UTC)) is True
    assert v71_session_allows("swing", datetime(2025, 1, 6, 15, 45, tzinfo=UTC)) is True
    assert v71_session_allows("swing", datetime(2025, 1, 6, 16, 0, tzinfo=UTC)) is False
    assert v71_session_allows("swing", datetime(2025, 1, 6, 23, 45, tzinfo=UTC)) is False

    assert v71_session_allows("scalp", datetime(2025, 1, 6, 6, 45, tzinfo=UTC)) is False
    assert v71_session_allows("scalp", datetime(2025, 1, 6, 7, 0, tzinfo=UTC)) is True
    assert v71_session_allows("scalp", datetime(2025, 1, 6, 16, 30, tzinfo=UTC)) is True
    assert v71_session_allows("scalp", datetime(2025, 1, 6, 16, 45, tzinfo=UTC)) is False


def test_ieee754_usdjpy_spread_boundaries_match_core_risk() -> None:
    """Exact USD_JPY 1.5p / 2.0p spreads with IEEE-754 ulp noise must pass like core.risk."""
    t_sw = datetime(2025, 3, 13, 12, 15, tzinfo=UTC)
    sw_plan = _plan(pair="USD_JPY", mode="swing", side="short", bar_close_utc=t_sw, entry=148.000, stop=148.300)
    # 1.5p noise from real USD_JPY OANDA subtraction (0.01500000000001478 <= 0.015 + 1e-12)
    assert isinstance(
        filter_v71_decision(sw_plan, spread=0.01500000000001478, pip_size=0.01, trend="DOWN"),
        OrderPlan,
    )
    # Clearly above 1.5p + EPS -> rejected
    rej_sw = filter_v71_decision(sw_plan, spread=0.015000001, pip_size=0.01, trend="DOWN")
    assert isinstance(rej_sw, Reject) and rej_sw.reason == "SPREAD_TOO_WIDE"

    t_sc = datetime(2025, 3, 13, 10, 0, tzinfo=UTC)
    sc_plan = _plan(pair="USD_JPY", mode="scalp", side="long", bar_close_utc=t_sc, entry=148.000, stop=147.800)  # 20p SL
    # Exact 2.0p noise (2.0/20 = 0.10 <= 0.12)
    assert isinstance(
        filter_v71_decision(sc_plan, spread=0.02000000000001478, pip_size=0.01, trend="DOWN"),
        OrderPlan,
    )
    # Above 2.0p + EPS -> rejected
    rej_sc_sp = filter_v71_decision(sc_plan, spread=0.020000001, pip_size=0.01, trend="UP")
    assert isinstance(rej_sc_sp, Reject) and rej_sc_sp.reason == "SPREAD_TOO_WIDE"
    # Tight 15p SL with 2.0p spread -> ratio 0.1333 > 0.12 -> rejected
    sc_tight = _plan(pair="USD_JPY", mode="scalp", side="long", bar_close_utc=t_sc, entry=148.000, stop=147.850)
    rej_sc_rat = filter_v71_decision(sc_tight, spread=0.020, pip_size=0.01, trend="UP")
    assert isinstance(rej_sc_rat, Reject) and rej_sc_rat.reason == "COST_RATIO"
    assert SWING_MAX_SPREAD_PIPS == pytest.approx(1.5)
    assert SCALP_MAX_SPREAD_PIPS == pytest.approx(2.0)
    assert SCALP_MAX_SPREAD_RATIO == pytest.approx(0.12)


def test_zero_lookahead_perturbation_and_setup_trend_gates() -> None:
    """Mutating bars strictly > bar_close_utc never alters trend or filtered decisions."""
    start = datetime(2025, 1, 6, 0, 0, tzinfo=UTC)
    # 60 H4 bars = 240h = 14,400 M1 bars (>50 H4 bars for EMA50 + >96 M30 brackets)
    hist_up = _make_m1_bars(start, 14_400, base_price=1.1000, drift_per_bar=0.000002, half_range=0.0002)
    cutoff = start + timedelta(minutes=14_400)
    fut_flat = _make_m1_bars(cutoff, 480, base_price=1.1288, drift_per_bar=0.0, half_range=0.0002)
    fut_crash = _make_m1_bars(cutoff, 480, base_price=0.8500, drift_per_bar=-0.0005, half_range=0.0050)

    state_a = precompute_htf_trend_state(hist_up + fut_flat, bin_atr_div=8, tick_size=0.00001)
    state_b = precompute_htf_trend_state(hist_up + fut_crash, bin_atr_div=8, tick_size=0.00001)

    tr_a = classify_htf_trend_d1_poc(state_a, cutoff)
    tr_b = classify_htf_trend_d1_poc(state_b, cutoff)
    assert tr_a == tr_b
    assert tr_a == "UP"

    # Swing at 10:00 UTC strictly before cutoff: long allowed, short blocked, acceptance dropped
    t_eval = datetime(2025, 1, 15, 10, 0, tzinfo=UTC)
    assert classify_htf_trend_d1_poc(state_a, t_eval) == classify_htf_trend_d1_poc(state_b, t_eval)
    p_long = _plan(mode="swing", setup="rejection", side="long", bar_close_utc=t_eval)
    p_short = _plan(mode="swing", setup="rejection", side="short", bar_close_utc=t_eval)
    p_acc = _plan(mode="swing", setup="acceptance", side="long", bar_close_utc=t_eval)

    assert isinstance(filter_v71_decision(p_long, spread=0.00012, pip_size=0.0001, trend="UP"), OrderPlan)
    assert isinstance(filter_v71_decision(p_long, spread=0.00012, pip_size=0.0001, trend="NEUTRAL"), OrderPlan)
    r_ct = filter_v71_decision(p_short, spread=0.00012, pip_size=0.0001, trend="UP")
    assert isinstance(r_ct, Reject) and r_ct.reason == "COUNTER_TREND"
    r_acc = filter_v71_decision(p_acc, spread=0.00012, pip_size=0.0001, trend="UP")
    assert isinstance(r_acc, Reject) and r_acc.reason == "ACCEPT_DROPPED"

    # Scalp drops acceptance, allows rejection even in opposite trend ("RAW")
    sc_short = _plan(mode="scalp", setup="rejection", side="short", bar_close_utc=t_eval)
    sc_acc = _plan(mode="scalp", setup="acceptance", side="long", bar_close_utc=t_eval)
    assert isinstance(filter_v71_decision(sc_short, spread=0.00012, pip_size=0.0001, trend="UP"), OrderPlan)
    r_sc_acc = filter_v71_decision(sc_acc, spread=0.00012, pip_size=0.0001, trend="UP")
    assert isinstance(r_sc_acc, Reject) and r_sc_acc.reason == "ACCEPT_DROPPED"


def test_build_v71_scalp_config_does_not_mutate_base() -> None:
    base = _cfg()
    orig_tf = base["scalp"]["decision_tf_min"]
    orig_wb = base["scalp"]["window_bars"]
    orig_sp = base["risk"]["max_spread_pips"]
    v71_cfg = build_v71_scalp_config(base)
    assert base["scalp"]["decision_tf_min"] == orig_tf
    assert base["scalp"]["window_bars"] == orig_wb
    assert base["risk"]["max_spread_pips"] == orig_sp
    assert v71_cfg["scalp"]["decision_tf_min"] == 15
    assert v71_cfg["scalp"]["window_bars"] == 48
    assert v71_cfg["scalp"]["accept_tf_min"] == 60
    assert v71_cfg["scalp"]["accept_limit_ttl_bars"] == 8
    assert v71_cfg["scalp"]["max_hold_bars"] == 32
    assert v71_cfg["risk"]["max_spread_pips"] == pytest.approx(2.0)
