"""Offline unit and integration tests for ``execution/oanda_client.py``."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import dotenv
import pytest
import requests

from core import brain
from core.types import BrainState, Reject, Snapshot
from execution import oanda_download
from execution.oanda_client import (
    DEFAULT_MAX_STALE_SECONDS,
    DEFAULT_REQUEST_TIMEOUT,
    DEFAULT_SETTLE_SECONDS,
    OandaLiveFeed,
    compute_required_m1_bars,
    is_fx_market_closed_utc,
    load_strategy_config,
    next_decision_close_utc,
    parse_oanda_candles_multi_day,
    seconds_until_next_close,
)
from execution.oanda_download import (
    M1BidAskBar,
    OandaApiError,
    OandaConfig,
    daily_file_path,
    write_daily_file,
)

DUMMY_SECRET = "dummy-oanda-live-feed-secret-998877"
DUMMY_ACCOUNT_ID = "101-004-9999999-001"


class FakeResponse:
    """Minimal HTTP response stub mirroring ``requests.Response``."""

    def __init__(
        self,
        status_code: int,
        json_data: Any = None,
        headers: dict[str, str] | None = None,
        text: str = "",
    ) -> None:
        self.status_code = status_code
        self._json_data = json_data
        self.headers = headers or {}
        self.text = text

    def json(self) -> Any:
        if isinstance(self._json_data, Exception):
            raise self._json_data
        return self._json_data


class FakeSession:
    """Offline ``requests.Session`` stub recording requests and replaying outcomes."""

    def __init__(self, outcomes: list[FakeResponse | Exception]) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    def get(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: Any = None,
        allow_redirects: bool | None = None,
        **kwargs: Any,
    ) -> FakeResponse:
        self.calls.append(
            {
                "url": url,
                "params": dict(params or {}),
                "headers": dict(headers or {}),
                "timeout": timeout,
                "allow_redirects": allow_redirects,
                "kwargs": dict(kwargs),
            }
        )
        if not self._outcomes:
            raise AssertionError("Unexpected extra HTTP request made in FakeSession")
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def close(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _isolate_env_and_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure tests never read the workspace ``.env`` file or real secrets."""
    monkeypatch.delenv("OANDA_API_KEY", raising=False)
    monkeypatch.delenv("OANDA_ENV", raising=False)
    monkeypatch.delenv("OANDA_ACCOUNT_ID", raising=False)
    monkeypatch.setattr(oanda_download, "load_dotenv", lambda *args, **kwargs: False)


def _make_config() -> OandaConfig:
    return OandaConfig(
        api_key=DUMMY_SECRET,
        env="practice",
        base_url="https://api-fxpractice.oanda.com",
    )


def _small_strategy_config(
    *,
    scalp_enabled: bool = True,
    swing_enabled: bool = True,
    scalp_window: int = 10,
    swing_window: int = 20,
) -> dict[str, Any]:
    return {
        "pairs": ["EUR_USD"],
        "guards": {
            "weekend_no_new_utc": "19:30",
            "weekend_flat_utc": "20:45",
            "max_basis_pips": 1.0,
        },
        "profile": {
            "atr_period": 14,
            "bin_atr_div": 8,
            "value_area_pct": 0.70,
            "tpo_bracket_min": 30,
            "unfreeze_closes": 6,
            "unfreeze_outside_closes": 12,
            "unfreeze_outside_atr": 1.0,
            "poc_migration_bars": 12,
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
    }


def _oanda_candle(
    open_dt: datetime,
    *,
    bid_close: float = 1.10020,
    spread: float = 0.00010,
    volume: int = 25,
    complete: bool = True,
) -> dict[str, Any]:
    bid_o = round(bid_close - 0.00010, 5)
    bid_h = round(bid_close + 0.00030, 5)
    bid_l = round(bid_close - 0.00030, 5)
    bid_c = round(bid_close, 5)
    ask_o = round(bid_o + spread, 5)
    ask_h = round(bid_h + spread, 5)
    ask_l = round(bid_l + spread, 5)
    ask_c = round(bid_c + spread, 5)
    return {
        "complete": complete,
        "volume": volume,
        "time": open_dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000000000Z"),
        "bid": {
            "o": f"{bid_o:.5f}",
            "h": f"{bid_h:.5f}",
            "l": f"{bid_l:.5f}",
            "c": f"{bid_c:.5f}",
        },
        "ask": {
            "o": f"{ask_o:.5f}",
            "h": f"{ask_h:.5f}",
            "l": f"{ask_l:.5f}",
            "c": f"{ask_c:.5f}",
        },
    }


def _make_candle_series(
    start_open: datetime,
    count: int,
    *,
    base_price: float = 1.10000,
    spread: float = 0.00010,
) -> list[dict[str, Any]]:
    candles: list[dict[str, Any]] = []
    for idx in range(count):
        dt = start_open + timedelta(minutes=idx)
        drift = ((idx % 40) - 20) * 0.00002
        candles.append(
            _oanda_candle(
                dt,
                bid_close=base_price + drift,
                spread=spread,
                volume=20 + (idx % 15),
                complete=True,
            )
        )
    return candles


def _make_ba_bar(
    open_dt: datetime,
    *,
    bid_close: float = 1.10020,
    spread: float = 0.00010,
    volume: int = 25,
) -> M1BidAskBar:
    bid_o = round(bid_close - 0.00010, 5)
    bid_h = round(bid_close + 0.00030, 5)
    bid_l = round(bid_close - 0.00030, 5)
    bid_c = round(bid_close, 5)
    return M1BidAskBar(
        open_time_utc=open_dt,
        close_time_utc=open_dt + timedelta(minutes=1),
        bid_o=bid_o,
        bid_h=bid_h,
        bid_l=bid_l,
        bid_c=bid_c,
        ask_o=round(bid_o + spread, 5),
        ask_h=round(bid_h + spread, 5),
        ask_l=round(bid_l + spread, 5),
        ask_c=round(bid_c + spread, 5),
        volume=volume,
    )


def _assert_no_from_to_count_combo(calls: list[dict[str, Any]]) -> None:
    for call in calls:
        params = call["params"]
        assert not ("from" in params and "to" in params and "count" in params), (
            f"OANDA forbids combining from, to, and count: {params!r}"
        )


def test_required_m1_lookback_computation_from_repo_config() -> None:
    """Required M1 history computes >= 8000 bars for repo Swing 500xM15 config."""
    strategy_cfg = load_strategy_config(Path("config.yaml"))
    required = compute_required_m1_bars(strategy_cfg)
    assert required >= 8000

    scalp_only = _small_strategy_config(
        scalp_enabled=True,
        swing_enabled=False,
        scalp_window=100,
    )
    assert compute_required_m1_bars(scalp_only) >= (100 + 12) * 5

    both_disabled = _small_strategy_config(scalp_enabled=False, swing_enabled=False)
    with pytest.raises(ValueError, match="enabled"):
        compute_required_m1_bars(both_disabled)


def test_parse_oanda_candles_multi_day_spans_utc_midnight_and_dedups() -> None:
    """Multi-day parser delegates to parse_oanda_candles across UTC boundaries."""
    t1 = datetime(2026, 12, 14, 23, 59, tzinfo=UTC)
    t2 = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)
    t3 = datetime(2026, 12, 15, 0, 1, tzinfo=UTC)
    payload = {
        "candles": [
            _oanda_candle(t3, volume=30),
            _oanda_candle(t1, volume=10),
            _oanda_candle(t2, volume=20, complete=False),
            _oanda_candle(t1, volume=99),
        ]
    }
    bars = parse_oanda_candles_multi_day(payload)
    assert [b.open_time_utc for b in bars] == [t1, t3]
    assert [b.volume for b in bars] == [10, 30]


def test_multichunk_bootstrap_stitches_over_5000_bars_with_zero_dups_or_lookahead() -> None:
    """Bootstrap walks backwards in 5000-candle chunks without combining from+to+count."""
    now_utc = datetime(2026, 12, 15, 12, 0, 5, tzinfo=UTC)
    chunk1_start = datetime(2026, 12, 12, 0, 41, tzinfo=UTC)
    # 5000 candles ending at 12:00 (so 12:00 is incomplete/future -> 4999 valid closed bars)
    chunk1_candles = _make_candle_series(chunk1_start, 4999) + [
        _oanda_candle(datetime(2026, 12, 15, 12, 0, tzinfo=UTC), complete=False),
        _oanda_candle(datetime(2026, 12, 15, 12, 1, tzinfo=UTC), complete=True),
    ]
    # Older chunk overlaps boundary at chunk1_start and ends 3500 earlier
    chunk2_start = chunk1_start - timedelta(minutes=3500)
    chunk2_candles = _make_candle_series(chunk2_start, 3501)

    session = FakeSession(
        [
            FakeResponse(200, json_data={"candles": chunk1_candles}),
            FakeResponse(200, json_data={"candles": chunk2_candles}),
        ]
    )
    strategy_cfg = load_strategy_config(Path("config.yaml"))
    feed = OandaLiveFeed(
        _make_config(),
        strategy_config=strategy_cfg,
        session=session,
        clock_fn=lambda: now_utc,
        sleep_fn=lambda _: None,
    )

    bars = feed.bootstrap("EUR_USD", now_utc=now_utc)

    assert len(session.calls) == 2
    _assert_no_from_to_count_combo(session.calls)
    assert session.calls[0]["params"]["granularity"] == "M1"
    assert session.calls[0]["params"]["price"] == "BA"
    assert session.calls[0]["params"]["count"] == "5000"
    assert "to" in session.calls[0]["params"]
    assert "from" not in session.calls[0]["params"]
    assert session.calls[1]["params"]["to"] == "2026-12-12T00:41:00Z"
    assert session.calls[1]["params"]["count"] == "5000"

    assert len(bars) >= feed.required_bars
    assert len(bars) == 8499
    assert bars[-1].close_time_utc == datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    for prev_bar, cur_bar in zip(bars, bars[1:]):
        assert prev_bar.open_time_utc < cur_bar.open_time_utc


def test_bootstrap_seeds_from_local_csv_gz_and_tops_up_gap(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Bootstrap seeds from recent local daily files, skips corrupt ones, and tops up."""
    now_utc = datetime(2026, 12, 15, 10, 5, 2, tzinfo=UTC)
    day1 = date(2026, 12, 14)
    day2 = date(2026, 12, 15)

    # Corrupt earlier file must be skipped with warning, valid recent file kept
    corrupt_path = daily_file_path(tmp_path, "EUR_USD", date(2026, 12, 13))
    corrupt_path.parent.mkdir(parents=True, exist_ok=True)
    corrupt_path.write_bytes(b"corrupt-gz")

    seed_bars = tuple(
        _make_ba_bar(datetime(2026, 12, 15, 9, 0, tzinfo=UTC) + timedelta(minutes=i))
        for i in range(60)
    )
    write_daily_file(daily_file_path(tmp_path, "EUR_USD", day2), seed_bars)
    # Also seed previous day with 10 bars
    prev_bars = tuple(
        _make_ba_bar(datetime(2026, 12, 14, 23, 50, tzinfo=UTC) + timedelta(minutes=i))
        for i in range(10)
    )
    write_daily_file(daily_file_path(tmp_path, "EUR_USD", day1), prev_bars)

    # Gap between 09:59 (last seeded) and 10:05 is 5 closed bars (10:00..10:04)
    topup_candles = _make_candle_series(datetime(2026, 12, 15, 10, 0, tzinfo=UTC), 5)
    # Plus one older chunk because required_bars=80 > 75 seeded+topped-up bars
    older_start = datetime(2026, 12, 14, 23, 30, tzinfo=UTC)
    older_candles = _make_candle_series(older_start, 20)

    session = FakeSession(
        [
            FakeResponse(200, json_data={"candles": topup_candles}),
            FakeResponse(200, json_data={"candles": older_candles}),
        ]
    )
    feed = OandaLiveFeed(
        _make_config(),
        required_bars=80,
        max_bars=120,
        data_dir=tmp_path,
        session=session,
        clock_fn=lambda: now_utc,
        sleep_fn=lambda _: None,
    )

    with caplog.at_level(logging.WARNING):
        bars = feed.bootstrap("EUR_USD", now_utc=now_utc)

    assert len(session.calls) == 2
    _assert_no_from_to_count_combo(session.calls)
    assert session.calls[0]["params"]["from"] == "2026-12-15T09:59:00Z"
    assert session.calls[0]["params"]["count"] == "5000"
    assert session.calls[0]["params"]["includeFirst"] == "false"
    assert session.calls[1]["params"]["to"] == "2026-12-14T23:50:00Z"
    assert str(corrupt_path) in caplog.text

    assert len(bars) == 95
    assert bars[0].open_time_utc == older_start
    assert bars[-1].open_time_utc == datetime(2026, 12, 15, 10, 4, tzinfo=UTC)


def test_incremental_poll_appends_closed_dedups_blocks_lookahead_and_trims_buffer() -> None:
    """Poll fetches forward from last_open, rejects unclosed/future/dups, and trims buffer."""
    t0 = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
    boot_candles = _make_candle_series(t0, 4)  # 10:00..10:03 (closes up to 10:04)
    poll1_now = datetime(2026, 12, 15, 10, 6, 2, tzinfo=UTC)
    poll1_candles = [
        _oanda_candle(t0 + timedelta(minutes=3)),  # duplicate of last buffered bar
        _oanda_candle(t0 + timedelta(minutes=4)),  # closed 10:05
        _oanda_candle(t0 + timedelta(minutes=5)),  # closed 10:06
        _oanda_candle(t0 + timedelta(minutes=6), complete=True),  # close 10:07 > now -> lookahead!
        _oanda_candle(t0 + timedelta(minutes=6), complete=False),
    ]
    poll2_now = datetime(2026, 12, 15, 10, 7, 2, tzinfo=UTC)
    poll2_candles = [
        _oanda_candle(t0 + timedelta(minutes=6), volume=77),  # now closed 10:07 <= 10:07:02
    ]

    session = FakeSession(
        [
            FakeResponse(200, json_data={"candles": boot_candles}),
            FakeResponse(200, json_data={"candles": poll1_candles}),
            FakeResponse(200, json_data={"candles": poll2_candles}),
        ]
    )
    feed = OandaLiveFeed(
        _make_config(),
        required_bars=4,
        max_bars=5,
        session=session,
        clock_fn=lambda: datetime(2026, 12, 15, 10, 4, 2, tzinfo=UTC),
        sleep_fn=lambda _: None,
    )

    with pytest.raises(RuntimeError, match="bootstrap"):
        feed.poll("EUR_USD", now_utc=poll1_now)

    booted = feed.bootstrap("EUR_USD", now_utc=datetime(2026, 12, 15, 10, 4, 2, tzinfo=UTC))
    assert len(booted) == 4

    added1 = feed.poll("EUR_USD", now_utc=poll1_now)
    assert [b.open_time_utc for b in added1] == [
        t0 + timedelta(minutes=4),
        t0 + timedelta(minutes=5),
    ]
    assert session.calls[1]["params"] == {
        "granularity": "M1",
        "price": "BA",
        "from": "2026-12-15T10:03:00Z",
        "count": "5000",
        "includeFirst": "false",
    }
    _assert_no_from_to_count_combo(session.calls)

    # Buffer trimmed to max_bars=5: retains 10:01..10:05
    buf1 = feed.get_bars("EUR_USD")
    assert len(buf1) == 5
    assert buf1[0].open_time_utc == t0 + timedelta(minutes=1)
    assert buf1[-1].open_time_utc == t0 + timedelta(minutes=5)

    added2 = feed.poll("EUR_USD", now_utc=poll2_now)
    assert [b.open_time_utc for b in added2] == [t0 + timedelta(minutes=6)]
    buf2 = feed.get_bars("EUR_USD")
    assert len(buf2) == 5
    assert buf2[0].open_time_utc == t0 + timedelta(minutes=2)
    assert buf2[-1].volume == 77


def test_build_snapshot_integrates_with_core_brain_evaluate() -> None:
    """build_snapshot slices up to now_utc and produces a Snapshot accepted by core.brain."""
    strategy_cfg = _small_strategy_config(scalp_window=10, swing_window=20)
    # Provide 48 M15 bars = 720 M1 bars (12h) so required_bars (675), 2xH4, and 12 POC bars all mature
    start_open = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)
    now_utc = start_open + timedelta(minutes=720, seconds=2)
    candles = _make_candle_series(start_open, 720, spread=0.00012)

    session = FakeSession([FakeResponse(200, json_data={"candles": candles})])
    feed = OandaLiveFeed(
        _make_config(),
        strategy_config=strategy_cfg,
        session=session,
        clock_fn=lambda: now_utc,
        sleep_fn=lambda _: None,
    )
    feed.bootstrap("EUR_USD", now_utc=now_utc)

    # Slice earlier in time to verify zero lookahead inside build_snapshot
    early_now = start_open + timedelta(minutes=300)
    early_snap = feed.build_snapshot("EUR_USD", "scalp", early_now, 0.00001, 0.0001)
    assert isinstance(early_snap, Snapshot)
    assert early_snap.m1_bars[-1].close_time_utc == early_now
    assert early_snap.spread == pytest.approx(0.00012)

    # Full maturation run through core.brain.evaluate for swing
    state = BrainState.initial()
    for step in range(20, 48):
        step_now = start_open + timedelta(minutes=step * 15)
        snap = feed.build_snapshot("EUR_USD", "swing", step_now, 0.00001, 0.0001)
        decision, state = brain.evaluate(snap, state, strategy_cfg)

    assert state.last_bar_utc == start_open + timedelta(minutes=47 * 15)
    assert len(state.poc_history) == 12
    # At step 47 with 12+ prior POCs, brain no longer rejects for NOT_MATURE
    if isinstance(decision, Reject):
        assert decision.reason != "NOT_MATURE"


def test_bootstrap_terminates_cleanly_when_history_ends_before_required(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Bootstrap logs warning and stops cleanly when OANDA returns empty earlier chunk."""
    start_open = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
    now_utc = start_open + timedelta(minutes=10, seconds=2)
    session = FakeSession(
        [
            FakeResponse(200, json_data={"candles": _make_candle_series(start_open, 10)}),
            FakeResponse(200, json_data={"candles": []}),
        ]
    )
    feed = OandaLiveFeed(
        _make_config(),
        required_bars=50,
        session=session,
        clock_fn=lambda: now_utc,
        sleep_fn=lambda _: None,
    )
    with caplog.at_level(logging.WARNING):
        bars = feed.bootstrap("EUR_USD", now_utc=now_utc)
    assert len(bars) == 10
    assert len(session.calls) == 2
    assert "10" in caplog.text


def test_build_snapshot_uses_live_pricing_when_account_configured_and_falls_back() -> None:
    """When OANDA_ACCOUNT_ID is set, build_snapshot queries pricing and falls back on error."""
    t0 = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
    now_utc = datetime(2026, 12, 15, 10, 5, 2, tzinfo=UTC)
    candles = _make_candle_series(t0, 5, spread=0.00012)

    pricing_ok = {
        "prices": [
            {
                "instrument": "EUR_USD",
                "bids": [{"price": "1.10100"}],
                "asks": [{"price": "1.10118"}],
            }
        ]
    }
    session = FakeSession(
        [
            FakeResponse(200, json_data={"candles": candles}),
            FakeResponse(200, json_data=pricing_ok),
            FakeResponse(503, text="pricing down"),
            FakeResponse(503, text="pricing still down"),
        ]
    )
    feed = OandaLiveFeed(
        _make_config(),
        account_id=DUMMY_ACCOUNT_ID,
        required_bars=5,
        max_bars=10,
        max_retries=1,
        backoff_base=0.0,
        session=session,
        clock_fn=lambda: now_utc,
        sleep_fn=lambda _: None,
    )
    feed.bootstrap("EUR_USD", now_utc=now_utc)

    snap_live = feed.build_snapshot("EUR_USD", "scalp", now_utc, 0.00001, 0.0001)
    assert snap_live.spread == pytest.approx(0.00018)
    assert (
        session.calls[1]["url"]
        == f"https://api-fxpractice.oanda.com/v3/accounts/{DUMMY_ACCOUNT_ID}/pricing"
    )
    assert session.calls[1]["params"] == {"instruments": "EUR_USD"}

    # Pricing error falls back cleanly to latest closed M1 spread (0.00012)
    snap_fallback = feed.build_snapshot("EUR_USD", "scalp", now_utc, 0.00001, 0.0001)
    assert snap_fallback.spread == pytest.approx(0.00012)


@pytest.mark.parametrize("bad_account", ["../bad", "101?x=1", "101/001", "   "])
def test_invalid_account_id_rejected(bad_account: str) -> None:
    """Malformed OANDA account IDs are rejected to block path/URL injection."""
    with pytest.raises(ValueError, match="account_id"):
        OandaLiveFeed(
            _make_config(),
            account_id=bad_account,
            required_bars=5,
            session=FakeSession([]),
        )


def test_freshness_and_fx_weekend_closure_guard() -> None:
    """Active-market staleness triggers past max_age_seconds; Fri 21:00..Sun 22:00 does not."""
    # Market closed check boundaries
    assert is_fx_market_closed_utc(datetime(2026, 12, 11, 20, 59, tzinfo=UTC)) is False
    assert is_fx_market_closed_utc(datetime(2026, 12, 11, 21, 0, tzinfo=UTC)) is True
    assert is_fx_market_closed_utc(datetime(2026, 12, 12, 12, 0, tzinfo=UTC)) is True
    assert is_fx_market_closed_utc(datetime(2026, 12, 13, 21, 59, tzinfo=UTC)) is True
    assert is_fx_market_closed_utc(datetime(2026, 12, 13, 22, 0, tzinfo=UTC)) is False

    # Feed bootstrapped before Friday 21:00 UTC close
    fri_open = datetime(2026, 12, 11, 20, 55, tzinfo=UTC)
    fri_candles = _make_candle_series(fri_open, 5)  # last closes 21:00 UTC
    session = FakeSession([FakeResponse(200, json_data={"candles": fri_candles})])
    feed = OandaLiveFeed(
        _make_config(),
        required_bars=5,
        session=session,
        clock_fn=lambda: datetime(2026, 12, 11, 21, 0, tzinfo=UTC),
        sleep_fn=lambda _: None,
    )

    assert feed.latest_bar_close_utc("EUR_USD") is None
    assert feed.is_stale("EUR_USD", datetime(2026, 12, 11, 21, 0, tzinfo=UTC)) is True

    feed.bootstrap("EUR_USD", now_utc=datetime(2026, 12, 11, 21, 0, tzinfo=UTC))
    assert feed.latest_bar_close_utc("EUR_USD") == datetime(
        2026, 12, 11, 21, 0, tzinfo=UTC
    )

    # Saturday / Sunday closure -> never stale
    assert (
        feed.is_stale(
            "EUR_USD",
            datetime(2026, 12, 12, 15, 0, tzinfo=UTC),
            max_age_seconds=DEFAULT_MAX_STALE_SECONDS,
        )
        is False
    )
    assert (
        feed.is_stale(
            "EUR_USD",
            datetime(2026, 12, 13, 21, 59, tzinfo=UTC),
            max_age_seconds=120.0,
        )
        is False
    )

    # Sunday 22:01 UTC (only 60s of active market since Sun open) -> not stale yet
    assert (
        feed.is_stale(
            "EUR_USD",
            datetime(2026, 12, 13, 22, 1, tzinfo=UTC),
            max_age_seconds=120.0,
        )
        is False
    )
    # Sunday 22:05 UTC (300s of active market without Sunday candles) -> stale!
    assert (
        feed.is_stale(
            "EUR_USD",
            datetime(2026, 12, 13, 22, 5, tzinfo=UTC),
            max_age_seconds=120.0,
        )
        is True
    )
    # Monday active weekday -> stale!
    assert (
        feed.is_stale(
            "EUR_USD",
            datetime(2026, 12, 14, 8, 0, tzinfo=UTC),
            max_age_seconds=120.0,
        )
        is True
    )


def test_utc_bar_close_alignment_and_settle_buffer() -> None:
    """next_decision_close_utc and seconds_until_next_close align on UTC boundaries."""
    t_mid = datetime(2026, 12, 15, 10, 2, 30, tzinfo=UTC)
    assert next_decision_close_utc(t_mid, 5) == datetime(2026, 12, 15, 10, 5, 0, tzinfo=UTC)
    assert seconds_until_next_close(t_mid, 5) == pytest.approx(150.0 + DEFAULT_SETTLE_SECONDS)

    t_m15 = datetime(2026, 12, 15, 10, 14, 59, 500000, tzinfo=UTC)
    assert next_decision_close_utc(t_m15, 15) == datetime(2026, 12, 15, 10, 15, 0, tzinfo=UTC)
    assert seconds_until_next_close(t_m15, 15, settle_seconds=3.5) == pytest.approx(4.0)

    # Exact boundary jumps to the next decision bar close
    t_exact = datetime(2026, 12, 15, 10, 15, 0, tzinfo=UTC)
    assert next_decision_close_utc(t_exact, 15) == datetime(2026, 12, 15, 10, 30, 0, tzinfo=UTC)
    assert seconds_until_next_close(t_exact, 15, settle_seconds=2.0) == pytest.approx(902.0)

    # Midnight rollover
    t_late = datetime(2026, 12, 15, 23, 57, 30, tzinfo=UTC)
    assert next_decision_close_utc(t_late, 5) == datetime(2026, 12, 16, 0, 0, 0, tzinfo=UTC)

    with pytest.raises(ValueError):
        next_decision_close_utc(t_mid, 7)
    with pytest.raises(ValueError):
        next_decision_close_utc(datetime(2026, 12, 15, 10, 0), 5)


def test_persistent_session_retry_429_503_and_allow_redirects_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Feed reuses one persistent Session, honors Retry-After / 503 backoff, and sets allow_redirects=False."""
    now_utc = datetime(2026, 12, 15, 10, 5, 2, tzinfo=UTC)
    t0 = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)

    real_session = requests.Session()
    captured_calls: list[dict[str, Any]] = []
    outcomes: list[FakeResponse | Exception] = [
        FakeResponse(429, headers={"Retry-After": "3.0"}),
        FakeResponse(503, text="service unavailable"),
        FakeResponse(200, json_data={"candles": _make_candle_series(t0, 4)}),
        FakeResponse(
            200,
            json_data={"candles": [_oanda_candle(t0 + timedelta(minutes=4))]},
        ),
    ]

    def fake_session_get(url: str, **kwargs: Any) -> FakeResponse:
        captured_calls.append({"url": url, "kwargs": dict(kwargs)})
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(real_session, "get", fake_session_get)
    sleeps: list[float] = []

    feed = OandaLiveFeed(
        _make_config(),
        required_bars=4,
        session=real_session,
        max_retries=4,
        backoff_base=1.0,
        clock_fn=lambda: now_utc,
        sleep_fn=sleeps.append,
    )

    feed.bootstrap("EUR_USD", now_utc=datetime(2026, 12, 15, 10, 4, 2, tzinfo=UTC))
    added = feed.poll("EUR_USD", now_utc=now_utc)
    assert len(added) == 1
    assert len(captured_calls) == 4
    assert sleeps == [3.0, 2.0]  # attempt 0: Retry-After 3.0; attempt 1: 1.0 * 2**1 = 2.0
    for call in captured_calls:
        assert call["kwargs"]["allow_redirects"] is False
        assert call["kwargs"]["timeout"] == DEFAULT_REQUEST_TIMEOUT
        assert call["kwargs"]["headers"]["Authorization"] == f"Bearer {DUMMY_SECRET}"

    real_session.close()


@pytest.mark.parametrize("status_code", [400, 401, 403, 404])
def test_fail_fast_client_errors_never_retry_or_leak_secret(status_code: int) -> None:
    """HTTP 400/401/403/404 fail fast with sanitized errors and never leak OANDA_API_KEY."""
    now_utc = datetime(2026, 12, 15, 10, 5, 2, tzinfo=UTC)
    session = FakeSession(
        [
            FakeResponse(
                status_code,
                text=f"Authorization: Bearer {DUMMY_SECRET}",
            )
        ]
    )
    sleeps: list[float] = []
    feed = OandaLiveFeed(
        _make_config(),
        required_bars=5,
        session=session,
        clock_fn=lambda: now_utc,
        sleep_fn=sleeps.append,
    )

    with pytest.raises(OandaApiError) as exc_info:
        feed.bootstrap("EUR_USD", now_utc=now_utc)

    assert len(session.calls) == 1
    assert sleeps == []
    msg = str(exc_info.value)
    assert str(status_code) in msg
    assert "EUR_USD" in msg
    assert DUMMY_SECRET not in msg
    assert "Bearer" not in msg
    assert "Authorization" not in msg
    assert DUMMY_SECRET not in repr(feed)


def test_from_env_loads_temp_dotenv_and_closes_owned_session_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """from_env parses credentials and strategy config and closes only owned sessions."""
    monkeypatch.setattr(oanda_download, "load_dotenv", dotenv.load_dotenv)
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"OANDA_API_KEY={DUMMY_SECRET}\nOANDA_ENV=practice\nOANDA_ACCOUNT_ID={DUMMY_ACCOUNT_ID}\n",
        encoding="utf-8",
    )
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "profile:\n  poc_migration_bars: 12\n"
        "scalp:\n  enabled: true\n  decision_tf_min: 5\n  window_bars: 10\n  accept_tf_min: 15\n  accept_closes: 2\n"
        "swing:\n  enabled: true\n  decision_tf_min: 15\n  window_bars: 20\n  accept_tf_min: 240\n  accept_closes: 2\n",
        encoding="utf-8",
    )

    owned_stub = FakeSession([])
    monkeypatch.setattr("execution.oanda_client.requests.Session", lambda: owned_stub)
    with OandaLiveFeed.from_env(config_path=cfg_file, dotenv_path=env_file) as feed:
        assert feed.env == "practice"
        assert feed.has_account_id is True
        assert feed.required_bars >= 300
        assert DUMMY_SECRET not in repr(feed)
        assert DUMMY_ACCOUNT_ID not in repr(feed)
    assert owned_stub.closed is True

    caller_stub = FakeSession([])
    with OandaLiveFeed(
        _make_config(),
        required_bars=5,
        session=caller_stub,
    ):
        pass
    assert caller_stub.closed is False


def test_retry_after_http_date_and_request_exception_exhaustion() -> None:
    """Retry-After HTTP-date uses injectable clock_fn and RequestException exhaustion sanitizes errors."""
    now_utc = datetime(2026, 12, 15, 10, 5, 0, tzinfo=UTC)
    t0 = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
    sleeps: list[float] = []
    session = FakeSession(
        [
            FakeResponse(429, headers={"Retry-After": "Tue, 15 Dec 2026 10:05:07 GMT"}),
            FakeResponse(200, json_data={"candles": _make_candle_series(t0, 4)}),
        ]
    )
    feed = OandaLiveFeed(
        _make_config(),
        required_bars=4,
        session=session,
        clock_fn=lambda: now_utc,
        sleep_fn=sleeps.append,
    )
    bars = feed.bootstrap("EUR_USD", now_utc=now_utc)
    assert len(bars) == 4
    assert sleeps == [7.0]

    err_sleeps: list[float] = []
    err_session = FakeSession(
        [requests.ConnectionError(f"Bearer {DUMMY_SECRET}") for _ in range(3)]
    )
    err_feed = OandaLiveFeed(
        _make_config(),
        required_bars=4,
        max_retries=2,
        backoff_base=0.5,
        session=err_session,
        clock_fn=lambda: now_utc,
        sleep_fn=err_sleeps.append,
    )
    with pytest.raises(OandaApiError) as exc_info:
        err_feed.bootstrap("EUR_USD", now_utc=now_utc)
    assert err_sleeps == [0.5, 1.0]
    assert DUMMY_SECRET not in str(exc_info.value)
    assert "Bearer" not in str(exc_info.value)


def test_redirect_fails_fast_and_config_guards() -> None:
    """302 redirects fail fast and invalid feed parameters raise ValueError."""
    now_utc = datetime(2026, 12, 15, 10, 5, 0, tzinfo=UTC)
    session = FakeSession([FakeResponse(302)])
    feed = OandaLiveFeed(
        _make_config(),
        required_bars=4,
        session=session,
        clock_fn=lambda: now_utc,
        sleep_fn=lambda _: None,
    )
    with pytest.raises(OandaApiError, match="302"):
        feed.bootstrap("EUR_USD", now_utc=now_utc)
    assert len(session.calls) == 1

    with pytest.raises(ValueError, match="max_bars"):
        OandaLiveFeed(_make_config(), required_bars=10, max_bars=5, session=FakeSession([]))

    with pytest.raises(ValueError, match="max_age_seconds"):
        feed.is_stale("EUR_USD", now_utc, max_age_seconds=-1.0)
    with pytest.raises(ValueError, match="settle_seconds"):
        seconds_until_next_close(now_utc, 5, settle_seconds=-0.5)


def test_bootstrap_forward_topup_paginates_over_5000_bars_with_count_5000(
    tmp_path: Path,
) -> None:
    """Bootstrap forward top-up passes count=5000 and paginates across >5000 bars until now_utc."""
    seed_start = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)
    seed_bars = tuple(
        _make_ba_bar(seed_start + timedelta(minutes=i)) for i in range(60)
    )  # 00:00..00:59 (last close 01:00)
    write_daily_file(daily_file_path(tmp_path, "EUR_USD", date(2026, 12, 10)), seed_bars)

    # Gap of 6200 minutes after 00:59 -> ends at 2026-12-14T08:19 open (close 08:20)
    page1_start = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)
    page1_candles = _make_candle_series(page1_start, 5000)
    page2_start = page1_start + timedelta(minutes=5000)
    page2_candles = _make_candle_series(page2_start, 1200)
    now_utc = page2_start + timedelta(minutes=1200, seconds=2)

    session = FakeSession(
        [
            FakeResponse(200, json_data={"candles": page1_candles}),
            FakeResponse(200, json_data={"candles": page2_candles}),
        ]
    )
    feed = OandaLiveFeed(
        _make_config(),
        required_bars=500,
        max_bars=3000,
        data_dir=tmp_path,
        session=session,
        clock_fn=lambda: now_utc,
        sleep_fn=lambda _: None,
    )

    bars = feed.bootstrap("EUR_USD", now_utc=now_utc)

    assert len(session.calls) == 2
    _assert_no_from_to_count_combo(session.calls)
    for call in session.calls:
        assert call["params"]["count"] == "5000"
        assert call["params"]["includeFirst"] == "false"
        assert "from" in call["params"]
        assert "to" not in call["params"]
    assert session.calls[0]["params"]["from"] == "2026-12-10T00:59:00Z"
    expected_page2_from = (page1_start + timedelta(minutes=4999)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert session.calls[1]["params"]["from"] == expected_page2_from

    assert len(bars) == 3000  # trimmed to max_bars
    assert bars[-1].close_time_utc == page2_start + timedelta(minutes=1200)
    for prev_bar, cur_bar in zip(bars, bars[1:]):
        assert prev_bar.open_time_utc < cur_bar.open_time_utc


def test_poll_paginates_forward_over_5000_bars_after_downtime_until_now_utc() -> None:
    """Poll loops forward with count=5000 across >5000 bars after downtime and trims buffer."""
    t_boot = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)
    boot_candles = _make_candle_series(t_boot, 10)  # 00:00..00:09 (close 00:10)

    # Simulate 6500 minutes of downtime across 2 forward pages (5000 + 1500) + 1 future candle
    p1_start = t_boot + timedelta(minutes=10)
    p1_candles = _make_candle_series(p1_start, 5000)
    p2_start = p1_start + timedelta(minutes=5000)
    p2_candles = _make_candle_series(p2_start, 1500) + [
        _oanda_candle(p2_start + timedelta(minutes=1500), complete=True),  # lookahead > now
        _oanda_candle(p2_start + timedelta(minutes=1500), complete=False),
    ]
    poll_now = p2_start + timedelta(minutes=1500, seconds=2)

    session = FakeSession(
        [
            FakeResponse(200, json_data={"candles": boot_candles}),
            FakeResponse(200, json_data={"candles": p1_candles}),
            FakeResponse(200, json_data={"candles": p2_candles}),
        ]
    )
    feed = OandaLiveFeed(
        _make_config(),
        required_bars=10,
        max_bars=1000,
        session=session,
        clock_fn=lambda: t_boot + timedelta(minutes=10, seconds=2),
        sleep_fn=lambda _: None,
    )
    feed.bootstrap("EUR_USD", now_utc=t_boot + timedelta(minutes=10, seconds=2))

    added = feed.poll("EUR_USD", now_utc=poll_now)

    assert len(session.calls) == 3  # 1 bootstrap + 2 forward poll pages
    _assert_no_from_to_count_combo(session.calls)
    for call in session.calls[1:]:
        assert call["params"]["count"] == "5000"
        assert call["params"]["includeFirst"] == "false"
        assert "from" in call["params"]
        assert "to" not in call["params"]
    assert session.calls[1]["params"]["from"] == "2026-12-10T00:09:00Z"
    assert session.calls[2]["params"]["from"] == (p1_start + timedelta(minutes=4999)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )

    assert len(added) == 6500
    for prev_bar, cur_bar in zip(added, added[1:]):
        assert prev_bar.open_time_utc < cur_bar.open_time_utc
    buf = feed.get_bars("EUR_USD")
    assert len(buf) == 1000  # bounded to max_bars
    assert buf[-1].close_time_utc == p2_start + timedelta(minutes=1500)
    assert feed.is_stale("EUR_USD", now_utc=poll_now) is False


def test_forward_pagination_stops_on_exact_now_utc_or_zero_new_bars() -> None:
    """Forward pagination stops immediately when a 5000-bar page reaches now_utc or yields 0 new bars."""
    t_boot = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)
    boot_candles = _make_candle_series(t_boot, 5)  # 00:00..00:04 (close 00:05)
    p1_start = t_boot + timedelta(minutes=5)
    p1_candles = _make_candle_series(p1_start, 5000)
    exact_now = p1_start + timedelta(minutes=5000)

    session = FakeSession(
        [
            FakeResponse(200, json_data={"candles": boot_candles}),
            FakeResponse(200, json_data={"candles": p1_candles}),
            FakeResponse(200, json_data={"candles": [_oanda_candle(t_boot + timedelta(minutes=4))]}),
        ]
    )
    feed = OandaLiveFeed(
        _make_config(),
        required_bars=5,
        max_bars=6000,
        session=session,
        clock_fn=lambda: t_boot + timedelta(minutes=5),
        sleep_fn=lambda _: None,
    )
    feed.bootstrap("EUR_USD", now_utc=t_boot + timedelta(minutes=5))

    # Full 5000-bar page ending right at exact_now -> stops in 1 call (no extra empty poll)
    added1 = feed.poll("EUR_USD", now_utc=exact_now)
    assert len(added1) == 5000
    assert len(session.calls) == 2

    # Zero new bars (only older/duplicate candle returned) -> stops cleanly in 1 call
    added2 = feed.poll("EUR_USD", now_utc=exact_now + timedelta(minutes=1))
    assert added2 == ()
    assert len(session.calls) == 3


def test_request_json_surfaces_sanitized_truncated_oanda_error_message() -> None:
    """HTTP 4xx errors include sanitized, secret-redacted, <=200-char OANDA errorMessage."""
    now_utc = datetime(2026, 12, 21, 6, 26, 15, tzinfo=UTC)
    long_msg = (
        f"Invalid value specified for 'to'. Token={DUMMY_SECRET}\n"
        + ("x" * 260)
    )
    session = FakeSession(
        [
            FakeResponse(
                400,
                json_data={"errorMessage": long_msg},
            )
        ]
    )
    feed = OandaLiveFeed(
        _make_config(),
        required_bars=5,
        session=session,
        clock_fn=lambda: now_utc,
        sleep_fn=lambda _: None,
    )

    with pytest.raises(OandaApiError) as exc_info:
        feed.bootstrap("EUR_USD", now_utc=now_utc)

    msg = str(exc_info.value)
    assert "HTTP 400" in msg
    assert "bootstrap-history" in msg
    assert "EUR_USD" in msg
    assert "Invalid value specified for 'to'." in msg
    assert DUMMY_SECRET not in msg
    assert "[REDACTED]" in msg
    assert "\n" not in msg
    # Extract suffix after ': ' and verify <= 200 chars
    _, detail = msg.split(": ", 1)
    assert len(detail) <= 200


def test_bootstrap_monday_clock_skew_clamps_to_and_falls_back_on_future_400() -> None:
    """Monday bootstrap clamps 'to' to floor_min-1m and omits 'to' once if OANDA still says future."""
    now_utc = datetime(2026, 12, 21, 6, 26, 15, 172000, tzinfo=UTC)
    # 1. Normal small skew (+2.2s): first call clamps 'to' to 06:25:00Z and succeeds cleanly
    candles_start = datetime(2026, 12, 21, 6, 20, 0, tzinfo=UTC)
    session_clamped = FakeSession(
        [
            FakeResponse(200, json_data={"candles": _make_candle_series(candles_start, 5)}),
            FakeResponse(200, json_data={"candles": []}),
        ]
    )
    feed_clamped = OandaLiveFeed(
        _make_config(),
        required_bars=10,
        session=session_clamped,
        clock_fn=lambda: now_utc,
        sleep_fn=lambda _: None,
    )
    bars_clamped = feed_clamped.bootstrap("EUR_USD", now_utc=now_utc)
    assert session_clamped.calls[0]["params"]["to"] == "2026-12-21T06:25:00Z"
    assert session_clamped.calls[0]["params"]["count"] == "5000"
    assert len(bars_clamped) == 5

    # 2. Large skew (>60s): OANDA still rejects 'to' with HTTP 400 "Time is in the future"
    #    -> retries ONCE without 'to' (count only), filters out future/unclosed bars cleanly
    future_err = {"errorMessage": "Invalid value specified for 'to'. Time is in the future"}
    session_skew = FakeSession(
        [
            FakeResponse(400, json_data=future_err),
            FakeResponse(
                200,
                json_data={
                    "candles": _make_candle_series(candles_start, 6)
                    + [_oanda_candle(datetime(2026, 12, 21, 6, 26, 0, tzinfo=UTC), complete=False)]
                },
            ),
            FakeResponse(200, json_data={"candles": []}),
        ]
    )
    feed_skew = OandaLiveFeed(
        _make_config(),
        required_bars=10,
        session=session_skew,
        clock_fn=lambda: now_utc,
        sleep_fn=lambda _: None,
    )
    bars_skew = feed_skew.bootstrap("EUR_USD", now_utc=now_utc)
    assert session_skew.calls[0]["params"]["to"] == "2026-12-21T06:25:00Z"
    assert "to" not in session_skew.calls[1]["params"]
    assert "from" not in session_skew.calls[1]["params"]
    assert session_skew.calls[1]["params"]["count"] == "5000"
    assert len(bars_skew) == 6
    assert bars_skew[-1].close_time_utc == datetime(2026, 12, 21, 6, 26, 0, tzinfo=UTC)

    # 3. Empty-buffer poll() also clamps 'to' to floor_min-1m and falls back without 'to'
    session_poll = FakeSession(
        [
            FakeResponse(200, json_data={"candles": []}),
            FakeResponse(400, json_data=future_err),
            FakeResponse(200, json_data={"candles": _make_candle_series(candles_start, 2)}),
        ]
    )
    feed_poll = OandaLiveFeed(
        _make_config(),
        required_bars=5,
        session=session_poll,
        clock_fn=lambda: now_utc,
        sleep_fn=lambda _: None,
    )
    feed_poll.bootstrap("EUR_USD", now_utc=now_utc)
    polled = feed_poll.poll("EUR_USD", now_utc=now_utc)
    assert session_poll.calls[1]["params"]["to"] == "2026-12-21T06:25:00Z"
    assert "to" not in session_poll.calls[2]["params"]
    assert len(polled) == 2



