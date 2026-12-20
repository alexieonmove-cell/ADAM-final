"""Offline unit and integration tests for ``execution/runner.py`` (Task 16)."""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import requests
import yaml

from core.types import BrainState, OrderPlan, ScoreResult, SymbolSpec
from execution import mt5_worker, oanda_download
from execution.mt5_worker import (
    ACCOUNT_TRADE_MODE_DEMO,
    ACCOUNT_TRADE_MODE_REAL,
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
    TRADE_RETCODE_DONE,
    TRADE_RETCODE_DONE_PARTIAL,
    TRADE_RETCODE_PLACED,
    TRADE_RETCODE_REJECT,
    Mt5Config,
    Mt5ConnectionError,
    Mt5SafetyError,
    Mt5Worker,
    encode_leg_comment,
    magic_for_mode,
)
from execution.oanda_client import OandaLiveFeed
from execution.oanda_download import M1BidAskBar, OandaConfig, daily_file_path, write_daily_file
from execution.runner import (
    MAJOR_12_PAIRS,
    EventLogger,
    LiveRunner,
    RunnerAlreadyRunningError,
    RunnerConfig,
    RunnerLock,
    build_arg_parser,
    build_effective_config,
    main,
    parse_args,
)
from execution.state_store import RuntimeState, StateStore, TrackedIdea, compute_config_hash

DUMMY_OANDA_KEY = "dummy-oanda-secret-token-xyz-98765"
DUMMY_MT5_PASSWORD = "dummy-mt5-secret-password-abc-12345"
BASE_TUE = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)


@dataclass
class FakeTerminalInfo:
    connected: bool = True
    trade_allowed: bool = True
    build: int = 4755
    name: str = "MetaTrader 5"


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
    trade_mode: int = 4


@dataclass
class FakeTick:
    time: int = 1_765_792_800
    bid: float = 1.10200
    ask: float = 1.10206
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
    """Offline MT5 backend double mirroring Mt5Backend contract."""

    def __init__(self) -> None:
        self.initialized = False
        self.init_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.shutdown_calls = 0
        self.last_error_value: tuple[int, str] = (RES_S_OK, "Success")
        self.terminal: FakeTerminalInfo | None = FakeTerminalInfo()
        self.account: FakeAccountInfo | None = FakeAccountInfo()
        self.symbols: dict[str, FakeSymbolInfo] = {"EURUSD": FakeSymbolInfo()}
        self.ticks: dict[str, FakeTick] = {"EURUSD": FakeTick()}
        self.positions: list[FakePosition] = []
        self.orders: list[FakeOrder] = []
        self.deals: list[Any] = []
        self.check_requests: list[dict[str, Any]] = []
        self.send_requests: list[dict[str, Any]] = []
        self.fail_positions_once = False
        self._next_ticket = 2001

    def initialize(self, *args: Any, **kwargs: Any) -> bool:
        self.init_calls.append((args, dict(kwargs)))
        self.initialized = True
        return True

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
        if symbol not in self.symbols:
            self.last_error_value = (-4, "Symbol not found")
            return False
        self.symbols[symbol].visible = bool(enable)
        self.symbols[symbol].select = bool(enable)
        return True

    def symbol_info(self, symbol: str) -> FakeSymbolInfo | None:
        return self.symbols.get(symbol)

    def symbol_info_tick(self, symbol: str) -> FakeTick | None:
        return self.ticks.get(symbol)

    def positions_get(self, *, symbol: str | None = None) -> tuple[FakePosition, ...] | None:
        if self.fail_positions_once:
            self.fail_positions_once = False
            self.last_error_value = (-10001, "Transient positions timeout")
            return None
        if symbol is None:
            return tuple(self.positions)
        return tuple(pos for pos in self.positions if pos.symbol == symbol)

    def orders_get(self, *, symbol: str | None = None) -> tuple[FakeOrder, ...] | None:
        if symbol is None:
            return tuple(self.orders)
        return tuple(order for order in self.orders if order.symbol == symbol)

    def history_deals_get(self, date_from: datetime, date_to: datetime) -> tuple[Any, ...] | None:
        return tuple(self.deals)

    def order_check(self, request: dict[str, Any]) -> FakeOrderCheckResult | None:
        self.check_requests.append(dict(request))
        return FakeOrderCheckResult()

    def order_send(self, request: dict[str, Any]) -> FakeOrderSendResult | None:
        self.send_requests.append(dict(request))
        ticket = self._next_ticket
        self._next_ticket += 1
        action = request["action"]
        if action == TRADE_ACTION_DEAL:
            if "position" in request:
                pos_ticket = int(request["position"])
                self.positions = [p for p in self.positions if p.ticket != pos_ticket]
                return FakeOrderSendResult(
                    retcode=TRADE_RETCODE_DONE,
                    deal=ticket,
                    order=ticket,
                    volume=float(request["volume"]),
                    price=float(request["price"]),
                    comment="Closed",
                )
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
            return FakeOrderSendResult(
                retcode=TRADE_RETCODE_DONE,
                deal=ticket,
                order=ticket,
                volume=float(request["volume"]),
                price=float(request["price"]),
                comment="Filled",
            )
        if action == TRADE_ACTION_PENDING:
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
            return FakeOrderSendResult(
                retcode=TRADE_RETCODE_PLACED,
                deal=0,
                order=ticket,
                volume=float(request["volume"]),
                price=float(request["price"]),
                comment="Placed",
            )
        if action == TRADE_ACTION_REMOVE:
            order_ticket = int(request["order"])
            self.orders = [o for o in self.orders if o.ticket != order_ticket]
            return FakeOrderSendResult(
                retcode=TRADE_RETCODE_DONE,
                order=order_ticket,
                comment="Removed",
            )
        if action == TRADE_ACTION_SLTP:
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
                        time=pos.time,
                    )
                    return FakeOrderSendResult(
                        retcode=TRADE_RETCODE_DONE,
                        order=pos_ticket,
                        comment="Modified",
                    )
            return FakeOrderSendResult(retcode=TRADE_RETCODE_REJECT, comment="Position missing")
        return FakeOrderSendResult(retcode=TRADE_RETCODE_REJECT, comment="Unknown")


class FakeResponse:
    def __init__(self, status_code: int, json_data: Any) -> None:
        self.status_code = status_code
        self._json_data = json_data
        self.headers: dict[str, str] = {}

    def json(self) -> Any:
        return self._json_data


def _bar_to_oanda_candle(bar: M1BidAskBar) -> dict[str, Any]:
    return {
        "complete": True,
        "volume": bar.volume,
        "time": bar.open_time_utc.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000000000Z"),
        "bid": {
            "o": f"{bar.bid_o:.5f}",
            "h": f"{bar.bid_h:.5f}",
            "l": f"{bar.bid_l:.5f}",
            "c": f"{bar.bid_c:.5f}",
        },
        "ask": {
            "o": f"{bar.ask_o:.5f}",
            "h": f"{bar.ask_h:.5f}",
            "l": f"{bar.ask_l:.5f}",
            "c": f"{bar.ask_c:.5f}",
        },
    }


class FakeOandaSession:
    """Offline requests.Session stub serving M1BidAskBar series up to ``available_until``."""

    def __init__(
        self,
        bars: list[M1BidAskBar] | None = None,
        *,
        available_until: datetime | None = None,
    ) -> None:
        self.bars: list[M1BidAskBar] = list(bars or [])
        self.available_until = available_until
        self.calls: list[dict[str, Any]] = []
        self.queued_outcomes: list[FakeResponse | Exception] = []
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
        self.calls.append({"url": url, "params": dict(params or {}), "headers": dict(headers or {})})
        if self.queued_outcomes:
            outcome = self.queued_outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        p = params or {}
        cutoff = self.available_until
        eligible = [
            b for b in self.bars if cutoff is None or b.close_time_utc <= cutoff
        ]
        if "from" in p:
            from_dt = datetime.fromisoformat(p["from"].replace("Z", "+00:00"))
            eligible = [b for b in eligible if b.open_time_utc > from_dt]
        elif "to" in p:
            to_dt = datetime.fromisoformat(p["to"].replace("Z", "+00:00"))
            count = int(p.get("count", 5000))
            eligible = [b for b in eligible if b.close_time_utc <= to_dt][-count:]

        return FakeResponse(
            200,
            {"candles": [_bar_to_oanda_candle(b) for b in eligible]},
        )

    def close(self) -> None:
        self.closed = True


class MutableFakeClock:
    """Deterministic controllable UTC clock for soak/timer loop tests."""

    def __init__(self, current: datetime) -> None:
        self.current = current
        self.sleep_calls: list[float] = []

    def now(self) -> datetime:
        return self.current

    def sleep(self, seconds: float) -> None:
        self.sleep_calls.append(seconds)
        self.current = self.current + timedelta(seconds=seconds)


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "OANDA_API_KEY",
        "OANDA_ENV",
        "OANDA_ACCOUNT_ID",
        "MT5_PATH",
        "MT5_LOGIN",
        "MT5_DEMO_LOGIN",
        "MT5_PASSWORD",
        "MT5_SERVER",
        "MT5_SYMBOL_SUFFIX",
        "MT5_MAGIC_BASE",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(oanda_download, "load_dotenv", lambda *args, **kwargs: False)
    monkeypatch.setattr(mt5_worker, "load_dotenv", lambda *args, **kwargs: False)


def _make_test_strategy_config(
    *,
    scalp_enabled: bool = True,
    swing_enabled: bool = True,
    scalp_window: int = 24,
    swing_window: int = 24,
) -> dict[str, Any]:
    return {
        "pairs": ["EUR_USD"],
        "data_source": "oanda",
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


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _m1_ba_bar(
    open_time: datetime,
    bid_o: float,
    bid_h: float,
    bid_l: float,
    bid_c: float,
    volume: int = 20,
    spread: float = 0.00005,
) -> M1BidAskBar:
    bo = round(bid_o, 5)
    bh = round(bid_h, 5)
    bl = round(bid_l, 5)
    bc = round(bid_c, 5)
    return M1BidAskBar(
        open_time_utc=open_time,
        close_time_utc=open_time + timedelta(minutes=1),
        bid_o=bo,
        bid_h=bh,
        bid_l=bl,
        bid_c=bc,
        ask_o=round(bo + spread, 5),
        ask_h=round(bh + spread, 5),
        ask_l=round(bl + spread, 5),
        ask_c=round(bc + spread, 5),
        volume=volume,
    )


def _m5_ba_bars(
    bar_idx: int,
    open_p: float,
    high_p: float,
    low_p: float,
    close_p: float,
    *,
    poc_anchor: float | None = None,
    anchor_vol: int = 80,
    edge_vol: int = 20,
    start_time: datetime = BASE_TUE,
    spread: float = 0.00005,
) -> list[M1BidAskBar]:
    base_t = start_time + timedelta(minutes=5 * bar_idx)
    o = round(open_p, 5)
    h = round(high_p, 5)
    lo = round(low_p, 5)
    c = round(close_p, 5)
    mid = round((o + c) / 2.0, 5)
    a = mid if poc_anchor is None else round(min(h, max(lo, poc_anchor)), 5)
    return [
        _m1_ba_bar(base_t + timedelta(minutes=0), o, h, lo, a, edge_vol, spread),
        _m1_ba_bar(base_t + timedelta(minutes=1), a, a, a, a, anchor_vol, spread),
        _m1_ba_bar(base_t + timedelta(minutes=2), a, a, a, a, anchor_vol, spread),
        _m1_ba_bar(base_t + timedelta(minutes=3), a, a, a, a, anchor_vol, spread),
        _m1_ba_bar(base_t + timedelta(minutes=4), a, max(a, c), min(a, c), c, edge_vol, spread),
    ]


def _build_scalp_rejection_signal_series(
    start_time: datetime = BASE_TUE,
) -> tuple[list[M1BidAskBar], datetime, datetime]:
    """Return M1BidAskBars that mature, freeze on bar 36, and fire a real OrderPlan on bar 37."""
    m1s: list[M1BidAskBar] = []
    num_m5_bars = 36
    quiet_start = num_m5_bars - 6
    for idx in range(num_m5_bars):
        if idx < quiet_start:
            mod = idx % 4
            if mod == 0:
                hi, lo, op, cl = 1.10390, 1.10350, 1.10360, 1.10380
                anchor, a_vol, e_vol = 1.10370, 40, 20
            elif mod == 1:
                hi, lo, op, cl = 1.10050, 1.10010, 1.10040, 1.10020
                anchor, a_vol, e_vol = 1.10030, 40, 20
            else:
                hi, lo, op, cl = 1.10220, 1.10180, 1.10190, 1.10210
                anchor, a_vol, e_vol = 1.10200, 45, 15
        else:
            if idx % 2 == 0:
                hi, lo, op, cl = 1.10220, 1.10180, 1.10190, 1.10210
                anchor, a_vol, e_vol = 1.10200, 20, 10
            else:
                hi, lo, op, cl = 1.10230, 1.10190, 1.10200, 1.10220
                anchor, a_vol, e_vol = 1.10210, 20, 10
        m1s.extend(
            _m5_ba_bars(
                idx,
                op,
                hi,
                lo,
                cl,
                poc_anchor=anchor,
                anchor_vol=a_vol,
                edge_vol=e_vol,
                start_time=start_time,
            )
        )

    # Probe prev_dev_profile from core so bar 36 & 37 target exact ref VAH/POC
    from core import brain

    snap_35 = OandaLiveFeed(
        OandaConfig(api_key=DUMMY_OANDA_KEY, env="practice", base_url="https://api-fxpractice.oanda.com"),
        required_bars=10,
        strategy_config=_make_test_strategy_config(),
    )
    snap_35._buffers["EUR_USD"] = list(m1s)
    cfg = _make_test_strategy_config()
    st = BrainState.initial()
    for i in range(num_m5_bars):
        c_time = start_time + timedelta(minutes=5 * (i + 1))
        _, st = brain.evaluate(
            snap_35.build_snapshot("EUR_USD", "scalp", now_utc=c_time, tick_size=0.00001, pip_size=0.0001),
            st,
            cfg,
        )
    assert st.prev_dev_profile is not None
    ref = st.prev_dev_profile

    # Bar 36: poke strictly past ref.vah and close outside (freeze episode)
    m1s.extend(
        _m5_ba_bars(
            36,
            ref.vah - 0.00010,
            ref.vah + 0.00065,
            ref.vah - 0.00010,
            ref.vah + 0.00015,
            poc_anchor=ref.poc,
            anchor_vol=60,
            edge_vol=20,
            start_time=start_time,
        )
    )
    freeze_close = m1s[-1].close_time_utc

    # Bar 37: reject back below ref.vah with strong volume -> OrderPlan
    m1s.extend(
        _m5_ba_bars(
            37,
            ref.vah - 0.00002,
            ref.vah,
            ref.vah - 0.00010,
            ref.vah - 0.00005,
            poc_anchor=ref.poc,
            anchor_vol=200,
            edge_vol=40,
            start_time=start_time,
        )
    )
    signal_close = m1s[-1].close_time_utc
    return m1s, freeze_close, signal_close


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def _make_runner_config(
    tmp_path: Path,
    cfg_path: Path,
    *,
    pairs: tuple[str, ...] | str | None = ("EUR_USD",),
    mode: str = "scalp",
    state_path: Path | None = None,
    use_default_state_path: bool = False,
    dry_run: bool = False,
    once: bool = False,
    max_cycles: int | None = None,
    allow_real: bool = False,
    settle_seconds: float = 0.0,
    pair_delay_seconds: float = 0.0,
    scalp_interval_seconds: float = 120.0,
    swing_interval_seconds: float = 300.0,
    mode_stagger_seconds: float = 15.0,
    align_to_bar_close: bool = True,
    max_scalp_signal_age_seconds: float = 60.0,
    max_swing_signal_age_seconds: float = 120.0,
) -> RunnerConfig:
    eff_state = None if use_default_state_path else (state_path or (tmp_path / "state" / "runtime_state.json"))
    return RunnerConfig(
        config_path=cfg_path,
        pairs=pairs,  # type: ignore[arg-type]
        mode=mode,  # type: ignore[arg-type]
        state_path=eff_state,
        journal_path=tmp_path / "logs" / "live_events.jsonl",
        kill_switch_path=tmp_path / "state" / "KILL_SWITCH",
        lock_path=tmp_path / "state" / "runner.lock",
        local_data_dir=tmp_path / "data" / "oanda",
        settle_seconds=settle_seconds,
        pair_delay_seconds=pair_delay_seconds,
        scalp_interval_seconds=scalp_interval_seconds,
        swing_interval_seconds=swing_interval_seconds,
        mode_stagger_seconds=mode_stagger_seconds,
        align_to_bar_close=align_to_bar_close,
        max_scalp_signal_age_seconds=max_scalp_signal_age_seconds,
        max_swing_signal_age_seconds=max_swing_signal_age_seconds,
        dry_run=dry_run,
        once=once,
        max_cycles=max_cycles,
        allow_real=allow_real,
    )


def _make_runner(
    runner_cfg: RunnerConfig,
    strategy_cfg: dict[str, Any] | None,
    backend: FakeMt5Backend,
    session: FakeOandaSession,
    *,
    clock_fn: Any,
    sleep_fn: Any = lambda _: None,
    allow_real: bool | None = None,
    pid_alive_fn: Any | None = None,
    poll_interval_seconds: float = 0.5,
) -> LiveRunner:
    mt5_cfg = Mt5Config(
        login=50123456,
        password=DUMMY_MT5_PASSWORD,
        server="MetaQuotes-Demo",
        allow_real_account=runner_cfg.allow_real if allow_real is None else allow_real,
    )
    oanda_cfg = OandaConfig(
        api_key=DUMMY_OANDA_KEY,
        env="practice",
        base_url="https://api-fxpractice.oanda.com",
    )
    kwargs: dict[str, Any] = {
        "strategy_config": strategy_cfg,
        "mt5_backend": backend,
        "mt5_config": mt5_cfg,
        "oanda_config": oanda_cfg,
        "oanda_session": session,
        "clock_fn": clock_fn,
        "sleep_fn": sleep_fn,
        "poll_interval_seconds": poll_interval_seconds,
    }
    if pid_alive_fn is not None:
        kwargs["pid_alive_fn"] = pid_alive_fn
    return LiveRunner(runner_cfg, **kwargs)


def test_no_top_level_metatrader5_import_and_cli_defaults() -> None:
    """runner.py has no top-level MetaTrader5 import and parses all CLI flags cleanly."""
    runner_path = Path(__file__).resolve().parent.parent / "execution" / "runner.py"
    tree = ast.parse(runner_path.read_text(encoding="utf-8"), filename=str(runner_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(alias.name != "MetaTrader5" for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.module != "MetaTrader5"

    parsed = parse_args([])
    assert parsed.config_path == Path("config.yaml")
    assert parsed.pairs is None
    assert parsed.mode == "swing"
    assert parsed.state_path is None
    assert parsed.journal_path == Path("logs/live_events.jsonl")
    assert parsed.kill_switch_path == Path("state/KILL_SWITCH")
    assert parsed.lock_path == Path("state/runner.lock")
    assert parsed.local_data_dir == Path("data/oanda")
    assert parsed.settle_seconds == pytest.approx(2.0)
    assert parsed.pair_delay_seconds == pytest.approx(0.5)
    assert parsed.scalp_interval_seconds == pytest.approx(120.0)
    assert parsed.swing_interval_seconds == pytest.approx(300.0)
    assert parsed.mode_stagger_seconds == pytest.approx(15.0)
    assert parsed.align_to_bar_close is True
    assert parsed.max_scalp_signal_age_seconds == pytest.approx(60.0)
    assert parsed.max_swing_signal_age_seconds == pytest.approx(120.0)
    assert parsed.dry_run is False
    assert parsed.once is False
    assert parsed.max_cycles is None
    assert parsed.allow_real is False

    major_parsed = parse_args(["--pairs", "major12"])
    assert major_parsed.pairs == MAJOR_12_PAIRS
    assert len(MAJOR_12_PAIRS) == 12

    custom = parse_args(
        [
            "--pairs",
            "EUR_USD,GBP_USD",
            "--mode",
            "both",
            "--dry-run",
            "--once",
            "--max-cycles",
            "3",
            "--settle-seconds",
            "1.5",
            "--pair-delay-seconds",
            "2.5",
            "--scalp-interval-seconds",
            "90",
            "--swing-interval-seconds",
            "240",
            "--mode-stagger-seconds",
            "10",
            "--no-align-to-bar-close",
            "--max-scalp-signal-age-seconds",
            "45",
            "--max-swing-signal-age-seconds",
            "90",
            "--allow-real",
        ]
    )
    assert custom.pairs == ("EUR_USD", "GBP_USD")
    assert custom.mode == "both"
    assert custom.dry_run is True
    assert custom.once is True
    assert custom.max_cycles == 3
    assert custom.settle_seconds == pytest.approx(1.5)
    assert custom.pair_delay_seconds == pytest.approx(2.5)
    assert custom.scalp_interval_seconds == pytest.approx(90.0)
    assert custom.swing_interval_seconds == pytest.approx(240.0)
    assert custom.mode_stagger_seconds == pytest.approx(10.0)
    assert custom.align_to_bar_close is False
    assert custom.max_scalp_signal_age_seconds == pytest.approx(45.0)
    assert custom.max_swing_signal_age_seconds == pytest.approx(90.0)
    assert custom.allow_real is True


def test_startup_cold_boot_reconciles_existing_broker_items_and_bootstraps_feed(
    tmp_path: Path,
) -> None:
    """Requirement 1: startup adopts existing broker position/order, saves state, bootstraps OANDA."""
    cfg = _make_test_strategy_config(scalp_enabled=True, swing_enabled=True)
    cfg_path = _write_yaml(tmp_path / "config.yaml", cfg)
    now_utc = BASE_TUE + timedelta(hours=3)

    # Seed local daily file for EUR_USD to verify local_data_dir bootstrap seeding
    bars, _, _ = _build_scalp_rejection_signal_series(BASE_TUE)
    seed_bars = [b for b in bars if b.close_time_utc <= now_utc]
    write_daily_file(daily_file_path(tmp_path / "data" / "oanda", "EUR_USD", BASE_TUE.date()), seed_bars)

    backend = FakeMt5Backend()
    backend.account.equity = 12_345.67
    # Pre-existing swing position (1 leg) and scalp pending limit on MT5
    backend.positions.append(
        FakePosition(
            ticket=9001,
            symbol="EURUSD",
            type=POSITION_TYPE_BUY,
            volume=0.05,
            price_open=1.10100,
            sl=1.09900,
            tp=1.10400,
            magic=magic_for_mode("swing"),
            comment=encode_leg_comment("EURUSD_sw_1765700000", "T1"),
        )
    )
    backend.orders.append(
        FakeOrder(
            ticket=9002,
            symbol="EURUSD",
            type=ORDER_TYPE_BUY_LIMIT,
            volume_initial=0.04,
            volume_current=0.04,
            price_open=1.10250,
            sl=1.10050,
            tp=1.10550,
            magic=magic_for_mode("scalp"),
            comment=encode_leg_comment("EURUSD_sc_1765700300", "T1"),
        )
    )
    session = FakeOandaSession(bars, available_until=now_utc)
    runner_cfg = _make_runner_config(tmp_path, cfg_path, mode="both")
    runner = _make_runner(runner_cfg, cfg, backend, session, clock_fn=lambda: now_utc)

    state = runner.startup(now_utc=now_utc)

    assert "EURUSD_sw_1765700000" in state.tracked_ideas
    assert state.tracked_ideas["EURUSD_sw_1765700000"].status == "OPEN"
    assert state.tracked_ideas["EURUSD_sw_1765700000"].t1_ticket == 9001
    assert "EURUSD_sc_1765700300" in state.tracked_ideas
    assert state.tracked_ideas["EURUSD_sc_1765700300"].status == "PENDING_LIMIT"
    assert state.tracked_ideas["EURUSD_sc_1765700300"].t1_ticket == 9002
    assert state.utc_day == now_utc.strftime("%Y-%m-%d")
    assert state.utc_day_start_equity == pytest.approx(12_345.67)

    # Persisted on disk atomically
    reloaded = StateStore(runner_cfg.state_path).load()
    assert set(reloaded.tracked_ideas) == {"EURUSD_sw_1765700000", "EURUSD_sc_1765700300"}
    assert reloaded.config_hash == compute_config_hash(runner.effective_config)

    # Feed bootstrapped
    assert len(runner.feed.get_bars("EUR_USD", now_utc=now_utc)) >= len(seed_bars)

    events = _read_jsonl(runner_cfg.journal_path)
    event_names = [e["event"] for e in events]
    assert "RECONCILE" in event_names
    assert "STARTUP" in event_names
    reconcile_ev = next(e for e in events if e["event"] == "RECONCILE")
    assert reconcile_ev["details"]["adopted_orphans"] == 2


def test_startup_blocks_non_demo_account_unless_allow_real(tmp_path: Path) -> None:
    """Default allow_real=False enforces Demo lock on startup."""
    cfg = _make_test_strategy_config()
    cfg_path = _write_yaml(tmp_path / "config.yaml", cfg)
    backend = FakeMt5Backend()
    backend.account.trade_mode = ACCOUNT_TRADE_MODE_REAL
    session = FakeOandaSession([])
    now_utc = BASE_TUE + timedelta(hours=3)

    runner_cfg = _make_runner_config(tmp_path, cfg_path, mode="scalp", allow_real=False)
    runner = _make_runner(runner_cfg, cfg, backend, session, clock_fn=lambda: now_utc)
    with pytest.raises(Mt5SafetyError, match="demo account required"):
        runner.startup(now_utc=now_utc)

    real_cfg = _make_runner_config(tmp_path, cfg_path, mode="scalp", allow_real=True)
    real_runner = _make_runner(real_cfg, cfg, backend, session, clock_fn=lambda: now_utc)
    real_runner.startup(now_utc=now_utc)


def _warmup_scalp_runner(
    runner: LiveRunner,
    session: FakeOandaSession,
    clock: MutableFakeClock,
    start_time: datetime,
    *,
    window_bars: int = 24,
    total_warmup_bars: int = 36,
) -> None:
    """Step ``runner`` across warmup bars ``window_bars-1 .. total_warmup_bars-1`` to mature ``BrainState``."""
    for idx in range(window_bars - 1, total_warmup_bars):
        bar_close = start_time + timedelta(minutes=5 * (idx + 1))
        session.available_until = bar_close
        clock.current = bar_close
        runner.step(bar_close)


def test_happy_path_order_plan_executes_persists_and_deduplicates_on_restart(
    tmp_path: Path,
) -> None:
    """Requirement 2: OrderPlan -> risk.approve -> mt5.execute_plan -> TrackedIdea -> JSONL; restart ignores duplicate bar."""
    cfg = _make_test_strategy_config(scalp_enabled=True, swing_enabled=False, scalp_window=24)
    cfg_path = _write_yaml(tmp_path / "config.yaml", cfg)
    bars, freeze_close, signal_close = _build_scalp_rejection_signal_series(BASE_TUE)

    # Boot at bar 23 (115 M1 bars = 23 M5 bars), then warm up bars 24..36 so BrainState matures naturally
    boot_time = BASE_TUE + timedelta(minutes=5 * 23)
    session = FakeOandaSession(bars, available_until=boot_time)
    backend = FakeMt5Backend()
    # Set MT5 quote close to signal bar close bid so basis <= 1.0 pip
    sig_last = next(b for b in bars if b.close_time_utc == signal_close)
    backend.ticks["EURUSD"] = FakeTick(
        bid=sig_last.bid_c,
        ask=round(sig_last.bid_c + 0.00005, 5),
        time=int(signal_close.timestamp()),
    )

    clock = MutableFakeClock(boot_time)
    runner_cfg = _make_runner_config(tmp_path, cfg_path, mode="scalp")
    runner = _make_runner(runner_cfg, cfg, backend, session, clock_fn=clock.now)
    runner.startup(now_utc=boot_time)
    _warmup_scalp_runner(runner, session, clock, BASE_TUE)

    # Step through bar 36 (freeze)
    session.available_until = freeze_close
    clock.current = freeze_close
    res_36 = runner.step(freeze_close)
    assert res_36.orders_executed == 0
    assert runner.state is not None
    assert runner.state.brain_states["EUR_USD:scalp"].is_frozen is True

    # Step through bar 37 (Rejection OrderPlan -> risk.approve -> mt5.execute_plan)
    session.available_until = signal_close
    clock.current = signal_close
    res_37 = runner.step(signal_close)

    assert res_37.orders_executed == 1
    assert len(backend.check_requests) == 2  # T1 and T2 order_check
    assert len(backend.send_requests) == 2   # T1 and T2 order_send
    assert len(backend.positions) == 2

    reloaded = StateStore(runner_cfg.state_path).load()
    assert len(reloaded.tracked_ideas) == 1
    idea = next(iter(reloaded.tracked_ideas.values()))
    assert idea.status == "OPEN"
    assert idea.pair == "EUR_USD"
    assert idea.mode == "scalp"
    assert idea.t1_ticket is not None and idea.t2_ticket is not None
    assert reloaded.last_evaluated_bar_close_utc["EUR_USD:scalp"] == signal_close.isoformat()

    events = _read_jsonl(runner_cfg.journal_path)
    exec_events = [e for e in events if e["event"] == "ORDER_EXEC"]
    assert len(exec_events) == 1
    assert exec_events[0]["idea_id"] == idea.idea_id
    assert exec_events[0]["details"]["status"] == "FILLED"

    # Restart new runner from persisted state and replay same signal_close -> idempotently skipped!
    restarted = _make_runner(runner_cfg, cfg, backend, session, clock_fn=clock.now)
    restarted.startup(now_utc=signal_close)
    dup_res = restarted.step(signal_close)

    assert "EUR_USD:scalp" in dup_res.skipped_idempotent_keys
    assert len(backend.send_requests) == 2  # unchanged: zero duplicate orders
    after_events = _read_jsonl(runner_cfg.journal_path)
    assert len([e for e in after_events if e["event"] == "ORDER_EXEC"]) == 1
    assert len([e for e in after_events if e["event"] == "BAR_EVAL"]) == len(
        [e for e in events if e["event"] == "BAR_EVAL"]
    )


def test_lifecycle_max_hold_weekend_flat_va_unfrozen_and_ttl_cancels(
    tmp_path: Path,
) -> None:
    """Requirement 3: MAX_HOLD & WEEKEND_FLAT close positions; LIMIT_VA_UNFROZEN & LIMIT_TTL_EXPIRED cancel limits."""
    cfg = _make_test_strategy_config(scalp_enabled=True, swing_enabled=False, scalp_window=24)
    cfg_path = _write_yaml(tmp_path / "config.yaml", cfg)
    bars, _, _ = _build_scalp_rejection_signal_series(BASE_TUE)
    now_tue = BASE_TUE + timedelta(hours=3)  # 03:00 UTC

    # Part A: MAX_HOLD closes open trade and LIMIT_VA_UNFROZEN cancels pending limit
    backend = FakeMt5Backend()
    open_id = "EURUSD_sc_maxhold"
    unfreeze_id = "EURUSD_sc_unfreeze"
    ttl_id = "EURUSD_sc_ttl"

    backend.positions.extend(
        [
            FakePosition(
                ticket=3001,
                symbol="EURUSD",
                type=POSITION_TYPE_BUY,
                volume=0.05,
                price_open=1.1010,
                sl=1.0990,
                tp=1.1040,
                magic=magic_for_mode("scalp"),
                comment=encode_leg_comment(open_id, "T1"),
            ),
            FakePosition(
                ticket=3002,
                symbol="EURUSD",
                type=POSITION_TYPE_BUY,
                volume=0.05,
                price_open=1.1010,
                sl=1.0990,
                tp=1.1070,
                magic=magic_for_mode("scalp"),
                comment=encode_leg_comment(open_id, "T2"),
            ),
        ]
    )
    backend.orders.extend(
        [
            FakeOrder(
                ticket=3101,
                symbol="EURUSD",
                type=ORDER_TYPE_BUY_LIMIT,
                volume_initial=0.04,
                volume_current=0.04,
                price_open=1.1000,
                sl=1.0980,
                tp=1.1030,
                magic=magic_for_mode("scalp"),
                comment=encode_leg_comment(unfreeze_id, "T1"),
            ),
            FakeOrder(
                ticket=3201,
                symbol="EURUSD",
                type=ORDER_TYPE_SELL_LIMIT,
                volume_initial=0.04,
                volume_current=0.04,
                price_open=1.1045,
                sl=1.1065,
                tp=1.1015,
                magic=magic_for_mode("scalp"),
                comment=encode_leg_comment(ttl_id, "T1"),
            ),
        ]
    )

    runner_cfg = _make_runner_config(tmp_path, cfg_path, mode="scalp")
    # Pre-seed persisted state:
    # - open_id at bars_held=47 (next bar -> 48 -> MAX_HOLD)
    # - unfreeze_id with unfrozen BrainState -> LIMIT_VA_UNFROZEN
    # - ttl_id -> test TTL separately with frozen BrainState
    pre_state = RuntimeState(
        utc_day=now_tue.strftime("%Y-%m-%d"),
        utc_day_start_equity=10_000.0,
        brain_states={"EUR_USD:scalp": BrainState.initial()},
        tracked_ideas={
            open_id: TrackedIdea(
                idea_id=open_id,
                pair="EUR_USD",
                mode="scalp",
                setup="rejection",
                side="long",
                edge="val",
                order_type="market",
                entry=1.1010,
                stop=1.0990,
                t1=1.1040,
                t2=1.1070,
                lot_t1=0.05,
                lot_t2=0.05,
                opened_bar_close_utc=now_tue - timedelta(hours=4),
                bars_held=47,
                bars_elapsed=0,
                limit_ttl_bars=None,
                t1_ticket=3001,
                t2_ticket=3002,
                status="OPEN",
                risk_pct=0.25,
            ),
            unfreeze_id: TrackedIdea(
                idea_id=unfreeze_id,
                pair="EUR_USD",
                mode="scalp",
                setup="acceptance",
                side="long",
                edge="vah",
                order_type="limit",
                entry=1.1000,
                stop=1.0980,
                t1=1.1030,
                t2=1.1060,
                lot_t1=0.04,
                lot_t2=0.0,
                opened_bar_close_utc=now_tue - timedelta(minutes=10),
                bars_held=0,
                bars_elapsed=1,
                limit_ttl_bars=12,
                t1_ticket=3101,
                t2_ticket=None,
                status="PENDING_LIMIT",
                risk_pct=0.125,
            ),
        },
    )
    StateStore(runner_cfg.state_path).save(pre_state)

    session = FakeOandaSession(bars, available_until=now_tue)
    runner = _make_runner(runner_cfg, cfg, backend, session, clock_fn=lambda: now_tue)
    runner.startup(now_utc=now_tue - timedelta(minutes=5))
    # Clear ttl_id from broker orders for Part A so only open_id & unfreeze_id are tracked
    backend.orders = [o for o in backend.orders if o.ticket == 3101]
    assert runner.state is not None
    runner.state.tracked_ideas.pop(ttl_id, None)

    step_a = runner.step(now_tue)
    assert step_a.lifecycle_actions == 2
    assert backend.positions == []
    assert backend.orders == []
    assert open_id not in runner.state.tracked_ideas
    assert unfreeze_id not in runner.state.tracked_ideas

    events = _read_jsonl(runner_cfg.journal_path)
    lc_reasons = {
        e["idea_id"]: e["details"]["reason"]
        for e in events
        if e["event"] == "LIFECYCLE_ACTION"
    }
    assert lc_reasons[open_id] == "MAX_HOLD"
    assert lc_reasons[unfreeze_id] == "LIMIT_VA_UNFROZEN"

    # Part B: LIMIT_TTL_EXPIRED + WEEKEND_FLAT on Friday 20:45 UTC
    fri_start = datetime(2026, 12, 18, 17, 45, tzinfo=UTC)
    fri_bars, _, _ = _build_scalp_rejection_signal_series(fri_start)
    fri_20_40 = datetime(2026, 12, 18, 20, 40, tzinfo=UTC)
    fri_20_45 = datetime(2026, 12, 18, 20, 45, tzinfo=UTC)

    # First check LIMIT_TTL_EXPIRED at 20:40 UTC (before 20:45 weekend flat!)
    backend_b = FakeMt5Backend()
    backend_b.orders.append(
        FakeOrder(
            ticket=4001,
            symbol="EURUSD",
            type=ORDER_TYPE_SELL_LIMIT,
            volume_initial=0.05,
            volume_current=0.05,
            price_open=1.0950,
            sl=1.0970,
            tp=1.0920,
            magic=magic_for_mode("scalp"),
            comment=encode_leg_comment(ttl_id, "T1"),
        )
    )
    backend_b.positions.append(
        FakePosition(
            ticket=4002,
            symbol="EURUSD",
            type=POSITION_TYPE_BUY,
            volume=0.05,
            price_open=1.1010,
            sl=1.0990,
            tp=1.1040,
            magic=magic_for_mode("scalp"),
            comment=encode_leg_comment("EURUSD_sc_wknd", "T1"),
        )
    )
    runner_cfg_b = _make_runner_config(tmp_path / "b", cfg_path, mode="scalp")
    # Build a frozen BrainState from fri_bars
    from core import brain

    b_feed = OandaLiveFeed(
        OandaConfig(api_key=DUMMY_OANDA_KEY, env="practice", base_url="https://api-fxpractice.oanda.com"),
        required_bars=10,
        strategy_config=cfg,
    )
    b_feed._buffers["EUR_USD"] = [b for b in fri_bars if b.close_time_utc <= fri_20_40]
    bs = BrainState.initial()
    for i in range(36):
        ct = fri_start + timedelta(minutes=5 * (i + 1))
        if ct <= fri_20_40:
            _, bs = brain.evaluate(
                b_feed.build_snapshot("EUR_USD", "scalp", now_utc=ct, tick_size=0.00001, pip_size=0.0001),
                bs,
                cfg,
            )

    # Put a freeze poke right before 20:40 so bs.is_frozen is True at 20:40
    assert bs.prev_dev_profile is not None
    poke_bars = [b for b in fri_bars if b.close_time_utc <= fri_start + timedelta(minutes=180)]
    poke_bars.extend(
        _m5_ba_bars(
            0,
            bs.prev_dev_profile.vah - 0.00005,
            bs.prev_dev_profile.vah + 0.00040,
            bs.prev_dev_profile.vah - 0.00005,
            bs.prev_dev_profile.vah + 0.00010,
            poc_anchor=bs.prev_dev_profile.poc,
            start_time=fri_20_40 - timedelta(minutes=5),
        )
    )
    # Fill intermediate bars up to 20:40 safely inside VA
    StateStore(runner_cfg_b.state_path).save(
        RuntimeState(
            utc_day=fri_20_40.strftime("%Y-%m-%d"),
            utc_day_start_equity=10_000.0,
            tracked_ideas={
                ttl_id: TrackedIdea(
                    idea_id=ttl_id,
                    pair="EUR_USD",
                    mode="scalp",
                    setup="acceptance",
                    side="short",
                    edge="val",
                    order_type="limit",
                    entry=1.0950,
                    stop=1.0970,
                    t1=1.0920,
                    t2=1.0890,
                    lot_t1=0.05,
                    lot_t2=0.0,
                    opened_bar_close_utc=fri_20_40 - timedelta(minutes=60),
                    bars_held=0,
                    bars_elapsed=11,
                    limit_ttl_bars=12,
                    t1_ticket=4001,
                    t2_ticket=None,
                    status="PENDING_LIMIT",
                    risk_pct=0.125,
                ),
                "EURUSD_sc_wknd": TrackedIdea(
                    idea_id="EURUSD_sc_wknd",
                    pair="EUR_USD",
                    mode="scalp",
                    setup="rejection",
                    side="long",
                    edge="val",
                    order_type="market",
                    entry=1.1010,
                    stop=1.0990,
                    t1=1.1040,
                    t2=1.1070,
                    lot_t1=0.05,
                    lot_t2=0.0,
                    opened_bar_close_utc=fri_20_40 - timedelta(minutes=20),
                    bars_held=3,
                    bars_elapsed=0,
                    limit_ttl_bars=None,
                    t1_ticket=4002,
                    t2_ticket=None,
                    status="OPEN",
                    risk_pct=0.125,
                ),
            },
        )
    )
    # Build continuous Friday M1 bars where 20:35->20:40 freezes VA (price <= 1.10390 -> below runaway T1=1.0920? Wait: for short, T1=1.0920, price stays > 1.0920 so no T1 runaway!)
    fri_continuous = [b for b in fri_bars if b.close_time_utc <= fri_20_40]
    # Add 20:40..20:45 bar too
    extra_close = fri_20_45
    session_b = FakeOandaSession(fri_bars, available_until=fri_20_40)
    runner_b = _make_runner(runner_cfg_b, cfg, backend_b, session_b, clock_fn=lambda: fri_20_40)
    runner_b.startup(now_utc=fri_20_40 - timedelta(minutes=5))
    # Force frozen state just before 20:40 so LIMIT_TTL_EXPIRED triggers rather than LIMIT_VA_UNFROZEN
    assert runner_b.state is not None
    runner_b.state.brain_states["EUR_USD:scalp"] = BrainState(
        ref_profile=bs.prev_dev_profile,
        is_frozen=True,
        excursion_high=bs.prev_dev_profile.vah + 0.00050,
        excursion_low=bs.prev_dev_profile.val,
        poc_history=bs.poc_history,
        prev_dev_profile=bs.prev_dev_profile,
        last_bar_utc=fri_20_40 - timedelta(minutes=5),
    )
    runner_b.state.tracked_ideas[ttl_id].bars_elapsed = 11
    # Keep full window history in buffer and add an inside-VA bar at 20:40 so VA stays frozen -> LIMIT_TTL_EXPIRED
    full_hist = [b for b in fri_bars if b.close_time_utc <= fri_start + timedelta(minutes=5 * 36)]
    shift_delta = (fri_20_40 - timedelta(minutes=5)) - full_hist[-1].close_time_utc
    shifted_hist = [
        M1BidAskBar(
            open_time_utc=b.open_time_utc + shift_delta,
            close_time_utc=b.close_time_utc + shift_delta,
            bid_o=b.bid_o,
            bid_h=b.bid_h,
            bid_l=b.bid_l,
            bid_c=b.bid_c,
            ask_o=b.ask_o,
            ask_h=b.ask_h,
            ask_l=b.ask_l,
            ask_c=b.ask_c,
            volume=b.volume,
        )
        for b in full_hist
    ]
    runner_b.feed._buffers["EUR_USD"] = shifted_hist + [
        _m1_ba_bar(
            fri_20_40 - timedelta(minutes=5 - m),
            bs.prev_dev_profile.poc,
            bs.prev_dev_profile.poc + 0.00005,
            bs.prev_dev_profile.poc - 0.00005,
            bs.prev_dev_profile.poc,
        )
        for m in range(5)
    ]

    # Step at 20:40 -> LIMIT_TTL_EXPIRED cancels ttl_id while EURUSD_sc_wknd stays open
    runner_b.step(fri_20_40)
    assert backend_b.orders == []
    assert len(backend_b.positions) == 1

    # Step at Friday 20:45 -> WEEKEND_FLAT closes EURUSD_sc_wknd!
    runner_b.feed._buffers["EUR_USD"].extend(
        [
            _m1_ba_bar(
                extra_close - timedelta(minutes=5 - m),
                bs.prev_dev_profile.poc,
                bs.prev_dev_profile.poc + 0.00005,
                bs.prev_dev_profile.poc - 0.00005,
                bs.prev_dev_profile.poc,
            )
            for m in range(5)
        ]
    )
    runner_b.step(extra_close)
    assert backend_b.positions == []

    events_b = _read_jsonl(runner_cfg_b.journal_path)
    lc_b = {e["idea_id"]: e["details"]["reason"] for e in events_b if e["event"] == "LIFECYCLE_ACTION"}
    assert lc_b[ttl_id] == "LIMIT_TTL_EXPIRED"
    assert lc_b["EURUSD_sc_wknd"] == "WEEKEND_FLAT"
    assert any(e["event"] == "WEEKEND_FLAT" for e in events_b)


def test_stale_oanda_feed_blocks_new_entries_but_runs_lifecycle_protection(
    tmp_path: Path,
) -> None:
    """Requirement 4: STALE_FEED skips brain.evaluate new entries while MAX_HOLD still closes open trades."""
    cfg = _make_test_strategy_config(scalp_enabled=True, swing_enabled=False, scalp_window=24)
    cfg_path = _write_yaml(tmp_path / "config.yaml", cfg)
    bars, freeze_close, signal_close = _build_scalp_rejection_signal_series(BASE_TUE)

    # Bootstrap at freeze_close, then freeze server time so at signal_close + 10 min the feed is stale (>180s)!
    boot_time = freeze_close
    stale_bar_close = signal_close + timedelta(minutes=10)
    session = FakeOandaSession(bars, available_until=boot_time)
    backend = FakeMt5Backend()
    open_id = "EURUSD_sc_staleopen"
    backend.positions.append(
        FakePosition(
            ticket=5001,
            symbol="EURUSD",
            type=POSITION_TYPE_BUY,
            volume=0.05,
            price_open=1.1010,
            sl=1.0990,
            tp=1.1040,
            magic=magic_for_mode("scalp"),
            comment=encode_leg_comment(open_id, "T1"),
        )
    )

    runner_cfg = _make_runner_config(tmp_path, cfg_path, mode="scalp")
    StateStore(runner_cfg.state_path).save(
        RuntimeState(
            utc_day=boot_time.strftime("%Y-%m-%d"),
            utc_day_start_equity=10_000.0,
            tracked_ideas={
                open_id: TrackedIdea(
                    idea_id=open_id,
                    pair="EUR_USD",
                    mode="scalp",
                    setup="rejection",
                    side="long",
                    edge="val",
                    order_type="market",
                    entry=1.1010,
                    stop=1.0990,
                    t1=1.1040,
                    t2=1.1070,
                    lot_t1=0.05,
                    lot_t2=0.0,
                    opened_bar_close_utc=boot_time - timedelta(hours=4),
                    bars_held=47,
                    bars_elapsed=0,
                    limit_ttl_bars=None,
                    t1_ticket=5001,
                    t2_ticket=None,
                    status="OPEN",
                    risk_pct=0.125,
                )
            },
        )
    )

    runner = _make_runner(runner_cfg, cfg, backend, session, clock_fn=lambda: stale_bar_close)
    runner.startup(now_utc=boot_time)

    # Make all bars available in session? NO, keep available_until=boot_time so feed stays stale at stale_bar_close!
    res = runner.step(stale_bar_close)

    assert "EUR_USD" in res.stale_pairs
    assert res.orders_executed == 0
    assert res.lifecycle_actions == 1
    assert backend.positions == []  # MAX_HOLD closed the open trade despite stale feed!

    events = _read_jsonl(runner_cfg.journal_path)
    assert any(e["event"] == "STALE_FEED" and e["pair"] == "EUR_USD" for e in events)
    assert not any(e["event"] == "BAR_EVAL" for e in events)
    assert any(
        e["event"] == "LIFECYCLE_ACTION"
        and e["idea_id"] == open_id
        and e["details"]["reason"] == "MAX_HOLD"
        for e in events
    )


def test_dry_run_logs_intended_orders_and_actions_without_order_send(
    tmp_path: Path,
) -> None:
    """Requirement 5: --dry-run runs full brain/risk/lifecycle + logs telemetry, skipping order_send."""
    cfg = _make_test_strategy_config(scalp_enabled=True, swing_enabled=False, scalp_window=24)
    cfg_path = _write_yaml(tmp_path / "config.yaml", cfg)
    bars, freeze_close, signal_close = _build_scalp_rejection_signal_series(BASE_TUE)
    boot_time = BASE_TUE + timedelta(minutes=5 * 23)

    session = FakeOandaSession(bars, available_until=boot_time)
    backend = FakeMt5Backend()
    sig_last = next(b for b in bars if b.close_time_utc == signal_close)
    backend.ticks["EURUSD"] = FakeTick(
        bid=sig_last.bid_c,
        ask=round(sig_last.bid_c + 0.00005, 5),
        time=int(signal_close.timestamp()),
    )

    clock = MutableFakeClock(boot_time)
    runner_cfg = _make_runner_config(tmp_path, cfg_path, mode="scalp", dry_run=True)
    runner = _make_runner(runner_cfg, cfg, backend, session, clock_fn=clock.now)
    runner.startup(now_utc=boot_time)
    _warmup_scalp_runner(runner, session, clock, BASE_TUE)

    session.available_until = freeze_close
    clock.current = freeze_close
    runner.step(freeze_close)

    session.available_until = signal_close
    clock.current = signal_close
    res = runner.step(signal_close)

    assert res.dry_run_intents == 1
    assert res.orders_executed == 0
    assert backend.check_requests == []
    assert backend.send_requests == []
    assert backend.positions == []
    assert runner.state is not None
    assert runner.state.tracked_ideas == {}

    events = _read_jsonl(runner_cfg.journal_path)
    dry_exec = [e for e in events if e["event"] == "ORDER_EXEC"]
    assert len(dry_exec) == 1
    assert dry_exec[0]["details"]["dry_run"] is True
    assert dry_exec[0]["details"]["status"] == "DRY_RUN"


def test_kill_switch_halts_run_forever_and_swing_mode_never_mutates_config_file(
    tmp_path: Path,
) -> None:
    """Requirement 6: KILL_SWITCH halts run_forever cleanly; --mode swing runs Swing-only without mutating config.yaml."""
    cfg = _make_test_strategy_config(scalp_enabled=True, swing_enabled=True, scalp_window=24, swing_window=24)
    cfg_path = _write_yaml(tmp_path / "config.yaml", cfg)
    original_disk_bytes = cfg_path.read_bytes()

    # Build enough M1 bars through 09:30 UTC (so Swing M15 bars can evaluate cleanly)
    bars, _, _ = _build_scalp_rejection_signal_series(BASE_TUE)
    extra_start = bars[-1].close_time_utc
    for idx in range(420):
        t0 = extra_start + timedelta(minutes=idx)
        bars.append(_m1_ba_bar(t0, 1.1020, 1.1022, 1.1018, 1.1021, volume=20))

    # Start clock at 09:03:00 UTC:
    # - In --mode swing, next aligned bar is 09:15:00 (NOT 09:05:00!).
    # - After 1 cycle (09:15:00), create KILL_SWITCH during sleep before 09:30:00!
    start_now = BASE_TUE + timedelta(hours=9, minutes=3)
    clock = MutableFakeClock(start_now)
    kill_path = tmp_path / "state" / "KILL_SWITCH"
    cycles_seen = {"count": 0}

    def smart_sleep(seconds: float) -> None:
        assert seconds <= 1.0  # bounded responsive sleep increment
        clock.sleep(seconds)
        if clock.current >= start_now + timedelta(seconds=5) and not kill_path.exists():
            kill_path.parent.mkdir(parents=True, exist_ok=True)
            kill_path.write_text("STOP\n", encoding="utf-8")
            cycles_seen["count"] += 1

    session = FakeOandaSession(bars, available_until=BASE_TUE + timedelta(hours=10))
    backend = FakeMt5Backend()
    runner_cfg = _make_runner_config(
        tmp_path, cfg_path, mode="swing", settle_seconds=1.0, align_to_bar_close=False
    )
    runner = _make_runner(
        runner_cfg,
        strategy_cfg=None,  # Load from cfg_path on disk!
        backend=backend,
        session=session,
        clock_fn=clock.now,
        sleep_fn=smart_sleep,
    )

    # Verify config.yaml on disk was NOT mutated and scalp is disabled only in memory
    assert cfg_path.read_bytes() == original_disk_bytes
    assert runner.effective_config["swing"]["enabled"] is True
    assert runner.effective_config["scalp"]["enabled"] is False

    summary = runner.run_forever()

    assert cfg_path.read_bytes() == original_disk_bytes
    assert summary.kill_switch_triggered is True
    assert summary.shutdown_reason == "kill_switch"
    assert summary.cycles_executed == 1
    assert backend.send_requests == []
    assert backend.shutdown_calls >= 1

    reloaded = StateStore(runner_cfg.state_path).load()
    assert "EUR_USD:swing" in reloaded.last_evaluated_bar_close_utc
    assert "EUR_USD:scalp" not in reloaded.last_evaluated_bar_close_utc

    events = _read_jsonl(runner_cfg.journal_path)
    assert any(e["event"] == "KILL_SWITCH" for e in events)
    assert events[-1]["event"] == "SHUTDOWN"


def test_secret_redaction_and_transient_error_recovery_and_once_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    """Secrets never leak into JSONL/logs/stdout, transient errors don't crash loop, and --once exits cleanly."""
    cfg = _make_test_strategy_config(scalp_enabled=True, swing_enabled=False, scalp_window=24)
    cfg_path = _write_yaml(tmp_path / "config.yaml", cfg)
    journal_path = tmp_path / "logs" / "live_events.jsonl"

    logger = EventLogger(journal_path, secrets=(DUMMY_OANDA_KEY, DUMMY_MT5_PASSWORD))
    logger.log(
        "ERROR",
        pair="EUR_USD",
        mode="scalp",
        details={
            "Authorization": f"Bearer {DUMMY_OANDA_KEY}",
            "password": DUMMY_MT5_PASSWORD,
            "nested": {"headers": {"Authorization": f"Bearer {DUMMY_OANDA_KEY}"}},
            "msg": f"failed with key={DUMMY_OANDA_KEY} and pw={DUMMY_MT5_PASSWORD} Bearer tok99999",
        },
        ts_utc=BASE_TUE,
    )
    raw_journal = journal_path.read_text(encoding="utf-8")
    assert DUMMY_OANDA_KEY not in raw_journal
    assert DUMMY_MT5_PASSWORD not in raw_journal
    assert "tok99999" not in raw_journal
    assert "[REDACTED]" in raw_journal

    # Transient MT5 error on cycle 1 recovers on cycle 2 with --max-cycles 2
    bars, freeze_close, _ = _build_scalp_rejection_signal_series(BASE_TUE)
    start_now = freeze_close - timedelta(minutes=2)
    clock = MutableFakeClock(start_now)
    backend = FakeMt5Backend()
    session = FakeOandaSession(bars, available_until=freeze_close + timedelta(minutes=10))
    runner_cfg = _make_runner_config(
        tmp_path, cfg_path, mode="scalp", max_cycles=2, settle_seconds=0.0
    )
    runner = _make_runner(
        runner_cfg,
        cfg,
        backend,
        session,
        clock_fn=clock.now,
        sleep_fn=clock.sleep,
    )
    runner.startup(now_utc=start_now)
    backend.fail_positions_once = True
    summary = runner.run_forever()
    assert summary.cycles_executed == 2
    assert summary.shutdown_reason == "max_cycles"
    events = _read_jsonl(runner_cfg.journal_path)
    assert any(e["event"] == "ERROR" for e in events)
    assert any(e["event"] == "BAR_EVAL" for e in events)

    # CLI main() with --once --dry-run (with mocked env + backend/session factory)
    assert main(
        [
            "--config",
            str(cfg_path),
            "--mode",
            "scalp",
            "--state-path",
            str(tmp_path / "cli_state.json"),
            "--journal-path",
            str(tmp_path / "cli_events.jsonl"),
            "--kill-switch-path",
            str(tmp_path / "cli_KILL"),
            "--local-data-dir",
            str(tmp_path / "data"),
            "--dry-run",
            "--once",
        ],
        mt5_backend=backend,
        oanda_config=OandaConfig(
            api_key=DUMMY_OANDA_KEY,
            env="practice",
            base_url="https://api-fxpractice.oanda.com",
        ),
        oanda_session=session,
        clock_fn=lambda: freeze_close,
        sleep_fn=lambda _: None,
    ) == 0
    captured = capsys.readouterr()
    assert DUMMY_OANDA_KEY not in captured.out + captured.err
    assert DUMMY_MT5_PASSWORD not in captured.out + captured.err
    assert DUMMY_OANDA_KEY not in caplog.text
    assert DUMMY_MT5_PASSWORD not in caplog.text


def test_risk_reject_and_partial_fill_and_keyboard_interrupt_and_validation(
    tmp_path: Path,
) -> None:
    """RISK_REJECT skips execution, PARTIAL_FILL saves single-leg TrackedIdea, and Ctrl-C shuts down cleanly."""
    cfg = _make_test_strategy_config(scalp_enabled=True, swing_enabled=False, scalp_window=24)
    cfg_path = _write_yaml(tmp_path / "config.yaml", cfg)
    bars, freeze_close, signal_close = _build_scalp_rejection_signal_series(BASE_TUE)
    boot_time = BASE_TUE + timedelta(minutes=5 * 23)
    sig_last = next(b for b in bars if b.close_time_utc == signal_close)

    # 1. RISK_REJECT when MT5 live spread exceeds max_spread_pips (2.0 pips > 1.5 pips)
    backend_rej = FakeMt5Backend()
    backend_rej.ticks["EURUSD"] = FakeTick(
        bid=sig_last.bid_c,
        ask=round(sig_last.bid_c + 0.00020, 5),
        time=int(signal_close.timestamp()),
    )
    session_rej = FakeOandaSession(bars, available_until=boot_time)
    clock_rej = MutableFakeClock(boot_time)
    runner_cfg_rej = _make_runner_config(tmp_path / "rej", cfg_path, mode="scalp")
    runner_rej = _make_runner(runner_cfg_rej, cfg, backend_rej, session_rej, clock_fn=clock_rej.now)
    with pytest.raises(RuntimeError, match="startup"):
        runner_rej.step(freeze_close)

    runner_rej.startup(now_utc=boot_time)
    _warmup_scalp_runner(runner_rej, session_rej, clock_rej, BASE_TUE)
    session_rej.available_until = freeze_close
    clock_rej.current = freeze_close
    runner_rej.step(freeze_close)
    session_rej.available_until = signal_close
    clock_rej.current = signal_close
    rej_res = runner_rej.step(signal_close)

    assert rej_res.risk_rejects == 1
    assert rej_res.orders_executed == 0
    assert backend_rej.send_requests == []
    rej_events = _read_jsonl(runner_cfg_rej.journal_path)
    assert any(
        e["event"] == "RISK_REJECT" and e["details"]["reason"] == "SPREAD_TOO_WIDE"
        for e in rej_events
    )

    # 2. PARTIAL_FILL: Leg T1 fills, Leg T2 rejects -> PARTIAL_FILL TrackedIdea persisted with half risk
    class PartialFailBackend(FakeMt5Backend):
        def order_send(self, request: dict[str, Any]) -> FakeOrderSendResult | None:
            if len(self.send_requests) == 1:
                self.send_requests.append(dict(request))
                return FakeOrderSendResult(retcode=TRADE_RETCODE_REJECT, comment="T2 rejected")
            return super().order_send(request)

    backend_pf = PartialFailBackend()
    backend_pf.ticks["EURUSD"] = FakeTick(
        bid=sig_last.bid_c,
        ask=round(sig_last.bid_c + 0.00005, 5),
        time=int(signal_close.timestamp()),
    )
    session_pf = FakeOandaSession(bars, available_until=boot_time)
    clock_pf = MutableFakeClock(boot_time)
    runner_cfg_pf = _make_runner_config(tmp_path / "pf", cfg_path, mode="scalp")
    runner_pf = _make_runner(runner_cfg_pf, cfg, backend_pf, session_pf, clock_fn=clock_pf.now)
    runner_pf.startup(now_utc=boot_time)
    _warmup_scalp_runner(runner_pf, session_pf, clock_pf, BASE_TUE)
    session_pf.available_until = freeze_close
    clock_pf.current = freeze_close
    runner_pf.step(freeze_close)
    session_pf.available_until = signal_close
    clock_pf.current = signal_close
    pf_res = runner_pf.step(signal_close)

    assert pf_res.orders_executed == 1
    reloaded_pf = StateStore(runner_cfg_pf.state_path).load()
    assert len(reloaded_pf.tracked_ideas) == 1
    pf_idea = next(iter(reloaded_pf.tracked_ideas.values()))
    assert pf_idea.status == "PARTIAL_FILL"
    assert pf_idea.t1_ticket is not None
    assert pf_idea.t2_ticket is None
    assert pf_idea.lot_t1 > 0.0
    assert pf_idea.lot_t2 == 0.0
    pf_events = _read_jsonl(runner_cfg_pf.journal_path)
    assert any(
        e["event"] == "ORDER_EXEC" and e["details"]["status"] == "PARTIAL_FILL"
        for e in pf_events
    )

    # 3. KeyboardInterrupt during sleep triggers clean SHUTDOWN and MT5 disconnect
    def interrupt_sleep(_seconds: float) -> None:
        raise KeyboardInterrupt()

    backend_ki = FakeMt5Backend()
    session_ki = FakeOandaSession(bars, available_until=boot_time)
    runner_cfg_ki = _make_runner_config(tmp_path / "ki", cfg_path, mode="scalp", settle_seconds=1.0)
    runner_ki = _make_runner(
        runner_cfg_ki,
        cfg,
        backend_ki,
        session_ki,
        clock_fn=lambda: boot_time + timedelta(minutes=1),
        sleep_fn=interrupt_sleep,
    )
    ki_summary = runner_ki.run_forever()
    assert ki_summary.shutdown_reason == "keyboard_interrupt"
    assert backend_ki.shutdown_calls >= 1
    ki_events = _read_jsonl(runner_cfg_ki.journal_path)
    assert ki_events[-1]["event"] == "SHUTDOWN"
    assert ki_events[-1]["details"]["reason"] == "keyboard_interrupt"

    # 4. Validation guards on RunnerConfig
    with pytest.raises(ValueError, match="pairs"):
        RunnerConfig(pairs="")
    with pytest.raises(ValueError, match="max_cycles"):
        RunnerConfig(max_cycles=0)
    with pytest.raises(ValueError, match="settle_seconds"):
        RunnerConfig(settle_seconds=-0.5)


def test_acceptance_limit_placed_and_feed_poll_error_still_protects_open_trades(
    tmp_path: Path,
) -> None:
    """Acceptance limit OrderPlan persists PENDING_LIMIT, and OandaApiError in poll still runs MAX_HOLD."""
    cfg = _make_test_strategy_config(scalp_enabled=True, swing_enabled=False, scalp_window=24)
    cfg_path = _write_yaml(tmp_path / "config.yaml", cfg)
    bars, _, _ = _build_scalp_rejection_signal_series(BASE_TUE)
    base_bars = [b for b in bars if b.close_time_utc <= BASE_TUE + timedelta(minutes=5 * 36)]

    # Probe prev_dev_profile at bar 35 (03:00 UTC, M15 boundary)
    from core import brain

    probe_feed = OandaLiveFeed(
        OandaConfig(api_key=DUMMY_OANDA_KEY, env="practice", base_url="https://api-fxpractice.oanda.com"),
        required_bars=10,
        strategy_config=cfg,
    )
    probe_feed._buffers["EUR_USD"] = list(base_bars)
    st = BrainState.initial()
    for i in range(36):
        ct = BASE_TUE + timedelta(minutes=5 * (i + 1))
        _, st = brain.evaluate(
            probe_feed.build_snapshot("EUR_USD", "scalp", now_utc=ct, tick_size=0.00001, pip_size=0.0001),
            st,
            cfg,
        )
    assert st.prev_dev_profile is not None
    ref = st.prev_dev_profile

    # Construct 6 M5 bars (30 minutes -> 2 M15 acceptance bars) closing above ref.vah + 0.3*ATR
    # First M5 bar pokes above ref.vah to freeze; remaining 5 stay above ref.vah
    acc_bars = list(base_bars)
    for k in range(6):
        op = ref.vah + 0.00025
        hi = ref.vah + 0.00050
        lo = ref.vah + 0.00020
        cl = ref.vah + 0.00040
        acc_bars.extend(
            _m5_ba_bars(
                36 + k,
                op,
                hi,
                lo,
                cl,
                poc_anchor=ref.vah + 0.00035,
                anchor_vol=200,
                edge_vol=40,
                start_time=BASE_TUE,
            )
        )
    accept_close = acc_bars[-1].close_time_utc

    boot_time = BASE_TUE + timedelta(minutes=5 * 23)
    session = FakeOandaSession(acc_bars, available_until=boot_time)
    backend = FakeMt5Backend()
    # Live quote strictly above ref.vah + spread so Buy Limit sits below Ask
    backend.ticks["EURUSD"] = FakeTick(
        bid=round(ref.vah + 0.00040, 5),
        ask=round(ref.vah + 0.00045, 5),
        time=int(accept_close.timestamp()),
    )
    clock = MutableFakeClock(boot_time)
    runner_cfg = _make_runner_config(tmp_path, cfg_path, mode="scalp")
    runner = _make_runner(runner_cfg, cfg, backend, session, clock_fn=clock.now)
    runner.startup(now_utc=boot_time)
    _warmup_scalp_runner(runner, session, clock, BASE_TUE)

    for k in range(6):
        c_time = BASE_TUE + timedelta(minutes=5 * (37 + k))
        session.available_until = c_time
        clock.current = c_time
        res = runner.step(c_time)

    assert res.orders_executed == 1
    assert len(backend.orders) == 2
    assert runner.state is not None
    placed_idea = next(iter(runner.state.tracked_ideas.values()))
    assert placed_idea.status == "PENDING_LIMIT"
    assert placed_idea.order_type == "limit"
    assert placed_idea.limit_ttl_bars == 12

    # Now inject an open trade at bars_held=47 + queue HTTP 401/503 OandaApiError on feed.poll!
    # Verify ERROR + STALE_FEED logged, yet MAX_HOLD still closes the open trade.
    runner.state.tracked_ideas["EURUSD_sc_err_hold"] = TrackedIdea(
        idea_id="EURUSD_sc_err_hold",
        pair="EUR_USD",
        mode="scalp",
        setup="rejection",
        side="long",
        edge="val",
        order_type="market",
        entry=1.1010,
        stop=1.0990,
        t1=1.1040,
        t2=1.1070,
        lot_t1=0.05,
        lot_t2=0.0,
        opened_bar_close_utc=accept_close - timedelta(hours=4),
        bars_held=47,
        bars_elapsed=0,
        limit_ttl_bars=None,
        t1_ticket=8801,
        t2_ticket=None,
        status="OPEN",
        risk_pct=0.125,
    )
    backend.positions.append(
        FakePosition(
            ticket=8801,
            symbol="EURUSD",
            type=POSITION_TYPE_BUY,
            volume=0.05,
            price_open=1.1010,
            sl=1.0990,
            tp=1.1040,
            magic=magic_for_mode("scalp"),
            comment=encode_leg_comment("EURUSD_sc_err_hold", "T1"),
        )
    )
    session.queued_outcomes.append(FakeResponse(404, {"errorMessage": "not found"}))
    next_close = accept_close + timedelta(minutes=5)
    clock.current = next_close
    err_res = runner.step(next_close)

    assert "EUR_USD" in err_res.stale_pairs
    assert backend.positions == []
    events = _read_jsonl(runner_cfg.journal_path)
    assert any(e["event"] == "ERROR" and e["details"]["stage"] == "feed_poll" for e in events)
    assert any(e["event"] == "STALE_FEED" for e in events)
    assert any(
        e["event"] == "LIFECYCLE_ACTION"
        and e["idea_id"] == "EURUSD_sc_err_hold"
        and e["details"]["reason"] == "MAX_HOLD"
        for e in events
    )


def test_major12_unmapped_skip_and_paced_bootstrap_and_account_isolated_cold_warmup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Task 17: major12 preset skips unmapped symbols, uses account state file, and warms up BrainState read-only."""
    monkeypatch.chdir(tmp_path)
    cfg = _make_test_strategy_config(scalp_enabled=True, swing_enabled=True, scalp_window=24, swing_window=24)
    cfg_path = _write_yaml(tmp_path / "config.yaml", cfg)

    # Provide 40 M15 bars (= 120 M5 bars = 600 M1 bars) so both Scalp (window=24) and Swing (window=24) can warm up past 12 POCs
    start_t = BASE_TUE
    bars = [
        _m1_ba_bar(
            start_t + timedelta(minutes=i),
            1.1020 + ((i % 15) - 7) * 0.00005,
            1.1025 + ((i % 15) - 7) * 0.00005,
            1.1015 + ((i % 15) - 7) * 0.00005,
            1.1021 + ((i % 15) - 7) * 0.00005,
            volume=30,
        )
        for i in range(605)
    ]
    now_utc = start_t + timedelta(minutes=602)  # latest M5=10:00, latest M15=10:00

    backend = FakeMt5Backend()
    backend.account.login = 5060433848
    backend.account.equity = 100_000.0
    # Populate 11 of 12 major pairs on FakeMt5Backend; omit AUD_JPY to verify warning + skip!
    for p in MAJOR_12_PAIRS:
        if p == "AUD_JPY":
            continue
        sym = p.replace("_", "")
        is_jpy = p.endswith("_JPY")
        backend.symbols[sym] = FakeSymbolInfo(
            name=sym,
            digits=3 if is_jpy else 5,
            point=0.001 if is_jpy else 0.00001,
            trade_tick_size=0.001 if is_jpy else 0.00001,
            trade_tick_value=0.67 if is_jpy else 1.0,
        )
        backend.ticks[sym] = FakeTick(
            bid=150.000 if is_jpy else 1.10200,
            ask=150.010 if is_jpy else 1.10208,
            time=int(now_utc.timestamp()),
        )

    clock = MutableFakeClock(now_utc)
    session = FakeOandaSession(bars, available_until=now_utc)
    runner_cfg = _make_runner_config(
        tmp_path,
        cfg_path,
        pairs="major12",
        mode="both",
        use_default_state_path=True,
        pair_delay_seconds=2.0,
    )
    mt5_cfg = Mt5Config(
        login=5060433848,
        password=DUMMY_MT5_PASSWORD,
        server="MetaQuotes-Demo",
    )
    oanda_cfg = OandaConfig(
        api_key=DUMMY_OANDA_KEY,
        env="practice",
        base_url="https://api-fxpractice.oanda.com",
    )
    runner = LiveRunner(
        runner_cfg,
        strategy_config=cfg,
        mt5_backend=backend,
        mt5_config=mt5_cfg,
        oanda_config=oanda_cfg,
        oanda_session=session,
        clock_fn=clock.now,
        sleep_fn=clock.sleep,
    )

    state = runner.startup(now_utc=now_utc)

    # Account-isolated state path derived from connected login
    expected_state_path = Path("state/runtime_state_5060433848.json")
    assert runner.state_path == expected_state_path
    assert expected_state_path.is_file()
    assert runner.pairs == tuple(p for p in MAJOR_12_PAIRS if p != "AUD_JPY")
    # 10 inter-pair sleeps during 11-pair sequential bootstrap at 2.0s each (chunked <= 1.0s)
    assert sum(clock.sleep_calls) == pytest.approx(20.0)
    assert all(s <= 1.0 for s in clock.sleep_calls)

    # Zero historical orders placed during warmup, yet both Scalp & Swing BrainStates have 12+ POCs and last_bar_utc < 10:00!
    assert backend.send_requests == []
    assert state.tracked_ideas == {}
    for mode in ("scalp", "swing"):
        bs = state.brain_states[f"EUR_USD:{mode}"]
        assert len(bs.poc_history) >= 12
        assert bs.last_bar_utc is not None
        assert bs.last_bar_utc < start_t + timedelta(minutes=600)

    # Explicit timeframes and skipped pair logged in STARTUP
    events = _read_jsonl(runner_cfg.journal_path)
    startup_ev = next(e for e in events if e["event"] == "STARTUP")
    assert startup_ev["details"]["timeframes"]["scalp"] == {"decision_tf_min": 5, "accept_tf_min": 15}
    assert startup_ev["details"]["timeframes"]["swing"] == {"decision_tf_min": 15, "accept_tf_min": 240}
    assert "AUD_JPY" in startup_ev["details"]["skipped_pairs"]


def test_paced_dual_mode_cadence_stagger_and_closed_bar_idempotency(
    tmp_path: Path,
) -> None:
    """Task 17: Scalp=2m / Swing=5m sweeps with 15s stagger, 3s pair rest, and zero duplicate bar evals."""
    cfg = _make_test_strategy_config(scalp_enabled=True, swing_enabled=True, scalp_window=24, swing_window=24)
    cfg_path = _write_yaml(tmp_path / "config.yaml", cfg)
    start_t = BASE_TUE
    bars = [
        _m1_ba_bar(
            start_t + timedelta(minutes=i),
            1.1020 + ((i % 15) - 7) * 0.00005,
            1.1025 + ((i % 15) - 7) * 0.00005,
            1.1015 + ((i % 15) - 7) * 0.00005,
            1.1021 + ((i % 15) - 7) * 0.00005,
            volume=30,
        )
        for i in range(660)
    ]

    backend = FakeMt5Backend()
    backend.symbols["GBPUSD"] = FakeSymbolInfo(name="GBPUSD")
    backend.ticks["GBPUSD"] = FakeTick(bid=1.25000, ask=1.25008)

    # Start at 10:01:00 -> Scalp runs at 10:01:00 (evals 10:00 M5), Swing staggered +15s -> 10:01:15 (evals 10:00 M15),
    # then Scalp runs again at 10:03:03 (still 10:00 M5 -> idempotently skipped!), then Scalp at 10:05:06 (evals 10:05 M5!).
    t_start = start_t + timedelta(hours=10, minutes=1)
    clock = MutableFakeClock(t_start)
    session = FakeOandaSession(bars, available_until=start_t + timedelta(hours=11))
    runner_cfg = _make_runner_config(
        tmp_path,
        cfg_path,
        pairs=("EUR_USD", "GBP_USD"),
        mode="both",
        pair_delay_seconds=3.0,
        scalp_interval_seconds=120.0,
        swing_interval_seconds=300.0,
        mode_stagger_seconds=15.0,
        align_to_bar_close=False,
        max_cycles=4,
    )
    runner = _make_runner(runner_cfg, cfg, backend, session, clock_fn=clock.now, sleep_fn=clock.sleep)
    runner.startup(now_utc=t_start)
    clock.sleep_calls.clear()

    summary = runner.run_forever()
    assert summary.cycles_executed == 4
    assert summary.shutdown_reason == "max_cycles"

    events = _read_jsonl(runner_cfg.journal_path)
    bar_evals = [(e["pair"], e["mode"], e["details"]["bar_close_utc"]) for e in events if e["event"] == "BAR_EVAL"]
    # Cycle 1 (Scalp @ 10:01): EUR_USD & GBP_USD eval 10:00
    # Cycle 2 (Swing @ 10:01:18, >=15s after Scalp finished): EUR_USD & GBP_USD eval 10:00
    # Cycle 3 (Scalp @ 10:03:03): 10:00 already evaluated -> zero duplicate BAR_EVALs!
    # Cycle 4 (Scalp @ 10:05:06): EUR_USD & GBP_USD eval 10:05
    assert bar_evals.count(("EUR_USD", "scalp", "2026-12-15T10:00:00+00:00")) == 1
    assert bar_evals.count(("GBP_USD", "scalp", "2026-12-15T10:00:00+00:00")) == 1
    assert bar_evals.count(("EUR_USD", "swing", "2026-12-15T10:00:00+00:00")) == 1
    assert bar_evals.count(("EUR_USD", "scalp", "2026-12-15T10:05:00+00:00")) == 1
    assert len(bar_evals) == 6


def test_wake_recovery_app_change_guards_and_single_instance_lockfile(
    tmp_path: Path,
) -> None:
    """Task 17: sleep/wake clock jump triggers WAKE_RECOVERY; MT5 app changes pause safely; lockfile blocks live PID & reclaims stale."""
    cfg = _make_test_strategy_config(scalp_enabled=True, swing_enabled=False, scalp_window=24)
    cfg_path = _write_yaml(tmp_path / "config.yaml", cfg)
    bars, _, _ = _build_scalp_rejection_signal_series(BASE_TUE)
    t_now = BASE_TUE + timedelta(hours=3)
    clock = MutableFakeClock(t_now)
    backend = FakeMt5Backend()
    session = FakeOandaSession(bars, available_until=t_now + timedelta(hours=2))
    runner_cfg = _make_runner_config(
        tmp_path,
        cfg_path,
        mode="scalp",
        scalp_interval_seconds=10.0,
        align_to_bar_close=False,
        max_cycles=4,
    )

    # 1. Single-instance lockfile: live PID blocks; dead PID is reclaimed
    lock_path = runner_cfg.lock_path
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(json.dumps({"pid": 99991, "started_at_utc": t_now.isoformat()}), encoding="utf-8")

    live_lock = RunnerLock(lock_path, clock_fn=clock.now, pid_alive_fn=lambda pid: pid == 99991)
    with pytest.raises(RunnerAlreadyRunningError):
        live_lock.acquire()

    stale_lock = RunnerLock(lock_path, clock_fn=clock.now, pid_alive_fn=lambda _pid: False)
    stale_lock.acquire()
    assert json.loads(lock_path.read_text(encoding="utf-8"))["pid"] != 99991
    stale_lock.release()
    assert not lock_path.exists()

    # 2. Sleep/wake jump + MT5 app-change guards (ACCOUNT_MISMATCH_PAUSED & TRADING_DISABLED_PAUSED)
    sleep_step = {"count": 0}

    def scenario_sleep(seconds: float) -> None:
        sleep_step["count"] += 1
        clock.sleep(seconds)
        # During wait after cycle 1, simulate 120s PC sleep jump
        if sleep_step["count"] == 2:
            clock.current = clock.current + timedelta(seconds=120)
        # Before cycle 3, switch login in MT5 UI -> ACCOUNT_MISMATCH_PAUSED
        if sleep_step["count"] == 12:
            backend.account.login = 88888888
        # Before cycle 4, switch back to demo login but toggle Algo Trading OFF -> TRADING_DISABLED_PAUSED
        if sleep_step["count"] == 22:
            backend.account.login = 50123456
            backend.terminal.trade_allowed = False

    # Verify LiveRunner.run_forever exits cleanly with ALREADY_RUNNING when live lock exists
    lock_path.write_text(json.dumps({"pid": 99991, "started_at_utc": t_now.isoformat()}), encoding="utf-8")
    blocked_runner = _make_runner(
        runner_cfg,
        cfg,
        backend,
        session,
        clock_fn=clock.now,
        pid_alive_fn=lambda pid: pid == 99991,
        poll_interval_seconds=1.0,
    )
    blocked_summary = blocked_runner.run_forever()
    assert blocked_summary.shutdown_reason == "already_running"
    assert blocked_summary.cycles_executed == 0
    assert lock_path.exists()
    assert any(e["event"] == "ALREADY_RUNNING" for e in _read_jsonl(runner_cfg.journal_path))
    lock_path.unlink()

    runner = _make_runner(
        runner_cfg,
        cfg,
        backend,
        session,
        clock_fn=clock.now,
        sleep_fn=scenario_sleep,
        pid_alive_fn=lambda _pid: False,
        poll_interval_seconds=1.0,
    )
    summary = runner.run_forever()
    assert summary.cycles_executed == 4
    assert not lock_path.exists()  # lock released cleanly on exit

    events = _read_jsonl(runner_cfg.journal_path)
    ev_names = [e["event"] for e in events]
    assert "WAKE_RECOVERY" in ev_names
    assert "ACCOUNT_MISMATCH_PAUSED" in ev_names
    assert "TRADING_DISABLED_PAUSED" in ev_names
    assert backend.shutdown_calls >= 2  # wake reconnect + final shutdown


def test_sweep_heartbeat_stdout_events_and_secret_redaction(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Runner flushes live SWEEP START/SCAN/SWEEP DONE lines + SWEEP_TICK/SWEEP_DONE JSONL events with secret redaction."""
    cfg = _make_test_strategy_config(
        scalp_enabled=True, swing_enabled=True, scalp_window=24, swing_window=24
    )
    cfg_path = _write_yaml(tmp_path / "config.yaml", cfg)
    bars, freeze_close, signal_close = _build_scalp_rejection_signal_series(BASE_TUE)
    boot_time = BASE_TUE + timedelta(minutes=5 * 23)
    sig_last = next(b for b in bars if b.close_time_utc == signal_close)

    # 1. Dual-mode cadence emits SWEEP START, SCAN lines, and SWEEP DONE with next-sweep countdowns
    clock = MutableFakeClock(freeze_close + timedelta(seconds=2))
    backend = FakeMt5Backend()
    backend.symbols["GBPUSD"] = FakeSymbolInfo(name="GBPUSD")
    backend.ticks["GBPUSD"] = FakeTick(bid=1.25000, ask=1.25008)
    session = FakeOandaSession(bars, available_until=signal_close + timedelta(hours=1))
    runner_cfg = _make_runner_config(
        tmp_path / "cadence",
        cfg_path,
        pairs=("EUR_USD", "GBP_USD"),
        mode="both",
        scalp_interval_seconds=120.0,
        swing_interval_seconds=300.0,
        mode_stagger_seconds=15.0,
        align_to_bar_close=False,
        max_cycles=2,
    )
    runner = _make_runner(runner_cfg, cfg, backend, session, clock_fn=clock.now, sleep_fn=clock.sleep)
    runner.startup(now_utc=boot_time)
    capsys.readouterr()

    summary = runner.run_forever()
    assert summary.cycles_executed == 2
    out = capsys.readouterr().out
    assert "SWEEP START mode=scalp pairs=2" in out
    assert "SCAN EUR_USD [scalp] bar=" in out
    assert "SCAN GBP_USD [scalp] bar=" in out
    assert "SWEEP DONE mode=scalp evaluated=2 orders=0 rejects=0 | next scalp in 120s" in out
    assert "SWEEP START mode=swing pairs=2" in out
    assert "SWEEP DONE mode=swing evaluated=2 orders=0 rejects=0 | next " in out
    assert "next swing in 300s" in out

    # Immediate repeat sweep on the exact same close logs ALREADY_EVALUATED to stdout + SWEEP_TICK
    runner_dup = _make_runner(runner_cfg, cfg, backend, session, clock_fn=clock.now, sleep_fn=clock.sleep)
    runner_dup.startup(now_utc=clock.now())
    capsys.readouterr()
    runner_dup.run_mode_sweep("scalp", clock.now())
    dup_out = capsys.readouterr().out
    assert "SCAN EUR_USD [scalp] bar=" in dup_out
    assert "-> ALREADY_EVALUATED" in dup_out

    events = _read_jsonl(runner_cfg.journal_path)
    tick_events = [e for e in events if e["event"] == "SWEEP_TICK"]
    done_events = [e for e in events if e["event"] == "SWEEP_DONE"]
    assert len(tick_events) >= 6
    assert any(t["details"].get("outcome") == "ALREADY_EVALUATED" for t in tick_events)
    assert len(done_events) >= 2
    assert "next_in_seconds" in done_events[0]["details"]

    # 2. RISK_REJECT(SPREAD_TOO_WIDE) + secret redaction on stdout and JSONL
    backend_rej = FakeMt5Backend()
    backend_rej.ticks["EURUSD"] = FakeTick(
        bid=sig_last.bid_c,
        ask=round(sig_last.bid_c + 0.00020, 5),
        time=int(signal_close.timestamp()),
    )
    session_rej = FakeOandaSession(bars, available_until=boot_time)
    clock_rej = MutableFakeClock(boot_time)
    cfg_scalp = _make_test_strategy_config(scalp_enabled=True, swing_enabled=False, scalp_window=24)
    cfg_scalp_path = _write_yaml(tmp_path / "rej_config.yaml", cfg_scalp)
    runner_cfg_rej = _make_runner_config(tmp_path / "rej", cfg_scalp_path, mode="scalp")
    runner_rej = _make_runner(
        runner_cfg_rej, cfg_scalp, backend_rej, session_rej, clock_fn=clock_rej.now, sleep_fn=clock_rej.sleep
    )
    runner_rej.startup(now_utc=boot_time)
    _warmup_scalp_runner(runner_rej, session_rej, clock_rej, BASE_TUE)
    session_rej.available_until = freeze_close
    clock_rej.current = freeze_close
    runner_rej.run_mode_sweep("scalp", freeze_close)
    session_rej.available_until = signal_close
    clock_rej.current = signal_close
    capsys.readouterr()

    runner_rej.run_mode_sweep("scalp", signal_close)
    rej_out = capsys.readouterr().out
    assert "-> RISK_REJECT(SPREAD_TOO_WIDE)" in rej_out
    assert "SWEEP DONE mode=scalp evaluated=1 orders=0 rejects=1" in rej_out

    runner_rej._emit_console(
        f"Authorization: Bearer {DUMMY_OANDA_KEY} password={DUMMY_MT5_PASSWORD}",
        ts_utc=signal_close,
    )
    secret_out = capsys.readouterr().out
    assert DUMMY_OANDA_KEY not in secret_out
    assert DUMMY_MT5_PASSWORD not in secret_out
    assert "[REDACTED]" in secret_out

    raw_jsonl = runner_cfg_rej.journal_path.read_text(encoding="utf-8")
    assert DUMMY_OANDA_KEY not in raw_jsonl
    assert DUMMY_MT5_PASSWORD not in raw_jsonl


def test_stage1_auto_breakeven_on_t1_profit_idempotency_loss_guard_and_dry_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """When T1 closes and T2 is in profit, runner moves T2 SL to open +/- 0.2p once and logs BREAKEVEN_MOVE."""
    cfg = _make_test_strategy_config(scalp_enabled=True, swing_enabled=False, scalp_window=24)
    cfg_path = _write_yaml(tmp_path / "config.yaml", cfg)
    bars, _, _ = _build_scalp_rejection_signal_series(BASE_TUE)
    t_now = BASE_TUE + timedelta(hours=3)

    # 1. Live happy path (LONG EUR_USD): T1 closes in profit -> T2 SL moves to open + 0.2p, TP preserved
    backend = FakeMt5Backend()
    backend.ticks["EURUSD"] = FakeTick(bid=1.10160, ask=1.10165)
    t1_idea = TrackedIdea(
        idea_id="EURUSD_sc_1765770000",
        pair="EUR_USD",
        mode="scalp",
        setup="acceptance",
        side="long",
        edge="vah",
        order_type="limit",
        entry=1.10000,
        stop=1.09850,
        t1=1.10225,
        t2=1.10450,
        lot_t1=0.25,
        lot_t2=0.25,
        opened_bar_close_utc=t_now - timedelta(minutes=20),
        bars_held=2,
        bars_elapsed=0,
        limit_ttl_bars=None,
        t1_ticket=3101,
        t2_ticket=3102,
        status="OPEN",
        risk_pct=0.25,
    )
    runner_cfg = _make_runner_config(tmp_path / "live", cfg_path, pairs=("EUR_USD",), mode="scalp")
    StateStore(runner_cfg.state_path).save(
        RuntimeState(
            config_hash=compute_config_hash(build_effective_config(cfg, runner_cfg)[0]),
            utc_day="2026-12-15",
            utc_day_start_equity=10_000.0,
            tracked_ideas={t1_idea.idea_id: t1_idea},
        )
    )
    backend.positions = [
        FakePosition(
            ticket=3101,
            symbol="EURUSD",
            type=POSITION_TYPE_BUY,
            volume=0.25,
            price_open=1.10000,
            sl=1.09850,
            tp=1.10225,
            magic=magic_for_mode("scalp"),
            comment=encode_leg_comment(t1_idea.idea_id, "T1"),
        ),
        FakePosition(
            ticket=3102,
            symbol="EURUSD",
            type=POSITION_TYPE_BUY,
            volume=0.25,
            price_open=1.10000,
            sl=1.09850,
            tp=1.10450,
            magic=magic_for_mode("scalp"),
            comment=encode_leg_comment(t1_idea.idea_id, "T2"),
        ),
    ]
    clock = MutableFakeClock(t_now)
    session = FakeOandaSession(bars, available_until=t_now + timedelta(hours=1))
    runner = _make_runner(runner_cfg, cfg, backend, session, clock_fn=clock.now, sleep_fn=clock.sleep)
    runner.startup(now_utc=t_now)
    # While T1 is still open -> NO breakeven move yet
    assert not any(r.get("action") == TRADE_ACTION_SLTP for r in backend.send_requests)
    assert runner.state is not None
    assert runner.state.tracked_ideas[t1_idea.idea_id].t2_breakeven_applied is False

    # T1 hits TP offline (removed from positions), T2 remains open in profit (bid 1.10160 > 1.10000)
    backend.positions = [p for p in backend.positions if p.ticket == 3102]
    capsys.readouterr()
    runner.run_mode_sweep("scalp", t_now + timedelta(minutes=5))
    be_out = capsys.readouterr().out

    sltp_sends = [r for r in backend.send_requests if r.get("action") == TRADE_ACTION_SLTP]
    assert len(sltp_sends) == 1
    assert sltp_sends[0]["position"] == 3102
    assert isinstance(sltp_sends[0]["sl"], float)
    assert isinstance(sltp_sends[0]["tp"], float)
    assert sltp_sends[0]["sl"] == pytest.approx(1.10002)
    assert sltp_sends[0]["tp"] == pytest.approx(1.10450)
    assert backend.positions[0].sl == pytest.approx(1.10002)
    assert backend.positions[0].tp == pytest.approx(1.10450)
    assert "BREAKEVEN_MOVE" in be_out

    events = _read_jsonl(runner_cfg.journal_path)
    be_events = [e for e in events if e["event"] == "BREAKEVEN_MOVE"]
    assert len(be_events) == 1
    assert be_events[0]["details"]["ticket"] == 3102
    assert be_events[0]["details"]["new_sl"] == pytest.approx(1.10002)
    assert be_events[0]["details"]["status"] == "MODIFIED"

    persisted = StateStore(runner_cfg.state_path).load()
    assert persisted.tracked_ideas[t1_idea.idea_id].t2_breakeven_applied is True
    assert persisted.tracked_ideas[t1_idea.idea_id].stop == pytest.approx(1.10002)

    # Subsequent sweep MUST NOT resend SLTP modification
    runner.run_mode_sweep("scalp", t_now + timedelta(minutes=10))
    assert len([r for r in backend.send_requests if r.get("action") == TRADE_ACTION_SLTP]) == 1
    assert len([e for e in _read_jsonl(runner_cfg.journal_path) if e["event"] == "BREAKEVEN_MOVE"]) == 1

    # 2. Loss guard (SHORT USD_JPY): if T1 closed while T2 is currently at a loss (ask > open_price), skip until profitable
    backend_s = FakeMt5Backend()
    backend_s.symbols["USDJPY"] = FakeSymbolInfo(name="USDJPY", digits=3, point=0.001, trade_tick_size=0.001, trade_tick_value=0.67)
    backend_s.ticks["USDJPY"] = FakeTick(bid=150.040, ask=150.050)  # losing for 150.000 short
    short_idea = TrackedIdea(
        idea_id="USDJPY_sc_1765770000",
        pair="USD_JPY",
        mode="scalp",
        setup="rejection",
        side="short",
        edge="vah",
        order_type="market",
        entry=150.000,
        stop=150.200,
        t1=149.700,
        t2=149.400,
        lot_t1=0.0,
        lot_t2=0.20,
        opened_bar_close_utc=t_now - timedelta(minutes=15),
        bars_held=1,
        bars_elapsed=0,
        limit_ttl_bars=None,
        t1_ticket=None,
        t2_ticket=4202,
        status="OPEN",
        risk_pct=0.125,
    )
    runner_cfg_s = _make_runner_config(tmp_path / "short_guard", cfg_path, pairs=("USD_JPY",), mode="scalp")
    StateStore(runner_cfg_s.state_path).save(
        RuntimeState(
            config_hash=compute_config_hash(build_effective_config(cfg, runner_cfg_s)[0]),
            utc_day="2026-12-15",
            utc_day_start_equity=10_000.0,
            tracked_ideas={short_idea.idea_id: short_idea},
        )
    )
    backend_s.positions = [
        FakePosition(
            ticket=4202,
            symbol="USDJPY",
            type=POSITION_TYPE_SELL,
            volume=0.20,
            price_open=150.000,
            sl=150.200,
            tp=149.400,
            magic=magic_for_mode("scalp"),
            comment=encode_leg_comment(short_idea.idea_id, "T2"),
        )
    ]
    runner_s = _make_runner(runner_cfg_s, cfg, backend_s, session, clock_fn=clock.now, sleep_fn=clock.sleep)
    runner_s.startup(now_utc=t_now + timedelta(minutes=5))
    assert [r for r in backend_s.send_requests if r.get("action") == TRADE_ACTION_SLTP] == []
    assert backend_s.positions[0].sl == pytest.approx(150.200)
    assert runner_s.state is not None and runner_s.state.tracked_ideas[short_idea.idea_id].t2_breakeven_applied is False

    # Move USD_JPY into profit -> next sweep moves SL to 149.998 (open - 0.2 * 0.01)
    backend_s.ticks["USDJPY"] = FakeTick(bid=149.840, ask=149.850)
    runner_s.run_mode_sweep("scalp", t_now + timedelta(minutes=10))
    assert backend_s.positions[0].sl == pytest.approx(149.998)
    assert backend_s.positions[0].tp == pytest.approx(149.400)
    assert runner_s.state.tracked_ideas[short_idea.idea_id].t2_breakeven_applied is True

    # 3. --dry-run logs BREAKEVEN_MOVE without mutating MT5 or setting t2_breakeven_applied
    backend_d = FakeMt5Backend()
    backend_d.ticks["EURUSD"] = FakeTick(bid=1.10160, ask=1.10165)
    dry_idea = TrackedIdea(
        idea_id="EURUSD_sc_1765770999",
        pair="EUR_USD",
        mode="scalp",
        setup="rejection",
        side="long",
        edge="val",
        order_type="market",
        entry=1.10000,
        stop=1.09850,
        t1=1.10225,
        t2=1.10450,
        lot_t1=0.0,
        lot_t2=0.25,
        opened_bar_close_utc=t_now - timedelta(minutes=15),
        bars_held=1,
        bars_elapsed=0,
        limit_ttl_bars=None,
        t1_ticket=None,
        t2_ticket=5202,
        status="OPEN",
        risk_pct=0.125,
    )
    runner_cfg_d = _make_runner_config(tmp_path / "dry", cfg_path, pairs=("EUR_USD",), mode="scalp", dry_run=True)
    StateStore(runner_cfg_d.state_path).save(
        RuntimeState(
            config_hash=compute_config_hash(build_effective_config(cfg, runner_cfg_d)[0]),
            utc_day="2026-12-15",
            utc_day_start_equity=10_000.0,
            tracked_ideas={dry_idea.idea_id: dry_idea},
        )
    )
    backend_d.positions = [
        FakePosition(
            ticket=5202,
            symbol="EURUSD",
            type=POSITION_TYPE_BUY,
            volume=0.25,
            price_open=1.10000,
            sl=1.09850,
            tp=1.10450,
            magic=magic_for_mode("scalp"),
            comment=encode_leg_comment(dry_idea.idea_id, "T2"),
        )
    ]
    runner_d = _make_runner(runner_cfg_d, cfg, backend_d, session, clock_fn=clock.now, sleep_fn=clock.sleep)
    runner_d.startup(now_utc=t_now + timedelta(minutes=5))
    assert [r for r in backend_d.send_requests if r.get("action") == TRADE_ACTION_SLTP] == []
    assert backend_d.positions[0].sl == pytest.approx(1.09850)
    assert runner_d.state is not None and runner_d.state.tracked_ideas[dry_idea.idea_id].t2_breakeven_applied is False
    dry_events = [e for e in _read_jsonl(runner_cfg_d.journal_path) if e["event"] == "BREAKEVEN_MOVE"]
    assert len(dry_events) == 1
    assert dry_events[0]["details"]["dry_run"] is True
    assert dry_events[0]["details"]["status"] == "DRY_RUN"


def test_bar_close_aligned_scheduling_m5_m15_and_rollovers() -> None:
    """Clock-synced scheduler aligns Scalp to M5+4s and Swing to M15+18s across hour/day rollovers."""
    from execution.runner import next_aligned_sweep_utc

    assert next_aligned_sweep_utc(
        datetime(2026, 12, 18, 10, 0, 2, tzinfo=UTC), "scalp", 5
    ) == datetime(2026, 12, 18, 10, 0, 4, tzinfo=UTC)
    assert next_aligned_sweep_utc(
        datetime(2026, 12, 18, 10, 0, 4, tzinfo=UTC), "scalp", 5
    ) == datetime(2026, 12, 18, 10, 5, 4, tzinfo=UTC)
    assert next_aligned_sweep_utc(
        datetime(2026, 12, 18, 10, 59, 5, tzinfo=UTC), "scalp", 5
    ) == datetime(2026, 12, 18, 11, 0, 4, tzinfo=UTC)
    assert next_aligned_sweep_utc(
        datetime(2026, 12, 18, 23, 55, 10, tzinfo=UTC), "scalp", 5
    ) == datetime(2026, 12, 19, 0, 0, 4, tzinfo=UTC)

    assert next_aligned_sweep_utc(
        datetime(2026, 12, 18, 10, 0, 10, tzinfo=UTC), "swing", 15
    ) == datetime(2026, 12, 18, 10, 0, 18, tzinfo=UTC)
    assert next_aligned_sweep_utc(
        datetime(2026, 12, 18, 10, 0, 18, tzinfo=UTC), "swing", 15
    ) == datetime(2026, 12, 18, 10, 15, 18, tzinfo=UTC)
    assert next_aligned_sweep_utc(
        datetime(2026, 12, 18, 23, 59, 0, tzinfo=UTC), "swing", 15
    ) == datetime(2026, 12, 19, 0, 0, 18, tzinfo=UTC)


def test_bar_close_aligned_run_forever_and_wake_recovery(tmp_path: Path) -> None:
    """Aligned dual-mode run_forever runs Scalp M5+4s, Swing M15+18s, and resets on wake."""
    cfg = _make_test_strategy_config(scalp_enabled=True, swing_enabled=True, scalp_window=24, swing_window=24)
    cfg_path = _write_yaml(tmp_path / "config.yaml", cfg)
    start_t = BASE_TUE
    bars = [
        _m1_ba_bar(
            start_t + timedelta(minutes=i),
            1.1020 + ((i % 15) - 7) * 0.00005,
            1.1025 + ((i % 15) - 7) * 0.00005,
            1.1015 + ((i % 15) - 7) * 0.00005,
            1.1021 + ((i % 15) - 7) * 0.00005,
            volume=30,
        )
        for i in range(660)
    ]
    t0 = start_t + timedelta(hours=10, minutes=0, seconds=0)
    clock = MutableFakeClock(t0)
    backend = FakeMt5Backend()
    session = FakeOandaSession(bars, available_until=start_t + timedelta(hours=11))
    jumped = {"done": False}

    def wake_sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if not jumped["done"] and clock.current >= t0 + timedelta(seconds=20):
            jumped["done"] = True
            clock.current = clock.current + timedelta(seconds=120)

    runner_cfg = _make_runner_config(
        tmp_path,
        cfg_path,
        mode="both",
        align_to_bar_close=True,
        mode_stagger_seconds=15.0,
        max_cycles=3,
    )
    runner = _make_runner(runner_cfg, cfg, backend, session, clock_fn=clock.now, sleep_fn=wake_sleep)
    summary = runner.run_forever()
    assert summary.cycles_executed == 3

    events = _read_jsonl(runner_cfg.journal_path)
    done_events = [e for e in events if e["event"] == "SWEEP_DONE"]
    assert done_events[0]["mode"] == "scalp"
    assert done_events[0]["ts_utc"].startswith("2026-12-15T10:00:04")
    assert done_events[1]["mode"] == "swing"
    assert done_events[1]["ts_utc"].startswith("2026-12-15T10:00:18")
    assert any(e["event"] == "WAKE_RECOVERY" for e in events)
    assert done_events[2]["mode"] == "scalp"
    assert done_events[2]["ts_utc"].startswith("2026-12-15T10:05:04")


def test_stale_signal_abort_and_honest_order_exec_telemetry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """STALE_SIGNAL_ABORT blocks Market Scalp >60s & Swing >120s; allows 45s/90s & logs honest telemetry."""
    cfg = _make_test_strategy_config(scalp_enabled=True, swing_enabled=True, scalp_window=24, swing_window=24)
    cfg_path = _write_yaml(tmp_path / "config.yaml", cfg)
    bars, _, signal_close = _build_scalp_rejection_signal_series(BASE_TUE)
    sig_last = next(b for b in bars if b.close_time_utc == signal_close)
    plan_scalp = OrderPlan(
        pair="EUR_USD",
        mode="scalp",
        setup="rejection",
        side="long",
        edge="val",
        order_type="market",
        bar_close_utc=signal_close,
        entry=sig_last.bid_c,
        stop=sig_last.bid_c - 0.00100,
        t1=sig_last.bid_c + 0.00150,
        t2=sig_last.bid_c + 0.00300,
        r_distance=0.00100,
        score=ScoreResult(total=80.0, factors=(), weighted_points=(), raw_metrics=()),
    )
    plan_swing = OrderPlan(
        pair="EUR_USD",
        mode="swing",
        setup="rejection",
        side="long",
        edge="val",
        order_type="market",
        bar_close_utc=signal_close,
        entry=sig_last.bid_c,
        stop=sig_last.bid_c - 0.00150,
        t1=sig_last.bid_c + 0.00225,
        t2=sig_last.bid_c + 0.00450,
        r_distance=0.00150,
        score=ScoreResult(total=82.5, factors=(), weighted_points=(), raw_metrics=()),
    )
    plan_limit = OrderPlan(
        pair="EUR_USD",
        mode="scalp",
        setup="acceptance",
        side="long",
        edge="vah",
        order_type="limit",
        bar_close_utc=signal_close,
        entry=sig_last.bid_c - 0.00050,
        stop=sig_last.bid_c - 0.00150,
        t1=sig_last.bid_c + 0.00100,
        t2=sig_last.bid_c + 0.00250,
        r_distance=0.00100,
        score=ScoreResult(total=85.0, factors=(), weighted_points=(), raw_metrics=()),
        limit_ttl_bars=12,
    )

    spec = SymbolSpec(
        pair="EUR_USD",
        tick_size=0.00001,
        tick_value=1.0,
        pip_size=0.0001,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=100.0,
    )
    backend = FakeMt5Backend()
    backend.ticks["EURUSD"] = FakeTick(
        bid=sig_last.bid_c + 0.00002,
        ask=sig_last.bid_c + 0.00006,
        time=int(signal_close.timestamp()),
    )
    orig_send = backend.order_send

    def _slip_send(req: dict[str, Any]) -> Any:
        res = orig_send(req)
        res.price = round(float(req["price"]) + 0.00003, 5)
        return res

    backend.order_send = _slip_send  # type: ignore[method-assign]
    session = FakeOandaSession(bars, available_until=signal_close + timedelta(minutes=10))
    clock = MutableFakeClock(signal_close)
    runner_cfg = _make_runner_config(tmp_path / "stale", cfg_path, mode="both")
    runner = _make_runner(runner_cfg, cfg, backend, session, clock_fn=clock.now, sleep_fn=clock.sleep)
    runner.startup(now_utc=signal_close)
    snap = runner._feed.build_snapshot("EUR_USD", "scalp", now_utc=signal_close, tick_size=spec.tick_size, pip_size=spec.pip_size)
    capsys.readouterr()

    # Scalp market at 61s -> ABORTED (0 sends)
    res_s61 = runner._handle_order_plan_with_outcome(
        "EUR_USD", "scalp", signal_close, plan_scalp, snap, spec,
        oanda_now_utc=signal_close + timedelta(seconds=61),
    )
    assert res_s61[1] == 1 and res_s61[4] == "STALE_SIGNAL_ABORT"
    assert "STALE_SIGNAL_ABORT" in capsys.readouterr().out

    # Swing market at 121s -> ABORTED (0 sends)
    res_w121 = runner._handle_order_plan_with_outcome(
        "EUR_USD", "swing", signal_close, plan_swing, snap, spec,
        oanda_now_utc=signal_close + timedelta(seconds=121),
    )
    assert res_w121[1] == 1 and res_w121[4] == "STALE_SIGNAL_ABORT"

    # Negative clock skew < -5s -> ABORTED
    res_neg = runner._handle_order_plan_with_outcome(
        "EUR_USD", "scalp", signal_close, plan_scalp, snap, spec,
        oanda_now_utc=signal_close - timedelta(seconds=6),
    )
    assert res_neg[1] == 1 and res_neg[4] == "STALE_SIGNAL_ABORT"
    assert backend.send_requests == []

    # Limit order at 90s -> NOT blocked by stale-signal guard
    res_lim = runner._handle_order_plan_with_outcome(
        "EUR_USD", "scalp", signal_close, plan_limit, snap, spec,
        oanda_now_utc=signal_close + timedelta(seconds=90),
    )
    assert res_lim[0] == 1

    # Scalp market at 45s -> ALLOWED with honest telemetry
    backend.positions.clear()
    backend.orders.clear()
    assert runner.state is not None
    runner.state.tracked_ideas.clear()
    res_s45 = runner._handle_order_plan_with_outcome(
        "EUR_USD", "scalp", signal_close, plan_scalp, snap, spec,
        oanda_now_utc=signal_close + timedelta(seconds=45),
    )
    assert res_s45[0] == 1

    # Swing market at 90s -> ALLOWED
    res_w90 = runner._handle_order_plan_with_outcome(
        "EUR_USD", "swing", signal_close, plan_swing, snap, spec,
        oanda_now_utc=signal_close + timedelta(seconds=90),
    )
    assert res_w90[0] == 1

    events = _read_jsonl(runner_cfg.journal_path)
    rejects = [e for e in events if e["event"] == "RISK_REJECT" and e["details"].get("reason") == "STALE_SIGNAL_ABORT"]
    assert len(rejects) == 3
    assert rejects[0]["details"]["signal_age_sec"] == pytest.approx(61.0)
    assert rejects[0]["details"]["max_signal_age_sec"] == pytest.approx(60.0)
    assert rejects[0]["details"]["bar_close_utc"] == signal_close.isoformat()

    oe_scalp = next(
        e for e in events
        if e["event"] == "ORDER_EXEC" and e["mode"] == "scalp" and e["details"].get("order_type") == "market"
    )
    det = oe_scalp["details"]
    assert det["plan_entry"] == pytest.approx(sig_last.bid_c)
    assert det["quoted_entry"] == pytest.approx(sig_last.bid_c + 0.00006)
    assert det["fill_price"] == pytest.approx(sig_last.bid_c + 0.00009)
    assert det["signal_age_sec"] == pytest.approx(45.0)
    assert det["entry_drift_pips"] is not None






