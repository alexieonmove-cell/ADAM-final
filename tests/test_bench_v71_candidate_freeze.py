"""Offline parity and causal unit tests for Stage 2B-2c candidate freeze."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from core.types import OrderPlan, Reject, ScoreResult
from execution.oanda_download import DEFAULT_CONFIG_PATH
from tools.backtest import DecisionStep, DecisionStream, TradeRecord, compute_config_hash
from tools.bench_v71_candidate_freeze import (
    FreezeCandidateSpec,
    apply_freeze_filter,
    quarter_bucket_for_date,
    select_best_candidate,
    FreezeCandidateResult,
)
from tools.replay import load_config


def _plan(
    *,
    pair: str = "EUR_USD",
    mode: str = "swing",
    setup: str = "rejection",
    side: str = "long",
    bar_close_utc: datetime,
    entry: float = 1.1000,
    stop: float = 1.0980,
    order_type: str = "market",
) -> OrderPlan:
    sign = 1.0 if side == "long" else -1.0
    r = abs(entry - stop)
    return OrderPlan(
        pair=pair,
        mode=mode,  # type: ignore[arg-type]
        setup=setup,  # type: ignore[arg-type]
        side=side,  # type: ignore[arg-type]
        edge="val" if side == "long" else "vah",
        order_type=order_type,  # type: ignore[arg-type]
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
        limit_ttl_bars=None if order_type == "market" else 16,
    )


def _cfg() -> dict[str, Any]:
    return load_config(DEFAULT_CONFIG_PATH)


def test_freeze_filter_rejection_only_spread_ratio_and_notrendfade() -> None:
    cfg = _cfg()
    t1 = datetime(2025, 1, 6, 10, 0, tzinfo=UTC)  # UP -> long allowed, short blocked
    t2 = datetime(2025, 1, 6, 10, 15, tzinfo=UTC)  # DOWN -> short allowed, long blocked
    t3 = datetime(2025, 1, 6, 10, 30, tzinfo=UTC)  # NEUTRAL -> both allowed
    t4 = datetime(2025, 1, 6, 16, 0, tzinfo=UTC)  # blocked by 00_16 session gate

    p_rej_long_t1 = _plan(setup="rejection", side="long", bar_close_utc=t1, entry=1.1000, stop=1.0980)  # 20p SL
    p_acc_long_t1 = _plan(setup="acceptance", side="long", order_type="limit", bar_close_utc=t1, entry=1.1000, stop=1.0980)
    p_rej_long_t2 = _plan(setup="rejection", side="long", bar_close_utc=t2, entry=1.1000, stop=1.0980)
    p_rej_tight_t3 = _plan(setup="rejection", side="short", bar_close_utc=t3, entry=1.1000, stop=1.0985)  # 15p SL, spread 1.9p -> 0.1267 > 0.12
    p_rej_late_t4 = _plan(setup="rejection", side="long", bar_close_utc=t4, entry=1.1000, stop=1.0980)

    stream = DecisionStream(
        config_hash=compute_config_hash(cfg),
        pair="EUR_USD",
        modes=("swing",),
        start_date=date(2025, 1, 6),
        end_date=date(2025, 1, 6),
        tick_size=0.00001,
        pip_size=0.0001,
        m1_count=100,
        steps=(
            DecisionStep("swing", t1, 0.00019, True, p_rej_long_t1),
            DecisionStep("swing", t1, 0.00019, True, p_acc_long_t1),
            DecisionStep("swing", t2, 0.00019, True, p_rej_long_t2),
            DecisionStep("swing", t3, 0.00019, True, p_rej_tight_t3),
            DecisionStep("swing", t4, 0.00012, True, p_rej_late_t4),
        ),
    )
    trends = {t1: "UP", t2: "DOWN", t3: "NEUTRAL", t4: "UP"}

    # 1) Rejection-only, 2.0p + ratio<=0.12, no-counter-trend-fade
    spec_rej = FreezeCandidateSpec(
        name="SWING_V71_REJ_2P0_RATIO",
        mode="swing",
        session_mode="00_16",
        max_spread_pips=2.0,
        max_spread_ratio=0.12,
        include_passive_accept=False,
        block_counter_trend=True,
    )
    out_rej, cfg_rej = apply_freeze_filter(stream, cfg, spec_rej, trend_override=trends)
    assert cfg_rej["risk"]["max_spread_pips"] == pytest.approx(2.0)
    assert isinstance(out_rej.steps[0].decision, OrderPlan)  # UP + long + 1.9/20=0.095 <= 0.12
    assert isinstance(out_rej.steps[1].decision, Reject) and out_rej.steps[1].decision.reason == "ACCEPT_DROPPED"
    assert isinstance(out_rej.steps[2].decision, Reject) and out_rej.steps[2].decision.reason == "COUNTER_TREND"
    assert isinstance(out_rej.steps[3].decision, Reject) and out_rej.steps[3].decision.reason == "COST_RATIO"
    assert isinstance(out_rej.steps[4].decision, Reject) and out_rej.steps[4].decision.reason == "SESSION_GATE"

    # 2) With passive limit acceptance enabled (trend-aligned only, ZERO MOC conversion)
    spec_lim = FreezeCandidateSpec(
        name="SWING_V71_REJ_LIMIT_2P0_RATIO",
        mode="swing",
        session_mode="00_16",
        max_spread_pips=2.0,
        max_spread_ratio=0.12,
        include_passive_accept=True,
        block_counter_trend=True,
    )
    out_lim, _ = apply_freeze_filter(stream, cfg, spec_lim, trend_override=trends)
    assert isinstance(out_lim.steps[1].decision, OrderPlan)
    assert out_lim.steps[1].decision.order_type == "limit"


def test_quarter_bucket_exact_is_partition() -> None:
    """Every date in 2024-12-13..2025-12-12 maps cleanly to 1 of 4 IS quarters."""
    assert quarter_bucket_for_date(date(2024, 12, 13)) == "2024-12..2025-03"
    assert quarter_bucket_for_date(date(2025, 3, 12)) == "2024-12..2025-03"
    assert quarter_bucket_for_date(date(2025, 3, 13)) == "2025-03..2025-06"
    assert quarter_bucket_for_date(date(2025, 6, 12)) == "2025-03..2025-06"
    assert quarter_bucket_for_date(date(2025, 6, 13)) == "2025-06..2025-09"
    assert quarter_bucket_for_date(date(2025, 9, 12)) == "2025-06..2025-09"
    assert quarter_bucket_for_date(date(2025, 9, 13)) == "2025-09..2025-12"
    assert quarter_bucket_for_date(date(2025, 12, 12)) == "2025-09..2025-12"


def test_select_best_candidate_uses_pf_then_return_then_dd() -> None:
    def _dummy(name: str, pf: float, ret: float, dd: float) -> FreezeCandidateResult:
        return FreezeCandidateResult(
            name=name, mode="swing", trades=100, win_rate=0.4, pf_7=pf, pf_0=pf + 0.1,
            net_pnl_7=ret * 400.0, return_pct_7=ret, max_dd_pct_7=dd, max_consec_7=5,
            avg_r_7=0.1, pos_pairs_7=3, pair_rows=(), quarter_rows=(),
        )

    c1 = _dummy("A", 1.25, 1.0, 1.0)
    c2 = _dummy("B", 1.25, 1.5, 1.2)
    c3 = _dummy("C", 1.32, 0.8, 0.9)
    assert select_best_candidate([c1, c2, c3]).name == "C"
    assert select_best_candidate([c1, c2]).name == "B"


def test_freeze_filter_usdjpy_exact_spread_matches_core_risk_tolerance() -> None:
    """Exact USD_JPY 1.5p spread with IEEE-754 noise (0.01500000000001478) must pass."""
    cfg = _cfg()
    t1 = datetime(2025, 3, 13, 12, 15, tzinfo=UTC)
    plan = _plan(
        pair="USD_JPY",
        mode="swing",
        setup="rejection",
        side="short",
        bar_close_utc=t1,
        entry=148.000,
        stop=148.300,
    )
    stream = DecisionStream(
        config_hash=compute_config_hash(cfg),
        pair="USD_JPY",
        modes=("swing",),
        start_date=date(2025, 3, 13),
        end_date=date(2025, 3, 13),
        tick_size=0.001,
        pip_size=0.01,
        m1_count=100,
        steps=(DecisionStep("swing", t1, 0.01500000000001478, True, plan),),
    )
    spec = FreezeCandidateSpec(
        name="SWING_V71_REJ_1P5",
        mode="swing",
        session_mode="00_16",
        max_spread_pips=1.5,
        max_spread_ratio=None,
        include_passive_accept=False,
        block_counter_trend=True,
    )
    out, _ = apply_freeze_filter(stream, cfg, spec, trend_override={t1: "DOWN"})
    assert isinstance(out.steps[0].decision, OrderPlan)
