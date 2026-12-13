"""Offline unit and integration tests for ``execution/oanda_download.py``."""

from __future__ import annotations

import csv
import gzip
import io
import logging
from dataclasses import FrozenInstanceError
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import dotenv
import pytest
import requests

from core.resample import aggregate_bars
from core.types import Bar
from execution import oanda_download
from execution.oanda_download import (
    CSV_HEADER,
    CorruptDataError,
    DownloadSummary,
    M1BidAskBar,
    OandaApiError,
    OandaClient,
    OandaConfig,
    daily_file_path,
    download_range,
    load_daily_file,
    load_date_range,
    load_oanda_config,
    load_pairs_from_config,
    main,
    validate_pair,
    write_daily_file,
)

DUMMY_SECRET = "dummy-oanda-secret-token-xyz-987654"


class FakeResponse:
    """Minimal HTTP response stub mirroring requests.Response."""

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
    """Offline requests.Session stub recording requests and replaying outcomes."""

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
        **kwargs: Any,
    ) -> FakeResponse:
        self.calls.append(
            {
                "url": url,
                "params": dict(params or {}),
                "headers": dict(headers or {}),
                "timeout": timeout,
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
    """Ensure tests never read the workspace .env file or real environment secrets."""
    monkeypatch.delenv("OANDA_API_KEY", raising=False)
    monkeypatch.delenv("OANDA_ENV", raising=False)
    monkeypatch.setattr(oanda_download, "load_dotenv", lambda *args, **kwargs: False)


def _oanda_candle(
    ts: str,
    bid: tuple[str, str, str, str] = ("1.10000", "1.10050", "1.09950", "1.10020"),
    ask: tuple[str, str, str, str] = ("1.10012", "1.10062", "1.09962", "1.10032"),
    volume: int = 42,
    complete: bool = True,
    include_bid: bool = True,
    include_ask: bool = True,
) -> dict[str, Any]:
    candle: dict[str, Any] = {
        "complete": complete,
        "volume": volume,
        "time": ts,
    }
    if include_bid:
        candle["bid"] = {"o": bid[0], "h": bid[1], "l": bid[2], "c": bid[3]}
    if include_ask:
        candle["ask"] = {"o": ask[0], "h": ask[1], "l": ask[2], "c": ask[3]}
    return candle


def _make_bar(
    open_dt: datetime,
    bid_o: float = 1.1000,
    bid_h: float = 1.1005,
    bid_l: float = 1.0995,
    bid_c: float = 1.1002,
    ask_o: float = 1.10012,
    ask_h: float = 1.10062,
    ask_l: float = 1.09962,
    ask_c: float = 1.10032,
    volume: int = 42,
) -> M1BidAskBar:
    return M1BidAskBar(
        open_time_utc=open_dt,
        close_time_utc=open_dt + timedelta(minutes=1),
        bid_o=bid_o,
        bid_h=bid_h,
        bid_l=bid_l,
        bid_c=bid_c,
        ask_o=ask_o,
        ask_h=ask_h,
        ask_l=ask_l,
        ask_c=ask_c,
        volume=volume,
    )


def _write_raw_gz_csv(path: Path, rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerows(rows)
    with gzip.open(path, "wb") as gz:
        gz.write(buf.getvalue().encode("utf-8"))


def test_load_oanda_config_defaults_to_practice_and_hides_secret_in_repr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default OANDA_ENV resolves to fxpractice and never prints OANDA_API_KEY in repr."""
    monkeypatch.setenv("OANDA_API_KEY", DUMMY_SECRET)
    cfg = load_oanda_config()

    assert isinstance(cfg, OandaConfig)
    assert cfg.env == "practice"
    assert cfg.base_url == "https://api-fxpractice.oanda.com"
    assert cfg.api_key == DUMMY_SECRET
    assert DUMMY_SECRET not in repr(cfg)


def test_load_oanda_config_supports_live_and_rejects_unknown_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OANDA_ENV='live' selects fxtrade; invalid values raise ValueError."""
    monkeypatch.setenv("OANDA_API_KEY", DUMMY_SECRET)
    monkeypatch.setenv("OANDA_ENV", "live")
    cfg = load_oanda_config()
    assert cfg.env == "live"
    assert cfg.base_url == "https://api-fxtrade.oanda.com"

    for bad_env in ("demo", "staging", ""):
        monkeypatch.setenv("OANDA_ENV", bad_env)
        with pytest.raises(ValueError, match="OANDA_ENV"):
            load_oanda_config()


def test_load_oanda_config_missing_api_key_raises_runtime_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing or whitespace OANDA_API_KEY raises RuntimeError clearly."""
    with pytest.raises(RuntimeError, match="OANDA_API_KEY"):
        load_oanda_config()

    monkeypatch.setenv("OANDA_API_KEY", "   ")
    with pytest.raises(RuntimeError, match="OANDA_API_KEY"):
        load_oanda_config()


def test_m1_bid_ask_bar_is_frozen_and_converts_to_core_bar() -> None:
    """M1BidAskBar is frozen, exposes spread, and converts cleanly to core.types.Bar."""
    open_dt = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    bar = _make_bar(open_dt)

    with pytest.raises(FrozenInstanceError):
        bar.bid_c = 1.2  # type: ignore[misc]

    assert bar.spread == pytest.approx(0.00012)
    bid_bar = bar.to_bid_bar()
    assert bid_bar == Bar(
        open_time_utc=open_dt,
        close_time_utc=open_dt + timedelta(minutes=1),
        open=1.1000,
        high=1.1005,
        low=1.0995,
        close=1.1002,
        volume=42,
    )
    res = aggregate_bars((bid_bar,), 1, open_dt + timedelta(minutes=1))
    assert res == (bid_bar,)


def test_fetch_m1_day_parses_ba_filters_incomplete_boundaries_and_dedups() -> None:
    """Client sends exact price=BA params, drops incomplete/out-of-day candles, and dedups."""
    day = date(2026, 12, 10)
    payload = {
        "instrument": "EUR_USD",
        "granularity": "M1",
        "candles": [
            # Previous day boundary bleed -> must be dropped
            _oanda_candle("2026-12-09T23:59:00.000000000Z", volume=10),
            # Valid candle at 00:01 (unsorted input to verify chronological sorting)
            _oanda_candle(
                "2026-12-10T00:01:00.000000000Z",
                bid=("1.10020", "1.10080", "1.10010", "1.10060"),
                ask=("1.10035", "1.10095", "1.10025", "1.10075"),
                volume=77,
            ),
            # Valid candle at 00:00
            _oanda_candle(
                "2026-12-10T00:00:00.000000000Z",
                bid=("1.10000", "1.10040", "1.09980", "1.10020"),
                ask=("1.10010", "1.10050", "1.09990", "1.10030"),
                volume=55,
            ),
            # Duplicate of 00:01 -> must be deduplicated
            _oanda_candle(
                "2026-12-10T00:01:00.000000000Z",
                bid=("1.10020", "1.10080", "1.10010", "1.10060"),
                ask=("1.10035", "1.10095", "1.10025", "1.10075"),
                volume=999,
            ),
            # Incomplete candle -> must be ignored
            _oanda_candle("2026-12-10T00:02:00.000000000Z", complete=False),
            # Missing ask dict -> must be ignored
            _oanda_candle("2026-12-10T00:03:00.000000000Z", include_ask=False),
            # Missing bid dict -> must be ignored
            _oanda_candle("2026-12-10T00:04:00.000000000Z", include_bid=False),
            # Next day boundary bleed -> must be dropped
            _oanda_candle("2026-12-11T00:00:00.000000000Z", volume=15),
        ],
    }
    session = FakeSession([FakeResponse(200, json_data=payload)])
    cfg = OandaConfig(
        api_key=DUMMY_SECRET,
        env="practice",
        base_url="https://api-fxpractice.oanda.com",
    )
    client = OandaClient(cfg, session=session, sleep_fn=lambda _: None)

    bars = client.fetch_m1_day("EUR_USD", day)

    assert len(session.calls) == 1
    req = session.calls[0]
    assert req["url"] == "https://api-fxpractice.oanda.com/v3/instruments/EUR_USD/candles"
    assert req["params"] == {
        "granularity": "M1",
        "price": "BA",
        "from": "2026-12-10T00:00:00Z",
        "to": "2026-12-11T00:00:00Z",
        "includeFirst": "true",
    }
    assert req["headers"]["Authorization"] == f"Bearer {DUMMY_SECRET}"
    assert DUMMY_SECRET not in repr(client)

    assert len(bars) == 2
    assert bars[0].open_time_utc == datetime(2026, 12, 10, 0, 0, tzinfo=UTC)
    assert bars[0].close_time_utc == datetime(2026, 12, 10, 0, 1, tzinfo=UTC)
    assert bars[0].bid_o == pytest.approx(1.10000)
    assert bars[0].ask_c == pytest.approx(1.10030)
    assert bars[0].spread == pytest.approx(0.00010)
    assert bars[0].volume == 55

    assert bars[1].open_time_utc == datetime(2026, 12, 10, 0, 1, tzinfo=UTC)
    assert bars[1].volume == 77


def test_write_and_load_daily_file_round_trip_and_weekend_empty(
    tmp_path: Path,
) -> None:
    """Atomic write produces exact CSV.GZ header/rows and supports empty weekend files."""
    target = daily_file_path(tmp_path, "EUR_USD", date(2026, 12, 10))
    b1 = _make_bar(datetime(2026, 12, 10, 8, 0, tzinfo=UTC), volume=12)
    b2 = _make_bar(datetime(2026, 12, 10, 8, 1, tzinfo=UTC), volume=34)

    write_daily_file(target, (b1, b2))
    assert target.exists()
    assert not target.with_name(f"{target.name}.tmp").exists()

    with gzip.open(target, "rt", encoding="utf-8", newline="") as fh:
        rows = list(csv.reader(fh))
    assert tuple(rows[0]) == CSV_HEADER
    assert rows[1][0] == "2026-12-10T08:00:00Z"
    assert rows[2][0] == "2026-12-10T08:01:00Z"

    loaded = load_daily_file(target)
    assert loaded == (b1, b2)

    weekend_target = daily_file_path(tmp_path, "EUR_USD", date(2026, 12, 12))
    write_daily_file(weekend_target, ())
    assert weekend_target.exists()
    assert load_daily_file(weekend_target) == ()


def test_atomic_write_retries_permission_error_and_cleans_tmp_on_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """os.replace retries Windows PermissionError up to 5 attempts and cleans .tmp on fail."""
    target = tmp_path / "EUR_USD" / "M1" / "2026-12-10.csv.gz"
    bar = _make_bar(datetime(2026, 12, 10, 9, 0, tzinfo=UTC))
    real_replace = oanda_download.os.replace

    attempts = 0
    sleep_calls: list[float] = []

    def flaky_replace(src: Path | str, dst: Path | str) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 4:
            raise PermissionError("file locked by antivirus")
        real_replace(src, dst)

    monkeypatch.setattr(oanda_download.os, "replace", flaky_replace)
    write_daily_file(target, (bar,), sleep_fn=sleep_calls.append)

    assert attempts == 4
    assert len(sleep_calls) == 3
    assert load_daily_file(target) == (bar,)
    assert not target.with_name(f"{target.name}.tmp").exists()

    # Permanent PermissionError across all 5 attempts cleans up .tmp and preserves original
    fail_attempts = 0

    def always_locked(src: Path | str, dst: Path | str) -> None:
        nonlocal fail_attempts
        fail_attempts += 1
        raise PermissionError("permanently locked")

    monkeypatch.setattr(oanda_download.os, "replace", always_locked)
    with pytest.raises(PermissionError):
        write_daily_file(target, (bar,), sleep_fn=lambda _: None)

    assert fail_attempts == 5
    assert not target.with_name(f"{target.name}.tmp").exists()
    assert load_daily_file(target) == (bar,)


@pytest.mark.parametrize(
    "corrupt_case",
    [
        "bad_gzip",
        "truncated_gzip",
        "empty_file",
        "wrong_header",
        "bad_col_count",
        "naive_timestamp",
        "non_monotonic_timestamps",
        "duplicate_timestamps",
        "invalid_bid_high",
        "invalid_ask_low",
        "nan_price",
        "negative_price",
        "negative_volume",
        "float_volume",
    ],
)
def test_load_daily_file_raises_corrupt_data_error(
    tmp_path: Path,
    corrupt_case: str,
) -> None:
    """Any gzip, header, timestamp, OHLC, or volume corruption raises CorruptDataError."""
    path = tmp_path / "corrupt.csv.gz"
    header = list(CSV_HEADER)
    valid_row = [
        "2026-12-10T01:00:00Z",
        "1.1000",
        "1.1005",
        "1.0995",
        "1.1002",
        "1.1001",
        "1.1006",
        "1.0996",
        "1.1003",
        "10",
    ]
    valid_row2 = [
        "2026-12-10T01:01:00Z",
        "1.1002",
        "1.1007",
        "1.0998",
        "1.1004",
        "1.1003",
        "1.1008",
        "1.0999",
        "1.1005",
        "12",
    ]

    if corrupt_case == "bad_gzip":
        path.write_bytes(b"not a gzip stream at all")
    elif corrupt_case == "truncated_gzip":
        _write_raw_gz_csv(path, [header, valid_row])
        raw = path.read_bytes()
        path.write_bytes(raw[:-6])
    elif corrupt_case == "empty_file":
        with gzip.open(path, "wb") as gz:
            gz.write(b"")
    elif corrupt_case == "wrong_header":
        _write_raw_gz_csv(path, [["bad", "header"], valid_row])
    elif corrupt_case == "bad_col_count":
        _write_raw_gz_csv(path, [header, valid_row[:-1]])
    elif corrupt_case == "naive_timestamp":
        bad = list(valid_row)
        bad[0] = "2026-12-10T01:00:00"
        _write_raw_gz_csv(path, [header, bad])
    elif corrupt_case == "non_monotonic_timestamps":
        _write_raw_gz_csv(path, [header, valid_row2, valid_row])
    elif corrupt_case == "duplicate_timestamps":
        _write_raw_gz_csv(path, [header, valid_row, valid_row])
    elif corrupt_case == "invalid_bid_high":
        bad = list(valid_row)
        bad[2] = "1.0999"  # bid_h < bid_o
        _write_raw_gz_csv(path, [header, bad])
    elif corrupt_case == "invalid_ask_low":
        bad = list(valid_row)
        bad[7] = "1.1005"  # ask_l > ask_c
        _write_raw_gz_csv(path, [header, bad])
    elif corrupt_case == "nan_price":
        bad = list(valid_row)
        bad[1] = "nan"
        _write_raw_gz_csv(path, [header, bad])
    elif corrupt_case == "negative_price":
        bad = list(valid_row)
        bad[3] = "-1.0"
        _write_raw_gz_csv(path, [header, bad])
    elif corrupt_case == "negative_volume":
        bad = list(valid_row)
        bad[9] = "-1"
        _write_raw_gz_csv(path, [header, bad])
    elif corrupt_case == "float_volume":
        bad = list(valid_row)
        bad[9] = "10.5"
        _write_raw_gz_csv(path, [header, bad])

    with pytest.raises(CorruptDataError):
        load_daily_file(path)


def test_download_range_resumes_skips_valid_writes_weekend_and_redownloads_corrupt(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Resumable download skips valid files, creates weekend empty files, and repairs corrupt."""
    d1 = date(2026, 12, 7)
    d2 = date(2026, 12, 8)
    d3 = date(2026, 12, 9)
    d4 = date(2026, 12, 10)
    today = date(2026, 12, 11)

    # Pre-seed d1 as valid
    d1_bar = _make_bar(datetime(2026, 12, 7, 10, 0, tzinfo=UTC), volume=11)
    write_daily_file(daily_file_path(tmp_path, "EUR_USD", d1), (d1_bar,))

    # Pre-seed d3 as corrupt gzip
    d3_path = daily_file_path(tmp_path, "EUR_USD", d3)
    d3_path.parent.mkdir(parents=True, exist_ok=True)
    d3_path.write_bytes(b"corrupted-payload")

    # Mock responses for d2 (empty/holiday), d3 (re-downloaded), d4 (missing)
    session = FakeSession(
        [
            FakeResponse(200, json_data={"candles": []}),
            FakeResponse(
                200,
                json_data={
                    "candles": [
                        _oanda_candle("2026-12-09T05:00:00.000000000Z", volume=22),
                    ]
                },
            ),
            FakeResponse(
                200,
                json_data={
                    "candles": [
                        _oanda_candle("2026-12-10T06:00:00.000000000Z", volume=33),
                        _oanda_candle("2026-12-10T06:01:00.000000000Z", volume=44),
                    ]
                },
            ),
        ]
    )
    cfg = OandaConfig(
        api_key=DUMMY_SECRET,
        env="practice",
        base_url="https://api-fxpractice.oanda.com",
    )
    client = OandaClient(cfg, session=session, sleep_fn=lambda _: None)
    delays: list[float] = []

    with caplog.at_level(logging.WARNING):
        summary = download_range(
            client,
            "EUR_USD",
            d1,
            d4,
            data_dir=tmp_path,
            delay=0.15,
            today_utc=today,
            sleep_fn=delays.append,
        )

    assert isinstance(summary, DownloadSummary)
    assert summary.skipped_existing == 1
    assert summary.downloaded_days == 2
    assert summary.empty_days == 1
    assert summary.corrupt_redownloaded == 1
    assert summary.total_bars_written == 3

    # Only d2, d3, d4 were requested; d1 had zero HTTP requests
    requested_froms = [call["params"]["from"] for call in session.calls]
    assert requested_froms == [
        "2026-12-08T00:00:00Z",
        "2026-12-09T00:00:00Z",
        "2026-12-10T00:00:00Z",
    ]
    assert delays == [0.15, 0.15]
    assert str(d3_path) in caplog.text

    assert load_daily_file(daily_file_path(tmp_path, "EUR_USD", d2)) == ()
    assert len(load_daily_file(d3_path)) == 1
    assert len(load_daily_file(daily_file_path(tmp_path, "EUR_USD", d4))) == 2


def test_download_range_force_redownloads_existing_valid_files(tmp_path: Path) -> None:
    """force=True re-downloads even when a valid daily file already exists."""
    d1 = date(2026, 12, 10)
    write_daily_file(
        daily_file_path(tmp_path, "EUR_USD", d1),
        (_make_bar(datetime(2026, 12, 10, 1, 0, tzinfo=UTC), volume=5),),
    )
    session = FakeSession(
        [
            FakeResponse(
                200,
                json_data={
                    "candles": [
                        _oanda_candle("2026-12-10T02:00:00.000000000Z", volume=99),
                    ]
                },
            )
        ]
    )
    client = OandaClient(
        OandaConfig(
            api_key=DUMMY_SECRET,
            env="practice",
            base_url="https://api-fxpractice.oanda.com",
        ),
        session=session,
        sleep_fn=lambda _: None,
    )
    summary = download_range(
        client,
        "EUR_USD",
        d1,
        d1,
        data_dir=tmp_path,
        force=True,
        delay=0.0,
        today_utc=date(2026, 12, 11),
    )

    assert summary.downloaded_days == 1
    assert summary.skipped_existing == 0
    assert len(session.calls) == 1
    bars = load_daily_file(daily_file_path(tmp_path, "EUR_USD", d1))
    assert len(bars) == 1
    assert bars[0].volume == 99


def test_load_date_range_returns_chronological_bars_and_logs_corrupt_files(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """load_date_range merges valid files in sorted order and skips/logs corrupt ones."""
    d1 = date(2026, 12, 7)
    d2 = date(2026, 12, 8)
    d3 = date(2026, 12, 9)
    d4 = date(2026, 12, 10)

    b1 = _make_bar(datetime(2026, 12, 7, 1, 0, tzinfo=UTC), volume=10)
    b2 = _make_bar(datetime(2026, 12, 7, 1, 1, tzinfo=UTC), volume=20)
    b4 = _make_bar(datetime(2026, 12, 10, 2, 0, tzinfo=UTC), volume=40)

    write_daily_file(daily_file_path(tmp_path, "EUR_USD", d1), (b1, b2))
    corrupt_d2 = daily_file_path(tmp_path, "EUR_USD", d2)
    corrupt_d2.parent.mkdir(parents=True, exist_ok=True)
    corrupt_d2.write_bytes(b"broken")
    # d3 missing intentionally
    assert not daily_file_path(tmp_path, "EUR_USD", d3).exists()
    write_daily_file(daily_file_path(tmp_path, "EUR_USD", d4), (b4,))

    with caplog.at_level(logging.ERROR):
        bars, corrupt_files = load_date_range(tmp_path, "EUR_USD", d1, d4)

    assert bars == (b1, b2, b4)
    assert corrupt_files == (corrupt_d2,)
    assert str(corrupt_d2) in caplog.text


def test_retry_on_429_respects_retry_after_and_succeeds() -> None:
    """HTTP 429 honors Retry-After header and succeeds without real wall sleep."""
    day = date(2026, 12, 10)
    session = FakeSession(
        [
            FakeResponse(429, headers={"Retry-After": "2.5"}),
            FakeResponse(
                200,
                json_data={
                    "candles": [_oanda_candle("2026-12-10T04:00:00Z", volume=10)]
                },
            ),
        ]
    )
    sleeps: list[float] = []
    client = OandaClient(
        OandaConfig(
            api_key=DUMMY_SECRET,
            env="practice",
            base_url="https://api-fxpractice.oanda.com",
        ),
        session=session,
        sleep_fn=sleeps.append,
    )

    bars = client.fetch_m1_day("EUR_USD", day)
    assert len(bars) == 1
    assert len(session.calls) == 2
    assert sleeps == [2.5]


def test_retry_on_503_and_request_exception_with_exponential_backoff() -> None:
    """Transient RequestException and 503 retry with exponential backoff."""
    day = date(2026, 12, 10)
    session = FakeSession(
        [
            requests.Timeout("read timed out"),
            FakeResponse(503, text="service unavailable"),
            FakeResponse(
                200,
                json_data={
                    "candles": [_oanda_candle("2026-12-10T04:00:00Z", volume=15)]
                },
            ),
        ]
    )
    sleeps: list[float] = []
    client = OandaClient(
        OandaConfig(
            api_key=DUMMY_SECRET,
            env="practice",
            base_url="https://api-fxpractice.oanda.com",
        ),
        session=session,
        max_retries=4,
        backoff_base=1.0,
        sleep_fn=sleeps.append,
    )

    bars = client.fetch_m1_day("EUR_USD", day)
    assert len(bars) == 1
    assert len(session.calls) == 3
    assert sleeps == [1.0, 2.0]


def test_retry_exhausted_raises_sanitized_error() -> None:
    """Exhausting max_retries=4 performs 5 attempts and hides credentials."""
    day = date(2026, 12, 10)
    session = FakeSession([FakeResponse(502) for _ in range(5)])
    sleeps: list[float] = []
    client = OandaClient(
        OandaConfig(
            api_key=DUMMY_SECRET,
            env="practice",
            base_url="https://api-fxpractice.oanda.com",
        ),
        session=session,
        max_retries=4,
        backoff_base=1.0,
        sleep_fn=sleeps.append,
    )

    with pytest.raises(OandaApiError) as exc_info:
        client.fetch_m1_day("EUR_USD", day)

    assert len(session.calls) == 5
    assert sleeps == [1.0, 2.0, 4.0, 8.0]
    msg = str(exc_info.value)
    assert "502" in msg
    assert "EUR_USD" in msg
    assert "2026-12-10" in msg
    assert DUMMY_SECRET not in msg
    assert "Authorization" not in msg


@pytest.mark.parametrize("status_code", [400, 401, 403, 404])
def test_fail_fast_client_errors_never_retry_or_leak_secrets(
    status_code: int,
) -> None:
    """HTTP 400/401/403/404 fail on first attempt and never leak API key or headers."""
    day = date(2026, 12, 10)
    session = FakeSession(
        [
            FakeResponse(
                status_code,
                text=f"Authorization: Bearer {DUMMY_SECRET}",
            )
        ]
    )
    sleeps: list[float] = []
    client = OandaClient(
        OandaConfig(
            api_key=DUMMY_SECRET,
            env="practice",
            base_url="https://api-fxpractice.oanda.com",
        ),
        session=session,
        sleep_fn=sleeps.append,
    )

    with pytest.raises(OandaApiError) as exc_info:
        client.fetch_m1_day("EUR_USD", day)

    assert len(session.calls) == 1
    assert sleeps == []
    msg = str(exc_info.value)
    assert str(status_code) in msg
    assert "EUR_USD" in msg
    assert "2026-12-10" in msg
    assert DUMMY_SECRET not in msg
    assert "Bearer" not in msg
    assert "Authorization" not in msg


def test_date_range_guard_prevents_today_and_future_utc_dates(tmp_path: Path) -> None:
    """Guard refuses today/future UTC dates unless allow_incomplete=True."""
    today = date(2026, 12, 13)
    yesterday = date(2026, 12, 12)
    future = date(2026, 12, 15)

    session = FakeSession([])
    client = OandaClient(
        OandaConfig(
            api_key=DUMMY_SECRET,
            env="practice",
            base_url="https://api-fxpractice.oanda.com",
        ),
        session=session,
        sleep_fn=lambda _: None,
    )

    for bad_start, bad_end in (
        (yesterday, today),
        (today, today),
        (yesterday, future),
        (today, yesterday),
    ):
        with pytest.raises(ValueError):
            download_range(
                client,
                "EUR_USD",
                bad_start,
                bad_end,
                data_dir=tmp_path,
                today_utc=today,
            )

    assert session.calls == []


@pytest.mark.parametrize(
    "bad_pair",
    ["", "../EUR_USD", "EUR/USD", "EUR_USD?x=1", "eur_usd", "EURUSD", ".."],
)
def test_validate_pair_blocks_path_and_url_injection(bad_pair: str) -> None:
    """Pair validator rejects path traversal, lowercase, and non-instrument tokens."""
    with pytest.raises(ValueError):
        validate_pair(bad_pair)


def test_load_pairs_from_config_reads_repo_config() -> None:
    """Default config.yaml loads EUR_USD as the primary pair."""
    pairs = load_pairs_from_config(Path("config.yaml"))
    assert pairs == ("EUR_USD",)


def test_cli_main_downloads_and_prints_sanitized_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI main orchestrates download, creates log file, and prints clean summary."""
    monkeypatch.setenv("OANDA_API_KEY", DUMMY_SECRET)
    monkeypatch.setenv("OANDA_ENV", "practice")

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("pairs: [EUR_USD]\n", encoding="utf-8")
    data_dir = tmp_path / "oanda"
    log_file = tmp_path / "logs" / "oanda_download.log"

    fake_session = FakeSession(
        [
            FakeResponse(
                200,
                json_data={
                    "candles": [
                        _oanda_candle("2026-12-10T01:00:00.000000000Z", volume=12)
                    ]
                },
            ),
            FakeResponse(200, json_data={"candles": []}),
        ]
    )
    monkeypatch.setattr(oanda_download.requests, "Session", lambda: fake_session)
    monkeypatch.setattr(oanda_download.time, "sleep", lambda _: None)
    monkeypatch.setattr(oanda_download, "DEFAULT_LOG_PATH", log_file)
    monkeypatch.setattr(
        oanda_download,
        "_utc_today",
        lambda: date(2026, 12, 12),
    )

    exit_code = main(
        [
            "--config",
            str(cfg_path),
            "--start",
            "2026-12-10",
            "--end",
            "2026-12-11",
            "--data-dir",
            str(data_dir),
            "--delay",
            "0.0",
        ]
    )

    assert exit_code == 0
    out = capsys.readouterr().out
    assert "EUR_USD" in out
    assert "downloaded" in out.lower()
    assert DUMMY_SECRET not in out
    assert "Bearer" not in out
    assert log_file.exists()
    assert len(load_daily_file(daily_file_path(data_dir, "EUR_USD", date(2026, 12, 10)))) == 1
    assert load_daily_file(daily_file_path(data_dir, "EUR_USD", date(2026, 12, 11))) == ()


def test_load_oanda_config_reads_temp_dotenv_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real python-dotenv loader parses OANDA_API_KEY and OANDA_ENV from dotenv_path."""
    monkeypatch.setattr(oanda_download, "load_dotenv", dotenv.load_dotenv)
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"OANDA_API_KEY={DUMMY_SECRET}\nOANDA_ENV=live\n",
        encoding="utf-8",
    )

    cfg = load_oanda_config(dotenv_path=env_file)
    assert cfg.api_key == DUMMY_SECRET
    assert cfg.env == "live"
    assert cfg.base_url == "https://api-fxtrade.oanda.com"


def test_retry_on_500_504_and_invalid_retry_after_fallback() -> None:
    """HTTP 500/504 and malformed Retry-After fall back to exponential backoff."""
    day = date(2026, 12, 10)
    session = FakeSession(
        [
            FakeResponse(500),
            FakeResponse(504),
            FakeResponse(429, headers={"Retry-After": "not-a-number"}),
            FakeResponse(
                200,
                json_data={"candles": [_oanda_candle("2026-12-10T01:00:00Z", volume=7)]},
            ),
        ]
    )
    sleeps: list[float] = []
    client = OandaClient(
        OandaConfig(
            api_key=DUMMY_SECRET,
            env="practice",
            base_url="https://api-fxpractice.oanda.com",
        ),
        session=session,
        backoff_base=1.0,
        sleep_fn=sleeps.append,
    )

    bars = client.fetch_m1_day("EUR_USD", day)
    assert len(bars) == 1
    assert sleeps == [1.0, 2.0, 4.0]


def test_request_exception_exhausted_hides_credentials() -> None:
    """Exhausted network RequestExceptions raise sanitized OandaApiError."""
    day = date(2026, 12, 10)
    session = FakeSession(
        [requests.ConnectionError(f"failed with {DUMMY_SECRET}") for _ in range(5)]
    )
    sleeps: list[float] = []
    client = OandaClient(
        OandaConfig(
            api_key=DUMMY_SECRET,
            env="practice",
            base_url="https://api-fxpractice.oanda.com",
        ),
        session=session,
        max_retries=4,
        backoff_base=0.5,
        sleep_fn=sleeps.append,
    )

    with pytest.raises(OandaApiError) as exc_info:
        client.fetch_m1_day("EUR_USD", day)

    assert len(session.calls) == 5
    assert sleeps == [0.5, 1.0, 2.0, 4.0]
    assert DUMMY_SECRET not in str(exc_info.value)
    assert "EUR_USD" in str(exc_info.value)


def test_fail_fast_on_redirect_and_invalid_json() -> None:
    """Redirects (302) and non-JSON 200 payloads fail immediately without retries."""
    day = date(2026, 12, 10)
    cfg = OandaConfig(
        api_key=DUMMY_SECRET,
        env="practice",
        base_url="https://api-fxpractice.oanda.com",
    )

    s_redirect = FakeSession([FakeResponse(302)])
    c_redirect = OandaClient(cfg, session=s_redirect, sleep_fn=lambda _: None)
    with pytest.raises(OandaApiError, match="302"):
        c_redirect.fetch_m1_day("EUR_USD", day)
    assert len(s_redirect.calls) == 1

    s_bad_json = FakeSession([FakeResponse(200, json_data=ValueError("bad json"))])
    c_bad_json = OandaClient(cfg, session=s_bad_json, sleep_fn=lambda _: None)
    with pytest.raises(OandaApiError, match="invalid JSON"):
        c_bad_json.fetch_m1_day("EUR_USD", day)
    assert len(s_bad_json.calls) == 1


def test_real_session_disables_redirects(monkeypatch: pytest.MonkeyPatch) -> None:
    """When using a real requests.Session, allow_redirects=False is enforced."""
    real_session = requests.Session()
    captured: dict[str, Any] = {}

    def fake_get(url: str, **kwargs: Any) -> FakeResponse:
        captured["url"] = url
        captured["kwargs"] = kwargs
        return FakeResponse(200, json_data={"candles": []})

    monkeypatch.setattr(real_session, "get", fake_get)
    client = OandaClient(
        OandaConfig(
            api_key=DUMMY_SECRET,
            env="practice",
            base_url="https://api-fxpractice.oanda.com",
        ),
        session=real_session,
        sleep_fn=lambda _: None,
    )
    assert client.fetch_m1_day("EUR_USD", date(2026, 12, 10)) == ()
    assert captured["kwargs"]["allow_redirects"] is False
    real_session.close()


def test_download_range_allow_incomplete_permits_today(tmp_path: Path) -> None:
    """allow_incomplete=True overrides the today/future date-range guard."""
    today = date(2026, 12, 13)
    session = FakeSession(
        [
            FakeResponse(
                200,
                json_data={"candles": [_oanda_candle("2026-12-13T00:05:00Z", volume=8)]},
            )
        ]
    )
    client = OandaClient(
        OandaConfig(
            api_key=DUMMY_SECRET,
            env="practice",
            base_url="https://api-fxpractice.oanda.com",
        ),
        session=session,
        sleep_fn=lambda _: None,
    )

    summary = download_range(
        client,
        "EUR_USD",
        today,
        today,
        data_dir=tmp_path,
        allow_incomplete=True,
        today_utc=today,
        delay=0.0,
    )
    assert summary.downloaded_days == 1
    assert summary.total_bars_written == 1


def test_cli_main_all_pairs_and_default_dates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI supports --all-pairs and defaults --end to yesterday UTC, --start to -730d."""
    monkeypatch.setenv("OANDA_API_KEY", DUMMY_SECRET)
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("pairs: [EUR_USD, GBP_USD]\n", encoding="utf-8")
    data_dir = tmp_path / "oanda"
    log_file = tmp_path / "logs" / "oanda_download.log"

    fake_session = FakeSession(
        [
            FakeResponse(200, json_data={"candles": []}),
            FakeResponse(200, json_data={"candles": []}),
        ]
    )
    monkeypatch.setattr(oanda_download.requests, "Session", lambda: fake_session)
    monkeypatch.setattr(oanda_download.time, "sleep", lambda _: None)
    monkeypatch.setattr(oanda_download, "DEFAULT_LOG_PATH", log_file)
    monkeypatch.setattr(oanda_download, "_utc_today", lambda: date(2026, 12, 12))
    monkeypatch.setattr(oanda_download, "DEFAULT_LOOKBACK_DAYS", 0)

    code = main(
        [
            "--config",
            str(cfg_path),
            "--all-pairs",
            "--data-dir",
            str(data_dir),
            "--delay",
            "0.0",
        ]
    )
    assert code == 0
    assert fake_session.closed is True
    out = capsys.readouterr().out
    assert "EUR_USD (2026-12-11 .. 2026-12-11)" in out
    assert "GBP_USD (2026-12-11 .. 2026-12-11)" in out


def test_cli_main_error_logs_sanitized_message_and_returns_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI logs sanitized API failure to log file and exits with code 1 without leaking keys."""
    monkeypatch.setenv("OANDA_API_KEY", DUMMY_SECRET)
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("pairs: [EUR_USD]\n", encoding="utf-8")
    data_dir = tmp_path / "oanda"
    log_file = tmp_path / "logs" / "oanda_download.log"

    fail_session = FakeSession([FakeResponse(401, text=f"Bearer {DUMMY_SECRET}")])
    monkeypatch.setattr(oanda_download.requests, "Session", lambda: fail_session)
    monkeypatch.setattr(oanda_download, "DEFAULT_LOG_PATH", log_file)
    monkeypatch.setattr(oanda_download, "_utc_today", lambda: date(2026, 12, 12))

    err_code = main(
        [
            "--config",
            str(cfg_path),
            "--pair",
            "EUR_USD",
            "--start",
            "2026-12-10",
            "--end",
            "2026-12-10",
            "--data-dir",
            str(data_dir),
        ]
    )
    assert err_code == 1
    captured = capsys.readouterr()
    assert "401" in captured.err
    assert DUMMY_SECRET not in captured.err
    log_text = log_file.read_text(encoding="utf-8")
    assert "401" in log_text
    assert DUMMY_SECRET not in log_text
