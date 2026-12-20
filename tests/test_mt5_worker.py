"""Offline unit and behavioral tests for ``execution/mt5_worker.py``."""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from core.types import (
    AccountState,
    LifecycleAction,
    Mode,
    OrderPlan,
    ScoreResult,
    Side,
    SizedOrderPlan,
    SymbolSpec,
)
from execution import mt5_worker
from execution.mt5_worker import (
    ACCOUNT_TRADE_MODE_CONTEST,
    ACCOUNT_TRADE_MODE_DEMO,
    ACCOUNT_TRADE_MODE_REAL,
    DEAL_ENTRY_IN,
    DEAL_ENTRY_INOUT,
    DEAL_ENTRY_OUT,
    DEAL_TYPE_BALANCE,
    DEAL_TYPE_BUY,
    DEAL_TYPE_SELL,
    DEFAULT_MT5_MAGIC_BASE,
    ORDER_FILLING_FOK,
    ORDER_FILLING_IOC,
    ORDER_FILLING_RETURN,
    ORDER_TYPE_BUY,
    ORDER_TYPE_BUY_LIMIT,
    ORDER_TYPE_SELL,
    ORDER_TYPE_SELL_LIMIT,
    POSITION_TYPE_BUY,
    POSITION_TYPE_SELL,
    RES_S_OK,
    SYMBOL_FILLING_FOK,
    SYMBOL_FILLING_IOC,
    TRADE_ACTION_DEAL,
    TRADE_ACTION_PENDING,
    TRADE_ACTION_REMOVE,
    TRADE_ACTION_SLTP,
    TRADE_RETCODE_CONNECTION,
    TRADE_RETCODE_DONE,
    TRADE_RETCODE_DONE_PARTIAL,
    TRADE_RETCODE_INVALID_STOPS,
    TRADE_RETCODE_NO_MONEY,
    TRADE_RETCODE_PLACED,
    TRADE_RETCODE_PRICE_CHANGED,
    TRADE_RETCODE_PRICE_OFF,
    TRADE_RETCODE_REJECT,
    TRADE_RETCODE_REQUOTE,
    TRADE_RETCODE_TIMEOUT,
    ActionResult,
    BrokerPendingOrder,
    BrokerPosition,
    ExecutionResult,
    ModifyResult,
    Mt5Config,
    Mt5ConnectionError,
    Mt5Quote,
    Mt5SafetyError,
    Mt5SymbolError,
    Mt5Worker,
    PreparedPrices,
    check_basis_and_prepare_prices,
    create_default_mt5_backend,
    encode_leg_comment,
    load_mt5_config,
    magic_for_mode,
    parse_leg_comment,
    resolve_filling_mode,
)

DUMMY_PASSWORD = "dummy-mt5-password-do-not-leak-98765"
BASE_UTC = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)


@dataclass
class FakeTerminalInfo:
    connected: bool = True
    trade_allowed: bool = True
    build: int = 4755
    name: str = "MetaTrader 5"
    path: str = "C:\\Program Files\\MetaTrader 5"


@dataclass
class FakeAccountInfo:
    login: int = 50123456
    trade_mode: int = ACCOUNT_TRADE_MODE_DEMO
    trade_allowed: bool = True
    equity: float = 10_000.0
    balance: float = 10_000.0
    credit: float = 0.0
    margin: float = 0.0
    margin_free: float = 10_000.0
    currency: str = "USD"
    server: str = "MetaQuotes-Demo"


@dataclass
class FakeSymbolInfo:
    name: str = "EURUSD"
    visible: bool = False
    select: bool = False
    digits: int = 5
    point: float = 0.00001
    trade_tick_size: float = 0.00001
    trade_tick_value: float = 1.0
    volume_min: float = 0.01
    volume_step: float = 0.01
    volume_max: float = 100.0
    trade_stops_level: int = 0
    filling_mode: int = SYMBOL_FILLING_FOK | SYMBOL_FILLING_IOC
    trade_mode: int = 4  # SYMBOL_TRADE_MODE_FULL


@dataclass
class FakeTick:
    time: int = 1_765_792_800
    bid: float = 1.10000
    ask: float = 1.10010
    last: float = 0.0
    volume: int = 0
    time_msc: int = 1_765_792_800_000


@dataclass
class FakePosition:
    ticket: int
    symbol: str
    type: int
    volume: float
    price_open: float
    sl: float
    tp: float
    profit: float = 0.0
    swap: float = 0.0
    magic: int = 0
    comment: str = ""
    time: int = 1_765_792_800


@dataclass
class FakeOrder:
    ticket: int
    symbol: str
    type: int
    volume_initial: float
    volume_current: float
    price_open: float
    sl: float
    tp: float
    magic: int = 0
    comment: str = ""
    time_setup: int = 1_765_792_800


@dataclass
class FakeDeal:
    ticket: int
    order: int
    time: int
    type: int
    entry: int
    magic: int = 0
    position_id: int = 0
    volume: float = 0.1
    price: float = 1.10000
    profit: float = 0.0
    swap: float = 0.0
    commission: float = 0.0
    fee: float = 0.0
    symbol: str = "EURUSD"
    comment: str = ""


@dataclass
class FakeOrderCheckResult:
    retcode: int = 0
    balance: float = 10_000.0
    equity: float = 10_000.0
    profit: float = 0.0
    margin: float = 100.0
    margin_free: float = 9_900.0
    comment: str = "Done"


@dataclass
class FakeOrderSendResult:
    retcode: int = TRADE_RETCODE_DONE
    deal: int = 0
    order: int = 0
    volume: float = 0.0
    price: float = 0.0
    comment: str = "Request executed"


class FakeMt5Backend:
    """Deterministic in-memory MT5 terminal double for offline testing."""

    def __init__(self) -> None:
        self.initialized = False
        self.init_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.shutdown_calls = 0
        self.init_outcomes: list[bool] = []
        self.last_error_value: tuple[int, str] = (RES_S_OK, "Success")
        self.terminal: FakeTerminalInfo | None = FakeTerminalInfo()
        self.account: FakeAccountInfo | None = FakeAccountInfo()
        self.symbols: dict[str, FakeSymbolInfo] = {
            "EURUSD": FakeSymbolInfo(),
            "USDJPY": FakeSymbolInfo(
                name="USDJPY",
                digits=3,
                point=0.001,
                trade_tick_size=0.001,
                trade_tick_value=0.67,
            ),
        }
        self.ticks: dict[str, FakeTick | list[FakeTick | None]] = {
            "EURUSD": FakeTick(),
            "USDJPY": FakeTick(bid=150.000, ask=150.015),
        }
        self.positions: list[FakePosition] = []
        self.orders: list[FakeOrder] = []
        self.deals: list[FakeDeal] | None = []
        self.select_failures: set[str] = set()
        self.check_outcomes: list[FakeOrderCheckResult | None] = []
        self.send_outcomes: list[FakeOrderSendResult | None] = []
        self.check_requests: list[dict[str, Any]] = []
        self.send_requests: list[dict[str, Any]] = []
        self.history_queries: list[tuple[datetime, datetime]] = []
        self.positions_none = False
        self.orders_none = False
        self._next_ticket = 1001

    def initialize(self, *args: Any, **kwargs: Any) -> bool:
        self.init_calls.append((args, dict(kwargs)))
        if self.init_outcomes:
            ok = self.init_outcomes.pop(0)
        else:
            ok = True
        self.initialized = ok
        if not ok:
            self.last_error_value = (-10003, "No IPC connection")
        else:
            self.last_error_value = (RES_S_OK, "Success")
        return ok

    def shutdown(self) -> None:
        self.shutdown_calls += 1
        self.initialized = False

    def last_error(self) -> tuple[int, str]:
        return self.last_error_value

    def terminal_info(self) -> FakeTerminalInfo | None:
        return self.terminal if self.initialized else None

    def account_info(self) -> FakeAccountInfo | None:
        return self.account if self.initialized else None

    def symbol_select(self, symbol: str, enable: bool = True) -> bool:
        if symbol in self.select_failures or symbol not in self.symbols:
            self.last_error_value = (-4, "Symbol not found")
            return False
        self.symbols[symbol].visible = bool(enable)
        self.symbols[symbol].select = bool(enable)
        return True

    def symbol_info(self, symbol: str) -> FakeSymbolInfo | None:
        return self.symbols.get(symbol)

    def symbol_info_tick(self, symbol: str) -> FakeTick | None:
        entry = self.ticks.get(symbol)
        if isinstance(entry, list):
            if not entry:
                return None
            return entry.pop(0) if len(entry) > 1 else entry[0]
        return entry

    def positions_get(self, *, symbol: str | None = None) -> tuple[FakePosition, ...] | None:
        if self.positions_none:
            return None
        if symbol is None:
            return tuple(self.positions)
        return tuple(pos for pos in self.positions if pos.symbol == symbol)

    def orders_get(self, *, symbol: str | None = None) -> tuple[FakeOrder, ...] | None:
        if self.orders_none:
            return None
        if symbol is None:
            return tuple(self.orders)
        return tuple(order for order in self.orders if order.symbol == symbol)

    def history_deals_get(
        self, date_from: datetime, date_to: datetime
    ) -> tuple[FakeDeal, ...] | None:
        self.history_queries.append((date_from, date_to))
        if self.deals is None:
            return None
        return tuple(self.deals)

    def order_check(self, request: dict[str, Any]) -> FakeOrderCheckResult | None:
        self.check_requests.append(dict(request))
        if self.check_outcomes:
            return self.check_outcomes.pop(0)
        return FakeOrderCheckResult()

    def order_send(self, request: dict[str, Any]) -> FakeOrderSendResult | None:
        self.send_requests.append(dict(request))
        if self.send_outcomes:
            outcome = self.send_outcomes.pop(0)
            if outcome is not None and outcome.retcode in (
                TRADE_RETCODE_DONE,
                TRADE_RETCODE_DONE_PARTIAL,
                TRADE_RETCODE_PLACED,
            ):
                self._apply_mutation(request, outcome)
            return outcome

        ticket = self._next_ticket
        self._next_ticket += 1
        action = request["action"]
        if action == TRADE_ACTION_DEAL:
            res = FakeOrderSendResult(
                retcode=TRADE_RETCODE_DONE,
                deal=ticket,
                order=ticket,
                volume=float(request["volume"]),
                price=float(request["price"]),
                comment="Request executed",
            )
            self._apply_mutation(request, res)
            return res
        if action == TRADE_ACTION_PENDING:
            res = FakeOrderSendResult(
                retcode=TRADE_RETCODE_PLACED,
                deal=0,
                order=ticket,
                volume=float(request["volume"]),
                price=float(request["price"]),
                comment="Order placed",
            )
            self._apply_mutation(request, res)
            return res
        if action == TRADE_ACTION_REMOVE:
            res = FakeOrderSendResult(
                retcode=TRADE_RETCODE_DONE,
                order=int(request["order"]),
                comment="Order removed",
            )
            self._apply_mutation(request, res)
            return res
        if action == TRADE_ACTION_SLTP:
            res = FakeOrderSendResult(
                retcode=TRADE_RETCODE_DONE,
                order=int(request["position"]),
                comment="SLTP modified",
            )
            self._apply_mutation(request, res)
            return res
        return FakeOrderSendResult(retcode=TRADE_RETCODE_REJECT, comment="Unknown action")

    def _apply_mutation(
        self, request: dict[str, Any], outcome: FakeOrderSendResult
    ) -> None:
        action = request["action"]
        if action == TRADE_ACTION_DEAL:
            if "position" in request:
                pos_ticket = int(request["position"])
                self.positions = [p for p in self.positions if p.ticket != pos_ticket]
            else:
                ticket = outcome.order or self._next_ticket
                pos_type = (
                    POSITION_TYPE_BUY
                    if request["type"] == ORDER_TYPE_BUY
                    else POSITION_TYPE_SELL
                )
                self.positions.append(
                    FakePosition(
                        ticket=ticket,
                        symbol=request["symbol"],
                        type=pos_type,
                        volume=float(request["volume"]),
                        price_open=float(request["price"]),
                        sl=float(request.get("sl", 0.0)),
                        tp=float(request.get("tp", 0.0)),
                        magic=int(request.get("magic", 0)),
                        comment=str(request.get("comment", "")),
                    )
                )
        elif action == TRADE_ACTION_PENDING:
            ticket = outcome.order or self._next_ticket
            self.orders.append(
                FakeOrder(
                    ticket=ticket,
                    symbol=request["symbol"],
                    type=int(request["type"]),
                    volume_initial=float(request["volume"]),
                    volume_current=float(request["volume"]),
                    price_open=float(request["price"]),
                    sl=float(request.get("sl", 0.0)),
                    tp=float(request.get("tp", 0.0)),
                    magic=int(request.get("magic", 0)),
                    comment=str(request.get("comment", "")),
                )
            )
        elif action == TRADE_ACTION_REMOVE:
            order_ticket = int(request["order"])
            self.orders = [o for o in self.orders if o.ticket != order_ticket]
        elif action == TRADE_ACTION_SLTP:
            pos_ticket = int(request["position"])
            for idx, pos in enumerate(self.positions):
                if pos.ticket == pos_ticket:
                    self.positions[idx] = FakePosition(
                        ticket=pos.ticket,
                        symbol=pos.symbol,
                        type=pos.type,
                        volume=pos.volume,
                        price_open=pos.price_open,
                        sl=float(request["sl"]),
                        tp=float(request["tp"]),
                        profit=pos.profit,
                        swap=pos.swap,
                        magic=pos.magic,
                        comment=pos.comment,
                    )
                    break


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent tests from reading workspace ``.env`` or real credentials."""
    for key in (
        "MT5_PATH",
        "MT5_LOGIN",
        "MT5_DEMO_LOGIN",
        "MT5_PASSWORD",
        "MT5_SERVER",
        "MT5_SYMBOL_SUFFIX",
        "MT5_MAGIC_BASE",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(mt5_worker, "load_dotenv", lambda *args, **kwargs: False)


def _sample_config() -> dict[str, Any]:
    return {
        "pairs": ["EUR_USD"],
        "guards": {
            "weekend_no_new_utc": "19:30",
            "weekend_flat_utc": "20:45",
            "max_basis_pips": 1.0,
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


def _make_plan(
    *,
    pair: str = "EUR_USD",
    mode: Mode = "scalp",
    side: Side = "long",
    order_type: str = "market",
    entry: float = 1.10010,
    stop: float = 1.09810,
    t1: float = 1.10310,
    t2: float = 1.10610,
    r_distance: float = 0.00200,
) -> SizedOrderPlan:
    score = ScoreResult(
        total=80.0,
        factors=(("value", 1.0),),
        weighted_points=(("value", 30.0),),
        raw_metrics=(("spread_r_ratio", 0.05),),
    )
    plan = OrderPlan(
        pair=pair,
        mode=mode,
        setup="rejection" if order_type == "market" else "acceptance",
        side=side,
        edge="val" if side == "long" else "vah",
        order_type=order_type,  # type: ignore[arg-type]
        bar_close_utc=BASE_UTC,
        entry=entry,
        stop=stop,
        t1=t1,
        t2=t2,
        r_distance=r_distance,
        score=score,
        limit_ttl_bars=12 if order_type == "limit" else None,
    )
    return SizedOrderPlan(
        plan=plan,
        total_risk_pct=0.25,
        risk_money=25.0,
        lot_t1=0.06,
        lot_t2=0.06,
    )


def test_no_hard_import_of_metatrader5_at_module_load() -> None:
    """Importing mt5_worker must never eagerly import the binary MetaTrader5 package."""
    assert "MetaTrader5" not in sys.modules


def test_config_loading_and_secret_redaction(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """load_mt5_config reads env vars cleanly and never leaks MT5_PASSWORD."""
    monkeypatch.setenv("MT5_PATH", "C:\\MT5\\terminal64.exe")
    monkeypatch.setenv("MT5_LOGIN", "50123456")
    monkeypatch.setenv("MT5_PASSWORD", DUMMY_PASSWORD)
    monkeypatch.setenv("MT5_SERVER", "MetaQuotes-Demo")
    monkeypatch.setenv("MT5_SYMBOL_SUFFIX", ".pro")
    monkeypatch.setenv("MT5_MAGIC_BASE", "7300")

    cfg = load_mt5_config(config_path=tmp_path / "missing.yaml")

    assert cfg.path == "C:\\MT5\\terminal64.exe"
    assert cfg.login == 50123456
    assert cfg.password == DUMMY_PASSWORD
    assert cfg.server == "MetaQuotes-Demo"
    assert cfg.symbol_suffix == ".pro"
    assert cfg.magic_base == 7300
    assert cfg.allow_real_account is False

    assert DUMMY_PASSWORD not in repr(cfg)
    assert DUMMY_PASSWORD not in str(cfg)

    backend = FakeMt5Backend()
    backend.init_outcomes = [False, False, False]
    worker = Mt5Worker(cfg, backend=backend, sleep_fn=lambda _: None)
    assert DUMMY_PASSWORD not in repr(worker)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(Mt5ConnectionError) as exc_info:
            worker.connect()

    captured = capsys.readouterr()
    assert DUMMY_PASSWORD not in str(exc_info.value)
    assert DUMMY_PASSWORD not in caplog.text
    assert DUMMY_PASSWORD not in captured.out
    assert DUMMY_PASSWORD not in captured.err


def test_load_mt5_config_defaults_and_demo_login_alias(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Defaults work with omitted credentials and MT5_DEMO_LOGIN alias is honored."""
    cfg_default = load_mt5_config(config_path=tmp_path / "missing.yaml")
    assert cfg_default.path is None
    assert cfg_default.login is None
    assert cfg_default.password is None
    assert cfg_default.server is None
    assert cfg_default.symbol_suffix == ""
    assert cfg_default.magic_base == DEFAULT_MT5_MAGIC_BASE
    assert cfg_default.allow_real_account is False

    monkeypatch.setenv("MT5_DEMO_LOGIN", "50999888")
    cfg_alias = load_mt5_config(config_path=tmp_path / "missing.yaml")
    assert cfg_alias.login == 50999888


def test_demo_safety_lock_blocks_real_and_contest_accounts() -> None:
    """Real/contest trade modes must shut down immediately and raise Mt5SafetyError."""
    for bad_mode in (ACCOUNT_TRADE_MODE_REAL, ACCOUNT_TRADE_MODE_CONTEST):
        backend = FakeMt5Backend()
        backend.account = FakeAccountInfo(trade_mode=bad_mode)
        worker = Mt5Worker(Mt5Config(), backend=backend)

        with pytest.raises(Mt5SafetyError, match="non-demo"):
            worker.connect()

        assert backend.shutdown_calls == 1
        assert len(backend.init_calls) == 1  # No retry on safety violation

    # Explicit allow_real_account=True overrides trade_mode block
    real_backend = FakeMt5Backend()
    real_backend.account = FakeAccountInfo(trade_mode=ACCOUNT_TRADE_MODE_REAL)
    real_worker = Mt5Worker(Mt5Config(allow_real_account=True), backend=real_backend)
    real_worker.connect()
    assert real_backend.initialized is True


def test_demo_login_mismatch_and_trade_allowed_checks() -> None:
    """Configured login must match live account login, and trade_allowed=False blocks execution."""
    backend = FakeMt5Backend()
    backend.account = FakeAccountInfo(login=999999, trade_mode=ACCOUNT_TRADE_MODE_DEMO)
    worker = Mt5Worker(Mt5Config(login=50123456), backend=backend)
    with pytest.raises(Mt5SafetyError, match="login mismatch"):
        worker.connect()
    assert backend.shutdown_calls == 1

    # Demo account with AutoTrading disabled on terminal or account fails cleanly
    for term_ok, acct_ok in ((False, True), (True, False)):
        b2 = FakeMt5Backend()
        b2.terminal = FakeTerminalInfo(trade_allowed=term_ok)
        b2.account = FakeAccountInfo(trade_allowed=acct_ok)
        w2 = Mt5Worker(Mt5Config(), backend=b2)
        w2.connect()
        with pytest.raises(Mt5SafetyError, match="disabled"):
            w2.assert_trading_allowed()


def test_connect_attaches_without_credentials_and_recovers_after_disconnect() -> None:
    """Empty credentials call initialize() cleanly; transient disconnect retries up to 3 attempts."""
    backend = FakeMt5Backend()
    backend.init_outcomes = [False, False, True]
    sleeps: list[float] = []
    worker = Mt5Worker(
        Mt5Config(),
        backend=backend,
        max_connect_attempts=3,
        retry_delay_sec=0.25,
        sleep_fn=sleeps.append,
    )

    worker.connect()
    assert len(backend.init_calls) == 3
    assert backend.init_calls[0] == ((), {})
    assert sleeps == [0.25, 0.25]

    # Simulate mid-session terminal disconnect, then verify ensure_connected recovers cleanly
    backend.initialized = False
    backend.init_outcomes = [False, True]
    worker.ensure_connected()
    assert backend.initialized is True
    assert len(backend.init_calls) == 5


def test_pair_mapping_with_suffix_override_and_tradable_validation() -> None:
    """map_pair_to_symbol handles suffix, explicit overrides, and rejects untradable symbols."""
    backend = FakeMt5Backend()
    backend.symbols["EURUSD.r"] = FakeSymbolInfo(name="EURUSD.r")
    backend.symbols["CUSTOM_EU"] = FakeSymbolInfo(name="CUSTOM_EU")
    backend.symbols["GBPUSD.r"] = FakeSymbolInfo(name="GBPUSD.r", trade_mode=0)

    worker = Mt5Worker(
        Mt5Config(symbol_suffix=".r"),
        backend=backend,
        symbol_overrides={"EUR_USD": "CUSTOM_EU"},
    )
    assert worker.map_pair_to_symbol("EUR_USD") == "CUSTOM_EU"
    assert backend.symbols["CUSTOM_EU"].select is True

    # Explicit suffix argument without override uses suffix
    worker_plain = Mt5Worker(Mt5Config(symbol_suffix=".r"), backend=backend)
    assert worker_plain.map_pair_to_symbol("EUR_USD") == "EURUSD.r"

    with pytest.raises(Mt5SymbolError, match="not tradable"):
        worker_plain.map_pair_to_symbol("GBP_USD")

    with pytest.raises(Mt5SymbolError, match="Failed to select"):
        worker_plain.map_pair_to_symbol("AUD_USD")


def test_get_symbol_spec_5digit_eurusd_and_3digit_usdjpy() -> None:
    """SymbolSpec derives 10*point pip_size for 5-digit and 3-digit FX pairs."""
    backend = FakeMt5Backend()
    worker = Mt5Worker(Mt5Config(), backend=backend)

    eu_spec = worker.get_symbol_spec("EUR_USD")
    assert isinstance(eu_spec, SymbolSpec)
    assert eu_spec.pair == "EUR_USD"
    assert eu_spec.tick_size == pytest.approx(0.00001)
    assert eu_spec.tick_value == pytest.approx(1.0)
    assert eu_spec.pip_size == pytest.approx(0.0001)
    assert eu_spec.volume_min == pytest.approx(0.01)
    assert eu_spec.volume_step == pytest.approx(0.01)
    assert eu_spec.volume_max == pytest.approx(100.0)

    jy_spec = worker.get_symbol_spec("USD_JPY")
    assert jy_spec.pair == "USD_JPY"
    assert jy_spec.tick_size == pytest.approx(0.001)
    assert jy_spec.tick_value == pytest.approx(0.67)
    assert jy_spec.pip_size == pytest.approx(0.01)


def test_get_live_quote_valid_and_rejects_bad_ticks() -> None:
    """get_live_quote returns mid/spread and rejects zero, NaN, or inverted quotes."""
    backend = FakeMt5Backend()
    backend.ticks["EURUSD"] = FakeTick(time=1_765_792_800, bid=1.10000, ask=1.10012)
    worker = Mt5Worker(Mt5Config(), backend=backend)

    quote = worker.get_live_quote("EUR_USD")
    assert isinstance(quote, Mt5Quote)
    assert quote.pair == "EUR_USD"
    assert quote.symbol == "EURUSD"
    assert quote.bid == pytest.approx(1.10000)
    assert quote.ask == pytest.approx(1.10012)
    assert quote.mid == pytest.approx(1.10006)
    assert quote.spread == pytest.approx(0.00012)
    assert quote.time_utc == datetime.fromtimestamp(1_765_792_800, tz=UTC)

    for bad_tick in (
        FakeTick(bid=0.0, ask=1.10010),
        FakeTick(bid=1.10000, ask=float("nan")),
        FakeTick(bid=1.10020, ask=1.10010),  # inverted
    ):
        backend.ticks["EURUSD"] = bad_tick
        with pytest.raises(Mt5SymbolError):
            worker.get_live_quote("EUR_USD")


def test_get_account_state_aggregates_floating_and_utc_day_realized_deals() -> None:
    """AccountState sums open profit+swap and closed UTC-day deal profit+swap+commission+fee."""
    backend = FakeMt5Backend()
    backend.account = FakeAccountInfo(equity=10_145.0, balance=10_050.0)
    backend.positions = [
        FakePosition(
            ticket=1,
            symbol="EURUSD",
            type=POSITION_TYPE_BUY,
            volume=0.1,
            price_open=1.1,
            sl=1.09,
            tp=1.12,
            profit=100.0,
            swap=-5.0,
            magic=707002,
        ),
        FakePosition(
            ticket=2,
            symbol="EURUSD",
            type=POSITION_TYPE_SELL,
            volume=0.1,
            price_open=1.1,
            sl=1.11,
            tp=1.08,
            profit=2.0,
            swap=-2.0,
            magic=0,  # manual position still affects account floating PnL
        ),
    ]
    now_utc = datetime(2026, 12, 15, 14, 30, tzinfo=UTC)
    midnight = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)
    yesterday_ts = int((midnight - timedelta(minutes=5)).timestamp())
    today_ts = int((midnight + timedelta(hours=3)).timestamp())

    backend.deals = [
        # Closed trade today -> included (80 - 2 - 3.5 - 0.5 = 74.0)
        FakeDeal(
            ticket=11,
            order=101,
            time=today_ts,
            type=DEAL_TYPE_SELL,
            entry=DEAL_ENTRY_OUT,
            profit=80.0,
            swap=-2.0,
            commission=-3.5,
            fee=-0.5,
        ),
        # Reversal closing deal today -> included (-20 - 1 - 2 - 0 = -23.0)
        FakeDeal(
            ticket=12,
            order=102,
            time=today_ts + 60,
            type=DEAL_TYPE_BUY,
            entry=DEAL_ENTRY_INOUT,
            profit=-20.0,
            swap=-1.0,
            commission=-2.0,
            fee=0.0,
        ),
        # Open entry deal -> excluded (not closed)
        FakeDeal(
            ticket=13,
            order=103,
            time=today_ts + 120,
            type=DEAL_TYPE_BUY,
            entry=DEAL_ENTRY_IN,
            profit=0.0,
            commission=-3.5,
        ),
        # Balance deposit -> excluded
        FakeDeal(
            ticket=14,
            order=0,
            time=today_ts + 180,
            type=DEAL_TYPE_BALANCE,
            entry=DEAL_ENTRY_IN,
            profit=5000.0,
        ),
        # Yesterday deal -> excluded even if backend returned it
        FakeDeal(
            ticket=15,
            order=105,
            time=yesterday_ts,
            type=DEAL_TYPE_SELL,
            entry=DEAL_ENTRY_OUT,
            profit=999.0,
        ),
    ]

    worker = Mt5Worker(Mt5Config(), backend=backend)
    acct = worker.get_account_state(utc_day_start_equity=10_000.0, now_utc=now_utc)

    assert isinstance(acct, AccountState)
    assert backend.history_queries == [(midnight, now_utc)]
    assert acct.equity == pytest.approx(10_145.0)
    assert acct.utc_day_start_equity == pytest.approx(10_000.0)
    assert acct.floating_pnl == pytest.approx(95.0)
    assert acct.realized_pnl_utc_today == pytest.approx(51.0)

    # Fallback to equity - balance when positions_get returns None
    backend.positions_none = True
    acct_fallback = worker.get_account_state(
        utc_day_start_equity=10_000.0, now_utc=now_utc
    )
    assert acct_fallback.floating_pnl == pytest.approx(95.0)


def test_magic_number_isolation_ignores_manual_and_foreign_ea_orders() -> None:
    """Managed position and order readers filter strictly to ADAM V7 magic numbers."""
    backend = FakeMt5Backend()
    worker = Mt5Worker(Mt5Config(magic_base=707000), backend=backend)
    swing_magic = worker.magic_for_mode("swing")
    scalp_magic = worker.magic_for_mode("scalp")
    assert swing_magic != scalp_magic
    assert swing_magic in worker.managed_magics
    assert scalp_magic in worker.managed_magics

    backend.positions = [
        FakePosition(
            ticket=1,
            symbol="EURUSD",
            type=POSITION_TYPE_BUY,
            volume=0.10,
            price_open=1.10000,
            sl=1.09800,
            tp=1.10300,
            magic=scalp_magic,
            comment="V7:sc_123:T1",
        ),
        FakePosition(
            ticket=2,
            symbol="EURUSD",
            type=POSITION_TYPE_BUY,
            volume=0.50,
            price_open=1.10000,
            sl=1.09000,
            tp=1.12000,
            magic=0,  # Manual trade
            comment="manual",
        ),
        FakePosition(
            ticket=3,
            symbol="EURUSD",
            type=POSITION_TYPE_SELL,
            volume=0.20,
            price_open=1.10000,
            sl=1.11000,
            tp=1.09000,
            magic=999999,  # Other EA
            comment="other-ea",
        ),
    ]
    backend.orders = [
        FakeOrder(
            ticket=10,
            symbol="EURUSD",
            type=ORDER_TYPE_BUY_LIMIT,
            volume_initial=0.10,
            volume_current=0.10,
            price_open=1.09900,
            sl=1.09700,
            tp=1.10200,
            magic=swing_magic,
            comment="V7:sw_456:T2",
        ),
        FakeOrder(
            ticket=11,
            symbol="EURUSD",
            type=ORDER_TYPE_SELL_LIMIT,
            volume_initial=0.25,
            volume_current=0.25,
            price_open=1.10500,
            sl=1.10800,
            tp=1.10000,
            magic=888888,  # Other EA
        ),
    ]

    managed_pos = worker.get_managed_positions("EUR_USD")
    assert len(managed_pos) == 1
    assert isinstance(managed_pos[0], BrokerPosition)
    assert managed_pos[0].ticket == 1
    assert managed_pos[0].idea_id == "sc_123"
    assert managed_pos[0].leg == "T1"
    assert managed_pos[0].mode == "scalp"

    managed_ord = worker.get_managed_orders("EUR_USD")
    assert len(managed_ord) == 1
    assert isinstance(managed_ord[0], BrokerPendingOrder)
    assert managed_ord[0].ticket == 10
    assert managed_ord[0].idea_id == "sw_456"
    assert managed_ord[0].leg == "T2"
    assert managed_ord[0].mode == "swing"


def test_comment_encoding_round_trip_and_31_char_limit() -> None:
    """encode_leg_comment/parse_leg_comment round-trip cleanly and reject >31 char comments."""
    c1 = encode_leg_comment("EURUSD_sc_1765792800", "T1")
    c2 = encode_leg_comment("EURUSD_sc_1765792800", "T2")
    assert len(c1) <= 31
    assert len(c2) <= 31
    assert parse_leg_comment(c1) == ("EURUSD_sc_1765792800", "T1")
    assert parse_leg_comment(c2) == ("EURUSD_sc_1765792800", "T2")

    # Max exact 25-char idea_id -> 3 + 25 + 3 = 31 chars
    max_id = "A" * 25
    max_comment = encode_leg_comment(max_id, "T1")
    assert len(max_comment) == 31
    assert parse_leg_comment(max_comment) == (max_id, "T1")

    # 26-char idea_id -> 32 chars -> ValueError
    with pytest.raises(ValueError, match="31"):
        encode_leg_comment("A" * 26, "T1")

    with pytest.raises(ValueError):
        encode_leg_comment("", "T1")

    assert parse_leg_comment("") is None
    assert parse_leg_comment("[tp]") is None
    assert parse_leg_comment("V7:abc:T3") is None


def test_basis_guard_normalization_stops_level_and_filling_mode() -> None:
    """check_basis_and_prepare_prices shifts by basis, checks spread/stops, and resolves filling."""
    assert resolve_filling_mode(SYMBOL_FILLING_FOK | SYMBOL_FILLING_IOC) == ORDER_FILLING_FOK
    assert resolve_filling_mode(SYMBOL_FILLING_IOC) == ORDER_FILLING_IOC
    assert resolve_filling_mode(0) == ORDER_FILLING_RETURN

    cfg = _sample_config()
    spec = SymbolSpec(
        pair="EUR_USD",
        tick_size=0.00001,
        tick_value=1.0,
        pip_size=0.0001,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=100.0,
    )
    info = FakeSymbolInfo(digits=5, point=0.00001, trade_stops_level=10, filling_mode=SYMBOL_FILLING_IOC)

    # Basis +0.5 pips (within max_basis_pips=1.0) -> shifts stop/t1/t2 and rounds to 5 digits
    sized = _make_plan(
        order_type="limit",
        side="long",
        entry=1.10000,
        stop=1.09800,
        t1=1.10300,
        t2=1.10600,
    )
    oanda_mid = 1.10100
    mt5_quote = Mt5Quote(
        pair="EUR_USD",
        symbol="EURUSD",
        bid=1.10100,
        ask=1.10110,
        mid=1.10105,
        spread=0.00010,
        time_utc=BASE_UTC,
    )
    prepared = check_basis_and_prepare_prices(
        sized.plan, oanda_mid, mt5_quote, spec, info, cfg, idea_id="test_1"
    )
    assert isinstance(prepared, PreparedPrices)
    assert prepared.basis == pytest.approx(0.00005)
    assert prepared.entry == pytest.approx(1.10005)
    assert prepared.stop == pytest.approx(1.09805)
    assert prepared.t1 == pytest.approx(1.10305)
    assert prepared.t2 == pytest.approx(1.10605)
    assert prepared.filling_mode == ORDER_FILLING_IOC

    # Basis > 1.0 pip -> BASIS_TOO_WIDE
    wide_quote = Mt5Quote(
        pair="EUR_USD",
        symbol="EURUSD",
        bid=1.10115,
        ask=1.10125,
        mid=1.10120,  # +2.0 pips vs 1.10100
        spread=0.00010,
        time_utc=BASE_UTC,
    )
    rej_basis = check_basis_and_prepare_prices(
        sized.plan, oanda_mid, wide_quote, spec, info, cfg, idea_id="test_1"
    )
    assert isinstance(rej_basis, ExecutionResult)
    assert rej_basis.status == "REJECTED"
    assert rej_basis.reason == "BASIS_TOO_WIDE"

    # MT5 spread > 1.5 pips -> SPREAD_TOO_WIDE
    wide_spread_quote = Mt5Quote(
        pair="EUR_USD",
        symbol="EURUSD",
        bid=1.10090,
        ask=1.10110,
        mid=1.10100,
        spread=0.00020,  # 2.0 pips
        time_utc=BASE_UTC,
    )
    rej_spread = check_basis_and_prepare_prices(
        sized.plan, oanda_mid, wide_spread_quote, spec, info, cfg, idea_id="test_1"
    )
    assert isinstance(rej_spread, ExecutionResult)
    assert rej_spread.status == "REJECTED"
    assert rej_spread.reason == "SPREAD_TOO_WIDE"

    # Stops level too close (trade_stops_level = 100 points = 10 pips, stop is 20 pips but ask-entry is only 10.5? Wait: set trade_stops_level=250 = 25 pips)
    strict_info = FakeSymbolInfo(digits=5, point=0.00001, trade_stops_level=250)
    rej_stops = check_basis_and_prepare_prices(
        sized.plan, oanda_mid, mt5_quote, spec, strict_info, cfg, idea_id="test_1"
    )
    assert isinstance(rej_stops, ExecutionResult)
    assert rej_stops.status == "REJECTED"
    assert rej_stops.reason == "STOPS_LEVEL_TOO_CLOSE"


def test_execute_plan_market_two_legs_and_idempotency() -> None:
    """Market execution sends two 50/50 DEAL legs with T1/T2 comments and blocks duplicates."""
    backend = FakeMt5Backend()
    backend.ticks["EURUSD"] = FakeTick(bid=1.10000, ask=1.10010)  # mid=1.10005
    worker = Mt5Worker(Mt5Config(), backend=backend, deviation_points=15)
    sized = _make_plan(
        order_type="market",
        side="long",
        entry=1.10010,
        stop=1.09810,
        t1=1.10310,
        t2=1.10610,
    )
    cfg = _sample_config()

    res = worker.execute_plan(sized, oanda_mid=1.10005, config=cfg, idea_id="sc_100")
    assert res.status == "FILLED"
    assert res.leg_t1_ticket is not None
    assert res.leg_t2_ticket is not None
    assert res.leg_t1_ticket != res.leg_t2_ticket
    assert len(backend.check_requests) == 2
    assert len(backend.send_requests) == 2

    req1, req2 = backend.send_requests
    assert req1["action"] == TRADE_ACTION_DEAL
    assert req1["type"] == ORDER_TYPE_BUY
    assert req1["volume"] == pytest.approx(0.06)
    assert req1["price"] == pytest.approx(1.10010)
    assert req1["sl"] == pytest.approx(1.09810)
    assert req1["tp"] == pytest.approx(1.10310)
    assert req1["deviation"] == 15
    assert req1["magic"] == worker.magic_for_mode("scalp")
    assert req1["comment"] == "V7:sc_100:T1"

    assert req2["volume"] == pytest.approx(0.06)
    assert req2["sl"] == pytest.approx(1.09810)
    assert req2["tp"] == pytest.approx(1.10610)
    assert req2["comment"] == "V7:sc_100:T2"

    # Second call with same idea_id -> DUPLICATE_IGNORED, zero new order_send calls
    dup_res = worker.execute_plan(sized, oanda_mid=1.10005, config=cfg, idea_id="sc_100")
    assert dup_res.status == "DUPLICATE_IGNORED"
    assert dup_res.leg_t1_ticket == res.leg_t1_ticket
    assert dup_res.leg_t2_ticket == res.leg_t2_ticket
    assert len(backend.send_requests) == 2


def test_execute_plan_limit_two_legs_and_atomic_cancel_on_leg2_failure() -> None:
    """Pending limits place BUY_LIMIT/SELL_LIMIT legs and atomically cancel Leg 1 if Leg 2 fails."""
    backend = FakeMt5Backend()
    backend.ticks["EURUSD"] = FakeTick(bid=1.10100, ask=1.10110)
    worker = Mt5Worker(Mt5Config(), backend=backend)
    sized = _make_plan(
        mode="swing",
        order_type="limit",
        side="long",
        entry=1.10000,
        stop=1.09800,
        t1=1.10300,
        t2=1.10600,
    )
    cfg = _sample_config()

    res = worker.execute_plan(sized, oanda_mid=1.10105, config=cfg, idea_id="sw_200")
    assert res.status == "PLACED"
    assert len(backend.orders) == 2
    assert backend.send_requests[0]["action"] == TRADE_ACTION_PENDING
    assert backend.send_requests[0]["type"] == ORDER_TYPE_BUY_LIMIT
    assert backend.send_requests[0]["magic"] == worker.magic_for_mode("swing")

    # Now test Leg 1 succeeds, Leg 2 fails with non-transient NO_MONEY -> Leg 1 cancelled atomically
    backend2 = FakeMt5Backend()
    backend2.ticks["EURUSD"] = FakeTick(bid=1.10100, ask=1.10110)
    backend2.send_outcomes = [
        FakeOrderSendResult(retcode=TRADE_RETCODE_PLACED, order=5501),
        FakeOrderSendResult(retcode=TRADE_RETCODE_NO_MONEY, comment="No money"),
        FakeOrderSendResult(retcode=TRADE_RETCODE_DONE, order=5501),  # cancel Leg 1
    ]
    worker2 = Mt5Worker(Mt5Config(), backend=backend2)
    res2 = worker2.execute_plan(sized, oanda_mid=1.10105, config=cfg, idea_id="sw_201")
    assert res2.status == "REJECTED"
    assert res2.leg_t2_retcode == TRADE_RETCODE_NO_MONEY
    assert backend2.orders == []
    assert backend2.send_requests[2]["action"] == TRADE_ACTION_REMOVE
    assert backend2.send_requests[2]["order"] == 5501


def test_execute_plan_requote_retry_and_partial_fill_reporting(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Transient REQUOTE retries with fresh quote; market Leg 2 failure logs critical PARTIAL_FILL."""
    # Case 1: Transient REQUOTE on Leg 1 succeeds on attempt 2 with refreshed quote
    backend = FakeMt5Backend()
    backend.ticks["EURUSD"] = [
        FakeTick(bid=1.10000, ask=1.10010),  # initial quote
        FakeTick(bid=1.10002, ask=1.10012),  # refreshed quote after REQUOTE (basis +0.2 pip)
        FakeTick(bid=1.10002, ask=1.10012),
    ]
    backend.send_outcomes = [
        FakeOrderSendResult(retcode=TRADE_RETCODE_REQUOTE, comment="Requote"),
        FakeOrderSendResult(retcode=TRADE_RETCODE_DONE, order=7001, deal=7001),
        FakeOrderSendResult(retcode=TRADE_RETCODE_DONE, order=7002, deal=7002),
    ]
    sleeps: list[float] = []
    worker = Mt5Worker(Mt5Config(), backend=backend, retry_delay_sec=0.1, sleep_fn=sleeps.append)
    sized = _make_plan(order_type="market", side="long")

    res = worker.execute_plan(sized, oanda_mid=1.10005, config=_sample_config(), idea_id="rq_1")
    assert res.status == "FILLED"
    assert res.leg_t1_ticket == 7001
    assert res.leg_t2_ticket == 7002
    assert backend.send_requests[1]["price"] == pytest.approx(1.10012)
    assert sleeps == [0.1]

    # Case 2: Market Leg 1 fills, Leg 2 fails permanently -> explicit PARTIAL_FILL + critical log
    backend2 = FakeMt5Backend()
    backend2.ticks["EURUSD"] = FakeTick(bid=1.10000, ask=1.10010)
    backend2.send_outcomes = [
        FakeOrderSendResult(retcode=TRADE_RETCODE_DONE, order=8001, deal=8001),
        FakeOrderSendResult(retcode=TRADE_RETCODE_REJECT, comment="Rejected T2"),
    ]
    worker2 = Mt5Worker(Mt5Config(), backend=backend2, sleep_fn=lambda _: None)

    with caplog.at_level(logging.CRITICAL):
        partial_res = worker2.execute_plan(
            sized, oanda_mid=1.10005, config=_sample_config(), idea_id="pf_1"
        )

    assert partial_res.status == "PARTIAL_FILL"
    assert partial_res.leg_t1_ticket == 8001
    assert partial_res.leg_t2_ticket is None
    assert partial_res.leg_t2_retcode == TRADE_RETCODE_REJECT
    assert "PARTIAL_LEG_FILL" in caplog.text
    assert "pf_1" in caplog.text


def test_execute_plan_single_existing_leg_places_only_missing_leg() -> None:
    """If T1 already exists on account, execute_plan only submits missing T2."""
    backend = FakeMt5Backend()
    backend.ticks["EURUSD"] = FakeTick(bid=1.10100, ask=1.10110)
    worker = Mt5Worker(Mt5Config(), backend=backend)
    backend.orders.append(
        FakeOrder(
            ticket=9001,
            symbol="EURUSD",
            type=ORDER_TYPE_BUY_LIMIT,
            volume_initial=0.06,
            volume_current=0.06,
            price_open=1.10000,
            sl=1.09800,
            tp=1.10300,
            magic=worker.magic_for_mode("scalp"),
            comment="V7:half_1:T1",
        )
    )
    sized = _make_plan(
        order_type="limit",
        side="long",
        entry=1.10000,
        stop=1.09800,
        t1=1.10300,
        t2=1.10600,
    )
    res = worker.execute_plan(sized, oanda_mid=1.10105, config=_sample_config(), idea_id="half_1")
    assert res.status == "PLACED"
    assert res.leg_t1_ticket == 9001
    assert res.leg_t2_ticket is not None
    assert len(backend.send_requests) == 1
    assert backend.send_requests[0]["comment"] == "V7:half_1:T2"


def test_execute_action_close_market_and_cancel_limit() -> None:
    """close_market closes both managed legs with opposite deal side; cancel_limit removes limits."""
    backend = FakeMt5Backend()
    backend.ticks["EURUSD"] = FakeTick(bid=1.10200, ask=1.10210)
    worker = Mt5Worker(Mt5Config(), backend=backend)
    scalp_magic = worker.magic_for_mode("scalp")
    swing_magic = worker.magic_for_mode("swing")

    # Open 2 long scalp positions for idea_1 plus 1 manual position that must remain untouched
    backend.positions = [
        FakePosition(
            ticket=301,
            symbol="EURUSD",
            type=POSITION_TYPE_BUY,
            volume=0.05,
            price_open=1.10000,
            sl=1.09800,
            tp=1.10300,
            magic=scalp_magic,
            comment="V7:idea_1:T1",
        ),
        FakePosition(
            ticket=302,
            symbol="EURUSD",
            type=POSITION_TYPE_BUY,
            volume=0.05,
            price_open=1.10000,
            sl=1.09800,
            tp=1.10600,
            magic=scalp_magic,
            comment="V7:idea_1:T2",
        ),
        FakePosition(
            ticket=399,
            symbol="EURUSD",
            type=POSITION_TYPE_BUY,
            volume=1.00,
            price_open=1.10000,
            sl=1.09000,
            tp=1.12000,
            magic=0,
            comment="manual",
        ),
    ]

    close_res = worker.execute_action(
        LifecycleAction(idea_id="idea_1", action="close_market", reason="MAX_HOLD"),
        pair="EUR_USD",
        mode="scalp",
    )
    assert isinstance(close_res, ActionResult)
    assert close_res.status == "COMPLETED"
    assert close_res.succeeded_tickets == (301, 302)
    assert close_res.failed_tickets == ()
    # Opposite deal side for long position is ORDER_TYPE_SELL at Bid
    assert len(backend.send_requests) == 2
    for req in backend.send_requests:
        assert req["action"] == TRADE_ACTION_DEAL
        assert req["type"] == ORDER_TYPE_SELL
        assert req["price"] == pytest.approx(1.10200)
        assert req["position"] in (301, 302)
        assert req["magic"] == scalp_magic
    assert [p.ticket for p in backend.positions] == [399]

    # Now test cancel_limit for two swing pending orders
    backend.orders = [
        FakeOrder(
            ticket=401,
            symbol="EURUSD",
            type=ORDER_TYPE_SELL_LIMIT,
            volume_initial=0.10,
            volume_current=0.10,
            price_open=1.10500,
            sl=1.10700,
            tp=1.10200,
            magic=swing_magic,
            comment="V7:idea_2:T1",
        ),
        FakeOrder(
            ticket=402,
            symbol="EURUSD",
            type=ORDER_TYPE_SELL_LIMIT,
            volume_initial=0.10,
            volume_current=0.10,
            price_open=1.10500,
            sl=1.10700,
            tp=1.09900,
            magic=swing_magic,
            comment="V7:idea_2:T2",
        ),
    ]

    cancel_res = worker.execute_action(
        LifecycleAction(
            idea_id="idea_2", action="cancel_limit", reason="LIMIT_TTL_EXPIRED"
        ),
        pair="EUR_USD",
        mode="swing",
    )
    assert cancel_res.status == "COMPLETED"
    assert cancel_res.succeeded_tickets == (401, 402)
    assert backend.orders == []
    assert backend.send_requests[-2]["action"] == TRADE_ACTION_REMOVE
    assert backend.send_requests[-1]["action"] == TRADE_ACTION_REMOVE


def test_load_mt5_config_from_yaml_magic_base(tmp_path: Path) -> None:
    """load_mt5_config reads mt5.magic_base from config file when env is unset."""
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("mt5:\n  magic_base: 7300\n", encoding="utf-8")

    cfg = load_mt5_config(config_path=cfg_file)
    assert cfg.magic_base == 7300
    assert magic_for_mode("swing", cfg.magic_base) == 7301
    assert magic_for_mode("scalp", cfg.magic_base) == 7302


def test_get_account_state_handles_none_deals_ok_vs_error() -> None:
    """history_deals_get returning None means empty on RES_S_OK and raises on IPC error."""
    backend = FakeMt5Backend()
    backend.deals = None
    backend.last_error_value = (RES_S_OK, "Success")
    worker = Mt5Worker(Mt5Config(), backend=backend)

    acct = worker.get_account_state(utc_day_start_equity=10_000.0, now_utc=BASE_UTC)
    assert acct.realized_pnl_utc_today == pytest.approx(0.0)

    backend.last_error_value = (-10001, "IPC send failed")
    with pytest.raises(Mt5ConnectionError, match="history_deals_get"):
        worker.get_account_state(utc_day_start_equity=10_000.0, now_utc=BASE_UTC)


def test_short_market_and_limit_execution_order_check_and_short_close() -> None:
    """Short market/limit execution, order_check gate, transient retries, and short close work."""
    backend = FakeMt5Backend()
    backend.ticks["EURUSD"] = FakeTick(bid=1.10000, ask=1.10010)
    cfg = _sample_config()

    with Mt5Worker(Mt5Config(), backend=backend, sleep_fn=lambda _: None) as worker:
        # Short market with transient PRICE_CHANGED then success
        short_mkt = _make_plan(
            order_type="market",
            side="short",
            entry=1.10000,
            stop=1.10200,
            t1=1.09700,
            t2=1.09400,
        )
        backend.send_outcomes = [
            FakeOrderSendResult(retcode=TRADE_RETCODE_PRICE_CHANGED),
            FakeOrderSendResult(retcode=TRADE_RETCODE_DONE, order=6001, deal=6001),
            FakeOrderSendResult(retcode=TRADE_RETCODE_DONE, order=6002, deal=6002),
        ]
        res_mkt = worker.execute_plan(
            short_mkt, oanda_mid=1.10005, config=cfg, idea_id="sh_mkt_1"
        )
        assert res_mkt.status == "FILLED"
        assert backend.send_requests[1]["type"] == ORDER_TYPE_SELL
        assert backend.send_requests[1]["price"] == pytest.approx(1.10000)

        # Close short positions -> opposite deal side is ORDER_TYPE_BUY at Ask
        close_res = worker.execute_action(
            LifecycleAction(
                idea_id="sh_mkt_1", action="close_market", reason="WEEKEND_FLAT"
            ),
            pair="EUR_USD",
            mode="scalp",
        )
        assert close_res.status == "COMPLETED"
        assert close_res.succeeded_tickets == (6001, 6002)
        assert backend.send_requests[-1]["type"] == ORDER_TYPE_BUY
        assert backend.send_requests[-1]["price"] == pytest.approx(1.10010)

        # Short limit execution
        short_lim = _make_plan(
            order_type="limit",
            side="short",
            entry=1.10100,
            stop=1.10300,
            t1=1.09800,
            t2=1.09500,
        )
        res_lim = worker.execute_plan(
            short_lim, oanda_mid=1.10005, config=cfg, idea_id="sh_lim_1"
        )
        assert res_lim.status == "PLACED"
        assert backend.send_requests[-1]["type"] == ORDER_TYPE_SELL_LIMIT

        # order_check failure prevents order_send
        prev_sends = len(backend.send_requests)
        backend.check_outcomes = [
            FakeOrderCheckResult(
                retcode=TRADE_RETCODE_INVALID_STOPS, comment="Invalid stops"
            )
        ]
        rej_check = worker.execute_plan(
            short_mkt, oanda_mid=1.10005, config=cfg, idea_id="chk_fail"
        )
        assert rej_check.status == "REJECTED"
        assert rej_check.leg_t1_retcode == TRADE_RETCODE_INVALID_STOPS
        assert len(backend.send_requests) == prev_sends

    assert backend.initialized is False


@pytest.mark.parametrize(
    "transient_code",
    [
        TRADE_RETCODE_REQUOTE,
        TRADE_RETCODE_TIMEOUT,
        TRADE_RETCODE_PRICE_CHANGED,
        TRADE_RETCODE_PRICE_OFF,
        TRADE_RETCODE_CONNECTION,
    ],
)
def test_all_transient_retcodes_retry_and_abort_if_basis_widens(
    transient_code: int,
) -> None:
    """Every transient retcode triggers refresh retry and aborts if new quote widens basis."""
    backend = FakeMt5Backend()
    backend.ticks["EURUSD"] = [
        FakeTick(bid=1.10000, ask=1.10010),  # initial OK
        FakeTick(bid=1.10200, ask=1.10210),  # widened by +20 pips after transient error!
    ]
    backend.send_outcomes = [FakeOrderSendResult(retcode=transient_code)]
    worker = Mt5Worker(Mt5Config(), backend=backend, sleep_fn=lambda _: None)

    res = worker.execute_plan(
        _make_plan(order_type="market", side="long"),
        oanda_mid=1.10005,
        config=_sample_config(),
        idea_id="tr_abort",
    )
    assert res.status == "REJECTED"
    assert res.reason == "BASIS_TOO_WIDE"
    assert len(backend.send_requests) == 1


def test_short_stops_level_validation_and_noop_action() -> None:
    """Short market/limit stops-level violations reject cleanly; unmatched action is NO_OP."""
    spec = SymbolSpec(
        pair="EUR_USD",
        tick_size=0.00001,
        tick_value=1.0,
        pip_size=0.0001,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=100.0,
    )
    info = FakeSymbolInfo(digits=5, point=0.00001, trade_stops_level=50)  # 5.0 pips
    quote = Mt5Quote(
        pair="EUR_USD",
        symbol="EURUSD",
        bid=1.10000,
        ask=1.10010,
        mid=1.10005,
        spread=0.00010,
        time_utc=BASE_UTC,
    )
    short_close_limit = _make_plan(
        order_type="limit",
        side="short",
        entry=1.10030,  # only 3.0 pips above bid (< 5.0 pips stops_level)
        stop=1.10230,
        t1=1.09730,
        t2=1.09430,
    ).plan
    res = check_basis_and_prepare_prices(
        short_close_limit, 1.10005, quote, spec, info, _sample_config()
    )
    assert isinstance(res, ExecutionResult)
    assert res.status == "REJECTED"
    assert res.reason == "STOPS_LEVEL_TOO_CLOSE"

    backend = FakeMt5Backend()
    worker = Mt5Worker(Mt5Config(), backend=backend)
    noop = worker.execute_action(
        LifecycleAction(idea_id="missing_id", action="cancel_limit", reason="MAX_HOLD"),
        pair="EUR_USD",
        mode="scalp",
    )
    assert noop.status == "NO_OP"
    assert noop.succeeded_tickets == ()
    assert noop.failed_tickets == ()


def test_default_mt5_backend_adapter_lazy_import(monkeypatch: pytest.MonkeyPatch) -> None:
    """create_default_mt5_backend lazily binds MetaTrader5 and omits None kwargs on C queries."""
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    class StubModule:
        def initialize(self, *args: Any, **kwargs: Any) -> bool:
            calls.append(("initialize", args, kwargs))
            return True

        def shutdown(self) -> None:
            calls.append(("shutdown", (), {}))

        def last_error(self) -> tuple[int, str]:
            return (RES_S_OK, "Success")

        def terminal_info(self) -> FakeTerminalInfo:
            return FakeTerminalInfo()

        def account_info(self) -> FakeAccountInfo:
            return FakeAccountInfo()

        def symbol_select(self, symbol: str, enable: bool = True) -> bool:
            return True

        def symbol_info(self, symbol: str) -> FakeSymbolInfo:
            return FakeSymbolInfo(name=symbol)

        def symbol_info_tick(self, symbol: str) -> FakeTick:
            return FakeTick()

        def positions_get(self, **kwargs: Any) -> tuple[Any, ...]:
            calls.append(("positions_get", (), kwargs))
            return ()

        def orders_get(self, **kwargs: Any) -> tuple[Any, ...]:
            calls.append(("orders_get", (), kwargs))
            return ()

        def history_deals_get(self, date_from: datetime, date_to: datetime) -> tuple[Any, ...]:
            return ()

        def order_check(self, request: dict[str, Any]) -> FakeOrderCheckResult:
            return FakeOrderCheckResult()

        def order_send(self, request: dict[str, Any]) -> FakeOrderSendResult:
            return FakeOrderSendResult()

    monkeypatch.setitem(sys.modules, "MetaTrader5", StubModule())
    adapter = create_default_mt5_backend()
    adapter.positions_get()
    adapter.positions_get(symbol="EURUSD")
    adapter.orders_get()
    adapter.orders_get(symbol="EURUSD")

    assert ("positions_get", (), {}) in calls
    assert ("positions_get", (), {"symbol": "EURUSD"}) in calls
    assert ("orders_get", (), {}) in calls
    assert ("orders_get", (), {"symbol": "EURUSD"}) in calls


def test_check_app_guard_and_reconnect_and_connected_login() -> None:
    """check_app_guard detects mismatch/non-demo/AutoTrading-off without overwriting UI account."""
    backend = FakeMt5Backend()
    cfg = Mt5Config(
        login=50123456,
        password=DUMMY_PASSWORD,
        server="MetaQuotes-Demo",
        allow_real_account=False,
    )
    worker = Mt5Worker(cfg, backend=backend, retry_delay_sec=0.0)
    worker.connect()
    assert worker.connected_login == 50123456

    ok, code, _ = worker.check_app_guard()
    assert ok is True
    assert code is None

    # 1. Algo Trading toggled off in MT5 terminal -> TRADING_DISABLED_PAUSED
    backend.terminal.trade_allowed = False
    ok, code, _ = worker.check_app_guard()
    assert ok is False
    assert code == "TRADING_DISABLED_PAUSED"
    backend.terminal.trade_allowed = True

    # 2. User switches account in MT5 UI to a different login -> ACCOUNT_MISMATCH_PAUSED
    backend.account.login = 99999999
    ok, code, _ = worker.check_app_guard()
    assert ok is False
    assert code == "ACCOUNT_MISMATCH_PAUSED"

    # Passive probe while paused MUST NOT pass login/password to initialize()
    init_before = len(backend.init_calls)
    ok2, code2, _ = worker.check_app_guard(attach_only=True)
    assert ok2 is False
    assert code2 == "ACCOUNT_MISMATCH_PAUSED"
    assert len(backend.init_calls) == init_before + 1
    assert "login" not in backend.init_calls[-1][1]
    assert "password" not in backend.init_calls[-1][1]

    # User switches MT5 UI back to demo login -> guard clears cleanly
    backend.account.login = 50123456
    ok3, code3, _ = worker.check_app_guard(attach_only=True)
    assert ok3 is True
    assert code3 is None

    # 3. Non-demo account without allow_real_account -> NON_DEMO_PAUSED
    backend.account.trade_mode = ACCOUNT_TRADE_MODE_REAL
    ok4, code4, _ = worker.check_app_guard()
    assert ok4 is False
    assert code4 == "NON_DEMO_PAUSED"
    backend.account.trade_mode = ACCOUNT_TRADE_MODE_DEMO

    # 4. reconnect() forces shutdown + connect
    shutdowns_before = backend.shutdown_calls
    worker.reconnect()
    assert backend.shutdown_calls == shutdowns_before + 1
    assert worker.connected_login == 50123456


def test_modify_position_sltp_preserves_tp_digits_and_retries_transient_retcodes() -> None:
    """modify_position_sltp normalizes SL/TP as floats, preserves TP, and retries transient errors."""
    backend = FakeMt5Backend()
    backend.symbols["EURUSD"] = FakeSymbolInfo(digits=5, point=0.00001, trade_stops_level=10)
    backend.ticks["EURUSD"] = FakeTick(bid=1.10180, ask=1.10185)
    backend.positions.append(
        FakePosition(
            ticket=5001,
            symbol="EURUSD",
            type=POSITION_TYPE_BUY,
            volume=0.50,
            price_open=1.10000,
            sl=1.09800,
            tp=1.10600,
            magic=707002,
            comment="V7:EURUSD_sc_1:T2",
        )
    )
    sleeps: list[float] = []
    worker = Mt5Worker(
        Mt5Config(login=50123456, password=DUMMY_PASSWORD, server="MetaQuotes-Demo"),
        backend=backend,
        max_send_attempts=5,
        retry_delay_sec=0.1,
        sleep_fn=sleeps.append,
    )
    worker.connect()

    # Transient retcodes 10004 (requote), 10012 (timeout), 10020 (price_changed), 10021 (price_off) -> then 10009 DONE
    backend.send_outcomes = [
        FakeOrderSendResult(retcode=TRADE_RETCODE_REQUOTE, comment="Requote"),
        FakeOrderSendResult(retcode=TRADE_RETCODE_TIMEOUT, comment="Timeout"),
        FakeOrderSendResult(retcode=TRADE_RETCODE_PRICE_CHANGED, comment="Price changed"),
        FakeOrderSendResult(retcode=TRADE_RETCODE_PRICE_OFF, comment="Price off"),
        FakeOrderSendResult(retcode=TRADE_RETCODE_DONE, order=5001, comment="Modified"),
    ]
    res = worker.modify_position_sltp(5001, "EUR_USD", 1.1000249, 1.1060012)
    assert isinstance(res, ModifyResult)
    assert res.status == "MODIFIED"
    assert res.sl == pytest.approx(1.10002)
    assert res.tp == pytest.approx(1.10600)
    assert res.retcode == TRADE_RETCODE_DONE
    assert len(backend.send_requests) == 5
    assert len(backend.check_requests) == 5
    assert sleeps == [0.1, 0.1, 0.1, 0.1]

    sent = backend.send_requests[-1]
    assert sent["action"] == TRADE_ACTION_SLTP
    assert sent["position"] == 5001
    assert isinstance(sent["sl"], float)
    assert isinstance(sent["tp"], float)
    assert sent["sl"] == pytest.approx(1.10002)
    assert sent["tp"] == pytest.approx(1.10600)
    assert backend.positions[0].sl == pytest.approx(1.10002)
    assert backend.positions[0].tp == pytest.approx(1.10600)

    # Connection error (10031) retries too
    backend.positions[0].sl = 1.09800
    backend.send_outcomes = [
        FakeOrderSendResult(retcode=TRADE_RETCODE_CONNECTION, comment="Disconnected"),
        FakeOrderSendResult(retcode=TRADE_RETCODE_DONE, order=5001, comment="Recovered"),
    ]
    res_conn = worker.modify_position_sltp(5001, "EUR_USD", 1.10002, 1.10600)
    assert res_conn.status == "MODIFIED"


def test_modify_position_sltp_stops_level_side_and_monotonic_guard() -> None:
    """modify_position_sltp enforces stops_level, valid side vs Bid/Ask, and monotonic SL tightening."""
    backend = FakeMt5Backend()
    backend.symbols["EURUSD"] = FakeSymbolInfo(digits=5, point=0.00001, trade_stops_level=20)
    backend.ticks["EURUSD"] = FakeTick(bid=1.10050, ask=1.10055)
    backend.positions.append(
        FakePosition(
            ticket=6001,
            symbol="EURUSD",
            type=POSITION_TYPE_BUY,
            volume=0.50,
            price_open=1.10000,
            sl=1.09900,
            tp=1.10600,
            magic=707002,
        )
    )
    backend.symbols["USDJPY"] = FakeSymbolInfo(digits=3, point=0.001, trade_stops_level=20)
    backend.ticks["USDJPY"] = FakeTick(bid=149.940, ask=149.950)
    backend.positions.append(
        FakePosition(
            ticket=6002,
            symbol="USDJPY",
            type=POSITION_TYPE_SELL,
            volume=0.50,
            price_open=150.000,
            sl=150.100,
            tp=149.400,
            magic=707002,
        )
    )

    worker = Mt5Worker(
        Mt5Config(login=50123456, password=DUMMY_PASSWORD, server="MetaQuotes-Demo"),
        backend=backend,
        retry_delay_sec=0.0,
    )
    worker.connect()

    # 1. Long wrong side (new_sl >= bid) and stops_level violation (1.10050 - 1.10040 = 0.00010 < 0.00020)
    bad_side = worker.modify_position_sltp(6001, "EUR_USD", 1.10060, 1.10600)
    assert bad_side.status == "REJECTED"
    bad_dist = worker.modify_position_sltp(6001, "EUR_USD", 1.10040, 1.10600)
    assert bad_dist.status == "REJECTED"
    assert bad_dist.reason == "STOPS_LEVEL_TOO_CLOSE"

    # 2. Short wrong side (new_sl <= ask) and stops_level violation (149.960 - 149.950 = 0.010 < 0.020)
    short_side = worker.modify_position_sltp(6002, "USD_JPY", 149.940, 149.400)
    assert short_side.status == "REJECTED"
    short_dist = worker.modify_position_sltp(6002, "USD_JPY", 149.960, 149.400)
    assert short_dist.status == "REJECTED"
    assert short_dist.reason == "STOPS_LEVEL_TOO_CLOSE"
    assert backend.send_requests == []
    assert backend.check_requests == []

    # 3. Valid long BE tighten succeeds, then widening/duplicate SL becomes NOOP without sending
    backend.ticks["EURUSD"] = FakeTick(bid=1.10100, ask=1.10105)
    ok_long = worker.modify_position_sltp(6001, "EUR_USD", 1.10002, 1.10600)
    assert ok_long.status == "MODIFIED"
    assert len(backend.send_requests) == 1

    noop_same = worker.modify_position_sltp(6001, "EUR_USD", 1.10002, 1.10600)
    noop_widen = worker.modify_position_sltp(6001, "EUR_USD", 1.09950, 1.10600)
    assert noop_same.status == "NOOP"
    assert noop_widen.status == "NOOP"
    assert backend.positions[0].sl == pytest.approx(1.10002)
    assert len(backend.send_requests) == 1  # NOOP did not resend

    # 4. Short monotonic guard: valid tighten to 149.998 succeeds, widening to 150.050 is NOOP
    backend.ticks["USDJPY"] = FakeTick(bid=149.900, ask=149.910)
    ok_short = worker.modify_position_sltp(6002, "USD_JPY", 149.998, 149.400)
    assert ok_short.status == "MODIFIED"
    assert backend.positions[1].sl == pytest.approx(149.998)
    assert backend.positions[1].tp == pytest.approx(149.400)
    noop_short_widen = worker.modify_position_sltp(6002, "USD_JPY", 150.050, 149.400)
    assert noop_short_widen.status == "NOOP"
    assert len(backend.send_requests) == 2


def test_entry_drift_guard_aborts_usdcad_allows_eurgbp_and_blocks_crossed_levels() -> None:
    """Market orders enforce min(3.0p, 0.25*SL) drift guard vs plan.entry+basis and crossed SL/T1."""
    cfg = _sample_config()
    cfg["guards"]["max_basis_pips"] = 2.0
    spec_cad = SymbolSpec(
        pair="USD_CAD",
        tick_size=0.00001,
        tick_value=1.0,
        pip_size=0.0001,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=100.0,
    )
    info = FakeSymbolInfo(digits=5, point=0.00001, trade_stops_level=5, filling_mode=SYMBOL_FILLING_IOC)

    # 1. Friday USDCAD case: short plan.entry=1.44272, SL=1.44342 (7.0p SL -> allowed=1.75p)
    #    MT5 quote bid=1.44299 (basis=0.0) -> drift=2.7p > 1.75p -> ABORTED / ENTRY_DRIFT_TOO_WIDE
    cad_sized = _make_plan(
        pair="USD_CAD",
        order_type="market",
        side="short",
        entry=1.44272,
        stop=1.44342,
        t1=1.44191,
        t2=1.44121,
        r_distance=0.00070,
    )
    cad_quote = Mt5Quote(
        pair="USD_CAD",
        symbol="USDCAD",
        bid=1.44299,
        ask=1.44301,
        mid=1.44300,
        spread=0.00002,
        time_utc=BASE_UTC,
    )
    res_abort = check_basis_and_prepare_prices(
        cad_sized.plan, 1.44300, cad_quote, spec_cad, info, cfg, idea_id="USDCAD_sc_test"
    )
    assert isinstance(res_abort, ExecutionResult)
    assert res_abort.status == "ABORTED"
    assert res_abort.reason == "ENTRY_DRIFT_TOO_WIDE"
    assert res_abort.plan_entry == pytest.approx(1.44272)
    assert res_abort.quoted_entry == pytest.approx(1.44299)
    assert res_abort.drift_pips == pytest.approx(2.7)
    assert res_abort.allowed_drift_pips == pytest.approx(1.75)

    # Verify execute_plan sends ZERO orders when aborted
    backend = FakeMt5Backend()
    backend.symbols["USDCAD"] = FakeSymbolInfo(name="USDCAD", digits=5, point=0.00001, trade_stops_level=5)
    backend.ticks["USDCAD"] = FakeTick(bid=1.44299, ask=1.44301)
    worker = Mt5Worker(
        Mt5Config(login=50123456, password=DUMMY_PASSWORD, server="MetaQuotes-Demo"),
        backend=backend,
        retry_delay_sec=0.0,
    )
    worker.connect()
    exec_abort = worker.execute_plan(cad_sized, 1.44300, cfg, idea_id="USDCAD_sc_test")
    assert exec_abort.status == "ABORTED"
    assert exec_abort.reason == "ENTRY_DRIFT_TOO_WIDE"
    assert backend.send_requests == []

    # 2. Friday EURGBP case: short plan.entry=0.83763, SL=0.83909 (14.6p SL -> allowed=min(3.0,3.65)=3.0p)
    #    MT5 quote bid=0.83761 (basis=0.0) -> drift=0.2p <= 3.0p -> ALLOWED
    spec_eg = SymbolSpec(
        pair="EUR_GBP",
        tick_size=0.00001,
        tick_value=1.0,
        pip_size=0.0001,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=100.0,
    )
    eg_sized = _make_plan(
        pair="EUR_GBP",
        order_type="market",
        side="short",
        entry=0.83763,
        stop=0.83909,
        t1=0.83539,
        t2=0.83351,
        r_distance=0.00146,
    )
    eg_quote = Mt5Quote(
        pair="EUR_GBP",
        symbol="EURGBP",
        bid=0.83761,
        ask=0.83765,
        mid=0.83763,
        spread=0.00004,
        time_utc=BASE_UTC,
    )
    prep_ok = check_basis_and_prepare_prices(
        eg_sized.plan, 0.83763, eg_quote, spec_eg, info, cfg, idea_id="EURGBP_sw_test"
    )
    assert isinstance(prep_ok, PreparedPrices)
    assert prep_ok.plan_entry == pytest.approx(0.83763)
    assert prep_ok.entry == pytest.approx(0.83761)
    assert prep_ok.entry_drift_pips == pytest.approx(0.2)

    # 3. Crossed SL or T1 rejects cleanly
    crossed_sl_quote = Mt5Quote(
        pair="EUR_GBP",
        symbol="EURGBP",
        bid=0.83920,
        ask=0.83924,
        mid=0.83922,
        spread=0.00004,
        time_utc=BASE_UTC,
    )
    rej_sl = check_basis_and_prepare_prices(
        eg_sized.plan, 0.83922, crossed_sl_quote, spec_eg, info, cfg, idea_id="EURGBP_crossed_sl"
    )
    assert isinstance(rej_sl, ExecutionResult)
    assert rej_sl.status == "REJECTED"

    crossed_t1_quote = Mt5Quote(
        pair="EUR_GBP",
        symbol="EURGBP",
        bid=0.83530,
        ask=0.83534,
        mid=0.83532,
        spread=0.00004,
        time_utc=BASE_UTC,
    )
    rej_t1 = check_basis_and_prepare_prices(
        eg_sized.plan, 0.83532, crossed_t1_quote, spec_eg, info, cfg, idea_id="EURGBP_crossed_t1"
    )
    assert isinstance(rej_t1, ExecutionResult)
    assert rej_t1.status == "REJECTED"

    # 4. Execute returns distinct actual fill_price when broker fill differs from quoted_entry
    backend.symbols["EURGBP"] = FakeSymbolInfo(name="EURGBP", digits=5, point=0.00001, trade_stops_level=5)
    backend.ticks["EURGBP"] = FakeTick(bid=0.83761, ask=0.83765)
    orig_send = backend.order_send

    def _slipping_send(req: dict[str, Any]) -> Any:
        res = orig_send(req)
        res.price = 0.83759  # 0.2p broker slippage vs quoted 0.83761
        return res

    backend.order_send = _slipping_send  # type: ignore[method-assign]
    exec_ok = worker.execute_plan(eg_sized, 0.83763, cfg, idea_id="EURGBP_sw_test")
    assert exec_ok.status == "FILLED"
    assert exec_ok.plan_entry == pytest.approx(0.83763)
    assert exec_ok.quoted_entry == pytest.approx(0.83761)
    assert exec_ok.fill_price == pytest.approx(0.83759)
    assert exec_ok.drift_pips == pytest.approx(0.2)



