"""Historical OANDA v20 M1 Bid/Ask downloader and daily gzipped CSV store."""

from __future__ import annotations

import argparse
import csv
import email.utils
import gzip
import io
import logging
import math
import os
import re
import sys
import time
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Self

import requests
import yaml
from dotenv import load_dotenv

from core.types import Bar

OandaEnv = Literal["practice", "live"]

OANDA_URLS: dict[OandaEnv, str] = {
    "practice": "https://api-fxpractice.oanda.com",
    "live": "https://api-fxtrade.oanda.com",
}

CSV_HEADER: tuple[str, ...] = (
    "open_time_utc",
    "bid_o",
    "bid_h",
    "bid_l",
    "bid_c",
    "ask_o",
    "ask_h",
    "ask_l",
    "ask_c",
    "volume",
)

RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
FAIL_FAST_STATUS_CODES: frozenset[int] = frozenset({400, 401, 403, 404})

DEFAULT_DATA_DIR = Path("data/oanda")
DEFAULT_CONFIG_PATH = Path("config.yaml")
DEFAULT_LOG_PATH = Path("logs/oanda_download.log")
DEFAULT_LOOKBACK_DAYS = 730
DEFAULT_REQUEST_DELAY_SEC = 0.15
DEFAULT_TIMEOUT: tuple[float, float] = (10.0, 30.0)

_PAIR_RE = re.compile(r"^[A-Z0-9]{2,10}_[A-Z0-9]{2,10}$")
_M1_DELTA = timedelta(minutes=1)
_ZERO_OFFSET = timedelta(0)
_REPLACE_ATTEMPTS = 5
_REPLACE_BACKOFF_SEC = 0.05
_REAL_REQUESTS_SESSION = requests.Session

LOGGER = logging.getLogger(__name__)


class CorruptDataError(ValueError):
    """Raised when a daily M1 Bid/Ask CSV.GZ file fails integrity validation."""


class OandaApiError(RuntimeError):
    """Raised when OANDA REST requests fail, without exposing credentials."""


def _require_utc(dt: datetime, field_name: str) -> None:
    """Validate that ``dt`` is timezone-aware UTC (offset 0)."""
    if dt.tzinfo is None or dt.utcoffset() != _ZERO_OFFSET:
        raise ValueError(f"{field_name} must be timezone-aware UTC, got {dt!r}")


def _require_positive_finite(value: float, field_name: str) -> None:
    """Validate that ``value`` is a finite float strictly greater than zero."""
    if not (math.isfinite(value) and value > 0.0):
        raise ValueError(f"{field_name} must be finite and > 0, got {value!r}")


@dataclass(frozen=True, slots=True)
class M1BidAskBar:
    """One completed M1 candle carrying full Bid and Ask OHLC plus tick volume."""

    open_time_utc: datetime
    close_time_utc: datetime
    bid_o: float
    bid_h: float
    bid_l: float
    bid_c: float
    ask_o: float
    ask_h: float
    ask_l: float
    ask_c: float
    volume: int

    def __post_init__(self) -> None:
        _require_utc(self.open_time_utc, "open_time_utc")
        _require_utc(self.close_time_utc, "close_time_utc")
        if self.close_time_utc - self.open_time_utc != _M1_DELTA:
            raise ValueError(
                "close_time_utc must equal open_time_utc + 1 minute"
            )
        for name, val in (
            ("bid_o", self.bid_o),
            ("bid_h", self.bid_h),
            ("bid_l", self.bid_l),
            ("bid_c", self.bid_c),
            ("ask_o", self.ask_o),
            ("ask_h", self.ask_h),
            ("ask_l", self.ask_l),
            ("ask_c", self.ask_c),
        ):
            _require_positive_finite(val, name)
        if not (self.bid_h >= max(self.bid_o, self.bid_c)):
            raise ValueError("bid_h must be >= max(bid_o, bid_c)")
        if not (self.bid_l <= min(self.bid_o, self.bid_c)):
            raise ValueError("bid_l must be <= min(bid_o, bid_c)")
        if not (self.ask_h >= max(self.ask_o, self.ask_c)):
            raise ValueError("ask_h must be >= max(ask_o, ask_c)")
        if not (self.ask_l <= min(self.ask_o, self.ask_c)):
            raise ValueError("ask_l must be <= min(ask_o, ask_c)")
        if (
            isinstance(self.volume, bool)
            or not isinstance(self.volume, int)
            or self.volume < 0
        ):
            raise ValueError(f"volume must be a non-negative int, got {self.volume!r}")

    @property
    def spread(self) -> float:
        """Return closing Bid/Ask spread (ask_c - bid_c)."""
        return self.ask_c - self.bid_c

    def to_bid_bar(self) -> Bar:
        """Convert to canonical Bid-only ``core.types.Bar``."""
        return Bar(
            open_time_utc=self.open_time_utc,
            close_time_utc=self.close_time_utc,
            open=self.bid_o,
            high=self.bid_h,
            low=self.bid_l,
            close=self.bid_c,
            volume=self.volume,
        )


@dataclass(frozen=True, slots=True)
class OandaConfig:
    """Validated OANDA v20 credentials and base endpoint configuration."""

    api_key: str = field(repr=False)
    env: OandaEnv
    base_url: str


@dataclass(frozen=True, slots=True)
class DownloadSummary:
    """Outcome counters for a pair's historical M1 download run."""

    pair: str
    start_date: date
    end_date: date
    downloaded_days: int
    skipped_existing: int
    empty_days: int
    corrupt_redownloaded: int
    total_bars_written: int


def validate_pair(pair: str) -> str:
    """Ensure ``pair`` is a safe uppercase OANDA instrument code like ``EUR_USD``."""
    if not isinstance(pair, str) or not _PAIR_RE.fullmatch(pair):
        raise ValueError(
            f"Invalid OANDA instrument pair {pair!r}; expected format like 'EUR_USD'"
        )
    return pair


def load_oanda_config(
    *,
    dotenv_path: Path | None = None,
    load_env: bool = True,
) -> OandaConfig:
    """Load OANDA credentials from environment (via python-dotenv) without leaking secrets."""
    if load_env:
        if dotenv_path is not None:
            load_dotenv(dotenv_path=dotenv_path)
        else:
            load_dotenv()

    api_key = os.environ.get("OANDA_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "Missing required OANDA_API_KEY environment variable. "
            "Set it in .env or the environment."
        )

    raw_env = os.environ.get("OANDA_ENV")
    if raw_env is None:
        env: OandaEnv = "practice"
    else:
        normalized = raw_env.strip().lower()
        if normalized not in OANDA_URLS:
            raise ValueError(
                f"Invalid OANDA_ENV={raw_env!r}; expected 'practice' or 'live'"
            )
        env = normalized  # type: ignore[assignment]

    return OandaConfig(api_key=api_key, env=env, base_url=OANDA_URLS[env])


def daily_file_path(data_dir: Path, pair: str, day: date) -> Path:
    """Return validated ``<data_dir>/<PAIR>/M1/<YYYY-MM-DD>.csv.gz`` path."""
    clean_pair = validate_pair(pair)
    if isinstance(day, datetime) or not isinstance(day, date):
        raise TypeError(f"day must be a datetime.date, got {day!r}")
    root = Path(data_dir)
    target = root / clean_pair / "M1" / f"{day.isoformat()}.csv.gz"
    if not target.resolve().is_relative_to(root.resolve()):
        raise ValueError("Resolved daily file path escapes data_dir")
    return target


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc_iso(raw_ts: Any, *, require_zero_offset: bool = False) -> datetime:
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        raise ValueError(f"Empty or non-string timestamp: {raw_ts!r}")
    dt = datetime.fromisoformat(raw_ts.strip())
    if dt.tzinfo is None:
        raise ValueError(f"Timestamp must include UTC timezone info: {raw_ts!r}")
    if require_zero_offset and dt.utcoffset() != _ZERO_OFFSET:
        raise ValueError(f"Timestamp must have UTC offset 0: {raw_ts!r}")
    return dt.astimezone(UTC)


def _parse_positive_finite_float(raw: Any, field_name: str) -> float:
    if isinstance(raw, bool):
        raise TypeError(f"Invalid boolean for {field_name}")
    value = float(raw)
    _require_positive_finite(value, field_name)
    return value


def _parse_non_negative_int(raw: Any, field_name: str) -> int:
    if isinstance(raw, bool):
        raise TypeError(f"Invalid boolean for {field_name}")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        if not raw.isdigit():
            raise ValueError(f"Invalid integer string for {field_name}: {raw!r}")
        value = int(raw)
    else:
        raise TypeError(f"Invalid type for {field_name}: {raw!r}")
    if value < 0:
        raise ValueError(f"{field_name} must be >= 0, got {value!r}")
    return value


def _parse_ohlc_side(
    raw_side: Mapping[str, Any],
    prefix: str,
) -> tuple[float, float, float, float]:
    return (
        _parse_positive_finite_float(raw_side["o"], f"{prefix}_o"),
        _parse_positive_finite_float(raw_side["h"], f"{prefix}_h"),
        _parse_positive_finite_float(raw_side["l"], f"{prefix}_l"),
        _parse_positive_finite_float(raw_side["c"], f"{prefix}_c"),
    )


def parse_oanda_candles(
    payload: Mapping[str, Any],
    day: date,
) -> tuple[M1BidAskBar, ...]:
    """Parse OANDA ``price=BA`` M1 candles strictly within ``[day, day+1)`` UTC."""
    if not isinstance(payload, Mapping) or not isinstance(payload.get("candles"), list):
        raise OandaApiError(
            f"Malformed OANDA candles payload for {day.isoformat()}"
        )

    day_start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    next_day_start = day_start + timedelta(days=1)

    by_open: dict[datetime, M1BidAskBar] = {}
    for candle in payload["candles"]:
        if not isinstance(candle, Mapping):
            raise OandaApiError(
                f"Malformed candle entry in OANDA response for {day.isoformat()}"
            )
        if candle.get("complete") is not True:
            continue
        bid_raw = candle.get("bid")
        ask_raw = candle.get("ask")
        if not isinstance(bid_raw, Mapping) or not isinstance(ask_raw, Mapping):
            continue

        try:
            open_time = _parse_utc_iso(candle.get("time"))
            if not (day_start <= open_time < next_day_start):
                continue
            if open_time in by_open:
                continue

            bid_o, bid_h, bid_l, bid_c = _parse_ohlc_side(bid_raw, "bid")
            ask_o, ask_h, ask_l, ask_c = _parse_ohlc_side(ask_raw, "ask")
            volume = _parse_non_negative_int(candle.get("volume"), "volume")
            bar = M1BidAskBar(
                open_time_utc=open_time,
                close_time_utc=open_time + _M1_DELTA,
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
        except (KeyError, TypeError, ValueError) as exc:
            raise OandaApiError(
                f"Malformed complete candle in OANDA response for {day.isoformat()}: "
                f"{type(exc).__name__}"
            ) from None

        by_open[open_time] = bar

    return tuple(by_open[ts] for ts in sorted(by_open))


def _parse_retry_after(header_val: str | None) -> float | None:
    if not header_val:
        return None
    stripped = header_val.strip()
    try:
        seconds = float(stripped)
    except ValueError:
        try:
            retry_dt = email.utils.parsedate_to_datetime(stripped)
        except (TypeError, ValueError):
            return None
        if retry_dt.tzinfo is None:
            retry_dt = retry_dt.replace(tzinfo=UTC)
        else:
            retry_dt = retry_dt.astimezone(UTC)
        return max(0.0, (retry_dt - datetime.now(UTC)).total_seconds())

    if math.isfinite(seconds) and seconds >= 0.0:
        return seconds
    return None


class OandaClient:
    """OANDA v20 REST client for fetching single-day M1 Bid/Ask candles."""

    def __init__(
        self,
        config: OandaConfig,
        *,
        session: Any | None = None,
        max_retries: int = 4,
        backoff_base: float = 1.0,
        timeout: float | tuple[float, float] = DEFAULT_TIMEOUT,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if max_retries < 0:
            raise ValueError(f"max_retries must be >= 0, got {max_retries!r}")
        if backoff_base < 0:
            raise ValueError(f"backoff_base must be >= 0, got {backoff_base!r}")
        self._config = config
        self._owns_session = session is None
        self._session = requests.Session() if session is None else session
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._timeout = timeout
        self._sleep_fn = sleep_fn

    def __repr__(self) -> str:
        return (
            f"OandaClient(env={self._config.env!r}, "
            f"base_url={self._config.base_url!r})"
        )

    @classmethod
    def from_env(
        cls,
        *,
        dotenv_path: Path | None = None,
        load_env: bool = True,
        session: Any | None = None,
        max_retries: int = 4,
        backoff_base: float = 1.0,
        timeout: float | tuple[float, float] = DEFAULT_TIMEOUT,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> OandaClient:
        """Build an ``OandaClient`` from environment variables / ``.env``."""
        config = load_oanda_config(dotenv_path=dotenv_path, load_env=load_env)
        return cls(
            config,
            session=session,
            max_retries=max_retries,
            backoff_base=backoff_base,
            timeout=timeout,
            sleep_fn=sleep_fn,
        )

    def close(self) -> None:
        """Close the internally owned HTTP session, if any."""
        if self._owns_session and hasattr(self._session, "close"):
            self._session.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()

    def fetch_m1_day(self, pair: str, day: date) -> tuple[M1BidAskBar, ...]:
        """Fetch completed M1 Bid/Ask candles for one UTC calendar day."""
        clean_pair = validate_pair(pair)
        if isinstance(day, datetime) or not isinstance(day, date):
            raise TypeError(f"day must be a datetime.date, got {day!r}")

        next_day = day + timedelta(days=1)
        url = f"{self._config.base_url}/v3/instruments/{clean_pair}/candles"
        params = {
            "granularity": "M1",
            "price": "BA",
            "from": f"{day.isoformat()}T00:00:00Z",
            "to": f"{next_day.isoformat()}T00:00:00Z",
            "includeFirst": "true",
        }
        payload = self._request_json(url, params=params, pair=clean_pair, day=day)
        return parse_oanda_candles(payload, day)

    def _request_json(
        self,
        url: str,
        *,
        params: dict[str, str],
        pair: str,
        day: date,
    ) -> Mapping[str, Any]:
        headers = {
            "Authorization": f"Bearer {self._config.api_key}",
            "Accept": "application/json",
            "Accept-Datetime-Format": "RFC3339",
        }
        req_kwargs: dict[str, Any] = {
            "params": params,
            "headers": headers,
            "timeout": self._timeout,
        }
        if isinstance(self._session, _REAL_REQUESTS_SESSION):
            req_kwargs["allow_redirects"] = False

        for attempt in range(self._max_retries + 1):
            try:
                response = self._session.get(url, **req_kwargs)
            except requests.RequestException as exc:
                if attempt >= self._max_retries:
                    raise OandaApiError(
                        f"OANDA request failed after {self._max_retries + 1} attempts "
                        f"for {pair} on {day.isoformat()} ({type(exc).__name__})"
                    ) from None
                self._sleep_fn(self._backoff_base * (2**attempt))
                continue

            status = int(response.status_code)
            if status == 200:
                try:
                    data = response.json()
                except ValueError:
                    raise OandaApiError(
                        f"OANDA returned invalid JSON (HTTP 200) for {pair} "
                        f"on {day.isoformat()}"
                    ) from None
                if not isinstance(data, Mapping):
                    raise OandaApiError(
                        f"OANDA returned unexpected JSON structure for {pair} "
                        f"on {day.isoformat()}"
                    )
                return data

            if status in FAIL_FAST_STATUS_CODES:
                raise OandaApiError(
                    f"OANDA API error HTTP {status} for {pair} on {day.isoformat()}"
                )

            if status in RETRYABLE_STATUS_CODES:
                if attempt >= self._max_retries:
                    raise OandaApiError(
                        f"OANDA API error HTTP {status} after "
                        f"{self._max_retries + 1} attempts for {pair} on {day.isoformat()}"
                    )
                resp_headers = getattr(response, "headers", None) or {}
                retry_after = _parse_retry_after(resp_headers.get("Retry-After"))
                delay = (
                    retry_after
                    if retry_after is not None
                    else self._backoff_base * (2**attempt)
                )
                self._sleep_fn(delay)
                continue

            raise OandaApiError(
                f"OANDA API error HTTP {status} for {pair} on {day.isoformat()}"
            )

        raise OandaApiError(  # pragma: no cover - defensive fallback
            f"OANDA request exhausted retries for {pair} on {day.isoformat()}"
        )


def _replace_with_retry(
    src: Path,
    dst: Path,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Atomically replace ``dst`` with ``src``, retrying Windows PermissionError."""
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt >= _REPLACE_ATTEMPTS - 1:
                raise
            sleep_fn(_REPLACE_BACKOFF_SEC * (attempt + 1))


def write_daily_file(
    path: Path,
    bars: Sequence[M1BidAskBar],
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Atomically write a daily ``.csv.gz`` file via ``<target>.tmp`` + ``os.replace``."""
    prev_open: datetime | None = None
    for bar in bars:
        if prev_open is not None and bar.open_time_utc <= prev_open:
            raise ValueError(
                "bars must have strictly monotonically increasing open_time_utc"
            )
        prev_open = bar.open_time_utc

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    try:
        with open(tmp_path, "wb") as raw_file:
            with (
                gzip.GzipFile(fileobj=raw_file, mode="wb", mtime=0) as gz_file,
                io.TextIOWrapper(gz_file, encoding="utf-8", newline="") as text_file,
            ):
                writer = csv.writer(text_file, lineterminator="\n")
                writer.writerow(CSV_HEADER)
                for bar in bars:
                    writer.writerow(
                        (
                            _format_utc_iso(bar.open_time_utc),
                            bar.bid_o,
                            bar.bid_h,
                            bar.bid_l,
                            bar.bid_c,
                            bar.ask_o,
                            bar.ask_h,
                            bar.ask_l,
                            bar.ask_c,
                            bar.volume,
                        )
                    )
                text_file.flush()
            raw_file.flush()
            os.fsync(raw_file.fileno())
        _replace_with_retry(tmp_path, path, sleep_fn=sleep_fn)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def load_daily_file(path: Path) -> tuple[M1BidAskBar, ...]:
    """Load and validate a daily ``.csv.gz`` file, raising ``CorruptDataError`` on failure."""
    if not path.exists():
        raise FileNotFoundError(path)
    if path.is_dir():
        raise CorruptDataError(f"Expected file but found directory: {path}")

    bars: list[M1BidAskBar] = []
    prev_open: datetime | None = None
    try:
        with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
            reader = csv.reader(fh)
            header = next(reader, None)
            if header is None:
                raise CorruptDataError(f"Missing CSV header in {path}")
            if tuple(header) != CSV_HEADER:
                raise CorruptDataError(f"Invalid CSV header in {path}: {header!r}")

            for row_num, row in enumerate(reader, start=2):
                if len(row) != len(CSV_HEADER):
                    raise ValueError(
                        f"Row {row_num} has {len(row)} columns, expected {len(CSV_HEADER)}"
                    )
                open_time = _parse_utc_iso(row[0], require_zero_offset=True)
                if prev_open is not None and open_time <= prev_open:
                    raise ValueError(
                        f"Row {row_num} timestamp {row[0]} is not strictly increasing"
                    )
                prev_open = open_time

                bid_o = _parse_positive_finite_float(row[1], "bid_o")
                bid_h = _parse_positive_finite_float(row[2], "bid_h")
                bid_l = _parse_positive_finite_float(row[3], "bid_l")
                bid_c = _parse_positive_finite_float(row[4], "bid_c")
                ask_o = _parse_positive_finite_float(row[5], "ask_o")
                ask_h = _parse_positive_finite_float(row[6], "ask_h")
                ask_l = _parse_positive_finite_float(row[7], "ask_l")
                ask_c = _parse_positive_finite_float(row[8], "ask_c")
                volume = _parse_non_negative_int(row[9], "volume")

                bars.append(
                    M1BidAskBar(
                        open_time_utc=open_time,
                        close_time_utc=open_time + _M1_DELTA,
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
                )
    except CorruptDataError:
        raise
    except (
        OSError,
        EOFError,
        zlib.error,
        UnicodeDecodeError,
        csv.Error,
        TypeError,
        ValueError,
    ) as exc:
        raise CorruptDataError(f"Corrupt daily file {path}: {exc}") from exc

    return tuple(bars)


def _iter_dates(start_date: date, end_date: date) -> list[date]:
    if isinstance(start_date, datetime) or not isinstance(start_date, date):
        raise TypeError(f"start_date must be a datetime.date, got {start_date!r}")
    if isinstance(end_date, datetime) or not isinstance(end_date, date):
        raise TypeError(f"end_date must be a datetime.date, got {end_date!r}")
    if start_date > end_date:
        raise ValueError(
            f"start_date ({start_date.isoformat()}) must be <= end_date ({end_date.isoformat()})"
        )
    total_days = (end_date - start_date).days + 1
    return [start_date + timedelta(days=offset) for offset in range(total_days)]


def load_date_range(
    data_dir: Path,
    pair: str,
    start_date: date,
    end_date: date,
    *,
    logger: logging.Logger | None = None,
) -> tuple[tuple[M1BidAskBar, ...], tuple[Path, ...]]:
    """Load existing daily files in ``[start_date, end_date]``, logging/skipping corrupt ones."""
    clean_pair = validate_pair(pair)
    active_logger = LOGGER if logger is None else logger
    bars: list[M1BidAskBar] = []
    corrupt_files: list[Path] = []

    for day in _iter_dates(start_date, end_date):
        path = daily_file_path(data_dir, clean_pair, day)
        if not path.exists():
            continue
        try:
            day_bars = load_daily_file(path)
        except CorruptDataError as exc:
            active_logger.error("Skipping corrupt daily file %s: %s", path, exc)
            corrupt_files.append(path)
            continue
        bars.extend(day_bars)

    return tuple(bars), tuple(corrupt_files)


def _utc_today() -> date:
    return datetime.now(UTC).date()


def download_range(
    client: OandaClient,
    pair: str,
    start_date: date,
    end_date: date,
    data_dir: Path = DEFAULT_DATA_DIR,
    *,
    force: bool = False,
    delay: float = DEFAULT_REQUEST_DELAY_SEC,
    allow_incomplete: bool = False,
    today_utc: date | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    logger: logging.Logger | None = None,
    progress_fn: Callable[[str], None] | None = None,
) -> DownloadSummary:
    """Download completed past UTC calendar days into resumable daily ``.csv.gz`` files."""
    clean_pair = validate_pair(pair)
    if delay < 0:
        raise ValueError(f"delay must be >= 0, got {delay!r}")

    days = _iter_dates(start_date, end_date)
    effective_today = _utc_today() if today_utc is None else today_utc
    if not allow_incomplete and end_date >= effective_today:
        max_completed = effective_today - timedelta(days=1)
        raise ValueError(
            f"Refusing to download incomplete or future UTC date >= {effective_today.isoformat()}; "
            f"latest completed UTC date is {max_completed.isoformat()}"
        )

    active_logger = LOGGER if logger is None else logger
    downloaded_days = 0
    skipped_existing = 0
    empty_days = 0
    corrupt_redownloaded = 0
    total_bars_written = 0
    made_http_request = False

    for idx, day in enumerate(days, start=1):
        target = daily_file_path(data_dir, clean_pair, day)
        was_corrupt = False

        if target.exists() and not force:
            try:
                load_daily_file(target)
            except CorruptDataError as exc:
                active_logger.warning(
                    "Corrupt daily file %s (%s); re-downloading",
                    target,
                    exc,
                )
                was_corrupt = True
            else:
                skipped_existing += 1
                continue

        if made_http_request and delay > 0:
            sleep_fn(delay)

        bars = client.fetch_m1_day(clean_pair, day)
        made_http_request = True
        write_daily_file(target, bars, sleep_fn=sleep_fn)

        if was_corrupt:
            corrupt_redownloaded += 1
        else:
            downloaded_days += 1

        if not bars:
            empty_days += 1
        total_bars_written += len(bars)

        if progress_fn is not None:
            status_tag = "repaired" if was_corrupt else "downloaded"
            progress_fn(
                f"[{idx}/{len(days)}] {clean_pair} {day.isoformat()}: "
                f"{status_tag} {len(bars)} bars"
            )

    return DownloadSummary(
        pair=clean_pair,
        start_date=start_date,
        end_date=end_date,
        downloaded_days=downloaded_days,
        skipped_existing=skipped_existing,
        empty_days=empty_days,
        corrupt_redownloaded=corrupt_redownloaded,
        total_bars_written=total_bars_written,
    )


def load_pairs_from_config(config_path: Path = DEFAULT_CONFIG_PATH) -> tuple[str, ...]:
    """Load and validate the configured instrument list from ``config.yaml``."""
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise TypeError(f"Expected mapping in config file: {config_path}")
    raw_pairs = raw.get("pairs")
    if not isinstance(raw_pairs, list) or not raw_pairs:
        raise ValueError(f"Config 'pairs' must be a non-empty list in {config_path}")
    return tuple(validate_pair(str(p)) for p in raw_pairs)


def _parse_cli_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Invalid YYYY-MM-DD date {raw!r}"
        ) from exc


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Download historical OANDA v20 M1 Bid/Ask daily CSV.GZ files."
    )
    pair_group = parser.add_mutually_exclusive_group()
    pair_group.add_argument(
        "--pair",
        action="append",
        default=None,
        help="Instrument pair to download (repeatable). Defaults to first pair in config.yaml.",
    )
    pair_group.add_argument(
        "--all-pairs",
        action="store_true",
        help="Download all pairs listed in config.yaml.",
    )
    parser.add_argument(
        "--start",
        type=_parse_cli_date,
        default=None,
        help="Inclusive UTC start date (YYYY-MM-DD). Defaults to 730 days before --end.",
    )
    parser.add_argument(
        "--end",
        type=_parse_cli_date,
        default=None,
        help="Inclusive UTC end date (YYYY-MM-DD). Defaults to yesterday UTC.",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=DEFAULT_DATA_DIR,
        help="Root directory for daily OANDA files (default: data/oanda).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="Path to config.yaml (default: config.yaml).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download existing valid daily files.",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_REQUEST_DELAY_SEC,
        help="Polite delay in seconds between HTTP requests (default: 0.15).",
    )
    return parser


def _attach_file_logger(log_path: Path) -> tuple[logging.Logger, logging.Handler]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("execution.oanda_download.cli")
    logger.setLevel(logging.INFO)
    logger.propagate = True
    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setLevel(logging.WARNING)
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    )
    logger.addHandler(handler)
    return logger, handler


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``python -m execution.oanda_download``."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.delay < 0:
        parser.error("--delay must be >= 0")

    today = _utc_today()
    end_date = today - timedelta(days=1) if args.end is None else args.end
    start_date = (
        end_date - timedelta(days=DEFAULT_LOOKBACK_DAYS)
        if args.start is None
        else args.start
    )

    logger, file_handler = _attach_file_logger(DEFAULT_LOG_PATH)
    try:
        config_pairs = load_pairs_from_config(args.config)
        if args.all_pairs:
            pairs = config_pairs
        elif args.pair:
            pairs = tuple(dict.fromkeys(validate_pair(p) for p in args.pair))
        else:
            pairs = (config_pairs[0],)

        with OandaClient.from_env() as client:
            for pair in pairs:
                summary = download_range(
                    client,
                    pair,
                    start_date,
                    end_date,
                    data_dir=args.data_dir,
                    force=args.force,
                    delay=args.delay,
                    today_utc=today,
                    logger=logger,
                    progress_fn=print,
                )
                print(
                    f"Summary {summary.pair} ({summary.start_date.isoformat()} .. "
                    f"{summary.end_date.isoformat()}): "
                    f"downloaded={summary.downloaded_days}, "
                    f"skipped={summary.skipped_existing}, "
                    f"empty={summary.empty_days}, "
                    f"corrupt_redownloaded={summary.corrupt_redownloaded}, "
                    f"bars_written={summary.total_bars_written}"
                )
        return 0
    except (OandaApiError, RuntimeError, ValueError, OSError) as exc:
        logger.error("OANDA download aborted: %s", exc)
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        logger.removeHandler(file_handler)
        file_handler.close()


__all__ = [
    "CSV_HEADER",
    "OANDA_URLS",
    "CorruptDataError",
    "DownloadSummary",
    "M1BidAskBar",
    "OandaApiError",
    "OandaClient",
    "OandaConfig",
    "OandaEnv",
    "daily_file_path",
    "download_range",
    "load_daily_file",
    "load_date_range",
    "load_oanda_config",
    "load_pairs_from_config",
    "main",
    "parse_oanda_candles",
    "validate_pair",
    "write_daily_file",
]

if __name__ == "__main__":
    raise SystemExit(main())
