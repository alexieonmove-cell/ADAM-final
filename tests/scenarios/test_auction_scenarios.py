"""Scenario tests for ``core/auction.py`` (Task 5: ATR, profiles, freeze/unfreeze state machine)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from core.auction import compute_wilder_atr, update_state
from core.types import AuctionState, Bar, BrainState, Profile, Snapshot

UTC = timezone.utc
T0 = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)
TICK_SIZE = 0.00001
PIP_SIZE = 0.0001
DEFAULT_SPREAD = 0.00012


def _make_config(
    *,
    window_bars: int = 20,
    atr_period: int = 14,
    bin_atr_div: int = 8,
    value_area_pct: float = 0.70,
    tpo_bracket_min: int = 30,
    unfreeze_closes: int = 6,
    unfreeze_outside_closes: int = 12,
    unfreeze_outside_atr: float = 1.0,
    poc_migration_bars: int = 12,
    decision_tf_min: int = 5,
    accept_tf_min: int = 15,
) -> dict[str, Any]:
    return {
        "profile": {
            "atr_period": atr_period,
            "bin_atr_div": bin_atr_div,
            "value_area_pct": value_area_pct,
            "tpo_bracket_min": tpo_bracket_min,
            "unfreeze_closes": unfreeze_closes,
            "unfreeze_outside_closes": unfreeze_outside_closes,
            "unfreeze_outside_atr": unfreeze_outside_atr,
            "poc_migration_bars": poc_migration_bars,
        },
        "scalp": {
            "decision_tf_min": decision_tf_min,
            "window_bars": window_bars,
            "accept_tf_min": accept_tf_min,
        },
        "swing": {
            "decision_tf_min": 15,
            "window_bars": 500,
            "accept_tf_min": 240,
        },
    }


def _bar(
    open_time: datetime,
    close_time: datetime,
    open_p: float,
    high_p: float,
    low_p: float,
    close_p: float,
    volume: int = 10,
) -> Bar:
    return Bar(
        open_time_utc=open_time,
        close_time_utc=close_time,
        open=round(open_p, 6),
        high=round(high_p, 6),
        low=round(low_p, 6),
        close=round(close_p, 6),
        volume=volume,
    )


def _m1_bar(
    open_time: datetime,
    open_p: float,
    high_p: float,
    low_p: float,
    close_p: float,
    volume: int = 10,
) -> Bar:
    return _bar(
        open_time,
        open_time + timedelta(minutes=1),
        open_p,
        high_p,
        low_p,
        close_p,
        volume=volume,
    )


def _m5_from_spec(
    bar_idx: int,
    open_p: float,
    high_p: float,
    low_p: float,
    close_p: float,
    *,
    poc_anchor: float | None = None,
    anchor_vol: int = 10,
    edge_vol: int = 10,
    start_time: datetime = T0,
) -> tuple[Bar, ...]:
    """Create 5 M1 bars forming an exact M5 bar with optional POC-concentrated volume."""
    base_t = start_time + timedelta(minutes=5 * bar_idx)
    mid = round((high_p + low_p) / 2.0, 6)
    anchor = mid if poc_anchor is None else round(poc_anchor, 6)
    m4_high = max(anchor, round(close_p, 6))
    m4_low = min(anchor, round(close_p, 6))
    return (
        _m1_bar(base_t + timedelta(minutes=0), open_p, high_p, low_p, anchor, edge_vol),
        _m1_bar(base_t + timedelta(minutes=1), anchor, anchor, anchor, anchor, anchor_vol),
        _m1_bar(base_t + timedelta(minutes=2), anchor, anchor, anchor, anchor, anchor_vol),
        _m1_bar(base_t + timedelta(minutes=3), anchor, anchor, anchor, anchor, anchor_vol),
        _m1_bar(base_t + timedelta(minutes=4), anchor, m4_high, m4_low, close_p, edge_vol),
    )


def _step_m5(
    m1_history: list[Bar],
    state: BrainState,
    config: dict[str, Any],
    *,
    pair: str = "EUR_USD",
    mode: str = "scalp",
    spread: float = DEFAULT_SPREAD,
) -> tuple[AuctionState, BrainState]:
    """Evaluate a snapshot whose ``now_utc`` equals the latest M1 close time."""
    now_utc = m1_history[-1].close_time_utc
    snap = Snapshot(
        pair=pair,
        mode=mode,  # type: ignore[arg-type]
        now_utc=now_utc,
        m1_bars=tuple(m1_history),
        spread=spread,
        tick_size=TICK_SIZE,
        pip_size=PIP_SIZE,
    )
    return update_state(snap, state, config)


def _build_stable_frozen_episode(
    *,
    window_bars: int = 20,
    bar_range: float = 0.0016,
    poke_high_delta: float = 0.0015,
    poke_side: str = "high",
    config: dict[str, Any] | None = None,
) -> tuple[list[Bar], AuctionState, BrainState, dict[str, Any], int]:
    """Run enough bars to establish a full window and trigger a clean t-1 VA freeze."""
    cfg = config if config is not None else _make_config(window_bars=window_bars)
    m1_history: list[Bar] = []
    state = BrainState.initial()

    low_base = 1.1000
    high_base = round(low_base + bar_range, 6)
    mid = round(low_base + bar_range / 2.0, 6)

    # First window_bars + 1 bars build the full window AND establish prev_dev_profile
    # with a symmetric bell-shaped Volume Profile so val < poc < vah.
    bar_idx = 0
    for _ in range(window_bars + 1):
        base_t = T0 + timedelta(minutes=5 * bar_idx)
        m1_history.extend(
            (
                _m1_bar(base_t + timedelta(minutes=0), mid, high_base, low_base, mid, volume=20),
                _m1_bar(base_t + timedelta(minutes=1), mid, high_base - 0.0002, low_base + 0.0002, mid, volume=20),
                _m1_bar(base_t + timedelta(minutes=2), mid, high_base - 0.0004, low_base + 0.0004, mid, volume=20),
                _m1_bar(base_t + timedelta(minutes=3), mid, high_base - 0.0006, low_base + 0.0006, mid, volume=20),
                _m1_bar(base_t + timedelta(minutes=4), mid, high_base - 0.0004, low_base + 0.0004, mid, volume=20),
            )
        )
        _, state = _step_m5(m1_history, state, cfg)
        bar_idx += 1

    assert state.is_frozen is False
    assert state.prev_dev_profile is not None
    prev_dev = state.prev_dev_profile
    assert prev_dev.val < prev_dev.poc < prev_dev.vah

    if poke_side == "high":
        # Poke strictly above prev_dev.vah without dipping below prev_dev.val, keeping range == bar_range.
        poke_high = round(prev_dev.vah + poke_high_delta, 6)
        poke_low = round(max(prev_dev.val, poke_high - bar_range), 6)
        poke_open = round(max(poke_low, prev_dev.poc), 6)
        poke_close = round(prev_dev.vah + 0.0002, 6)
        m1_history.extend(
            _m5_from_spec(
                bar_idx,
                poke_open,
                poke_high,
                poke_low,
                poke_close,
                poc_anchor=poke_close,
                anchor_vol=50,
                edge_vol=5,
            )
        )
    else:
        poke_low = round(prev_dev.val - poke_high_delta, 6)
        poke_high = round(min(prev_dev.vah, poke_low + bar_range), 6)
        poke_open = round(min(poke_high, prev_dev.poc), 6)
        poke_close = round(prev_dev.val - 0.0002, 6)
        m1_history.extend(
            _m5_from_spec(
                bar_idx,
                poke_open,
                poke_high,
                poke_low,
                poke_close,
                poc_anchor=poke_close,
                anchor_vol=50,
                edge_vol=5,
            )
        )

    auction, state = _step_m5(m1_history, state, cfg)
    bar_idx += 1
    assert auction.is_frozen is True
    assert auction.ref_profile == prev_dev
    return m1_history, auction, state, cfg, bar_idx


def test_wilder_atr_14_hand_worked_and_warmup() -> None:
    """Wilder ATR(14) returns 0.0 during warmup and matches exact hand-worked TR/RMA steps."""
    # Bars 0..12: range 0.0018, close 1.1000 (12 TRs = 0.0018 each -> sum = 0.0216).
    bars: list[Bar] = []
    for i in range(13):
        t = T0 + timedelta(minutes=5 * i)
        bars.append(_bar(t, t + timedelta(minutes=5), 1.1000, 1.1009, 1.0991, 1.1000))

    # Bar 13: UP GAP from prev_close=1.1000 -> H-L=0.0012, |H-prevC|=0.0032 -> TR_13=0.0032.
    t13 = T0 + timedelta(minutes=5 * 13)
    bars.append(_bar(t13, t13 + timedelta(minutes=5), 1.1025, 1.1032, 1.1020, 1.1025))

    # Bar 14: DOWN GAP from prev_close=1.1025 -> H-L=0.0010, |L-prevC|=0.0032 -> TR_14=0.0032.
    t14 = T0 + timedelta(minutes=5 * 14)
    bars.append(_bar(t14, t14 + timedelta(minutes=5), 1.0998, 1.1003, 1.0993, 1.1000))

    # Bar 15: Range TR=0.0034 -> Wilder RMA step 1: (0.0020*13 + 0.0034)/14 = 0.0021.
    t15 = T0 + timedelta(minutes=5 * 15)
    bars.append(_bar(t15, t15 + timedelta(minutes=5), 1.1000, 1.1017, 1.0983, 1.1000))

    # Bar 16: UP GAP TR=0.0035 -> Wilder RMA step 2: (0.0021*13 + 0.0035)/14 = 0.0022.
    t16 = T0 + timedelta(minutes=5 * 16)
    bars.append(_bar(t16, t16 + timedelta(minutes=5), 1.1030, 1.1035, 1.1025, 1.1030))

    assert compute_wilder_atr((), 14) == 0.0
    assert compute_wilder_atr(bars[:1], 14) == 0.0
    assert compute_wilder_atr(bars[:14], 14) == 0.0  # < period + 1 returns 0.0

    assert compute_wilder_atr(bars[:15], 14) == pytest.approx(0.0020, abs=1e-12)
    assert compute_wilder_atr(bars[:16], 14) == pytest.approx(0.0021, abs=1e-12)
    assert compute_wilder_atr(bars[:17], 14) == pytest.approx(0.0022, abs=1e-12)

    with pytest.raises(ValueError):
        compute_wilder_atr(bars, 0)
    with pytest.raises(ValueError):
        compute_wilder_atr(bars, -14)


def test_bin_size_rounding_and_zero_range_guard() -> None:
    """ATR/8 rounds to tick size (min 1 tick), and flat bars safely yield atr=0.0, bin_size=tick_size."""
    cfg = _make_config(window_bars=20)

    # Case 1: Constant TR = 0.0011 -> ATR/8 = 0.0001375 -> 13.75 ticks -> round = 14 -> 0.00014.
    m1_up: list[Bar] = []
    for i in range(15):
        m1_up.extend(_m5_from_spec(i, 1.1000, 1.1011, 1.1000, 1.1000, anchor_vol=10, edge_vol=10))
    auction_1, _ = _step_m5(m1_up, BrainState.initial(), cfg)
    assert auction_1.atr == pytest.approx(0.0011, abs=1e-12)
    assert auction_1.bin_size == pytest.approx(0.00014, abs=1e-12)

    # Case 1b: Constant TR = 0.0009 -> ATR/8 = 0.0001125 -> 11.25 ticks -> round = 11 -> 0.00011.
    m1_down: list[Bar] = []
    for i in range(15):
        m1_down.extend(_m5_from_spec(i, 1.1000, 1.1009, 1.1000, 1.1000, anchor_vol=10, edge_vol=10))
    auction_1b, _ = _step_m5(m1_down, BrainState.initial(), cfg)
    assert auction_1b.atr == pytest.approx(0.0009, abs=1e-12)
    assert auction_1b.bin_size == pytest.approx(0.00011, abs=1e-12)

    # Case 2: Tiny TR = 0.00002 -> ATR/8 = 0.0000025 (0.25 ticks) -> clamped to minimum 1 tick (0.00001).
    m1_tiny: list[Bar] = []
    for i in range(15):
        m1_tiny.extend(_m5_from_spec(i, 1.10000, 1.10001, 1.09999, 1.10000, anchor_vol=10, edge_vol=10))
    auction_2, _ = _step_m5(m1_tiny, BrainState.initial(), cfg)
    assert auction_2.atr == pytest.approx(0.00002, abs=1e-12)
    assert auction_2.bin_size == pytest.approx(TICK_SIZE, abs=1e-12)

    # Case 3: Flat bars (ATR == 0.0) fall back to bin_size = tick_size without dividing by zero.
    m1_flat: list[Bar] = []
    for i in range(20):
        m1_flat.extend(_m5_from_spec(i, 1.1000, 1.1000, 1.1000, 1.1000, anchor_vol=10, edge_vol=10))
    auction_3, _ = _step_m5(m1_flat, BrainState.initial(), cfg)
    assert auction_3.atr == 0.0
    assert auction_3.bin_size == TICK_SIZE
    assert auction_3.median_bar_range == 0.0
    assert auction_3.poc_migration == 0.0
    assert auction_3.vol_profile.poc == pytest.approx(1.1000)
    assert auction_3.vol_profile.val == pytest.approx(1.1000)
    assert auction_3.vol_profile.vah == pytest.approx(1.1000)


def test_partial_edge_tpo_brackets_dropped_and_warmup_fallback() -> None:
    """Rolling windows starting at :15 or :45 drop partial leading and trailing 30-min TPO brackets."""
    # Case A: 12-bar window spanning [00:15, 01:15).
    # Only [00:30, 01:00) is a complete 30-min bracket inside the window;
    # [00:15, 00:30) (partial leading [00:00, 00:30)) and [01:00, 01:15) (partial trailing [01:00, 01:30))
    # must be dropped from TPO while remaining in Volume Profile.
    cfg = _make_config(window_bars=12, atr_period=5)
    m1_a: list[Bar] = []
    for i in range(15):  # 00:00 -> 01:15 (15 M5 bars; last 12 span [00:15, 01:15))
        t = T0 + timedelta(minutes=5 * i)
        if t < T0 + timedelta(minutes=15):
            # Outside 12-bar window entirely.
            m1_a.extend(_m5_from_spec(i, 1.0990, 1.1000, 1.0985, 1.0995))
        elif t < T0 + timedelta(minutes=30):
            # Partial leading bracket [00:00, 00:30) -> distinct range 1.1040..1.1056.
            m1_a.extend(_m5_from_spec(i, 1.1048, 1.1056, 1.1040, 1.1048, anchor_vol=5, edge_vol=5))
        elif t < T0 + timedelta(minutes=60):
            # Full bracket [00:30, 01:00) -> core range 1.1000..1.1016.
            m1_a.extend(_m5_from_spec(i, 1.1008, 1.1016, 1.1000, 1.1008, anchor_vol=20, edge_vol=10))
        else:
            # Partial trailing bracket [01:00, 01:30) -> distinct range 1.1080..1.1096.
            m1_a.extend(_m5_from_spec(i, 1.1088, 1.1096, 1.1080, 1.1088, anchor_vol=5, edge_vol=5))

    auction_a, _ = _step_m5(m1_a, BrainState.initial(), cfg)
    assert auction_a.decision_bars[0].open_time_utc == T0 + timedelta(minutes=15)
    assert auction_a.decision_bars[-1].close_time_utc == T0 + timedelta(minutes=75)
    # Volume Profile includes [00:15, 01:15), so it sees both 1.1040+ and 1.1080+.
    assert auction_a.vol_profile.bins[-1][0] >= 1.1080 - auction_a.bin_size
    assert auction_a.vol_profile.bins[0][0] <= 1.1000
    # TPO Profile ONLY includes full bracket [00:30, 01:00), strictly within [1.1000 - bin_size, 1.1016].
    assert auction_a.tpo_profile.bins[0][0] >= 1.1000 - auction_a.bin_size
    assert auction_a.tpo_profile.bins[-1][0] <= 1.1016
    assert auction_a.tpo_profile.vah <= 1.1016
    assert auction_a.tpo_profile.val >= 1.1000 - auction_a.bin_size

    # Case B: 12-bar window spanning [00:45, 01:45) -> only [01:00, 01:30) kept.
    m1_b: list[Bar] = []
    for i in range(21):  # 00:00 -> 01:45 (last 12 span [00:45, 01:45))
        t = T0 + timedelta(minutes=5 * i)
        if t < T0 + timedelta(minutes=45):
            m1_b.extend(_m5_from_spec(i, 1.0990, 1.1000, 1.0985, 1.0995))
        elif t < T0 + timedelta(minutes=60):
            # Partial leading [00:30, 01:00) -> 1.1040..1.1056.
            m1_b.extend(_m5_from_spec(i, 1.1048, 1.1056, 1.1040, 1.1048))
        elif t < T0 + timedelta(minutes=90):
            # Full bracket [01:00, 01:30) -> 1.1000..1.1016.
            m1_b.extend(_m5_from_spec(i, 1.1008, 1.1016, 1.1000, 1.1008))
        else:
            # Partial trailing [01:30, 02:00) -> 1.1080..1.1096.
            m1_b.extend(_m5_from_spec(i, 1.1088, 1.1096, 1.1080, 1.1088))

    auction_b, _ = _step_m5(m1_b, BrainState.initial(), cfg)
    assert auction_b.decision_bars[0].open_time_utc == T0 + timedelta(minutes=45)
    assert auction_b.decision_bars[-1].close_time_utc == T0 + timedelta(minutes=105)
    assert auction_b.vol_profile.bins[-1][0] >= 1.1080 - auction_b.bin_size
    assert auction_b.tpo_profile.val >= 1.1000 - auction_b.bin_size
    assert auction_b.tpo_profile.vah <= 1.1016

    # Case C: Early warmup before first full 30-min bracket closes -> tpo_profile falls back to vol_profile.
    m1_early: list[Bar] = []
    for i in range(5):  # 00:00 -> 00:25
        m1_early.extend(_m5_from_spec(i, 1.1008, 1.1016, 1.1000, 1.1008))
    auction_early, _ = _step_m5(m1_early, BrainState.initial(), cfg)
    assert auction_early.tpo_profile == auction_early.vol_profile
    assert auction_early.is_mature is False


def test_maturity_gate_and_exact_12_bar_poc_migration() -> None:
    """is_mature requires full window, 12 prior POCs, and closed TPO; poc_migration is signed bins."""
    cfg = _make_config(window_bars=16, atr_period=14, poc_migration_bars=12)
    m1_history: list[Bar] = []
    state = BrainState.initial()

    # Step bars 0..14 (1..15 bars, < window_bars=16): warmup, no POC appended yet.
    for i in range(15):
        m1_history.extend(
            _m5_from_spec(
                i,
                1.1008,
                1.1016,
                1.1000,
                1.1008,
                poc_anchor=1.1004,
                anchor_vol=50,
                edge_vol=1,
            )
        )
        auction, state = _step_m5(m1_history, state, cfg)
        assert auction.is_mature is False
        assert auction.poc_migration == 0.0
        assert state.poc_history == ()

    # Bar 15 (16th bar): first full window -> POC = 1.1004 recorded, still not mature (0 prior POCs).
    m1_history.extend(
        _m5_from_spec(
            15,
            1.1008,
            1.1016,
            1.1000,
            1.1008,
            poc_anchor=1.1004,
            anchor_vol=50,
            edge_vol=1,
        )
    )
    auction_w0, state = _step_m5(m1_history, state, cfg)
    assert auction_w0.atr == pytest.approx(0.0016, abs=1e-12)
    assert auction_w0.bin_size == pytest.approx(0.0002, abs=1e-12)
    assert auction_w0.vol_profile.poc == pytest.approx(1.1004, abs=1e-12)
    assert auction_w0.is_mature is False
    assert auction_w0.poc_migration == 0.0
    assert len(state.poc_history) == 1

    # Bars 16..26 (11 more full-window bars): poc_history grows to length 12, still not mature before step 27.
    for i in range(16, 27):
        m1_history.extend(
            _m5_from_spec(
                i,
                1.1008,
                1.1016,
                1.1000,
                1.1008,
                poc_anchor=1.1014,
                anchor_vol=1000,
                edge_vol=1,
            )
        )
        auction_mid, state = _step_m5(m1_history, state, cfg)
        assert auction_mid.is_mature is False
        assert auction_mid.poc_migration == 0.0
        assert len(state.poc_history) == i - 14  # 2..12

    # Bar 27 (12 bars after bar 15): prev_state.poc_history has 12 entries -> NOW MATURE!
    # Window covers bars [12..27]: bars 12..15 had 4*150=600 at 1.1004; bars 16..27 have 12*3000=36000 at 1.1014.
    m1_history.extend(
        _m5_from_spec(
            27,
            1.1008,
            1.1016,
            1.1000,
            1.1008,
            poc_anchor=1.1014,
            anchor_vol=1000,
            edge_vol=1,
        )
    )
    auction_up, state = _step_m5(m1_history, state, cfg)
    assert auction_up.is_mature is True
    assert auction_up.bin_size == pytest.approx(0.0002, abs=1e-12)
    assert auction_up.vol_profile.poc == pytest.approx(1.1014, abs=1e-12)
    assert auction_up.poc_migration == pytest.approx((1.1014 - 1.1004) / 0.0002)
    assert auction_up.poc_migration == pytest.approx(5.0)
    assert len(state.poc_history) == 12

    # Bars 28..39 (next 12 bars): shift massive volume down to 1.1000 -> negative POC migration vs bar 27.
    for i in range(28, 40):
        m1_history.extend(
            _m5_from_spec(
                i,
                1.1008,
                1.1016,
                1.1000,
                1.1008,
                poc_anchor=1.1000,
                anchor_vol=10000,
                edge_vol=1,
            )
        )
        auction_down, state = _step_m5(m1_history, state, cfg)

    assert auction_down.is_mature is True
    assert auction_down.vol_profile.poc == pytest.approx(1.1000, abs=1e-12)
    assert auction_down.poc_migration == pytest.approx((1.1000 - 1.1014) / 0.0002)
    assert auction_down.poc_migration == pytest.approx(-7.0)

    # Also verify maturity stays False if tpo_bars is empty even with full window and >=12 POCs.
    cfg_no_tpo = _make_config(window_bars=6, atr_period=5, poc_migration_bars=2)
    m1_short: list[Bar] = []
    short_state = BrainState.initial()
    # Bars 0..8 reach 00:45 -> 6-bar window is [00:15, 00:45), which contains NO full 30-min bracket!
    for i in range(9):
        m1_short.extend(_m5_from_spec(i, 1.1008, 1.1016, 1.1000, 1.1008))
        auction_short, short_state = _step_m5(m1_short, short_state, cfg_no_tpo)
    assert len(short_state.poc_history) == 2
    assert auction_short.tpo_profile == auction_short.vol_profile
    assert auction_short.is_mature is False


def test_killer_bar_t_minus_1_freeze_ignores_distorted_current_profile() -> None:
    """KILLER #1: A massive-volume poke locks ref_profile to bar t-1, not distorted bar t vol_profile."""
    cfg = _make_config(window_bars=20, atr_period=14)
    m1_history: list[Bar] = []
    state = BrainState.initial()

    # Build 21 stable bars around 1.1000..1.1016 with low volume.
    for i in range(21):
        m1_history.extend(
            _m5_from_spec(
                i,
                1.1008,
                1.1016,
                1.1000,
                1.1008,
                poc_anchor=1.1008,
                anchor_vol=20,
                edge_vol=5,
            )
        )
        _, state = _step_m5(m1_history, state, cfg)

    assert state.is_frozen is False
    prev_dev = state.prev_dev_profile
    assert isinstance(prev_dev, Profile)

    # Bar 21: massive upward poke above prev_dev.vah with 50,000 volume at 1.1060..1.1080!
    m1_history.extend(
        _m5_from_spec(
            21,
            1.1010,
            1.1080,
            1.1010,
            1.1060,
            poc_anchor=1.1070,
            anchor_vol=50000,
            edge_vol=1000,
        )
    )
    a_freeze, state = _step_m5(m1_history, state, cfg)

    # Verify the developing profile WAS dragged sharply upward, proving the freeze actually isolated t-1.
    assert a_freeze.vol_profile.vah > prev_dev.vah + 0.0040
    assert a_freeze.is_frozen is True
    assert a_freeze.ref_profile == prev_dev
    assert a_freeze.ref_profile.vah < a_freeze.vol_profile.vah
    assert a_freeze.excursion_high == pytest.approx(1.1080)
    assert a_freeze.excursion_low == pytest.approx(1.1010)
    assert a_freeze.both_edges_hit is False

    # Bar 22 pushes even higher (excursion_high updates) without unfreezing.
    m1_history.extend(
        _m5_from_spec(
            22,
            1.1060,
            1.1095,
            1.1040,
            1.1070,
            poc_anchor=1.1080,
            anchor_vol=500,
            edge_vol=10,
        )
    )
    a_22, state = _step_m5(m1_history, state, cfg)
    assert a_22.is_frozen is True
    assert a_22.ref_profile == prev_dev
    assert a_22.excursion_high == pytest.approx(1.1095)
    assert a_22.excursion_low == pytest.approx(1.1010)

    # Bar 23 pulls back lower (excursion_low updates, excursion_high remains 1.1095).
    m1_history.extend(
        _m5_from_spec(
            23,
            1.1070,
            1.1072,
            1.1005,
            1.1040,
            poc_anchor=1.1030,
            anchor_vol=200,
            edge_vol=10,
        )
    )
    a_23, state = _step_m5(m1_history, state, cfg)
    assert a_23.is_frozen is True
    assert a_23.ref_profile == prev_dev
    assert a_23.excursion_high == pytest.approx(1.1095)
    assert a_23.excursion_low == pytest.approx(1.1005)


def test_return_to_value_unfreeze_and_counter_reset() -> None:
    """5 consecutive closes inside [ref.val, ref.vah] stay frozen; outside resets; 6th unfreezes."""
    m1_history, a_freeze, state, cfg, bar_idx = _build_stable_frozen_episode()
    ref = a_freeze.ref_profile

    # 5 consecutive closes inside [ref.val, ref.vah], testing inclusive boundary closes too.
    inside_closes = [ref.vah, ref.poc, ref.val, ref.poc, ref.vah]
    for close_p in inside_closes:
        m1_history.extend(
            _m5_from_spec(
                bar_idx,
                ref.poc,
                max(ref.poc, close_p) + 0.0002,
                min(ref.poc, close_p) - 0.0002,
                close_p,
            )
        )
        auction, state = _step_m5(m1_history, state, cfg)
        bar_idx += 1
        assert auction.is_frozen is True
        assert auction.ref_profile == ref
    assert state.inside_close_count == 5

    # 1 close outside (above ref.vah, below 1 ATR displacement) resets inside_close_count to 0.
    outside_close = round(ref.vah + 0.0002, 6)
    m1_history.extend(
        _m5_from_spec(
            bar_idx,
            ref.vah,
            outside_close + 0.0002,
            ref.poc,
            outside_close,
        )
    )
    auction, state = _step_m5(m1_history, state, cfg)
    bar_idx += 1
    assert auction.is_frozen is True
    assert state.inside_close_count == 0

    # 5 more inside closes still keep state frozen.
    for _ in range(5):
        m1_history.extend(
            _m5_from_spec(bar_idx, ref.poc, ref.vah, ref.val, ref.poc)
        )
        auction, state = _step_m5(m1_history, state, cfg)
        bar_idx += 1
        assert auction.is_frozen is True
    assert state.inside_close_count == 5

    # 6th consecutive close inside unfreezes and snaps ref_profile back to developing vol_profile.
    m1_history.extend(
        _m5_from_spec(bar_idx, ref.poc, ref.vah, ref.val, ref.poc)
    )
    a_unfreeze, state = _step_m5(m1_history, state, cfg)
    assert a_unfreeze.is_frozen is False
    assert a_unfreeze.ref_profile == a_unfreeze.vol_profile
    assert a_unfreeze.excursion_high is None
    assert a_unfreeze.excursion_low is None
    assert state.is_frozen is False
    assert state.inside_close_count == 0
    assert state.outside_displace_count == 0
    assert state.attempts_vah == 0
    assert state.attempts_val == 0


def test_killer_zombie_trend_displacement_unfreeze_upside_and_downside() -> None:
    """KILLER #2: 12 consecutive closes > ref.vah + 1*ATR (or < ref.val - 1*ATR) unfreeze."""
    # --- Upside displacement ---
    m1_up, a_up0, state_up, cfg, idx_up = _build_stable_frozen_episode(
        bar_range=0.0016,
        poke_high_delta=0.0010,
        poke_side="high",
    )
    ref_up = a_up0.ref_profile
    assert a_up0.atr == pytest.approx(0.0016, abs=1e-12)

    # First 3 displaced closes increment outside_displace_count to 3.
    for _ in range(3):
        m1_up.extend(
            _m5_from_spec(
                idx_up,
                ref_up.vah + 0.0030,
                ref_up.vah + 0.0038,
                ref_up.vah + 0.0022,
                ref_up.vah + 0.0035,
            )
        )
        a_step, state_up = _step_m5(m1_up, state_up, cfg)
        idx_up += 1
        assert a_step.is_frozen is True
    assert state_up.outside_displace_count == 3

    # A close between ref.vah and ref.vah + 1.0 * ATR resets outside_displace_count to 0.
    non_displaced_close = round(ref_up.vah + 0.0005, 6)
    m1_up.extend(
        _m5_from_spec(
            idx_up,
            non_displaced_close,
            non_displaced_close + 0.0008,
            non_displaced_close - 0.0008,
            non_displaced_close,
        )
    )
    a_reset, state_up = _step_m5(m1_up, state_up, cfg)
    idx_up += 1
    assert a_reset.is_frozen is True
    assert state_up.outside_displace_count == 0
    assert state_up.inside_close_count == 0

    # A close just below ref.vah + 1.0 * ATR (0.95 * ATR above VAH) must NOT count as displaced.
    near_threshold_close = round(ref_up.vah + 0.95 * a_reset.atr, 6)
    m1_up.extend(
        _m5_from_spec(
            idx_up,
            non_displaced_close,
            near_threshold_close + 0.0001,
            non_displaced_close - 0.0001,
            near_threshold_close,
        )
    )
    a_near, state_up = _step_m5(m1_up, state_up, cfg)
    idx_up += 1
    assert ref_up.vah < a_near.trigger_bar.close < ref_up.vah + a_near.atr
    assert state_up.outside_displace_count == 0
    assert a_near.is_frozen is True

    # 11 consecutive displaced closes stay frozen.
    for n in range(1, 12):
        # Set close comfortably above ref_up.vah + 1.0 * ATR while keeping bar range small (0.0010).
        c_disp = round(ref_up.vah + 0.0040, 6)
        m1_up.extend(
            _m5_from_spec(
                idx_up,
                c_disp,
                c_disp + 0.0005,
                c_disp - 0.0005,
                c_disp,
            )
        )
        a_disp, state_up = _step_m5(m1_up, state_up, cfg)
        idx_up += 1
        assert a_disp.trigger_bar.close > ref_up.vah + a_disp.atr
        assert a_disp.is_frozen is True
        assert state_up.outside_displace_count == n

    # 12th consecutive displaced close unfreezes!
    c_disp = round(ref_up.vah + 0.0040, 6)
    m1_up.extend(
        _m5_from_spec(idx_up, c_disp, c_disp + 0.0005, c_disp - 0.0005, c_disp)
    )
    a_up_unfreeze, state_up = _step_m5(m1_up, state_up, cfg)
    assert a_up_unfreeze.trigger_bar.close > ref_up.vah + a_up_unfreeze.atr
    assert a_up_unfreeze.is_frozen is False
    assert a_up_unfreeze.ref_profile == a_up_unfreeze.vol_profile
    assert a_up_unfreeze.excursion_high is None
    assert a_up_unfreeze.excursion_low is None
    assert state_up.outside_displace_count == 0

    # --- Downside displacement mirror (< ref.val - 1.0 * ATR) ---
    m1_dn, a_dn0, state_dn, cfg_dn, idx_dn = _build_stable_frozen_episode(
        bar_range=0.0016,
        poke_high_delta=0.0010,
        poke_side="low",
    )
    ref_dn = a_dn0.ref_profile

    # 11 consecutive downside displaced closes stay frozen.
    for n in range(1, 12):
        c_dn = round(ref_dn.val - 0.0040, 6)
        m1_dn.extend(
            _m5_from_spec(idx_dn, c_dn, c_dn + 0.0005, c_dn - 0.0005, c_dn)
        )
        a_dn_step, state_dn = _step_m5(m1_dn, state_dn, cfg_dn)
        idx_dn += 1
        assert a_dn_step.trigger_bar.close < ref_dn.val - a_dn_step.atr
        assert a_dn_step.is_frozen is True
        assert state_dn.outside_displace_count == n

    # 1 close between (ref.val - 1*ATR) and ref.val resets counter to 0, then 12 fresh closes unfreeze.
    mid_out_dn = round(ref_dn.val - 0.0004, 6)
    m1_dn.extend(
        _m5_from_spec(idx_dn, mid_out_dn, mid_out_dn + 0.0004, mid_out_dn - 0.0004, mid_out_dn)
    )
    a_dn_reset, state_dn = _step_m5(m1_dn, state_dn, cfg_dn)
    idx_dn += 1
    assert a_dn_reset.is_frozen is True
    assert state_dn.outside_displace_count == 0

    for n in range(1, 12):
        c_dn = round(ref_dn.val - 0.0040, 6)
        m1_dn.extend(
            _m5_from_spec(idx_dn, c_dn, c_dn + 0.0005, c_dn - 0.0005, c_dn)
        )
        a_dn_step, state_dn = _step_m5(m1_dn, state_dn, cfg_dn)
        idx_dn += 1
        assert a_dn_step.is_frozen is True
        assert state_dn.outside_displace_count == n

    c_dn = round(ref_dn.val - 0.0040, 6)
    m1_dn.extend(
        _m5_from_spec(idx_dn, c_dn, c_dn + 0.0005, c_dn - 0.0005, c_dn)
    )
    a_dn_unfreeze, state_dn = _step_m5(m1_dn, state_dn, cfg_dn)
    assert a_dn_unfreeze.is_frozen is False
    assert a_dn_unfreeze.ref_profile == a_dn_unfreeze.vol_profile
    assert state_dn.outside_displace_count == 0


def test_both_edges_hit_guard_unfrozen_and_frozen() -> None:
    """Wide bar poking both > VAH and < VAL sets both_edges_hit=True while unfrozen or frozen."""
    # Case A: Unfrozen -> stays unfrozen (per docs/NOTES.md) and sets both_edges_hit = True.
    cfg = _make_config(window_bars=20)
    m1_unfrozen: list[Bar] = []
    state_u = BrainState.initial()
    for i in range(21):
        m1_unfrozen.extend(_m5_from_spec(i, 1.1008, 1.1016, 1.1000, 1.1008))
        _, state_u = _step_m5(m1_unfrozen, state_u, cfg)
    prev_dev = state_u.prev_dev_profile
    assert prev_dev is not None

    m1_unfrozen.extend(
        _m5_from_spec(
            21,
            1.1008,
            prev_dev.vah + 0.0010,
            prev_dev.val - 0.0010,
            1.1008,
        )
    )
    a_both_u, state_u = _step_m5(m1_unfrozen, state_u, cfg)
    assert a_both_u.is_frozen is False
    assert a_both_u.both_edges_hit is True
    assert a_both_u.ref_profile == a_both_u.vol_profile
    assert a_both_u.excursion_high is None
    assert a_both_u.excursion_low is None
    assert state_u.is_frozen is False

    # Case B: Already frozen -> sets both_edges_hit = True against frozen ref_profile.
    m1_frozen, a_f0, state_f, cfg_f, idx_f = _build_stable_frozen_episode()
    ref_f = a_f0.ref_profile
    m1_frozen.extend(
        _m5_from_spec(
            idx_f,
            ref_f.poc,
            ref_f.vah + 0.0020,
            ref_f.val - 0.0020,
            ref_f.vah + 0.0005,
        )
    )
    a_both_f, state_f = _step_m5(m1_frozen, state_f, cfg_f)
    assert a_both_f.both_edges_hit is True
    assert a_both_f.is_frozen is True
    assert a_both_f.ref_profile == ref_f
    assert a_both_f.excursion_high == pytest.approx(ref_f.vah + 0.0020)
    assert a_both_f.excursion_low == pytest.approx(ref_f.val - 0.0020)
    assert state_f.is_frozen is True


def test_attempts_preserved_while_frozen_and_reset_on_unfreeze() -> None:
    """attempts_vah/attempts_val persist across frozen bars and reset to 0 upon unfreeze."""
    m1_history, a_freeze, state, cfg, bar_idx = _build_stable_frozen_episode()
    ref = a_freeze.ref_profile

    # Simulate downstream brain marking attempts_vah = 1 after an OrderPlan was emitted.
    state_with_attempt = BrainState(
        ref_profile=state.ref_profile,
        is_frozen=state.is_frozen,
        excursion_high=state.excursion_high,
        excursion_low=state.excursion_low,
        inside_close_count=state.inside_close_count,
        outside_displace_count=state.outside_displace_count,
        attempts_vah=1,
        attempts_val=0,
        poc_history=state.poc_history,
        prev_dev_profile=state.prev_dev_profile,
        last_bar_utc=state.last_bar_utc,
    )

    # 5 inside closes keep state frozen and preserve attempts_vah == 1.
    cur_state = state_with_attempt
    for _ in range(5):
        m1_history.extend(_m5_from_spec(bar_idx, ref.poc, ref.vah, ref.val, ref.poc))
        a_step, cur_state = _step_m5(m1_history, cur_state, cfg)
        bar_idx += 1
        assert a_step.is_frozen is True
        assert cur_state.attempts_vah == 1
        assert cur_state.attempts_val == 0

    # 6th inside close unfreezes and resets attempts_vah to 0.
    m1_history.extend(_m5_from_spec(bar_idx, ref.poc, ref.vah, ref.val, ref.poc))
    a_unfreeze, cur_state = _step_m5(m1_history, cur_state, cfg)
    assert a_unfreeze.is_frozen is False
    assert cur_state.attempts_vah == 0
    assert cur_state.attempts_val == 0

    # Also verify attempts_val=1 is preserved while frozen and reset on displacement unfreeze.
    m1_dn, a_dn0, state_dn, cfg_dn, idx_dn = _build_stable_frozen_episode(
        bar_range=0.0016,
        poke_high_delta=0.0010,
        poke_side="low",
    )
    ref_dn = a_dn0.ref_profile
    cur_dn = BrainState(
        ref_profile=state_dn.ref_profile,
        is_frozen=state_dn.is_frozen,
        excursion_high=state_dn.excursion_high,
        excursion_low=state_dn.excursion_low,
        inside_close_count=state_dn.inside_close_count,
        outside_displace_count=state_dn.outside_displace_count,
        attempts_vah=0,
        attempts_val=1,
        poc_history=state_dn.poc_history,
        prev_dev_profile=state_dn.prev_dev_profile,
        last_bar_utc=state_dn.last_bar_utc,
    )
    for _ in range(11):
        c_dn = round(ref_dn.val - 0.0040, 6)
        m1_dn.extend(_m5_from_spec(idx_dn, c_dn, c_dn + 0.0005, c_dn - 0.0005, c_dn))
        a_step_dn, cur_dn = _step_m5(m1_dn, cur_dn, cfg_dn)
        idx_dn += 1
        assert a_step_dn.is_frozen is True
        assert cur_dn.attempts_val == 1

    c_dn = round(ref_dn.val - 0.0040, 6)
    m1_dn.extend(_m5_from_spec(idx_dn, c_dn, c_dn + 0.0005, c_dn - 0.0005, c_dn))
    a_unfreeze_dn, cur_dn = _step_m5(m1_dn, cur_dn, cfg_dn)
    assert a_unfreeze_dn.is_frozen is False
    assert cur_dn.attempts_vah == 0
    assert cur_dn.attempts_val == 0


def test_duplicate_stale_empty_and_corrupted_state_guards() -> None:
    """Empty/unclosed snapshot, duplicate/stale bar_close_utc, and corrupted frozen state raise ValueError."""
    cfg = _make_config(window_bars=5, atr_period=3)

    # Empty snapshot -> ValueError.
    empty_snap = Snapshot(
        pair="EUR_USD",
        mode="scalp",
        now_utc=T0 + timedelta(minutes=5),
        m1_bars=(),
        spread=DEFAULT_SPREAD,
        tick_size=TICK_SIZE,
        pip_size=PIP_SIZE,
    )
    with pytest.raises(ValueError, match="no closed decision bars"):
        update_state(empty_snap, BrainState.initial(), cfg)

    # Only partial/unclosed M1 bars before 00:05 -> ValueError.
    partial_m1 = tuple(_m1_bar(T0 + timedelta(minutes=k), 1.1000, 1.1005, 1.0995, 1.1002) for k in range(4))
    partial_snap = Snapshot(
        pair="EUR_USD",
        mode="scalp",
        now_utc=T0 + timedelta(minutes=4),
        m1_bars=partial_m1,
        spread=DEFAULT_SPREAD,
        tick_size=TICK_SIZE,
        pip_size=PIP_SIZE,
    )
    with pytest.raises(ValueError, match="no closed decision bars"):
        update_state(partial_snap, BrainState.initial(), cfg)

    # Valid closed bar at 00:05 -> updates last_bar_utc to 00:05.
    m1_five = tuple(_m1_bar(T0 + timedelta(minutes=k), 1.1000, 1.1005, 1.0995, 1.1002) for k in range(5))
    snap_0005 = Snapshot(
        pair="EUR_USD",
        mode="scalp",
        now_utc=T0 + timedelta(minutes=5),
        m1_bars=m1_five,
        spread=DEFAULT_SPREAD,
        tick_size=TICK_SIZE,
        pip_size=PIP_SIZE,
    )
    _, state_0005 = update_state(snap_0005, BrainState.initial(), cfg)
    assert state_0005.last_bar_utc == T0 + timedelta(minutes=5)

    # Duplicate bar_close_utc (== last_bar_utc) -> ValueError.
    with pytest.raises(ValueError, match="duplicate or stale"):
        update_state(snap_0005, state_0005, cfg)

    # Stale bar_close_utc (< last_bar_utc) -> ValueError.
    future_state = BrainState(last_bar_utc=T0 + timedelta(minutes=10))
    with pytest.raises(ValueError, match="duplicate or stale"):
        update_state(snap_0005, future_state, cfg)

    # Corrupted frozen state (is_frozen=True with ref_profile=None) -> ValueError.
    m1_ten = tuple(_m1_bar(T0 + timedelta(minutes=k), 1.1000, 1.1005, 1.0995, 1.1002) for k in range(30))
    snap_0030 = Snapshot(
        pair="EUR_USD",
        mode="scalp",
        now_utc=T0 + timedelta(minutes=30),
        m1_bars=m1_ten,
        spread=DEFAULT_SPREAD,
        tick_size=TICK_SIZE,
        pip_size=PIP_SIZE,
    )
    corrupted = BrainState(is_frozen=True, ref_profile=None)
    with pytest.raises(ValueError):
        update_state(snap_0030, corrupted, cfg)


def test_swing_mode_uses_swing_config_and_stats() -> None:
    """Swing mode uses swing decision/accept timeframes and computes median range & mean volume."""
    cfg = _make_config()
    cfg["swing"] = {
        "decision_tf_min": 15,
        "window_bars": 4,
        "accept_tf_min": 240,
    }
    # 16 M1 bars? Actually 4 * 15 = 60 min -> 60 M1 bars covering [00:00, 01:00) and extending to 04:00?
    # Build 240 M1 bars covering [00:00, 04:00) so 1 closed H4 accept bar is produced too.
    m1_bars: list[Bar] = []
    for i in range(16):  # 16 M15 bars = 4 hours
        t_start = T0 + timedelta(minutes=15 * i)
        # Alternate ranges inside last 4 M15 bars: 0.0010, 0.0020, 0.0030, 0.0040 -> median = 0.0025.
        r = 0.0010 * ((i % 4) + 1)
        vol = 10 * ((i % 4) + 1)
        for m in range(15):
            mt = t_start + timedelta(minutes=m)
            hi = 1.1000 + r if m == 0 else 1.1000
            m1_bars.append(_m1_bar(mt, 1.1000, hi, 1.1000, 1.1000, volume=vol))

    snap = Snapshot(
        pair="EUR_USD",
        mode="swing",
        now_utc=T0 + timedelta(hours=4),
        m1_bars=tuple(m1_bars),
        spread=DEFAULT_SPREAD,
        tick_size=TICK_SIZE,
        pip_size=PIP_SIZE,
    )
    auction, _ = update_state(snap, BrainState.initial(), cfg)
    assert auction.mode == "swing"
    assert len(auction.decision_bars) == 4
    assert len(auction.accept_bars) == 1
    assert auction.accept_bars[0].close_time_utc - auction.accept_bars[0].open_time_utc == timedelta(hours=4)
    assert auction.median_bar_range == pytest.approx(0.0025)
    # Volumes of the 4 M15 bars: 15*10=150, 15*20=300, 15*30=450, 15*40=600 -> mean = 375.0
    assert auction.mean_bar_volume == pytest.approx(375.0)
