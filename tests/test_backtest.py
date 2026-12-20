"""Offline tests for ``tools/backtest.py`` (Task 12: Phase 3 Test Bench)."""

from __future__ import annotations

import copy
import csv
from datetime import UTC, date, datetime, timedelta
import json
import os
from pathlib import Path
from typing import Any

import pytest
import yaml

from core.types import Mode, OrderPlan, Reject, ScoreResult, SymbolSpec
from execution.oanda_download import M1BidAskBar, daily_file_path, write_daily_file
from tools import backtest
from tools.backtest import (
    DEFAULT_OOS_START,
    BacktestMetrics,
    BacktestResult,
    BacktestScenario,
    DecisionStep,
    DecisionStream,
    ExitOverrideConfig,
    RandomControlResult,
    StressConfig,
    build_decision_stream,
    compute_config_hash,
    default_symbol_spec,
    load_decision_stream,
    main,
    resolve_worker_count,
    run_backtest,
    run_backtest_scenarios,
    run_random_control,
    save_decision_stream,
    simulate_stream,
    validate_oos_guard,
)
from tools.bench_v71_exits import (
    EXIT_VARIANTS,
    format_markdown_report,
    main as bench_main,
    run_benchmark,
)


def _make_config(
    *,
    scalp_window: int = 24,
    swing_window: int = 16,
    swing_accept_tf: int = 60,
    poc_migration_bars: int = 6,
    atr_period: int = 6,
    scalp_accept_tf: int = 15,
    scalp_ttl: int = 12,
    scalp_max_hold: int = 48,
    max_basis_pips: float = 1.0,
) -> dict[str, Any]:
    """Return a clean test config matching ``config.yaml`` structure."""
    return {
        "pairs": ["EUR_USD"],
        "data_source": "oanda",
        "guards": {
            "weekend_no_new_utc": "19:30",
            "weekend_flat_utc": "20:45",
            "max_basis_pips": max_basis_pips,
        },
        "profile": {
            "atr_period": atr_period,
            "bin_atr_div": 8,
            "value_area_pct": 0.70,
            "tpo_bracket_min": 30,
            "unfreeze_closes": 6,
            "unfreeze_outside_closes": 12,
            "unfreeze_outside_atr": 1.0,
            "poc_migration_bars": poc_migration_bars,
        },
        "scalp": {
            "enabled": True,
            "allow_rejection": True,
            "allow_acceptance": True,
            "decision_tf_min": 5,
            "window_bars": scalp_window,
            "accept_tf_min": scalp_accept_tf,
            "accept_closes": 2,
            "reject_stop_extra_atr": 0.5,
            "reject_t1_mode": "poc",
            "min_t1_r": 1.0,
            "accept_stop_atr": 2.0,
            "accept_t1_r": 1.5,
            "accept_t2_r": 3.0,
            "accept_limit_ttl_bars": scalp_ttl,
            "max_hold_bars": scalp_max_hold,
            "spike_range_mult": 3.0,
        },
        "swing": {
            "enabled": True,
            "allow_rejection": True,
            "allow_acceptance": True,
            "decision_tf_min": 15,
            "window_bars": swing_window,
            "accept_tf_min": swing_accept_tf,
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
    bid_o: float,
    bid_h: float,
    bid_l: float,
    bid_c: float,
    *,
    spread: float = 0.00005,
    ask_o: float | None = None,
    ask_h: float | None = None,
    ask_l: float | None = None,
    ask_c: float | None = None,
    volume: int = 40,
) -> M1BidAskBar:
    """Create a validated synthetic M1 Bid/Ask bar."""
    bo = round(bid_o, 6)
    bh = round(bid_h, 6)
    bl = round(bid_l, 6)
    bc = round(bid_c, 6)
    ao = round(bo + spread if ask_o is None else ask_o, 6)
    ah = round(bh + spread if ask_h is None else ask_h, 6)
    al = round(bl + spread if ask_l is None else ask_l, 6)
    ac = round(bc + spread if ask_c is None else ask_c, 6)
    return M1BidAskBar(
        open_time_utc=open_time,
        close_time_utc=open_time + timedelta(minutes=1),
        bid_o=bo,
        bid_h=bh,
        bid_l=bl,
        bid_c=bc,
        ask_o=ao,
        ask_h=ah,
        ask_l=al,
        ask_c=ac,
        volume=volume,
    )


def _m5_m1_bars(
    start_time: datetime,
    open_p: float,
    high_p: float,
    low_p: float,
    close_p: float,
    *,
    poc_anchor: float | None = None,
    anchor_vol: int = 80,
    edge_vol: int = 20,
    spread: float = 0.00005,
) -> list[M1BidAskBar]:
    """Build 5 M1 Bid/Ask bars forming one 5-minute bar."""
    o = round(open_p, 6)
    h = round(high_p, 6)
    lo = round(low_p, 6)
    c = round(close_p, 6)
    mid = round((o + c) / 2.0, 6)
    a = mid if poc_anchor is None else round(min(h, max(lo, poc_anchor)), 6)
    return [
        _m1_bar(start_time + timedelta(minutes=0), o, h, lo, a, spread=spread, volume=edge_vol),
        _m1_bar(start_time + timedelta(minutes=1), a, a, a, a, spread=spread, volume=anchor_vol),
        _m1_bar(start_time + timedelta(minutes=2), a, a, a, a, spread=spread, volume=anchor_vol),
        _m1_bar(start_time + timedelta(minutes=3), a, a, a, a, spread=spread, volume=anchor_vol),
        _m1_bar(
            start_time + timedelta(minutes=4),
            a,
            max(a, c),
            min(a, c),
            c,
            spread=spread,
            volume=edge_vol,
        ),
    ]


def _flat_m5_range(
    start_time: datetime,
    count_m5: int,
    price: float = 1.10200,
    *,
    spread: float = 0.00005,
) -> list[M1BidAskBar]:
    """Build ``count_m5`` quiet 5-minute blocks of M1 Bid/Ask bars."""
    bars: list[M1BidAskBar] = []
    for i in range(count_m5 * 5):
        bars.append(
            _m1_bar(
                start_time + timedelta(minutes=i),
                price,
                price + 0.00002,
                price - 0.00002,
                price,
                spread=spread,
            )
        )
    return bars


def _score_result(
    total: float = 90.0,
    *,
    rel_volume: float = 1.3,
    spread_r_ratio: float = 0.05,
    t1_r: float = 1.5,
) -> ScoreResult:
    """Create a valid ``ScoreResult`` with deterministic factors and raw metrics."""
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
            ("value", 30.0),
            ("poc", 20.0),
            ("agreement", 20.0),
            ("participation", 15.0),
            ("cost_room", 15.0 if total >= 90 else total - 85.0),
        ),
        raw_metrics=(
            ("excursion_atr", 0.5),
            ("poc_migration", 0.0),
            ("directional_poc_mig", 0.0),
            ("poc_diff_bins", 0.5),
            ("edge_diff_bins", 0.5),
            ("rel_volume", rel_volume),
            ("spread_r_ratio", spread_r_ratio),
            ("t1_r", t1_r),
        ),
    )


def _make_plan(
    *,
    mode: Mode = "scalp",
    setup: str = "rejection",
    side: str = "long",
    order_type: str = "market",
    bar_close_utc: datetime,
    entry: float = 1.10200,
    stop: float = 1.10100,
    t1: float = 1.10350,
    t2: float = 1.10500,
    r_distance: float = 0.00100,
    limit_ttl_bars: int | None = None,
    score_total: float = 90.0,
    rel_volume: float = 1.3,
) -> OrderPlan:
    """Create an ``OrderPlan`` for simulator boundary unit tests."""
    edge = "val" if (setup == "rejection" and side == "long") or (setup == "acceptance" and side == "short") else "vah"
    return OrderPlan(
        pair="EUR_USD",
        mode=mode,
        setup=setup,  # type: ignore[arg-type]
        side=side,  # type: ignore[arg-type]
        edge=edge,  # type: ignore[arg-type]
        order_type=order_type,  # type: ignore[arg-type]
        bar_close_utc=bar_close_utc,
        entry=entry,
        stop=stop,
        t1=t1,
        t2=t2,
        r_distance=r_distance,
        score=_score_result(total=score_total, rel_volume=rel_volume),
        limit_ttl_bars=limit_ttl_bars,
    )


def _stream_from_steps(
    cfg: dict[str, Any],
    m1_bars: list[M1BidAskBar],
    steps: list[DecisionStep],
    *,
    modes: tuple[Mode, ...] = ("scalp",),
) -> DecisionStream:
    """Wrap hand-crafted ``DecisionStep``s into a validated ``DecisionStream``."""
    return DecisionStream(
        config_hash=compute_config_hash(cfg),
        pair="EUR_USD",
        modes=modes,
        start_date=m1_bars[0].open_time_utc.date(),
        end_date=m1_bars[-1].open_time_utc.date(),
        tick_size=0.00001,
        pip_size=0.0001,
        m1_count=len(m1_bars),
        steps=tuple(steps),
    )


def _write_bars_by_day(data_dir: Path, pair: str, bars: list[M1BidAskBar]) -> None:
    by_day: dict[date, list[M1BidAskBar]] = {}
    for bar in bars:
        by_day.setdefault(bar.open_time_utc.date(), []).append(bar)
    for day, day_bars in sorted(by_day.items()):
        write_daily_file(daily_file_path(data_dir, pair, day), day_bars)


def _write_config(path: Path, cfg: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return path


def _build_multi_signal_m1_stream(start_t: datetime) -> list[M1BidAskBar]:
    """Build a multi-day synthetic M1 stream that generates real Scalp + Swing signals."""
    bars: list[M1BidAskBar] = []
    # 60 balanced M5 bars (5 hours = 20 M15 bars) around 1.10200
    for idx in range(60):
        t = start_t + timedelta(minutes=5 * idx)
        mod = (idx // 3) % 4
        if mod == 0:
            op, hi, lo, cl, anch = 1.10240, 1.10280, 1.10220, 1.10260, 1.10250
        elif mod == 1:
            op, hi, lo, cl, anch = 1.10160, 1.10180, 1.10120, 1.10140, 1.10150
        else:
            op, hi, lo, cl, anch = 1.10190, 1.10220, 1.10180, 1.10210, 1.10200
        bars.extend(
            _m5_m1_bars(t, op, hi, lo, cl, poc_anchor=anch, anchor_vol=50, edge_vol=15)
        )

    # Rejection poke & return (Scalp + Swing): poke above VAH then reject sharply back inside
    for idx in range(60, 63):
        t = start_t + timedelta(minutes=5 * idx)
        bars.extend(
            _m5_m1_bars(
                t,
                1.10240,
                1.10320,
                1.10230,
                1.10290,
                poc_anchor=1.10280,
                anchor_vol=60,
                edge_vol=20,
            )
        )
    for idx in range(63, 66):
        t = start_t + timedelta(minutes=5 * idx)
        bars.extend(
            _m5_m1_bars(
                t,
                1.10260,
                1.10265,
                1.10225,
                1.10235,
                poc_anchor=1.10240,
                anchor_vol=220 if idx == 65 else 80,
                edge_vol=30,
            )
        )
    # Follow-through down to hit T1 & T2
    for idx in range(66, 78):
        t = start_t + timedelta(minutes=5 * idx)
        drop = 0.00015 * (idx - 65)
        bars.extend(
            _m5_m1_bars(
                t,
                1.10230 - drop,
                1.10235 - drop,
                1.10200 - drop,
                1.10210 - drop,
                poc_anchor=1.10215 - drop,
                anchor_vol=50,
                edge_vol=15,
            )
        )

    # Re-establish balance then trigger an Acceptance breakout on M15 / M30 / H1
    for idx in range(78, 126):
        t = start_t + timedelta(minutes=5 * idx)
        mod = (idx // 3) % 4
        off = 0.00035 if mod == 0 else (-0.00035 if mod == 1 else 0.0)
        bars.extend(
            _m5_m1_bars(
                t,
                1.10120 + off,
                1.10145 + off,
                1.10095 + off,
                1.10120 + off,
                anchor_vol=45,
                edge_vol=15,
            )
        )
    # Sustained upward push slightly above VAH (not zombie), then retest to fill Limit and hit T1
    for idx in range(126, 144):
        t = start_t + timedelta(minutes=5 * idx)
        bars.extend(
            _m5_m1_bars(
                t,
                1.10155,
                1.10185,
                1.10140,
                1.10175,
                poc_anchor=1.10165,
                anchor_vol=200 if idx in (131, 137, 143) else 45,
                edge_vol=20,
            )
        )
    for idx in range(144, 162):
        t = start_t + timedelta(minutes=5 * idx)
        if idx == 144:
            # Brief retest dip to fill limit, then rally
            bars.extend(
                _m5_m1_bars(
                    t,
                    1.10165,
                    1.10175,
                    1.10130,
                    1.10160,
                    poc_anchor=1.10150,
                )
            )
        else:
            rally = 0.00018 * (idx - 144)
            bars.extend(
                _m5_m1_bars(
                    t,
                    1.10160 + rally,
                    1.10190 + rally,
                    1.10155 + rally,
                    1.10180 + rally,
                )
            )
    return bars


# ---------------------------------------------------------------------------
# 1. Walk-Forward OOS Seal Guard
# ---------------------------------------------------------------------------


def test_oos_seal_guard_blocks_end_date_on_or_after_oos_start(tmp_path: Path) -> None:
    """Runs touching >= 2025-12-13 are rejected unless allow_oos=True / --allow-oos."""
    assert DEFAULT_OOS_START == date(2025, 12, 13)

    validate_oos_guard(date(2025, 12, 12), allow_oos=False)
    with pytest.raises(ValueError, match="OOS"):
        validate_oos_guard(date(2025, 12, 13), allow_oos=False)
    with pytest.raises(ValueError, match="OOS"):
        validate_oos_guard(date(2026, 6, 1), allow_oos=False)
    validate_oos_guard(date(2025, 12, 13), allow_oos=True)

    cfg = _make_config()
    cfg_path = _write_config(tmp_path / "config.yaml", cfg)
    data_dir = tmp_path / "oanda"
    bars = _flat_m5_range(datetime(2025, 12, 13, 0, 0, tzinfo=UTC), 12)
    _write_bars_by_day(data_dir, "EUR_USD", bars)

    with pytest.raises(ValueError, match="OOS"):
        run_backtest(
            config_path=cfg_path,
            data_dir=data_dir,
            pair="EUR_USD",
            modes=("scalp",),
            start_date=date(2025, 12, 12),
            end_date=date(2025, 12, 13),
        )

    cli_exit = main(
        [
            "--config",
            str(cfg_path),
            "--data-dir",
            str(data_dir),
            "--pair",
            "EUR_USD",
            "--mode",
            "scalp",
            "--start",
            "2025-12-13",
            "--end",
            "2025-12-13",
        ]
    )
    assert cli_exit == 1

    allowed_exit = main(
        [
            "--config",
            str(cfg_path),
            "--data-dir",
            str(data_dir),
            "--pair",
            "EUR_USD",
            "--mode",
            "scalp",
            "--start",
            "2025-12-13",
            "--end",
            "2025-12-13",
            "--allow-oos",
            "--out-csv",
            str(tmp_path / "oos_allowed.csv"),
        ]
    )
    assert allowed_exit == 0


# ---------------------------------------------------------------------------
# 2. Stream Cache Exact Parity & Hash Guard
# ---------------------------------------------------------------------------


def test_stream_cache_exact_parity_and_stale_hash_rejection(tmp_path: Path) -> None:
    """Cached decision stream produces bit-for-bit identical trades/equity and rejects stale hashes."""
    cfg = _make_config()
    cfg_path = _write_config(tmp_path / "config.yaml", cfg)
    data_dir = tmp_path / "oanda"
    start_t = datetime(2025, 1, 6, 0, 0, tzinfo=UTC)  # Monday IS window
    bars = _build_multi_signal_m1_stream(start_t)
    _write_bars_by_day(data_dir, "EUR_USD", bars)

    stream_path = tmp_path / "cache" / "decision_stream.jsonl.gz"

    direct_result = run_backtest(
        config_path=cfg_path,
        data_dir=data_dir,
        pair="EUR_USD",
        modes=("scalp", "swing"),
        start_date=date(2025, 1, 6),
        end_date=date(2025, 1, 6),
        save_stream_path=stream_path,
    )
    assert stream_path.exists()
    assert not stream_path.with_name(f"{stream_path.name}.tmp").exists()
    assert direct_result.metrics.ideas_generated >= 1
    assert direct_result.metrics.trades_closed >= 1

    cached_result = run_backtest(
        config_path=cfg_path,
        data_dir=data_dir,
        pair="EUR_USD",
        modes=("scalp", "swing"),
        start_date=date(2025, 1, 6),
        end_date=date(2025, 1, 6),
        load_stream_path=stream_path,
    )

    assert cached_result.metrics == direct_result.metrics
    assert cached_result.trades == direct_result.trades
    assert cached_result.final_equity == direct_result.final_equity
    assert cached_result.slices == direct_result.slices
    assert cached_result.reject_reason_counts == direct_result.reject_reason_counts
    assert cached_result.cancel_reason_counts == direct_result.cancel_reason_counts

    # Mutating strategy config must fail hash verification
    bad_cfg = copy.deepcopy(cfg)
    bad_cfg["scalp"]["accept_tf_min"] = 30
    bad_cfg_path = _write_config(tmp_path / "bad_config.yaml", bad_cfg)
    with pytest.raises(ValueError, match="hash"):
        run_backtest(
            config_path=bad_cfg_path,
            data_dir=data_dir,
            pair="EUR_USD",
            modes=("scalp", "swing"),
            start_date=date(2025, 1, 6),
            end_date=date(2025, 1, 6),
            load_stream_path=stream_path,
        )

    # Mismatched date range or pair must also fail
    with pytest.raises(ValueError):
        load_decision_stream(
            stream_path,
            expected_config=cfg,
            expected_pair="GBP_USD",
        )
    with pytest.raises(ValueError):
        load_decision_stream(
            stream_path,
            expected_config=cfg,
            expected_modes=("scalp",),
        )


# ---------------------------------------------------------------------------
# 3. Bid/Ask Limit Fill Precision
# ---------------------------------------------------------------------------


def test_bid_ask_limit_fill_precision_and_no_same_bar_fill() -> None:
    """Buy Limit fills on ask_low <= entry (not bid_low) and Sell Limit on bid_high >= entry."""
    cfg = _make_config()
    t0 = datetime(2025, 1, 6, 10, 0, tzinfo=UTC)
    limit_buy = _make_plan(
        setup="acceptance",
        side="long",
        order_type="limit",
        bar_close_utc=t0 + timedelta(minutes=5),
        entry=1.10200,
        stop=1.10000,
        t1=1.10500,
        t2=1.10800,
        r_distance=0.00200,
        limit_ttl_bars=12,
    )

    bars: list[M1BidAskBar] = []
    # Bar 0 (10:00..10:05): placement bar dips ask_low <= entry -> must NOT fill on placement bar!
    for m in range(5):
        bars.append(
            _m1_bar(
                t0 + timedelta(minutes=m),
                1.10210,
                1.10220,
                1.10180,
                1.10215,
                spread=0.00005,
            )
        )
    # Bar 1 (10:05..10:10): bid_low=1.10198 <= 1.10200, BUT ask_low=1.10203 > 1.10200 -> must NOT fill!
    for m in range(5, 10):
        bars.append(
            _m1_bar(
                t0 + timedelta(minutes=m),
                1.10210,
                1.10220,
                1.10198,
                1.10210,
                ask_o=1.10215,
                ask_h=1.10225,
                ask_l=1.10203,
                ask_c=1.10215,
            )
        )
    # Bar 2 (10:10..10:15): gap down at open ask_open=1.10180 < entry=1.10200 -> fills at min(ask_open, entry) = 1.10180
    bars.append(
        _m1_bar(
            t0 + timedelta(minutes=10),
            1.10175,
            1.10210,
            1.10170,
            1.10205,
            ask_o=1.10180,
            ask_h=1.10215,
            ask_l=1.10175,
            ask_c=1.10210,
        )
    )
    for m in range(11, 15):
        bars.append(
            _m1_bar(
                t0 + timedelta(minutes=m),
                1.10205,
                1.10900,  # bid_high hits T1 (1.10500) and T2 (1.10800)
                1.10200,
                1.10850,
                spread=0.00005,
            )
        )

    steps = [
        DecisionStep("scalp", t0 + timedelta(minutes=5), 0.00005, True, limit_buy),
        DecisionStep(
            "scalp",
            t0 + timedelta(minutes=10),
            0.00005,
            True,
            Reject("EUR_USD", "scalp", t0 + timedelta(minutes=10), "NO_SETUP"),
        ),
        DecisionStep(
            "scalp",
            t0 + timedelta(minutes=15),
            0.00005,
            True,
            Reject("EUR_USD", "scalp", t0 + timedelta(minutes=15), "NO_SETUP"),
        ),
    ]
    res = simulate_stream(_stream_from_steps(cfg, bars, steps), bars, cfg)
    assert res.metrics.orders_placed == 1
    assert res.metrics.orders_filled == 1
    assert res.metrics.trades_closed == 1
    trade = res.trades[0]
    assert trade.entry_time_utc == t0 + timedelta(minutes=11)
    assert trade.entry == pytest.approx(1.10180)
    assert trade.exit_reason == "TP_T1+TP_T2"

    # Short Sell Limit: bid_high < entry <= ask_high does NOT fill; bid_open > entry fills at bid_open
    t1 = datetime(2025, 1, 7, 10, 0, tzinfo=UTC)
    limit_sell = _make_plan(
        setup="acceptance",
        side="short",
        order_type="limit",
        bar_close_utc=t1 + timedelta(minutes=5),
        entry=1.10300,
        stop=1.10500,
        t1=1.10000,
        t2=1.09700,
        r_distance=0.00200,
        limit_ttl_bars=12,
    )
    sb: list[M1BidAskBar] = []
    for m in range(5):
        sb.append(_m1_bar(t1 + timedelta(minutes=m), 1.10280, 1.10290, 1.10270, 1.10280, spread=0.00005))
    # bid_high = 1.10297 < 1.10300, ask_high = 1.10302 >= 1.10300 -> must NOT fill!
    for m in range(5, 10):
        sb.append(
            _m1_bar(
                t1 + timedelta(minutes=m),
                1.10280,
                1.10297,
                1.10275,
                1.10285,
                ask_o=1.10285,
                ask_h=1.10302,
                ask_l=1.10280,
                ask_c=1.10290,
            )
        )
    # Gap up open bid_open=1.10320 > 1.10300 -> fills at max(bid_open, entry) = 1.10320, then hits T1+T2 on Ask
    sb.append(_m1_bar(t1 + timedelta(minutes=10), 1.10320, 1.10330, 1.10310, 1.10315, spread=0.00005))
    for m in range(11, 15):
        sb.append(_m1_bar(t1 + timedelta(minutes=m), 1.10310, 1.10315, 1.09600, 1.09650, spread=0.00005))

    s_steps = [
        DecisionStep("scalp", t1 + timedelta(minutes=5), 0.00005, True, limit_sell),
        DecisionStep("scalp", t1 + timedelta(minutes=10), 0.00005, True, Reject("EUR_USD", "scalp", t1 + timedelta(minutes=10), "NO_SETUP")),
        DecisionStep("scalp", t1 + timedelta(minutes=15), 0.00005, True, Reject("EUR_USD", "scalp", t1 + timedelta(minutes=15), "NO_SETUP")),
    ]
    s_res = simulate_stream(_stream_from_steps(cfg, sb, s_steps), sb, cfg)
    assert s_res.metrics.orders_filled == 1
    assert s_res.trades[0].entry_time_utc == t1 + timedelta(minutes=11)
    assert s_res.trades[0].entry == pytest.approx(1.10320)


# ---------------------------------------------------------------------------
# 4. Two-Leg SL/TP, Bid/Ask Symmetry, & Conservative Tie-Break
# ---------------------------------------------------------------------------


def test_two_leg_sl_tp_outcomes_bid_ask_evaluation_and_conservative_tiebreak() -> None:
    """Verify T1+T2, T1+SL, both SL, Bid(long)/Ask(short) SL/TP, and same-bar SL-first tie-break."""
    cfg = _make_config()
    t0 = datetime(2025, 1, 6, 10, 0, tzinfo=UTC)

    # Case A: Long Market -> T1 hits TP on Bid, T2 later hits SL on Bid (never moved!)
    # Ask hits >= T2 while Bid stays < T2, proving Long TP uses Bid not Ask.
    p_long = _make_plan(
        side="long",
        order_type="market",
        bar_close_utc=t0 + timedelta(minutes=5),
        entry=1.10200,
        stop=1.10100,
        t1=1.10350,
        t2=1.10500,
        r_distance=0.00100,
        score_total=90.0,
    )
    bars_a = [
        *[_m1_bar(t0 + timedelta(minutes=m), 1.10190, 1.10200, 1.10185, 1.10195) for m in range(5)],
        # m=5: Bid high=1.10360 hits T1 (1.10350), Ask high=1.10510 (>= T2) while Bid high < T2 -> only T1 closes!
        _m1_bar(
            t0 + timedelta(minutes=5),
            1.10200,
            1.10360,
            1.10195,
            1.10340,
            ask_o=1.10205,
            ask_h=1.10510,
            ask_l=1.10200,
            ask_c=1.10345,
        ),
        # m=6: Bid low=1.10095 <= stop (1.10100) -> T2 closes at SL (1.10100)
        _m1_bar(t0 + timedelta(minutes=6), 1.10340, 1.10345, 1.10095, 1.10100),
        *[_m1_bar(t0 + timedelta(minutes=m), 1.10100, 1.10110, 1.10095, 1.10105) for m in range(7, 10)],
    ]
    steps_a = [
        DecisionStep("scalp", t0 + timedelta(minutes=5), 0.00005, True, p_long),
        DecisionStep("scalp", t0 + timedelta(minutes=10), 0.00005, True, Reject("EUR_USD", "scalp", t0 + timedelta(minutes=10), "NO_SETUP")),
    ]
    res_a = simulate_stream(
        _stream_from_steps(cfg, bars_a, steps_a),
        bars_a,
        cfg,
        commission_per_lot=7.0,
    )
    assert res_a.metrics.trades_closed == 1
    tr_a = res_a.trades[0]
    assert tr_a.t1_exit_reason == "TP_T1"
    assert tr_a.t2_exit_reason == "SL"
    assert tr_a.exit_reason == "TP_T1+SL"
    # T1 (+1.5R) + T2 (-1.0R) => +0.25R gross minus commission
    assert tr_a.gross_pnl == pytest.approx(0.25 * tr_a.risk_money)
    assert tr_a.commission == pytest.approx(7.0 * (tr_a.lot_t1 + tr_a.lot_t2))
    assert tr_a.net_pnl == pytest.approx(tr_a.gross_pnl - tr_a.commission)

    # Case B: Same-M1-bar SL + TP touch strictly resolves as SL first (even when both T1 & T2 touch)
    p_tie = _make_plan(
        side="long",
        order_type="market",
        bar_close_utc=t0 + timedelta(minutes=5),
        entry=1.10200,
        stop=1.10100,
        t1=1.10350,
        t2=1.10500,
        r_distance=0.00100,
    )
    bars_b = [
        *[_m1_bar(t0 + timedelta(minutes=m), 1.10190, 1.10200, 1.10185, 1.10195) for m in range(5)],
        _m1_bar(t0 + timedelta(minutes=5), 1.10200, 1.10600, 1.10050, 1.10400),
        *[_m1_bar(t0 + timedelta(minutes=m), 1.10400, 1.10410, 1.10390, 1.10400) for m in range(6, 10)],
    ]
    res_b = simulate_stream(_stream_from_steps(cfg, bars_b, steps_a), bars_b, cfg)
    assert res_b.trades[0].t1_exit_reason == "SL"
    assert res_b.trades[0].t2_exit_reason == "SL"
    assert res_b.trades[0].exit_reason == "SL"
    assert res_b.trades[0].gross_pnl < 0

    # Case C: Short Market evaluates SL and TP on Ask (not Bid)
    p_short = _make_plan(
        side="short",
        order_type="market",
        bar_close_utc=t0 + timedelta(minutes=5),
        entry=1.10200,
        stop=1.10300,
        t1=1.10050,
        t2=1.09900,
        r_distance=0.00100,
    )
    bars_c = [
        *[_m1_bar(t0 + timedelta(minutes=m), 1.10205, 1.10210, 1.10195, 1.10200) for m in range(5)],
        # m=5: Bid low=1.10040 <= T1, BUT Ask low=1.10060 > T1 -> must NOT hit Short T1!
        _m1_bar(
            t0 + timedelta(minutes=5),
            1.10200,
            1.10210,
            1.10040,
            1.10190,
            ask_o=1.10210,
            ask_h=1.10220,
            ask_l=1.10060,
            ask_c=1.10200,
        ),
        # m=6: Bid high=1.10290 < stop (1.10300), BUT Ask high=1.10305 >= stop -> Short SL triggers on Ask!
        _m1_bar(
            t0 + timedelta(minutes=6),
            1.10190,
            1.10290,
            1.10180,
            1.10280,
            ask_o=1.10200,
            ask_h=1.10305,
            ask_l=1.10190,
            ask_c=1.10290,
        ),
        *[_m1_bar(t0 + timedelta(minutes=m), 1.10280, 1.10285, 1.10275, 1.10280) for m in range(7, 10)],
    ]
    steps_c = [
        DecisionStep("scalp", t0 + timedelta(minutes=5), 0.00005, True, p_short),
        DecisionStep("scalp", t0 + timedelta(minutes=10), 0.00005, True, Reject("EUR_USD", "scalp", t0 + timedelta(minutes=10), "NO_SETUP")),
    ]
    res_c = simulate_stream(_stream_from_steps(cfg, bars_c, steps_c), bars_c, cfg)
    assert res_c.trades[0].exit_reason == "SL"
    assert res_c.trades[0].entry_time_utc == t0 + timedelta(minutes=5)
    assert res_c.trades[0].exit_time_utc == t0 + timedelta(minutes=7)


# ---------------------------------------------------------------------------
# 5. Lifecycle Integration
# ---------------------------------------------------------------------------


def test_lifecycle_exits_and_cancellations_inside_simulator() -> None:
    """Verify MAX_HOLD, WEEKEND_FLAT, LIMIT_TTL_EXPIRED, LIMIT_VA_UNFROZEN, and LIMIT_T1_RUNAWAY."""
    # 5a: MAX_HOLD + LIMIT_TTL_EXPIRED + LIMIT_VA_UNFROZEN + LIMIT_T1_RUNAWAY
    cfg = _make_config(scalp_ttl=3, scalp_max_hold=4)
    t0 = datetime(2025, 1, 6, 10, 0, tzinfo=UTC)

    # Market trade held for 4 closed M5 bars -> closes with MAX_HOLD at t0 + 25m
    # + Limit 1 placed at t0 + 5m, unfrozen at t0 + 10m -> LIMIT_VA_UNFROZEN
    # + Limit 2 placed at t0 + 15m, T1 hit on bar t0 + 20m -> LIMIT_T1_RUNAWAY
    # + Limit 3 placed at t0 + 25m, expires after 3 bars at t0 + 40m -> LIMIT_TTL_EXPIRED
    bars: list[M1BidAskBar] = []
    for m in range(45):
        # Keep prices tightly near 1.10200 except at t0+15..20 where high touches 1.10520 (T1 runaway!)
        # Note Limit 2 entry=1.10050 so never filled, T1=1.10500 touched at m=17
        hi = 1.10520 if 15 <= m < 20 else 1.10220
        lo = 1.10180
        bars.append(_m1_bar(t0 + timedelta(minutes=m), 1.10200, hi, lo, 1.10210, spread=0.00005))

    p_mkt = _make_plan(
        side="long",
        order_type="market",
        bar_close_utc=t0 + timedelta(minutes=5),
        entry=1.10200,
        stop=1.09900,
        t1=1.10650,
        t2=1.11100,
        r_distance=0.00300,
    )
    p_lim_unfreeze = _make_plan(
        setup="acceptance",
        side="long",
        order_type="limit",
        bar_close_utc=t0 + timedelta(minutes=5),
        entry=1.10050,
        stop=1.09900,
        t1=1.10275,
        t2=1.10500,
        r_distance=0.00150,
        limit_ttl_bars=3,
    )
    p_lim_runaway = _make_plan(
        setup="acceptance",
        side="long",
        order_type="limit",
        bar_close_utc=t0 + timedelta(minutes=15),
        entry=1.10050,
        stop=1.09900,
        t1=1.10500,
        t2=1.10725,
        r_distance=0.00150,
        limit_ttl_bars=3,
    )
    p_lim_ttl = _make_plan(
        setup="acceptance",
        side="long",
        order_type="limit",
        bar_close_utc=t0 + timedelta(minutes=25),
        entry=1.10050,
        stop=1.09900,
        t1=1.10600,
        t2=1.10800,
        r_distance=0.00150,
        limit_ttl_bars=3,
    )

    steps = [
        DecisionStep("scalp", t0 + timedelta(minutes=5), 0.00005, True, p_mkt),
        DecisionStep("scalp", t0 + timedelta(minutes=10), 0.00005, False, Reject("EUR_USD", "scalp", t0 + timedelta(minutes=10), "NO_SETUP")),
        DecisionStep("scalp", t0 + timedelta(minutes=15), 0.00005, True, p_lim_runaway),
        DecisionStep("scalp", t0 + timedelta(minutes=20), 0.00005, True, Reject("EUR_USD", "scalp", t0 + timedelta(minutes=20), "NO_SETUP")),
        DecisionStep("scalp", t0 + timedelta(minutes=25), 0.00005, True, p_lim_ttl),
        DecisionStep("scalp", t0 + timedelta(minutes=30), 0.00005, True, Reject("EUR_USD", "scalp", t0 + timedelta(minutes=30), "NO_SETUP")),
        DecisionStep("scalp", t0 + timedelta(minutes=35), 0.00005, True, Reject("EUR_USD", "scalp", t0 + timedelta(minutes=35), "NO_SETUP")),
        DecisionStep("scalp", t0 + timedelta(minutes=40), 0.00005, True, Reject("EUR_USD", "scalp", t0 + timedelta(minutes=40), "NO_SETUP")),
    ]
    res = simulate_stream(_stream_from_steps(cfg, bars, steps), bars, cfg)
    assert res.metrics.trades_closed == 1
    assert res.trades[0].exit_reason == "MAX_HOLD"
    assert res.trades[0].exit_time_utc == t0 + timedelta(minutes=25)
    cancels = dict(res.cancel_reason_counts)
    assert cancels["LIMIT_T1_RUNAWAY"] == 1
    assert cancels["LIMIT_TTL_EXPIRED"] == 1

    # Separate clean check for LIMIT_VA_UNFROZEN
    bars_u = [_m1_bar(t0 + timedelta(minutes=m), 1.10200, 1.10220, 1.10180, 1.10210) for m in range(10)]
    steps_u = [
        DecisionStep("scalp", t0 + timedelta(minutes=5), 0.00005, True, p_lim_unfreeze),
        DecisionStep("scalp", t0 + timedelta(minutes=10), 0.00005, False, Reject("EUR_USD", "scalp", t0 + timedelta(minutes=10), "NO_SETUP")),
    ]
    res_u = simulate_stream(_stream_from_steps(cfg, bars_u, steps_u), bars_u, cfg)
    assert dict(res_u.cancel_reason_counts)["LIMIT_VA_UNFROZEN"] == 1

    # 5b: WEEKEND_FLAT at Friday 20:45 UTC closes open trade and cancels pending limit
    fri = datetime(2025, 1, 10, 20, 35, tzinfo=UTC)
    bars_fri = [_m1_bar(fri + timedelta(minutes=m), 1.10200, 1.10220, 1.10180, 1.10210) for m in range(10)]
    p_fri_mkt = _make_plan(
        side="long",
        order_type="market",
        bar_close_utc=fri + timedelta(minutes=5),
        entry=1.10200,
        stop=1.09900,
        t1=1.10650,
        t2=1.11100,
        r_distance=0.00300,
    )
    p_fri_lim = _make_plan(
        setup="acceptance",
        side="long",
        order_type="limit",
        bar_close_utc=fri + timedelta(minutes=5),
        entry=1.10050,
        stop=1.09900,
        t1=1.10275,
        t2=1.10500,
        r_distance=0.00150,
        limit_ttl_bars=12,
    )
    steps_fri = [
        DecisionStep("scalp", fri + timedelta(minutes=5), 0.00005, True, p_fri_mkt),
        DecisionStep("swing", fri + timedelta(minutes=5), 0.00005, True, p_fri_lim),
        DecisionStep("scalp", fri + timedelta(minutes=10), 0.00005, True, Reject("EUR_USD", "scalp", fri + timedelta(minutes=10), "WEEKEND_NO_NEW")),
        DecisionStep("swing", fri + timedelta(minutes=10), 0.00005, True, Reject("EUR_USD", "swing", fri + timedelta(minutes=10), "WEEKEND_NO_NEW")),
    ]
    res_fri = simulate_stream(
        _stream_from_steps(cfg, bars_fri, steps_fri, modes=("scalp", "swing")),
        bars_fri,
        cfg,
    )
    assert res_fri.metrics.trades_closed == 1
    assert res_fri.trades[0].exit_reason == "WEEKEND_FLAT"
    assert dict(res_fri.cancel_reason_counts)["WEEKEND_FLAT"] == 1


# ---------------------------------------------------------------------------
# 6. Risk, Commission, Daily Loss Cap Reset, & Combined Mode Shared Caps
# ---------------------------------------------------------------------------


def test_commission_daily_loss_cap_midnight_reset_and_combined_exposure_cap() -> None:
    """Verify DAILY_LOSS_CAP halts mid-day, unlocks at 00:00 UTC, and shared Scalp+Swing exposure cap holds."""
    cfg = _make_config()
    cfg["risk"]["daily_loss_pct"] = 0.50  # 0.50% = $50 loss triggers cap
    cfg["risk"]["swing_pct"] = 0.60  # two swing + one scalp would exceed max_open_pct=1.50

    day1 = datetime(2025, 1, 6, 23, 40, tzinfo=UTC)
    bars: list[M1BidAskBar] = []
    # 23:40..23:55 (15 mins) -> first Swing trade stops out losing ~$60 (> $50 daily loss cap!)
    for m in range(25):  # 23:40 .. 00:05 next UTC day
        t = day1 + timedelta(minutes=m)
        if m == 6:
            # 23:46 -> SL hit for Swing trade 1 (stop=1.10100)
            bars.append(_m1_bar(t, 1.10200, 1.10205, 1.10095, 1.10100))
        else:
            bars.append(_m1_bar(t, 1.10200, 1.10215, 1.10190, 1.10205))

    p_loss = _make_plan(
        mode="swing",
        side="long",
        order_type="market",
        bar_close_utc=day1 + timedelta(minutes=5),  # 23:45
        entry=1.10200,
        stop=1.10100,
        t1=1.10350,
        t2=1.10500,
        r_distance=0.00100,
        score_total=90.0,
    )
    p_halted = _make_plan(
        mode="scalp",
        side="long",
        order_type="market",
        bar_close_utc=day1 + timedelta(minutes=15),  # 23:55 same UTC day -> DAILY_LOSS_CAP!
        entry=1.10200,
        stop=1.10100,
        t1=1.10350,
        t2=1.10500,
        r_distance=0.00100,
        score_total=90.0,
    )
    p_unlocked = _make_plan(
        mode="scalp",
        side="long",
        order_type="market",
        bar_close_utc=day1 + timedelta(minutes=20),  # 00:00 next UTC day -> reset & approved!
        entry=1.10200,
        stop=1.10100,
        t1=1.10350,
        t2=1.10500,
        r_distance=0.00100,
        score_total=90.0,
    )
    p_cap = _make_plan(
        mode="swing",
        side="long",
        order_type="market",
        bar_close_utc=day1 + timedelta(minutes=20),  # 00:00 simultaneous Swing -> CURRENCY_CAP or risk
        entry=1.10200,
        stop=1.10100,
        t1=1.10350,
        t2=1.10500,
        r_distance=0.00100,
        score_total=90.0,
    )
    p_cap_3 = _make_plan(
        mode="swing",
        side="long",
        order_type="market",
        bar_close_utc=day1 + timedelta(minutes=25),  # 00:05 -> 2 ideas already open -> CURRENCY_CAP!
        entry=1.10200,
        stop=1.10100,
        t1=1.10350,
        t2=1.10500,
        r_distance=0.00100,
        score_total=90.0,
    )

    steps = [
        DecisionStep("scalp", day1 + timedelta(minutes=5), 0.00005, True, Reject("EUR_USD", "scalp", day1 + timedelta(minutes=5), "NO_SETUP")),
        DecisionStep("swing", day1 + timedelta(minutes=5), 0.00005, True, p_loss),
        DecisionStep("scalp", day1 + timedelta(minutes=15), 0.00005, True, p_halted),
        DecisionStep("scalp", day1 + timedelta(minutes=20), 0.00005, True, p_unlocked),
        DecisionStep("swing", day1 + timedelta(minutes=20), 0.00005, True, p_cap),
        DecisionStep("scalp", day1 + timedelta(minutes=25), 0.00005, True, p_cap_3),
    ]
    res = simulate_stream(
        _stream_from_steps(cfg, bars, steps, modes=("scalp", "swing")),
        bars,
        cfg,
        initial_equity=10_000.0,
        commission_per_lot=7.0,
    )
    rejects = dict(res.reject_reason_counts)
    assert rejects["DAILY_LOSS_CAP"] == 1
    assert rejects["CURRENCY_CAP"] == 1
    assert res.metrics.orders_placed == 3  # p_loss, p_unlocked, p_cap


# ---------------------------------------------------------------------------
# 7. Basis-Noise + 1-Bar Slippage Stress Test & Random Control
# ---------------------------------------------------------------------------


def test_stress_mode_basis_jitter_slippage_abort_and_random_control(tmp_path: Path) -> None:
    """Stress mode applies basis + 1-bar slippage deterministically and aborts BASIS_TOO_WIDE; random control reproduces."""
    cfg = _make_config()
    t0 = datetime(2025, 1, 6, 10, 0, tzinfo=UTC)
    bars: list[M1BidAskBar] = [
        *[_m1_bar(t0 + timedelta(minutes=m), 1.10190, 1.10200, 1.10185, 1.10195) for m in range(5)],
        # m=5 (next bar after 10:05): ask_open=1.10215 (1.5 pips slippage above plan.entry=1.10200!)
        _m1_bar(
            t0 + timedelta(minutes=5),
            1.10210,
            1.10220,
            1.10200,
            1.10215,
            ask_o=1.10215,
            ask_h=1.10225,
            ask_l=1.10205,
            ask_c=1.10220,
        ),
        *[_m1_bar(t0 + timedelta(minutes=m), 1.10215, 1.10900, 1.10210, 1.10850) for m in range(6, 15)],
    ]
    plan = _make_plan(
        side="long",
        order_type="market",
        bar_close_utc=t0 + timedelta(minutes=5),
        entry=1.10200,
        stop=1.10000,
        t1=1.10500,
        t2=1.10800,
        r_distance=0.00200,
    )
    steps = [
        DecisionStep("scalp", t0 + timedelta(minutes=5), 0.00005, True, plan),
        DecisionStep("scalp", t0 + timedelta(minutes=10), 0.00005, True, Reject("EUR_USD", "scalp", t0 + timedelta(minutes=10), "NO_SETUP")),
        DecisionStep("scalp", t0 + timedelta(minutes=15), 0.00005, True, Reject("EUR_USD", "scalp", t0 + timedelta(minutes=15), "NO_SETUP")),
    ]
    stream = _stream_from_steps(cfg, bars, steps)

    stress = StressConfig(seed=42, basis_min_pips=0.3, basis_max_pips=0.8, slippage_bars=1)
    s1 = simulate_stream(stream, bars, cfg, stress=stress)
    s2 = simulate_stream(stream, bars, cfg, stress=stress)
    assert s1.metrics == s2.metrics
    assert s1.trades == s2.trades
    assert s1.trades[0].entry_time_utc == t0 + timedelta(minutes=6)
    assert abs(s1.trades[0].basis) >= 0.00003
    assert abs(s1.trades[0].basis) <= 0.00008
    # Entry = next bar ask_open (1.10215) + basis
    assert s1.trades[0].entry == pytest.approx(1.10215 + s1.trades[0].basis)
    assert s1.trades[0].stop == pytest.approx(1.10000 + s1.trades[0].basis)

    # Basis exceeding guards.max_basis_pips (1.0) aborts cleanly with BASIS_TOO_WIDE
    wide_stress = StressConfig(seed=7, basis_min_pips=1.1, basis_max_pips=1.5, slippage_bars=1)
    s_wide = simulate_stream(stream, bars, cfg, stress=wide_stress)
    assert s_wide.metrics.orders_placed == 0
    assert dict(s_wide.reject_reason_counts)["BASIS_TOO_WIDE"] == 1

    # Random-level control over a richer multi-day synthetic dataset
    data_dir = tmp_path / "oanda"
    cfg_path = _write_config(tmp_path / "config.yaml", cfg)
    multi_bars = _build_multi_signal_m1_stream(datetime(2025, 1, 6, 0, 0, tzinfo=UTC))
    _write_bars_by_day(data_dir, "EUR_USD", multi_bars)
    base_res = run_backtest(
        config_path=cfg_path,
        data_dir=data_dir,
        pair="EUR_USD",
        modes=("scalp", "swing"),
        start_date=date(2025, 1, 6),
        end_date=date(2025, 1, 6),
    )
    ctrl_1 = run_random_control(base_res, multi_bars, cfg, seeds=[10, 11, 12])
    ctrl_2 = run_random_control(base_res, multi_bars, cfg, seeds=[10, 11, 12])
    assert isinstance(ctrl_1, RandomControlResult)
    assert ctrl_1 == ctrl_2
    assert ctrl_1.trade_count_per_seed == base_res.metrics.trades_closed
    assert len(ctrl_1.per_seed_metrics) == 3
    for m in ctrl_1.per_seed_metrics:
        assert m.trades_closed == base_res.metrics.trades_closed


# ---------------------------------------------------------------------------
# 8. Diagnostic Slices, --scalp-accept-tf 30 Override, & CLI Atomic Exports
# ---------------------------------------------------------------------------


def test_diagnostic_slices_scalp_accept_tf_override_and_cli_atomic_exports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify diagnostic slices, --scalp-accept-tf 30 without mutating config.yaml, and atomic CSV/JSON exports."""
    cfg = _make_config()
    cfg_path = _write_config(tmp_path / "config.yaml", cfg)
    original_yaml = cfg_path.read_text(encoding="utf-8")
    data_dir = tmp_path / "oanda"
    multi_bars = _build_multi_signal_m1_stream(datetime(2025, 1, 6, 0, 0, tzinfo=UTC))
    _write_bars_by_day(data_dir, "EUR_USD", multi_bars)

    out_csv = tmp_path / "reports" / "m30_trades.csv"
    out_json = tmp_path / "reports" / "m30_report.json"

    real_replace = os.replace
    attempts = {"n": 0}

    def flaky_replace(src: Any, dst: Any) -> None:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise PermissionError("simulated Windows lock")
        real_replace(src, dst)

    monkeypatch.setattr(backtest.os, "replace", flaky_replace)

    rc = main(
        [
            "--config",
            str(cfg_path),
            "--data-dir",
            str(data_dir),
            "--pair",
            "EUR_USD",
            "--mode",
            "both",
            "--start",
            "2025-01-06",
            "--end",
            "2025-01-06",
            "--scalp-accept-tf",
            "30",
            "--control-seeds",
            "2",
            "--out-csv",
            str(out_csv),
            "--out-json",
            str(out_json),
        ]
    )
    assert rc == 0
    assert attempts["n"] >= 2
    assert cfg_path.read_text(encoding="utf-8") == original_yaml  # Never mutated!
    assert out_csv.exists()
    assert out_json.exists()
    assert not out_csv.with_name(f"{out_csv.name}.tmp").exists()
    assert not out_json.with_name(f"{out_json.name}.tmp").exists()

    with out_csv.open("r", encoding="utf-8", newline="") as handle:
        csv_rows = list(csv.DictReader(handle))
    report = json.loads(out_json.read_text(encoding="utf-8"))

    assert report["scalp_accept_tf"] == 30
    assert len(csv_rows) == report["metrics"]["trades_closed"]
    assert report["metrics"]["trades_closed"] >= 1
    assert "random_control" in report
    assert len(report["random_control"]["per_seed_metrics"]) == 2
    for slice_name in (
        "by_mode",
        "by_setup",
        "by_volume_bucket",
        "by_utc_hour",
        "by_session",
        "by_score_bucket",
    ):
        total_in_slice = sum(item["trades"] for item in report["slices"][slice_name])
        assert total_in_slice == report["metrics"]["trades_closed"]


def test_diagnostic_slices_all_buckets_and_sessions_exact_partition() -> None:
    """Verify every mode, setup, volume bucket, score bucket, and session slice buckets accurately."""
    cfg = _make_config()
    day = datetime(2025, 1, 6, 0, 0, tzinfo=UTC)
    bars: list[M1BidAskBar] = []
    # Build 24 hours of M1 bars: every hour has an entry at HH:05 and immediate TP/SL by HH:08
    # Trigger 4 trades across the 4 sessions (02:05 Asia, 09:05 London, 15:05 NY, 22:05 Late)
    # covering scalp+swing, rejection+acceptance, vol <1.0/1.0-1.2/>=1.2, score 70-79/80-89/90-100.
    for h in range(24):
        base = day + timedelta(hours=h)
        for m in range(60):
            t = base + timedelta(minutes=m)
            if m == 6:
                # Immediately after HH:05 entry, rally to hit T1 & T2
                bars.append(_m1_bar(t, 1.10200, 1.10600, 1.10195, 1.10550))
            else:
                bars.append(_m1_bar(t, 1.10200, 1.10210, 1.10190, 1.10200))

    p_asia = _make_plan(
        mode="scalp",
        setup="rejection",
        side="long",
        order_type="market",
        bar_close_utc=day + timedelta(hours=2, minutes=5),
        score_total=75.0,
        rel_volume=0.8,
    )
    p_london = _make_plan(
        mode="swing",
        setup="acceptance",
        side="long",
        order_type="limit",
        bar_close_utc=day + timedelta(hours=9, minutes=0),
        entry=1.10200,
        stop=1.10100,
        t1=1.10350,
        t2=1.10500,
        r_distance=0.00100,
        limit_ttl_bars=12,
        score_total=85.0,
        rel_volume=1.1,
    )
    p_ny = _make_plan(
        mode="scalp",
        setup="rejection",
        side="long",
        order_type="market",
        bar_close_utc=day + timedelta(hours=15, minutes=5),
        score_total=95.0,
        rel_volume=1.5,
    )
    p_late = _make_plan(
        mode="swing",
        setup="acceptance",
        side="long",
        order_type="market",
        bar_close_utc=day + timedelta(hours=22, minutes=5),
        score_total=72.0,
        rel_volume=1.2,
    )
    steps = [
        DecisionStep("scalp", day + timedelta(hours=2, minutes=5), 0.00005, True, p_asia),
        DecisionStep("swing", day + timedelta(hours=9, minutes=0), 0.00005, True, p_london),
        DecisionStep("swing", day + timedelta(hours=9, minutes=15), 0.00005, True, Reject("EUR_USD", "swing", day + timedelta(hours=9, minutes=15), "NO_SETUP")),
        DecisionStep("scalp", day + timedelta(hours=15, minutes=5), 0.00005, True, p_ny),
        DecisionStep("swing", day + timedelta(hours=22, minutes=5), 0.00005, True, p_late),
        DecisionStep("scalp", day + timedelta(hours=23, minutes=55), 0.00005, True, Reject("EUR_USD", "scalp", day + timedelta(hours=23, minutes=55), "NO_SETUP")),
    ]
    res = simulate_stream(
        _stream_from_steps(cfg, bars, steps, modes=("scalp", "swing")),
        bars,
        cfg,
    )
    assert res.metrics.trades_closed == 4
    assert {s.label: s.trades for s in res.slices.by_mode} == {"scalp": 2, "swing": 2}
    assert {s.label: s.trades for s in res.slices.by_setup} == {"rejection": 2, "acceptance": 2}
    assert {s.label: s.trades for s in res.slices.by_volume_bucket} == {
        "<1.0": 1,
        "1.0-1.2": 1,
        ">=1.2": 2,
    }
    assert {s.label: s.trades for s in res.slices.by_score_bucket} == {
        "70-79": 2,
        "80-89": 1,
        "90-100": 1,
    }
    assert {s.label: s.trades for s in res.slices.by_session} == {
        "Asia (00-07)": 1,
        "London (07-13)": 1,
        "NY (13-21)": 1,
        "Late (21-24)": 1,
    }
    hour_counts = {s.label: s.trades for s in res.slices.by_utc_hour if s.trades > 0}
    assert hour_counts == {"02": 1, "09": 1, "15": 1, "22": 1}


# ---------------------------------------------------------------------------
# 11. Multi-Core Workers & Deterministic Parallel Execution
# ---------------------------------------------------------------------------


def test_resolve_worker_count_auto_and_windows_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Worker resolver respects Windows 61-handle cap and 0=auto CPU-1 logic."""
    assert resolve_worker_count(1) == 1
    assert resolve_worker_count(4) == 4
    assert resolve_worker_count(128) == 61

    with pytest.raises(ValueError, match="workers"):
        resolve_worker_count(-1)

    monkeypatch.setattr(os, "process_cpu_count", lambda: 1, raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 1)
    assert resolve_worker_count(0) == 1

    monkeypatch.setattr(os, "process_cpu_count", lambda: 12, raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 12)
    assert resolve_worker_count(0) == 11

    monkeypatch.setattr(os, "process_cpu_count", lambda: 96, raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 96)
    assert resolve_worker_count(0) == 61


def test_workers_parallel_deterministic_bit_for_bit_parity(tmp_path: Path) -> None:
    """workers=4 and workers=0 match workers=1 bit-for-bit across runs and scenarios."""
    cfg = _make_config()
    cfg_path = _write_config(tmp_path / "config.yaml", cfg)
    data_dir = tmp_path / "oanda"
    start_t = datetime(2025, 1, 6, 0, 0, tzinfo=UTC)
    bars = _build_multi_signal_m1_stream(start_t)
    _write_bars_by_day(data_dir, "EUR_USD", bars)

    stream_w1 = build_decision_stream(
        bars,
        "EUR_USD",
        ("scalp", "swing"),
        cfg,
        start_date=date(2025, 1, 6),
        end_date=date(2025, 1, 7),
        workers=1,
    )
    stream_w4 = build_decision_stream(
        bars,
        "EUR_USD",
        ("scalp", "swing"),
        cfg,
        start_date=date(2025, 1, 6),
        end_date=date(2025, 1, 7),
        workers=4,
    )
    assert stream_w1 == stream_w4

    res_w1 = run_backtest(
        config_path=cfg_path,
        data_dir=data_dir,
        pair="EUR_USD",
        modes=("scalp", "swing"),
        start_date=date(2025, 1, 6),
        end_date=date(2025, 1, 7),
        workers=1,
    )
    res_w4 = run_backtest(
        config_path=cfg_path,
        data_dir=data_dir,
        pair="EUR_USD",
        modes=("scalp", "swing"),
        start_date=date(2025, 1, 6),
        end_date=date(2025, 1, 7),
        workers=4,
    )

    assert res_w1 == res_w4

    ctrl_w1 = run_random_control(res_w1, bars, cfg, seeds=4, workers=1)
    ctrl_w4 = run_random_control(res_w1, bars, cfg, seeds=4, workers=4)
    assert ctrl_w1 == ctrl_w4

    scenarios = (
        BacktestScenario(
            name="base_zero",
            stream=stream_w1,
            m1_bars=tuple(bars),
            config=cfg,
            commission_per_lot=0.0,
            exit_override=ExitOverrideConfig(),
        ),
        BacktestScenario(
            name="stage1_be",
            stream=stream_w1,
            m1_bars=tuple(bars),
            config=cfg,
            commission_per_lot=7.0,
            exit_override=ExitOverrideConfig(move_t2_be_on_t1_fill=True),
        ),
        BacktestScenario(
            name="capped_front_run",
            stream=stream_w1,
            m1_bars=tuple(bars),
            config=cfg,
            commission_per_lot=7.0,
            exit_override=ExitOverrideConfig(
                move_t2_be_on_t1_fill=True,
                tp_front_run_pct=0.85,
                max_t1_r=1.2,
                max_t2_r=2.5,
            ),
        ),
        BacktestScenario(
            name="step_lock",
            stream=stream_w1,
            m1_bars=tuple(bars),
            config=cfg,
            commission_per_lot=0.0,
            exit_override=ExitOverrideConfig(
                move_t2_be_on_t1_fill=True,
                max_t1_r=1.5,
                max_t2_r=3.0,
                step_lock_trigger_r=2.0,
                step_lock_sl_r=1.0,
            ),
        ),
    )
    out_w1 = run_backtest_scenarios(scenarios, workers=1)
    out_w4 = run_backtest_scenarios(scenarios, workers=4)
    assert [o.name for o in out_w1] == [o.name for o in out_w4]
    for o1, o4 in zip(out_w1, out_w4, strict=True):
        assert o1.result == o4.result

    csv1 = tmp_path / "w1.csv"
    csv4 = tmp_path / "w4.csv"
    assert (
        main(
            [
                "--config",
                str(cfg_path),
                "--data-dir",
                str(data_dir),
                "--pair",
                "EUR_USD",
                "--mode",
                "scalp",
                "--mode",
                "swing",
                "--start",
                "2025-01-06",
                "--end",
                "2025-01-07",
                "--workers",
                "1",
                "--out-csv",
                str(csv1),
            ]
        )
        == 0
    )
    assert (
        main(
            [
                "--config",
                str(cfg_path),
                "--data-dir",
                str(data_dir),
                "--pair",
                "EUR_USD",
                "--mode",
                "scalp",
                "--mode",
                "swing",
                "--start",
                "2025-01-06",
                "--end",
                "2025-01-07",
                "--workers",
                "0",
                "--out-csv",
                str(csv4),
            ]
        )
        == 0
    )
    assert csv1.read_text(encoding="utf-8") == csv4.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 12. Simulator-Only ExitOverrideConfig Mechanics
# ---------------------------------------------------------------------------


def test_exit_override_default_preserves_baseline_bit_for_bit() -> None:
    """ExitOverrideConfig() with defaults matches exit_override=None bit-for-bit."""
    cfg = _make_config()
    day = datetime(2025, 1, 6, 0, 0, tzinfo=UTC)
    bars: list[M1BidAskBar] = []
    for m in range(25):
        t = day + timedelta(minutes=m)
        bars.append(_m1_bar(t, 1.10200, 1.10220, 1.10180, 1.10200))
    # Spike to T1 (1.10350) then drop through initial SL (1.10100)
    bars.append(_m1_bar(day + timedelta(minutes=25), 1.10200, 1.10360, 1.10190, 1.10310))
    bars.append(_m1_bar(day + timedelta(minutes=26), 1.10300, 1.10310, 1.10080, 1.10090))

    plan = _make_plan(
        mode="scalp",
        setup="rejection",
        side="long",
        order_type="market",
        bar_close_utc=day + timedelta(minutes=24),
        entry=1.10200,
        stop=1.10100,
        t1=1.10350,
        t2=1.10500,
        r_distance=0.00100,
    )
    steps = [DecisionStep("scalp", day + timedelta(minutes=24), 0.00005, True, plan)]
    stream = _stream_from_steps(cfg, bars, steps, modes=("scalp",))

    base = simulate_stream(stream, bars, cfg)
    with_default = simulate_stream(stream, bars, cfg, exit_override=ExitOverrideConfig())

    assert base == with_default


def test_exit_override_move_t2_be_soft_be_front_run_caps_and_step_lock() -> None:
    """Verify BE-on-T1 (zero same-bar lookahead), soft-BE, front-run, caps, and step-lock."""
    cfg = _make_config()
    day = datetime(2025, 1, 6, 0, 0, tzinfo=UTC)

    # Plan: long entry=1.10200, SL=1.10100 (1R=10p), T1=1.10400 (2.0R), T2=1.10600 (4.0R)
    plan = _make_plan(
        mode="scalp",
        setup="rejection",
        side="long",
        order_type="market",
        bar_close_utc=day + timedelta(minutes=1),
        entry=1.10200,
        stop=1.10100,
        t1=1.10400,
        t2=1.10600,
        r_distance=0.00100,
    )

    # 1) move_t2_be_on_t1_fill without same-bar lookahead:
    # Bar m=1 opens 01m..02m -> step bar_close_utc=02m enters at 1.10200.
    # Bar m=2 (02m..03m): bid_h hits T1=1.10400 AND bid_l drops to 1.10150 (> initial SL 1.10100).
    #   Same-bar NO-LOOKAHEAD: T2 must NOT get stopped at BE on m=2 even though bid_l <= 1.10202!
    # Bar m=3 (03m..04m): bid_o=1.10300, bid_l drops to 1.10190 -> T2 stops at BE+0.2p = 1.10202.
    be_bars = [
        _m1_bar(day, 1.10200, 1.10210, 1.10190, 1.10200),
        _m1_bar(day + timedelta(minutes=1), 1.10200, 1.10205, 1.10195, 1.10200),
        _m1_bar(day + timedelta(minutes=2), 1.10205, 1.10410, 1.10150, 1.10300),
        _m1_bar(day + timedelta(minutes=3), 1.10300, 1.10305, 1.10190, 1.10195),
    ]
    end_reject = DecisionStep(
        "scalp",
        day + timedelta(minutes=4),
        0.00005,
        True,
        Reject("EUR_USD", "scalp", day + timedelta(minutes=4), "NO_SETUP"),
    )
    steps = [
        DecisionStep("scalp", day + timedelta(minutes=1), 0.00005, True, plan),
        end_reject,
    ]
    be_stream = _stream_from_steps(cfg, be_bars, steps, modes=("scalp",))

    be_res = simulate_stream(
        be_stream,
        be_bars,
        cfg,
        commission_per_lot=0.0,
        exit_override=ExitOverrideConfig(move_t2_be_on_t1_fill=True, be_buffer_pips=0.2),
    )
    assert be_res.metrics.trades_closed == 1
    tr_be = be_res.trades[0]
    assert tr_be.t1_exit_reason == "TP_T1"
    assert tr_be.t2_exit_reason == "SL"
    assert tr_be.exit_time_utc == day + timedelta(minutes=4)  # exited on m=3, NOT m=2
    assert tr_be.t2_exit_price == pytest.approx(1.10202, abs=1e-7)

    # 2) tp_front_run_pct + max_t1_r + max_t2_r + soft_be_trigger_r:
    # With tp_front_run_pct=0.85: raw T1=2.0*0.85=1.7R (1.10370), T2=4.0*0.85=3.4R (1.10540).
    # With max_t1_r=1.2, max_t2_r=2.5 -> capped T1=1.2R=1.10320, T2=2.5R=1.10450.
    # soft_be_trigger_r=0.9: m=2 reaches 0.95R (1.10295, below T1=1.10320), m=3 hits 1.10201 -> both legs stop at BE+0.2p=1.10202.
    soft_bars = [
        _m1_bar(day, 1.10200, 1.10210, 1.10190, 1.10200),
        _m1_bar(day + timedelta(minutes=1), 1.10200, 1.10205, 1.10195, 1.10200),
        _m1_bar(day + timedelta(minutes=2), 1.10205, 1.10295, 1.10180, 1.10250),
        _m1_bar(day + timedelta(minutes=3), 1.10240, 1.10245, 1.10200, 1.10205),
    ]
    soft_stream = _stream_from_steps(cfg, soft_bars, steps, modes=("scalp",))
    soft_res = simulate_stream(
        soft_stream,
        soft_bars,
        cfg,
        commission_per_lot=0.0,
        exit_override=ExitOverrideConfig(
            soft_be_trigger_r=0.9,
            be_buffer_pips=0.2,
            tp_front_run_pct=0.85,
            max_t1_r=1.2,
            max_t2_r=2.5,
        ),
    )
    assert soft_res.metrics.trades_closed == 1
    tr_soft = soft_res.trades[0]
    assert tr_soft.t1 == pytest.approx(1.10320, abs=1e-7)
    assert tr_soft.t2 == pytest.approx(1.10450, abs=1e-7)
    assert tr_soft.t1_exit_reason == "SL"
    assert tr_soft.t2_exit_reason == "SL"
    assert tr_soft.t1_exit_price == pytest.approx(1.10202, abs=1e-7)
    assert tr_soft.t2_exit_price == pytest.approx(1.10202, abs=1e-7)

    # 3) step_lock_trigger_r=2.0 -> step_lock_sl_r=1.0 (with max_t1_r=1.5, max_t2_r=3.0):
    # m=2 hits T1=1.5R (1.10350) and MFE=2.1R (1.10410) -> step lock moves T2 SL to +1.0R (1.10300, strictly tighter than BE+0.2p!).
    # m=3 pulls back to 1.10290 -> T2 stops at +1.0R = 1.10300.
    lock_bars = [
        _m1_bar(day, 1.10200, 1.10210, 1.10190, 1.10200),
        _m1_bar(day + timedelta(minutes=1), 1.10200, 1.10205, 1.10195, 1.10200),
        _m1_bar(day + timedelta(minutes=2), 1.10205, 1.10410, 1.10200, 1.10380),
        _m1_bar(day + timedelta(minutes=3), 1.10360, 1.10365, 1.10290, 1.10295),
    ]
    lock_stream = _stream_from_steps(cfg, lock_bars, steps, modes=("scalp",))
    lock_res = simulate_stream(
        lock_stream,
        lock_bars,
        cfg,
        commission_per_lot=0.0,
        exit_override=ExitOverrideConfig(
            move_t2_be_on_t1_fill=True,
            max_t1_r=1.5,
            max_t2_r=3.0,
            step_lock_trigger_r=2.0,
            step_lock_sl_r=1.0,
        ),
    )
    assert lock_res.metrics.trades_closed == 1
    tr_lock = lock_res.trades[0]
    assert tr_lock.t1_exit_reason == "TP_T1"
    assert tr_lock.t1_exit_price == pytest.approx(1.10350, abs=1e-7)
    assert tr_lock.t2_exit_reason == "SL"
    assert tr_lock.t2_exit_price == pytest.approx(1.10300, abs=1e-7)

    # 4) Short-side symmetry for BE-on-T1 and step-lock (+2.0R -> +1.0R):
    short_plan = _make_plan(
        mode="scalp",
        setup="rejection",
        side="short",
        order_type="market",
        bar_close_utc=day + timedelta(minutes=1),
        entry=1.10200,
        stop=1.10300,
        t1=1.10000,
        t2=1.09800,
        r_distance=0.00100,
    )
    short_steps = [
        DecisionStep("scalp", day + timedelta(minutes=1), 0.00005, True, short_plan),
        end_reject,
    ]
    short_bars = [
        _m1_bar(day, 1.10200, 1.10210, 1.10190, 1.10200),
        _m1_bar(day + timedelta(minutes=1), 1.10200, 1.10205, 1.10195, 1.10200),
        _m1_bar(day + timedelta(minutes=2), 1.10190, 1.10200, 1.09985, 1.10020),
        _m1_bar(day + timedelta(minutes=3), 1.10030, 1.10110, 1.10025, 1.10105),
    ]
    short_stream = _stream_from_steps(cfg, short_bars, short_steps, modes=("scalp",))
    short_res = simulate_stream(
        short_stream,
        short_bars,
        cfg,
        commission_per_lot=0.0,
        exit_override=ExitOverrideConfig(
            move_t2_be_on_t1_fill=True,
            max_t1_r=1.5,
            max_t2_r=3.0,
            step_lock_trigger_r=2.0,
            step_lock_sl_r=1.0,
        ),
    )
    assert short_res.metrics.trades_closed == 1
    tr_short = short_res.trades[0]
    assert tr_short.t1_exit_reason == "TP_T1"
    assert tr_short.t1_exit_price == pytest.approx(1.10050, abs=1e-7)
    assert tr_short.t2_exit_reason == "SL"
    assert tr_short.t2_exit_price == pytest.approx(1.10100, abs=1e-7)


def test_bench_v71_exits_variants_oos_guard_and_parallel_execution(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Benchmark runner exposes all 7 V7.1 variants, enforces OOS guard, and runs parallel IS."""
    assert [v.name for v in EXIT_VARIANTS] == [
        "V7_BASELINE",
        "STAGE1_BE_ON_T1",
        "CAP_T1_1.2R_T2_2.5R_BE",
        "CAP_T1_1.5R_T2_3.0R_BE",
        "FRONT_RUN_85_BE",
        "SOFT_BE_0.9R_CAP_1.5_2.5",
        "STEP_LOCK_2R_TO_1R_CAP",
    ]

    cfg = _make_config()
    cfg_path = _write_config(tmp_path / "config.yaml", cfg)
    data_dir = tmp_path / "oanda"
    start_t = datetime(2025, 1, 6, 0, 0, tzinfo=UTC)
    bars = _build_multi_signal_m1_stream(start_t)
    _write_bars_by_day(data_dir, "EUR_USD", bars)

    # OOS guard must reject >= 2025-12-13
    with pytest.raises(ValueError, match="OOS"):
        run_benchmark(
            config_path=cfg_path,
            data_dir=data_dir,
            start_date=date(2025, 1, 6),
            end_date=date(2025, 12, 13),
            workers=2,
        )
    assert (
        bench_main(
            [
                "--config",
                str(cfg_path),
                "--data-dir",
                str(data_dir),
                "--end",
                "2025-12-13",
            ]
        )
        == 1
    )

    report = run_benchmark(
        config_path=cfg_path,
        data_dir=data_dir,
        start_date=date(2025, 1, 6),
        end_date=date(2025, 1, 7),
        workers=2,
        measure_speedup=True,
    )
    assert report.pairs == ("EUR_USD",)
    assert report.parity_verified is True
    assert len(report.rows) == 28  # 7 variants x 2 modes x 2 commission tiers
    md = format_markdown_report(report)
    assert "Scalp — $0/lot Commission" in md
    assert "Swing — $0/lot Commission" in md
    assert "Scalp — $7/lot Commission" in md
    assert "Swing — $7/lot Commission" in md
    assert "speedup" in md

    rc = bench_main(
        [
            "--config",
            str(cfg_path),
            "--data-dir",
            str(data_dir),
            "--start",
            "2025-01-06",
            "--end",
            "2025-01-07",
            "--workers",
            "1",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "CAP_T1_1.2R_T2_2.5R_BE" in out




