"""Offline tests for ``tools/replay.py`` (Task 11: Historical Replay Exporter)."""

from __future__ import annotations

import csv
from dataclasses import FrozenInstanceError
from datetime import UTC, date, datetime, timedelta
import json
import logging
import os
from pathlib import Path
from typing import Any

import pytest
import yaml

from core import brain
from core.types import BrainState, OrderPlan, Reject, Snapshot
from execution.oanda_download import M1BidAskBar, daily_file_path, write_daily_file
from tools import replay
from tools.replay import (
    CSV_COLUMNS,
    ReplaySummary,
    default_tick_and_pip,
    infer_date_range,
    main,
    replay_mode,
    run_replay,
)

EXPECTED_CSV_COLUMNS: tuple[str, ...] = (
    "pair",
    "mode",
    "bar_close_utc",
    "decision_kind",
    "reject_reason",
    "setup",
    "side",
    "edge",
    "order_type",
    "entry",
    "stop",
    "t1",
    "t2",
    "r_distance",
    "excursion_atr",
    "limit_ttl_bars",
    "score_total",
    "factor_value",
    "factor_poc",
    "factor_agreement",
    "factor_participation",
    "factor_cost_room",
    "pts_value",
    "pts_poc",
    "pts_agreement",
    "pts_participation",
    "pts_cost_room",
    "raw_excursion_atr",
    "raw_poc_migration",
    "raw_directional_poc_mig",
    "raw_poc_diff_bins",
    "raw_edge_diff_bins",
    "raw_rel_volume",
    "raw_spread_r_ratio",
    "raw_t1_r",
    "spread",
    "utc_hour",
    "utc_weekday",
)


def _make_config(
    *,
    pairs: list[str] | None = None,
    atr_period: int = 14,
    scalp_window: int = 24,
    swing_window: int = 16,
    swing_accept_tf: int = 60,
    poc_migration_bars: int = 12,
    scalp_enabled: bool = True,
    swing_enabled: bool = True,
) -> dict[str, Any]:
    """Return a clean config dict matching ``config.yaml`` schema for fast offline tests."""
    return {
        "pairs": pairs or ["EUR_USD"],
        "data_source": "oanda",
        "guards": {
            "weekend_no_new_utc": "19:30",
            "weekend_flat_utc": "20:45",
            "max_basis_pips": 1.0,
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
            "enabled": scalp_enabled,
            "allow_rejection": True,
            "allow_acceptance": True,
            "decision_tf_min": 5,
            "window_bars": scalp_window,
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
            "enabled": swing_enabled,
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


def _write_config(path: Path, cfg: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return path


def _m1_bid_ask(
    open_time: datetime,
    bid_o: float,
    bid_h: float,
    bid_l: float,
    bid_c: float,
    *,
    spread: float = 0.00005,
    volume: int = 20,
    precision: int = 6,
) -> M1BidAskBar:
    """Construct a valid ``M1BidAskBar`` with deterministic Bid/Ask OHLC."""
    bo = round(bid_o, precision)
    bh = round(bid_h, precision)
    bl = round(bid_l, precision)
    bc = round(bid_c, precision)
    return M1BidAskBar(
        open_time_utc=open_time,
        close_time_utc=open_time + timedelta(minutes=1),
        bid_o=bo,
        bid_h=bh,
        bid_l=bl,
        bid_c=bc,
        ask_o=round(bo + spread, precision),
        ask_h=round(bh + spread, precision),
        ask_l=round(bl + spread, precision),
        ask_c=round(bc + spread, precision),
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
    skip_minute_offsets: frozenset[int] = frozenset(),
    precision: int = 6,
) -> list[M1BidAskBar]:
    """Build up to 5 M1 Bid/Ask bars inside one 5-minute window."""
    o = round(open_p, precision)
    h = round(high_p, precision)
    lo = round(low_p, precision)
    c = round(close_p, precision)
    mid = round((o + c) / 2.0, precision)
    a = mid if poc_anchor is None else round(min(h, max(lo, poc_anchor)), precision)

    specs = (
        (0, o, h, lo, a, edge_vol),
        (1, a, a, a, a, anchor_vol),
        (2, a, a, a, a, anchor_vol),
        (3, a, a, a, a, anchor_vol),
        (4, a, max(a, c), min(a, c), c, edge_vol),
    )
    bars: list[M1BidAskBar] = []
    for offset, bo, bh, bl, bc, vol in specs:
        if offset in skip_minute_offsets:
            continue
        bars.append(
            _m1_bid_ask(
                start_time + timedelta(minutes=offset),
                bo,
                bh,
                bl,
                bc,
                spread=spread,
                volume=vol,
                precision=precision,
            )
        )
    return bars


def _build_balanced_m5_m1_stream(
    num_m5_bars: int,
    *,
    start_time: datetime,
    base_price: float = 1.10200,
    pip: float = 0.0001,
    spread: float = 0.00005,
    precision: int = 6,
) -> list[M1BidAskBar]:
    """Create ``num_m5_bars`` of balanced M1 Bid/Ask bars around ``base_price``."""
    bars: list[M1BidAskBar] = []
    quiet_start = max(24, num_m5_bars - 6)
    for idx in range(num_m5_bars):
        t = start_time + timedelta(minutes=5 * idx)
        if idx < quiet_start:
            mod = idx % 4
            if mod == 0:
                op, hi, lo, cl = (
                    base_price + 16 * pip,
                    base_price + 19 * pip,
                    base_price + 15 * pip,
                    base_price + 18 * pip,
                )
                anchor, a_vol, e_vol = base_price + 17 * pip, 40, 20
            elif mod == 1:
                op, hi, lo, cl = (
                    base_price - 16 * pip,
                    base_price - 15 * pip,
                    base_price - 19 * pip,
                    base_price - 18 * pip,
                )
                anchor, a_vol, e_vol = base_price - 17 * pip, 40, 20
            else:
                op, hi, lo, cl = (
                    base_price - 1 * pip,
                    base_price + 2 * pip,
                    base_price - 2 * pip,
                    base_price + 1 * pip,
                )
                anchor, a_vol, e_vol = base_price, 45, 15
        else:
            if idx % 2 == 0:
                op, hi, lo, cl = (
                    base_price - 1 * pip,
                    base_price + 2 * pip,
                    base_price - 2 * pip,
                    base_price + 1 * pip,
                )
                anchor, a_vol, e_vol = base_price, 20, 10
            else:
                op, hi, lo, cl = (
                    base_price,
                    base_price + 3 * pip,
                    base_price - 1 * pip,
                    base_price + 2 * pip,
                )
                anchor, a_vol, e_vol = base_price + 1 * pip, 20, 10

        bars.extend(
            _m5_m1_bars(
                t,
                op,
                hi,
                lo,
                cl,
                poc_anchor=anchor,
                anchor_vol=a_vol,
                edge_vol=e_vol,
                spread=spread,
                precision=precision,
            )
        )
    return bars


def _write_bars_by_utc_day(
    data_dir: Path,
    pair: str,
    bars: list[M1BidAskBar],
) -> list[date]:
    """Partition ``bars`` by UTC calendar day and write daily ``.csv.gz`` files."""
    by_day: dict[date, list[M1BidAskBar]] = {}
    for bar in bars:
        day = bar.open_time_utc.date()
        by_day.setdefault(day, []).append(bar)
    for day, day_bars in sorted(by_day.items()):
        write_daily_file(daily_file_path(data_dir, pair, day), day_bars)
    return sorted(by_day)


def test_default_tick_and_pip_specs() -> None:
    """JPY pairs use (0.001, 0.01) while standard FX pairs use (0.00001, 0.0001)."""
    assert default_tick_and_pip("EUR_USD") == (0.00001, 0.0001)
    assert default_tick_and_pip("GBP_USD") == (0.00001, 0.0001)
    assert default_tick_and_pip("AUD_NZD") == (0.00001, 0.0001)
    assert default_tick_and_pip("USD_JPY") == (0.001, 0.01)
    assert default_tick_and_pip("EUR_JPY") == (0.001, 0.01)

    with pytest.raises(ValueError):
        default_tick_and_pip("EURUSD")
    with pytest.raises(ValueError):
        default_tick_and_pip("../EUR_USD")


def test_replay_mode_bit_for_bit_prefix_equivalence_across_weekend_gap(
    tmp_path: Path,
) -> None:
    """Fast O(log N) slicer matches full M1 prefix bit-for-bit across a weekend gap and missing M1s."""
    cfg = _make_config(
        atr_period=6,
        scalp_window=18,
        swing_window=12,
        swing_accept_tf=60,
        poc_migration_bars=6,
    )
    pair = "EUR_USD"
    tick_size, pip_size = default_tick_and_pip(pair)

    # Friday 2026-01-09 16:00..21:00 UTC (5h = 60 M5 bars), then weekend gap until Sunday 22:00 UTC,
    # then Sunday 22:00..Monday 04:00 UTC (6h = 72 M5 bars), with varying spreads and missing M1 minutes.
    bars: list[M1BidAskBar] = []
    fri_start = datetime(2026, 1, 9, 16, 0, tzinfo=UTC)
    for idx in range(60):
        t = fri_start + timedelta(minutes=5 * idx)
        drift = 0.00005 * ((idx % 7) - 3)
        spread = 0.00004 if idx % 3 else 0.00009
        skip = frozenset({2}) if idx in (5, 25) else frozenset()
        bars.extend(
            _m5_m1_bars(
                t,
                1.10200 + drift,
                1.10240 + drift,
                1.10160 + drift,
                1.10210 + drift,
                spread=spread,
                skip_minute_offsets=skip,
            )
        )

    sun_open = datetime(2026, 1, 11, 22, 0, tzinfo=UTC)
    for idx in range(72):
        t = sun_open + timedelta(minutes=5 * idx)
        drift = 0.00006 * ((idx % 9) - 4)
        # Include an inverted-quote spread edge case (clamped to 0.0) and normal spread variation
        spread = -0.00001 if idx == 4 else (0.00006 + (idx % 4) * 0.00002)
        skip = frozenset({1, 3}) if idx in (3, 19) else frozenset()
        bars.extend(
            _m5_m1_bars(
                t,
                1.10220 + drift,
                1.10270 + drift,
                1.10170 + drift,
                1.10230 + drift,
                spread=spread,
                skip_minute_offsets=skip,
            )
        )

    _write_bars_by_utc_day(tmp_path, pair, bars)
    from execution.oanda_download import load_date_range

    loaded_bars, corrupt = load_date_range(tmp_path, pair, date(2026, 1, 9), date(2026, 1, 12))
    assert corrupt == ()
    assert len(loaded_bars) == len(bars)

    bid_bars = tuple(b.to_bid_bar() for b in loaded_bars)

    for mode in ("scalp", "swing"):
        tf_min = int(cfg[mode]["decision_tf_min"])
        fast_steps: list[tuple[Snapshot, Any, BrainState]] = []

        rows, summary = replay_mode(
            loaded_bars,
            pair,
            mode,  # type: ignore[arg-type]
            cfg,
            start_date=date(2026, 1, 9),
            end_date=date(2026, 1, 12),
            on_step=lambda snap, dec, st: fast_steps.append((snap, dec, st)),
        )

        assert summary.decision_bars_evaluated == len(fast_steps)
        assert summary.decision_bars_evaluated > 30
        assert summary.csv_rows_written == len(rows)

        # Independently step through EVERY closed decision bar feeding the ENTIRE M1 prefix
        prefix_state = BrainState.initial()
        first_bar_open = loaded_bars[0].open_time_utc
        anchor = datetime(
            first_bar_open.year,
            first_bar_open.month,
            first_bar_open.day,
            0,
            0,
            tzinfo=UTC,
        )
        end_close = loaded_bars[-1].close_time_utc
        expected_steps: list[tuple[Any, BrainState, float]] = []
        cursor = anchor + timedelta(minutes=tf_min)
        while cursor <= end_close:
            bucket_start = cursor - timedelta(minutes=tf_min)
            has_bar_in_bucket = any(
                bucket_start <= b.open_time_utc < cursor for b in loaded_bars
            )
            if has_bar_in_bucket:
                prefix_m1_raw = [b for b in loaded_bars if b.close_time_utc <= cursor]
                prefix_bid = tuple(b.to_bid_bar() for b in prefix_m1_raw)
                expected_spread = max(0.0, prefix_m1_raw[-1].spread)
                snap = Snapshot(
                    pair=pair,
                    mode=mode,  # type: ignore[arg-type]
                    now_utc=cursor,
                    m1_bars=prefix_bid,
                    spread=expected_spread,
                    tick_size=tick_size,
                    pip_size=pip_size,
                )
                dec, prefix_state = brain.evaluate(snap, prefix_state, cfg)
                expected_steps.append((dec, prefix_state, expected_spread))
            cursor += timedelta(minutes=tf_min)

        assert len(fast_steps) == len(expected_steps)
        for (fast_snap, fast_dec, fast_st), (exp_dec, exp_st, exp_spread) in zip(
            fast_steps, expected_steps, strict=True
        ):
            assert fast_snap.spread == exp_spread
            assert fast_dec == exp_dec
            assert fast_st == exp_st


def test_replay_mode_accept_start_before_window_open_across_weekend_gap() -> None:
    """When accept_start < win_open across a weekend gap, slicer reaches back to accept_start."""
    # Swing config with 4h window (16 M15 = 240 min) < 2x H4 acceptance window (480 min)
    cfg = _make_config(
        atr_period=6,
        swing_window=16,
        swing_accept_tf=240,
        poc_migration_bars=2,
    )
    pair = "EUR_USD"
    tick_size, pip_size = default_tick_and_pip(pair)

    # Friday 12:00..17:00 UTC (60 M5 bars = 20 M15 bars): balanced range around 1.10200,
    # freezing at 16:15 UTC with ref.vah = 1.10220.
    fri_start = datetime(2026, 1, 9, 12, 0, tzinfo=UTC)
    bars: list[M1BidAskBar] = []
    for idx in range(60):
        m15_bucket = idx // 3
        mod = m15_bucket % 4
        offset = 0.00060 if mod == 0 else (-0.00060 if mod == 1 else 0.0)
        t = fri_start + timedelta(minutes=5 * idx)
        bars.extend(
            _m5_m1_bars(
                t,
                1.10200 + offset,
                1.10230 + offset,
                1.10170 + offset,
                1.10200 + offset,
                anchor_vol=40,
                edge_vol=15,
                spread=0.00005,
            )
        )

    # Friday 17:00..20:00 UTC (36 M5 bars = 12 M15 bars): closes at 1.10260 (> ref.vah, < ref.vah + 1*ATR)
    # so 1st H4 bar [16:00..20:00] closes above ref.vah without zombie-unfreezing.
    fri_break = datetime(2026, 1, 9, 17, 0, tzinfo=UTC)
    for idx in range(36):
        t = fri_break + timedelta(minutes=5 * idx)
        bars.extend(
            _m5_m1_bars(
                t,
                1.10240,
                1.10290,
                1.10210,
                1.10260,
                poc_anchor=1.10250,
                anchor_vol=60,
                edge_vol=20,
                spread=0.00005,
            )
        )

    # Weekend gap, then Monday 00:00..04:00 UTC (48 M5 bars = 16 M15 bars -> 2nd H4 bar above ref.vah).
    # At 04:00 UTC, win_open = Mon 00:00 while accept_start = Fri 16:00 (56h earlier across weekend).
    mon_start = datetime(2026, 1, 12, 0, 0, tzinfo=UTC)
    for idx in range(48):
        t = mon_start + timedelta(minutes=5 * idx)
        bars.extend(
            _m5_m1_bars(
                t,
                1.10240,
                1.10290,
                1.10210,
                1.10260,
                poc_anchor=1.10250,
                anchor_vol=200 if idx >= 45 else 40,
                edge_vol=20,
                spread=0.00005,
            )
        )

    fast_steps: list[tuple[Snapshot, Any, BrainState]] = []
    rows, summary = replay_mode(
        bars,
        pair,
        "swing",
        cfg,
        on_step=lambda snap, dec, st: fast_steps.append((snap, dec, st)),
    )
    assert summary.decision_bars_evaluated == len(fast_steps)
    assert any(
        r["setup"] == "acceptance" and r["bar_close_utc"] == "2026-01-12T04:00:00Z"
        for r in rows
    )

    prefix_state = BrainState.initial()
    tf_min = int(cfg["swing"]["decision_tf_min"])
    anchor = datetime(2026, 1, 9, 0, 0, tzinfo=UTC)
    end_close = bars[-1].close_time_utc
    step_idx = 0
    cursor = anchor + timedelta(minutes=tf_min)
    while cursor <= end_close:
        bucket_start = cursor - timedelta(minutes=tf_min)
        if any(bucket_start <= b.open_time_utc < cursor for b in bars):
            prefix_raw = [b for b in bars if b.close_time_utc <= cursor]
            prefix_snap = Snapshot(
                pair=pair,
                mode="swing",
                now_utc=cursor,
                m1_bars=tuple(b.to_bid_bar() for b in prefix_raw),
                spread=max(0.0, prefix_raw[-1].spread),
                tick_size=tick_size,
                pip_size=pip_size,
            )
            exp_dec, prefix_state = brain.evaluate(prefix_snap, prefix_state, cfg)
            fast_snap, fast_dec, fast_st = fast_steps[step_idx]
            assert fast_dec == exp_dec
            assert fast_st == prefix_state
            step_idx += 1
        cursor += timedelta(minutes=tf_min)
    assert step_idx == len(fast_steps)


def test_candidate_csv_completeness_and_exact_schema(tmp_path: Path) -> None:
    """Export OrderPlan, SCORE_BELOW_THRESHOLD, and SPIKE_BAR rows with exact schema; exclude NOT_MATURE/NO_SETUP."""
    assert CSV_COLUMNS == EXPECTED_CSV_COLUMNS

    cfg = _make_config(scalp_window=24, poc_migration_bars=12)
    pair = "EUR_USD"
    start_t = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)  # Monday
    bars = _build_balanced_m5_m1_stream(36, start_time=start_t)

    # Probe exact developing ref_profile after 36 bars by stepping core directly
    state = BrainState.initial()
    for i in range(36):
        bar_close = bars[5 * (i + 1) - 1].close_time_utc
        prefix = tuple(b.to_bid_bar() for b in bars[: 5 * (i + 1)])
        _, state = brain.evaluate(
            Snapshot(pair, "scalp", bar_close, prefix, 0.00005, 0.00001, 0.0001),
            state,
            cfg,
        )
    assert state.prev_dev_profile is not None
    ref = state.prev_dev_profile

    # Bar 36: tiny poke above ref.vah -> freezes VA on bar 36 (NO_SETUP)
    bars.extend(
        _m5_m1_bars(
            start_t + timedelta(minutes=5 * 36),
            ref.vah - 0.00002,
            ref.vah + 0.00002,
            ref.vah - 0.00002,
            ref.vah + 0.00001,
            poc_anchor=ref.poc,
            anchor_vol=1,
            edge_vol=1,
            spread=0.00012,
        )
    )
    # Bar 37: weak close back inside ref.vah -> SCORE_BELOW_THRESHOLD (does NOT burn episode)
    bars.extend(
        _m5_m1_bars(
            start_t + timedelta(minutes=5 * 37),
            ref.vah - 0.00002,
            ref.vah,
            ref.vah - 0.00010,
            ref.vah - 0.00005,
            poc_anchor=ref.poc,
            anchor_vol=1,
            edge_vol=1,
            spread=0.00014,
        )
    )
    # Bar 38: deep excursion poke above ref.vah (remains frozen, NO_SETUP)
    bars.extend(
        _m5_m1_bars(
            start_t + timedelta(minutes=5 * 38),
            ref.vah - 0.00010,
            ref.vah + 0.00065,
            ref.vah - 0.00010,
            ref.vah + 0.00015,
            poc_anchor=ref.poc,
            anchor_vol=60,
            edge_vol=20,
            spread=0.00005,
        )
    )
    # Bar 39: spike bar closing back inside ref.vah -> SPIKE_BAR (range > 3x median, does NOT burn episode)
    bars.extend(
        _m5_m1_bars(
            start_t + timedelta(minutes=5 * 39),
            ref.vah - 0.00005,
            ref.vah + 0.00020,
            ref.val + 0.00005,
            ref.vah - 0.00005,
            poc_anchor=ref.poc,
            anchor_vol=80,
            edge_vol=20,
            spread=0.00005,
        )
    )
    # Bar 40: high-volume non-spike close back inside ref.vah -> OrderPlan (rejection market)
    bars.extend(
        _m5_m1_bars(
            start_t + timedelta(minutes=5 * 40),
            ref.vah - 0.00002,
            ref.vah,
            ref.vah - 0.00010,
            ref.vah - 0.00005,
            poc_anchor=ref.poc,
            anchor_vol=200,
            edge_vol=40,
            spread=0.00005,
        )
    )
    # Bars 41..47: return to value (6 closes inside [ref.val, ref.vah]) to unfreeze,
    # then bars 48..53 (two M15 windows: 03:45->04:00..04:15->04:30) close > ref.vah -> Acceptance Limit OrderPlan
    for idx in range(41, 48):
        bars.extend(
            _m5_m1_bars(
                start_t + timedelta(minutes=5 * idx),
                ref.poc - 0.00005,
                ref.poc + 0.00005,
                ref.poc - 0.00005,
                ref.poc,
                poc_anchor=ref.poc,
                anchor_vol=40,
                edge_vol=10,
                spread=0.00005,
            )
        )
    # Probe ref profile right after unfreeze (bar 47) so acceptance bars exceed current ref.vah
    state_47 = BrainState.initial()
    for i in range(48):
        bc = bars[5 * (i + 1) - 1].close_time_utc
        pref = tuple(b.to_bid_bar() for b in bars[: 5 * (i + 1)])
        _, state_47 = brain.evaluate(
            Snapshot(pair, "scalp", bc, pref, 0.00005, 0.00001, 0.0001),
            state_47,
            cfg,
        )
    assert state_47.is_frozen is False
    assert state_47.prev_dev_profile is not None
    acc_ref = state_47.prev_dev_profile
    for idx in range(48, 54):
        bars.extend(
            _m5_m1_bars(
                start_t + timedelta(minutes=5 * idx),
                acc_ref.vah + 0.00020,
                acc_ref.vah + 0.00045,
                acc_ref.vah + 0.00010,
                acc_ref.vah + 0.00040,
                poc_anchor=acc_ref.vah + 0.00030,
                anchor_vol=200 if idx == 53 else 40,
                edge_vol=20,
                spread=0.00005,
            )
        )

    data_dir = tmp_path / "oanda"
    cfg_path = _write_config(tmp_path / "config.yaml", cfg)
    out_csv = tmp_path / "out" / "candidates.csv"
    _write_bars_by_utc_day(data_dir, pair, bars)

    summary = run_replay(
        config_path=cfg_path,
        data_dir=data_dir,
        pair=pair,
        mode="scalp",
        start_date=date(2026, 1, 5),
        end_date=date(2026, 1, 5),
        out_path=out_csv,
        progress_every=0,
    )

    assert isinstance(summary, ReplaySummary)
    with pytest.raises(FrozenInstanceError):
        summary.order_plans = 999  # type: ignore[misc]
    reasons = dict(summary.reason_counts)
    assert reasons["NOT_MATURE"] == 35
    assert reasons["NO_SETUP"] > 0
    assert reasons["SCORE_BELOW_THRESHOLD"] >= 1
    assert reasons["SPIKE_BAR"] >= 1
    assert reasons["ORDER_PLAN"] >= 2
    assert summary.order_plans == reasons["ORDER_PLAN"]
    assert summary.candidate_rejects == (
        reasons["SCORE_BELOW_THRESHOLD"] + reasons["SPIKE_BAR"]
    )
    assert summary.csv_rows_written == summary.order_plans + summary.candidate_rejects
    assert sum(reasons.values()) == summary.decision_bars_evaluated

    assert out_csv.exists()
    summary_json_path = out_csv.with_name(f"{out_csv.name}.summary.json")
    assert summary_json_path.exists()
    assert not out_csv.with_name(f"{out_csv.name}.tmp").exists()
    assert not summary_json_path.with_name(f"{summary_json_path.name}.tmp").exists()

    with out_csv.open("r", encoding="utf-8", newline="") as handle:
        reader = list(csv.reader(handle))
    assert tuple(reader[0]) == EXPECTED_CSV_COLUMNS
    data_rows = [dict(zip(reader[0], row, strict=True)) for row in reader[1:]]
    assert len(data_rows) == summary.csv_rows_written

    reject_reasons_in_csv = {r["reject_reason"] for r in data_rows if r["decision_kind"] == "REJECT"}
    assert "SCORE_BELOW_THRESHOLD" in reject_reasons_in_csv
    assert "SPIKE_BAR" in reject_reasons_in_csv
    assert "NOT_MATURE" not in reject_reasons_in_csv
    assert "NO_SETUP" not in reject_reasons_in_csv

    order_rows = [r for r in data_rows if r["decision_kind"] == "ORDER_PLAN"]
    assert len(order_rows) == summary.order_plans
    assert any(
        r["setup"] == "rejection" and r["order_type"] == "market" and r["limit_ttl_bars"] == ""
        for r in order_rows
    )
    assert any(
        r["setup"] == "acceptance" and r["order_type"] == "limit" and r["limit_ttl_bars"] == "12"
        for r in order_rows
    )
    for row in data_rows:
        assert row["pair"] == "EUR_USD"
        assert row["mode"] == "scalp"
        assert row["bar_close_utc"].endswith("Z")
        assert int(row["utc_hour"]) in range(24)
        assert int(row["utc_weekday"]) == 0  # Monday
        assert float(row["spread"]) > 0.0
        pts_sum = sum(
            float(row[col])
            for col in (
                "pts_value",
                "pts_poc",
                "pts_agreement",
                "pts_participation",
                "pts_cost_room",
            )
        )
        assert pts_sum == pytest.approx(float(row["score_total"]), abs=1e-9)
        for col in (
            "factor_value",
            "factor_poc",
            "factor_agreement",
            "factor_participation",
            "factor_cost_room",
            "raw_excursion_atr",
            "raw_poc_migration",
            "raw_directional_poc_mig",
            "raw_poc_diff_bins",
            "raw_edge_diff_bins",
            "raw_rel_volume",
            "raw_spread_r_ratio",
            "raw_t1_r",
        ):
            assert row[col] != ""
        assert float(row["raw_excursion_atr"]) == pytest.approx(
            float(row["excursion_atr"]), abs=1e-12
        )


def test_corrupt_daily_file_is_logged_and_skipped(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Corrupt daily .csv.gz files are logged and skipped without crashing replay."""
    cfg = _make_config(scalp_window=12, poc_migration_bars=4)
    pair = "EUR_USD"
    data_dir = tmp_path / "oanda"
    cfg_path = _write_config(tmp_path / "config.yaml", cfg)
    out_csv = tmp_path / "replay.csv"

    day1_bars = _build_balanced_m5_m1_stream(
        20, start_time=datetime(2026, 1, 5, 0, 0, tzinfo=UTC)
    )
    day3_bars = _build_balanced_m5_m1_stream(
        20, start_time=datetime(2026, 1, 7, 0, 0, tzinfo=UTC)
    )
    write_daily_file(daily_file_path(data_dir, pair, date(2026, 1, 5)), day1_bars)
    corrupt_path = daily_file_path(data_dir, pair, date(2026, 1, 6))
    corrupt_path.parent.mkdir(parents=True, exist_ok=True)
    corrupt_path.write_bytes(b"not-a-valid-gzip-file")
    write_daily_file(daily_file_path(data_dir, pair, date(2026, 1, 7)), day3_bars)

    with caplog.at_level(logging.ERROR):
        summary = run_replay(
            config_path=cfg_path,
            data_dir=data_dir,
            pair=pair,
            mode="scalp",
            start_date=date(2026, 1, 5),
            end_date=date(2026, 1, 7),
            out_path=out_csv,
            progress_every=0,
        )

    assert summary.corrupt_files_skipped == 1
    assert summary.m1_bars_loaded == len(day1_bars) + len(day3_bars)
    assert any("2026-01-06" in rec.message for rec in caplog.records)

    payload = json.loads(
        out_csv.with_name(f"{out_csv.name}.summary.json").read_text(encoding="utf-8")
    )
    assert payload["corrupt_files_skipped"] == 1


def test_cli_modes_auto_date_inference_jpy_defaults_and_summary_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify --mode scalp/swing/both, auto-inferred dates, JPY specs, --tick-size/--pip-size, and outputs."""
    monkeypatch.chdir(tmp_path)

    cfg = _make_config(
        pairs=["USD_JPY", "EUR_USD"],
        scalp_window=20,
        swing_window=16,
        swing_accept_tf=30,
        poc_migration_bars=4,
    )
    cfg_path = _write_config(tmp_path / "config.yaml", cfg)
    data_dir = tmp_path / "oanda"

    # Build USD_JPY data across 2026-01-05 18:00..2026-01-06 02:30 UTC (continuous 2-day span)
    # so both scalp (M5/M15) and swing (M15/M30) mature (window_bars > atr_period=14) and emit rows.
    start_t = datetime(2026, 1, 5, 18, 0, tzinfo=UTC)
    jpy_bars = _build_balanced_m5_m1_stream(
        84,  # 18:00 .. 01:00 UTC (84 M5 bars = 28 M15 bars)
        start_time=start_t,
        base_price=150.200,
        pip=0.01,
        spread=0.005,
        precision=3,
    )
    # 01:00..02:00 UTC (12 M5 bars = 4 M15 bars = 2 M30 bars): sustained breakout ~4 pips above VAH
    # Triggers Scalp Acceptance (01:30 UTC) and Swing Acceptance (02:00 UTC) without zombie unfreeze.
    for idx in range(84, 96):
        t = start_t + timedelta(minutes=5 * idx)
        jpy_bars.extend(
            _m5_m1_bars(
                t,
                150.400,
                150.430,
                150.390,
                150.420,
                poc_anchor=150.410,
                anchor_vol=200 if idx in (89, 95) else 40,
                edge_vol=20,
                spread=0.005,
                precision=3,
            )
        )
    # 02:00..02:30 UTC (6 M5 bars): extra bars closing back inside range
    for idx in range(96, 102):
        t = start_t + timedelta(minutes=5 * idx)
        jpy_bars.extend(
            _m5_m1_bars(
                t,
                150.220,
                150.240,
                150.180,
                150.200,
                poc_anchor=150.210,
                anchor_vol=60,
                edge_vol=20,
                spread=0.005,
                precision=3,
            )
        )
    _write_bars_by_utc_day(data_dir, "USD_JPY", jpy_bars)
    # Also place an unrelated .tmp file to verify date inference ignores non-daily files
    (data_dir / "USD_JPY" / "M1" / "2020-01-01.csv.gz.tmp").write_bytes(b"temp")

    inferred = infer_date_range(data_dir, "USD_JPY")
    assert inferred == (date(2026, 1, 5), date(2026, 1, 6))

    # 1. Default --pair (first in config.yaml -> USD_JPY), default --mode (both), auto dates, default --out
    exit_code = main(
        [
            "--config",
            str(cfg_path),
            "--data-dir",
            str(data_dir),
            "--progress-every",
            "10",
        ]
    )
    assert exit_code == 0
    stdout = capsys.readouterr().out
    assert "USD_JPY" in stdout
    assert "both" in stdout

    default_csv = Path("data/replay/USD_JPY_both_2026-01-05_2026-01-06.csv")
    default_summary = Path("data/replay/USD_JPY_both_2026-01-05_2026-01-06.csv.summary.json")
    assert default_csv.exists()
    assert default_summary.exists()

    summary_data = json.loads(default_summary.read_text(encoding="utf-8"))
    assert summary_data["pair"] == "USD_JPY"
    assert summary_data["mode"] == "both"
    assert summary_data["tick_size"] == 0.001
    assert summary_data["pip_size"] == 0.01
    assert set(summary_data["modes"].keys()) == {"scalp", "swing"}
    assert summary_data["modes"]["scalp"]["decision_bars_evaluated"] > 0
    assert summary_data["modes"]["swing"]["decision_bars_evaluated"] > 0

    with default_csv.open("r", encoding="utf-8", newline="") as handle:
        both_rows = list(csv.DictReader(handle))
    assert len(both_rows) == summary_data["csv_rows_written"]
    assert len(both_rows) >= 2
    assert {r["mode"] for r in both_rows} == {"scalp", "swing"}
    assert [r["bar_close_utc"] for r in both_rows] == sorted(
        r["bar_close_utc"] for r in both_rows
    )

    # 1b. Explicit --mode scalp CLI
    scalp_csv = tmp_path / "scalp_only.csv"
    exit_scalp = main(
        [
            "--config",
            str(cfg_path),
            "--data-dir",
            str(data_dir),
            "--pair",
            "USD_JPY",
            "--mode",
            "scalp",
            "--out",
            str(scalp_csv),
            "--progress-every",
            "0",
        ]
    )
    assert exit_scalp == 0
    scalp_summary = json.loads(
        scalp_csv.with_name(f"{scalp_csv.name}.summary.json").read_text(encoding="utf-8")
    )
    assert scalp_summary["mode"] == "scalp"
    assert set(scalp_summary["modes"].keys()) == {"scalp"}
    with scalp_csv.open("r", encoding="utf-8", newline="") as handle:
        scalp_rows = list(csv.DictReader(handle))
    assert len(scalp_rows) == scalp_summary["csv_rows_written"] > 0
    assert {r["mode"] for r in scalp_rows} == {"scalp"}

    # 2. Explicit --mode swing + --tick-size / --pip-size overrides + --summary-out
    swing_csv = tmp_path / "swing_custom.csv"
    swing_summary_path = tmp_path / "swing_custom_audit.json"
    exit_swing = main(
        [
            "--config",
            str(cfg_path),
            "--data-dir",
            str(data_dir),
            "--pair",
            "USD_JPY",
            "--mode",
            "swing",
            "--start",
            "2026-01-05",
            "--end",
            "2026-01-06",
            "--out",
            str(swing_csv),
            "--summary-out",
            str(swing_summary_path),
            "--tick-size",
            "0.005",
            "--pip-size",
            "0.01",
            "--progress-every",
            "0",
        ]
    )
    assert exit_swing == 0
    assert swing_csv.exists()
    assert swing_summary_path.exists()
    swing_summary = json.loads(swing_summary_path.read_text(encoding="utf-8"))
    assert swing_summary["mode"] == "swing"
    assert swing_summary["tick_size"] == 0.005
    assert swing_summary["pip_size"] == 0.01


def test_empty_data_and_atomic_windows_permission_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty M1 ranges write header-only CSV + summary JSON; os.replace retries PermissionError."""
    cfg = _make_config()
    cfg_path = _write_config(tmp_path / "config.yaml", cfg)
    data_dir = tmp_path / "oanda"
    out_csv = tmp_path / "empty_replay.csv"

    # Simulate transient Windows PermissionError on os.replace
    real_replace = os.replace
    attempts = {"count": 0}

    def flaky_replace(src: Any, dst: Any) -> None:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise PermissionError("simulated Windows lock")
        real_replace(src, dst)

    monkeypatch.setattr(replay.os, "replace", flaky_replace)

    exit_code = main(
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
            "2026-01-03",
            "--end",
            "2026-01-04",
            "--out",
            str(out_csv),
            "--progress-every",
            "0",
        ]
    )
    assert exit_code == 0
    assert attempts["count"] >= 2
    assert out_csv.exists()
    with out_csv.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    assert len(rows) == 1
    assert tuple(rows[0]) == EXPECTED_CSV_COLUMNS

    summary_payload = json.loads(
        out_csv.with_name(f"{out_csv.name}.summary.json").read_text(encoding="utf-8")
    )
    assert summary_payload["m1_bars_loaded"] == 0
    assert summary_payload["decision_bars_evaluated"] == 0
    assert summary_payload["csv_rows_written"] == 0

    # Omitting --start/--end with no daily files returns non-zero cleanly
    missing_exit = main(
        [
            "--config",
            str(cfg_path),
            "--data-dir",
            str(data_dir),
            "--pair",
            "EUR_USD",
        ]
    )
    assert missing_exit == 1

    # Invalid override values return non-zero cleanly
    bad_tick_exit = main(
        [
            "--config",
            str(cfg_path),
            "--data-dir",
            str(data_dir),
            "--pair",
            "EUR_USD",
            "--start",
            "2026-01-03",
            "--end",
            "2026-01-04",
            "--tick-size",
            "-0.01",
            "--out",
            str(tmp_path / "never.csv"),
        ]
    )
    assert bad_tick_exit == 1

