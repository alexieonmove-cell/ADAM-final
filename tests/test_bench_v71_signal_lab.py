"""Offline causal/zero-lookahead TDD tests for Stage 2B-2b signal-edge lab."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
import math
from typing import Any

import pytest

from core.types import OrderPlan, Reject, ScoreResult
from execution.oanda_download import DEFAULT_CONFIG_PATH, M1BidAskBar
from tools.backtest import DecisionStep, DecisionStream, compute_config_hash
from tools.bench_v71_signal_lab import (
    Part1Spec,
    apply_part1_transform,
    build_p1_config,
    build_p2_decision_stream,
    compute_ema_series,
    precompute_htf_trend_cache,
    transform_true_accept_moc,
    trend_at_bar_close,
)
from tools.replay import load_config


def _make_m1_series(
    start_utc: datetime,
    count: int,
    *,
    base_price: float = 1.1000,
    drift_per_bar: float = 0.0,
    half_range: float = 0.0002,
    spread: float = 0.00010,
    overrides: dict[int, tuple[float, float, float, float]] | None = None,
) -> tuple[M1BidAskBar, ...]:
    ov = overrides or {}
    bars: list[M1BidAskBar] = []
    for i in range(count):
        ot = start_utc + timedelta(minutes=i)
        ct = ot + timedelta(minutes=1)
        if i in ov:
            bo, bh, bl, bc = ov[i]
        else:
            mid = base_price + i * drift_per_bar
            bo = mid
            bc = mid + drift_per_bar * 0.5
            bh = max(bo, bc) + half_range
            bl = min(bo, bc) - half_range
        bars.append(
            M1BidAskBar(
                open_time_utc=ot,
                close_time_utc=ct,
                bid_o=bo,
                bid_h=bh,
                bid_l=bl,
                bid_c=bc,
                ask_o=bo + spread,
                ask_h=bh + spread,
                ask_l=bl + spread,
                ask_c=bc + spread,
                volume=100,
            )
        )
    return tuple(bars)


def _plan(
    *,
    setup: str,
    side: str,
    bar_close_utc: datetime,
    entry: float = 1.1000,
    stop: float = 1.0980,
    t1: float = 1.1030,
    t2: float = 1.1060,
    order_type: str = "limit",
) -> OrderPlan:
    return OrderPlan(
        pair="EUR_USD",
        mode="swing",
        setup=setup,  # type: ignore[arg-type]
        side=side,  # type: ignore[arg-type]
        edge="vah" if side == "long" and setup == "acceptance" else "val",
        order_type=order_type,  # type: ignore[arg-type]
        bar_close_utc=bar_close_utc,
        entry=entry,
        stop=stop,
        t1=t1,
        t2=t2,
        r_distance=abs(entry - stop),
        score=ScoreResult(
            total=80.0,
            factors=(("value", 1.0),),
            weighted_points=(("value", 80.0),),
            raw_metrics=(("rel_volume", 1.2),),
        ),
        limit_ttl_bars=16 if order_type == "limit" else None,
    )


def _cfg() -> dict[str, Any]:
    return load_config(DEFAULT_CONFIG_PATH)


def test_ema_series_exact_seed_and_recurrence() -> None:
    vals = [1.0, 2.0, 3.0, 4.0, 5.0]
    ema = compute_ema_series(vals, period=3)
    assert ema[0] is None and ema[1] is None
    assert ema[2] == pytest.approx(2.0)  # SMA(1,2,3)
    k = 2.0 / 4.0
    exp3 = k * 4.0 + (1.0 - k) * 2.0
    exp4 = k * 5.0 + (1.0 - k) * exp3
    assert ema[3] == pytest.approx(exp3)
    assert ema[4] == pytest.approx(exp4)


def test_htf_trend_zero_lookahead_perturbation() -> None:
    """Mutating future M1 bars must never alter HTF trend or TPO POC direction."""
    start = datetime(2025, 1, 6, 0, 0, tzinfo=UTC)
    # 60 H1 bars = 3600 minutes (>50 H1 bars for EMA50 + >24 M30 brackets for 6h vs prior 6h)
    up_hist = _make_m1_series(start, 3600, base_price=1.1000, drift_per_bar=0.00001, half_range=0.0002)
    cutoff = start + timedelta(minutes=3600)
    fut_flat = _make_m1_series(cutoff, 300, base_price=1.1360, drift_per_bar=0.0, half_range=0.0002)
    fut_crash = _make_m1_series(cutoff, 300, base_price=0.9000, drift_per_bar=-0.0005, half_range=0.0050)

    c1 = precompute_htf_trend_cache(up_hist + fut_flat, htf_minutes=60, poc_window_brackets=12, bin_atr_div=8, tick_size=0.00001)
    c2 = precompute_htf_trend_cache(up_hist + fut_crash, htf_minutes=60, poc_window_brackets=12, bin_atr_div=8, tick_size=0.00001)
    t1 = trend_at_bar_close(c1, cutoff)
    t2 = trend_at_bar_close(c2, cutoff)
    assert t1 == t2
    assert t1 == "UP"

    down_hist = _make_m1_series(start, 3600, base_price=1.2000, drift_per_bar=-0.00001, half_range=0.0002)
    cd = precompute_htf_trend_cache(down_hist, htf_minutes=60, poc_window_brackets=12, bin_atr_div=8, tick_size=0.00001)
    assert trend_at_bar_close(cd, cutoff) == "DOWN"


def test_true_accept_moc_keeps_gt50_runaway_and_skips_only_crossed_sl() -> None:
    bar_t = datetime(2025, 1, 6, 10, 15, tzinfo=UTC)
    plan = _plan(setup="acceptance", side="long", bar_close_utc=bar_t, entry=1.1000, stop=1.0980, t1=1.1030, t2=1.1060)
    # At ask_c=1.1060 (200% past T1!), A3 skipped it, but S1 MUST keep it and re-anchor 1.5R / 3.0R!
    moc = transform_true_accept_moc(plan, bid_c=1.1058, ask_c=1.1060)
    assert isinstance(moc, OrderPlan)
    assert moc.order_type == "market"
    assert moc.limit_ttl_bars is None
    assert math.isclose(moc.entry, 1.1060, abs_tol=1e-9)
    assert math.isclose(moc.r_distance, 0.0080, abs_tol=1e-9)
    assert math.isclose(moc.t1, 1.1060 + 1.5 * 0.0080, abs_tol=1e-9)
    assert math.isclose(moc.t2, 1.1060 + 3.0 * 0.0080, abs_tol=1e-9)

    # Already crossed SL -> skipped
    assert transform_true_accept_moc(plan, bid_c=1.0977, ask_c=1.0979) is None


def test_s1b_spread_unlock_applies_only_to_acceptances_and_s2_trend_gates() -> None:
    cfg = _cfg()
    start = datetime(2025, 1, 6, 10, 0, tzinfo=UTC)
    t_sig = start + timedelta(minutes=15)
    # Spread = 1.9p (> 1.5p, <= 2.5p)
    bars = _make_m1_series(start, 60, base_price=1.1020, half_range=0.0002, spread=0.00019)
    rej = _plan(setup="rejection", side="long", order_type="market", bar_close_utc=t_sig, entry=1.1020, stop=1.1000, t1=1.1050, t2=1.1080)
    acc = _plan(setup="acceptance", side="long", order_type="limit", bar_close_utc=t_sig + timedelta(minutes=15), entry=1.1000, stop=1.0980, t1=1.1030, t2=1.1060)
    stream = DecisionStream(
        config_hash=compute_config_hash(cfg),
        pair="EUR_USD",
        modes=("swing",),
        start_date=date(2025, 1, 6),
        end_date=date(2025, 1, 6),
        tick_size=0.00001,
        pip_size=0.0001,
        m1_count=len(bars),
        steps=(
            DecisionStep("swing", t_sig, 0.00019, True, rej),
            DecisionStep("swing", t_sig + timedelta(minutes=15), 0.00019, True, acc),
        ),
    )

    out_s1b, eff_cfg = apply_part1_transform(
        stream,
        bars,
        cfg,
        Part1Spec(name="S1b", session_gate=True, true_accept_moc=True, accept_spread_cap_pips=2.5, accept_max_spread_ratio=0.12),
    )
    assert eff_cfg["risk"]["max_spread_pips"] == pytest.approx(2.5)
    assert isinstance(out_s1b.steps[0].decision, Reject)
    assert out_s1b.steps[0].decision.reason == "SPREAD_TOO_WIDE_REJ"
    assert isinstance(out_s1b.steps[1].decision, OrderPlan)
    assert out_s1b.steps[1].decision.order_type == "market"

    # Strict trend pullback: UP allows long rejection, blocks short rejection
    trend_up = {t_sig: "UP", t_sig + timedelta(minutes=15): "DOWN"}
    out_s2b, _ = apply_part1_transform(
        DecisionStream(
            compute_config_hash(cfg), "EUR_USD", ("swing",), date(2025, 1, 6), date(2025, 1, 6), 0.00001, 0.0001, len(bars),
            (
                DecisionStep("swing", t_sig, 0.00010, True, rej),
                DecisionStep("swing", t_sig + timedelta(minutes=15), 0.00010, True, rej),
            ),
        ),
        bars,
        cfg,
        Part1Spec(name="S2b", session_gate=True, rejection_trend_mode="strict"),
        trend_override=trend_up,
    )
    assert isinstance(out_s2b.steps[0].decision, OrderPlan)
    assert isinstance(out_s2b.steps[1].decision, Reject)


def test_p1_config_builder_does_not_mutate_base_config() -> None:
    base = _cfg()
    orig_tf = base["scalp"]["decision_tf_min"]
    orig_wb = base["scalp"]["window_bars"]
    p1 = build_p1_config(base, window_bars=48, max_spread_pips=2.0)
    assert base["scalp"]["decision_tf_min"] == orig_tf
    assert base["scalp"]["window_bars"] == orig_wb
    assert p1["scalp"]["decision_tf_min"] == 15
    assert p1["scalp"]["window_bars"] == 48
    assert p1["scalp"]["accept_tf_min"] == 60
    assert p1["risk"]["max_spread_pips"] == pytest.approx(2.0)


def test_p2_decision_stream_zero_lookahead_and_signal_generation() -> None:
    """P2 stream emits identical signals <= cutoff regardless of mutated future bars."""
    cfg = _cfg()
    start = datetime(2025, 1, 6, 0, 0, tzinfo=UTC)
    # 70 hours of steady uptrend (~4200 min) for H1 EMA50 + 6h vs prior 6h TPO
    base_bars = _make_m1_series(start, 4200, base_price=1.1000, drift_per_bar=0.000005, half_range=0.0003, spread=0.00010)
    # Craft a clean bullish breakout bar right at minute 4200..4215 closing well above recent VAH with strong body
    end_p = base_bars[-1].bid_c
    bo_overrides: dict[int, tuple[float, float, float, float]] = {}
    for m in range(15):
        o = end_p - 0.0001 + m * 0.00012
        c = o + 0.00011
        bo_overrides[4200 + m] = (o, c + 0.00002, o - 0.00002, c)
    bo_bar = _make_m1_series(start, 4215, base_price=1.1000, drift_per_bar=0.000005, half_range=0.0003, spread=0.00010, overrides=bo_overrides)
    cutoff = start + timedelta(minutes=4215)
    fut_a = _make_m1_series(cutoff, 120, base_price=bo_bar[-1].bid_c, drift_per_bar=0.0, half_range=0.0002, spread=0.00010)
    fut_b = _make_m1_series(cutoff, 120, base_price=0.9500, drift_per_bar=-0.0004, half_range=0.0040, spread=0.00010)

    sa = build_p2_decision_stream(
        bo_bar + fut_a, "EUR_USD", "scalp", cfg,
        start_date=date(2025, 1, 6), end_date=date(2025, 1, 9),
        htf_minutes=60, poc_window_brackets=12, min_sl_pips=12.0,
        session_mode="00_16", max_spread_pips=2.0, max_spread_ratio=0.12,
    )
    sb = build_p2_decision_stream(
        bo_bar + fut_b, "EUR_USD", "scalp", cfg,
        start_date=date(2025, 1, 6), end_date=date(2025, 1, 9),
        htf_minutes=60, poc_window_brackets=12, min_sl_pips=12.0,
        session_mode="00_16", max_spread_pips=2.0, max_spread_ratio=0.12,
    )
    steps_a = [s for s in sa.steps if s.bar_close_utc <= cutoff]
    steps_b = [s for s in sb.steps if s.bar_close_utc <= cutoff]
    assert steps_a == steps_b
    # Every emitted OrderPlan must have valid R-anchored T1=1.5R and T2=3.0R and market entry
    for st in steps_a:
        if isinstance(st.decision, OrderPlan):
            p = st.decision
            assert p.order_type == "market"
            r = abs(p.entry - p.stop)
            sign = 1.0 if p.side == "long" else -1.0
            assert math.isclose(p.t1, p.entry + sign * 1.5 * r, abs_tol=1e-9)
            assert math.isclose(p.t2, p.entry + sign * 3.0 * r, abs_tol=1e-9)
