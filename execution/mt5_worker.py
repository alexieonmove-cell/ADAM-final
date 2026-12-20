"""MT5 demo-locked execution worker, live broker readers, and lifecycle executor."""

from __future__ import annotations

import logging
import math
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

import yaml
from dotenv import load_dotenv

from core.types import (
    AccountState,
    LifecycleAction,
    LifecycleActionKind,
    Mode,
    OrderPlan,
    Side,
    SizedOrderPlan,
    SymbolSpec,
)
from execution.oanda_download import DEFAULT_CONFIG_PATH, validate_pair

LOGGER = logging.getLogger(__name__)

EPS = 1e-12
_ZERO_OFFSET = timedelta(0)

DEFAULT_MT5_MAGIC_BASE: int = 707000
MT5_COMMENT_MAX_LEN: int = 31
DEFAULT_DEVIATION_POINTS: int = 20
DEFAULT_CONNECT_ATTEMPTS: int = 3
DEFAULT_SEND_ATTEMPTS: int = 3
DEFAULT_RETRY_DELAY_SEC: float = 0.5

# MetaTrader 5 integer constants (kept local so module imports stay MetaTrader5-free).
ACCOUNT_TRADE_MODE_DEMO: int = 0
ACCOUNT_TRADE_MODE_CONTEST: int = 1
ACCOUNT_TRADE_MODE_REAL: int = 2

SYMBOL_TRADE_MODE_DISABLED: int = 0
SYMBOL_TRADE_MODE_LONGONLY: int = 1
SYMBOL_TRADE_MODE_SHORTONLY: int = 2
SYMBOL_TRADE_MODE_CLOSEONLY: int = 3
SYMBOL_TRADE_MODE_FULL: int = 4

SYMBOL_FILLING_FOK: int = 1
SYMBOL_FILLING_IOC: int = 2

ORDER_FILLING_FOK: int = 0
ORDER_FILLING_IOC: int = 1
ORDER_FILLING_RETURN: int = 2

ORDER_TIME_GTC: int = 0

TRADE_ACTION_DEAL: int = 1
TRADE_ACTION_PENDING: int = 5
TRADE_ACTION_SLTP: int = 6
TRADE_ACTION_REMOVE: int = 8

ORDER_TYPE_BUY: int = 0
ORDER_TYPE_SELL: int = 1
ORDER_TYPE_BUY_LIMIT: int = 2
ORDER_TYPE_SELL_LIMIT: int = 3

POSITION_TYPE_BUY: int = 0
POSITION_TYPE_SELL: int = 1

DEAL_TYPE_BUY: int = 0
DEAL_TYPE_SELL: int = 1
DEAL_TYPE_BALANCE: int = 2

DEAL_ENTRY_IN: int = 0
DEAL_ENTRY_OUT: int = 1
DEAL_ENTRY_INOUT: int = 2
DEAL_ENTRY_OUT_BY: int = 3

RES_S_OK: int = 1

TRADE_RETCODE_REQUOTE: int = 10004
TRADE_RETCODE_REJECT: int = 10006
TRADE_RETCODE_CANCEL: int = 10007
TRADE_RETCODE_PLACED: int = 10008
TRADE_RETCODE_DONE: int = 10009
TRADE_RETCODE_DONE_PARTIAL: int = 10010
TRADE_RETCODE_TIMEOUT: int = 10012
TRADE_RETCODE_INVALID_VOLUME: int = 10014
TRADE_RETCODE_INVALID_PRICE: int = 10015
TRADE_RETCODE_INVALID_STOPS: int = 10016
TRADE_RETCODE_NO_MONEY: int = 10019
TRADE_RETCODE_PRICE_CHANGED: int = 10020
TRADE_RETCODE_PRICE_OFF: int = 10021
TRADE_RETCODE_INVALID_FILL: int = 10030
TRADE_RETCODE_CONNECTION: int = 10031

TRANSIENT_RETCODES: frozenset[int] = frozenset(
    {
        TRADE_RETCODE_REQUOTE,
        TRADE_RETCODE_TIMEOUT,
        TRADE_RETCODE_PRICE_CHANGED,
        TRADE_RETCODE_PRICE_OFF,
        TRADE_RETCODE_CONNECTION,
    }
)
_DEAL_SUCCESS_RETCODES: frozenset[int] = frozenset(
    {TRADE_RETCODE_DONE, TRADE_RETCODE_DONE_PARTIAL}
)
_PENDING_SUCCESS_RETCODES: frozenset[int] = frozenset(
    {TRADE_RETCODE_DONE, TRADE_RETCODE_PLACED}
)
_CLOSED_DEAL_ENTRIES: frozenset[int] = frozenset(
    {DEAL_ENTRY_OUT, DEAL_ENTRY_INOUT, DEAL_ENTRY_OUT_BY}
)
_TRADE_DEAL_TYPES: frozenset[int] = frozenset({DEAL_TYPE_BUY, DEAL_TYPE_SELL})
DEFAULT_MAX_ENTRY_DRIFT_PIPS: float = 3.0
DEFAULT_MAX_ENTRY_DRIFT_SL_FRAC: float = 0.25
_BUY_ORDER_TYPES: frozenset[int] = frozenset({ORDER_TYPE_BUY, ORDER_TYPE_BUY_LIMIT, 4, 6})


class Mt5Error(RuntimeError):
    """Base error raised by the MT5 execution layer (never carries credentials)."""


class Mt5SafetyError(Mt5Error):
    """Raised when demo-account safety lock, login match, or trade_allowed fails."""


class Mt5ConnectionError(Mt5Error):
    """Raised when MT5 initialization or broker communication fails."""


class Mt5SymbolError(Mt5Error):
    """Raised when symbol mapping, specification, or live quote validation fails."""


@runtime_checkable
class Mt5Backend(Protocol):
    """Protocol abstracting MetaTrader 5 terminal operations for offline testing."""

    def initialize(self, *args: Any, **kwargs: Any) -> bool: ...

    def shutdown(self) -> None: ...

    def last_error(self) -> tuple[int, str]: ...

    def terminal_info(self) -> Any | None: ...

    def account_info(self) -> Any | None: ...

    def symbol_select(self, symbol: str, enable: bool = True) -> bool: ...

    def symbol_info(self, symbol: str) -> Any | None: ...

    def symbol_info_tick(self, symbol: str) -> Any | None: ...

    def positions_get(self, *, symbol: str | None = None) -> tuple[Any, ...] | None: ...

    def orders_get(self, *, symbol: str | None = None) -> tuple[Any, ...] | None: ...

    def history_deals_get(
        self, date_from: datetime, date_to: datetime
    ) -> tuple[Any, ...] | None: ...

    def order_check(self, request: dict[str, Any]) -> Any | None: ...

    def order_send(self, request: dict[str, Any]) -> Any | None: ...


class _MetaTrader5Backend:
    """Thin adapter forwarding ``Mt5Backend`` calls to the real ``MetaTrader5`` module."""

    def __init__(self, mt5_module: Any) -> None:
        self._mt5 = mt5_module

    def initialize(self, *args: Any, **kwargs: Any) -> bool:
        return bool(self._mt5.initialize(*args, **kwargs))

    def shutdown(self) -> None:
        self._mt5.shutdown()

    def last_error(self) -> tuple[int, str]:
        err = self._mt5.last_error()
        if isinstance(err, tuple) and len(err) >= 2:
            return (int(err[0]), str(err[1]))
        return (-1, str(err))

    def terminal_info(self) -> Any | None:
        return self._mt5.terminal_info()

    def account_info(self) -> Any | None:
        return self._mt5.account_info()

    def symbol_select(self, symbol: str, enable: bool = True) -> bool:
        return bool(self._mt5.symbol_select(symbol, enable))

    def symbol_info(self, symbol: str) -> Any | None:
        return self._mt5.symbol_info(symbol)

    def symbol_info_tick(self, symbol: str) -> Any | None:
        return self._mt5.symbol_info_tick(symbol)

    def positions_get(self, *, symbol: str | None = None) -> tuple[Any, ...] | None:
        if symbol is None:
            return self._mt5.positions_get()
        return self._mt5.positions_get(symbol=symbol)

    def orders_get(self, *, symbol: str | None = None) -> tuple[Any, ...] | None:
        if symbol is None:
            return self._mt5.orders_get()
        return self._mt5.orders_get(symbol=symbol)

    def history_deals_get(
        self, date_from: datetime, date_to: datetime
    ) -> tuple[Any, ...] | None:
        return self._mt5.history_deals_get(date_from, date_to)

    def order_check(self, request: dict[str, Any]) -> Any | None:
        return self._mt5.order_check(request)

    def order_send(self, request: dict[str, Any]) -> Any | None:
        return self._mt5.order_send(request)


def create_default_mt5_backend() -> Mt5Backend:
    """Lazily import ``MetaTrader5`` and return a production ``Mt5Backend`` adapter."""
    try:
        import MetaTrader5 as mt5  # type: ignore[import-not-found]
    except ImportError as exc:
        raise Mt5ConnectionError(
            "MetaTrader5 package is unavailable in this Python environment"
        ) from exc
    return _MetaTrader5Backend(mt5)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _require_utc(dt: datetime, field_name: str) -> datetime:
    if (
        not isinstance(dt, datetime)
        or dt.tzinfo is None
        or dt.utcoffset() != _ZERO_OFFSET
    ):
        raise ValueError(
            f"{field_name} must be a timezone-aware UTC datetime, got {dt!r}"
        )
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


def _parse_timestamp_utc(raw_time: Any) -> datetime | None:
    if raw_time is None:
        return None
    if isinstance(raw_time, datetime):
        if raw_time.tzinfo is None:
            return raw_time.replace(tzinfo=UTC)
        return raw_time.astimezone(UTC)
    if isinstance(raw_time, (int, float)) and not isinstance(raw_time, bool):
        if math.isfinite(raw_time) and raw_time > 0:
            return datetime.fromtimestamp(float(raw_time), tz=UTC)
    return None


@dataclass(frozen=True, slots=True)
class Mt5Config:
    """Validated MT5 connection settings with redacted secret representation."""

    path: str | None = None
    login: int | None = None
    password: str | None = field(default=None, repr=False)
    server: str | None = None
    symbol_suffix: str = ""
    magic_base: int = DEFAULT_MT5_MAGIC_BASE
    allow_real_account: bool = False

    def __post_init__(self) -> None:
        if self.login is not None:
            _require_positive_int(self.login, "login")
        _require_positive_int(self.magic_base, "magic_base")
        if not isinstance(self.symbol_suffix, str):
            raise ValueError(
                f"symbol_suffix must be a string, got {self.symbol_suffix!r}"
            )
        if not isinstance(self.allow_real_account, bool):
            raise ValueError(
                f"allow_real_account must be a bool, got {self.allow_real_account!r}"
            )


@dataclass(frozen=True, slots=True)
class Mt5Quote:
    """Validated live MT5 Bid/Ask quote snapshot."""

    pair: str
    symbol: str
    bid: float
    ask: float
    mid: float
    spread: float
    time_utc: datetime

    def __post_init__(self) -> None:
        _require_positive_finite(self.bid, "bid")
        _require_positive_finite(self.ask, "ask")
        if self.ask < self.bid:
            raise ValueError(f"Inverted quote: ask ({self.ask}) < bid ({self.bid})")
        _require_positive_finite(self.mid, "mid")
        _require_non_negative_finite(self.spread, "spread")
        _require_utc(self.time_utc, "time_utc")


@dataclass(frozen=True, slots=True)
class BrokerPosition:
    """ADAM V7 managed open position mapped from MT5."""

    ticket: int
    symbol: str
    pair: str | None
    side: Side
    volume: float
    open_price: float
    sl: float
    tp: float
    profit: float
    swap: float
    magic: int
    mode: Mode | None
    comment: str
    idea_id: str | None
    leg: Literal["T1", "T2"] | None
    time_utc: datetime | None = None


@dataclass(frozen=True, slots=True)
class BrokerPendingOrder:
    """ADAM V7 managed pending limit order mapped from MT5."""

    ticket: int
    symbol: str
    pair: str | None
    side: Side
    order_type: int
    volume: float
    price: float
    sl: float
    tp: float
    magic: int
    mode: Mode | None
    comment: str
    idea_id: str | None
    leg: Literal["T1", "T2"] | None
    time_utc: datetime | None = None


@dataclass(frozen=True, slots=True)
class PreparedPrices:
    """Basis-adjusted, digit-normalized prices and filling mode ready for MT5."""

    entry: float
    stop: float
    t1: float
    t2: float
    basis: float
    mt5_spread: float
    digits: int
    point: float
    filling_mode: int
    plan_entry: float | None = None
    entry_drift_pips: float | None = None
    allowed_drift_pips: float | None = None


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    """Structured outcome from ``Mt5Worker.execute_plan`` or guard checks."""

    status: Literal[
        "FILLED",
        "PLACED",
        "REJECTED",
        "ABORTED",
        "DUPLICATE_IGNORED",
        "PARTIAL_FILL",
        "FAILED",
    ]
    pair: str
    mode: Mode
    idea_id: str
    reason: str | None = None
    basis: float | None = None
    mt5_spread: float | None = None
    leg_t1_ticket: int | None = None
    leg_t2_ticket: int | None = None
    leg_t1_retcode: int | None = None
    leg_t2_retcode: int | None = None
    leg_t1_comment: str | None = None
    leg_t2_comment: str | None = None
    entry_price: float | None = None
    stop_price: float | None = None
    t1_price: float | None = None
    t2_price: float | None = None
    plan_entry: float | None = None
    quoted_entry: float | None = None
    fill_price: float | None = None
    drift_pips: float | None = None
    allowed_drift_pips: float | None = None


@dataclass(frozen=True, slots=True)
class ActionResult:
    """Structured outcome from ``Mt5Worker.execute_action``."""

    idea_id: str
    action: LifecycleActionKind
    reason: str
    pair: str
    mode: Mode
    status: Literal["COMPLETED", "PARTIAL_FAILED", "FAILED", "NO_OP"]
    succeeded_tickets: tuple[int, ...]
    failed_tickets: tuple[int, ...]
    retcodes: tuple[tuple[int, int], ...]
    comments: tuple[tuple[int, str], ...] = ()


@dataclass(frozen=True, slots=True)
class ModifyResult:
    """Structured outcome from ``Mt5Worker.modify_position_sltp``."""

    ticket: int
    pair: str
    status: Literal["MODIFIED", "NOOP", "REJECTED", "FAILED"]
    sl: float
    tp: float
    retcode: int | None = None
    reason: str | None = None
    comment: str = ""


@dataclass(frozen=True, slots=True)
class _LegSendOutcome:
    ok: bool
    ticket: int | None
    retcode: int
    comment: str
    abort_result: ExecutionResult | None = None
    fill_price: float | None = None


def _parse_optional_positive_int_env(raw: str, name: str) -> int | None:
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        parsed = int(stripped)
    except ValueError as exc:
        raise ValueError(f"Invalid {name} integer value") from exc
    if parsed <= 0:
        raise ValueError(f"{name} must be > 0, got {parsed}")
    return parsed


def _magic_base_from_strategy_config(
    strategy_config: Mapping[str, Any] | None,
    config_path: Path | None,
) -> int | None:
    cfg: Mapping[str, Any] | None = strategy_config
    if cfg is None and config_path is not None:
        path = Path(config_path)
        if path.is_file():
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
            if isinstance(loaded, Mapping):
                cfg = loaded
    if cfg is None:
        return None
    mt5_section = cfg.get("mt5")
    if isinstance(mt5_section, Mapping) and "magic_base" in mt5_section:
        return _require_positive_int(mt5_section["magic_base"], "mt5.magic_base")
    if "magic_base" in cfg:
        return _require_positive_int(cfg["magic_base"], "magic_base")
    return None


def load_mt5_config(
    *,
    dotenv_path: Path | None = None,
    load_env: bool = True,
    config_path: Path | None = DEFAULT_CONFIG_PATH,
    strategy_config: Mapping[str, Any] | None = None,
) -> Mt5Config:
    """Load optional MT5 terminal credentials and settings via ``python-dotenv``."""
    if load_env:
        if dotenv_path is not None:
            load_dotenv(dotenv_path=dotenv_path)
        else:
            load_dotenv()

    path = os.environ.get("MT5_PATH", "").strip() or None
    server = os.environ.get("MT5_SERVER", "").strip() or None
    symbol_suffix = os.environ.get("MT5_SYMBOL_SUFFIX", "").strip()

    raw_pw = os.environ.get("MT5_PASSWORD", "")
    password = raw_pw if raw_pw != "" else None

    login = _parse_optional_positive_int_env(
        os.environ.get("MT5_LOGIN", ""), "MT5_LOGIN"
    )
    demo_login = _parse_optional_positive_int_env(
        os.environ.get("MT5_DEMO_LOGIN", ""), "MT5_DEMO_LOGIN"
    )
    if login is not None and demo_login is not None and login != demo_login:
        raise ValueError("Conflicting MT5_LOGIN and MT5_DEMO_LOGIN values")
    eff_login = login if login is not None else demo_login

    env_magic = _parse_optional_positive_int_env(
        os.environ.get("MT5_MAGIC_BASE", ""), "MT5_MAGIC_BASE"
    )
    if env_magic is not None:
        magic_base = env_magic
    else:
        cfg_magic = _magic_base_from_strategy_config(strategy_config, config_path)
        magic_base = cfg_magic if cfg_magic is not None else DEFAULT_MT5_MAGIC_BASE

    return Mt5Config(
        path=path,
        login=eff_login,
        password=password,
        server=server,
        symbol_suffix=symbol_suffix,
        magic_base=magic_base,
        allow_real_account=False,
    )


def magic_for_mode(
    mode: Mode, magic_base: int = DEFAULT_MT5_MAGIC_BASE
) -> int:
    """Return ADAM V7's deterministic MT5 magic number for ``swing`` or ``scalp``."""
    clean_base = _require_positive_int(magic_base, "magic_base")
    if mode == "swing":
        return clean_base + 1
    if mode == "scalp":
        return clean_base + 2
    raise ValueError(f"Unsupported mode for magic number: {mode!r}")


def resolve_symbol_name(
    pair: str,
    suffix: str = "",
    overrides: Mapping[str, str] | None = None,
) -> str:
    """Map canonical OANDA pair (e.g. ``'EUR_USD'``) to broker symbol name."""
    clean_pair = validate_pair(pair)
    if overrides and clean_pair in overrides:
        override = str(overrides[clean_pair]).strip()
        if not override:
            raise ValueError(f"Empty symbol override for {clean_pair!r}")
        return override
    if not isinstance(suffix, str):
        raise ValueError(f"suffix must be a string, got {suffix!r}")
    return clean_pair.replace("_", "") + suffix


def resolve_filling_mode(filling_mask: int) -> int:
    """Resolve MT5 ``ORDER_FILLING_*`` value from ``symbol_info.filling_mode`` bitmask."""
    mask = _require_non_negative_int(filling_mask, "filling_mask")
    if mask & SYMBOL_FILLING_FOK:
        return ORDER_FILLING_FOK
    if mask & SYMBOL_FILLING_IOC:
        return ORDER_FILLING_IOC
    return ORDER_FILLING_RETURN


def encode_leg_comment(idea_id: str, leg: Literal["T1", "T2"]) -> str:
    """Encode ``idea_id`` and leg into a <= 31-character MT5 comment string."""
    if leg not in ("T1", "T2"):
        raise ValueError(f"leg must be 'T1' or 'T2', got {leg!r}")
    if not isinstance(idea_id, str) or not idea_id or idea_id.strip() != idea_id:
        raise ValueError(f"idea_id must be a non-empty trimmed string, got {idea_id!r}")
    if not all(32 <= ord(ch) < 127 for ch in idea_id):
        raise ValueError("idea_id must contain printable ASCII characters only")
    comment = f"V7:{idea_id}:{leg}"
    if len(comment) > MT5_COMMENT_MAX_LEN:
        raise ValueError(
            f"Encoded MT5 comment exceeds {MT5_COMMENT_MAX_LEN}-character limit "
            f"(len={len(comment)})"
        )
    return comment


def parse_leg_comment(comment: str) -> tuple[str, Literal["T1", "T2"]] | None:
    """Decode ``('idea_id', 'T1'|'T2')`` from an ADAM V7 MT5 comment, or return None."""
    if not isinstance(comment, str) or len(comment) > MT5_COMMENT_MAX_LEN:
        return None
    if not comment.startswith("V7:"):
        return None
    if comment.endswith(":T1"):
        leg: Literal["T1", "T2"] = "T1"
    elif comment.endswith(":T2"):
        leg = "T2"
    else:
        return None
    idea_id = comment[3:-3]
    if not idea_id or idea_id.strip() != idea_id:
        return None
    return (idea_id, leg)


def build_idea_id(plan: OrderPlan) -> str:
    """Build a deterministic, comment-safe ``idea_id`` for an ``OrderPlan``."""
    mode_tag = "sc" if plan.mode == "scalp" else "sw"
    epoch = int(plan.bar_close_utc.timestamp())
    sym = plan.pair.replace("_", "")
    candidate = f"{sym}_{mode_tag}_{epoch}"
    if len(f"V7:{candidate}:T1") <= MT5_COMMENT_MAX_LEN:
        return candidate
    return f"{mode_tag}_{epoch}"


def _stops_level_violation(
    plan: OrderPlan,
    mt5_quote: Mt5Quote,
    entry: float,
    stop: float,
    t1: float,
    t2: float,
    min_dist: float,
) -> bool:
    if plan.order_type == "market":
        if plan.side == "long":
            ref = mt5_quote.bid
            return (
                stop >= ref - EPS
                or (ref - stop) + EPS < min_dist
                or t1 <= ref + EPS
                or (t1 - ref) + EPS < min_dist
                or t2 <= ref + EPS
                or (t2 - ref) + EPS < min_dist
            )
        ref = mt5_quote.ask
        return (
            stop <= ref + EPS
            or (stop - ref) + EPS < min_dist
            or t1 >= ref - EPS
            or (ref - t1) + EPS < min_dist
            or t2 >= ref - EPS
            or (ref - t2) + EPS < min_dist
        )

    # Limit orders check entry vs market quote and SL/TP vs limit entry
    if plan.side == "long":
        return (
            entry >= mt5_quote.ask - EPS
            or (mt5_quote.ask - entry) + EPS < min_dist
            or stop >= entry - EPS
            or (entry - stop) + EPS < min_dist
            or t1 <= entry + EPS
            or (t1 - entry) + EPS < min_dist
            or t2 <= entry + EPS
            or (t2 - entry) + EPS < min_dist
        )
    return (
        entry <= mt5_quote.bid + EPS
        or (entry - mt5_quote.bid) + EPS < min_dist
        or stop <= entry + EPS
        or (stop - entry) + EPS < min_dist
        or t1 >= entry - EPS
        or (entry - t1) + EPS < min_dist
        or t2 >= entry - EPS
        or (entry - t2) + EPS < min_dist
    )


def check_basis_and_prepare_prices(
    plan: OrderPlan,
    oanda_mid: float,
    mt5_quote: Mt5Quote,
    symbol_spec: SymbolSpec,
    symbol_info: Any,
    config: Mapping[str, Any],
    *,
    idea_id: str | None = None,
    max_entry_drift_pips: float = DEFAULT_MAX_ENTRY_DRIFT_PIPS,
    max_entry_drift_sl_frac: float = DEFAULT_MAX_ENTRY_DRIFT_SL_FRAC,
) -> PreparedPrices | ExecutionResult:
    """Validate basis, MT5 spread, entry drift, broker stops level, and normalize order prices."""
    if plan.pair != symbol_spec.pair or plan.pair != mt5_quote.pair:
        raise ValueError(
            f"Pair mismatch: plan={plan.pair!r}, spec={symbol_spec.pair!r}, quote={mt5_quote.pair!r}"
        )
    clean_oanda_mid = _require_positive_finite(oanda_mid, "oanda_mid")
    clean_max_drift = _require_non_negative_finite(
        max_entry_drift_pips, "max_entry_drift_pips"
    )
    clean_max_drift_frac = _require_non_negative_finite(
        max_entry_drift_sl_frac, "max_entry_drift_sl_frac"
    )
    if not isinstance(config, Mapping) or not isinstance(config.get("guards"), Mapping):
        raise ValueError("config['guards'] mapping is required")
    guards = config["guards"]
    if "max_basis_pips" not in guards:
        raise ValueError("config['guards']['max_basis_pips'] is required")
    max_basis_pips = _require_non_negative_finite(
        guards["max_basis_pips"], "guards.max_basis_pips"
    )

    eff_idea_id = idea_id if idea_id is not None else build_idea_id(plan)
    basis = mt5_quote.mid - clean_oanda_mid

    if abs(basis) > max_basis_pips * symbol_spec.pip_size + EPS:
        return ExecutionResult(
            status="REJECTED",
            pair=plan.pair,
            mode=plan.mode,
            idea_id=eff_idea_id,
            reason="BASIS_TOO_WIDE",
            basis=basis,
            mt5_spread=mt5_quote.spread,
        )

    risk_cfg = config.get("risk")
    if isinstance(risk_cfg, Mapping) and "max_spread_pips" in risk_cfg:
        max_spread_pips = _require_non_negative_finite(
            risk_cfg["max_spread_pips"], "risk.max_spread_pips"
        )
        if mt5_quote.spread > max_spread_pips * symbol_spec.pip_size + EPS:
            return ExecutionResult(
                status="REJECTED",
                pair=plan.pair,
                mode=plan.mode,
                idea_id=eff_idea_id,
                reason="SPREAD_TOO_WIDE",
                basis=basis,
                mt5_spread=mt5_quote.spread,
            )

    if symbol_info is None:
        raise Mt5SymbolError(f"MT5 symbol_info unavailable for {mt5_quote.symbol!r}")
    digits = _require_non_negative_int(getattr(symbol_info, "digits", None), "symbol_info.digits")
    point = _require_positive_finite(getattr(symbol_info, "point", None), "symbol_info.point")
    stops_level = _require_non_negative_int(
        getattr(symbol_info, "trade_stops_level", 0), "symbol_info.trade_stops_level"
    )
    filling_mask = _require_non_negative_int(
        getattr(symbol_info, "filling_mode", 0), "symbol_info.filling_mode"
    )

    if plan.order_type == "market":
        raw_entry = mt5_quote.ask if plan.side == "long" else mt5_quote.bid
        entry = round(raw_entry, digits)
    else:
        entry = round(plan.entry + basis, digits)

    stop = round(plan.stop + basis, digits)
    t1 = round(plan.t1 + basis, digits)
    t2 = round(plan.t2 + basis, digits)
    min_dist = stops_level * point

    entry_drift_pips: float | None = 0.0
    allowed_drift_pips: float | None = None
    if plan.order_type == "market":
        expected_mt5_entry = plan.entry + basis
        orig_sl_pips = abs(plan.entry - plan.stop) / symbol_spec.pip_size
        entry_drift_pips = abs(entry - expected_mt5_entry) / symbol_spec.pip_size
        allowed_drift_pips = min(clean_max_drift, clean_max_drift_frac * orig_sl_pips)

        crossed = (
            (entry <= stop + EPS or entry >= t1 - EPS)
            if plan.side == "long"
            else (entry >= stop - EPS or entry <= t1 + EPS)
        )
        if crossed:
            return ExecutionResult(
                status="REJECTED",
                pair=plan.pair,
                mode=plan.mode,
                idea_id=eff_idea_id,
                reason="ENTRY_CROSSED_SL_OR_TP",
                basis=basis,
                mt5_spread=mt5_quote.spread,
                entry_price=entry,
                stop_price=stop,
                t1_price=t1,
                t2_price=t2,
                plan_entry=plan.entry,
                quoted_entry=entry,
                drift_pips=entry_drift_pips,
                allowed_drift_pips=allowed_drift_pips,
            )

        if entry_drift_pips > allowed_drift_pips + EPS:
            return ExecutionResult(
                status="ABORTED",
                pair=plan.pair,
                mode=plan.mode,
                idea_id=eff_idea_id,
                reason="ENTRY_DRIFT_TOO_WIDE",
                basis=basis,
                mt5_spread=mt5_quote.spread,
                entry_price=entry,
                stop_price=stop,
                t1_price=t1,
                t2_price=t2,
                plan_entry=plan.entry,
                quoted_entry=entry,
                drift_pips=entry_drift_pips,
                allowed_drift_pips=allowed_drift_pips,
            )

    if _stops_level_violation(plan, mt5_quote, entry, stop, t1, t2, min_dist):
        return ExecutionResult(
            status="REJECTED",
            pair=plan.pair,
            mode=plan.mode,
            idea_id=eff_idea_id,
            reason="STOPS_LEVEL_TOO_CLOSE",
            basis=basis,
            mt5_spread=mt5_quote.spread,
            entry_price=entry,
            stop_price=stop,
            t1_price=t1,
            t2_price=t2,
            plan_entry=plan.entry,
            quoted_entry=entry,
            drift_pips=entry_drift_pips,
            allowed_drift_pips=allowed_drift_pips,
        )

    return PreparedPrices(
        entry=entry,
        stop=stop,
        t1=t1,
        t2=t2,
        basis=basis,
        mt5_spread=mt5_quote.spread,
        digits=digits,
        point=point,
        filling_mode=resolve_filling_mode(filling_mask),
        plan_entry=plan.entry,
        entry_drift_pips=entry_drift_pips,
        allowed_drift_pips=allowed_drift_pips,
    )


class Mt5Worker:
    """Demo-locked MT5 execution worker managing connection, readers, and orders."""

    def __init__(
        self,
        config: Mt5Config | None = None,
        *,
        backend: Mt5Backend | None = None,
        symbol_overrides: Mapping[str, str] | None = None,
        max_connect_attempts: int = DEFAULT_CONNECT_ATTEMPTS,
        max_send_attempts: int = DEFAULT_SEND_ATTEMPTS,
        retry_delay_sec: float = DEFAULT_RETRY_DELAY_SEC,
        deviation_points: int = DEFAULT_DEVIATION_POINTS,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._config = Mt5Config() if config is None else config
        self._backend = backend
        self._symbol_overrides: dict[str, str] = (
            {validate_pair(k): str(v) for k, v in symbol_overrides.items()}
            if symbol_overrides
            else {}
        )
        self._symbol_to_pair: dict[str, str] = {
            sym: pair for pair, sym in self._symbol_overrides.items()
        }
        self._max_connect_attempts = _require_positive_int(
            max_connect_attempts, "max_connect_attempts"
        )
        self._max_send_attempts = _require_positive_int(
            max_send_attempts, "max_send_attempts"
        )
        self._retry_delay_sec = _require_non_negative_finite(
            retry_delay_sec, "retry_delay_sec"
        )
        self._deviation_points = _require_non_negative_int(
            deviation_points, "deviation_points"
        )
        self._sleep_fn = sleep_fn
        self._clock_fn = clock_fn
        self._connected = False

    def __repr__(self) -> str:
        return (
            f"Mt5Worker(login={self._config.login!r}, server={self._config.server!r}, "
            f"magic_base={self._config.magic_base}, "
            f"allow_real_account={self._config.allow_real_account}, "
            f"connected={self._connected})"
        )

    def __enter__(self) -> Mt5Worker:
        self.connect()
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.shutdown()

    @property
    def config(self) -> Mt5Config:
        """Return worker MT5 configuration (with redacted password)."""
        return self._config

    @property
    def managed_magics(self) -> frozenset[int]:
        """Return all MT5 magic numbers owned by this ADAM V7 worker."""
        return frozenset(
            {
                self._config.magic_base,
                self.magic_for_mode("swing"),
                self.magic_for_mode("scalp"),
            }
        )

    def magic_for_mode(self, mode: Mode) -> int:
        """Return ADAM V7's magic number for ``mode``."""
        return magic_for_mode(mode, self._config.magic_base)

    def _mode_from_magic(self, magic: int) -> Mode | None:
        if magic == self.magic_for_mode("swing"):
            return "swing"
        if magic == self.magic_for_mode("scalp"):
            return "scalp"
        return None

    def _get_backend(self) -> Mt5Backend:
        if self._backend is None:
            self._backend = create_default_mt5_backend()
        return self._backend

    def _verify_account_safety(self, backend: Mt5Backend, acct: Any) -> None:
        trade_mode = getattr(acct, "trade_mode", None)
        if trade_mode != ACCOUNT_TRADE_MODE_DEMO and not self._config.allow_real_account:
            self._safe_shutdown(backend)
            self._connected = False
            raise Mt5SafetyError(
                f"Refusing non-demo MT5 account (trade_mode={trade_mode!r}); "
                "demo account required"
            )
        if self._config.login is not None:
            acct_login = getattr(acct, "login", None)
            if acct_login != self._config.login:
                self._safe_shutdown(backend)
                self._connected = False
                raise Mt5SafetyError(
                    f"MT5 account login mismatch: expected {self._config.login}, "
                    f"got {acct_login!r}"
                )

    @staticmethod
    def _safe_shutdown(backend: Mt5Backend) -> None:
        try:
            backend.shutdown()
        except Exception:
            pass

    def connect(self) -> None:
        """Initialize MT5 terminal with bounded retries and fail-closed demo check."""
        backend = self._get_backend()
        init_kwargs: dict[str, Any] = {}
        if self._config.login is not None:
            init_kwargs["login"] = self._config.login
        if self._config.password is not None:
            init_kwargs["password"] = self._config.password
        if self._config.server is not None:
            init_kwargs["server"] = self._config.server

        for attempt in range(self._max_connect_attempts):
            attempt_err: tuple[int, str] | None = None
            try:
                if self._config.path:
                    ok = backend.initialize(self._config.path, **init_kwargs)
                else:
                    ok = backend.initialize(**init_kwargs)
            except Exception as exc:
                self._safe_shutdown(backend)
                self._connected = False
                attempt_err = (-1, type(exc).__name__)
                ok = False

            if ok:
                acct = backend.account_info()
                if acct is not None:
                    self._verify_account_safety(backend, acct)
                    self._connected = True
                    return
                attempt_err = backend.last_error()
                self._safe_shutdown(backend)
            else:
                if attempt_err is None:
                    attempt_err = backend.last_error()
                self._safe_shutdown(backend)

            last_err = attempt_err
            if attempt + 1 < self._max_connect_attempts and self._retry_delay_sec > 0:
                self._sleep_fn(self._retry_delay_sec)

        self._connected = False
        raise Mt5ConnectionError(
            f"Failed to initialize MT5 terminal after {self._max_connect_attempts} "
            f"attempts (last_error={last_err!r})"
        )

    def ensure_connected(self) -> None:
        """Verify active MT5 connection and safety lock, reconnecting on drop."""
        backend = self._get_backend()
        if not self._connected:
            self.connect()
            return

        term = backend.terminal_info()
        acct = backend.account_info()
        if term is None or acct is None or getattr(term, "connected", True) is False:
            self._connected = False
            self.connect()
            return

        self._verify_account_safety(backend, acct)

    def disconnect(self) -> None:
        """Shut down the MT5 terminal connection."""
        if self._backend is not None:
            self._safe_shutdown(self._backend)
        self._connected = False

    def shutdown(self) -> None:
        """Alias for ``disconnect()`` matching MT5 lifecycle naming."""
        self.disconnect()

    @property
    def connected_login(self) -> int | None:
        """Return active MT5 account login, falling back to configured login."""
        if self._backend is not None:
            acct = self._backend.account_info()
            login_val = getattr(acct, "login", None) if acct is not None else None
            if isinstance(login_val, int) and not isinstance(login_val, bool):
                return login_val
        return self._config.login

    def reconnect(self) -> None:
        """Force a clean MT5 terminal shutdown and reconnect."""
        self.disconnect()
        self.connect()

    def check_app_guard(
        self,
        *,
        attach_only: bool = False,
    ) -> tuple[bool, str | None, str]:
        """Verify MT5 IPC, demo lock, account login match, and AutoTrading flags.

        When ``attach_only`` is True (used while paused on account mismatch),
        re-attaches via ``initialize()`` without passing login/password so the
        runner never overwrites an account switched manually inside the MT5 UI.
        """
        backend = self._get_backend()
        term = backend.terminal_info() if self._connected else None
        acct = backend.account_info() if self._connected else None

        if (
            not self._connected
            or term is None
            or acct is None
            or getattr(term, "connected", True) is False
        ):
            if attach_only:
                try:
                    ok = (
                        backend.initialize(self._config.path)
                        if self._config.path
                        else backend.initialize()
                    )
                except Exception as exc:
                    self._connected = False
                    return (False, "IPC_DISCONNECTED", type(exc).__name__)
                if not ok:
                    self._connected = False
                    return (
                        False,
                        "IPC_DISCONNECTED",
                        f"MT5 terminal IPC unavailable (last_error={backend.last_error()!r})",
                    )
                term = backend.terminal_info()
                acct = backend.account_info()
                if term is None or acct is None or getattr(term, "connected", True) is False:
                    self._connected = False
                    return (
                        False,
                        "IPC_DISCONNECTED",
                        "MT5 terminal/account info unavailable after IPC attach",
                    )
            else:
                try:
                    self.connect()
                except Mt5SafetyError as exc:
                    msg = str(exc)
                    code = (
                        "ACCOUNT_MISMATCH_PAUSED"
                        if "login mismatch" in msg.lower()
                        else "NON_DEMO_PAUSED"
                    )
                    return (False, code, msg)
                except Mt5ConnectionError as exc:
                    return (False, "IPC_DISCONNECTED", str(exc))
                term = backend.terminal_info()
                acct = backend.account_info()
                if term is None or acct is None or getattr(term, "connected", True) is False:
                    self._connected = False
                    return (False, "IPC_DISCONNECTED", "MT5 terminal IPC unavailable")

        trade_mode = getattr(acct, "trade_mode", None)
        if trade_mode != ACCOUNT_TRADE_MODE_DEMO and not self._config.allow_real_account:
            self._connected = False
            return (
                False,
                "NON_DEMO_PAUSED",
                f"Refusing non-demo MT5 account (trade_mode={trade_mode!r}); demo account required",
            )

        expected_login = self._config.login
        acct_login = getattr(acct, "login", None)
        if expected_login is not None and acct_login != expected_login:
            self._connected = False
            return (
                False,
                "ACCOUNT_MISMATCH_PAUSED",
                f"MT5 UI account mismatch: expected {expected_login}, active login is {acct_login!r}",
            )

        term_allowed = bool(getattr(term, "trade_allowed", False))
        acct_allowed = bool(getattr(acct, "trade_allowed", False))
        if not term_allowed or not acct_allowed:
            self._connected = True
            return (
                False,
                "TRADING_DISABLED_PAUSED",
                f"MT5 trading disabled (terminal.trade_allowed={term_allowed}, "
                f"account.trade_allowed={acct_allowed})",
            )

        self._connected = True
        return (True, None, "OK")

    def assert_trading_allowed(self) -> None:
        """Ensure terminal AutoTrading and account trading are both enabled."""
        self.ensure_connected()
        backend = self._get_backend()
        term = backend.terminal_info()
        acct = backend.account_info()
        if term is None or acct is None:
            raise Mt5ConnectionError("MT5 terminal/account info unavailable")
        if not bool(getattr(term, "trade_allowed", False)):
            raise Mt5SafetyError(
                "MT5 AutoTrading/Algo Trading is disabled (terminal_info.trade_allowed=False)"
            )
        if not bool(getattr(acct, "trade_allowed", False)):
            raise Mt5SafetyError(
                "MT5 account trading is disabled (account_info.trade_allowed=False)"
            )

    def map_pair_to_symbol(
        self,
        pair: str,
        suffix: str | None = None,
        overrides: Mapping[str, str] | None = None,
    ) -> str:
        """Map ``pair`` to broker symbol, select in Market Watch, and validate tradability."""
        clean_pair = validate_pair(pair)
        eff_suffix = self._config.symbol_suffix if suffix is None else suffix
        eff_overrides = self._symbol_overrides if overrides is None else overrides
        symbol = resolve_symbol_name(clean_pair, suffix=eff_suffix, overrides=eff_overrides)

        self.ensure_connected()
        backend = self._get_backend()
        if not backend.symbol_select(symbol, True):
            raise Mt5SymbolError(
                f"Failed to select MT5 symbol {symbol!r} for pair {clean_pair!r}"
            )
        info = backend.symbol_info(symbol)
        if info is None:
            raise Mt5SymbolError(f"MT5 symbol_info missing for {symbol!r}")

        trade_mode = getattr(info, "trade_mode", SYMBOL_TRADE_MODE_FULL)
        if trade_mode != SYMBOL_TRADE_MODE_FULL:
            raise Mt5SymbolError(
                f"MT5 symbol {symbol!r} is not tradable (trade_mode={trade_mode!r})"
            )

        self._symbol_to_pair[symbol] = clean_pair
        return symbol

    def _pair_for_symbol(self, symbol: str) -> str | None:
        if symbol in self._symbol_to_pair:
            return self._symbol_to_pair[symbol]
        base = symbol
        if self._config.symbol_suffix and base.endswith(self._config.symbol_suffix):
            base = base[: -len(self._config.symbol_suffix)]
        if len(base) == 6 and base.isascii() and base.isalpha():
            return f"{base[:3].upper()}_{base[3:].upper()}"
        return None

    def get_symbol_spec(self, pair: str) -> SymbolSpec:
        """Read live symbol specification and return validated ``core.types.SymbolSpec``."""
        clean_pair = validate_pair(pair)
        symbol = self.map_pair_to_symbol(clean_pair)
        info = self._get_backend().symbol_info(symbol)
        if info is None:
            raise Mt5SymbolError(f"MT5 symbol_info missing for {symbol!r}")

        try:
            digits = _require_non_negative_int(getattr(info, "digits", None), "digits")
            point = _require_positive_finite(getattr(info, "point", None), "point")
            raw_tick_size = getattr(info, "trade_tick_size", None)
            tick_size = _require_positive_finite(
                point if raw_tick_size is None else raw_tick_size,
                "trade_tick_size",
            )
            tick_value = _require_positive_finite(
                getattr(info, "trade_tick_value", None), "trade_tick_value"
            )
            volume_min = _require_positive_finite(
                getattr(info, "volume_min", None), "volume_min"
            )
            volume_step = _require_positive_finite(
                getattr(info, "volume_step", None), "volume_step"
            )
            volume_max = _require_positive_finite(
                getattr(info, "volume_max", None), "volume_max"
            )
            if volume_max < volume_min:
                raise ValueError("volume_max must be >= volume_min")
        except ValueError as exc:
            raise Mt5SymbolError(f"Invalid symbol spec for {symbol!r}: {exc}") from exc

        pip_size = round(10.0 * point, digits) if digits in (3, 5) else point
        return SymbolSpec(
            pair=clean_pair,
            tick_size=tick_size,
            tick_value=tick_value,
            pip_size=pip_size,
            volume_min=volume_min,
            volume_step=volume_step,
            volume_max=volume_max,
        )

    def get_live_quote(self, pair: str) -> Mt5Quote:
        """Fetch live MT5 Bid/Ask tick and validate positive non-inverted pricing."""
        clean_pair = validate_pair(pair)
        symbol = self.map_pair_to_symbol(clean_pair)
        tick = self._get_backend().symbol_info_tick(symbol)
        if tick is None:
            raise Mt5SymbolError(f"MT5 tick unavailable for {symbol!r}")

        try:
            bid = _require_positive_finite(getattr(tick, "bid", None), "tick.bid")
            ask = _require_positive_finite(getattr(tick, "ask", None), "tick.ask")
            if ask < bid:
                raise ValueError(f"inverted tick: ask ({ask}) < bid ({bid})")
        except ValueError as exc:
            raise Mt5SymbolError(f"Invalid live quote for {symbol!r}: {exc}") from exc

        tick_dt = _parse_timestamp_utc(getattr(tick, "time", None))
        if tick_dt is None:
            time_msc = getattr(tick, "time_msc", None)
            if (
                isinstance(time_msc, (int, float))
                and not isinstance(time_msc, bool)
                and math.isfinite(time_msc)
                and time_msc > 0
            ):
                tick_dt = datetime.fromtimestamp(float(time_msc) / 1000.0, tz=UTC)
            else:
                tick_dt = _require_utc(self._clock_fn(), "clock_fn()")

        return Mt5Quote(
            pair=clean_pair,
            symbol=symbol,
            bid=bid,
            ask=ask,
            mid=(bid + ask) / 2.0,
            spread=ask - bid,
            time_utc=tick_dt,
        )

    def get_account_state(
        self, utc_day_start_equity: float, now_utc: datetime
    ) -> AccountState:
        """Read live equity, open floating PnL, and UTC-day realized deals."""
        clean_day_start = _require_positive_finite(
            utc_day_start_equity, "utc_day_start_equity"
        )
        clean_now = _require_utc(now_utc, "now_utc")

        self.ensure_connected()
        backend = self._get_backend()
        acct = backend.account_info()
        if acct is None:
            raise Mt5ConnectionError("MT5 account_info() returned None")

        equity = _require_non_negative_finite(getattr(acct, "equity", None), "equity")
        balance = float(getattr(acct, "balance", equity))
        credit = float(getattr(acct, "credit", 0.0) or 0.0)

        positions = backend.positions_get()
        if positions:
            floating_pnl = sum(
                float(getattr(pos, "profit", 0.0)) + float(getattr(pos, "swap", 0.0))
                for pos in positions
            )
        else:
            floating_pnl = equity - balance - credit

        utc_midnight = clean_now.replace(hour=0, minute=0, second=0, microsecond=0)
        deals = backend.history_deals_get(utc_midnight, clean_now)
        if deals is None:
            err = backend.last_error()
            if not err or err[0] != RES_S_OK:
                raise Mt5ConnectionError(f"MT5 history_deals_get failed: {err!r}")
            deals = ()

        realized_pnl = 0.0
        for deal in deals:
            if hasattr(deal, "type") and deal.type not in _TRADE_DEAL_TYPES:
                continue
            if hasattr(deal, "entry") and deal.entry not in _CLOSED_DEAL_ENTRIES:
                continue
            deal_dt = _parse_timestamp_utc(getattr(deal, "time", None))
            if deal_dt is not None and not (utc_midnight <= deal_dt <= clean_now):
                continue
            realized_pnl += (
                float(getattr(deal, "profit", 0.0))
                + float(getattr(deal, "swap", 0.0))
                + float(getattr(deal, "commission", 0.0))
                + float(getattr(deal, "fee", 0.0))
            )

        return AccountState(
            equity=equity,
            utc_day_start_equity=clean_day_start,
            realized_pnl_utc_today=realized_pnl,
            floating_pnl=floating_pnl,
        )

    def _allowed_magics_for_mode(self, mode: Mode | None) -> frozenset[int]:
        if mode is None:
            return self.managed_magics
        return frozenset({self.magic_for_mode(mode), self._config.magic_base})

    def get_managed_positions(
        self, pair: str | None = None, *, mode: Mode | None = None
    ) -> tuple[BrokerPosition, ...]:
        """Return open positions filtered strictly to ADAM V7 magic numbers."""
        symbol_filter = self.map_pair_to_symbol(pair) if pair is not None else None
        self.ensure_connected()
        backend = self._get_backend()
        raw_positions = (
            backend.positions_get(symbol=symbol_filter)
            if symbol_filter is not None
            else backend.positions_get()
        )
        if raw_positions is None:
            raise Mt5ConnectionError(
                f"MT5 positions_get failed: {backend.last_error()!r}"
            )

        allowed = self._allowed_magics_for_mode(mode)
        result: list[BrokerPosition] = []
        for pos in raw_positions:
            magic = int(getattr(pos, "magic", 0))
            if magic not in allowed:
                continue
            sym = str(getattr(pos, "symbol", ""))
            if symbol_filter is not None and sym != symbol_filter:
                continue
            comment = str(getattr(pos, "comment", "") or "")
            parsed = parse_leg_comment(comment)
            pos_type = int(getattr(pos, "type", POSITION_TYPE_BUY))
            side: Side = "long" if pos_type == POSITION_TYPE_BUY else "short"
            result.append(
                BrokerPosition(
                    ticket=int(pos.ticket),
                    symbol=sym,
                    pair=pair if pair is not None else self._pair_for_symbol(sym),
                    side=side,
                    volume=float(pos.volume),
                    open_price=float(pos.price_open),
                    sl=float(getattr(pos, "sl", 0.0)),
                    tp=float(getattr(pos, "tp", 0.0)),
                    profit=float(getattr(pos, "profit", 0.0)),
                    swap=float(getattr(pos, "swap", 0.0)),
                    magic=magic,
                    mode=self._mode_from_magic(magic),
                    comment=comment,
                    idea_id=parsed[0] if parsed is not None else None,
                    leg=parsed[1] if parsed is not None else None,
                    time_utc=_parse_timestamp_utc(getattr(pos, "time", None)),
                )
            )
        return tuple(result)

    def get_managed_orders(
        self, pair: str | None = None, *, mode: Mode | None = None
    ) -> tuple[BrokerPendingOrder, ...]:
        """Return pending orders filtered strictly to ADAM V7 magic numbers."""
        symbol_filter = self.map_pair_to_symbol(pair) if pair is not None else None
        self.ensure_connected()
        backend = self._get_backend()
        raw_orders = (
            backend.orders_get(symbol=symbol_filter)
            if symbol_filter is not None
            else backend.orders_get()
        )
        if raw_orders is None:
            raise Mt5ConnectionError(
                f"MT5 orders_get failed: {backend.last_error()!r}"
            )

        allowed = self._allowed_magics_for_mode(mode)
        result: list[BrokerPendingOrder] = []
        for order in raw_orders:
            magic = int(getattr(order, "magic", 0))
            if magic not in allowed:
                continue
            sym = str(getattr(order, "symbol", ""))
            if symbol_filter is not None and sym != symbol_filter:
                continue
            comment = str(getattr(order, "comment", "") or "")
            parsed = parse_leg_comment(comment)
            order_type = int(getattr(order, "type", ORDER_TYPE_BUY_LIMIT))
            side: Side = "long" if order_type in _BUY_ORDER_TYPES else "short"
            volume = float(
                getattr(order, "volume_current", getattr(order, "volume_initial", 0.0))
            )
            result.append(
                BrokerPendingOrder(
                    ticket=int(order.ticket),
                    symbol=sym,
                    pair=pair if pair is not None else self._pair_for_symbol(sym),
                    side=side,
                    order_type=order_type,
                    volume=volume,
                    price=float(order.price_open),
                    sl=float(getattr(order, "sl", 0.0)),
                    tp=float(getattr(order, "tp", 0.0)),
                    magic=magic,
                    mode=self._mode_from_magic(magic),
                    comment=comment,
                    idea_id=parsed[0] if parsed is not None else None,
                    leg=parsed[1] if parsed is not None else None,
                    time_utc=_parse_timestamp_utc(getattr(order, "time_setup", None)),
                )
            )
        return tuple(result)

    def check_basis_and_prepare_prices(
        self,
        plan: OrderPlan,
        oanda_mid: float,
        mt5_quote: Mt5Quote,
        symbol_spec: SymbolSpec,
        symbol_info: Any,
        config: Mapping[str, Any],
        *,
        idea_id: str | None = None,
        max_entry_drift_pips: float = DEFAULT_MAX_ENTRY_DRIFT_PIPS,
        max_entry_drift_sl_frac: float = DEFAULT_MAX_ENTRY_DRIFT_SL_FRAC,
    ) -> PreparedPrices | ExecutionResult:
        """Delegate to ``check_basis_and_prepare_prices`` for basis/drift/stops validation."""
        return check_basis_and_prepare_prices(
            plan,
            oanda_mid,
            mt5_quote,
            symbol_spec,
            symbol_info,
            config,
            idea_id=idea_id,
            max_entry_drift_pips=max_entry_drift_pips,
            max_entry_drift_sl_frac=max_entry_drift_sl_frac,
        )

    def _find_existing_legs(
        self, pair: str, idea_id: str, mode: Mode
    ) -> dict[Literal["T1", "T2"], int]:
        existing: dict[Literal["T1", "T2"], int] = {}
        for item in (
            *self.get_managed_positions(pair, mode=mode),
            *self.get_managed_orders(pair, mode=mode),
        ):
            if item.idea_id == idea_id and item.leg is not None:
                existing.setdefault(item.leg, item.ticket)
        return existing

    @staticmethod
    def _run_order_check(
        backend: Mt5Backend, request: dict[str, Any]
    ) -> tuple[bool, int, str]:
        check_res = backend.order_check(request)
        if check_res is None:
            return (
                False,
                TRADE_RETCODE_REJECT,
                f"order_check returned None: {backend.last_error()!r}",
            )
        check_code = int(getattr(check_res, "retcode", -1))
        if check_code not in (0, TRADE_RETCODE_DONE):
            return (False, check_code, str(getattr(check_res, "comment", "")))
        return (True, check_code, str(getattr(check_res, "comment", "")))

    def _send_with_check_and_retry(
        self,
        *,
        plan: OrderPlan,
        oanda_mid: float,
        config: Mapping[str, Any],
        idea_id: str,
        leg: Literal["T1", "T2"],
        volume: float,
        comment: str,
        symbol: str,
        symbol_spec: SymbolSpec,
        symbol_info: Any,
        initial_prepared: PreparedPrices,
        max_entry_drift_pips: float = DEFAULT_MAX_ENTRY_DRIFT_PIPS,
        max_entry_drift_sl_frac: float = DEFAULT_MAX_ENTRY_DRIFT_SL_FRAC,
    ) -> tuple[_LegSendOutcome, PreparedPrices]:
        backend = self._get_backend()
        magic = self.magic_for_mode(plan.mode)
        is_market = plan.order_type == "market"
        action = TRADE_ACTION_DEAL if is_market else TRADE_ACTION_PENDING
        order_type = (
            (ORDER_TYPE_BUY if plan.side == "long" else ORDER_TYPE_SELL)
            if is_market
            else (ORDER_TYPE_BUY_LIMIT if plan.side == "long" else ORDER_TYPE_SELL_LIMIT)
        )
        success_codes = (
            _DEAL_SUCCESS_RETCODES if is_market else _PENDING_SUCCESS_RETCODES
        )

        prepared = initial_prepared
        last_retcode = TRADE_RETCODE_REJECT
        last_comment = ""

        for attempt in range(self._max_send_attempts):
            if attempt > 0:
                if self._retry_delay_sec > 0:
                    self._sleep_fn(self._retry_delay_sec)
                self.ensure_connected()
                refreshed_quote = self.get_live_quote(plan.pair)
                refreshed_info = backend.symbol_info(symbol)
                re_prepared = check_basis_and_prepare_prices(
                    plan,
                    oanda_mid,
                    refreshed_quote,
                    symbol_spec,
                    refreshed_info,
                    config,
                    idea_id=idea_id,
                    max_entry_drift_pips=max_entry_drift_pips,
                    max_entry_drift_sl_frac=max_entry_drift_sl_frac,
                )
                if isinstance(re_prepared, ExecutionResult):
                    return (
                        _LegSendOutcome(
                            ok=False,
                            ticket=None,
                            retcode=last_retcode,
                            comment=re_prepared.reason or "PRICE_GUARD_REJECTED",
                            abort_result=re_prepared,
                        ),
                        prepared,
                    )
                prepared = re_prepared

            tp_price = prepared.t1 if leg == "T1" else prepared.t2
            request: dict[str, Any] = {
                "action": action,
                "symbol": symbol,
                "volume": float(volume),
                "type": order_type,
                "price": float(prepared.entry),
                "sl": float(prepared.stop),
                "tp": float(tp_price),
                "deviation": self._deviation_points,
                "magic": magic,
                "comment": comment,
                "type_time": ORDER_TIME_GTC,
                "type_filling": prepared.filling_mode,
            }

            check_ok, check_code, check_msg = self._run_order_check(backend, request)
            if not check_ok:
                return (
                    _LegSendOutcome(
                        ok=False,
                        ticket=None,
                        retcode=check_code,
                        comment=check_msg,
                    ),
                    prepared,
                )

            send_res = backend.order_send(request)
            if send_res is None:
                last_retcode = TRADE_RETCODE_CONNECTION
                last_comment = f"order_send returned None: {backend.last_error()!r}"
                continue

            last_retcode = int(getattr(send_res, "retcode", TRADE_RETCODE_REJECT))
            last_comment = str(getattr(send_res, "comment", ""))
            if last_retcode in success_codes:
                raw_ticket = getattr(send_res, "order", 0) or getattr(
                    send_res, "deal", 0
                )
                ticket = int(raw_ticket) if raw_ticket else None
                raw_price = getattr(send_res, "price", 0.0)
                if (
                    not isinstance(raw_price, bool)
                    and isinstance(raw_price, (int, float))
                    and math.isfinite(float(raw_price))
                    and float(raw_price) > 0.0
                ):
                    fill_price = float(raw_price)
                else:
                    fill_price = float(prepared.entry)
                return (
                    _LegSendOutcome(
                        ok=True,
                        ticket=ticket,
                        retcode=last_retcode,
                        comment=last_comment,
                        fill_price=fill_price,
                    ),
                    prepared,
                )

            if last_retcode not in TRANSIENT_RETCODES:
                break

        return (
            _LegSendOutcome(
                ok=False,
                ticket=None,
                retcode=last_retcode,
                comment=last_comment,
            ),
            prepared,
        )

    def _remove_pending_order(self, ticket: int, symbol: str, magic: int) -> tuple[bool, int, str]:
        backend = self._get_backend()
        request = {
            "action": TRADE_ACTION_REMOVE,
            "order": int(ticket),
            "symbol": symbol,
            "magic": magic,
        }
        last_retcode = TRADE_RETCODE_REJECT
        last_comment = ""
        for attempt in range(self._max_send_attempts):
            if attempt > 0:
                if self._retry_delay_sec > 0:
                    self._sleep_fn(self._retry_delay_sec)
                self.ensure_connected()
            res = backend.order_send(request)
            if res is None:
                last_retcode = TRADE_RETCODE_CONNECTION
                last_comment = f"order_send returned None: {backend.last_error()!r}"
                continue
            last_retcode = int(getattr(res, "retcode", TRADE_RETCODE_REJECT))
            last_comment = str(getattr(res, "comment", ""))
            if last_retcode in _PENDING_SUCCESS_RETCODES:
                return (True, last_retcode, last_comment)
            if last_retcode not in TRANSIENT_RETCODES:
                break
        return (False, last_retcode, last_comment)

    def execute_plan(
        self,
        sized_plan: SizedOrderPlan,
        oanda_mid: float,
        config: Mapping[str, Any],
        *,
        idea_id: str | None = None,
        max_entry_drift_pips: float = DEFAULT_MAX_ENTRY_DRIFT_PIPS,
        max_entry_drift_sl_frac: float = DEFAULT_MAX_ENTRY_DRIFT_SL_FRAC,
    ) -> ExecutionResult:
        """Execute a risk-approved 50/50 two-leg ``SizedOrderPlan`` on MT5."""
        plan = sized_plan.plan
        eff_idea_id = idea_id if idea_id is not None else build_idea_id(plan)
        comment_t1 = encode_leg_comment(eff_idea_id, "T1")
        comment_t2 = encode_leg_comment(eff_idea_id, "T2")

        self.assert_trading_allowed()
        existing = self._find_existing_legs(plan.pair, eff_idea_id, plan.mode)
        if "T1" in existing and "T2" in existing:
            return ExecutionResult(
                status="DUPLICATE_IGNORED",
                pair=plan.pair,
                mode=plan.mode,
                idea_id=eff_idea_id,
                reason="DUPLICATE_IDEA",
                leg_t1_ticket=existing["T1"],
                leg_t2_ticket=existing["T2"],
                leg_t1_comment=comment_t1,
                leg_t2_comment=comment_t2,
            )

        symbol = self.map_pair_to_symbol(plan.pair)
        symbol_spec = self.get_symbol_spec(plan.pair)
        symbol_info = self._get_backend().symbol_info(symbol)
        quote = self.get_live_quote(plan.pair)

        prepared_or_rej = check_basis_and_prepare_prices(
            plan,
            oanda_mid,
            quote,
            symbol_spec,
            symbol_info,
            config,
            idea_id=eff_idea_id,
            max_entry_drift_pips=max_entry_drift_pips,
            max_entry_drift_sl_frac=max_entry_drift_sl_frac,
        )
        if isinstance(prepared_or_rej, ExecutionResult):
            return prepared_or_rej
        prepared = prepared_or_rej

        LOGGER.info(
            "MT5 order prepared pair=%s mode=%s idea_id=%s type=%s side=%s basis=%.6f mt5_spread=%.6f",
            plan.pair,
            plan.mode,
            eff_idea_id,
            plan.order_type,
            plan.side,
            prepared.basis,
            prepared.mt5_spread,
        )

        t1_ticket: int | None = existing.get("T1")
        t1_retcode: int | None = None
        t1_comment_out: str | None = comment_t1 if t1_ticket is not None else None
        t1_fill_price: float | None = None
        t1_placed_now = False

        if t1_ticket is None:
            leg1_outcome, prepared = self._send_with_check_and_retry(
                plan=plan,
                oanda_mid=oanda_mid,
                config=config,
                idea_id=eff_idea_id,
                leg="T1",
                volume=sized_plan.lot_t1,
                comment=comment_t1,
                symbol=symbol,
                symbol_spec=symbol_spec,
                symbol_info=symbol_info,
                initial_prepared=prepared,
                max_entry_drift_pips=max_entry_drift_pips,
                max_entry_drift_sl_frac=max_entry_drift_sl_frac,
            )
            if not leg1_outcome.ok:
                if leg1_outcome.abort_result is not None:
                    return leg1_outcome.abort_result
                return ExecutionResult(
                    status="REJECTED",
                    pair=plan.pair,
                    mode=plan.mode,
                    idea_id=eff_idea_id,
                    reason=f"LEG_T1_FAILED:{leg1_outcome.retcode}",
                    basis=prepared.basis,
                    mt5_spread=prepared.mt5_spread,
                    leg_t1_retcode=leg1_outcome.retcode,
                    leg_t1_comment=leg1_outcome.comment,
                    entry_price=prepared.entry,
                    stop_price=prepared.stop,
                    t1_price=prepared.t1,
                    t2_price=prepared.t2,
                    plan_entry=plan.entry,
                    quoted_entry=prepared.entry,
                    drift_pips=prepared.entry_drift_pips,
                    allowed_drift_pips=prepared.allowed_drift_pips,
                )
            t1_ticket = leg1_outcome.ticket
            t1_retcode = leg1_outcome.retcode
            t1_comment_out = comment_t1
            t1_fill_price = leg1_outcome.fill_price
            t1_placed_now = True

        t2_ticket: int | None = existing.get("T2")
        t2_retcode: int | None = None
        t2_comment_out: str | None = comment_t2 if t2_ticket is not None else None
        t2_fill_price: float | None = None

        if t2_ticket is None:
            leg2_outcome, prepared = self._send_with_check_and_retry(
                plan=plan,
                oanda_mid=oanda_mid,
                config=config,
                idea_id=eff_idea_id,
                leg="T2",
                volume=sized_plan.lot_t2,
                comment=comment_t2,
                symbol=symbol,
                symbol_spec=symbol_spec,
                symbol_info=symbol_info,
                initial_prepared=prepared,
                max_entry_drift_pips=max_entry_drift_pips,
                max_entry_drift_sl_frac=max_entry_drift_sl_frac,
            )
            if not leg2_outcome.ok:
                if plan.order_type == "limit" and t1_placed_now and t1_ticket is not None:
                    cancelled, _, _ = self._remove_pending_order(
                        t1_ticket, symbol, self.magic_for_mode(plan.mode)
                    )
                    if cancelled:
                        LOGGER.warning(
                            "Rolled back pending Leg 1 ticket=%s for idea_id=%s after Leg 2 failure retcode=%s",
                            t1_ticket,
                            eff_idea_id,
                            leg2_outcome.retcode,
                        )
                        return ExecutionResult(
                            status="REJECTED",
                            pair=plan.pair,
                            mode=plan.mode,
                            idea_id=eff_idea_id,
                            reason=f"LEG_T2_FAILED_ROLLED_BACK:{leg2_outcome.retcode}",
                            basis=prepared.basis,
                            mt5_spread=prepared.mt5_spread,
                            leg_t1_ticket=None,
                            leg_t1_retcode=t1_retcode,
                            leg_t2_ticket=None,
                            leg_t2_retcode=leg2_outcome.retcode,
                            leg_t2_comment=leg2_outcome.comment,
                            entry_price=prepared.entry,
                            stop_price=prepared.stop,
                            t1_price=prepared.t1,
                            t2_price=prepared.t2,
                            plan_entry=plan.entry,
                            quoted_entry=prepared.entry,
                            drift_pips=prepared.entry_drift_pips,
                            allowed_drift_pips=prepared.allowed_drift_pips,
                        )
                LOGGER.critical(
                    "PARTIAL_LEG_FILL idea_id=%s pair=%s mode=%s leg1_ticket=%s "
                    "leg2_retcode=%s leg2_comment=%s",
                    eff_idea_id,
                    plan.pair,
                    plan.mode,
                    t1_ticket,
                    leg2_outcome.retcode,
                    leg2_outcome.comment,
                )
                return ExecutionResult(
                    status="PARTIAL_FILL",
                    pair=plan.pair,
                    mode=plan.mode,
                    idea_id=eff_idea_id,
                    reason="PARTIAL_LEG_FILL",
                    basis=prepared.basis,
                    mt5_spread=prepared.mt5_spread,
                    leg_t1_ticket=t1_ticket,
                    leg_t1_retcode=t1_retcode,
                    leg_t1_comment=t1_comment_out,
                    leg_t2_ticket=None,
                    leg_t2_retcode=leg2_outcome.retcode,
                    leg_t2_comment=leg2_outcome.comment,
                    entry_price=prepared.entry,
                    stop_price=prepared.stop,
                    t1_price=prepared.t1,
                    t2_price=prepared.t2,
                    plan_entry=plan.entry,
                    quoted_entry=prepared.entry,
                    fill_price=t1_fill_price if t1_fill_price is not None else prepared.entry,
                    drift_pips=prepared.entry_drift_pips,
                    allowed_drift_pips=prepared.allowed_drift_pips,
                )
            t2_ticket = leg2_outcome.ticket
            t2_retcode = leg2_outcome.retcode
            t2_comment_out = comment_t2
            t2_fill_price = leg2_outcome.fill_price

        actual_fill = (
            t1_fill_price
            if t1_fill_price is not None
            else (t2_fill_price if t2_fill_price is not None else prepared.entry)
        )
        final_status: Literal["FILLED", "PLACED"] = (
            "FILLED" if plan.order_type == "market" else "PLACED"
        )
        return ExecutionResult(
            status=final_status,
            pair=plan.pair,
            mode=plan.mode,
            idea_id=eff_idea_id,
            basis=prepared.basis,
            mt5_spread=prepared.mt5_spread,
            leg_t1_ticket=t1_ticket,
            leg_t2_ticket=t2_ticket,
            leg_t1_retcode=t1_retcode,
            leg_t2_retcode=t2_retcode,
            leg_t1_comment=t1_comment_out,
            leg_t2_comment=t2_comment_out,
            entry_price=prepared.entry,
            stop_price=prepared.stop,
            t1_price=prepared.t1,
            t2_price=prepared.t2,
            plan_entry=plan.entry,
            quoted_entry=prepared.entry,
            fill_price=actual_fill,
            drift_pips=prepared.entry_drift_pips,
            allowed_drift_pips=prepared.allowed_drift_pips,
        )

    def _close_position_with_retry(
        self,
        pos: BrokerPosition,
        pair: str,
        magic: int,
        filling_mode: int,
        reason: str,
    ) -> tuple[bool, int, str]:
        backend = self._get_backend()
        close_type = ORDER_TYPE_SELL if pos.side == "long" else ORDER_TYPE_BUY
        close_comment = f"V7:CLS:{reason}"[:MT5_COMMENT_MAX_LEN]
        last_retcode = TRADE_RETCODE_REJECT
        last_comment = ""

        for attempt in range(self._max_send_attempts):
            if attempt > 0:
                if self._retry_delay_sec > 0:
                    self._sleep_fn(self._retry_delay_sec)
                self.ensure_connected()

            quote = self.get_live_quote(pair)
            close_price = quote.bid if pos.side == "long" else quote.ask
            request = {
                "action": TRADE_ACTION_DEAL,
                "symbol": pos.symbol,
                "volume": float(pos.volume),
                "type": close_type,
                "position": int(pos.ticket),
                "price": float(close_price),
                "deviation": self._deviation_points,
                "magic": magic,
                "comment": close_comment,
                "type_time": ORDER_TIME_GTC,
                "type_filling": filling_mode,
            }

            check_ok, check_code, check_msg = self._run_order_check(backend, request)
            if not check_ok:
                return (False, check_code, check_msg)

            res = backend.order_send(request)
            if res is None:
                last_retcode = TRADE_RETCODE_CONNECTION
                last_comment = f"order_send returned None: {backend.last_error()!r}"
                continue
            last_retcode = int(getattr(res, "retcode", TRADE_RETCODE_REJECT))
            last_comment = str(getattr(res, "comment", ""))
            if last_retcode in _DEAL_SUCCESS_RETCODES:
                return (True, last_retcode, last_comment)
            if last_retcode not in TRANSIENT_RETCODES:
                break

        return (False, last_retcode, last_comment)

    def execute_action(
        self, action: LifecycleAction, pair: str, mode: Mode
    ) -> ActionResult:
        """Execute a ``core.lifecycle.LifecycleAction`` (``close_market`` / ``cancel_limit``)."""
        clean_pair = validate_pair(pair)
        if mode not in ("scalp", "swing"):
            raise ValueError(f"Unsupported mode: {mode!r}")

        self.assert_trading_allowed()
        magic = self.magic_for_mode(mode)
        succeeded: list[int] = []
        failed: list[int] = []
        retcodes: list[tuple[int, int]] = []
        comments: list[tuple[int, str]] = []

        if action.action == "close_market":
            symbol = self.map_pair_to_symbol(clean_pair)
            info = self._get_backend().symbol_info(symbol)
            filling_mode = resolve_filling_mode(
                int(getattr(info, "filling_mode", 0)) if info is not None else 0
            )
            matching_pos = [
                pos
                for pos in self.get_managed_positions(clean_pair, mode=mode)
                if pos.idea_id == action.idea_id
            ]
            for pos in matching_pos:
                ok, code, msg = self._close_position_with_retry(
                    pos, clean_pair, magic, filling_mode, action.reason
                )
                retcodes.append((pos.ticket, code))
                comments.append((pos.ticket, msg))
                if ok:
                    succeeded.append(pos.ticket)
                else:
                    failed.append(pos.ticket)
        elif action.action == "cancel_limit":
            matching_orders = [
                ord_
                for ord_ in self.get_managed_orders(clean_pair, mode=mode)
                if ord_.idea_id == action.idea_id
            ]
            for ord_ in matching_orders:
                ok, code, msg = self._remove_pending_order(
                    ord_.ticket, ord_.symbol, magic
                )
                retcodes.append((ord_.ticket, code))
                comments.append((ord_.ticket, msg))
                if ok:
                    succeeded.append(ord_.ticket)
                else:
                    failed.append(ord_.ticket)
        else:
            raise ValueError(f"Unsupported lifecycle action: {action.action!r}")

        if not succeeded and not failed:
            status: Literal["COMPLETED", "PARTIAL_FAILED", "FAILED", "NO_OP"] = "NO_OP"
        elif failed and succeeded:
            status = "PARTIAL_FAILED"
        elif failed:
            status = "FAILED"
        else:
            status = "COMPLETED"

        return ActionResult(
            idea_id=action.idea_id,
            action=action.action,
            reason=action.reason,
            pair=clean_pair,
            mode=mode,
            status=status,
            succeeded_tickets=tuple(succeeded),
            failed_tickets=tuple(failed),
            retcodes=tuple(retcodes),
            comments=tuple(comments),
        )

    @staticmethod
    def _validate_modify_sl(
        side: Side,
        new_sl: float,
        current_sl: float,
        quote: Mt5Quote,
        min_dist: float,
    ) -> tuple[Literal["OK", "NOOP", "REJECTED"], str | None]:
        if current_sl > 0.0:
            if side == "long" and current_sl >= new_sl - EPS:
                return ("NOOP", "SL_ALREADY_AT_OR_BETTER")
            if side == "short" and current_sl <= new_sl + EPS:
                return ("NOOP", "SL_ALREADY_AT_OR_BETTER")

        if side == "long":
            if new_sl >= quote.bid - EPS:
                return ("REJECTED", "INVALID_SL_SIDE")
            if (quote.bid - new_sl) + EPS < min_dist:
                return ("REJECTED", "STOPS_LEVEL_TOO_CLOSE")
        else:
            if new_sl <= quote.ask + EPS:
                return ("REJECTED", "INVALID_SL_SIDE")
            if (new_sl - quote.ask) + EPS < min_dist:
                return ("REJECTED", "STOPS_LEVEL_TOO_CLOSE")
        return ("OK", None)

    def modify_position_sltp(
        self,
        ticket: int,
        pair: str,
        new_sl: float,
        existing_tp: float,
    ) -> ModifyResult:
        """Modify an open MT5 position's SL monotonically while explicitly preserving TP."""
        clean_ticket = _require_positive_int(ticket, "ticket")
        clean_pair = validate_pair(pair)
        clean_sl = _require_positive_finite(new_sl, "new_sl")
        clean_tp = _require_non_negative_finite(existing_tp, "existing_tp")

        self.assert_trading_allowed()
        backend = self._get_backend()
        symbol = self.map_pair_to_symbol(clean_pair)

        last_retcode = TRADE_RETCODE_REJECT
        last_comment = ""
        digits = 0
        min_dist = 0.0
        norm_sl = clean_sl
        norm_tp = clean_tp

        for attempt in range(self._max_send_attempts):
            if attempt > 0:
                if self._retry_delay_sec > 0:
                    self._sleep_fn(self._retry_delay_sec)
                self.ensure_connected()

            info = backend.symbol_info(symbol)
            if info is None:
                if attempt == 0:
                    raise Mt5SymbolError(f"MT5 symbol_info missing for {symbol!r}")
            else:
                digits = _require_non_negative_int(
                    getattr(info, "digits", None), "symbol_info.digits"
                )
                point = _require_positive_finite(
                    getattr(info, "point", None), "symbol_info.point"
                )
                stops_level = _require_non_negative_int(
                    getattr(info, "trade_stops_level", 0), "symbol_info.trade_stops_level"
                )
                min_dist = stops_level * point
                norm_sl = float(round(clean_sl, digits))
                norm_tp = float(round(clean_tp, digits))

            raw_positions = backend.positions_get(symbol=symbol)
            if raw_positions is None:
                raise Mt5ConnectionError(
                    f"MT5 positions_get failed: {backend.last_error()!r}"
                )
            pos = next(
                (p for p in raw_positions if int(getattr(p, "ticket", 0)) == clean_ticket),
                None,
            )
            if pos is None:
                return ModifyResult(
                    ticket=clean_ticket,
                    pair=clean_pair,
                    status="REJECTED",
                    sl=norm_sl,
                    tp=norm_tp,
                    reason="POSITION_NOT_FOUND",
                )

            pos_type = int(getattr(pos, "type", POSITION_TYPE_BUY))
            side: Side = "long" if pos_type == POSITION_TYPE_BUY else "short"
            current_sl = float(getattr(pos, "sl", 0.0))
            quote = self.get_live_quote(clean_pair)

            verdict, verdict_reason = self._validate_modify_sl(
                side, norm_sl, current_sl, quote, min_dist
            )
            if verdict == "NOOP":
                return ModifyResult(
                    ticket=clean_ticket,
                    pair=clean_pair,
                    status="NOOP",
                    sl=float(round(current_sl, digits)),
                    tp=norm_tp,
                    reason=verdict_reason,
                )
            if verdict == "REJECTED":
                return ModifyResult(
                    ticket=clean_ticket,
                    pair=clean_pair,
                    status="REJECTED",
                    sl=norm_sl,
                    tp=norm_tp,
                    reason=verdict_reason,
                )

            request: dict[str, Any] = {
                "action": TRADE_ACTION_SLTP,
                "position": int(clean_ticket),
                "symbol": symbol,
                "sl": float(norm_sl),
                "tp": float(norm_tp),
                "magic": int(getattr(pos, "magic", self._config.magic_base)),
            }
            check_ok, check_code, check_msg = self._run_order_check(backend, request)
            if not check_ok:
                return ModifyResult(
                    ticket=clean_ticket,
                    pair=clean_pair,
                    status="REJECTED",
                    sl=norm_sl,
                    tp=norm_tp,
                    retcode=check_code,
                    reason="ORDER_CHECK_FAILED",
                    comment=check_msg,
                )

            res = backend.order_send(request)
            if res is None:
                last_retcode = TRADE_RETCODE_CONNECTION
                last_comment = f"order_send returned None: {backend.last_error()!r}"
                continue
            last_retcode = int(getattr(res, "retcode", TRADE_RETCODE_REJECT))
            last_comment = str(getattr(res, "comment", ""))
            if last_retcode in _DEAL_SUCCESS_RETCODES:
                return ModifyResult(
                    ticket=clean_ticket,
                    pair=clean_pair,
                    status="MODIFIED",
                    sl=norm_sl,
                    tp=norm_tp,
                    retcode=last_retcode,
                    comment=last_comment,
                )
            if last_retcode not in TRANSIENT_RETCODES:
                break

        return ModifyResult(
            ticket=clean_ticket,
            pair=clean_pair,
            status="FAILED",
            sl=norm_sl,
            tp=norm_tp,
            retcode=last_retcode,
            reason="SLTP_MODIFY_FAILED",
            comment=last_comment,
        )


__all__ = [
    "ACCOUNT_TRADE_MODE_CONTEST",
    "ACCOUNT_TRADE_MODE_DEMO",
    "ACCOUNT_TRADE_MODE_REAL",
    "DEAL_ENTRY_IN",
    "DEAL_ENTRY_INOUT",
    "DEAL_ENTRY_OUT",
    "DEAL_ENTRY_OUT_BY",
    "DEAL_TYPE_BALANCE",
    "DEAL_TYPE_BUY",
    "DEAL_TYPE_SELL",
    "DEFAULT_CONNECT_ATTEMPTS",
    "DEFAULT_DEVIATION_POINTS",
    "DEFAULT_MT5_MAGIC_BASE",
    "DEFAULT_RETRY_DELAY_SEC",
    "DEFAULT_SEND_ATTEMPTS",
    "EPS",
    "MT5_COMMENT_MAX_LEN",
    "ORDER_FILLING_FOK",
    "ORDER_FILLING_IOC",
    "ORDER_FILLING_RETURN",
    "ORDER_TIME_GTC",
    "ORDER_TYPE_BUY",
    "ORDER_TYPE_BUY_LIMIT",
    "ORDER_TYPE_SELL",
    "ORDER_TYPE_SELL_LIMIT",
    "POSITION_TYPE_BUY",
    "POSITION_TYPE_SELL",
    "RES_S_OK",
    "SYMBOL_FILLING_FOK",
    "SYMBOL_FILLING_IOC",
    "SYMBOL_TRADE_MODE_CLOSEONLY",
    "SYMBOL_TRADE_MODE_DISABLED",
    "SYMBOL_TRADE_MODE_FULL",
    "SYMBOL_TRADE_MODE_LONGONLY",
    "SYMBOL_TRADE_MODE_SHORTONLY",
    "TRADE_ACTION_DEAL",
    "TRADE_ACTION_PENDING",
    "TRADE_ACTION_REMOVE",
    "TRADE_ACTION_SLTP",
    "TRADE_RETCODE_CANCEL",
    "TRADE_RETCODE_CONNECTION",
    "TRADE_RETCODE_DONE",
    "TRADE_RETCODE_DONE_PARTIAL",
    "TRADE_RETCODE_INVALID_FILL",
    "TRADE_RETCODE_INVALID_PRICE",
    "TRADE_RETCODE_INVALID_STOPS",
    "TRADE_RETCODE_INVALID_VOLUME",
    "TRADE_RETCODE_NO_MONEY",
    "TRADE_RETCODE_PLACED",
    "TRADE_RETCODE_PRICE_CHANGED",
    "DEFAULT_MAX_ENTRY_DRIFT_PIPS",
    "DEFAULT_MAX_ENTRY_DRIFT_SL_FRAC",
    "TRADE_RETCODE_PRICE_OFF",
    "TRADE_RETCODE_REJECT",
    "TRADE_RETCODE_REQUOTE",
    "TRADE_RETCODE_TIMEOUT",
    "TRANSIENT_RETCODES",
    "ActionResult",
    "BrokerPendingOrder",
    "BrokerPosition",
    "ExecutionResult",
    "ModifyResult",
    "Mt5Backend",
    "Mt5Config",
    "Mt5ConnectionError",
    "Mt5Error",
    "Mt5Quote",
    "Mt5SafetyError",
    "Mt5SymbolError",
    "Mt5Worker",
    "PreparedPrices",
    "build_idea_id",
    "check_basis_and_prepare_prices",
    "create_default_mt5_backend",
    "encode_leg_comment",
    "load_mt5_config",
    "magic_for_mode",
    "parse_leg_comment",
    "resolve_filling_mode",
    "resolve_symbol_name",
]
