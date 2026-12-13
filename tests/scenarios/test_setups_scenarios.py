"""Scenario tests for ``core/setups.py`` (Task 6: Rejection and Acceptance setups)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from core.setups import find
from core.types import AuctionState, Bar, BrainState, Candidate, Profile

T0 = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)
TICK_SIZE = 0.00001
PIP_SIZE = 0.0001


def _make_config(
    *,
    scalp_overrides: dict[str, Any] | None = None,
    swing_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build config matching ``config.yaml`` defaults with optional mode overrides."""
    scalp: dict[str, Any] = {
        "enabled": True,
        "allow_rejection": True,
        "allow_acceptance": True,
        "decision_tf_min": 5,
        "window_bars": 100,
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
    }
    if scalp_overrides:
        scalp.update(scalp_overrides)

    swing: dict[str, Any] = {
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
    }
    if swing_overrides:
        swing.update(swing_overrides)

    return {"scalp": scalp, "swing": swing}


def _bar(
    open_time: datetime,
    close_time: datetime,
    open_p: float,
    high_p: float,
    low_p: float,
    close_p: float,
    volume: int = 100,
) -> Bar:
    """Create a validated UTC Bid Bar."""
    return Bar(
        open_time_utc=open_time,
        close_time_utc=close_time,
        open=open_p,
        high=high_p,
        low=low_p,
        close=close_p,
        volume=volume,
    )


def _profile(val: float, poc: float, vah: float, bin_size: float = 0.00020) -> Profile:
    """Create a minimal valid Profile for setup scenario testing."""
    return Profile(
        poc=poc,
        vah=vah,
        val=val,
        bin_size=bin_size,
        total_volume=1000.0,
        bins=((val, 250.0), (poc, 500.0), (vah, 250.0)),
    )


def _make_auction_state(
    *,
    mode: str = "scalp",
    ref_profile: Profile,
    trigger_bar: Bar,
    accept_bars: tuple[Bar, ...] = (),
    atr: float = 0.00100,
    spread: float = 0.00012,
    is_frozen: bool = True,
    excursion_high: float | None = None,
    excursion_low: float | None = None,
    both_edges_hit: bool = False,
    is_mature: bool = True,
) -> AuctionState:
    """Build an ``AuctionState`` fixture focused on setup geometry and gates."""
    return AuctionState(
        pair="EUR_USD",
        mode=mode,  # type: ignore[arg-type]
        bar_close_utc=trigger_bar.close_time_utc,
        decision_bars=(trigger_bar,),
        accept_bars=accept_bars,
        trigger_bar=trigger_bar,
        spread=spread,
        tick_size=TICK_SIZE,
        pip_size=PIP_SIZE,
        atr=atr,
        bin_size=0.00020,
        vol_profile=ref_profile,
        tpo_profile=ref_profile,
        ref_profile=ref_profile,
        is_frozen=is_frozen,
        excursion_high=excursion_high,
        excursion_low=excursion_low,
        poc_migration=0.0,
        median_bar_range=trigger_bar.range,
        mean_bar_volume=float(trigger_bar.volume),
        is_mature=is_mature,
        both_edges_hit=both_edges_hit,
    )


def test_scalp_rejection_short_vah_and_long_val_exact_bid_ask_and_excursion_stop() -> None:
    """Scalp Rejection uses full excursion for stop, Bid/Ask spread symmetry, and POC/opposite T1/T2."""
    cfg = _make_config()

    # --- Short Rejection at VAH ---
    # Earlier bar poked to 1.10450 (0.50 ATR above VAH); trigger bar high is lower (1.10420).
    # Entry = close_bid = 1.10350
    # Stop  = 1.10450 + 0.00012 (spread) + 0.5 * 0.00100 = 1.10512
    # R     = 1.10512 - 1.10350 = 0.00162
    # T1    = 1.10100 (entry - T1 = 0.00250 >= 1.0 * 0.00162)
    # T2    = 1.09800 (< T1)
    ref_short = _profile(val=1.09800, poc=1.10100, vah=1.10400)
    bar_short = _bar(
        T0 + timedelta(minutes=25),
        T0 + timedelta(minutes=30),
        1.10410,
        1.10420,
        1.10330,
        1.10350,
    )
    auction_short = _make_auction_state(
        mode="scalp",
        ref_profile=ref_short,
        trigger_bar=bar_short,
        atr=0.00100,
        spread=0.00012,
        excursion_high=1.10450,
        excursion_low=1.10300,
    )
    res_short = find(auction_short, BrainState.initial(), cfg)
    assert len(res_short) == 1
    c_s: Candidate = res_short[0]
    assert c_s.pair == "EUR_USD"
    assert c_s.mode == "scalp"
    assert c_s.setup == "rejection"
    assert c_s.side == "short"
    assert c_s.edge == "vah"
    assert c_s.order_type == "market"
    assert c_s.bar_close_utc == bar_short.close_time_utc
    assert c_s.entry == pytest.approx(1.10350, abs=1e-12)
    assert c_s.stop == pytest.approx(1.10512, abs=1e-12)
    assert c_s.r_distance == pytest.approx(0.00162, abs=1e-12)
    assert c_s.t1 == pytest.approx(1.10100, abs=1e-12)
    assert c_s.t2 == pytest.approx(1.09800, abs=1e-12)
    assert c_s.excursion_atr == pytest.approx(0.50, abs=1e-12)
    assert c_s.limit_ttl_bars is None

    # --- Long Rejection at VAL (Exact Mirror) ---
    # Earlier bar poked to 1.09950 (0.50 ATR below VAL); trigger bar low is higher (1.09980).
    # Entry = close_bid + spread = 1.10050 + 0.00012 = 1.10062
    # Stop  = 1.09950 - 0.5 * 0.00100 = 1.09900
    # R     = 1.10062 - 1.09900 = 0.00162
    # T1    = 1.10300 (T1 - entry = 0.00238 >= 1.0 * 0.00162)
    # T2    = 1.10600 (> T1)
    ref_long = _profile(val=1.10000, poc=1.10300, vah=1.10600)
    bar_long = _bar(
        T0 + timedelta(minutes=25),
        T0 + timedelta(minutes=30),
        1.09990,
        1.10070,
        1.09980,
        1.10050,
    )
    auction_long = _make_auction_state(
        mode="scalp",
        ref_profile=ref_long,
        trigger_bar=bar_long,
        atr=0.00100,
        spread=0.00012,
        excursion_high=1.10100,
        excursion_low=1.09950,
    )
    res_long = find(auction_long, BrainState.initial(), cfg)
    assert len(res_long) == 1
    c_l: Candidate = res_long[0]
    assert c_l.pair == "EUR_USD"
    assert c_l.mode == "scalp"
    assert c_l.setup == "rejection"
    assert c_l.side == "long"
    assert c_l.edge == "val"
    assert c_l.order_type == "market"
    assert c_l.bar_close_utc == bar_long.close_time_utc
    assert c_l.entry == pytest.approx(1.10062, abs=1e-12)
    assert c_l.stop == pytest.approx(1.09900, abs=1e-12)
    assert c_l.r_distance == pytest.approx(0.00162, abs=1e-12)
    assert c_l.t1 == pytest.approx(1.10300, abs=1e-12)
    assert c_l.t2 == pytest.approx(1.10600, abs=1e-12)
    assert c_l.excursion_atr == pytest.approx(0.50, abs=1e-12)
    assert c_l.limit_ttl_bars is None

    # Also verify exact edge boundaries: excursion == edge, excursion is None, or close == edge -> ().
    bar_close_at_vah = _bar(
        T0 + timedelta(minutes=25),
        T0 + timedelta(minutes=30),
        1.10410,
        1.10450,
        1.10390,
        1.10400,
    )
    assert (
        find(
            _make_auction_state(
                mode="scalp",
                ref_profile=ref_short,
                trigger_bar=bar_close_at_vah,
                excursion_high=1.10450,
            ),
            BrainState.initial(),
            cfg,
        )
        == ()
    )
    assert (
        find(
            _make_auction_state(
                mode="scalp",
                ref_profile=ref_short,
                trigger_bar=bar_short,
                excursion_high=1.10400,
            ),
            BrainState.initial(),
            cfg,
        )
        == ()
    )
    assert (
        find(
            _make_auction_state(
                mode="scalp",
                ref_profile=ref_short,
                trigger_bar=bar_short,
                excursion_high=None,
            ),
            BrainState.initial(),
            cfg,
        )
        == ()
    )
    bar_close_at_val = _bar(
        T0 + timedelta(minutes=25),
        T0 + timedelta(minutes=30),
        1.09990,
        1.10010,
        1.09950,
        1.10000,
    )
    assert (
        find(
            _make_auction_state(
                mode="scalp",
                ref_profile=ref_long,
                trigger_bar=bar_close_at_val,
                excursion_low=1.09950,
            ),
            BrainState.initial(),
            cfg,
        )
        == ()
    )
    assert (
        find(
            _make_auction_state(
                mode="scalp",
                ref_profile=ref_long,
                trigger_bar=bar_long,
                excursion_low=1.10000,
            ),
            BrainState.initial(),
            cfg,
        )
        == ()
    )
    assert (
        find(
            _make_auction_state(
                mode="scalp",
                ref_profile=ref_long,
                trigger_bar=bar_long,
                excursion_low=None,
            ),
            BrainState.initial(),
            cfg,
        )
        == ()
    )


def test_killer_past_poc_rejection_directional_geometry_guard() -> None:
    """KILLER #3: Huge rejection closing at or past POC (or degenerate POC==edge) returns ()."""
    cfg = _make_config()
    ref = _profile(val=1.09800, poc=1.10100, vah=1.10400)

    # Short cases: close at POC, close below POC (still > VAL), close below VAL, and Swing mode.
    for close_p in (1.10100, 1.09950, 1.09750):
        bar = _bar(
            T0 + timedelta(minutes=25),
            T0 + timedelta(minutes=30),
            1.10410,
            1.10450,
            min(close_p, 1.10350),
            close_p,
        )
        for mode in ("scalp", "swing"):
            auction = _make_auction_state(
                mode=mode,
                ref_profile=ref,
                trigger_bar=bar,
                atr=0.00100,
                spread=0.00012,
                excursion_high=1.10450,
                excursion_low=bar.low,
            )
            assert find(auction, BrainState.initial(), cfg) == ()

    # Degenerate VA where ref.poc == ref.val -> short guard ref.poc > ref.val fails.
    ref_deg_short = _profile(val=1.10100, poc=1.10100, vah=1.10400)
    bar_deg_short = _bar(
        T0 + timedelta(minutes=25),
        T0 + timedelta(minutes=30),
        1.10410,
        1.10450,
        1.10330,
        1.10350,
    )
    assert (
        find(
            _make_auction_state(
                mode="scalp",
                ref_profile=ref_deg_short,
                trigger_bar=bar_deg_short,
                excursion_high=1.10450,
            ),
            BrainState.initial(),
            cfg,
        )
        == ()
    )

    # Long mirror: close at POC, close above POC (still < VAH), close above VAH.
    ref_l = _profile(val=1.10000, poc=1.10300, vah=1.10600)
    for close_p in (1.10300, 1.10450, 1.10650):
        bar = _bar(
            T0 + timedelta(minutes=25),
            T0 + timedelta(minutes=30),
            1.09990,
            max(close_p, 1.10050),
            1.09950,
            close_p,
        )
        for mode in ("scalp", "swing"):
            auction = _make_auction_state(
                mode=mode,
                ref_profile=ref_l,
                trigger_bar=bar,
                atr=0.00100,
                spread=0.00012,
                excursion_high=bar.high,
                excursion_low=1.09950,
            )
            assert find(auction, BrainState.initial(), cfg) == ()

    # Degenerate VA where ref.poc == ref.vah -> long guard ref.poc < ref.vah fails.
    ref_deg_long = _profile(val=1.10000, poc=1.10600, vah=1.10600)
    bar_deg_long = _bar(
        T0 + timedelta(minutes=25),
        T0 + timedelta(minutes=30),
        1.09990,
        1.10070,
        1.09950,
        1.10050,
    )
    assert (
        find(
            _make_auction_state(
                mode="scalp",
                ref_profile=ref_deg_long,
                trigger_bar=bar_deg_long,
                excursion_low=1.09950,
            ),
            BrainState.initial(),
            cfg,
        )
        == ()
    )


def test_rejection_min_t1_r_and_swing_narrow_vs_wide_va() -> None:
    """Scalp skips < 1.0R to POC; Swing skips when 1.5R passes opposite edge and emits on wide VA."""
    cfg = _make_config()

    # --- 1. Scalp Rejection where POC is < 1.0 * R away -> skipped ---
    # entry = 1.10380, stop = 1.10450 + 0.00012 + 0.00050 = 1.10512 -> R = 0.00132
    # POC = 1.10250 -> entry - T1 = 0.00130 < 0.00132 -> skipped.
    ref_tight_poc = _profile(val=1.09800, poc=1.10250, vah=1.10400)
    bar_tight_poc = _bar(
        T0 + timedelta(minutes=5),
        T0 + timedelta(minutes=10),
        1.10410,
        1.10450,
        1.10370,
        1.10380,
    )
    assert (
        find(
            _make_auction_state(
                mode="scalp",
                ref_profile=ref_tight_poc,
                trigger_bar=bar_tight_poc,
                atr=0.00100,
                spread=0.00012,
                excursion_high=1.10450,
            ),
            BrainState.initial(),
            cfg,
        )
        == ()
    )

    # Exact 1.0 * R boundary passes safely with EPS tolerance (0.00150 == 1.0 * 0.00150).
    # entry = 1.10350, stop = 1.10438 + 0.00012 + 0.00050 = 1.10500 -> R = 0.00150, POC = 1.10200.
    ref_exact_1r = _profile(val=1.09800, poc=1.10200, vah=1.10400)
    bar_exact_1r = _bar(
        T0 + timedelta(minutes=5),
        T0 + timedelta(minutes=10),
        1.10405,
        1.10438,
        1.10340,
        1.10350,
    )
    exact_1r = find(
        _make_auction_state(
            mode="scalp",
            ref_profile=ref_exact_1r,
            trigger_bar=bar_exact_1r,
            atr=0.00100,
            spread=0.00012,
            excursion_high=1.10438,
        ),
        BrainState.initial(),
        cfg,
    )
    assert len(exact_1r) == 1
    assert exact_1r[0].r_distance == pytest.approx(0.00150, abs=1e-12)
    assert exact_1r[0].t1 == pytest.approx(1.10200, abs=1e-12)

    # Long mirror where + spread puts Ask entry < 1.0 * R below POC -> skipped.
    # entry = 1.10020 + 0.00012 = 1.10032, stop = 1.09950 - 0.00050 = 1.09900 -> R = 0.00132
    # POC = 1.10162 -> T1 - entry = 0.00130 < 0.00132 -> skipped.
    ref_tight_long = _profile(val=1.10000, poc=1.10162, vah=1.10600)
    bar_tight_long = _bar(
        T0 + timedelta(minutes=5),
        T0 + timedelta(minutes=10),
        1.09990,
        1.10030,
        1.09950,
        1.10020,
    )
    assert (
        find(
            _make_auction_state(
                mode="scalp",
                ref_profile=ref_tight_long,
                trigger_bar=bar_tight_long,
                atr=0.00100,
                spread=0.00012,
                excursion_low=1.09950,
            ),
            BrainState.initial(),
            cfg,
        )
        == ()
    )

    # --- 2. Narrow-VA Swing Rejection where T1 (1.5R) passes opposite edge -> skipped ---
    # Short: entry = 1.10350, stop = 1.10512, R = 0.00162 -> T1 = 1.10350 - 0.00243 = 1.10107.
    # val = 1.10150 (> T1) -> skipped; also val == 1.10107 (== T1) -> skipped.
    bar_swing_s = _bar(
        T0 + timedelta(minutes=15),
        T0 + timedelta(minutes=30),
        1.10410,
        1.10450,
        1.10340,
        1.10350,
    )
    for narrow_val in (1.10150, 1.10107):
        ref_narrow = _profile(val=narrow_val, poc=1.10275, vah=1.10400)
        assert (
            find(
                _make_auction_state(
                    mode="swing",
                    ref_profile=ref_narrow,
                    trigger_bar=bar_swing_s,
                    atr=0.00100,
                    spread=0.00012,
                    excursion_high=1.10450,
                ),
                BrainState.initial(),
                cfg,
            )
            == ()
        )

    # Long mirror narrow VA: entry = 1.10050 + 0.00012 = 1.10062, stop = 1.09900, R = 0.00162
    # T1 = 1.10062 + 0.00243 = 1.10305; vah = 1.10250 (< T1) -> skipped.
    bar_swing_l = _bar(
        T0 + timedelta(minutes=15),
        T0 + timedelta(minutes=30),
        1.09990,
        1.10060,
        1.09950,
        1.10050,
    )
    ref_narrow_l = _profile(val=1.10000, poc=1.10125, vah=1.10250)
    assert (
        find(
            _make_auction_state(
                mode="swing",
                ref_profile=ref_narrow_l,
                trigger_bar=bar_swing_l,
                atr=0.00100,
                spread=0.00012,
                excursion_low=1.09950,
            ),
            BrainState.initial(),
            cfg,
        )
        == ()
    )

    # --- 3. Wide-VA Swing Rejection where T2 IS strictly beyond 1.5R -> emits valid candidate ---
    # Short: entry = 1.10350, stop = 1.10512, R = 0.00162, T1 = 1.10107, T2 = ref.val = 1.09900.
    ref_wide_s = _profile(val=1.09900, poc=1.10200, vah=1.10400)
    res_wide_s = find(
        _make_auction_state(
            mode="swing",
            ref_profile=ref_wide_s,
            trigger_bar=bar_swing_s,
            atr=0.00100,
            spread=0.00012,
            excursion_high=1.10450,
        ),
        BrainState.initial(),
        cfg,
    )
    assert len(res_wide_s) == 1
    sw_s = res_wide_s[0]
    assert sw_s.mode == "swing"
    assert sw_s.setup == "rejection"
    assert sw_s.side == "short"
    assert sw_s.edge == "vah"
    assert sw_s.entry == pytest.approx(1.10350, abs=1e-12)
    assert sw_s.stop == pytest.approx(1.10512, abs=1e-12)
    assert sw_s.r_distance == pytest.approx(0.00162, abs=1e-12)
    assert sw_s.t1 == pytest.approx(1.10107, abs=1e-12)
    assert sw_s.t2 == pytest.approx(1.09900, abs=1e-12)
    assert sw_s.limit_ttl_bars is None

    # Long mirror wide VA: entry = 1.10062, stop = 1.09900, R = 0.00162, T1 = 1.10305, T2 = 1.10500.
    ref_wide_l = _profile(val=1.10000, poc=1.10200, vah=1.10500)
    res_wide_l = find(
        _make_auction_state(
            mode="swing",
            ref_profile=ref_wide_l,
            trigger_bar=bar_swing_l,
            atr=0.00100,
            spread=0.00012,
            excursion_low=1.09950,
        ),
        BrainState.initial(),
        cfg,
    )
    assert len(res_wide_l) == 1
    sw_l = res_wide_l[0]
    assert sw_l.mode == "swing"
    assert sw_l.side == "long"
    assert sw_l.edge == "val"
    assert sw_l.entry == pytest.approx(1.10062, abs=1e-12)
    assert sw_l.stop == pytest.approx(1.09900, abs=1e-12)
    assert sw_l.r_distance == pytest.approx(0.00162, abs=1e-12)
    assert sw_l.t1 == pytest.approx(1.10305, abs=1e-12)
    assert sw_l.t2 == pytest.approx(1.10500, abs=1e-12)


def test_scalp_and_swing_acceptance_long_vah_and_short_val_exact_pricing_and_min_excursion() -> None:
    """Acceptance emits resting Limit with exact Bid/Ask pricing, TTL (12/16), and min excursion_atr."""
    cfg = _make_config()

    # --- 1. Scalp Acceptance Long at VAH (M15 bars closing at 00:15 and 00:30, M5 trigger at 00:30) ---
    # ref.vah = 1.10400, atr = 0.00100, spread = 0.00012
    # Accept bar 1: close = 1.10440 (0.40 ATR above VAH)
    # Accept bar 2: close = 1.10418 (0.18 ATR above VAH) -> min excursion_atr = 0.18
    # Entry = 1.10400 + 0.00012 = 1.10412 (Buy Limit)
    # Stop  = 1.10400 - 2.0 * 0.00100 = 1.10200
    # R     = 1.10412 - 1.10200 = 0.00212
    # T1    = 1.10412 + 1.5 * 0.00212 = 1.10730
    # T2    = 1.10412 + 3.0 * 0.00212 = 1.11048
    ref_sc = _profile(val=1.10000, poc=1.10200, vah=1.10400)
    m15_0 = _bar(T0, T0 + timedelta(minutes=15), 1.10250, 1.10420, 1.10240, 1.10390)  # inside earlier
    m15_1 = _bar(
        T0 + timedelta(minutes=15),
        T0 + timedelta(minutes=30),
        1.10390,
        1.10450,
        1.10385,
        1.10440,
    )
    m15_2 = _bar(
        T0 + timedelta(minutes=30),
        T0 + timedelta(minutes=45),
        1.10440,
        1.10445,
        1.10410,
        1.10418,
    )
    m5_trig = _bar(
        T0 + timedelta(minutes=40),
        T0 + timedelta(minutes=45),
        1.10425,
        1.10430,
        1.10415,
        1.10418,
    )
    auction_sc = _make_auction_state(
        mode="scalp",
        ref_profile=ref_sc,
        trigger_bar=m5_trig,
        accept_bars=(m15_0, m15_1, m15_2),
        atr=0.00100,
        spread=0.00012,
        excursion_high=1.10450,
        excursion_low=1.10385,
    )
    res_sc = find(auction_sc, BrainState.initial(), cfg)
    assert len(res_sc) == 1
    acc_sc = res_sc[0]
    assert acc_sc.mode == "scalp"
    assert acc_sc.setup == "acceptance"
    assert acc_sc.side == "long"
    assert acc_sc.edge == "vah"
    assert acc_sc.order_type == "limit"
    assert acc_sc.bar_close_utc == T0 + timedelta(minutes=45)
    assert acc_sc.entry == pytest.approx(1.10412, abs=1e-12)
    assert acc_sc.stop == pytest.approx(1.10200, abs=1e-12)
    assert acc_sc.r_distance == pytest.approx(0.00212, abs=1e-12)
    assert acc_sc.t1 == pytest.approx(1.10730, abs=1e-12)
    assert acc_sc.t2 == pytest.approx(1.11048, abs=1e-12)
    assert acc_sc.excursion_atr == pytest.approx(0.18, abs=1e-12)
    assert acc_sc.limit_ttl_bars == 12

    # Reverse order (smaller excursion on bar 1, larger on bar 2) also yields min excursion_atr.
    m15_rev_1 = _bar(
        T0 + timedelta(minutes=15),
        T0 + timedelta(minutes=30),
        1.10390,
        1.10430,
        1.10385,
        1.10412,
    )
    m15_rev_2 = _bar(
        T0 + timedelta(minutes=30),
        T0 + timedelta(minutes=45),
        1.10412,
        1.10460,
        1.10410,
        1.10455,
    )
    res_rev = find(
        _make_auction_state(
            mode="scalp",
            ref_profile=ref_sc,
            trigger_bar=m5_trig,
            accept_bars=(m15_rev_1, m15_rev_2),
            atr=0.00100,
            spread=0.00012,
            excursion_high=1.10460,
        ),
        BrainState.initial(),
        cfg,
    )
    assert len(res_rev) == 1
    assert res_rev[0].excursion_atr == pytest.approx(0.12, abs=1e-12)

    # --- 2. Swing Acceptance Short at VAL (H4 bars closing at 04:00 and 08:00, M15 trigger at 08:00) ---
    # ref.val = 1.10000, atr = 0.00200, spread = 0.00015
    # Accept bar 1: close = 1.09940 (0.30 ATR below VAL)
    # Accept bar 2: close = 1.09900 (0.50 ATR below VAL) -> min excursion_atr = 0.30
    # Entry = 1.10000 (Sell Limit)
    # Stop  = 1.10000 + 0.00015 + 2.0 * 0.00200 = 1.10415
    # R     = 1.10415 - 1.10000 = 0.00415
    # T1    = 1.10000 - 1.5 * 0.00415 = 1.093775
    # T2    = 1.10000 - 3.0 * 0.00415 = 1.08755
    ref_sw = _profile(val=1.10000, poc=1.10200, vah=1.10400)
    h4_1 = _bar(T0, T0 + timedelta(hours=4), 1.10020, 1.10030, 1.09920, 1.09940)
    h4_2 = _bar(
        T0 + timedelta(hours=4),
        T0 + timedelta(hours=8),
        1.09940,
        1.09960,
        1.09890,
        1.09900,
    )
    m15_trig = _bar(
        T0 + timedelta(hours=7, minutes=45),
        T0 + timedelta(hours=8),
        1.09910,
        1.09920,
        1.09895,
        1.09900,
    )
    auction_sw = _make_auction_state(
        mode="swing",
        ref_profile=ref_sw,
        trigger_bar=m15_trig,
        accept_bars=(h4_1, h4_2),
        atr=0.00200,
        spread=0.00015,
        excursion_high=1.10030,
        excursion_low=1.09890,
    )
    res_sw = find(auction_sw, BrainState.initial(), cfg)
    assert len(res_sw) == 1
    acc_sw = res_sw[0]
    assert acc_sw.mode == "swing"
    assert acc_sw.setup == "acceptance"
    assert acc_sw.side == "short"
    assert acc_sw.edge == "val"
    assert acc_sw.order_type == "limit"
    assert acc_sw.bar_close_utc == T0 + timedelta(hours=8)
    assert acc_sw.entry == pytest.approx(1.10000, abs=1e-12)
    assert acc_sw.stop == pytest.approx(1.10415, abs=1e-12)
    assert acc_sw.r_distance == pytest.approx(0.00415, abs=1e-12)
    assert acc_sw.t1 == pytest.approx(1.093775, abs=1e-12)
    assert acc_sw.t2 == pytest.approx(1.08755, abs=1e-12)
    assert acc_sw.excursion_atr == pytest.approx(0.30, abs=1e-12)
    assert acc_sw.limit_ttl_bars == 16


def test_acceptance_simultaneous_close_gate_and_non_consecutive_checks() -> None:
    """Acceptance fires ONLY when accept_bars[-1] closes with bar_close_utc and all N recent bars closed outside."""
    cfg = _make_config()
    ref = _profile(val=1.10000, poc=1.10200, vah=1.10400)

    m15_1 = _bar(T0, T0 + timedelta(minutes=15), 1.10380, 1.10450, 1.10380, 1.10430)
    m15_2 = _bar(
        T0 + timedelta(minutes=15),
        T0 + timedelta(minutes=30),
        1.10430,
        1.10460,
        1.10420,
        1.10445,
    )

    # M5 closes at 00:20 while latest closed M15 closed at 00:15 -> must NOT fire.
    m15_early = _bar(T0, T0 + timedelta(minutes=15), 1.10380, 1.10450, 1.10380, 1.10430)
    m15_prev = _bar(
        T0 - timedelta(minutes=15),
        T0,
        1.10380,
        1.10430,
        1.10380,
        1.10420,
    )
    m5_0020 = _bar(
        T0 + timedelta(minutes=15),
        T0 + timedelta(minutes=20),
        1.10430,
        1.10440,
        1.10420,
        1.10435,
    )
    assert (
        find(
            _make_auction_state(
                mode="scalp",
                ref_profile=ref,
                trigger_bar=m5_0020,
                accept_bars=(m15_prev, m15_early),
                excursion_high=1.10450,
            ),
            BrainState.initial(),
            cfg,
        )
        == ()
    )

    # M5 closes at 00:35 while latest closed M15 closed at 00:30 -> must NOT re-fire!
    m5_off_sync = _bar(
        T0 + timedelta(minutes=30),
        T0 + timedelta(minutes=35),
        1.10445,
        1.10455,
        1.10435,
        1.10450,
    )
    assert (
        find(
            _make_auction_state(
                mode="scalp",
                ref_profile=ref,
                trigger_bar=m5_off_sync,
                accept_bars=(m15_1, m15_2),
                excursion_high=1.10460,
            ),
            BrainState.initial(),
            cfg,
        )
        == ()
    )

    # Fewer than accept_closes accept bars (0 or 1) -> returns ().
    m5_at_15 = _bar(
        T0 + timedelta(minutes=10),
        T0 + timedelta(minutes=15),
        1.10410,
        1.10440,
        1.10405,
        1.10430,
    )
    assert (
        find(
            _make_auction_state(
                mode="scalp",
                ref_profile=ref,
                trigger_bar=m5_at_15,
                accept_bars=(),
                excursion_high=1.10440,
            ),
            BrainState.initial(),
            cfg,
        )
        == ()
    )
    assert (
        find(
            _make_auction_state(
                mode="scalp",
                ref_profile=ref,
                trigger_bar=m5_at_15,
                accept_bars=(m15_1,),
                excursion_high=1.10450,
            ),
            BrainState.initial(),
            cfg,
        )
        == ()
    )

    # 1 close outside (> VAH) + 1 close inside (== VAH or < VAH) -> must NOT fire.
    m5_at_30 = _bar(
        T0 + timedelta(minutes=25),
        T0 + timedelta(minutes=30),
        1.10420,
        1.10425,
        1.10400,
        1.10405,
    )
    for inside_close in (1.10400, 1.10395):
        m15_inside = _bar(
            T0 + timedelta(minutes=15),
            T0 + timedelta(minutes=30),
            1.10430,
            1.10435,
            min(inside_close, 1.10390),
            inside_close,
        )
        # Note: if close == 1.10395 < vah and > poc, bar_low=1.10390 -> keep trigger_bar.close >= vah to isolate acceptance.
        assert (
            find(
                _make_auction_state(
                    mode="scalp",
                    ref_profile=ref,
                    trigger_bar=m5_at_30,
                    accept_bars=(m15_1, m15_inside),
                    excursion_high=1.10450,
                ),
                BrainState.initial(),
                cfg,
            )
            == ()
        )

    # 1 close inside + 1 close outside (first outside bar only) -> must NOT fire.
    m15_in_first = _bar(T0, T0 + timedelta(minutes=15), 1.10300, 1.10400, 1.10290, 1.10390)
    assert (
        find(
            _make_auction_state(
                mode="scalp",
                ref_profile=ref,
                trigger_bar=m5_at_30,
                accept_bars=(m15_in_first, m15_2),
                excursion_high=1.10460,
            ),
            BrainState.initial(),
            cfg,
        )
        == ()
    )


def test_attempt_caps_config_toggles_state_guards_and_deterministic_order() -> None:
    """Attempts caps block matching edge only; config toggles & pre-check guards disable cleanly."""
    cfg = _make_config()
    ref = _profile(val=1.09800, poc=1.10100, vah=1.10400)

    # Setup where VAH rejection is ready.
    bar_vah_rej = _bar(
        T0 + timedelta(minutes=10),
        T0 + timedelta(minutes=15),
        1.10410,
        1.10450,
        1.10340,
        1.10350,
    )
    auction_vah_rej = _make_auction_state(
        mode="scalp",
        ref_profile=ref,
        trigger_bar=bar_vah_rej,
        atr=0.00100,
        spread=0.00012,
        excursion_high=1.10450,
    )
    # attempts_vah == 1 blocks VAH rejection; attempts_val == 1 does NOT block VAH rejection.
    assert find(auction_vah_rej, BrainState(attempts_vah=1, attempts_val=0), cfg) == ()
    assert len(find(auction_vah_rej, BrainState(attempts_vah=0, attempts_val=1), cfg)) == 1

    # Setup where VAH acceptance is ready.
    m15_1 = _bar(T0, T0 + timedelta(minutes=15), 1.10390, 1.10450, 1.10380, 1.10430)
    m15_2 = _bar(
        T0 + timedelta(minutes=15),
        T0 + timedelta(minutes=30),
        1.10430,
        1.10460,
        1.10415,
        1.10440,
    )
    m5_at_30 = _bar(
        T0 + timedelta(minutes=25),
        T0 + timedelta(minutes=30),
        1.10435,
        1.10445,
        1.10430,
        1.10440,
    )
    auction_vah_acc = _make_auction_state(
        mode="scalp",
        ref_profile=ref,
        trigger_bar=m5_at_30,
        accept_bars=(m15_1, m15_2),
        atr=0.00100,
        spread=0.00012,
        excursion_high=1.10460,
    )
    assert find(auction_vah_acc, BrainState(attempts_vah=1, attempts_val=0), cfg) == ()
    assert len(find(auction_vah_acc, BrainState(attempts_vah=0, attempts_val=1), cfg)) == 1

    # Setup where VAL rejection AND VAL acceptance are toggled individually; also verify VAL blocked by attempts_val == 1.
    ref_val = _profile(val=1.10000, poc=1.10300, vah=1.10600)
    bar_val_rej = _bar(
        T0 + timedelta(minutes=10),
        T0 + timedelta(minutes=15),
        1.09990,
        1.10060,
        1.09950,
        1.10050,
    )
    auction_val_rej = _make_auction_state(
        mode="scalp",
        ref_profile=ref_val,
        trigger_bar=bar_val_rej,
        atr=0.00100,
        spread=0.00012,
        excursion_low=1.09950,
    )
    assert find(auction_val_rej, BrainState(attempts_vah=0, attempts_val=1), cfg) == ()
    assert len(find(auction_val_rej, BrainState(attempts_vah=1, attempts_val=0), cfg)) == 1

    m15_val_1 = _bar(T0, T0 + timedelta(minutes=15), 1.10010, 1.10015, 1.09950, 1.09960)
    m15_val_2 = _bar(
        T0 + timedelta(minutes=15),
        T0 + timedelta(minutes=30),
        1.09960,
        1.09980,
        1.09940,
        1.09950,
    )
    m5_val_30 = _bar(
        T0 + timedelta(minutes=25),
        T0 + timedelta(minutes=30),
        1.09955,
        1.09960,
        1.09945,
        1.09950,
    )
    auction_val_acc = _make_auction_state(
        mode="scalp",
        ref_profile=ref_val,
        trigger_bar=m5_val_30,
        accept_bars=(m15_val_1, m15_val_2),
        atr=0.00100,
        spread=0.00012,
        excursion_low=1.09940,
    )
    assert find(auction_val_acc, BrainState(attempts_vah=0, attempts_val=1), cfg) == ()
    assert len(find(auction_val_acc, BrainState(attempts_vah=1, attempts_val=0), cfg)) == 1

    # Config toggles: allow_rejection=False disables rejection while leaving acceptance active; vice versa.
    cfg_no_rej = _make_config(scalp_overrides={"allow_rejection": False})
    cfg_no_acc = _make_config(scalp_overrides={"allow_acceptance": False})
    assert find(auction_vah_rej, BrainState.initial(), cfg_no_rej) == ()
    assert len(find(auction_vah_acc, BrainState.initial(), cfg_no_rej)) == 1
    assert len(find(auction_vah_rej, BrainState.initial(), cfg_no_acc)) == 1
    assert find(auction_vah_acc, BrainState.initial(), cfg_no_acc) == ()

    # State guards: unfrozen, atr == 0.0, and both_edges_hit=True all return ().
    assert (
        find(
            _make_auction_state(
                mode="scalp",
                ref_profile=ref,
                trigger_bar=bar_vah_rej,
                is_frozen=False,
                excursion_high=1.10450,
            ),
            BrainState.initial(),
            cfg,
        )
        == ()
    )
    assert (
        find(
            _make_auction_state(
                mode="scalp",
                ref_profile=ref,
                trigger_bar=bar_vah_rej,
                atr=0.0,
                excursion_high=1.10450,
            ),
            BrainState.initial(),
            cfg,
        )
        == ()
    )
    assert (
        find(
            _make_auction_state(
                mode="scalp",
                ref_profile=ref,
                trigger_bar=bar_vah_rej,
                both_edges_hit=True,
                excursion_high=1.10450,
            ),
            BrainState.initial(),
            cfg,
        )
        == ()
    )

    # Unknown reject_t1_mode raises ValueError; missing reject_t1_r for r_mult raises KeyError.
    cfg_bad_mode = _make_config(scalp_overrides={"reject_t1_mode": "invalid"})
    with pytest.raises(ValueError, match="reject_t1_mode"):
        find(auction_vah_rej, BrainState.initial(), cfg_bad_mode)

    cfg_missing_r = _make_config(scalp_overrides={"reject_t1_mode": "r_mult"})
    with pytest.raises(KeyError, match="reject_t1_r"):
        find(auction_vah_rej, BrainState.initial(), cfg_missing_r)

    # Zero stop distance in Acceptance (accept_stop_atr=0.0, spread=0.0) cleanly skips without Candidate error.
    cfg_zero_r = _make_config(scalp_overrides={"accept_stop_atr": 0.0})
    auction_zero_r = _make_auction_state(
        mode="scalp",
        ref_profile=ref,
        trigger_bar=m5_at_30,
        accept_bars=(m15_1, m15_2),
        atr=0.00100,
        spread=0.0,
        excursion_high=1.10460,
    )
    assert find(auction_zero_r, BrainState.initial(), cfg_zero_r) == ()

    # Synthetic deterministic order check: VAH rejection before VAH acceptance.
    auction_both = _make_auction_state(
        mode="scalp",
        ref_profile=ref,
        trigger_bar=_bar(
            T0 + timedelta(minutes=25),
            T0 + timedelta(minutes=30),
            1.10410,
            1.10450,
            1.10340,
            1.10350,
        ),
        accept_bars=(m15_1, m15_2),
        atr=0.00100,
        spread=0.00012,
        excursion_high=1.10450,
    )
    ordered = find(auction_both, BrainState.initial(), cfg)
    assert [c.setup for c in ordered] == ["rejection", "acceptance"]
