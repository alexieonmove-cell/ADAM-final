"""Live OANDA v20 M1 Bid/Ask polling feed, bootstrapper, and Snapshot builder."""

from __future__ import annotations

import email.utils
import logging
import math
import os
import re
import time
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Self

import requests
import yaml

from core.types import Mode, Snapshot
from execution.oanda_download import (
    DEFAULT_CONFIG_PATH,
    FAIL_FAST_STATUS_CODES,
    OANDA_URLS,
    RETRYABLE_STATUS_CODES,
    M1BidAskBar,
    OandaApiError,
    OandaConfig,
    OandaEnv,
    load_date_range,
    load_oanda_config,
    parse_oanda_candles,
    validate_pair,
)

DEFAULT_REQUEST_TIMEOUT: float = 10.0
DEFAULT_SETTLE_SECONDS: float = 2.0
DEFAULT_MAX_STALE_SECONDS: float = 180.0
OANDA_MAX_COUNT: int = 5000
MAX_CANDLES_PER_REQUEST: int = OANDA_MAX_COUNT

_MINUTES_PER_DAY = 1440
_M1_DELTA = timedelta(minutes=1)
_ZERO_OFFSET = timedelta(0)
_SEED_LOOKBACK_DAYS = 14
_SEED_MAX_STALE_GAP = timedelta(days=7)
_MAX_BACKWARD_CHUNKS = 20
_MAX_FORWARD_PAGES = 50
_WEEKEND_DURATION = timedelta(hours=49)  # Fri 21:00 UTC -> Sun 22:00 UTC
_FALLBACK_DAY = date(1970, 1, 1)
_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_MAX_ERROR_MESSAGE_LEN = 200

LOGGER = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _require_utc(dt: datetime, field_name: str) -> datetime:
    if (
        not isinstance(dt, datetime)
        or dt.tzinfo is None
        or dt.utcoffset() != _ZERO_OFFSET
    ):
        raise ValueError(f"{field_name} must be a timezone-aware UTC datetime, got {dt!r}")
    return dt.astimezone(UTC)


def _require_positive_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field_name} must be an integer > 0, got {value!r}")
    return value


def _require_non_negative_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be an integer >= 0, got {value!r}")
    return value


def _require_positive_finite(value: Any, field_name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0.0
    ):
        raise ValueError(f"{field_name} must be finite and > 0, got {value!r}")
    return float(value)


def _require_non_negative_finite(value: Any, field_name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0.0
    ):
        raise ValueError(f"{field_name} must be finite and >= 0, got {value!r}")
    return float(value)


def _validate_timeout(
    timeout: float | tuple[float, float],
) -> float | tuple[float, float]:
    if isinstance(timeout, tuple):
        if len(timeout) != 2:
            raise ValueError(f"timeout tuple must have length 2, got {timeout!r}")
        return (
            _require_positive_finite(timeout[0], "timeout[0]"),
            _require_positive_finite(timeout[1], "timeout[1]"),
        )
    return _require_positive_finite(timeout, "timeout")


def _validate_account_id(account_id: str) -> str:
    if not isinstance(account_id, str) or not _ACCOUNT_ID_RE.fullmatch(account_id):
        raise ValueError(
            "Invalid account_id format; expected 1-64 alphanumeric/hyphen characters"
        )
    return account_id


def _validate_tf_minutes(tf_minutes: int) -> int:
    clean_tf = _require_positive_int(tf_minutes, "tf_minutes")
    if _MINUTES_PER_DAY % clean_tf != 0:
        raise ValueError(
            f"tf_minutes must evenly divide 1440, got {tf_minutes!r}"
        )
    return clean_tf


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _floor_to_minute(dt: datetime) -> datetime:
    return dt.astimezone(UTC).replace(second=0, microsecond=0)


def _safe_to_utc(target_utc: datetime, now_utc: datetime) -> datetime:
    safe_cap = _floor_to_minute(now_utc) - _M1_DELTA
    return target_utc if target_utc <= safe_cap else safe_cap


def _is_future_time_error(exc: OandaApiError) -> bool:
    msg = str(exc).lower()
    return "http 400" in msg and "in the future" in msg


def _extract_oanda_error_message(response: Any, secret: str) -> str:
    try:
        body = response.json()
    except Exception:
        return ""
    if not isinstance(body, Mapping):
        return ""
    raw = body.get("errorMessage")
    if not isinstance(raw, str):
        return ""
    cleaned = _CONTROL_CHARS_RE.sub(" ", raw).strip()
    if not cleaned:
        return ""
    if secret:
        cleaned = cleaned.replace(secret, "[REDACTED]")
    if "bearer " in cleaned.lower():
        cleaned = re.sub(r"(?i)bearer\s+\S+", "Bearer [REDACTED]", cleaned)
    if len(cleaned) > _MAX_ERROR_MESSAGE_LEN:
        cleaned = cleaned[:_MAX_ERROR_MESSAGE_LEN]
    return cleaned


def default_tick_and_pip(pair: str) -> tuple[float, float]:
    """Return default ``(tick_size, pip_size)`` for an OANDA instrument pair."""
    clean_pair = validate_pair(pair)
    _, quote = clean_pair.split("_", 1)
    if quote == "JPY":
        return (0.001, 0.01)
    return (0.00001, 0.0001)


def load_strategy_config(config_path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    """Load and validate strategy YAML configuration from ``config_path``."""
    path = Path(config_path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise TypeError(f"Expected mapping in config file: {path}")
    return dict(raw)


def compute_required_m1_bars(
    strategy_config: Mapping[str, Any],
    *,
    safety_margin_bars: int | None = None,
) -> int:
    """Compute minimum closed M1 bars required for configured Scalp/Swing windows."""
    if not isinstance(strategy_config, Mapping):
        raise TypeError("strategy_config must be a mapping")

    profile_cfg = strategy_config.get("profile")
    poc_migration_bars = 0
    if isinstance(profile_cfg, Mapping) and "poc_migration_bars" in profile_cfg:
        poc_migration_bars = _require_non_negative_int(
            profile_cfg["poc_migration_bars"],
            "profile.poc_migration_bars",
        )

    window_terms: list[int] = []
    accept_terms: list[int] = []
    decision_tfs: list[int] = []

    for mode_name in ("scalp", "swing"):
        mode_cfg = strategy_config.get(mode_name)
        if not isinstance(mode_cfg, Mapping):
            continue
        if not bool(mode_cfg.get("enabled", True)):
            continue
        decision_tf = _require_positive_int(
            mode_cfg["decision_tf_min"],
            f"{mode_name}.decision_tf_min",
        )
        window_bars = _require_positive_int(
            mode_cfg["window_bars"],
            f"{mode_name}.window_bars",
        )
        accept_tf = _require_positive_int(
            mode_cfg["accept_tf_min"],
            f"{mode_name}.accept_tf_min",
        )
        accept_closes = _require_positive_int(
            mode_cfg.get("accept_closes", 2),
            f"{mode_name}.accept_closes",
        )
        window_terms.append(window_bars * decision_tf)
        accept_terms.append(accept_closes * accept_tf)
        decision_tfs.append(decision_tf)

    if not window_terms:
        raise ValueError(
            "At least one mode ('scalp' or 'swing') must be enabled in strategy_config"
        )

    base_m1 = max(max(window_terms), max(accept_terms))
    if safety_margin_bars is not None:
        margin = _require_non_negative_int(safety_margin_bars, "safety_margin_bars")
    else:
        max_tf = max(decision_tfs)
        poc_extra = poc_migration_bars * max_tf
        margin = max(poc_extra + max_tf, math.ceil(base_m1 / 15))
    return base_m1 + margin


def parse_oanda_candles_multi_day(
    payload: Mapping[str, Any],
) -> tuple[M1BidAskBar, ...]:
    """Parse OANDA ``price=BA`` candles spanning arbitrary UTC days via ``parse_oanda_candles``."""
    if not isinstance(payload, Mapping) or not isinstance(payload.get("candles"), list):
        return parse_oanda_candles(payload, _FALLBACK_DAY)

    candles = payload["candles"]
    if not candles:
        return parse_oanda_candles(payload, _FALLBACK_DAY)

    grouped: dict[date, list[Mapping[str, Any]]] = {}
    for candle in candles:
        if not isinstance(candle, Mapping):
            return parse_oanda_candles({"candles": [candle]}, _FALLBACK_DAY)
        if candle.get("complete") is not True:
            continue
        if not isinstance(candle.get("bid"), Mapping) or not isinstance(
            candle.get("ask"), Mapping
        ):
            continue

        raw_time = candle.get("time")
        try:
            if not isinstance(raw_time, str) or not raw_time.strip():
                raise ValueError("missing timestamp")
            dt = datetime.fromisoformat(raw_time.strip())
            if dt.tzinfo is None:
                raise ValueError("naive timestamp")
            candle_day = dt.astimezone(UTC).date()
        except ValueError:
            return parse_oanda_candles({"candles": [candle]}, _FALLBACK_DAY)

        grouped.setdefault(candle_day, []).append(candle)

    bars: list[M1BidAskBar] = []
    for day in sorted(grouped):
        bars.extend(parse_oanda_candles({"candles": grouped[day]}, day))
    return tuple(bars)


def is_fx_market_closed_utc(now_utc: datetime) -> bool:
    """Return True during the FX weekend closure (Friday 21:00 UTC .. Sunday 22:00 UTC)."""
    utc_dt = _require_utc(now_utc, "now_utc")
    weekday = utc_dt.weekday()
    if weekday == 5:
        return True
    if weekday == 4:
        return (utc_dt.hour, utc_dt.minute, utc_dt.second, utc_dt.microsecond) >= (
            21,
            0,
            0,
            0,
        )
    if weekday == 6:
        return (utc_dt.hour, utc_dt.minute, utc_dt.second, utc_dt.microsecond) < (
            22,
            0,
            0,
            0,
        )
    return False


def _active_market_seconds_between(start_utc: datetime, end_utc: datetime) -> float:
    """Return active FX market seconds in ``[start_utc, end_utc]`` excluding Fri 21:00..Sun 22:00 UTC."""
    if end_utc <= start_utc:
        return 0.0

    total_seconds = (end_utc - start_utc).total_seconds()
    monday_midnight = start_utc.replace(
        hour=0, minute=0, second=0, microsecond=0
    ) - timedelta(days=start_utc.weekday())
    closure_start = monday_midnight + timedelta(days=4, hours=21)

    closed_seconds = 0.0
    while closure_start < end_utc:
        closure_end = closure_start + _WEEKEND_DURATION
        overlap_start = max(start_utc, closure_start)
        overlap_end = min(end_utc, closure_end)
        if overlap_end > overlap_start:
            closed_seconds += (overlap_end - overlap_start).total_seconds()
        closure_start += timedelta(days=7)

    return max(0.0, total_seconds - closed_seconds)


def next_decision_close_utc(now_utc: datetime, tf_minutes: int) -> datetime:
    """Return the exact next strict 00:00 UTC-aligned bar close strictly after ``now_utc``."""
    utc_dt = _require_utc(now_utc, "now_utc")
    clean_tf = _validate_tf_minutes(tf_minutes)
    day_start = datetime(utc_dt.year, utc_dt.month, utc_dt.day, tzinfo=UTC)
    tf_delta = timedelta(minutes=clean_tf)
    bucket_idx = int((utc_dt - day_start) // tf_delta)
    return day_start + (bucket_idx + 1) * tf_delta


def seconds_until_next_close(
    now_utc: datetime,
    tf_minutes: int,
    settle_seconds: float = DEFAULT_SETTLE_SECONDS,
) -> float:
    """Return seconds from ``now_utc`` until ``next_decision_close_utc + settle_seconds``."""
    utc_dt = _require_utc(now_utc, "now_utc")
    clean_settle = _require_non_negative_finite(settle_seconds, "settle_seconds")
    target = next_decision_close_utc(utc_dt, tf_minutes) + timedelta(
        seconds=clean_settle
    )
    return (target - utc_dt).total_seconds()


def _parse_retry_after(
    header_val: str | None,
    *,
    clock_fn: Callable[[], datetime],
) -> float | None:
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
        now_utc = _require_utc(clock_fn(), "clock_fn()")
        return max(0.0, (retry_dt - now_utc).total_seconds())

    if math.isfinite(seconds) and seconds >= 0.0:
        return seconds
    return None


def _extract_live_spread(payload: Mapping[str, Any], pair: str) -> float | None:
    prices = payload.get("prices")
    if not isinstance(prices, list):
        return None
    for entry in prices:
        if not isinstance(entry, Mapping):
            continue
        if entry.get("instrument") not in (None, pair):
            continue
        best_bid = _best_quote_price(entry, "bids", "closeoutBid")
        best_ask = _best_quote_price(entry, "asks", "closeoutAsk")
        if best_bid is None or best_ask is None:
            return None
        return max(0.0, best_ask - best_bid)
    return None


def _best_quote_price(
    entry: Mapping[str, Any],
    levels_key: str,
    fallback_key: str,
) -> float | None:
    levels = entry.get(levels_key)
    raw_price: Any = None
    if isinstance(levels, list) and levels and isinstance(levels[0], Mapping):
        raw_price = levels[0].get("price")
    elif fallback_key in entry:
        raw_price = entry.get(fallback_key)

    if raw_price is None or isinstance(raw_price, bool):
        return None
    try:
        price = float(raw_price)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(price) and price > 0.0):
        return None
    return price


class OandaLiveFeed:
    """Rate-safe live OANDA v20 M1 Bid/Ask polling feed with bounded rolling history."""

    def __init__(
        self,
        config: OandaConfig,
        *,
        strategy_config: Mapping[str, Any] | None = None,
        account_id: str | None = None,
        required_bars: int | None = None,
        max_bars: int | None = None,
        data_dir: Path | None = None,
        session: Any | None = None,
        max_retries: int = 4,
        backoff_base: float = 1.0,
        timeout: float | tuple[float, float] = DEFAULT_REQUEST_TIMEOUT,
        clock_fn: Callable[[], datetime] = _utc_now,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._config = config
        self._account_id = (
            _validate_account_id(account_id) if account_id is not None else None
        )
        self._max_retries = _require_non_negative_int(max_retries, "max_retries")
        self._backoff_base = _require_non_negative_finite(backoff_base, "backoff_base")
        self._timeout = _validate_timeout(timeout)
        self._clock_fn = clock_fn
        self._sleep_fn = sleep_fn
        self._data_dir = Path(data_dir) if data_dir is not None else None

        if required_bars is not None:
            self._required_bars = _require_positive_int(required_bars, "required_bars")
        else:
            effective_cfg = (
                load_strategy_config(DEFAULT_CONFIG_PATH)
                if strategy_config is None
                else strategy_config
            )
            self._required_bars = compute_required_m1_bars(effective_cfg)

        if max_bars is None:
            self._max_bars = self._required_bars + max(500, self._required_bars // 10)
        else:
            clean_max = _require_positive_int(max_bars, "max_bars")
            if clean_max < self._required_bars:
                raise ValueError(
                    f"max_bars ({clean_max}) must be >= required_bars ({self._required_bars})"
                )
            self._max_bars = clean_max

        self._owns_session = session is None
        self._session = requests.Session() if session is None else session
        self._buffers: dict[str, list[M1BidAskBar]] = {}

    def __repr__(self) -> str:
        return (
            f"OandaLiveFeed(env={self._config.env!r}, "
            f"required_bars={self._required_bars}, max_bars={self._max_bars})"
        )

    @classmethod
    def from_env(
        cls,
        *,
        config_path: Path = DEFAULT_CONFIG_PATH,
        dotenv_path: Path | None = None,
        load_env: bool = True,
        data_dir: Path | None = None,
        session: Any | None = None,
        max_retries: int = 4,
        backoff_base: float = 1.0,
        timeout: float | tuple[float, float] = DEFAULT_REQUEST_TIMEOUT,
        clock_fn: Callable[[], datetime] = _utc_now,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> OandaLiveFeed:
        """Build an ``OandaLiveFeed`` from environment variables and ``config.yaml``."""
        oanda_cfg = load_oanda_config(dotenv_path=dotenv_path, load_env=load_env)
        raw_account = os.environ.get("OANDA_ACCOUNT_ID", "").strip()
        account_id = raw_account or None
        strategy_cfg = load_strategy_config(config_path)
        return cls(
            oanda_cfg,
            strategy_config=strategy_cfg,
            account_id=account_id,
            data_dir=data_dir,
            session=session,
            max_retries=max_retries,
            backoff_base=backoff_base,
            timeout=timeout,
            clock_fn=clock_fn,
            sleep_fn=sleep_fn,
        )

    @property
    def env(self) -> OandaEnv:
        """Return configured OANDA environment (``'practice'`` or ``'live'``)."""
        return self._config.env

    @property
    def required_bars(self) -> int:
        """Return minimum required closed M1 bars computed for warmup."""
        return self._required_bars

    @property
    def max_bars(self) -> int:
        """Return maximum rolling closed M1 bars retained per instrument."""
        return self._max_bars

    @property
    def has_account_id(self) -> bool:
        """Return True when an optional ``OANDA_ACCOUNT_ID`` is configured for live pricing."""
        return self._account_id is not None

    def close(self) -> None:
        """Close the internally owned persistent HTTP session, if any."""
        if self._owns_session and hasattr(self._session, "close"):
            self._session.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()

    def _resolve_now(self, now_utc: datetime | None) -> datetime:
        raw_now = self._clock_fn() if now_utc is None else now_utc
        return _require_utc(raw_now, "now_utc")

    def _request_json(
        self,
        url: str,
        *,
        params: dict[str, str],
        pair: str,
        context: str,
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
            "allow_redirects": False,
        }

        for attempt in range(self._max_retries + 1):
            try:
                response = self._session.get(url, **req_kwargs)
            except requests.RequestException as exc:
                if attempt >= self._max_retries:
                    raise OandaApiError(
                        f"OANDA {context} request failed after {self._max_retries + 1} "
                        f"attempts for {pair} ({type(exc).__name__})"
                    ) from None
                self._sleep_fn(self._backoff_base * (2**attempt))
                continue

            status = int(response.status_code)
            if status == 200:
                try:
                    data = response.json()
                except ValueError:
                    raise OandaApiError(
                        f"OANDA returned invalid JSON (HTTP 200) during {context} for {pair}"
                    ) from None
                if not isinstance(data, Mapping):
                    raise OandaApiError(
                        f"OANDA returned unexpected JSON structure during {context} for {pair}"
                    )
                return data

            if status in FAIL_FAST_STATUS_CODES:
                err_msg = _extract_oanda_error_message(response, self._config.api_key)
                suffix = f": {err_msg}" if err_msg else ""
                raise OandaApiError(
                    f"OANDA API error HTTP {status} during {context} for {pair}{suffix}"
                )

            if status in RETRYABLE_STATUS_CODES:
                if attempt >= self._max_retries:
                    err_msg = _extract_oanda_error_message(response, self._config.api_key)
                    suffix = f": {err_msg}" if err_msg else ""
                    raise OandaApiError(
                        f"OANDA API error HTTP {status} after {self._max_retries + 1} "
                        f"attempts during {context} for {pair}{suffix}"
                    )
                resp_headers = getattr(response, "headers", None) or {}
                retry_after = _parse_retry_after(
                    resp_headers.get("Retry-After"),
                    clock_fn=self._clock_fn,
                )
                delay = (
                    retry_after
                    if retry_after is not None
                    else self._backoff_base * (2**attempt)
                )
                self._sleep_fn(delay)
                continue

            err_msg = _extract_oanda_error_message(response, self._config.api_key)
            suffix = f": {err_msg}" if err_msg else ""
            raise OandaApiError(
                f"OANDA API error HTTP {status} during {context} for {pair}{suffix}"
            )

        raise OandaApiError(  # pragma: no cover - defensive fallback
            f"OANDA {context} request exhausted retries for {pair}"
        )

    def _fetch_candles(
        self,
        pair: str,
        params: dict[str, str],
        *,
        context: str,
    ) -> tuple[Mapping[str, Any], tuple[M1BidAskBar, ...]]:
        if "from" in params and "to" in params and "count" in params:
            raise ValueError("OANDA candles query must never combine from, to, and count")
        url = f"{self._config.base_url}/v3/instruments/{pair}/candles"
        payload = self._request_json(url, params=params, pair=pair, context=context)
        return payload, parse_oanda_candles_multi_day(payload)

    def _seed_from_disk(
        self,
        pair: str,
        now_utc: datetime,
        data_dir: Path,
    ) -> list[M1BidAskBar]:
        m1_dir = data_dir / pair / "M1"
        if not m1_dir.is_dir():
            return []
        end_day = now_utc.date()
        start_day = end_day - timedelta(days=_SEED_LOOKBACK_DAYS)
        seeded, _ = load_date_range(data_dir, pair, start_day, end_day, logger=LOGGER)
        closed_seed = [bar for bar in seeded if bar.close_time_utc <= now_utc]
        if not closed_seed:
            return []
        if now_utc - closed_seed[-1].close_time_utc > _SEED_MAX_STALE_GAP:
            return []
        return closed_seed

    def _fetch_forward_pages(
        self,
        pair: str,
        start_open_utc: datetime,
        now_utc: datetime,
        *,
        context: str,
        seen_opens: set[datetime] | None = None,
    ) -> list[M1BidAskBar]:
        cursor_from = start_open_utc
        collected: list[M1BidAskBar] = []
        seen = set(seen_opens) if seen_opens is not None else set()

        for _ in range(_MAX_FORWARD_PAGES):
            payload, fetched = self._fetch_candles(
                pair,
                {
                    "granularity": "M1",
                    "price": "BA",
                    "from": _format_utc_iso(cursor_from),
                    "count": str(MAX_CANDLES_PER_REQUEST),
                    "includeFirst": "false",
                },
                context=context,
            )
            raw_candles = payload.get("candles", ())
            raw_count = len(raw_candles) if isinstance(raw_candles, list) else 0

            added_on_page = 0
            for bar in fetched:
                if bar.close_time_utc > now_utc:
                    continue
                if bar.open_time_utc <= cursor_from or bar.open_time_utc in seen:
                    continue
                seen.add(bar.open_time_utc)
                collected.append(bar)
                added_on_page += 1

            if added_on_page == 0 or not fetched:
                break
            if raw_count < MAX_CANDLES_PER_REQUEST:
                break
            if fetched[-1].close_time_utc >= now_utc:
                break
            next_cursor = fetched[-1].open_time_utc
            if next_cursor <= cursor_from:
                break
            cursor_from = next_cursor

        return collected

    def _top_up_forward(
        self,
        pair: str,
        now_utc: datetime,
        bars_by_open: dict[datetime, M1BidAskBar],
    ) -> None:
        cursor_from = max(bars_by_open)
        new_bars = self._fetch_forward_pages(
            pair,
            cursor_from,
            now_utc,
            context="bootstrap-topup",
            seen_opens=set(bars_by_open),
        )
        for bar in new_bars:
            bars_by_open[bar.open_time_utc] = bar

    def _fetch_latest_with_skew_fallback(
        self,
        pair: str,
        cursor_to: datetime,
        now_utc: datetime,
        *,
        count: int,
        context: str,
        allow_omit_to: bool,
    ) -> tuple[Mapping[str, Any], tuple[M1BidAskBar, ...]]:
        safe_to = _safe_to_utc(cursor_to, now_utc)
        params = {
            "granularity": "M1",
            "price": "BA",
            "to": _format_utc_iso(safe_to),
            "count": str(count),
        }
        try:
            return self._fetch_candles(pair, params, context=context)
        except OandaApiError as exc:
            if not allow_omit_to or not _is_future_time_error(exc):
                raise
            fallback_params = {
                "granularity": "M1",
                "price": "BA",
                "count": str(count),
            }
            return self._fetch_candles(pair, fallback_params, context=context)

    def _fill_backwards(
        self,
        pair: str,
        now_utc: datetime,
        bars_by_open: dict[datetime, M1BidAskBar],
    ) -> None:
        cursor_to = _safe_to_utc(min(bars_by_open), now_utc) if bars_by_open else _safe_to_utc(now_utc, now_utc)
        for chunk_idx in range(_MAX_BACKWARD_CHUNKS):
            if len(bars_by_open) >= self._required_bars:
                break
            payload, fetched = self._fetch_latest_with_skew_fallback(
                pair,
                cursor_to,
                now_utc,
                count=OANDA_MAX_COUNT,
                context="bootstrap-history",
                allow_omit_to=(chunk_idx == 0 and not bars_by_open),
            )
            raw_candles = payload.get("candles", ())
            if not raw_candles:
                break

            older_added = 0
            for bar in fetched:
                if bar.close_time_utc > now_utc:
                    continue
                if bar.open_time_utc < cursor_to and bar.open_time_utc not in bars_by_open:
                    older_added += 1
                bars_by_open.setdefault(bar.open_time_utc, bar)

            if not fetched or older_added == 0:
                break
            earliest = fetched[0].open_time_utc
            if earliest >= cursor_to:
                break
            cursor_to = earliest

    def bootstrap(
        self,
        pair: str,
        now_utc: datetime | None = None,
        *,
        data_dir: Path | None = None,
    ) -> tuple[M1BidAskBar, ...]:
        """Load at least ``required_bars`` closed M1 Bid/Ask bars in monotonic UTC order."""
        clean_pair = validate_pair(pair)
        effective_now = self._resolve_now(now_utc)
        seed_root = self._data_dir if data_dir is None else Path(data_dir)

        bars_by_open: dict[datetime, M1BidAskBar] = {}
        if seed_root is not None:
            for bar in self._seed_from_disk(clean_pair, effective_now, seed_root):
                bars_by_open[bar.open_time_utc] = bar
            if bars_by_open:
                self._top_up_forward(clean_pair, effective_now, bars_by_open)

        if len(bars_by_open) < self._required_bars:
            self._fill_backwards(clean_pair, effective_now, bars_by_open)

        sorted_bars = [bars_by_open[ts] for ts in sorted(bars_by_open)][-self._max_bars :]
        self._buffers[clean_pair] = sorted_bars

        if len(sorted_bars) < self._required_bars:
            LOGGER.warning(
                "Bootstrap for %s loaded %d M1 bars (< required %d)",
                clean_pair,
                len(sorted_bars),
                self._required_bars,
            )
        return tuple(sorted_bars)

    def poll(
        self,
        pair: str,
        now_utc: datetime | None = None,
    ) -> tuple[M1BidAskBar, ...]:
        """Fetch newly closed M1 Bid/Ask bars since the buffer's last candle."""
        clean_pair = validate_pair(pair)
        if clean_pair not in self._buffers:
            raise RuntimeError(
                f"Pair {clean_pair} has not been bootstrapped; call bootstrap() first"
            )

        effective_now = self._resolve_now(now_utc)
        buf = self._buffers[clean_pair]
        last_open = buf[-1].open_time_utc if buf else None

        if last_open is not None:
            new_bars = self._fetch_forward_pages(
                clean_pair,
                last_open,
                effective_now,
                context="poll",
                seen_opens={b.open_time_utc for b in buf},
            )
        else:
            _, fetched = self._fetch_latest_with_skew_fallback(
                clean_pair,
                effective_now,
                effective_now,
                count=MAX_CANDLES_PER_REQUEST,
                context="poll",
                allow_omit_to=True,
            )
            new_bars = [
                bar for bar in fetched if bar.close_time_utc <= effective_now
            ]

        if new_bars:
            buf.extend(new_bars)
            if len(buf) > self._max_bars:
                del buf[: len(buf) - self._max_bars]

        return tuple(new_bars)

    def get_bars(
        self,
        pair: str,
        *,
        now_utc: datetime | None = None,
    ) -> tuple[M1BidAskBar, ...]:
        """Return buffered closed M1 Bid/Ask bars (optionally sliced up to ``now_utc``)."""
        clean_pair = validate_pair(pair)
        buf = self._buffers.get(clean_pair)
        if buf is None:
            return ()
        if now_utc is None:
            return tuple(buf)
        cutoff = _require_utc(now_utc, "now_utc")
        return tuple(bar for bar in buf if bar.close_time_utc <= cutoff)

    def latest_bar_close_utc(self, pair: str) -> datetime | None:
        """Return close timestamp of the latest buffered M1 bar for ``pair``, or None."""
        clean_pair = validate_pair(pair)
        buf = self._buffers.get(clean_pair)
        if not buf:
            return None
        return buf[-1].close_time_utc

    def is_stale(
        self,
        pair: str,
        now_utc: datetime | None = None,
        max_age_seconds: float = DEFAULT_MAX_STALE_SECONDS,
    ) -> bool:
        """Return True when active-market M1 history is missing or older than ``max_age_seconds``."""
        clean_pair = validate_pair(pair)
        effective_now = self._resolve_now(now_utc)
        clean_max_age = _require_non_negative_finite(max_age_seconds, "max_age_seconds")

        latest_close = self.latest_bar_close_utc(clean_pair)
        if latest_close is None:
            return True
        if is_fx_market_closed_utc(effective_now):
            return False
        active_age = _active_market_seconds_between(latest_close, effective_now)
        return active_age > clean_max_age

    def fetch_live_spread(self, pair: str) -> float | None:
        """Fetch live Bid/Ask spread from OANDA pricing when ``account_id`` is configured."""
        clean_pair = validate_pair(pair)
        if self._account_id is None:
            return None
        url = f"{self._config.base_url}/v3/accounts/{self._account_id}/pricing"
        try:
            payload = self._request_json(
                url,
                params={"instruments": clean_pair},
                pair=clean_pair,
                context="pricing",
            )
        except OandaApiError as exc:
            LOGGER.warning(
                "Live pricing fetch failed for %s (%s); falling back to M1 close spread",
                clean_pair,
                exc,
            )
            return None
        spread = _extract_live_spread(payload, clean_pair)
        if spread is None:
            LOGGER.warning(
                "Live pricing payload missing valid Bid/Ask for %s; falling back to M1 close spread",
                clean_pair,
            )
        return spread

    def build_snapshot(
        self,
        pair: str,
        mode: Mode,
        now_utc: datetime | None = None,
        tick_size: float | None = None,
        pip_size: float | None = None,
        *,
        use_live_pricing: bool = True,
    ) -> Snapshot:
        """Construct an immutable ``core.types.Snapshot`` sliced cleanly up to ``now_utc``."""
        clean_pair = validate_pair(pair)
        if mode not in ("scalp", "swing"):
            raise ValueError(f"mode must be 'scalp' or 'swing', got {mode!r}")
        effective_now = self._resolve_now(now_utc)

        if clean_pair not in self._buffers:
            raise RuntimeError(
                f"Pair {clean_pair} has not been bootstrapped; call bootstrap() first"
            )
        closed_ba = [
            bar
            for bar in self._buffers[clean_pair]
            if bar.close_time_utc <= effective_now
        ]
        if not closed_ba:
            raise RuntimeError(
                f"No closed M1 bars available for {clean_pair} at or before "
                f"{effective_now.isoformat()}"
            )

        default_tick, default_pip = default_tick_and_pip(clean_pair)
        eff_tick = (
            default_tick
            if tick_size is None
            else _require_positive_finite(tick_size, "tick_size")
        )
        eff_pip = (
            default_pip
            if pip_size is None
            else _require_positive_finite(pip_size, "pip_size")
        )

        spread = max(0.0, closed_ba[-1].spread)
        if use_live_pricing and self._account_id is not None:
            live_spread = self.fetch_live_spread(clean_pair)
            if live_spread is not None:
                spread = live_spread

        return Snapshot(
            pair=clean_pair,
            mode=mode,
            now_utc=effective_now,
            m1_bars=tuple(bar.to_bid_bar() for bar in closed_ba),
            spread=spread,
            tick_size=eff_tick,
            pip_size=eff_pip,
        )


__all__ = [
    "DEFAULT_CONFIG_PATH",
    "DEFAULT_MAX_STALE_SECONDS",
    "DEFAULT_REQUEST_TIMEOUT",
    "DEFAULT_SETTLE_SECONDS",
    "MAX_CANDLES_PER_REQUEST",
    "OANDA_MAX_COUNT",
    "OANDA_URLS",
    "M1BidAskBar",
    "OandaApiError",
    "OandaConfig",
    "OandaEnv",
    "OandaLiveFeed",
    "compute_required_m1_bars",
    "default_tick_and_pip",
    "is_fx_market_closed_utc",
    "load_oanda_config",
    "load_strategy_config",
    "next_decision_close_utc",
    "parse_oanda_candles",
    "parse_oanda_candles_multi_day",
    "seconds_until_next_close",
    "validate_pair",
]
