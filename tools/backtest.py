"""Exact M1 Bid/Ask two-leg execution simulator, stress bench, and diagnostics for ADAM V7."""

from __future__ import annotations

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
import copy
import csv
from dataclasses import dataclass
from datetime import UTC, date, datetime
import gzip
import hashlib
import io
import json
import math
import os
from pathlib import Path
import random
import statistics
import sys
import time
from typing import IO, Any, Literal

import yaml

from core import lifecycle, risk
from core.resample import aggregate_bars
from core.types import (
    AccountState,
    Bar,
    BrainState,
    Decision,
    EdgeKind,
    Mode,
    OpenTrade,
    OrderPlan,
    OrderType,
    PendingOrder,
    Reject,
    ScoreResult,
    SetupKind,
    Side,
    SizedOrderPlan,
    Snapshot,
    SymbolSpec,
)
from execution.oanda_download import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_DATA_DIR,
    M1BidAskBar,
    load_date_range,
    validate_pair,
)
from tools.replay import (
    ReplayMode,
    default_tick_and_pip,
    infer_date_range,
    load_config,
    replay_mode,
)

DEFAULT_OOS_START = date(2025, 12, 13)
DEFAULT_INITIAL_EQUITY = 10_000.0
DEFAULT_COMMISSION_PER_LOT = 7.0
DEFAULT_BACKTEST_DIR = Path("data/backtest")
DEFAULT_PROGRESS_EVERY = 5000
DEFAULT_CONTROL_SEEDS = 5
DEFAULT_CONTROL_BASE_SEED = 1000
MAX_WINDOWS_WORKERS = 61

EPS = 1e-12
_REPLACE_ATTEMPTS = 5
_REPLACE_BACKOFF_SEC = 0.05
_STRATEGY_HASH_SECTIONS: tuple[str, ...] = (
    "profile",
    "guards",
    "scalp",
    "swing",
    "score",
)

DEFAULT_EURUSD_SPEC = SymbolSpec(
    pair="EUR_USD",
    tick_size=0.00001,
    tick_value=1.0,
    pip_size=0.0001,
    volume_min=0.01,
    volume_step=0.01,
    volume_max=100.0,
)

TRADE_CSV_COLUMNS: tuple[str, ...] = (
    "idea_id",
    "pair",
    "mode",
    "setup",
    "side",
    "edge",
    "order_type",
    "signal_bar_utc",
    "entry_time_utc",
    "exit_time_utc",
    "entry",
    "stop",
    "t1",
    "t2",
    "r_distance",
    "lot_t1",
    "lot_t2",
    "risk_money",
    "score_total",
    "raw_rel_volume",
    "spread",
    "basis",
    "t1_exit_price",
    "t2_exit_price",
    "t1_exit_reason",
    "t2_exit_reason",
    "exit_reason",
    "gross_pnl",
    "commission",
    "net_pnl",
    "net_r",
    "utc_hour",
)


@dataclass(frozen=True, slots=True)
class StressConfig:
    """Deterministic basis-jitter and market-slippage stress test configuration."""

    seed: int = 42
    basis_min_pips: float = 0.3
    basis_max_pips: float = 0.8
    slippage_bars: int = 1

    def __post_init__(self) -> None:
        if isinstance(self.seed, bool) or not isinstance(self.seed, int):
            raise ValueError(f"seed must be an int, got {self.seed!r}")
        if not (math.isfinite(self.basis_min_pips) and self.basis_min_pips >= 0.0):
            raise ValueError(
                f"basis_min_pips must be finite and >= 0, got {self.basis_min_pips!r}"
            )
        if not (
            math.isfinite(self.basis_max_pips)
            and self.basis_max_pips >= self.basis_min_pips
        ):
            raise ValueError(
                f"basis_max_pips must be >= basis_min_pips, got {self.basis_max_pips!r}"
            )
        if (
            isinstance(self.slippage_bars, bool)
            or not isinstance(self.slippage_bars, int)
            or self.slippage_bars < 0
        ):
            raise ValueError(
                f"slippage_bars must be an int >= 0, got {self.slippage_bars!r}"
            )


@dataclass(frozen=True, slots=True)
class ExitOverrideConfig:
    """Simulator-only V7.1 exit mechanics override (defaults preserve V7 bit-for-bit)."""

    move_t2_be_on_t1_fill: bool = False
    be_buffer_pips: float = 0.2
    soft_be_trigger_r: float | None = None
    tp_front_run_pct: float = 1.0
    max_t1_r: float | None = None
    max_t2_r: float | None = None
    step_lock_trigger_r: float | None = None
    step_lock_sl_r: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.move_t2_be_on_t1_fill, bool):
            raise ValueError(
                f"move_t2_be_on_t1_fill must be bool, got {self.move_t2_be_on_t1_fill!r}"
            )
        _require_non_negative_finite(self.be_buffer_pips, "be_buffer_pips")
        if self.soft_be_trigger_r is not None:
            _require_positive_finite(self.soft_be_trigger_r, "soft_be_trigger_r")
        _require_positive_finite(self.tp_front_run_pct, "tp_front_run_pct")
        if self.max_t1_r is not None:
            _require_positive_finite(self.max_t1_r, "max_t1_r")
        if self.max_t2_r is not None:
            _require_positive_finite(self.max_t2_r, "max_t2_r")
        if (
            self.max_t1_r is not None
            and self.max_t2_r is not None
            and self.max_t2_r < self.max_t1_r
        ):
            raise ValueError("max_t2_r must be >= max_t1_r")
        if (self.step_lock_trigger_r is None) != (self.step_lock_sl_r is None):
            raise ValueError("step_lock_trigger_r and step_lock_sl_r must be set together")
        if self.step_lock_trigger_r is not None:
            _require_positive_finite(self.step_lock_trigger_r, "step_lock_trigger_r")
            assert self.step_lock_sl_r is not None
            if (
                isinstance(self.step_lock_sl_r, bool)
                or not isinstance(self.step_lock_sl_r, (int, float))
                or not math.isfinite(self.step_lock_sl_r)
            ):
                raise ValueError(
                    f"step_lock_sl_r must be finite, got {self.step_lock_sl_r!r}"
                )
            if self.step_lock_sl_r >= self.step_lock_trigger_r:
                raise ValueError("step_lock_sl_r must be < step_lock_trigger_r")

    @property
    def is_baseline_noop(self) -> bool:
        """Return True when all fields equal neutral baseline defaults."""
        return (
            not self.move_t2_be_on_t1_fill
            and self.soft_be_trigger_r is None
            and self.tp_front_run_pct == 1.0
            and self.max_t1_r is None
            and self.max_t2_r is None
            and self.step_lock_trigger_r is None
        )


def resolve_worker_count(workers: int) -> int:
    """Resolve worker pool size (0 = CPU-1 auto, capped at 61 for Windows handles)."""
    if isinstance(workers, bool) or not isinstance(workers, int) or workers < 0:
        raise ValueError(f"workers must be an integer >= 0, got {workers!r}")
    if workers == 0:
        cpu_fn = getattr(os, "process_cpu_count", None) or os.cpu_count
        cpus = int(cpu_fn() or 1)
        return min(MAX_WINDOWS_WORKERS, max(1, cpus - 1))
    return min(MAX_WINDOWS_WORKERS, workers)


@dataclass(frozen=True, slots=True)
class BacktestScenario:
    """One self-contained scenario executed sequentially or in parallel."""

    name: str
    stream_path: Path | None = None
    stream: DecisionStream | None = None
    m1_bars: tuple[M1BidAskBar, ...] | None = None
    data_dir: Path | None = None
    config_path: Path | None = None
    config: Mapping[str, Any] | None = None
    pair: str = "EUR_USD"
    modes: tuple[Mode, ...] = ("scalp", "swing")
    start_date: date | None = None
    end_date: date | None = None
    allow_oos: bool = False
    initial_equity: float = DEFAULT_INITIAL_EQUITY
    commission_per_lot: float = DEFAULT_COMMISSION_PER_LOT
    stress: StressConfig | None = None
    exit_override: ExitOverrideConfig | None = None
    scalp_accept_tf: int | None = None


@dataclass(frozen=True, slots=True)
class ScenarioOutcome:
    """Scenario identifier paired with its computed ``BacktestResult``."""

    name: str
    commission_per_lot: float
    result: BacktestResult


@dataclass(frozen=True, slots=True)
class DecisionStep:
    """Single closed-bar output from ``core.brain.evaluate``."""

    mode: Mode
    bar_close_utc: datetime
    spread: float
    is_frozen: bool
    decision: Decision


@dataclass(frozen=True, slots=True)
class DecisionStream:
    """Config-hashed chronological sequence of ``core.brain.evaluate`` steps."""

    config_hash: str
    pair: str
    modes: tuple[Mode, ...]
    start_date: date
    end_date: date
    tick_size: float
    pip_size: float
    m1_count: int
    steps: tuple[DecisionStep, ...]


@dataclass(frozen=True, slots=True)
class TradeRecord:
    """Completed two-leg trade record with Bid/Ask execution and cost attribution."""

    idea_id: str
    pair: str
    mode: Mode
    setup: SetupKind
    side: Side
    edge: EdgeKind
    order_type: OrderType
    signal_bar_utc: datetime
    entry_time_utc: datetime
    exit_time_utc: datetime
    entry: float
    stop: float
    t1: float
    t2: float
    r_distance: float
    lot_t1: float
    lot_t2: float
    risk_money: float
    score_total: float
    raw_rel_volume: float
    spread: float
    basis: float
    t1_exit_price: float
    t2_exit_price: float
    t1_exit_reason: str
    t2_exit_reason: str
    exit_reason: str
    gross_pnl: float
    commission: float
    net_pnl: float
    net_r: float
    utc_hour: int


@dataclass(frozen=True, slots=True)
class SliceMetrics:
    """Summary statistics for a single diagnostic bucket."""

    label: str
    trades: int
    win_rate: float
    mean_r: float
    total_r: float
    profit_factor: float
    net_pnl: float


@dataclass(frozen=True, slots=True)
class BacktestMetrics:
    """Aggregate performance and execution funnel metrics."""

    ideas_generated: int
    risk_rejected: int
    orders_placed: int
    orders_filled: int
    limit_cancelled: int
    trades_closed: int
    win_rate: float
    mean_r: float
    total_r: float
    profit_factor: float
    net_pnl: float
    return_pct: float
    max_drawdown_pct: float
    avg_win_r: float
    avg_loss_r: float
    exit_reason_counts: tuple[tuple[str, int], ...]


@dataclass(frozen=True, slots=True)
class DiagnosticSlices:
    """Required Phase 3 diagnostic breakdowns across closed trades."""

    by_mode: tuple[SliceMetrics, ...]
    by_setup: tuple[SliceMetrics, ...]
    by_volume_bucket: tuple[SliceMetrics, ...]
    by_utc_hour: tuple[SliceMetrics, ...]
    by_session: tuple[SliceMetrics, ...]
    by_score_bucket: tuple[SliceMetrics, ...]


@dataclass(frozen=True, slots=True)
class BacktestResult:
    """Complete immutable output of a backtest simulation run."""

    pair: str
    modes: tuple[Mode, ...]
    start_date: date
    end_date: date
    initial_equity: float
    final_equity: float
    commission_per_lot: float
    metrics: BacktestMetrics
    slices: DiagnosticSlices
    trades: tuple[TradeRecord, ...]
    reject_reason_counts: tuple[tuple[str, int], ...]
    cancel_reason_counts: tuple[tuple[str, int], ...]


@dataclass(frozen=True, slots=True)
class RandomControlResult:
    """Aggregate statistics across seeded random-level control runs."""

    seeds: tuple[int, ...]
    trade_count_per_seed: int
    per_seed_metrics: tuple[BacktestMetrics, ...]
    expectancy_r_mean: float
    expectancy_r_std: float
    profit_factor_mean: float
    profit_factor_std: float
    win_rate_mean: float
    win_rate_std: float
    return_pct_mean: float
    return_pct_std: float
    max_drawdown_pct_mean: float
    max_drawdown_pct_std: float


@dataclass(slots=True)
class _OpenLeg:
    leg_name: Literal["T1", "T2"]
    lot: float
    entry_price: float
    stop: float
    target: float
    exit_price: float | None = None
    exit_time_utc: datetime | None = None
    exit_reason: str | None = None
    gross_pnl: float = 0.0
    exit_commission: float = 0.0


@dataclass(slots=True)
class _ActiveIdea:
    idea_id: str
    pair: str
    mode: Mode
    setup: SetupKind
    side: Side
    edge: EdgeKind
    order_type: OrderType
    signal_bar_utc: datetime
    entry_time_utc: datetime
    opened_bar_utc: datetime
    bars_held: int
    initial_risk_pct: float
    risk_money: float
    r_distance: float
    entry: float
    stop: float
    t1: float
    t2: float
    score_total: float
    raw_rel_volume: float
    spread: float
    basis: float
    t1_leg: _OpenLeg
    t2_leg: _OpenLeg
    entry_commission: float

    @property
    def open_risk_pct(self) -> float:
        total_lots = self.t1_leg.lot + self.t2_leg.lot
        if total_lots <= 0.0:
            return 0.0
        open_lots = (
            (self.t1_leg.lot if self.t1_leg.exit_time_utc is None else 0.0)
            + (self.t2_leg.lot if self.t2_leg.exit_time_utc is None else 0.0)
        )
        return self.initial_risk_pct * (open_lots / total_lots)

    def to_open_trade(self) -> OpenTrade:
        return OpenTrade(
            idea_id=self.idea_id,
            pair=self.pair,
            mode=self.mode,
            side=self.side,
            opened_bar_utc=self.opened_bar_utc,
            bars_held=self.bars_held,
            risk_pct=self.open_risk_pct,
        )

    def floating_pnl(self, bid_c: float, ask_c: float, spec: SymbolSpec) -> float:
        mark = bid_c if self.side == "long" else ask_c
        sign = 1.0 if self.side == "long" else -1.0
        total = 0.0
        for leg in (self.t1_leg, self.t2_leg):
            if leg.exit_time_utc is None:
                total += (
                    sign
                    * ((mark - leg.entry_price) / spec.tick_size)
                    * spec.tick_value
                    * leg.lot
                )
        return total


@dataclass(slots=True)
class _PendingLimitIdea:
    idea_id: str
    pair: str
    mode: Mode
    setup: SetupKind
    side: Side
    edge: EdgeKind
    placed_bar_utc: datetime
    bars_elapsed: int
    ttl_bars: int
    entry: float
    stop: float
    t1: float
    t2: float
    r_distance: float
    lot_t1: float
    lot_t2: float
    risk_pct: float
    risk_money: float
    score_total: float
    raw_rel_volume: float
    spread: float
    basis: float

    def to_pending_order(self) -> PendingOrder:
        return PendingOrder(
            idea_id=self.idea_id,
            pair=self.pair,
            mode=self.mode,
            side=self.side,
            placed_bar_utc=self.placed_bar_utc,
            bars_elapsed=self.bars_elapsed,
            ttl_bars=self.ttl_bars,
            entry=self.entry,
            t1=self.t1,
            risk_pct=self.risk_pct,
        )


@dataclass(slots=True)
class _SlippedMarketOrder:
    idea_id: str
    plan: OrderPlan
    sized: SizedOrderPlan
    basis: float
    stop: float
    t1: float
    t2: float
    bars_remaining: int
    signal_bar_utc: datetime

    def to_open_trade(self) -> OpenTrade:
        return OpenTrade(
            idea_id=self.idea_id,
            pair=self.plan.pair,
            mode=self.plan.mode,
            side=self.plan.side,
            opened_bar_utc=self.signal_bar_utc,
            bars_held=0,
            risk_pct=self.sized.total_risk_pct,
        )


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


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc_iso(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None or dt.utcoffset() != UTC.utcoffset(dt):
        raise ValueError(f"Expected UTC ISO-8601 timestamp, got {raw!r}")
    return dt.astimezone(UTC)


def _normalize_modes(modes: Sequence[Mode] | ReplayMode) -> tuple[Mode, ...]:
    if isinstance(modes, str):
        if modes == "both":
            return ("scalp", "swing")
        if modes in ("scalp", "swing"):
            return (modes,)
        raise ValueError(f"Unsupported mode {modes!r}; expected 'scalp', 'swing', or 'both'")
    ordered: list[Mode] = []
    for m in modes:
        if m not in ("scalp", "swing"):
            raise ValueError(f"Unsupported mode {m!r}")
        if m not in ordered:
            ordered.append(m)
    if not ordered:
        raise ValueError("At least one mode ('scalp' or 'swing') must be specified")
    ordered.sort(key=lambda m: 0 if m == "scalp" else 1)
    return tuple(ordered)


def _ensure_ascending_m1(m1_bars: Sequence[M1BidAskBar]) -> tuple[M1BidAskBar, ...]:
    is_sorted = all(
        m1_bars[i].open_time_utc <= m1_bars[i + 1].open_time_utc
        for i in range(len(m1_bars) - 1)
    )
    if is_sorted:
        return tuple(m1_bars)
    return tuple(sorted(m1_bars, key=lambda b: b.open_time_utc))


def validate_oos_guard(end_date: date, *, allow_oos: bool = False) -> None:
    """Refuse evaluation touching the sealed OOS window unless ``allow_oos=True``."""
    if not allow_oos and end_date >= DEFAULT_OOS_START:
        raise ValueError(
            f"OOS seal violation: end_date {end_date.isoformat()} >= "
            f"{DEFAULT_OOS_START.isoformat()}. Pass allow_oos=True / --allow-oos only "
            "for final locked OOS evaluation."
        )


def default_symbol_spec(
    pair: str,
    *,
    tick_size: float | None = None,
    pip_size: float | None = None,
) -> SymbolSpec:
    """Return default demo ``SymbolSpec`` for ``pair`` with optional precision overrides."""
    clean_pair = validate_pair(pair)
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
    return SymbolSpec(
        pair=clean_pair,
        tick_size=eff_tick,
        tick_value=DEFAULT_EURUSD_SPEC.tick_value,
        pip_size=eff_pip,
        volume_min=DEFAULT_EURUSD_SPEC.volume_min,
        volume_step=DEFAULT_EURUSD_SPEC.volume_step,
        volume_max=DEFAULT_EURUSD_SPEC.volume_max,
    )


def compute_config_hash(config: Mapping[str, Any]) -> str:
    """Return canonical SHA-256 hex digest of strategy-affecting config sections."""
    canonical: dict[str, Any] = {}
    for section in _STRATEGY_HASH_SECTIONS:
        if section not in config:
            raise ValueError(f"Missing required config section {section!r} for hash")
        canonical[section] = config[section]
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _apply_scalp_accept_tf_override(
    config: Mapping[str, Any],
    scalp_accept_tf: int | None,
) -> dict[str, Any]:
    copied = copy.deepcopy(dict(config))
    if scalp_accept_tf is not None:
        tf_val = _require_positive_int(scalp_accept_tf, "scalp_accept_tf")
        if tf_val not in (15, 30):
            raise ValueError(f"scalp_accept_tf must be 15 or 30, got {tf_val!r}")
        copied["scalp"]["accept_tf_min"] = tf_val
    return copied


def _replace_with_retry(
    src: Path,
    dst: Path,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt >= _REPLACE_ATTEMPTS - 1:
                raise
            sleep_fn(_REPLACE_BACKOFF_SEC * (attempt + 1))


def _atomic_write_text(
    path: Path,
    write_body: Callable[[IO[str]], None],
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="") as handle:
            write_body(handle)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(tmp_path, path, sleep_fn=sleep_fn)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_gzip_text(
    path: Path,
    write_body: Callable[[IO[str]], None],
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    try:
        with open(tmp_path, "wb") as raw_file:
            with (
                gzip.GzipFile(fileobj=raw_file, mode="wb", mtime=0) as gz_file,
                io.TextIOWrapper(gz_file, encoding="utf-8", newline="") as text_file,
            ):
                write_body(text_file)
                text_file.flush()
            raw_file.flush()
            os.fsync(raw_file.fileno())
        _replace_with_retry(tmp_path, path, sleep_fn=sleep_fn)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _serialize_order_plan(plan: OrderPlan) -> dict[str, Any]:
    return {
        "pair": plan.pair,
        "mode": plan.mode,
        "setup": plan.setup,
        "side": plan.side,
        "edge": plan.edge,
        "order_type": plan.order_type,
        "bar_close_utc": _format_utc_iso(plan.bar_close_utc),
        "entry": plan.entry,
        "stop": plan.stop,
        "t1": plan.t1,
        "t2": plan.t2,
        "r_distance": plan.r_distance,
        "limit_ttl_bars": plan.limit_ttl_bars,
        "score": {
            "total": plan.score.total,
            "factors": [[k, v] for k, v in plan.score.factors],
            "weighted_points": [[k, v] for k, v in plan.score.weighted_points],
            "raw_metrics": [[k, v] for k, v in plan.score.raw_metrics],
        },
    }


def _deserialize_order_plan(raw: Mapping[str, Any]) -> OrderPlan:
    raw_score = raw["score"]
    score = ScoreResult(
        total=float(raw_score["total"]),
        factors=tuple((str(k), float(v)) for k, v in raw_score["factors"]),
        weighted_points=tuple(
            (str(k), float(v)) for k, v in raw_score["weighted_points"]
        ),
        raw_metrics=tuple((str(k), float(v)) for k, v in raw_score["raw_metrics"]),
    )
    return OrderPlan(
        pair=str(raw["pair"]),
        mode=str(raw["mode"]),  # type: ignore[arg-type]
        setup=str(raw["setup"]),  # type: ignore[arg-type]
        side=str(raw["side"]),  # type: ignore[arg-type]
        edge=str(raw["edge"]),  # type: ignore[arg-type]
        order_type=str(raw["order_type"]),  # type: ignore[arg-type]
        bar_close_utc=_parse_utc_iso(str(raw["bar_close_utc"])),
        entry=float(raw["entry"]),
        stop=float(raw["stop"]),
        t1=float(raw["t1"]),
        t2=float(raw["t2"]),
        r_distance=float(raw["r_distance"]),
        score=score,
        limit_ttl_bars=(
            None if raw["limit_ttl_bars"] is None else int(raw["limit_ttl_bars"])
        ),
    )


def _replay_mode_worker_task(
    task: tuple[
        tuple[M1BidAskBar, ...],
        str,
        Mode,
        dict[str, Any],
        float,
        float,
        date,
        date,
        int,
    ],
) -> tuple[DecisionStep, ...]:
    """Top-level picklable worker evaluating one mode into sorted ``DecisionStep``s."""
    (
        ordered_m1,
        clean_pair,
        mode,
        cfg,
        tick_size,
        pip_size,
        start_date,
        end_date,
        progress_every,
    ) = task
    collected: list[DecisionStep] = []

    def _collect(snap: Snapshot, decision: Decision, brain_state: BrainState) -> None:
        collected.append(
            DecisionStep(
                mode=mode,
                bar_close_utc=snap.now_utc,
                spread=snap.spread,
                is_frozen=brain_state.is_frozen,
                decision=decision,
            )
        )

    replay_mode(
        ordered_m1,
        clean_pair,
        mode,
        cfg,
        tick_size=tick_size,
        pip_size=pip_size,
        start_date=start_date,
        end_date=end_date,
        progress_every=progress_every,
        progress_fn=None,
        on_step=_collect,
    )
    return tuple(collected)


def build_decision_stream(
    m1_bars: Sequence[M1BidAskBar],
    pair: str,
    modes: Sequence[Mode],
    config: Mapping[str, Any],
    *,
    start_date: date,
    end_date: date,
    tick_size: float | None = None,
    pip_size: float | None = None,
    progress_every: int = 0,
    progress_fn: Callable[[str], None] | None = None,
    workers: int = 1,
) -> DecisionStream:
    """Evaluate ``core.brain.evaluate`` chronologically over loaded M1 Bid/Ask bars."""
    clean_pair = validate_pair(pair)
    norm_modes = _normalize_modes(modes)
    _require_non_negative_int(progress_every, "progress_every")
    eff_workers = resolve_worker_count(workers)
    spec = default_symbol_spec(clean_pair, tick_size=tick_size, pip_size=pip_size)
    config_hash = compute_config_hash(config)

    ordered_m1 = _ensure_ascending_m1(m1_bars)
    if not ordered_m1:
        return DecisionStream(
            config_hash=config_hash,
            pair=clean_pair,
            modes=norm_modes,
            start_date=start_date,
            end_date=end_date,
            tick_size=spec.tick_size,
            pip_size=spec.pip_size,
            m1_count=0,
            steps=(),
        )

    steps: list[DecisionStep] = []
    if eff_workers > 1 and len(norm_modes) > 1:
        plain_cfg = copy.deepcopy(dict(config))
        tasks = [
            (
                ordered_m1,
                clean_pair,
                mode,
                plain_cfg,
                spec.tick_size,
                spec.pip_size,
                start_date,
                end_date,
                progress_every,
            )
            for mode in norm_modes
        ]
        with ProcessPoolExecutor(max_workers=min(eff_workers, len(tasks))) as pool:
            for mode_steps in pool.map(_replay_mode_worker_task, tasks):
                steps.extend(mode_steps)
    else:
        for mode in norm_modes:
            def _record_step(
                snap: Snapshot,
                decision: Decision,
                brain_state: BrainState,
                *,
                active_mode: Mode = mode,
            ) -> None:
                steps.append(
                    DecisionStep(
                        mode=active_mode,
                        bar_close_utc=snap.now_utc,
                        spread=snap.spread,
                        is_frozen=brain_state.is_frozen,
                        decision=decision,
                    )
                )

            replay_mode(
                ordered_m1,
                clean_pair,
                mode,
                config,
                tick_size=spec.tick_size,
                pip_size=spec.pip_size,
                start_date=start_date,
                end_date=end_date,
                progress_every=progress_every,
                progress_fn=progress_fn,
                on_step=_record_step,
            )

    if len(norm_modes) > 1:
        steps.sort(key=lambda s: (s.bar_close_utc, 0 if s.mode == "scalp" else 1))

    return DecisionStream(
        config_hash=config_hash,
        pair=clean_pair,
        modes=norm_modes,
        start_date=start_date,
        end_date=end_date,
        tick_size=spec.tick_size,
        pip_size=spec.pip_size,
        m1_count=len(ordered_m1),
        steps=tuple(steps),
    )


def save_decision_stream(path: Path, stream: DecisionStream) -> None:
    """Atomically write ``DecisionStream`` as compressed JSON Lines (``.jsonl.gz``)."""
    header = {
        "schema_version": 1,
        "config_hash": stream.config_hash,
        "pair": stream.pair,
        "modes": list(stream.modes),
        "start_date": stream.start_date.isoformat(),
        "end_date": stream.end_date.isoformat(),
        "tick_size": stream.tick_size,
        "pip_size": stream.pip_size,
        "m1_count": stream.m1_count,
    }

    def _write(handle: IO[str]) -> None:
        handle.write(json.dumps(header, separators=(",", ":")))
        handle.write("\n")
        for step in stream.steps:
            if isinstance(step.decision, OrderPlan):
                rec = {
                    "mode": step.mode,
                    "bar_close_utc": _format_utc_iso(step.bar_close_utc),
                    "spread": step.spread,
                    "is_frozen": step.is_frozen,
                    "decision_kind": "ORDER_PLAN",
                    "reject_reason": "",
                    "order_plan": _serialize_order_plan(step.decision),
                }
            else:
                rec = {
                    "mode": step.mode,
                    "bar_close_utc": _format_utc_iso(step.bar_close_utc),
                    "spread": step.spread,
                    "is_frozen": step.is_frozen,
                    "decision_kind": "REJECT",
                    "reject_reason": step.decision.reason,
                    "reject_bar_close_utc": (
                        None
                        if step.decision.bar_close_utc is None
                        else _format_utc_iso(step.decision.bar_close_utc)
                    ),
                    "order_plan": None,
                }
            handle.write(json.dumps(rec, separators=(",", ":")))
            handle.write("\n")

    _atomic_write_gzip_text(Path(path), _write)


def load_decision_stream(
    path: Path,
    *,
    expected_config: Mapping[str, Any] | None = None,
    expected_pair: str | None = None,
    expected_modes: Sequence[Mode] | None = None,
    expected_start_date: date | None = None,
    expected_end_date: date | None = None,
    expected_tick_size: float | None = None,
    expected_pip_size: float | None = None,
    expected_m1_count: int | None = None,
) -> DecisionStream:
    """Load a cached ``.jsonl.gz`` decision stream and verify metadata/config hash strictly."""
    stream_path = Path(path)
    if not stream_path.exists():
        raise FileNotFoundError(f"Decision stream file not found: {stream_path}")

    with gzip.open(stream_path, "rt", encoding="utf-8") as handle:
        header_line = handle.readline()
        if not header_line:
            raise ValueError(f"Empty decision stream file: {stream_path}")
        header = json.loads(header_line)
        if not isinstance(header, Mapping) or header.get("schema_version") != 1:
            raise ValueError(f"Invalid decision stream header in {stream_path}")

        config_hash = str(header["config_hash"])
        pair = validate_pair(str(header["pair"]))
        modes = _normalize_modes([str(m) for m in header["modes"]])  # type: ignore[misc]
        start_date = date.fromisoformat(str(header["start_date"]))
        end_date = date.fromisoformat(str(header["end_date"]))
        tick_size = float(header["tick_size"])
        pip_size = float(header["pip_size"])
        m1_count = int(header["m1_count"])

        if expected_config is not None:
            expected_hash = compute_config_hash(expected_config)
            if config_hash != expected_hash:
                raise ValueError(
                    f"Decision stream config hash mismatch: cache={config_hash}, "
                    f"current={expected_hash}"
                )
        if expected_pair is not None and pair != validate_pair(expected_pair):
            raise ValueError(
                f"Decision stream pair mismatch: cache={pair}, expected={expected_pair}"
            )
        if expected_modes is not None and modes != _normalize_modes(expected_modes):
            raise ValueError(
                f"Decision stream modes mismatch: cache={modes}, expected={expected_modes}"
            )
        if expected_start_date is not None and start_date != expected_start_date:
            raise ValueError(
                f"Decision stream start_date mismatch: cache={start_date}, "
                f"expected={expected_start_date}"
            )
        if expected_end_date is not None and end_date != expected_end_date:
            raise ValueError(
                f"Decision stream end_date mismatch: cache={end_date}, "
                f"expected={expected_end_date}"
            )
        if expected_tick_size is not None and abs(tick_size - expected_tick_size) > EPS:
            raise ValueError(
                f"Decision stream tick_size mismatch: cache={tick_size}, "
                f"expected={expected_tick_size}"
            )
        if expected_pip_size is not None and abs(pip_size - expected_pip_size) > EPS:
            raise ValueError(
                f"Decision stream pip_size mismatch: cache={pip_size}, "
                f"expected={expected_pip_size}"
            )
        if expected_m1_count is not None and m1_count != expected_m1_count:
            raise ValueError(
                f"Decision stream m1_count mismatch: cache={m1_count}, "
                f"expected={expected_m1_count}"
            )

        steps: list[DecisionStep] = []
        for raw_line in handle:
            stripped = raw_line.strip()
            if not stripped:
                continue
            rec = json.loads(stripped)
            step_mode: Mode = str(rec["mode"])  # type: ignore[assignment]
            bar_close = _parse_utc_iso(str(rec["bar_close_utc"]))
            spread = float(rec["spread"])
            is_frozen = bool(rec["is_frozen"])
            kind = rec["decision_kind"]
            if kind == "ORDER_PLAN":
                decision: Decision = _deserialize_order_plan(rec["order_plan"])
            elif kind == "REJECT":
                raw_rej_dt = rec.get("reject_bar_close_utc")
                rej_dt = (
                    bar_close
                    if "reject_bar_close_utc" not in rec
                    else (None if raw_rej_dt is None else _parse_utc_iso(str(raw_rej_dt)))
                )
                decision = Reject(
                    pair=pair,
                    mode=step_mode,
                    bar_close_utc=rej_dt,
                    reason=str(rec["reject_reason"]),
                )
            else:
                raise ValueError(f"Unknown decision_kind in stream: {kind!r}")
            steps.append(
                DecisionStep(
                    mode=step_mode,
                    bar_close_utc=bar_close,
                    spread=spread,
                    is_frozen=is_frozen,
                    decision=decision,
                )
            )

    return DecisionStream(
        config_hash=config_hash,
        pair=pair,
        modes=modes,
        start_date=start_date,
        end_date=end_date,
        tick_size=tick_size,
        pip_size=pip_size,
        m1_count=m1_count,
        steps=tuple(steps),
    )


def _close_leg(
    idea: _ActiveIdea,
    leg: _OpenLeg,
    *,
    exit_price: float,
    exit_time_utc: datetime,
    exit_reason: str,
    spec: SymbolSpec,
    commission_per_lot: float,
) -> float:
    sign = 1.0 if idea.side == "long" else -1.0
    gross = sign * ((exit_price - leg.entry_price) / spec.tick_size) * spec.tick_value * leg.lot
    exit_comm = 0.5 * commission_per_lot * leg.lot
    leg.exit_price = exit_price
    leg.exit_time_utc = exit_time_utc
    leg.exit_reason = exit_reason
    leg.gross_pnl = gross
    leg.exit_commission = exit_comm
    return gross - exit_comm


def _combined_exit_reason(r1: str, r2: str) -> str:
    if r1 == r2:
        return r1
    return f"{r1}+{r2}"


def _finalize_trade(idea: _ActiveIdea) -> TradeRecord:
    t1 = idea.t1_leg
    t2 = idea.t2_leg
    assert t1.exit_price is not None and t1.exit_time_utc is not None and t1.exit_reason is not None
    assert t2.exit_price is not None and t2.exit_time_utc is not None and t2.exit_reason is not None

    gross_pnl = t1.gross_pnl + t2.gross_pnl
    total_commission = idea.entry_commission + t1.exit_commission + t2.exit_commission
    net_pnl = gross_pnl - total_commission
    net_r = (net_pnl / idea.risk_money) if idea.risk_money > 0.0 else 0.0
    exit_time = max(t1.exit_time_utc, t2.exit_time_utc)

    return TradeRecord(
        idea_id=idea.idea_id,
        pair=idea.pair,
        mode=idea.mode,
        setup=idea.setup,
        side=idea.side,
        edge=idea.edge,
        order_type=idea.order_type,
        signal_bar_utc=idea.signal_bar_utc,
        entry_time_utc=idea.entry_time_utc,
        exit_time_utc=exit_time,
        entry=idea.entry,
        stop=idea.stop,
        t1=idea.t1,
        t2=idea.t2,
        r_distance=idea.r_distance,
        lot_t1=t1.lot,
        lot_t2=t2.lot,
        risk_money=idea.risk_money,
        score_total=idea.score_total,
        raw_rel_volume=idea.raw_rel_volume,
        spread=idea.spread,
        basis=idea.basis,
        t1_exit_price=t1.exit_price,
        t2_exit_price=t2.exit_price,
        t1_exit_reason=t1.exit_reason,
        t2_exit_reason=t2.exit_reason,
        exit_reason=_combined_exit_reason(t1.exit_reason, t2.exit_reason),
        gross_pnl=gross_pnl,
        commission=total_commission,
        net_pnl=net_pnl,
        net_r=net_r,
        utc_hour=idea.signal_bar_utc.astimezone(UTC).hour,
    )


def _check_open_legs_on_m1(
    idea: _ActiveIdea,
    m1: M1BidAskBar,
    spec: SymbolSpec,
    commission_per_lot: float,
    *,
    just_entered: bool = False,
) -> float:
    """Evaluate conservative SL-first exit on both open legs against one M1 bar."""
    cash_delta = 0.0
    for leg in (idea.t1_leg, idea.t2_leg):
        if leg.exit_time_utc is not None:
            continue
        target_label = "TP_T1" if leg.leg_name == "T1" else "TP_T2"
        if idea.side == "long":
            if just_entered and leg.entry_price <= leg.stop:
                cash_delta += _close_leg(
                    idea,
                    leg,
                    exit_price=leg.entry_price,
                    exit_time_utc=m1.close_time_utc,
                    exit_reason="SL",
                    spec=spec,
                    commission_per_lot=commission_per_lot,
                )
            elif m1.bid_l <= leg.stop:
                sl_price = (
                    min(m1.bid_o, leg.stop)
                    if not just_entered or m1.ask_o <= leg.entry_price
                    else leg.stop
                )
                cash_delta += _close_leg(
                    idea,
                    leg,
                    exit_price=sl_price,
                    exit_time_utc=m1.close_time_utc,
                    exit_reason="SL",
                    spec=spec,
                    commission_per_lot=commission_per_lot,
                )
            elif m1.bid_h >= leg.target:
                cash_delta += _close_leg(
                    idea,
                    leg,
                    exit_price=leg.target,
                    exit_time_utc=m1.close_time_utc,
                    exit_reason=target_label,
                    spec=spec,
                    commission_per_lot=commission_per_lot,
                )
        else:
            if just_entered and leg.entry_price >= leg.stop:
                cash_delta += _close_leg(
                    idea,
                    leg,
                    exit_price=leg.entry_price,
                    exit_time_utc=m1.close_time_utc,
                    exit_reason="SL",
                    spec=spec,
                    commission_per_lot=commission_per_lot,
                )
            elif m1.ask_h >= leg.stop:
                sl_price = (
                    max(m1.ask_o, leg.stop)
                    if not just_entered or m1.bid_o >= leg.entry_price
                    else leg.stop
                )
                cash_delta += _close_leg(
                    idea,
                    leg,
                    exit_price=sl_price,
                    exit_time_utc=m1.close_time_utc,
                    exit_reason="SL",
                    spec=spec,
                    commission_per_lot=commission_per_lot,
                )
            elif m1.ask_l <= leg.target:
                cash_delta += _close_leg(
                    idea,
                    leg,
                    exit_price=leg.target,
                    exit_time_utc=m1.close_time_utc,
                    exit_reason=target_label,
                    spec=spec,
                    commission_per_lot=commission_per_lot,
                )
    return cash_delta


def _compute_slice_metrics(label: str, trades: Sequence[TradeRecord]) -> SliceMetrics:
    count = len(trades)
    if count == 0:
        return SliceMetrics(
            label=label,
            trades=0,
            win_rate=0.0,
            mean_r=0.0,
            total_r=0.0,
            profit_factor=0.0,
            net_pnl=0.0,
        )
    wins = sum(1 for t in trades if t.net_pnl > 0.0)
    total_r = sum(t.net_r for t in trades)
    net_pnl = sum(t.net_pnl for t in trades)
    gross_win = sum(t.net_pnl for t in trades if t.net_pnl > 0.0)
    gross_loss = abs(sum(t.net_pnl for t in trades if t.net_pnl <= 0.0))
    if gross_loss > 0.0:
        pf = gross_win / gross_loss
    elif gross_win > 0.0:
        pf = math.inf
    else:
        pf = 0.0
    return SliceMetrics(
        label=label,
        trades=count,
        win_rate=wins / count,
        mean_r=total_r / count,
        total_r=total_r,
        profit_factor=pf,
        net_pnl=net_pnl,
    )


def _session_for_hour(hour: int) -> str:
    if 0 <= hour < 7:
        return "Asia (00-07)"
    if 7 <= hour < 13:
        return "London (07-13)"
    if 13 <= hour < 21:
        return "NY (13-21)"
    return "Late (21-24)"


def _volume_bucket(rel_volume: float) -> str:
    if rel_volume < 1.0:
        return "<1.0"
    if rel_volume < 1.2:
        return "1.0-1.2"
    return ">=1.2"


def _score_bucket(score_total: float) -> str:
    if score_total < 80.0:
        return "70-79"
    if score_total < 90.0:
        return "80-89"
    return "90-100"


def _compute_diagnostic_slices(trades: Sequence[TradeRecord]) -> DiagnosticSlices:
    by_mode = tuple(
        _compute_slice_metrics(lbl, [t for t in trades if t.mode == lbl])
        for lbl in ("scalp", "swing")
    )
    by_setup = tuple(
        _compute_slice_metrics(lbl, [t for t in trades if t.setup == lbl])
        for lbl in ("rejection", "acceptance")
    )
    by_volume_bucket = tuple(
        _compute_slice_metrics(
            lbl, [t for t in trades if _volume_bucket(t.raw_rel_volume) == lbl]
        )
        for lbl in ("<1.0", "1.0-1.2", ">=1.2")
    )
    by_utc_hour = tuple(
        _compute_slice_metrics(f"{h:02d}", [t for t in trades if t.utc_hour == h])
        for h in range(24)
    )
    by_session = tuple(
        _compute_slice_metrics(
            lbl, [t for t in trades if _session_for_hour(t.utc_hour) == lbl]
        )
        for lbl in ("Asia (00-07)", "London (07-13)", "NY (13-21)", "Late (21-24)")
    )
    by_score_bucket = tuple(
        _compute_slice_metrics(
            lbl, [t for t in trades if _score_bucket(t.score_total) == lbl]
        )
        for lbl in ("70-79", "80-89", "90-100")
    )
    return DiagnosticSlices(
        by_mode=by_mode,
        by_setup=by_setup,
        by_volume_bucket=by_volume_bucket,
        by_utc_hour=by_utc_hour,
        by_session=by_session,
        by_score_bucket=by_score_bucket,
    )


def _compute_backtest_metrics(
    trades: Sequence[TradeRecord],
    *,
    ideas_generated: int,
    risk_rejected: int,
    orders_placed: int,
    orders_filled: int,
    limit_cancelled: int,
    initial_equity: float,
    final_equity: float,
    max_drawdown_pct: float,
) -> BacktestMetrics:
    base = _compute_slice_metrics("ALL", trades)
    win_rs = [t.net_r for t in trades if t.net_pnl > 0.0]
    loss_rs = [t.net_r for t in trades if t.net_pnl <= 0.0]
    avg_win_r = (sum(win_rs) / len(win_rs)) if win_rs else 0.0
    avg_loss_r = (sum(loss_rs) / len(loss_rs)) if loss_rs else 0.0
    net_pnl = final_equity - initial_equity
    return_pct = (net_pnl / initial_equity) * 100.0 if initial_equity > 0.0 else 0.0
    exit_counts = Counter(t.exit_reason for t in trades)
    return BacktestMetrics(
        ideas_generated=ideas_generated,
        risk_rejected=risk_rejected,
        orders_placed=orders_placed,
        orders_filled=orders_filled,
        limit_cancelled=limit_cancelled,
        trades_closed=base.trades,
        win_rate=base.win_rate,
        mean_r=base.mean_r,
        total_r=base.total_r,
        profit_factor=base.profit_factor,
        net_pnl=net_pnl,
        return_pct=return_pct,
        max_drawdown_pct=max_drawdown_pct,
        avg_win_r=avg_win_r,
        avg_loss_r=avg_loss_r,
        exit_reason_counts=tuple(sorted(exit_counts.items())),
    )


def _apply_target_overrides(
    *,
    entry: float,
    stop: float,
    t1: float,
    t2: float,
    side: Side,
    exit_override: ExitOverrideConfig | None,
) -> tuple[float, float]:
    """Apply simulator-only front-run scaling and R-caps to T1/T2 targets."""
    if exit_override is None or (
        exit_override.tp_front_run_pct == 1.0
        and exit_override.max_t1_r is None
        and exit_override.max_t2_r is None
    ):
        return (t1, t2)

    sign = 1.0 if side == "long" else -1.0
    sl_dist = abs(entry - stop)
    t1_dist = max(0.0, sign * (t1 - entry)) * exit_override.tp_front_run_pct
    t2_dist = max(0.0, sign * (t2 - entry)) * exit_override.tp_front_run_pct
    if exit_override.max_t1_r is not None:
        t1_dist = min(t1_dist, exit_override.max_t1_r * sl_dist)
    if exit_override.max_t2_r is not None:
        t2_dist = min(t2_dist, exit_override.max_t2_r * sl_dist)
    if t2_dist < t1_dist:
        t2_dist = t1_dist
    return (entry + sign * t1_dist, entry + sign * t2_dist)


def _tighten_leg_sl(leg: _OpenLeg, side: Side, candidate_sl: float) -> None:
    """Monotonically tighten a leg SL (never widen existing protection)."""
    if leg.exit_time_utc is not None:
        return
    if side == "long":
        if candidate_sl > leg.stop:
            leg.stop = candidate_sl
    else:
        if candidate_sl < leg.stop:
            leg.stop = candidate_sl


def _apply_exit_overrides_after_bar(
    idea: _ActiveIdea,
    m1: M1BidAskBar,
    spec: SymbolSpec,
    exit_override: ExitOverrideConfig | None,
) -> None:
    """Apply simulator-only BE / soft-BE / step-lock rules strictly after M1 bar check."""
    if exit_override is None or exit_override.is_baseline_noop:
        return

    sign = 1.0 if idea.side == "long" else -1.0
    be_sl = idea.entry + sign * exit_override.be_buffer_pips * spec.pip_size

    if (
        exit_override.move_t2_be_on_t1_fill
        and idea.t1_leg.exit_time_utc is not None
        and idea.t1_leg.exit_reason == "TP_T1"
        and idea.t2_leg.exit_time_utc is None
    ):
        _tighten_leg_sl(idea.t2_leg, idea.side, be_sl)

    r_dist = abs(idea.entry - idea.stop)
    if r_dist <= EPS:
        r_dist = idea.r_distance
    if r_dist <= EPS:
        return

    fav_price = m1.bid_h if idea.side == "long" else m1.ask_l
    mfe_r = sign * (fav_price - idea.entry) / r_dist

    if (
        exit_override.soft_be_trigger_r is not None
        and mfe_r >= exit_override.soft_be_trigger_r
    ):
        _tighten_leg_sl(idea.t1_leg, idea.side, be_sl)
        _tighten_leg_sl(idea.t2_leg, idea.side, be_sl)

    if (
        exit_override.step_lock_trigger_r is not None
        and exit_override.step_lock_sl_r is not None
        and mfe_r >= exit_override.step_lock_trigger_r
    ):
        lock_sl = idea.entry + sign * exit_override.step_lock_sl_r * r_dist
        _tighten_leg_sl(idea.t1_leg, idea.side, lock_sl)
        _tighten_leg_sl(idea.t2_leg, idea.side, lock_sl)


def simulate_stream(
    stream: DecisionStream,
    m1_bars: Sequence[M1BidAskBar],
    config: Mapping[str, Any],
    *,
    symbol_spec: SymbolSpec | None = None,
    initial_equity: float = DEFAULT_INITIAL_EQUITY,
    commission_per_lot: float = DEFAULT_COMMISSION_PER_LOT,
    stress: StressConfig | None = None,
    exit_override: ExitOverrideConfig | None = None,
) -> BacktestResult:
    """Simulate M1 Bid/Ask fills, ``lifecycle.check_exits``, and ``risk.approve`` over a ``DecisionStream``."""
    _require_positive_finite(initial_equity, "initial_equity")
    _require_non_negative_finite(commission_per_lot, "commission_per_lot")
    spec = (
        default_symbol_spec(
            stream.pair, tick_size=stream.tick_size, pip_size=stream.pip_size
        )
        if symbol_spec is None
        else symbol_spec
    )
    if spec.pair != stream.pair:
        raise ValueError(
            f"symbol_spec.pair ({spec.pair!r}) does not match stream.pair ({stream.pair!r})"
        )

    ordered_m1 = _ensure_ascending_m1(m1_bars)
    bid_bars = tuple(bar.to_bid_bar() for bar in ordered_m1)
    m1_open_times = [bar.open_time_utc for bar in ordered_m1]
    m1_close_times = [bar.close_time_utc for bar in ordered_m1]
    end_now_utc = m1_close_times[-1] if m1_close_times else None

    # Precompute decision bar open times per mode ONLY when lifecycle checks pending orders
    decision_bars_by_mode: dict[Mode, tuple[Bar, ...]] = {}
    decision_closes_by_mode: dict[Mode, list[datetime]] = {}
    window_bars_by_mode: dict[Mode, int] = {}
    if end_now_utc is not None:
        for m in stream.modes:
            tf = _require_positive_int(config[m]["decision_tf_min"], f"{m}.decision_tf_min")
            wb = _require_positive_int(config[m]["window_bars"], f"{m}.window_bars")
            dbars = aggregate_bars(bid_bars, tf, end_now_utc)
            decision_bars_by_mode[m] = dbars
            decision_closes_by_mode[m] = [b.close_time_utc for b in dbars]
            window_bars_by_mode[m] = wb

    max_basis_pips = float(config["guards"]["max_basis_pips"])
    rng = random.Random(stress.seed) if stress is not None else None

    equity = float(initial_equity)
    peak_equity = equity
    max_drawdown_pct = 0.0
    utc_day_start_equity = equity
    realized_pnl_utc_today = 0.0
    current_utc_day: date | None = None

    active_ideas: list[_ActiveIdea] = []
    pending_limits: list[_PendingLimitIdea] = []
    slipped_markets: list[_SlippedMarketOrder] = []
    closed_trades: list[TradeRecord] = []

    ideas_generated = 0
    risk_rejected = 0
    orders_placed = 0
    orders_filled = 0
    limit_cancelled = 0
    reject_reasons: Counter[str] = Counter()
    cancel_reasons: Counter[str] = Counter()

    m1_idx = 0
    n_m1 = len(ordered_m1)

    def _update_dd(mark_eq: float) -> None:
        nonlocal peak_equity, max_drawdown_pct
        if mark_eq > peak_equity:
            peak_equity = mark_eq
        elif peak_equity > 0.0:
            dd = ((peak_equity - mark_eq) / peak_equity) * 100.0
            if dd > max_drawdown_pct:
                max_drawdown_pct = dd

    def _roll_utc_day_if_needed(dt_day: date) -> None:
        nonlocal current_utc_day, utc_day_start_equity, realized_pnl_utc_today
        if current_utc_day is None:
            current_utc_day = dt_day
        elif dt_day > current_utc_day:
            current_utc_day = dt_day
            utc_day_start_equity = equity
            realized_pnl_utc_today = 0.0

    def _open_active_idea(
        *,
        idea_id: str,
        plan: OrderPlan,
        sized: SizedOrderPlan,
        entry_price: float,
        entry_time_utc: datetime,
        opened_bar_utc: datetime,
        stop_price: float,
        t1_price: float,
        t2_price: float,
        basis: float,
        spread: float,
    ) -> _ActiveIdea:
        nonlocal equity, realized_pnl_utc_today, orders_filled
        entry_comm = 0.5 * commission_per_lot * (sized.lot_t1 + sized.lot_t2)
        equity -= entry_comm
        realized_pnl_utc_today -= entry_comm
        orders_filled += 1
        raw_metrics = dict(plan.score.raw_metrics)
        rel_vol = float(raw_metrics.get("rel_volume", 0.0))
        return _ActiveIdea(
            idea_id=idea_id,
            pair=plan.pair,
            mode=plan.mode,
            setup=plan.setup,
            side=plan.side,
            edge=plan.edge,
            order_type=plan.order_type,
            signal_bar_utc=plan.bar_close_utc,
            entry_time_utc=entry_time_utc,
            opened_bar_utc=opened_bar_utc,
            bars_held=0,
            initial_risk_pct=sized.total_risk_pct,
            risk_money=sized.risk_money,
            r_distance=plan.r_distance,
            entry=entry_price,
            stop=stop_price,
            t1=t1_price,
            t2=t2_price,
            score_total=plan.score.total,
            raw_rel_volume=rel_vol,
            spread=spread,
            basis=basis,
            t1_leg=_OpenLeg(
                leg_name="T1",
                lot=sized.lot_t1,
                entry_price=entry_price,
                stop=stop_price,
                target=t1_price,
            ),
            t2_leg=_OpenLeg(
                leg_name="T2",
                lot=sized.lot_t2,
                entry_price=entry_price,
                stop=stop_price,
                target=t2_price,
            ),
            entry_commission=entry_comm,
        )

    def _process_m1_bar(m1: M1BidAskBar) -> None:
        nonlocal equity, realized_pnl_utc_today
        _roll_utc_day_if_needed(m1.open_time_utc.astimezone(UTC).date())

        # 1. Check already-open legs on this M1 bar (conservative SL-first)
        still_active: list[_ActiveIdea] = []
        for idea in active_ideas:
            cash_delta = _check_open_legs_on_m1(
                idea, m1, spec, commission_per_lot, just_entered=False
            )
            if cash_delta != 0.0:
                equity += cash_delta
                realized_pnl_utc_today += cash_delta
            if (
                idea.t1_leg.exit_time_utc is not None
                and idea.t2_leg.exit_time_utc is not None
            ):
                closed_trades.append(_finalize_trade(idea))
            else:
                _apply_exit_overrides_after_bar(idea, m1, spec, exit_override)
                still_active.append(idea)
        active_ideas[:] = still_active

        # 2. Check queued 1-bar slipped market orders
        if slipped_markets:
            remaining_slipped: list[_SlippedMarketOrder] = []
            for item in slipped_markets:
                item.bars_remaining -= 1
                if item.bars_remaining > 0:
                    remaining_slipped.append(item)
                    continue
                fill_p = (
                    m1.ask_o if item.plan.side == "long" else m1.bid_o
                ) + item.basis
                new_idea = _open_active_idea(
                    idea_id=item.idea_id,
                    plan=item.plan,
                    sized=item.sized,
                    entry_price=fill_p,
                    entry_time_utc=m1.close_time_utc,
                    opened_bar_utc=item.signal_bar_utc,
                    stop_price=item.stop,
                    t1_price=item.t1,
                    t2_price=item.t2,
                    basis=item.basis,
                    spread=max(0.0, m1.spread),
                )
                cash_delta = _check_open_legs_on_m1(
                    new_idea, m1, spec, commission_per_lot, just_entered=True
                )
                if cash_delta != 0.0:
                    equity += cash_delta
                    realized_pnl_utc_today += cash_delta
                if (
                    new_idea.t1_leg.exit_time_utc is not None
                    and new_idea.t2_leg.exit_time_utc is not None
                ):
                    closed_trades.append(_finalize_trade(new_idea))
                else:
                    _apply_exit_overrides_after_bar(new_idea, m1, spec, exit_override)
                    active_ideas.append(new_idea)
            slipped_markets[:] = remaining_slipped

        # 3. Check pending acceptance limit orders (never fills on placement bar)
        if pending_limits:
            remaining_limits: list[_PendingLimitIdea] = []
            for lim in pending_limits:
                if m1.open_time_utc < lim.placed_bar_utc:
                    remaining_limits.append(lim)
                    continue
                filled = False
                fill_price = 0.0
                if lim.side == "long":
                    if m1.ask_l <= lim.entry:
                        filled = True
                        fill_price = min(m1.ask_o, lim.entry)
                else:
                    if m1.bid_h >= lim.entry:
                        filled = True
                        fill_price = max(m1.bid_o, lim.entry)

                if not filled:
                    remaining_limits.append(lim)
                    continue

                lim_plan = OrderPlan(
                    pair=lim.pair,
                    mode=lim.mode,
                    setup=lim.setup,
                    side=lim.side,
                    edge=lim.edge,
                    order_type="limit",
                    bar_close_utc=lim.placed_bar_utc,
                    entry=lim.entry,
                    stop=lim.stop,
                    t1=lim.t1,
                    t2=lim.t2,
                    r_distance=lim.r_distance,
                    score=ScoreResult(
                        total=lim.score_total,
                        factors=(),
                        weighted_points=(),
                        raw_metrics=(("rel_volume", lim.raw_rel_volume),),
                    ),
                    limit_ttl_bars=lim.ttl_bars,
                )
                lim_sized = SizedOrderPlan(
                    plan=lim_plan,
                    total_risk_pct=lim.risk_pct,
                    risk_money=lim.risk_money,
                    lot_t1=lim.lot_t1,
                    lot_t2=lim.lot_t2,
                )
                new_idea = _open_active_idea(
                    idea_id=lim.idea_id,
                    plan=lim_plan,
                    sized=lim_sized,
                    entry_price=fill_price,
                    entry_time_utc=m1.close_time_utc,
                    opened_bar_utc=lim.placed_bar_utc,
                    stop_price=lim.stop,
                    t1_price=lim.t1,
                    t2_price=lim.t2,
                    basis=lim.basis,
                    spread=lim.spread,
                )
                cash_delta = _check_open_legs_on_m1(
                    new_idea, m1, spec, commission_per_lot, just_entered=True
                )
                if cash_delta != 0.0:
                    equity += cash_delta
                    realized_pnl_utc_today += cash_delta
                if (
                    new_idea.t1_leg.exit_time_utc is not None
                    and new_idea.t2_leg.exit_time_utc is not None
                ):
                    closed_trades.append(_finalize_trade(new_idea))
                else:
                    _apply_exit_overrides_after_bar(new_idea, m1, spec, exit_override)
                    active_ideas.append(new_idea)
            pending_limits[:] = remaining_limits

        _update_dd(equity)

    for step in stream.steps:
        # Step (a): Process all M1 bars up to step.bar_close_utc chronologically
        while m1_idx < n_m1 and ordered_m1[m1_idx].close_time_utc <= step.bar_close_utc:
            _process_m1_bar(ordered_m1[m1_idx])
            m1_idx += 1

        # Roll UTC day at midnight bar_close_utc before lifecycle/risk checks
        _roll_utc_day_if_needed(step.bar_close_utc.astimezone(UTC).date())

        # Resolve latest M1 Bid/Ask close at or before bar_close_utc for marking & lifecycle
        mark_idx = m1_idx - 1
        if mark_idx >= 0:
            mark_m1 = ordered_m1[mark_idx]
            mark_bid = mark_m1.bid_c
            mark_ask = mark_m1.ask_c
        else:
            mark_bid = 0.0
            mark_ask = 0.0

        # Step (c): Increment bars_held / bars_elapsed for this mode and run core.lifecycle.check_exits
        for idea in active_ideas:
            if idea.mode == step.mode:
                idea.bars_held += 1
        for lim in pending_limits:
            if lim.mode == step.mode:
                lim.bars_elapsed += 1

        if active_ideas or pending_limits:
            has_mode_pending = any(lim.mode == step.mode for lim in pending_limits)
            if has_mode_pending and step.mode in decision_closes_by_mode:
                d_closes = decision_closes_by_mode[step.mode]
                d_idx = bisect_right(d_closes, step.bar_close_utc) - 1
                if d_idx >= 0:
                    win_idx = max(0, d_idx - window_bars_by_mode[step.mode] + 1)
                    win_open = decision_bars_by_mode[step.mode][win_idx].open_time_utc
                    lo = bisect_left(m1_open_times, win_open)
                    hi = bisect_right(m1_close_times, step.bar_close_utc)
                    lc_m1s = bid_bars[lo:hi]
                else:
                    lc_m1s = ()
            else:
                lc_m1s = ()

            lc_snap = Snapshot(
                pair=stream.pair,
                mode=step.mode,
                now_utc=step.bar_close_utc,
                m1_bars=lc_m1s,
                spread=step.spread,
                tick_size=spec.tick_size,
                pip_size=spec.pip_size,
            )
            lc_state = BrainState(
                is_frozen=step.is_frozen, last_bar_utc=step.bar_close_utc
            )
            actions = lifecycle.check_exits(
                tuple(idea.to_open_trade() for idea in active_ideas),
                tuple(lim.to_pending_order() for lim in pending_limits),
                lc_snap,
                lc_state,
                config,
            )
            if actions:
                close_actions = {
                    a.idea_id: a.reason for a in actions if a.action == "close_market"
                }
                cancel_actions = {
                    a.idea_id: a.reason for a in actions if a.action == "cancel_limit"
                }
                if close_actions:
                    kept_active: list[_ActiveIdea] = []
                    for idea in active_ideas:
                        reason = close_actions.get(idea.idea_id)
                        if reason is None:
                            kept_active.append(idea)
                            continue
                        exit_p = mark_bid if idea.side == "long" else mark_ask
                        for leg in (idea.t1_leg, idea.t2_leg):
                            if leg.exit_time_utc is None:
                                cash_delta = _close_leg(
                                    idea,
                                    leg,
                                    exit_price=exit_p,
                                    exit_time_utc=step.bar_close_utc,
                                    exit_reason=reason,
                                    spec=spec,
                                    commission_per_lot=commission_per_lot,
                                )
                                equity += cash_delta
                                realized_pnl_utc_today += cash_delta
                        closed_trades.append(_finalize_trade(idea))
                    active_ideas[:] = kept_active

                if cancel_actions:
                    kept_limits: list[_PendingLimitIdea] = []
                    for lim in pending_limits:
                        reason = cancel_actions.get(lim.idea_id)
                        if reason is None:
                            kept_limits.append(lim)
                            continue
                        limit_cancelled += 1
                        cancel_reasons[reason] += 1
                    pending_limits[:] = kept_limits

        # Step (d): Evaluate new OrderPlan through core.risk.approve
        if isinstance(step.decision, OrderPlan):
            plan = step.decision
            ideas_generated += 1
            floating_pnl = (
                sum(idea.floating_pnl(mark_bid, mark_ask, spec) for idea in active_ideas)
                if mark_idx >= 0
                else 0.0
            )
            account = AccountState(
                equity=max(0.0, equity),
                utc_day_start_equity=utc_day_start_equity,
                realized_pnl_utc_today=realized_pnl_utc_today,
                floating_pnl=floating_pnl,
            )
            open_for_risk = tuple(idea.to_open_trade() for idea in active_ideas) + tuple(
                sm.to_open_trade() for sm in slipped_markets
            )
            pending_for_risk = tuple(lim.to_pending_order() for lim in pending_limits)
            risk_decision = risk.approve(
                plan,
                account,
                open_for_risk,
                pending_for_risk,
                spec,
                config,
                live_spread=step.spread,
            )
            if isinstance(risk_decision, Reject):
                risk_rejected += 1
                reject_reasons[risk_decision.reason] += 1
            else:
                sized = risk_decision
                basis = 0.0
                aborted_basis = False
                if stress is not None and rng is not None:
                    if stress.basis_max_pips > 0.0:
                        sign = -1.0 if rng.random() < 0.5 else 1.0
                        basis_pips = sign * rng.uniform(
                            stress.basis_min_pips, stress.basis_max_pips
                        )
                        if abs(basis_pips) > max_basis_pips + EPS:
                            aborted_basis = True
                            risk_rejected += 1
                            reject_reasons["BASIS_TOO_WIDE"] += 1
                        else:
                            basis = basis_pips * spec.pip_size

                if not aborted_basis:
                    orders_placed += 1
                    idea_id = f"V7_{step.mode}_{orders_placed}"
                    shifted_entry = plan.entry + basis
                    shifted_stop = plan.stop + basis
                    shifted_t1, shifted_t2 = _apply_target_overrides(
                        entry=shifted_entry,
                        stop=shifted_stop,
                        t1=plan.t1 + basis,
                        t2=plan.t2 + basis,
                        side=plan.side,
                        exit_override=exit_override,
                    )

                    if plan.order_type == "market":
                        if stress is not None and stress.slippage_bars > 0:
                            slipped_markets.append(
                                _SlippedMarketOrder(
                                    idea_id=idea_id,
                                    plan=plan,
                                    sized=sized,
                                    basis=basis,
                                    stop=shifted_stop,
                                    t1=shifted_t1,
                                    t2=shifted_t2,
                                    bars_remaining=stress.slippage_bars,
                                    signal_bar_utc=step.bar_close_utc,
                                )
                            )
                        else:
                            active_ideas.append(
                                _open_active_idea(
                                    idea_id=idea_id,
                                    plan=plan,
                                    sized=sized,
                                    entry_price=shifted_entry,
                                    entry_time_utc=step.bar_close_utc,
                                    opened_bar_utc=step.bar_close_utc,
                                    stop_price=shifted_stop,
                                    t1_price=shifted_t1,
                                    t2_price=shifted_t2,
                                    basis=basis,
                                    spread=step.spread,
                                )
                            )
                    else:
                        ttl = (
                            int(config[step.mode]["accept_limit_ttl_bars"])
                            if plan.limit_ttl_bars is None
                            else plan.limit_ttl_bars
                        )
                        raw_metrics = dict(plan.score.raw_metrics)
                        pending_limits.append(
                            _PendingLimitIdea(
                                idea_id=idea_id,
                                pair=plan.pair,
                                mode=plan.mode,
                                setup=plan.setup,
                                side=plan.side,
                                edge=plan.edge,
                                placed_bar_utc=step.bar_close_utc,
                                bars_elapsed=0,
                                ttl_bars=ttl,
                                entry=shifted_entry,
                                stop=shifted_stop,
                                t1=shifted_t1,
                                t2=shifted_t2,
                                r_distance=plan.r_distance,
                                lot_t1=sized.lot_t1,
                                lot_t2=sized.lot_t2,
                                risk_pct=sized.total_risk_pct,
                                risk_money=sized.risk_money,
                                score_total=plan.score.total,
                                raw_rel_volume=float(raw_metrics.get("rel_volume", 0.0)),
                                spread=step.spread,
                                basis=basis,
                            )
                        )

        # Mark-to-market equity drawdown check at bar close
        if mark_idx >= 0 and active_ideas:
            mark_floating = sum(
                idea.floating_pnl(mark_bid, mark_ask, spec) for idea in active_ideas
            )
            _update_dd(equity + mark_floating)
        else:
            _update_dd(equity)

    metrics = _compute_backtest_metrics(
        closed_trades,
        ideas_generated=ideas_generated,
        risk_rejected=risk_rejected,
        orders_placed=orders_placed,
        orders_filled=orders_filled,
        limit_cancelled=limit_cancelled,
        initial_equity=float(initial_equity),
        final_equity=equity,
        max_drawdown_pct=max_drawdown_pct,
    )
    slices = _compute_diagnostic_slices(closed_trades)
    return BacktestResult(
        pair=stream.pair,
        modes=stream.modes,
        start_date=stream.start_date,
        end_date=stream.end_date,
        initial_equity=float(initial_equity),
        final_equity=equity,
        commission_per_lot=float(commission_per_lot),
        metrics=metrics,
        slices=slices,
        trades=tuple(closed_trades),
        reject_reason_counts=tuple(sorted(reject_reasons.items())),
        cancel_reason_counts=tuple(sorted(cancel_reasons.items())),
    )


def _mean_and_std(values: Sequence[float]) -> tuple[float, float]:
    if not values:
        return (0.0, 0.0)
    if any(math.isinf(v) for v in values):
        return (math.inf, 0.0)
    mean_v = statistics.mean(values)
    std_v = statistics.stdev(values) if len(values) >= 2 else 0.0
    return (mean_v, std_v)


def _run_single_control_seed(
    seed: int,
    templates: Sequence[TradeRecord],
    valid_slots_by_mode: Mapping[Mode, Sequence[tuple[datetime, float, float, float]]],
    m1_bars: Sequence[M1BidAskBar],
    config: Mapping[str, Any],
    *,
    pair: str,
    modes: tuple[Mode, ...],
    spec: SymbolSpec,
    initial_equity: float,
    commission_per_lot: float,
) -> BacktestMetrics:
    """Evaluate one seeded random-entry control over the exact same M1 Bid/Ask engine."""
    rng = random.Random(seed)
    scheduled: list[tuple[datetime, Mode, Side, TradeRecord, float, float, float]] = []
    for tpl in templates:
        slots = valid_slots_by_mode[tpl.mode]
        if not slots:
            continue
        bar_close, bid_c, ask_c, spread = rng.choice(slots)
        side: Side = rng.choice(("long", "short"))
        scheduled.append((bar_close, tpl.mode, side, tpl, bid_c, ask_c, spread))
    scheduled.sort(key=lambda item: (item[0], 0 if item[1] == "scalp" else 1))

    decision_tf_by_mode = {
        m: _require_positive_int(config[m]["decision_tf_min"], f"{m}.decision_tf_min")
        for m in modes
    }

    ordered_m1 = _ensure_ascending_m1(m1_bars)
    bid_bars = tuple(bar.to_bid_bar() for bar in ordered_m1)
    end_now_utc = ordered_m1[-1].close_time_utc
    decision_closes: list[tuple[datetime, Mode]] = []
    for m in modes:
        for b in aggregate_bars(bid_bars, decision_tf_by_mode[m], end_now_utc):
            decision_closes.append((b.close_time_utc, m))
    decision_closes.sort(key=lambda item: (item[0], 0 if item[1] == "scalp" else 1))

    equity = float(initial_equity)
    peak_equity = equity
    max_drawdown_pct = 0.0
    active: list[_ActiveIdea] = []
    closed: list[TradeRecord] = []
    sched_idx = 0
    m1_idx = 0
    n_m1 = len(ordered_m1)

    def _dd(val: float) -> None:
        nonlocal peak_equity, max_drawdown_pct
        if val > peak_equity:
            peak_equity = val
        elif peak_equity > 0.0:
            dd = ((peak_equity - val) / peak_equity) * 100.0
            if dd > max_drawdown_pct:
                max_drawdown_pct = dd

    for bar_close, step_mode in decision_closes:
        while m1_idx < n_m1 and ordered_m1[m1_idx].close_time_utc <= bar_close:
            m1 = ordered_m1[m1_idx]
            kept: list[_ActiveIdea] = []
            for idea in active:
                delta = _check_open_legs_on_m1(
                    idea, m1, spec, commission_per_lot, just_entered=False
                )
                equity += delta
                if (
                    idea.t1_leg.exit_time_utc is not None
                    and idea.t2_leg.exit_time_utc is not None
                ):
                    closed.append(_finalize_trade(idea))
                else:
                    kept.append(idea)
            active[:] = kept
            _dd(equity)
            m1_idx += 1

        mark_m1 = ordered_m1[m1_idx - 1] if m1_idx > 0 else ordered_m1[0]
        for idea in active:
            if idea.mode == step_mode:
                idea.bars_held += 1
        if active:
            lc_snap = Snapshot(
                pair=pair,
                mode=step_mode,
                now_utc=bar_close,
                m1_bars=(),
                spread=max(0.0, mark_m1.spread),
                tick_size=spec.tick_size,
                pip_size=spec.pip_size,
            )
            lc_state = BrainState(is_frozen=True, last_bar_utc=bar_close)
            actions = lifecycle.check_exits(
                tuple(idea.to_open_trade() for idea in active),
                (),
                lc_snap,
                lc_state,
                config,
            )
            close_reasons = {
                a.idea_id: a.reason for a in actions if a.action == "close_market"
            }
            if close_reasons:
                kept_after_lc: list[_ActiveIdea] = []
                for idea in active:
                    reason = close_reasons.get(idea.idea_id)
                    if reason is None:
                        kept_after_lc.append(idea)
                        continue
                    exit_p = mark_m1.bid_c if idea.side == "long" else mark_m1.ask_c
                    for leg in (idea.t1_leg, idea.t2_leg):
                        if leg.exit_time_utc is None:
                            equity += _close_leg(
                                idea,
                                leg,
                                exit_price=exit_p,
                                exit_time_utc=bar_close,
                                exit_reason=reason,
                                spec=spec,
                                commission_per_lot=commission_per_lot,
                            )
                    closed.append(_finalize_trade(idea))
                active[:] = kept_after_lc

        while (
            sched_idx < len(scheduled)
            and scheduled[sched_idx][0] == bar_close
            and scheduled[sched_idx][1] == step_mode
        ):
            _, _, side, tpl, bid_c, ask_c, spread = scheduled[sched_idx]
            sched_idx += 1
            sign = 1.0 if side == "long" else -1.0
            tpl_sign = 1.0 if tpl.side == "long" else -1.0
            t1_r = abs((tpl.t1 - tpl.entry) * tpl_sign) / tpl.r_distance
            t2_r = abs((tpl.t2 - tpl.entry) * tpl_sign) / tpl.r_distance
            entry_p = ask_c if side == "long" else bid_c
            stop_p = entry_p - sign * tpl.r_distance
            t1_p = entry_p + sign * t1_r * tpl.r_distance
            t2_p = entry_p + sign * t2_r * tpl.r_distance
            entry_comm = 0.5 * commission_per_lot * (tpl.lot_t1 + tpl.lot_t2)
            equity -= entry_comm
            active.append(
                _ActiveIdea(
                    idea_id=f"CTRL_{seed}_{len(closed) + len(active) + 1}",
                    pair=pair,
                    mode=step_mode,
                    setup=tpl.setup,
                    side=side,
                    edge=tpl.edge,
                    order_type="market",
                    signal_bar_utc=bar_close,
                    entry_time_utc=bar_close,
                    opened_bar_utc=bar_close,
                    bars_held=0,
                    initial_risk_pct=0.0,
                    risk_money=tpl.risk_money,
                    r_distance=tpl.r_distance,
                    entry=entry_p,
                    stop=stop_p,
                    t1=t1_p,
                    t2=t2_p,
                    score_total=tpl.score_total,
                    raw_rel_volume=tpl.raw_rel_volume,
                    spread=spread,
                    basis=0.0,
                    t1_leg=_OpenLeg("T1", tpl.lot_t1, entry_p, stop_p, t1_p),
                    t2_leg=_OpenLeg("T2", tpl.lot_t2, entry_p, stop_p, t2_p),
                    entry_commission=entry_comm,
                )
            )

        if active:
            fl = sum(
                idea.floating_pnl(mark_m1.bid_c, mark_m1.ask_c, spec) for idea in active
            )
            _dd(equity + fl)
        else:
            _dd(equity)

    # On short synthetic windows that do not end on Friday flat, close remaining control trades
    if active:
        last_m1 = ordered_m1[-1]
        for idea in active:
            exit_p = last_m1.bid_c if idea.side == "long" else last_m1.ask_c
            for leg in (idea.t1_leg, idea.t2_leg):
                if leg.exit_time_utc is None:
                    equity += _close_leg(
                        idea,
                        leg,
                        exit_price=exit_p,
                        exit_time_utc=last_m1.close_time_utc,
                        exit_reason="END_OF_DATA",
                        spec=spec,
                        commission_per_lot=commission_per_lot,
                    )
            closed.append(_finalize_trade(idea))
        _dd(equity)

    return _compute_backtest_metrics(
        closed,
        ideas_generated=len(scheduled),
        risk_rejected=0,
        orders_placed=len(scheduled),
        orders_filled=len(scheduled),
        limit_cancelled=0,
        initial_equity=float(initial_equity),
        final_equity=equity,
        max_drawdown_pct=max_drawdown_pct,
    )


def _run_control_seed_worker_task(
    task: tuple[
        int,
        tuple[TradeRecord, ...],
        dict[Mode, list[tuple[datetime, float, float, float]]],
        tuple[M1BidAskBar, ...],
        dict[str, Any],
        str,
        tuple[Mode, ...],
        SymbolSpec,
        float,
        float,
    ],
) -> BacktestMetrics:
    """Top-level picklable worker executing one random-control seed."""
    (
        seed,
        baseline_trades,
        valid_slots_by_mode,
        ordered_m1,
        cfg,
        pair,
        modes,
        spec,
        initial_equity,
        commission_per_lot,
    ) = task
    return _run_single_control_seed(
        seed,
        baseline_trades,
        valid_slots_by_mode,
        ordered_m1,
        cfg,
        pair=pair,
        modes=modes,
        spec=spec,
        initial_equity=initial_equity,
        commission_per_lot=commission_per_lot,
    )


def run_random_control(
    baseline: BacktestResult,
    m1_bars: Sequence[M1BidAskBar],
    config: Mapping[str, Any],
    *,
    seeds: Sequence[int] | int = DEFAULT_CONTROL_SEEDS,
    base_seed: int = DEFAULT_CONTROL_BASE_SEED,
    symbol_spec: SymbolSpec | None = None,
    initial_equity: float = DEFAULT_INITIAL_EQUITY,
    commission_per_lot: float = DEFAULT_COMMISSION_PER_LOT,
    workers: int = 1,
) -> RandomControlResult:
    """Run seeded random-timestamp / random-side control matching baseline trade template stats."""
    eff_workers = resolve_worker_count(workers)
    if isinstance(seeds, int):
        n_seeds = _require_non_negative_int(seeds, "seeds")
        seed_tuple = tuple(base_seed + i for i in range(n_seeds))
    else:
        seed_tuple = tuple(int(s) for s in seeds)

    if not seed_tuple or not baseline.trades or not m1_bars:
        return RandomControlResult(
            seeds=seed_tuple,
            trade_count_per_seed=len(baseline.trades),
            per_seed_metrics=(),
            expectancy_r_mean=0.0,
            expectancy_r_std=0.0,
            profit_factor_mean=0.0,
            profit_factor_std=0.0,
            win_rate_mean=0.0,
            win_rate_std=0.0,
            return_pct_mean=0.0,
            return_pct_std=0.0,
            max_drawdown_pct_mean=0.0,
            max_drawdown_pct_std=0.0,
        )

    ordered_m1 = _ensure_ascending_m1(m1_bars)
    spec = default_symbol_spec(baseline.pair) if symbol_spec is None else symbol_spec
    bid_bars = tuple(bar.to_bid_bar() for bar in ordered_m1)
    m1_close_times = [bar.close_time_utc for bar in ordered_m1]
    end_now_utc = m1_close_times[-1]
    poc_bars = _require_positive_int(
        config["profile"]["poc_migration_bars"], "profile.poc_migration_bars"
    )

    valid_slots_by_mode: dict[Mode, list[tuple[datetime, float, float, float]]] = {}
    for mode in baseline.modes:
        tf = _require_positive_int(config[mode]["decision_tf_min"], f"{mode}.decision_tf_min")
        wb = _require_positive_int(config[mode]["window_bars"], f"{mode}.window_bars")
        dbars = aggregate_bars(bid_bars, tf, end_now_utc)
        warmup = wb + poc_bars - 1
        slots: list[tuple[datetime, float, float, float]] = []
        for idx in range(warmup, max(warmup, len(dbars) - 1)):
            bar_close = dbars[idx].close_time_utc
            if lifecycle.is_weekend_no_new_utc(bar_close, config):
                continue
            m1_pos = bisect_right(m1_close_times, bar_close) - 1
            if m1_pos < 0:
                continue
            m1_last = ordered_m1[m1_pos]
            slots.append(
                (bar_close, m1_last.bid_c, m1_last.ask_c, max(0.0, m1_last.spread))
            )
        # Fallback if fixture is shorter than warmup
        if not slots:
            for idx in range(max(0, len(dbars) - 1)):
                bar_close = dbars[idx].close_time_utc
                if lifecycle.is_weekend_no_new_utc(bar_close, config):
                    continue
                m1_pos = bisect_right(m1_close_times, bar_close) - 1
                if m1_pos >= 0:
                    m1_last = ordered_m1[m1_pos]
                    slots.append(
                        (
                            bar_close,
                            m1_last.bid_c,
                            m1_last.ask_c,
                            max(0.0, m1_last.spread),
                        )
                    )
        valid_slots_by_mode[mode] = slots

    if eff_workers > 1 and len(seed_tuple) > 1:
        plain_cfg = copy.deepcopy(dict(config))
        tasks = [
            (
                s,
                baseline.trades,
                valid_slots_by_mode,
                ordered_m1,
                plain_cfg,
                baseline.pair,
                baseline.modes,
                spec,
                initial_equity,
                commission_per_lot,
            )
            for s in seed_tuple
        ]
        with ProcessPoolExecutor(max_workers=min(eff_workers, len(tasks))) as pool:
            per_seed = tuple(pool.map(_run_control_seed_worker_task, tasks))
    else:
        per_seed = tuple(
            _run_single_control_seed(
                s,
                baseline.trades,
                valid_slots_by_mode,
                ordered_m1,
                config,
                pair=baseline.pair,
                modes=baseline.modes,
                spec=spec,
                initial_equity=initial_equity,
                commission_per_lot=commission_per_lot,
            )
            for s in seed_tuple
        )

    exp_mean, exp_std = _mean_and_std([m.mean_r for m in per_seed])
    pf_mean, pf_std = _mean_and_std([m.profit_factor for m in per_seed])
    wr_mean, wr_std = _mean_and_std([m.win_rate for m in per_seed])
    ret_mean, ret_std = _mean_and_std([m.return_pct for m in per_seed])
    dd_mean, dd_std = _mean_and_std([m.max_drawdown_pct for m in per_seed])

    return RandomControlResult(
        seeds=seed_tuple,
        trade_count_per_seed=len(baseline.trades),
        per_seed_metrics=per_seed,
        expectancy_r_mean=exp_mean,
        expectancy_r_std=exp_std,
        profit_factor_mean=pf_mean,
        profit_factor_std=pf_std,
        win_rate_mean=wr_mean,
        win_rate_std=wr_std,
        return_pct_mean=ret_mean,
        return_pct_std=ret_std,
        max_drawdown_pct_mean=dd_mean,
        max_drawdown_pct_std=dd_std,
    )


def _trade_to_csv_row(trade: TradeRecord) -> list[Any]:
    return [
        trade.idea_id,
        trade.pair,
        trade.mode,
        trade.setup,
        trade.side,
        trade.edge,
        trade.order_type,
        _format_utc_iso(trade.signal_bar_utc),
        _format_utc_iso(trade.entry_time_utc),
        _format_utc_iso(trade.exit_time_utc),
        trade.entry,
        trade.stop,
        trade.t1,
        trade.t2,
        trade.r_distance,
        trade.lot_t1,
        trade.lot_t2,
        trade.risk_money,
        trade.score_total,
        trade.raw_rel_volume,
        trade.spread,
        trade.basis,
        trade.t1_exit_price,
        trade.t2_exit_price,
        trade.t1_exit_reason,
        trade.t2_exit_reason,
        trade.exit_reason,
        trade.gross_pnl,
        trade.commission,
        trade.net_pnl,
        trade.net_r,
        trade.utc_hour,
    ]


def _write_trades_csv_atomic(path: Path, trades: Sequence[TradeRecord]) -> None:
    def _write(handle: IO[str]) -> None:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(TRADE_CSV_COLUMNS)
        for trade in trades:
            writer.writerow(_trade_to_csv_row(trade))

    _atomic_write_text(path, _write)


def _metrics_to_dict(m: BacktestMetrics) -> dict[str, Any]:
    return {
        "ideas_generated": m.ideas_generated,
        "risk_rejected": m.risk_rejected,
        "orders_placed": m.orders_placed,
        "orders_filled": m.orders_filled,
        "limit_cancelled": m.limit_cancelled,
        "trades_closed": m.trades_closed,
        "win_rate": m.win_rate,
        "mean_r": m.mean_r,
        "total_r": m.total_r,
        "profit_factor": m.profit_factor,
        "net_pnl": m.net_pnl,
        "return_pct": m.return_pct,
        "max_drawdown_pct": m.max_drawdown_pct,
        "avg_win_r": m.avg_win_r,
        "avg_loss_r": m.avg_loss_r,
        "exit_reason_counts": dict(m.exit_reason_counts),
    }


def _slice_to_list(items: Sequence[SliceMetrics]) -> list[dict[str, Any]]:
    return [
        {
            "label": s.label,
            "trades": s.trades,
            "win_rate": s.win_rate,
            "mean_r": s.mean_r,
            "total_r": s.total_r,
            "profit_factor": s.profit_factor,
            "net_pnl": s.net_pnl,
        }
        for s in items
    ]


def _report_to_dict(
    result: BacktestResult,
    *,
    scalp_accept_tf: int,
    stress: StressConfig | None,
    random_control: RandomControlResult | None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "pair": result.pair,
        "modes": list(result.modes),
        "start_date": result.start_date.isoformat(),
        "end_date": result.end_date.isoformat(),
        "scalp_accept_tf": scalp_accept_tf,
        "initial_equity": result.initial_equity,
        "final_equity": result.final_equity,
        "commission_per_lot": result.commission_per_lot,
        "stress": (
            None
            if stress is None
            else {
                "seed": stress.seed,
                "basis_min_pips": stress.basis_min_pips,
                "basis_max_pips": stress.basis_max_pips,
                "slippage_bars": stress.slippage_bars,
            }
        ),
        "metrics": _metrics_to_dict(result.metrics),
        "reject_reason_counts": dict(result.reject_reason_counts),
        "cancel_reason_counts": dict(result.cancel_reason_counts),
        "slices": {
            "by_mode": _slice_to_list(result.slices.by_mode),
            "by_setup": _slice_to_list(result.slices.by_setup),
            "by_volume_bucket": _slice_to_list(result.slices.by_volume_bucket),
            "by_utc_hour": _slice_to_list(result.slices.by_utc_hour),
            "by_session": _slice_to_list(result.slices.by_session),
            "by_score_bucket": _slice_to_list(result.slices.by_score_bucket),
        },
    }
    if random_control is not None:
        payload["random_control"] = {
            "seeds": list(random_control.seeds),
            "trade_count_per_seed": random_control.trade_count_per_seed,
            "expectancy_r_mean": random_control.expectancy_r_mean,
            "expectancy_r_std": random_control.expectancy_r_std,
            "profit_factor_mean": random_control.profit_factor_mean,
            "profit_factor_std": random_control.profit_factor_std,
            "win_rate_mean": random_control.win_rate_mean,
            "win_rate_std": random_control.win_rate_std,
            "return_pct_mean": random_control.return_pct_mean,
            "return_pct_std": random_control.return_pct_std,
            "max_drawdown_pct_mean": random_control.max_drawdown_pct_mean,
            "max_drawdown_pct_std": random_control.max_drawdown_pct_std,
            "per_seed_metrics": [_metrics_to_dict(m) for m in random_control.per_seed_metrics],
        }
    return payload


_WORKER_M1_CACHE: dict[tuple[str, str, date, date], tuple[M1BidAskBar, ...]] = {}
_WORKER_STREAM_CACHE: dict[tuple[str, str, tuple[Mode, ...], date, date, str], DecisionStream] = {}


def _run_scenario_task(scenario: BacktestScenario) -> ScenarioOutcome:
    """Top-level picklable worker executing one ``BacktestScenario``."""
    raw_cfg: Mapping[str, Any]
    if scenario.config is not None:
        raw_cfg = scenario.config
    else:
        cfg_p = DEFAULT_CONFIG_PATH if scenario.config_path is None else Path(scenario.config_path)
        raw_cfg = load_config(cfg_p)
    cfg = _apply_scalp_accept_tf_override(raw_cfg, scenario.scalp_accept_tf)

    clean_pair = validate_pair(scenario.pair)
    norm_modes = _normalize_modes(scenario.modes)
    spec = default_symbol_spec(clean_pair)

    if scenario.m1_bars is not None:
        ordered_m1 = _ensure_ascending_m1(scenario.m1_bars)
        eff_start = (
            ordered_m1[0].open_time_utc.date()
            if scenario.start_date is None and ordered_m1
            else scenario.start_date
        )
        eff_end = (
            ordered_m1[-1].open_time_utc.date()
            if scenario.end_date is None and ordered_m1
            else scenario.end_date
        )
        if eff_start is None or eff_end is None:
            raise ValueError("Cannot infer start_date/end_date from empty m1_bars")
        validate_oos_guard(eff_end, allow_oos=scenario.allow_oos)
    else:
        root_dir = DEFAULT_DATA_DIR if scenario.data_dir is None else Path(scenario.data_dir)
        if scenario.start_date is None or scenario.end_date is None:
            inf_s, inf_e = infer_date_range(root_dir, clean_pair)
            eff_start = inf_s if scenario.start_date is None else scenario.start_date
            eff_end = inf_e if scenario.end_date is None else scenario.end_date
        else:
            eff_start = scenario.start_date
            eff_end = scenario.end_date
        if eff_start > eff_end:
            raise ValueError(
                f"start_date ({eff_start.isoformat()}) must be <= end_date ({eff_end.isoformat()})"
            )
        validate_oos_guard(eff_end, allow_oos=scenario.allow_oos)
        m1_key = (str(root_dir.resolve()), clean_pair, eff_start, eff_end)
        cached_m1 = _WORKER_M1_CACHE.get(m1_key)
        if cached_m1 is None:
            loaded_m1, _ = load_date_range(root_dir, clean_pair, eff_start, eff_end)
            cached_m1 = _ensure_ascending_m1(loaded_m1)
            _WORKER_M1_CACHE[m1_key] = cached_m1
        ordered_m1 = cached_m1

    if scenario.stream is not None:
        stream = scenario.stream
    elif scenario.stream_path is not None:
        sp = Path(scenario.stream_path)
        cfg_hash = compute_config_hash(cfg)
        s_key = (
            str(sp.resolve()),
            clean_pair,
            norm_modes,
            eff_start,
            eff_end,
            cfg_hash,
        )
        cached_stream = _WORKER_STREAM_CACHE.get(s_key)
        if cached_stream is None:
            cached_stream = load_decision_stream(
                sp,
                expected_config=cfg,
                expected_pair=clean_pair,
                expected_modes=norm_modes,
                expected_start_date=eff_start,
                expected_end_date=eff_end,
                expected_tick_size=spec.tick_size,
                expected_pip_size=spec.pip_size,
                expected_m1_count=len(ordered_m1),
            )
            _WORKER_STREAM_CACHE[s_key] = cached_stream
        stream = cached_stream
    else:
        stream = build_decision_stream(
            ordered_m1,
            clean_pair,
            norm_modes,
            cfg,
            start_date=eff_start,
            end_date=eff_end,
            tick_size=spec.tick_size,
            pip_size=spec.pip_size,
        )

    res = simulate_stream(
        stream,
        ordered_m1,
        cfg,
        symbol_spec=spec,
        initial_equity=scenario.initial_equity,
        commission_per_lot=scenario.commission_per_lot,
        stress=scenario.stress,
        exit_override=scenario.exit_override,
    )
    return ScenarioOutcome(
        name=scenario.name,
        commission_per_lot=scenario.commission_per_lot,
        result=res,
    )


def run_backtest_scenarios(
    scenarios: Sequence[BacktestScenario],
    *,
    workers: int = 1,
) -> tuple[ScenarioOutcome, ...]:
    """Execute independent backtest scenarios sequentially or in parallel (deterministic order)."""
    eff_workers = resolve_worker_count(workers)
    scenario_tuple = tuple(scenarios)
    if not scenario_tuple:
        return ()
    if eff_workers <= 1 or len(scenario_tuple) <= 1:
        return tuple(_run_scenario_task(s) for s in scenario_tuple)
    with ProcessPoolExecutor(max_workers=min(eff_workers, len(scenario_tuple))) as pool:
        return tuple(pool.map(_run_scenario_task, scenario_tuple))


def _run_backtest_pipeline(
    *,
    config_path: Path = DEFAULT_CONFIG_PATH,
    data_dir: Path = DEFAULT_DATA_DIR,
    pair: str | None = None,
    modes: Sequence[Mode] | ReplayMode = ("scalp", "swing"),
    start_date: date | None = None,
    end_date: date | None = None,
    allow_oos: bool = False,
    initial_equity: float = DEFAULT_INITIAL_EQUITY,
    commission_per_lot: float = DEFAULT_COMMISSION_PER_LOT,
    tick_size: float | None = None,
    pip_size: float | None = None,
    scalp_accept_tf: int | None = None,
    save_stream_path: Path | None = None,
    load_stream_path: Path | None = None,
    stress: StressConfig | None = None,
    exit_override: ExitOverrideConfig | None = None,
    control_seeds: int = 0,
    control_base_seed: int = DEFAULT_CONTROL_BASE_SEED,
    workers: int = 1,
    out_csv: Path | None = None,
    out_json: Path | None = None,
    progress_every: int = DEFAULT_PROGRESS_EVERY,
    progress_fn: Callable[[str], None] | None = None,
) -> tuple[BacktestResult, RandomControlResult | None, Path | None, Path | None, int]:
    if save_stream_path is not None and load_stream_path is not None:
        raise ValueError("Cannot pass both save_stream_path and load_stream_path")
    eff_workers = resolve_worker_count(workers)

    raw_cfg = load_config(Path(config_path))
    cfg = _apply_scalp_accept_tf_override(raw_cfg, scalp_accept_tf)
    eff_scalp_accept_tf = int(cfg["scalp"]["accept_tf_min"])

    if pair is None:
        raw_pairs = cfg.get("pairs")
        if not isinstance(raw_pairs, list) or not raw_pairs:
            raise ValueError(f"Config 'pairs' must be a non-empty list in {config_path}")
        resolved_pair = validate_pair(str(raw_pairs[0]))
    else:
        resolved_pair = validate_pair(pair)

    norm_modes = _normalize_modes(modes)
    root_data_dir = Path(data_dir)
    if start_date is None or end_date is None:
        inf_start, inf_end = infer_date_range(root_data_dir, resolved_pair)
        eff_start = inf_start if start_date is None else start_date
        eff_end = inf_end if end_date is None else end_date
    else:
        eff_start = start_date
        eff_end = end_date

    if eff_start > eff_end:
        raise ValueError(
            f"start_date ({eff_start.isoformat()}) must be <= end_date ({eff_end.isoformat()})"
        )
    validate_oos_guard(eff_end, allow_oos=allow_oos)

    spec = default_symbol_spec(resolved_pair, tick_size=tick_size, pip_size=pip_size)
    m1_bars, _ = load_date_range(root_data_dir, resolved_pair, eff_start, eff_end)
    ordered_m1 = _ensure_ascending_m1(m1_bars)

    if load_stream_path is not None:
        stream = load_decision_stream(
            Path(load_stream_path),
            expected_config=cfg,
            expected_pair=resolved_pair,
            expected_modes=norm_modes,
            expected_start_date=eff_start,
            expected_end_date=eff_end,
            expected_tick_size=spec.tick_size,
            expected_pip_size=spec.pip_size,
            expected_m1_count=len(ordered_m1),
        )
    else:
        stream = build_decision_stream(
            ordered_m1,
            resolved_pair,
            norm_modes,
            cfg,
            start_date=eff_start,
            end_date=eff_end,
            tick_size=spec.tick_size,
            pip_size=spec.pip_size,
            progress_every=progress_every,
            progress_fn=progress_fn,
            workers=eff_workers,
        )
        if save_stream_path is not None:
            save_decision_stream(Path(save_stream_path), stream)

    result = simulate_stream(
        stream,
        ordered_m1,
        cfg,
        symbol_spec=spec,
        initial_equity=initial_equity,
        commission_per_lot=commission_per_lot,
        stress=stress,
        exit_override=exit_override,
    )

    ctrl_res: RandomControlResult | None = None
    if control_seeds > 0:
        ctrl_res = run_random_control(
            result,
            ordered_m1,
            cfg,
            seeds=control_seeds,
            base_seed=control_base_seed,
            symbol_spec=spec,
            initial_equity=initial_equity,
            commission_per_lot=commission_per_lot,
            workers=eff_workers,
        )

    if out_csv is not None:
        _write_trades_csv_atomic(Path(out_csv), result.trades)
    if out_json is not None:
        report_dict = _report_to_dict(
            result,
            scalp_accept_tf=eff_scalp_accept_tf,
            stress=stress,
            random_control=ctrl_res,
        )
        _atomic_write_text(
            Path(out_json),
            lambda h: h.write(json.dumps(report_dict, indent=2) + "\n"),
        )

    return result, ctrl_res, out_csv, out_json, eff_scalp_accept_tf


def run_backtest(
    *,
    config_path: Path = DEFAULT_CONFIG_PATH,
    data_dir: Path = DEFAULT_DATA_DIR,
    pair: str | None = None,
    modes: Sequence[Mode] | ReplayMode = ("scalp", "swing"),
    start_date: date | None = None,
    end_date: date | None = None,
    allow_oos: bool = False,
    initial_equity: float = DEFAULT_INITIAL_EQUITY,
    commission_per_lot: float = DEFAULT_COMMISSION_PER_LOT,
    tick_size: float | None = None,
    pip_size: float | None = None,
    scalp_accept_tf: int | None = None,
    save_stream_path: Path | None = None,
    load_stream_path: Path | None = None,
    stress: StressConfig | None = None,
    exit_override: ExitOverrideConfig | None = None,
    workers: int = 1,
    out_csv: Path | None = None,
    out_json: Path | None = None,
    progress_every: int = DEFAULT_PROGRESS_EVERY,
    progress_fn: Callable[[str], None] | None = None,
) -> BacktestResult:
    """Run the full Phase 3 backtest pipeline with OOS guard and optional stream cache."""
    result, _, _, _, _ = _run_backtest_pipeline(
        config_path=config_path,
        data_dir=data_dir,
        pair=pair,
        modes=modes,
        start_date=start_date,
        end_date=end_date,
        allow_oos=allow_oos,
        initial_equity=initial_equity,
        commission_per_lot=commission_per_lot,
        tick_size=tick_size,
        pip_size=pip_size,
        scalp_accept_tf=scalp_accept_tf,
        save_stream_path=save_stream_path,
        load_stream_path=load_stream_path,
        stress=stress,
        exit_override=exit_override,
        control_seeds=0,
        workers=workers,
        out_csv=out_csv,
        out_json=out_json,
        progress_every=progress_every,
        progress_fn=progress_fn,
    )
    return result


def _format_slice_table(title: str, items: Sequence[SliceMetrics]) -> list[str]:
    lines = [f"{title}:"]
    for s in items:
        if s.trades == 0 and title == "UTC Hour":
            continue
        pf_str = "inf" if math.isinf(s.profit_factor) else f"{s.profit_factor:.2f}"
        lines.append(
            f"  {s.label:<16} trades={s.trades:<5} win={s.win_rate * 100:5.1f}% "
            f"meanR={s.mean_r:+6.3f} totalR={s.total_r:+7.2f} "
            f"PF={pf_str:<6} net=${s.net_pnl:+9.2f}"
        )
    return lines


def _format_report_summary(
    result: BacktestResult,
    ctrl: RandomControlResult | None,
    *,
    scalp_accept_tf: int,
    stress: StressConfig | None,
    out_csv: Path,
    out_json: Path,
) -> str:
    m = result.metrics
    fill_pct = (m.orders_filled / m.orders_placed * 100.0) if m.orders_placed else 0.0
    pf_str = "inf" if math.isinf(m.profit_factor) else f"{m.profit_factor:.2f}"
    lines = [
        "=== ADAM V7 Phase 3 Backtest Report ===",
        f"Pair / Modes       : {result.pair} / {','.join(result.modes)}",
        f"Window (UTC)       : {result.start_date.isoformat()} .. {result.end_date.isoformat()}",
        f"Scalp Accept TF    : M{scalp_accept_tf}",
        f"Stress Mode        : {'OFF' if stress is None else stress}",
        f"Equity             : ${result.initial_equity:,.2f} -> ${result.final_equity:,.2f} ({m.return_pct:+.2f}%)",
        f"Funnel             : ideas={m.ideas_generated} | risk_rej={m.risk_rejected} | placed={m.orders_placed} | filled={m.orders_filled} ({fill_pct:.1f}%) | cancelled={m.limit_cancelled}",
        f"Performance        : trades={m.trades_closed} | win={m.win_rate * 100:.1f}% | meanR={m.mean_r:+.3f} | totalR={m.total_r:+.2f} | PF={pf_str} | maxDD={m.max_drawdown_pct:.2f}%",
        f"Avg Win / Loss R   : {m.avg_win_r:+.3f}R / {m.avg_loss_r:+.3f}R",
        f"Trades CSV         : {out_csv}",
        f"Report JSON        : {out_json}",
    ]
    lines.extend(_format_slice_table("Mode", result.slices.by_mode))
    lines.extend(_format_slice_table("Setup", result.slices.by_setup))
    lines.extend(_format_slice_table("Volume Bucket", result.slices.by_volume_bucket))
    lines.extend(_format_slice_table("Session", result.slices.by_session))
    lines.extend(_format_slice_table("UTC Hour", result.slices.by_utc_hour))
    lines.extend(_format_slice_table("Score Bucket", result.slices.by_score_bucket))

    if result.reject_reason_counts:
        lines.append("Risk / Basis Rejects:")
        for reason, cnt in result.reject_reason_counts:
            lines.append(f"  {reason:<22} {cnt}")
    if result.cancel_reason_counts:
        lines.append("Limit Cancellations:")
        for reason, cnt in result.cancel_reason_counts:
            lines.append(f"  {reason:<22} {cnt}")
    if m.exit_reason_counts:
        lines.append("Exit Reasons:")
        for reason, cnt in m.exit_reason_counts:
            lines.append(f"  {reason:<22} {cnt}")

    if ctrl is not None:
        pf_ctrl = (
            "inf"
            if math.isinf(ctrl.profit_factor_mean)
            else f"{ctrl.profit_factor_mean:.2f}+-{ctrl.profit_factor_std:.2f}"
        )
        lines.append(
            f"Random Control ({len(ctrl.seeds)} seeds x {ctrl.trade_count_per_seed} trades): "
            f"win={ctrl.win_rate_mean * 100:.1f}%+-{ctrl.win_rate_std * 100:.1f}% | "
            f"meanR={ctrl.expectancy_r_mean:+.3f}+-{ctrl.expectancy_r_std:.3f} | "
            f"PF={pf_ctrl} | ret={ctrl.return_pct_mean:+.2f}%+-{ctrl.return_pct_std:.2f}%"
        )
    return "\n".join(lines)


def _parse_cli_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid YYYY-MM-DD date {raw!r}") from exc


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run ADAM V7 Phase 3 Bid/Ask M1 backtest, stress tests, and diagnostics."
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--pair", type=str, default=None)
    parser.add_argument("--mode", choices=("scalp", "swing", "both"), default="both")
    parser.add_argument("--start", type=_parse_cli_date, default=None)
    parser.add_argument("--end", type=_parse_cli_date, default=None)
    parser.add_argument(
        "--allow-oos",
        action="store_true",
        help="Explicitly unlock sealed OOS dates >= 2025-12-13.",
    )
    parser.add_argument("--initial-equity", type=float, default=DEFAULT_INITIAL_EQUITY)
    parser.add_argument(
        "--commission-per-lot", type=float, default=DEFAULT_COMMISSION_PER_LOT
    )
    parser.add_argument("--tick-size", type=float, default=None)
    parser.add_argument("--pip-size", type=float, default=None)
    parser.add_argument("--scalp-accept-tf", type=int, choices=(15, 30), default=None)

    stream_group = parser.add_mutually_exclusive_group()
    stream_group.add_argument("--save-stream", type=Path, default=None)
    stream_group.add_argument("--load-stream", type=Path, default=None)

    parser.add_argument("--stress", action="store_true")
    parser.add_argument("--stress-seed", type=int, default=42)
    parser.add_argument("--basis-min-pips", type=float, default=0.3)
    parser.add_argument("--basis-max-pips", type=float, default=0.8)
    parser.add_argument("--slippage-bars", type=int, default=1)

    parser.add_argument("--control-seeds", type=int, default=DEFAULT_CONTROL_SEEDS)
    parser.add_argument("--control-base-seed", type=int, default=DEFAULT_CONTROL_BASE_SEED)
    parser.add_argument("--out-csv", type=Path, default=None)
    parser.add_argument("--out-json", type=Path, default=None)
    parser.add_argument("--progress-every", type=int, default=DEFAULT_PROGRESS_EVERY)
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="Worker process count (>=1, or 0 for auto CPU-1 capped at 61 on Windows).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``python -m tools.backtest``."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.progress_every < 0:
        parser.error("--progress-every must be >= 0")
    if args.control_seeds < 0:
        parser.error("--control-seeds must be >= 0")
    if args.workers < 0:
        parser.error("--workers must be >= 0")

    stress_cfg = (
        StressConfig(
            seed=args.stress_seed,
            basis_min_pips=args.basis_min_pips,
            basis_max_pips=args.basis_max_pips,
            slippage_bars=args.slippage_bars,
        )
        if args.stress
        else None
    )

    try:
        # Resolve default output paths cleanly before pipeline writes them
        cfg_peek = load_config(args.config)
        pair_peek = (
            validate_pair(str(cfg_peek["pairs"][0]))
            if args.pair is None and isinstance(cfg_peek.get("pairs"), list) and cfg_peek["pairs"]
            else (validate_pair(args.pair) if args.pair is not None else "EUR_USD")
        )
        if args.start is None or args.end is None:
            inf_s, inf_e = infer_date_range(args.data_dir, pair_peek)
            s_date = inf_s if args.start is None else args.start
            e_date = inf_e if args.end is None else args.end
        else:
            s_date = args.start
            e_date = args.end

        variant_tag = "stress" if stress_cfg is not None else (
            f"m{args.scalp_accept_tf}" if args.scalp_accept_tf is not None else "baseline"
        )
        out_csv = (
            DEFAULT_BACKTEST_DIR
            / f"{pair_peek}_{args.mode}_{s_date.isoformat()}_{e_date.isoformat()}_{variant_tag}.csv"
            if args.out_csv is None
            else args.out_csv
        )
        out_json = (
            out_csv.with_name(f"{out_csv.name}.report.json")
            if args.out_json is None
            else args.out_json
        )

        result, ctrl, _, _, eff_tf = _run_backtest_pipeline(
            config_path=args.config,
            data_dir=args.data_dir,
            pair=args.pair,
            modes=args.mode,
            start_date=s_date,
            end_date=e_date,
            allow_oos=args.allow_oos,
            initial_equity=args.initial_equity,
            commission_per_lot=args.commission_per_lot,
            tick_size=args.tick_size,
            pip_size=args.pip_size,
            scalp_accept_tf=args.scalp_accept_tf,
            save_stream_path=args.save_stream,
            load_stream_path=args.load_stream,
            stress=stress_cfg,
            control_seeds=args.control_seeds,
            control_base_seed=args.control_base_seed,
            workers=args.workers,
            out_csv=out_csv,
            out_json=out_json,
            progress_every=args.progress_every,
            progress_fn=print if args.progress_every > 0 else None,
        )
        print(
            _format_report_summary(
                result,
                ctrl,
                scalp_accept_tf=eff_tf,
                stress=stress_cfg,
                out_csv=out_csv,
                out_json=out_json,
            )
        )
        return 0
    except (FileNotFoundError, OSError, TypeError, ValueError, yaml.YAMLError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


__all__ = [
    "DEFAULT_BACKTEST_DIR",
    "DEFAULT_COMMISSION_PER_LOT",
    "DEFAULT_CONTROL_BASE_SEED",
    "DEFAULT_CONTROL_SEEDS",
    "DEFAULT_EURUSD_SPEC",
    "DEFAULT_INITIAL_EQUITY",
    "DEFAULT_OOS_START",
    "DEFAULT_PROGRESS_EVERY",
    "MAX_WINDOWS_WORKERS",
    "TRADE_CSV_COLUMNS",
    "BacktestMetrics",
    "BacktestResult",
    "BacktestScenario",
    "DecisionStep",
    "DecisionStream",
    "DiagnosticSlices",
    "ExitOverrideConfig",
    "RandomControlResult",
    "ScenarioOutcome",
    "SliceMetrics",
    "StressConfig",
    "TradeRecord",
    "build_decision_stream",
    "compute_config_hash",
    "default_symbol_spec",
    "load_decision_stream",
    "main",
    "resolve_worker_count",
    "run_backtest",
    "run_backtest_scenarios",
    "run_random_control",
    "save_decision_stream",
    "simulate_stream",
    "validate_oos_guard",
]

if __name__ == "__main__":
    raise SystemExit(main())
