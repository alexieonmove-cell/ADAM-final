"""Offline unit tests for Stage 2B-2 V7.1 ablation harness (causal, parity, currency cap)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
import math
from typing import Any

import pytest

from core.types import OrderPlan, Reject, ScoreResult, SymbolSpec
from execution.oanda_download import DEFAULT_CONFIG_PATH, M1BidAskBar
from tools.backtest import (
    DecisionStep,
    DecisionStream,
    ExitOverrideConfig,
    compute_config_hash,
    default_symbol_spec,
    simulate_stream,
)
from tools.bench_v71_ablation import (
    AblationSpec,
    apply_ablation_to_stream,
    currency_direction_tags,
    is_atr_shock_at,
    precompute_decision_tf_atr,
    precompute_tpo_brackets,
    regime_at_bar_close,
    session_allows,
    simulate_portfolio_stream,
    transform_acceptance_moc_plan,
)
from tools.replay import load_config


def _make_m1_series(
    start_utc: datetime,
    count: int,
    *,
    base_price: float = 1.1000,
    drift_per_bar: float = 0.0,
    half_range: float = 0.0004,
    spread: float = 0.00012,
    spike_indices: dict[int, float] | None = None,
    price_overrides: dict[int, tuple[float, float, float, float]] | None = None,
) -> tuple[M1BidAskBar, ...]:
    bars: list[M1BidAskBar] = []
    spikes = spike_indices or {}
    overrides = price_overrides or {}
    for i in range(count):
        open_t = start_utc + timedelta(minutes=i)
        close_t = open_t + timedelta(minutes=1)
        if i in overrides:
            bo, bh, bl, bc = overrides[i]
        else:
            mid = base_price + i * drift_per_bar
            hr = spikes.get(i, half_range)
            bo = mid
            bc = mid + drift_per_bar * 0.5
            bh = max(bo, bc) + hr
            bl = min(bo, bc) - hr
        bars.append(
            M1BidAskBar(
                open_time_utc=open_t,
                close_time_utc=close_t,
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


def _make_plan(
    *,
    pair: str = "EUR_USD",
    mode: str = "swing",
    setup: str = "rejection",
    side: str = "long",
    order_type: str = "market",
    bar_close_utc: datetime,
    entry: float = 1.1000,
    stop: float = 1.0980,
    t1: float = 1.1030,
    t2: float = 1.1060,
    score_total: float = 80.0,
) -> OrderPlan:
    r_dist = abs(entry - stop)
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
        t1=t1,
        t2=t2,
        r_distance=r_dist,
        score=ScoreResult(
            total=score_total,
            factors=(("value", 1.0),),
            weighted_points=(("value", score_total),),
            raw_metrics=(("rel_volume", 1.2),),
        ),
        limit_ttl_bars=None if order_type == "market" else 12,
    )


def _cfg() -> dict[str, Any]:
    return load_config(DEFAULT_CONFIG_PATH)


def test_tpo_regime_zero_lookahead_and_balance_vs_imbalance() -> None:
    """Future M1 mutation must not change regime labels at or before bar_close_utc."""
    start = datetime(2025, 1, 6, 0, 0, tzinfo=UTC)
    # 12h of stationary M1 bars -> 24 M30 brackets (scalp needs 12 + 12 = 24 brackets)
    stationary = _make_m1_series(start, 720, base_price=1.1000, drift_per_bar=0.0, half_range=0.0005)
    cutoff = start + timedelta(minutes=720)
    # Append extreme spike after cutoff in one copy and flat in another
    future_flat = _make_m1_series(cutoff, 360, base_price=1.1000, drift_per_bar=0.0, half_range=0.0002)
    future_crash = _make_m1_series(cutoff, 360, base_price=1.0500, drift_per_bar=-0.0002, half_range=0.0050)

    b1 = precompute_tpo_brackets(stationary + future_flat)
    b2 = precompute_tpo_brackets(stationary + future_crash)
    r1 = regime_at_bar_close(b1, cutoff, window_brackets=12, bin_atr_div=8, tick_size=0.00001)
    r2 = regime_at_bar_close(b2, cutoff, window_brackets=12, bin_atr_div=8, tick_size=0.00001)

    assert r1 == r2
    assert r1 == "balance"

    # Strong upward drift across 24 M30 brackets -> imbalance_up
    trending = _make_m1_series(start, 720, base_price=1.1000, drift_per_bar=0.00002, half_range=0.0002)
    bt = precompute_tpo_brackets(trending)
    rt = regime_at_bar_close(bt, cutoff, window_brackets=12, bin_atr_div=8, tick_size=0.00001)
    assert rt == "imbalance_up"

    # Strong downward drift -> imbalance_down
    falling = _make_m1_series(start, 720, base_price=1.1200, drift_per_bar=-0.00002, half_range=0.0002)
    bf = precompute_tpo_brackets(falling)
    rf = regime_at_bar_close(bf, cutoff, window_brackets=12, bin_atr_div=8, tick_size=0.00001)
    assert rf == "imbalance_down"


def test_atr_shock_guard_zero_lookahead_and_detection() -> None:
    """ATR(20) shock guard uses strictly prior bars and detects spikes on t or t-1."""
    start = datetime(2025, 1, 6, 0, 0, tzinfo=UTC)
    # 30 M15 bars = 450 minutes; bar index 25 gets a massive spike
    spike_m1_idx = {25 * 15 + 5: 0.0040}
    m1_a = _make_m1_series(start, 450, base_price=1.1000, half_range=0.0002, spike_indices=spike_m1_idx)
    # Mutate future after bar 25 close (minute 390)
    future_a = _make_m1_series(start + timedelta(minutes=450), 60, base_price=1.1000, half_range=0.0002)
    future_b = _make_m1_series(start + timedelta(minutes=450), 60, base_price=1.2000, half_range=0.0200)

    closes_a, ranges_a, atrs_a = precompute_decision_tf_atr(m1_a + future_a, tf_minutes=15, atr_period=20)
    closes_b, ranges_b, atrs_b = precompute_decision_tf_atr(m1_a + future_b, tf_minutes=15, atr_period=20)

    t_bar24 = start + timedelta(minutes=25 * 15)
    t_bar25 = start + timedelta(minutes=26 * 15)
    t_bar26 = start + timedelta(minutes=27 * 15)
    t_bar27 = start + timedelta(minutes=28 * 15)

    assert is_atr_shock_at(closes_a, ranges_a, atrs_a, t_bar25, mult=2.5) == is_atr_shock_at(
        closes_b, ranges_b, atrs_b, t_bar25, mult=2.5
    )
    assert is_atr_shock_at(closes_a, ranges_a, atrs_a, t_bar24, mult=2.5) is False
    assert is_atr_shock_at(closes_a, ranges_a, atrs_a, t_bar25, mult=2.5) is True
    assert is_atr_shock_at(closes_a, ranges_a, atrs_a, t_bar26, mult=2.5) is True
    assert is_atr_shock_at(closes_a, ranges_a, atrs_a, t_bar27, mult=2.5) is False


def test_acceptance_moc_entry_fills_bid_ask_reanchors_rr_and_skips_runaway() -> None:
    """A3 uses Ask for long / Bid for short, skips >50% runaway or crossed SL, reanchors 1.5R/3.0R."""
    bar_t = datetime(2025, 1, 6, 10, 15, tzinfo=UTC)
    plan_long = _make_plan(
        setup="acceptance",
        side="long",
        order_type="limit",
        bar_close_utc=bar_t,
        entry=1.1000,
        stop=1.0980,
        t1=1.1030,
        t2=1.1060,
    )
    # 1) Normal MOC long: bid_c=1.1008, ask_c=1.1010 -> progress = 10/30 = 33.3% <= 50%
    moc_ok = transform_acceptance_moc_plan(plan_long, bid_c=1.1008, ask_c=1.1010)
    assert isinstance(moc_ok, OrderPlan)
    assert moc_ok.order_type == "market"
    assert moc_ok.limit_ttl_bars is None
    assert math.isclose(moc_ok.entry, 1.1010, abs_tol=1e-9)
    assert math.isclose(moc_ok.stop, 1.0980, abs_tol=1e-9)
    assert math.isclose(moc_ok.r_distance, 0.0030, abs_tol=1e-9)
    assert math.isclose(moc_ok.t1, 1.1010 + 1.5 * 0.0030, abs_tol=1e-9)
    assert math.isclose(moc_ok.t2, 1.1010 + 3.0 * 0.0030, abs_tol=1e-9)

    # 2) Runaway >50% toward T1 (ask_c=1.1016 -> progress 16/30 = 53.3%)
    moc_runaway = transform_acceptance_moc_plan(plan_long, bid_c=1.1014, ask_c=1.1016)
    assert moc_runaway is None

    # 3) Already crossed stop (ask_c=1.0979 <= stop 1.0980)
    moc_stopped = transform_acceptance_moc_plan(plan_long, bid_c=1.0977, ask_c=1.0979)
    assert moc_stopped is None

    # 4) Short fills at bid_c
    plan_short = _make_plan(
        setup="acceptance",
        side="short",
        order_type="limit",
        bar_close_utc=bar_t,
        entry=1.1000,
        stop=1.1020,
        t1=1.0970,
        t2=1.0940,
    )
    moc_s = transform_acceptance_moc_plan(plan_short, bid_c=1.0990, ask_c=1.0992)
    assert isinstance(moc_s, OrderPlan)
    assert math.isclose(moc_s.entry, 1.0990, abs_tol=1e-9)
    assert math.isclose(moc_s.r_distance, 0.0030, abs_tol=1e-9)
    assert math.isclose(moc_s.t1, 1.0990 - 1.5 * 0.0030, abs_tol=1e-9)
    assert math.isclose(moc_s.t2, 1.0990 - 3.0 * 0.0030, abs_tol=1e-9)


def test_session_gate_exact_boundaries() -> None:
    """Swing allows [00:00, 16:00) UTC; Scalp allows [07:00, 16:30] UTC."""
    assert session_allows("swing", datetime(2025, 1, 6, 0, 0, tzinfo=UTC)) is True
    assert session_allows("swing", datetime(2025, 1, 6, 15, 55, tzinfo=UTC)) is True
    assert session_allows("swing", datetime(2025, 1, 6, 16, 0, tzinfo=UTC)) is False
    assert session_allows("swing", datetime(2025, 1, 6, 22, 0, tzinfo=UTC)) is False

    assert session_allows("scalp", datetime(2025, 1, 6, 6, 55, tzinfo=UTC)) is False
    assert session_allows("scalp", datetime(2025, 1, 6, 7, 0, tzinfo=UTC)) is True
    assert session_allows("scalp", datetime(2025, 1, 6, 16, 30, tzinfo=UTC)) is True
    assert session_allows("scalp", datetime(2025, 1, 6, 16, 35, tzinfo=UTC)) is False


def test_cost_ratio_and_min_sl_filter() -> None:
    """A1a keeps 1.5p cap while A1b opens to 2.5p; both enforce <=0.12 ratio and min SL."""
    cfg = _cfg()
    start = datetime(2025, 1, 6, 10, 0, tzinfo=UTC)
    bars = _make_m1_series(start, 60, spread=0.00018)
    t_sig = start + timedelta(minutes=15)
    # 16p SL with 1.8p spread -> ratio = 0.1125 <= 0.12 (passes A1b, blocked by 1.5p cap in A1a)
    plan_wide = _make_plan(bar_close_utc=t_sig, entry=1.1000, stop=1.0984, t1=1.1024, t2=1.1048)
    # 10p SL -> below Swing 12p min SL
    plan_tight = _make_plan(bar_close_utc=t_sig + timedelta(minutes=15), entry=1.1000, stop=1.0990, t1=1.1015, t2=1.1030)
    stream = DecisionStream(
        config_hash=compute_config_hash(cfg),
        pair="GBP_USD",
        modes=("swing",),
        start_date=date(2025, 1, 6),
        end_date=date(2025, 1, 6),
        tick_size=0.00001,
        pip_size=0.0001,
        m1_count=len(bars),
        steps=(
            DecisionStep("swing", t_sig, 0.00018, True, plan_wide),
            DecisionStep("swing", t_sig + timedelta(minutes=15), 0.00018, True, plan_tight),
        ),
    )
    spec_a1b = AblationSpec(name="A1b", cost_mode="open_cap")
    out_b, cfg_b = apply_ablation_to_stream(stream, bars, cfg, spec_a1b)
    assert cfg_b["risk"]["max_spread_pips"] == pytest.approx(2.5)
    assert isinstance(out_b.steps[0].decision, OrderPlan)
    assert isinstance(out_b.steps[1].decision, Reject)
    assert out_b.steps[1].decision.reason == "ABLA_MIN_SL"

    spec_a1a = AblationSpec(name="A1a", cost_mode="keep_cap")
    out_a, cfg_a = apply_ablation_to_stream(stream, bars, cfg, spec_a1a)
    assert cfg_a["risk"]["max_spread_pips"] == pytest.approx(1.5)
    assert isinstance(out_a.steps[0].decision, OrderPlan)
    assert isinstance(out_a.steps[1].decision, Reject)


def test_portfolio_currency_cap_ranks_by_score_and_preserves_unconstrained_parity() -> None:
    """A6 takes highest-score trade per currency direction and matches simulate_stream when uncapped."""
    cfg = _cfg()
    start = datetime(2025, 1, 6, 10, 0, tzinfo=UTC)
    t_sig = start + timedelta(minutes=15)
    bars_eur = _make_m1_series(start, 60, base_price=1.1000, drift_per_bar=0.0001, half_range=0.0002, spread=0.0001)
    bars_gbp = _make_m1_series(start, 60, base_price=1.2500, drift_per_bar=0.0001, half_range=0.0002, spread=0.0001)
    bars_jpy = _make_m1_series(start, 60, base_price=150.00, drift_per_bar=-0.01, half_range=0.02, spread=0.01)

    assert currency_direction_tags("EUR_USD", "long") == (("EUR", 1), ("USD", -1))
    assert currency_direction_tags("GBP_USD", "long") == (("GBP", 1), ("USD", -1))
    assert currency_direction_tags("USD_JPY", "short") == (("USD", -1), ("JPY", 1))
    assert currency_direction_tags("USD_JPY", "long") == (("USD", 1), ("JPY", -1))

    ch = compute_config_hash(cfg)
    s_eur = DecisionStream(
        ch, "EUR_USD", ("swing",), date(2025, 1, 6), date(2025, 1, 6), 0.00001, 0.0001, len(bars_eur),
        (DecisionStep("swing", t_sig, 0.0001, True, _make_plan(pair="EUR_USD", side="long", bar_close_utc=t_sig, entry=1.1015, stop=1.0995, t1=1.1045, t2=1.1075, score_total=75.0)),),
    )
    s_gbp = DecisionStream(
        ch, "GBP_USD", ("swing",), date(2025, 1, 6), date(2025, 1, 6), 0.00001, 0.0001, len(bars_gbp),
        (DecisionStep("swing", t_sig, 0.0001, True, _make_plan(pair="GBP_USD", side="long", bar_close_utc=t_sig, entry=1.2515, stop=1.2495, t1=1.2545, t2=1.2575, score_total=90.0)),),
    )
    s_jpy = DecisionStream(
        ch, "USD_JPY", ("swing",), date(2025, 1, 6), date(2025, 1, 6), 0.001, 0.01, len(bars_jpy),
        (DecisionStep("swing", t_sig, 0.01, True, _make_plan(pair="USD_JPY", side="short", bar_close_utc=t_sig, entry=149.85, stop=150.05, t1=149.55, t2=149.25, score_total=85.0)),),
    )

    spec_eur = default_symbol_spec("EUR_USD")
    spec_gbp = default_symbol_spec("GBP_USD")
    spec_jpy = SymbolSpec("USD_JPY", 0.001, 100.0 / 150.0, 0.01, 0.01, 0.01, 100.0)

    inputs = {
        "EUR_USD": (s_eur, bars_eur, spec_eur, cfg),
        "GBP_USD": (s_gbp, bars_gbp, spec_gbp, cfg),
        "USD_JPY": (s_jpy, bars_jpy, spec_jpy, cfg),
    }

    # Unconstrained portfolio replay must match simulate_stream bit-for-bit
    uncapped = simulate_portfolio_stream(
        inputs,
        initial_equity=10_000.0,
        commission_per_lot=7.0,
        max_per_currency_dir=None,
        exit_override=ExitOverrideConfig(),
    )
    for pair, (st, mb, sp, pcfg) in inputs.items():
        solo = simulate_stream(
            st, mb, pcfg, symbol_spec=sp, initial_equity=10_000.0, commission_per_lot=7.0
        )
        assert uncapped[pair].trades == solo.trades
        assert uncapped[pair].final_equity == pytest.approx(solo.final_equity)
        assert uncapped[pair].metrics.max_drawdown_pct == pytest.approx(solo.metrics.max_drawdown_pct)

    # Capped portfolio replay: only GBP_USD (score 90) taken among Short-USD signals
    capped = simulate_portfolio_stream(
        inputs,
        initial_equity=10_000.0,
        commission_per_lot=7.0,
        max_per_currency_dir=1,
        exit_override=ExitOverrideConfig(),
    )
    assert capped["GBP_USD"].metrics.orders_placed == 1
    assert capped["EUR_USD"].metrics.orders_placed == 0
    assert capped["USD_JPY"].metrics.orders_placed == 0
    assert dict(capped["EUR_USD"].reject_reason_counts).get("PORTFOLIO_CCY_DIR_CAP") == 1
    assert dict(capped["USD_JPY"].reject_reason_counts).get("PORTFOLIO_CCY_DIR_CAP") == 1
    # Opposite USD direction (USD_JPY long, +1 USD) IS allowed alongside GBP_USD long (-1 USD)
    s_jpy_long = DecisionStream(
        ch, "USD_JPY", ("swing",), date(2025, 1, 6), date(2025, 1, 6), 0.001, 0.01, len(bars_jpy),
        (DecisionStep("swing", t_sig, 0.01, True, _make_plan(pair="USD_JPY", side="long", bar_close_utc=t_sig, entry=149.85, stop=149.65, t1=150.15, t2=150.45, score_total=80.0)),),
    )
    inputs_opp = {
        "EUR_USD": (s_eur, bars_eur, spec_eur, cfg),
        "GBP_USD": (s_gbp, bars_gbp, spec_gbp, cfg),
        "USD_JPY": (s_jpy_long, bars_jpy, spec_jpy, cfg),
    }
    capped_opp = simulate_portfolio_stream(
        inputs_opp,
        initial_equity=10_000.0,
        commission_per_lot=7.0,
        max_per_currency_dir=1,
        exit_override=ExitOverrideConfig(),
    )
    assert capped_opp["GBP_USD"].metrics.orders_placed == 1
    assert capped_opp["USD_JPY"].metrics.orders_placed == 1
    assert capped_opp["EUR_USD"].metrics.orders_placed == 0
