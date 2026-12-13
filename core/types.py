"""Immutable domain types and structural invariants for the isolated ``core`` brain."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

Mode = Literal["scalp", "swing"]
Side = Literal["long", "short"]
SetupKind = Literal["rejection", "acceptance"]
OrderType = Literal["market", "limit"]
EdgeKind = Literal["vah", "val"]
LifecycleActionKind = Literal["close_market", "cancel_limit"]


def _require_utc(dt: datetime, field: str) -> None:
    """Validate that ``dt`` is timezone-aware and anchored at UTC (offset 0)."""
    if dt.tzinfo is None or dt.utcoffset() != timedelta(0):
        raise ValueError(f"{field} must be a timezone-aware UTC datetime, got {dt!r}")


def _require_positive(value: float, field: str) -> None:
    """Validate that a numeric field is strictly greater than zero."""
    if not (value > 0):
        raise ValueError(f"{field} must be > 0, got {value!r}")


def _require_non_negative(value: float, field: str) -> None:
    """Validate that a numeric field is greater than or equal to zero."""
    if not (value >= 0):
        raise ValueError(f"{field} must be >= 0, got {value!r}")


@dataclass(frozen=True, slots=True)
class Bar:
    """Canonical Bid OHLCV bar bounded by strict UTC open and close timestamps."""

    open_time_utc: datetime
    close_time_utc: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int

    def __post_init__(self) -> None:
        _require_utc(self.open_time_utc, "open_time_utc")
        _require_utc(self.close_time_utc, "close_time_utc")
        if self.close_time_utc <= self.open_time_utc:
            raise ValueError(
                "close_time_utc must be strictly greater than open_time_utc"
            )
        if not (self.high >= max(self.open, self.close)):
            raise ValueError("high must be >= max(open, close)")
        if not (self.low <= min(self.open, self.close)):
            raise ValueError("low must be <= min(open, close)")
        _require_non_negative(self.volume, "volume")

    @property
    def range(self) -> float:
        """Return total Bid price span of the bar (high minus low)."""
        return self.high - self.low


@dataclass(frozen=True, slots=True)
class Profile:
    """Steidlmayer market profile (Volume or TPO) with POC and Value Area edges."""

    poc: float
    vah: float
    val: float
    bin_size: float
    total_volume: float
    bins: tuple[tuple[float, float], ...]

    def __post_init__(self) -> None:
        _require_positive(self.bin_size, "bin_size")
        _require_non_negative(self.total_volume, "total_volume")
        if not (self.val <= self.poc <= self.vah):
            raise ValueError(
                f"Profile ordering requires val <= poc <= vah, got "
                f"val={self.val!r}, poc={self.poc!r}, vah={self.vah!r}"
            )


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Immutable market input passed into ``core`` for a single evaluation step."""

    pair: str
    mode: Mode
    now_utc: datetime
    m1_bars: tuple[Bar, ...]
    spread: float
    tick_size: float
    pip_size: float

    def __post_init__(self) -> None:
        _require_utc(self.now_utc, "now_utc")
        _require_non_negative(self.spread, "spread")
        _require_positive(self.tick_size, "tick_size")
        _require_positive(self.pip_size, "pip_size")


@dataclass(frozen=True, slots=True)
class BrainState:
    """Pure state carried across evaluations of ``brain.evaluate``."""

    ref_profile: Profile | None = None
    is_frozen: bool = False
    excursion_high: float | None = None
    excursion_low: float | None = None
    inside_close_count: int = 0
    outside_displace_count: int = 0
    attempts_vah: int = 0
    attempts_val: int = 0
    poc_history: tuple[float, ...] = ()
    prev_dev_profile: Profile | None = None
    last_bar_utc: datetime | None = None

    def __post_init__(self) -> None:
        if self.last_bar_utc is not None:
            _require_utc(self.last_bar_utc, "last_bar_utc")
        for field, value in (
            ("inside_close_count", self.inside_close_count),
            ("outside_displace_count", self.outside_displace_count),
            ("attempts_vah", self.attempts_vah),
            ("attempts_val", self.attempts_val),
        ):
            _require_non_negative(value, field)

    @classmethod
    def initial(cls) -> BrainState:
        """Return a fresh, unfrozen initial state with zero history."""
        return cls()


@dataclass(frozen=True, slots=True)
class AuctionState:
    """Derived auction market state produced by ``auction.update_state``."""

    pair: str
    mode: Mode
    bar_close_utc: datetime
    decision_bars: tuple[Bar, ...]
    accept_bars: tuple[Bar, ...]
    trigger_bar: Bar
    spread: float
    tick_size: float
    pip_size: float
    atr: float
    bin_size: float
    vol_profile: Profile
    tpo_profile: Profile
    ref_profile: Profile
    is_frozen: bool
    excursion_high: float | None
    excursion_low: float | None
    poc_migration: float
    median_bar_range: float
    mean_bar_volume: float
    is_mature: bool
    both_edges_hit: bool

    def __post_init__(self) -> None:
        _require_utc(self.bar_close_utc, "bar_close_utc")


@dataclass(frozen=True, slots=True)
class Candidate:
    """Unscored trade candidate generated by ``setups.find``."""

    pair: str
    mode: Mode
    setup: SetupKind
    side: Side
    edge: EdgeKind
    order_type: OrderType
    bar_close_utc: datetime
    entry: float
    stop: float
    t1: float
    t2: float
    r_distance: float
    excursion_atr: float
    limit_ttl_bars: int | None = None

    def __post_init__(self) -> None:
        _require_utc(self.bar_close_utc, "bar_close_utc")
        _require_positive(self.r_distance, "r_distance")


@dataclass(frozen=True, slots=True)
class ScoreResult:
    """Confluence score breakdown in [0.0, 100.0] produced by ``scoring.score``."""

    total: float
    factors: tuple[tuple[str, float], ...]
    weighted_points: tuple[tuple[str, float], ...]
    raw_metrics: tuple[tuple[str, float], ...]

    def __post_init__(self) -> None:
        if not (0.0 <= self.total <= 100.0):
            raise ValueError(f"total must be in [0.0, 100.0], got {self.total!r}")


@dataclass(frozen=True, slots=True)
class OrderPlan:
    """Qualified trade plan emitted when a candidate clears the score threshold."""

    pair: str
    mode: Mode
    setup: SetupKind
    side: Side
    edge: EdgeKind
    order_type: OrderType
    bar_close_utc: datetime
    entry: float
    stop: float
    t1: float
    t2: float
    r_distance: float
    score: ScoreResult
    limit_ttl_bars: int | None = None

    def __post_init__(self) -> None:
        _require_utc(self.bar_close_utc, "bar_close_utc")
        _require_positive(self.r_distance, "r_distance")


@dataclass(frozen=True, slots=True)
class Reject:
    """Structured rejection reason returned by ``brain.evaluate`` or ``risk.approve``."""

    pair: str
    mode: Mode
    bar_close_utc: datetime | None
    reason: str
    candidate: Candidate | None = None
    score: ScoreResult | None = None

    def __post_init__(self) -> None:
        if self.bar_close_utc is not None:
            _require_utc(self.bar_close_utc, "bar_close_utc")
        if not self.reason.strip():
            raise ValueError("reason must be non-empty")


Decision = OrderPlan | Reject


@dataclass(frozen=True, slots=True)
class SymbolSpec:
    """Broker symbol precision and lot-sizing specification."""

    pair: str
    tick_size: float
    tick_value: float
    pip_size: float
    volume_min: float
    volume_step: float
    volume_max: float

    def __post_init__(self) -> None:
        for field, value in (
            ("tick_size", self.tick_size),
            ("tick_value", self.tick_value),
            ("pip_size", self.pip_size),
            ("volume_min", self.volume_min),
            ("volume_step", self.volume_step),
            ("volume_max", self.volume_max),
        ):
            _require_positive(value, field)
        if self.volume_max < self.volume_min:
            raise ValueError("volume_max must be >= volume_min")


@dataclass(frozen=True, slots=True)
class AccountState:
    """Current account equity and UTC daily PnL snapshot for risk checks."""

    equity: float
    utc_day_start_equity: float
    realized_pnl_utc_today: float
    floating_pnl: float

    def __post_init__(self) -> None:
        _require_non_negative(self.equity, "equity")
        _require_positive(self.utc_day_start_equity, "utc_day_start_equity")


@dataclass(frozen=True, slots=True)
class OpenTrade:
    """Active two-leg position metadata tracked for lifecycle and exposure checks."""

    idea_id: str
    pair: str
    mode: Mode
    side: Side
    opened_bar_utc: datetime
    bars_held: int
    risk_pct: float

    def __post_init__(self) -> None:
        _require_utc(self.opened_bar_utc, "opened_bar_utc")
        _require_non_negative(self.bars_held, "bars_held")
        _require_non_negative(self.risk_pct, "risk_pct")


@dataclass(frozen=True, slots=True)
class PendingOrder:
    """Unfilled resting acceptance limit order tracked for TTL/invalidation checks."""

    idea_id: str
    pair: str
    mode: Mode
    side: Side
    placed_bar_utc: datetime
    bars_elapsed: int
    ttl_bars: int
    entry: float
    t1: float
    risk_pct: float

    def __post_init__(self) -> None:
        _require_utc(self.placed_bar_utc, "placed_bar_utc")
        _require_non_negative(self.bars_elapsed, "bars_elapsed")
        _require_positive(self.ttl_bars, "ttl_bars")
        _require_non_negative(self.risk_pct, "risk_pct")


@dataclass(frozen=True, slots=True)
class LifecycleAction:
    """Exit or cancellation instruction emitted by ``lifecycle.check_exits``."""

    idea_id: str
    action: LifecycleActionKind
    reason: str


@dataclass(frozen=True, slots=True)
class SizedOrderPlan:
    """Risk-approved order plan with computed 50/50 per-leg lot sizes."""

    plan: OrderPlan
    total_risk_pct: float
    risk_money: float
    lot_t1: float
    lot_t2: float

    def __post_init__(self) -> None:
        for field, value in (
            ("total_risk_pct", self.total_risk_pct),
            ("risk_money", self.risk_money),
            ("lot_t1", self.lot_t1),
            ("lot_t2", self.lot_t2),
        ):
            _require_positive(value, field)


__all__ = [
    "AccountState",
    "AuctionState",
    "Bar",
    "BrainState",
    "Candidate",
    "Decision",
    "EdgeKind",
    "LifecycleAction",
    "LifecycleActionKind",
    "Mode",
    "OpenTrade",
    "OrderPlan",
    "OrderType",
    "PendingOrder",
    "Profile",
    "Reject",
    "ScoreResult",
    "SetupKind",
    "Side",
    "SizedOrderPlan",
    "Snapshot",
    "SymbolSpec",
]
