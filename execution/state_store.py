"""Crash-safe atomic state persistence, broker reconciliation, and core adapters."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from core.types import (
    BrainState,
    EdgeKind,
    Mode,
    OpenTrade,
    OrderType,
    PendingOrder,
    Profile,
    SetupKind,
    Side,
)
from execution.mt5_worker import (
    DEFAULT_MT5_MAGIC_BASE,
    BrokerPendingOrder,
    BrokerPosition,
    magic_for_mode,
    parse_leg_comment,
)
from execution.oanda_download import validate_pair

LOGGER = logging.getLogger(__name__)

SCHEMA_VERSION: int = 1
DEFAULT_REPLACE_ATTEMPTS: int = 5
DEFAULT_REPLACE_BACKOFF_SEC: float = 0.05
DEFAULT_SCALP_TTL_BARS: int = 12
DEFAULT_SWING_TTL_BARS: int = 16
DEFAULT_SCALP_RISK_PCT: float = 0.25
DEFAULT_SWING_RISK_PCT: float = 0.50

_ZERO_OFFSET = timedelta(0)
_UTC_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_BRIEF_MANAGED_MAGICS: frozenset[int] = frozenset({7300, 7301, 7302})

IdeaStatus = Literal["PENDING_LIMIT", "OPEN", "PARTIAL_FILL"]


def _require_utc(dt: Any, field_name: str) -> datetime:
    if (
        not isinstance(dt, datetime)
        or dt.tzinfo is None
        or dt.utcoffset() != _ZERO_OFFSET
    ):
        raise ValueError(f"{field_name} must be a timezone-aware UTC datetime, got {dt!r}")
    return dt.astimezone(UTC)


def _format_utc_iso(dt: datetime) -> str:
    return _require_utc(dt, "timestamp").isoformat()


def _parse_utc_iso(raw: Any, field_name: str) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{field_name} must be a non-empty ISO UTC timestamp string")
    parsed = datetime.fromisoformat(raw.strip())
    if parsed.tzinfo is None or parsed.utcoffset() != _ZERO_OFFSET:
        raise ValueError(f"{field_name} must have UTC offset +00:00, got {raw!r}")
    return parsed.astimezone(UTC)


def _require_non_bool_int(
    value: Any,
    field_name: str,
    *,
    minimum: int = 0,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(
            f"{field_name} must be an integer >= {minimum}, got {value!r}"
        )
    return value


def _require_finite(
    value: Any,
    field_name: str,
    *,
    minimum: float | None = None,
    strictly_positive: bool = False,
) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        raise ValueError(f"{field_name} must be a finite number, got {value!r}")
    num = float(value)
    if strictly_positive and num <= 0.0:
        raise ValueError(f"{field_name} must be > 0, got {value!r}")
    if minimum is not None and num < minimum:
        raise ValueError(f"{field_name} must be >= {minimum}, got {value!r}")
    return num


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string, got {value!r}")
    return value


def _require_literal(
    value: Any,
    allowed: tuple[str, ...],
    field_name: str,
) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"{field_name} must be one of {allowed}, got {value!r}")
    return value


def _validate_utc_day(
    value: Any,
    field_name: str,
    *,
    allow_empty: bool = True,
) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string, got {value!r}")
    if value == "":
        if allow_empty:
            return ""
        raise ValueError(f"{field_name} must not be empty")
    if not _UTC_DAY_RE.fullmatch(value):
        raise ValueError(f"{field_name} must match YYYY-MM-DD, got {value!r}")
    date.fromisoformat(value)
    return value


def state_key(pair: str, mode: Mode) -> str:
    """Return canonical state map key ``'<pair>:<mode>'``."""
    clean_pair = validate_pair(pair)
    _require_literal(mode, ("scalp", "swing"), "mode")
    return f"{clean_pair}:{mode}"


def _canonicalize_for_hash(obj: Any) -> Any:
    if isinstance(obj, Mapping):
        return {
            str(k): _canonicalize_for_hash(v)
            for k, v in sorted(obj.items(), key=lambda item: str(item[0]))
        }
    if isinstance(obj, (list, tuple)):
        return [_canonicalize_for_hash(item) for item in obj]
    if isinstance(obj, float) and not math.isfinite(obj):
        raise ValueError(f"Non-finite float in config cannot be hashed: {obj!r}")
    return obj


def compute_config_hash(config: Mapping[str, Any]) -> str:
    """Return canonical SHA-256 hex digest of a strategy configuration mapping."""
    if not isinstance(config, Mapping):
        raise TypeError(f"config must be a mapping, got {type(config).__name__}")
    canonical = _canonicalize_for_hash(config)
    encoded = json.dumps(
        canonical,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(slots=True)
class TrackedIdea:
    """Persisted lifecycle and broker-ticket record for a single ADAM V7 trade idea."""

    idea_id: str
    pair: str
    mode: Mode
    setup: SetupKind
    side: Side
    edge: EdgeKind
    order_type: OrderType
    entry: float
    stop: float
    t1: float
    t2: float
    lot_t1: float
    lot_t2: float
    opened_bar_close_utc: datetime
    bars_held: int
    bars_elapsed: int
    limit_ttl_bars: int | None
    t1_ticket: int | None
    t2_ticket: int | None
    status: IdeaStatus
    risk_pct: float = 0.0
    t2_breakeven_applied: bool = False

    def __post_init__(self) -> None:
        self.idea_id = _require_non_empty_str(self.idea_id, "idea_id")
        self.pair = validate_pair(self.pair)
        _require_literal(self.mode, ("scalp", "swing"), "mode")
        _require_literal(self.setup, ("rejection", "acceptance"), "setup")
        _require_literal(self.side, ("long", "short"), "side")
        _require_literal(self.edge, ("vah", "val"), "edge")
        _require_literal(self.order_type, ("market", "limit"), "order_type")
        self.entry = _require_finite(self.entry, "entry", strictly_positive=True)
        self.stop = _require_finite(self.stop, "stop", minimum=0.0)
        self.t1 = _require_finite(self.t1, "t1", minimum=0.0)
        self.t2 = _require_finite(self.t2, "t2", minimum=0.0)
        self.lot_t1 = _require_finite(self.lot_t1, "lot_t1", minimum=0.0)
        self.lot_t2 = _require_finite(self.lot_t2, "lot_t2", minimum=0.0)
        self.opened_bar_close_utc = _require_utc(
            self.opened_bar_close_utc, "opened_bar_close_utc"
        )
        self.bars_held = _require_non_bool_int(self.bars_held, "bars_held", minimum=0)
        self.bars_elapsed = _require_non_bool_int(
            self.bars_elapsed, "bars_elapsed", minimum=0
        )
        if self.limit_ttl_bars is not None:
            self.limit_ttl_bars = _require_non_bool_int(
                self.limit_ttl_bars, "limit_ttl_bars", minimum=1
            )
        if self.t1_ticket is not None:
            self.t1_ticket = _require_non_bool_int(
                self.t1_ticket, "t1_ticket", minimum=1
            )
        if self.t2_ticket is not None:
            self.t2_ticket = _require_non_bool_int(
                self.t2_ticket, "t2_ticket", minimum=1
            )
        _require_literal(
            self.status, ("PENDING_LIMIT", "OPEN", "PARTIAL_FILL"), "status"
        )
        self.risk_pct = _require_finite(self.risk_pct, "risk_pct", minimum=0.0)
        if not isinstance(self.t2_breakeven_applied, bool):
            raise ValueError(
                f"t2_breakeven_applied must be a bool, got {self.t2_breakeven_applied!r}"
            )


@dataclass(slots=True)
class RuntimeState:
    """Complete crash-recoverable runtime state for ADAM V7."""

    schema_version: int = SCHEMA_VERSION
    config_hash: str = ""
    utc_day: str = ""
    utc_day_start_equity: float = 0.0
    last_evaluated_bar_close_utc: dict[str, str] = field(default_factory=dict)
    brain_states: dict[str, BrainState] = field(default_factory=dict)
    tracked_ideas: dict[str, TrackedIdea] = field(default_factory=dict)

    def __post_init__(self) -> None:
        version = _require_non_bool_int(
            self.schema_version, "schema_version", minimum=1
        )
        if version != SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported schema_version={version}; expected {SCHEMA_VERSION}"
            )
        if not isinstance(self.config_hash, str):
            raise ValueError(
                f"config_hash must be a str, got {self.config_hash!r}"
            )
        self.utc_day = _validate_utc_day(self.utc_day, "utc_day", allow_empty=True)
        self.utc_day_start_equity = _require_finite(
            self.utc_day_start_equity, "utc_day_start_equity", minimum=0.0
        )

        if not isinstance(self.last_evaluated_bar_close_utc, dict):
            raise ValueError("last_evaluated_bar_close_utc must be a dict")
        validated_marks: dict[str, str] = {}
        for k, v in self.last_evaluated_bar_close_utc.items():
            key_str = _require_non_empty_str(k, "last_evaluated_bar_close_utc key")
            _parse_utc_iso(v, f"last_evaluated_bar_close_utc[{key_str!r}]")
            validated_marks[key_str] = v
        self.last_evaluated_bar_close_utc = validated_marks

        if not isinstance(self.brain_states, dict):
            raise ValueError("brain_states must be a dict")
        for k, bs in self.brain_states.items():
            key_str = _require_non_empty_str(k, "brain_states key")
            if not isinstance(bs, BrainState):
                raise ValueError(
                    f"brain_states[{key_str!r}] must be BrainState, got {type(bs).__name__}"
                )
            if bs.is_frozen and bs.ref_profile is None:
                raise ValueError(
                    f"brain_states[{key_str!r}] is frozen but ref_profile is None"
                )

        if not isinstance(self.tracked_ideas, dict):
            raise ValueError("tracked_ideas must be a dict")
        for k, idea in self.tracked_ideas.items():
            key_str = _require_non_empty_str(k, "tracked_ideas key")
            if not isinstance(idea, TrackedIdea):
                raise ValueError(
                    f"tracked_ideas[{key_str!r}] must be TrackedIdea, got {type(idea).__name__}"
                )
            if idea.idea_id != key_str:
                raise ValueError(
                    f"tracked_ideas key {key_str!r} does not match idea_id {idea.idea_id!r}"
                )


@dataclass(frozen=True, slots=True)
class ReconciliationWarning:
    """Non-fatal diagnostic warning emitted during broker reconciliation."""

    code: str
    message: str
    idea_id: str | None = None
    ticket: int | None = None
    pair: str | None = None
    mode: Mode | None = None


@dataclass(frozen=True, slots=True)
class ReconciliationEvent:
    """Deterministic reconciliation transition record for audit and logging."""

    idea_id: str
    event: str
    pair: str
    mode: Mode
    detail: str = ""


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    """Structured reconciliation summary counts, events, and warnings."""

    limits_filled: int = 0
    limits_gone_external: int = 0
    t1_closed_offline: int = 0
    closed_external: int = 0
    adopted_orphans: int = 0
    unchanged_open: int = 0
    unchanged_pending: int = 0
    partial_leg_warnings: int = 0
    unrecognized_comments: int = 0
    events: tuple[ReconciliationEvent, ...] = ()
    warnings: tuple[ReconciliationWarning, ...] = ()


def _serialize_profile(profile: Profile | None) -> dict[str, Any] | None:
    if profile is None:
        return None
    return {
        "poc": profile.poc,
        "vah": profile.vah,
        "val": profile.val,
        "bin_size": profile.bin_size,
        "total_volume": profile.total_volume,
        "bins": [[price, vol] for price, vol in profile.bins],
    }


def _deserialize_profile(raw: Any, field_name: str) -> Profile | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError(f"{field_name} must be an object or null")
    required = ("poc", "vah", "val", "bin_size", "total_volume", "bins")
    for key in required:
        if key not in raw:
            raise ValueError(f"{field_name} missing required key {key!r}")

    raw_bins = raw["bins"]
    if not isinstance(raw_bins, list):
        raise ValueError(f"{field_name}.bins must be a list")
    bins: list[tuple[float, float]] = []
    for idx, entry in enumerate(raw_bins):
        if not isinstance(entry, (list, tuple)) or len(entry) != 2:
            raise ValueError(f"{field_name}.bins[{idx}] must be a 2-element pair")
        price = _require_finite(entry[0], f"{field_name}.bins[{idx}][0]")
        vol = _require_finite(entry[1], f"{field_name}.bins[{idx}][1]", minimum=0.0)
        bins.append((price, vol))

    return Profile(
        poc=_require_finite(raw["poc"], f"{field_name}.poc"),
        vah=_require_finite(raw["vah"], f"{field_name}.vah"),
        val=_require_finite(raw["val"], f"{field_name}.val"),
        bin_size=_require_finite(
            raw["bin_size"], f"{field_name}.bin_size", strictly_positive=True
        ),
        total_volume=_require_finite(
            raw["total_volume"], f"{field_name}.total_volume", minimum=0.0
        ),
        bins=tuple(bins),
    )


def _serialize_brain_state(brain_state: BrainState) -> dict[str, Any]:
    return {
        "ref_profile": _serialize_profile(brain_state.ref_profile),
        "is_frozen": brain_state.is_frozen,
        "excursion_high": brain_state.excursion_high,
        "excursion_low": brain_state.excursion_low,
        "inside_close_count": brain_state.inside_close_count,
        "outside_displace_count": brain_state.outside_displace_count,
        "attempts_vah": brain_state.attempts_vah,
        "attempts_val": brain_state.attempts_val,
        "poc_history": list(brain_state.poc_history),
        "prev_dev_profile": _serialize_profile(brain_state.prev_dev_profile),
        "last_bar_utc": (
            None
            if brain_state.last_bar_utc is None
            else _format_utc_iso(brain_state.last_bar_utc)
        ),
    }


def _deserialize_brain_state(raw: Any, field_name: str) -> BrainState:
    if not isinstance(raw, Mapping):
        raise ValueError(f"{field_name} must be an object")
    required = (
        "ref_profile",
        "is_frozen",
        "excursion_high",
        "excursion_low",
        "inside_close_count",
        "outside_displace_count",
        "attempts_vah",
        "attempts_val",
        "poc_history",
        "prev_dev_profile",
        "last_bar_utc",
    )
    for key in required:
        if key not in raw:
            raise ValueError(f"{field_name} missing required key {key!r}")

    if not isinstance(raw["is_frozen"], bool):
        raise ValueError(f"{field_name}.is_frozen must be a bool")

    ex_high = (
        None
        if raw["excursion_high"] is None
        else _require_finite(raw["excursion_high"], f"{field_name}.excursion_high")
    )
    ex_low = (
        None
        if raw["excursion_low"] is None
        else _require_finite(raw["excursion_low"], f"{field_name}.excursion_low")
    )

    raw_poc_hist = raw["poc_history"]
    if not isinstance(raw_poc_hist, list):
        raise ValueError(f"{field_name}.poc_history must be a list")
    poc_history = tuple(
        _require_finite(val, f"{field_name}.poc_history[{idx}]")
        for idx, val in enumerate(raw_poc_hist)
    )

    last_bar = (
        None
        if raw["last_bar_utc"] is None
        else _parse_utc_iso(raw["last_bar_utc"], f"{field_name}.last_bar_utc")
    )

    ref_profile = _deserialize_profile(raw["ref_profile"], f"{field_name}.ref_profile")
    prev_dev_profile = _deserialize_profile(
        raw["prev_dev_profile"], f"{field_name}.prev_dev_profile"
    )
    if raw["is_frozen"] and ref_profile is None:
        raise ValueError(f"{field_name} is frozen without ref_profile")

    return BrainState(
        ref_profile=ref_profile,
        is_frozen=raw["is_frozen"],
        excursion_high=ex_high,
        excursion_low=ex_low,
        inside_close_count=_require_non_bool_int(
            raw["inside_close_count"], f"{field_name}.inside_close_count", minimum=0
        ),
        outside_displace_count=_require_non_bool_int(
            raw["outside_displace_count"],
            f"{field_name}.outside_displace_count",
            minimum=0,
        ),
        attempts_vah=_require_non_bool_int(
            raw["attempts_vah"], f"{field_name}.attempts_vah", minimum=0
        ),
        attempts_val=_require_non_bool_int(
            raw["attempts_val"], f"{field_name}.attempts_val", minimum=0
        ),
        poc_history=poc_history,
        prev_dev_profile=prev_dev_profile,
        last_bar_utc=last_bar,
    )


def _serialize_tracked_idea(idea: TrackedIdea) -> dict[str, Any]:
    return {
        "idea_id": idea.idea_id,
        "pair": idea.pair,
        "mode": idea.mode,
        "setup": idea.setup,
        "side": idea.side,
        "edge": idea.edge,
        "order_type": idea.order_type,
        "entry": idea.entry,
        "stop": idea.stop,
        "t1": idea.t1,
        "t2": idea.t2,
        "lot_t1": idea.lot_t1,
        "lot_t2": idea.lot_t2,
        "opened_bar_close_utc": _format_utc_iso(idea.opened_bar_close_utc),
        "bars_held": idea.bars_held,
        "bars_elapsed": idea.bars_elapsed,
        "limit_ttl_bars": idea.limit_ttl_bars,
        "t1_ticket": idea.t1_ticket,
        "t2_ticket": idea.t2_ticket,
        "status": idea.status,
        "risk_pct": idea.risk_pct,
        "t2_breakeven_applied": idea.t2_breakeven_applied,
    }


def _deserialize_tracked_idea(raw: Any, expected_id: str) -> TrackedIdea:
    if not isinstance(raw, Mapping):
        raise ValueError(f"tracked_ideas[{expected_id!r}] must be an object")
    required = (
        "idea_id",
        "pair",
        "mode",
        "setup",
        "side",
        "edge",
        "order_type",
        "entry",
        "stop",
        "t1",
        "t2",
        "lot_t1",
        "lot_t2",
        "opened_bar_close_utc",
        "bars_held",
        "bars_elapsed",
        "limit_ttl_bars",
        "t1_ticket",
        "t2_ticket",
        "status",
    )
    for key in required:
        if key not in raw:
            raise ValueError(f"tracked_ideas[{expected_id!r}] missing key {key!r}")

    idea_id = _require_non_empty_str(raw["idea_id"], "idea_id")
    if idea_id != expected_id:
        raise ValueError(
            f"tracked_ideas key {expected_id!r} mismatches idea_id {idea_id!r}"
        )

    return TrackedIdea(
        idea_id=idea_id,
        pair=raw["pair"],
        mode=raw["mode"],
        setup=raw["setup"],
        side=raw["side"],
        edge=raw["edge"],
        order_type=raw["order_type"],
        entry=raw["entry"],
        stop=raw["stop"],
        t1=raw["t1"],
        t2=raw["t2"],
        lot_t1=raw["lot_t1"],
        lot_t2=raw["lot_t2"],
        opened_bar_close_utc=_parse_utc_iso(
            raw["opened_bar_close_utc"], f"tracked_ideas[{expected_id!r}].opened_bar_close_utc"
        ),
        bars_held=raw["bars_held"],
        bars_elapsed=raw["bars_elapsed"],
        limit_ttl_bars=raw["limit_ttl_bars"],
        t1_ticket=raw["t1_ticket"],
        t2_ticket=raw["t2_ticket"],
        status=raw["status"],
        risk_pct=raw.get("risk_pct", 0.0),
        t2_breakeven_applied=raw.get("t2_breakeven_applied", False),
    )


def serialize_runtime_state(state: RuntimeState) -> dict[str, Any]:
    """Serialize ``RuntimeState`` into a JSON-compatible dictionary."""
    if not isinstance(state, RuntimeState):
        raise TypeError(f"Expected RuntimeState, got {type(state).__name__}")
    return {
        "schema_version": state.schema_version,
        "config_hash": state.config_hash,
        "utc_day": state.utc_day,
        "utc_day_start_equity": state.utc_day_start_equity,
        "last_evaluated_bar_close_utc": dict(state.last_evaluated_bar_close_utc),
        "brain_states": {
            key: _serialize_brain_state(bs) for key, bs in state.brain_states.items()
        },
        "tracked_ideas": {
            key: _serialize_tracked_idea(idea)
            for key, idea in state.tracked_ideas.items()
        },
    }


def deserialize_runtime_state(raw: Any) -> RuntimeState:
    """Validate and restore ``RuntimeState`` from a parsed JSON object."""
    if not isinstance(raw, Mapping):
        raise ValueError("RuntimeState JSON root must be an object")

    required_top = (
        "schema_version",
        "config_hash",
        "utc_day",
        "utc_day_start_equity",
        "last_evaluated_bar_close_utc",
        "brain_states",
        "tracked_ideas",
    )
    for key in required_top:
        if key not in raw:
            raise ValueError(f"RuntimeState missing required key {key!r}")

    raw_marks = raw["last_evaluated_bar_close_utc"]
    if not isinstance(raw_marks, Mapping):
        raise ValueError("last_evaluated_bar_close_utc must be an object")
    marks: dict[str, str] = {}
    for k, v in raw_marks.items():
        key_str = _require_non_empty_str(k, "last_evaluated_bar_close_utc key")
        _parse_utc_iso(v, f"last_evaluated_bar_close_utc[{key_str!r}]")
        marks[key_str] = str(v)

    raw_brains = raw["brain_states"]
    if not isinstance(raw_brains, Mapping):
        raise ValueError("brain_states must be an object")
    brain_states = {
        _require_non_empty_str(k, "brain_states key"): _deserialize_brain_state(
            v, f"brain_states[{k!r}]"
        )
        for k, v in raw_brains.items()
    }

    raw_ideas = raw["tracked_ideas"]
    if not isinstance(raw_ideas, Mapping):
        raise ValueError("tracked_ideas must be an object")
    tracked_ideas: dict[str, TrackedIdea] = {}
    for k, v in raw_ideas.items():
        key_str = _require_non_empty_str(k, "tracked_ideas key")
        tracked_ideas[key_str] = _deserialize_tracked_idea(v, key_str)

    return RuntimeState(
        schema_version=raw["schema_version"],
        config_hash=raw["config_hash"],
        utc_day=raw["utc_day"],
        utc_day_start_equity=raw["utc_day_start_equity"],
        last_evaluated_bar_close_utc=marks,
        brain_states=brain_states,
        tracked_ideas=tracked_ideas,
    )


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Invalid non-standard JSON constant: {token!r}")


class StateStore:
    """Atomic JSON state persistence with Windows replace retries and corrupt quarantine."""

    def __init__(
        self,
        path: Path | str,
        *,
        max_replace_attempts: int = DEFAULT_REPLACE_ATTEMPTS,
        replace_backoff_sec: float = DEFAULT_REPLACE_BACKOFF_SEC,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.time,
    ) -> None:
        self._path = Path(path)
        self._max_replace_attempts = _require_non_bool_int(
            max_replace_attempts, "max_replace_attempts", minimum=1
        )
        self._replace_backoff_sec = _require_finite(
            replace_backoff_sec, "replace_backoff_sec", minimum=0.0
        )
        self._sleep_fn = sleep_fn
        self._clock_fn = clock_fn

    @property
    def path(self) -> Path:
        """Return target JSON file path."""
        return self._path

    def _replace_with_retry(self, src: Path, dst: Path) -> None:
        for attempt in range(self._max_replace_attempts):
            try:
                os.replace(src, dst)
                return
            except PermissionError:
                if attempt + 1 >= self._max_replace_attempts:
                    raise
                self._sleep_fn(self._replace_backoff_sec * (attempt + 1))

    def _quarantine_corrupt(self, reason: Exception) -> Path:
        epoch = int(self._clock_fn())
        candidate = self._path.with_name(f"{self._path.name}.corrupt.{epoch}")
        suffix = 1
        while candidate.exists():
            candidate = self._path.with_name(
                f"{self._path.name}.corrupt.{epoch}.{suffix}"
            )
            suffix += 1
        self._replace_with_retry(self._path, candidate)
        LOGGER.warning(
            "Quarantined corrupt state file %s -> %s (%s: %s)",
            self._path,
            candidate,
            type(reason).__name__,
            reason,
        )
        return candidate

    def save(self, state: RuntimeState) -> None:
        """Persist ``state`` atomically via ``<path>.tmp`` + ``fsync`` + ``os.replace``."""
        payload = json.dumps(
            serialize_runtime_state(state),
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._path.with_name(f"{self._path.name}.tmp")
        try:
            with open(tmp_path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            self._replace_with_retry(tmp_path, self._path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    def load(self, *, expected_config_hash: str | None = None) -> RuntimeState:
        """Load and validate state; quarantine corrupt files and return clean fresh state."""
        fresh_hash = "" if expected_config_hash is None else expected_config_hash
        if not self._path.exists():
            return RuntimeState(config_hash=fresh_hash)

        try:
            raw_text = self._path.read_text(encoding="utf-8")
            parsed = json.loads(raw_text, parse_constant=_reject_json_constant)
            loaded = deserialize_runtime_state(parsed)
        except (
            OSError,
            UnicodeError,
            json.JSONDecodeError,
            ValueError,
            TypeError,
            KeyError,
        ) as exc:
            self._quarantine_corrupt(exc)
            return RuntimeState(config_hash=fresh_hash)

        if (
            expected_config_hash is not None
            and loaded.config_hash != expected_config_hash
        ):
            LOGGER.warning(
                "Strategy config hash changed on boot: persisted=%s expected=%s",
                loaded.config_hash,
                expected_config_hash,
            )

        return loaded


def roll_utc_day_if_needed(
    state: RuntimeState,
    current_equity: float,
    now_utc: datetime,
) -> RuntimeState:
    """Anchor ``utc_day_start_equity`` at UTC midnight; preserve intraday anchor on restarts."""
    clean_now = _require_utc(now_utc, "now_utc")
    clean_equity = _require_finite(current_equity, "current_equity", minimum=0.0)
    target_day = clean_now.strftime("%Y-%m-%d")
    if target_day != state.utc_day:
        state.utc_day = target_day
        state.utc_day_start_equity = clean_equity
    return state


def _allowed_magics(
    magic_base: int,
    managed_magics: Collection[int] | None,
) -> frozenset[int]:
    if managed_magics is not None:
        return frozenset(int(m) for m in managed_magics)
    base_set = {
        magic_base,
        magic_for_mode("swing", magic_base),
        magic_for_mode("scalp", magic_base),
    }
    if magic_base == DEFAULT_MT5_MAGIC_BASE:
        base_set.update(_BRIEF_MANAGED_MAGICS)
    return frozenset(base_set)


def _infer_pair_from_symbol(symbol: str) -> str:
    letters = "".join(ch for ch in symbol.upper() if ch.isalpha())
    if len(letters) >= 6:
        return f"{letters[:3]}_{letters[3:6]}"
    raise ValueError(f"Cannot infer canonical pair from broker symbol {symbol!r}")


def _infer_mode_from_broker_legs(
    idea_id: str,
    legs: Sequence[BrokerPosition | BrokerPendingOrder],
    magic_base: int,
    default_mode: Mode,
) -> Mode:
    for item in legs:
        if item.mode in ("scalp", "swing"):
            return item.mode
    for item in legs:
        if item.magic == magic_for_mode("swing", magic_base) or item.magic == 7301:
            return "swing"
        if item.magic == magic_for_mode("scalp", magic_base) or item.magic == 7302:
            return "scalp"
    if "_sw_" in idea_id:
        return "swing"
    if "_sc_" in idea_id:
        return "scalp"
    return default_mode


def _resolve_ttl_for_mode(
    mode: Mode,
    config: Mapping[str, Any] | None,
) -> int:
    if config is not None:
        mode_cfg = config.get(mode)
        if isinstance(mode_cfg, Mapping) and "accept_limit_ttl_bars" in mode_cfg:
            return _require_non_bool_int(
                mode_cfg["accept_limit_ttl_bars"],
                f"{mode}.accept_limit_ttl_bars",
                minimum=1,
            )
    return DEFAULT_SCALP_TTL_BARS if mode == "scalp" else DEFAULT_SWING_TTL_BARS


def _resolve_orphan_risk_pct(
    mode: Mode,
    leg_count: int,
    config: Mapping[str, Any] | None,
) -> float:
    base_pct = DEFAULT_SCALP_RISK_PCT if mode == "scalp" else DEFAULT_SWING_RISK_PCT
    if config is not None:
        risk_cfg = config.get("risk")
        key = "scalp_pct" if mode == "scalp" else "swing_pct"
        if isinstance(risk_cfg, Mapping) and key in risk_cfg:
            base_pct = _require_finite(
                risk_cfg[key], f"risk.{key}", strictly_positive=True
            )
    return base_pct * 0.5 if leg_count == 1 else base_pct


def _scale_remaining_risk(
    prev_risk_pct: float,
    kept_lot: float,
    lot_t1: float,
    lot_t2: float,
) -> float:
    total_lot = lot_t1 + lot_t2
    if prev_risk_pct <= 0.0 or total_lot <= 0.0:
        return prev_risk_pct
    return round(prev_risk_pct * (kept_lot / total_lot), 10)


def _normalize_broker_time(raw_dt: datetime | None, fallback: datetime) -> datetime:
    if raw_dt is None:
        return fallback
    if raw_dt.tzinfo is None:
        return raw_dt.replace(tzinfo=UTC)
    return raw_dt.astimezone(UTC)


def _group_managed_legs(
    items: Sequence[BrokerPosition | BrokerPendingOrder],
    allowed_magics: frozenset[int],
    ticket_lookup: Mapping[int, tuple[str, Literal["T1", "T2"]]],
    warnings: list[ReconciliationWarning],
) -> tuple[dict[str, dict[Literal["T1", "T2"], Any]], int]:
    grouped: dict[str, dict[Literal["T1", "T2"], Any]] = {}
    unrecognized_count = 0

    for item in items:
        if item.magic not in allowed_magics:
            continue

        parsed = parse_leg_comment(item.comment)
        if parsed is not None:
            idea_id, leg = parsed
        else:
            unrecognized_count += 1
            warnings.append(
                ReconciliationWarning(
                    code="UNRECOGNIZED_COMMENT",
                    message=(
                        f"ADAM-magic broker item ticket={item.ticket} has unrecognized "
                        f"comment {item.comment!r}"
                    ),
                    ticket=item.ticket,
                    pair=item.pair,
                    mode=item.mode,
                )
            )
            fallback = ticket_lookup.get(item.ticket)
            if fallback is None:
                continue
            idea_id, leg = fallback

        legs_for_idea = grouped.setdefault(idea_id, {})
        if leg in legs_for_idea:
            warnings.append(
                ReconciliationWarning(
                    code="DUPLICATE_BROKER_LEG",
                    message=(
                        f"Multiple live broker legs for idea_id={idea_id!r} leg={leg}; "
                        f"keeping ticket={legs_for_idea[leg].ticket}"
                    ),
                    idea_id=idea_id,
                    ticket=item.ticket,
                    pair=item.pair,
                    mode=item.mode,
                )
            )
            continue
        legs_for_idea[leg] = item

    return grouped, unrecognized_count


def _adopt_orphan_idea(
    idea_id: str,
    pos_legs: Mapping[Literal["T1", "T2"], BrokerPosition],
    ord_legs: Mapping[Literal["T1", "T2"], BrokerPendingOrder],
    *,
    now_utc: datetime,
    magic_base: int,
    default_mode: Mode,
    config: Mapping[str, Any] | None,
) -> tuple[TrackedIdea, list[ReconciliationWarning]]:
    has_open = bool(pos_legs)
    is_pending_only = not has_open
    leg_t1: BrokerPosition | BrokerPendingOrder | None = (
        pos_legs.get("T1") if has_open else ord_legs.get("T1")
    )
    leg_t2: BrokerPosition | BrokerPendingOrder | None = (
        pos_legs.get("T2") if has_open else ord_legs.get("T2")
    )

    all_legs: list[BrokerPosition | BrokerPendingOrder] = [
        *[pos_legs[k] for k in ("T1", "T2") if k in pos_legs],
        *[ord_legs[k] for k in ("T1", "T2") if k in ord_legs],
    ]
    primary = leg_t1 if leg_t1 is not None else leg_t2
    assert primary is not None

    pair = (
        validate_pair(primary.pair)
        if primary.pair is not None
        else _infer_pair_from_symbol(primary.symbol)
    )
    mode = _infer_mode_from_broker_legs(idea_id, all_legs, magic_base, default_mode)
    side: Side = primary.side
    order_type: OrderType = "limit" if is_pending_only else "market"
    setup: SetupKind = "acceptance" if is_pending_only else "rejection"
    edge: EdgeKind = (
        ("vah" if side == "long" else "val")
        if is_pending_only
        else ("val" if side == "long" else "vah")
    )

    entry = (
        primary.price if isinstance(primary, BrokerPendingOrder) else primary.open_price
    )
    stop = primary.sl
    if stop <= 0.0 and leg_t2 is not None and leg_t2.sl > 0.0:
        stop = leg_t2.sl

    if leg_t1 is not None and leg_t2 is not None:
        t1_price = leg_t1.tp
        t2_price = leg_t2.tp
        lot_t1 = leg_t1.volume
        lot_t2 = leg_t2.volume
        t1_ticket: int | None = leg_t1.ticket
        t2_ticket: int | None = leg_t2.ticket
        live_legs = 2
    elif leg_t1 is not None:
        t1_price = leg_t1.tp
        t2_price = leg_t1.tp
        lot_t1 = leg_t1.volume
        lot_t2 = 0.0
        t1_ticket = leg_t1.ticket
        t2_ticket = None
        live_legs = 1
    else:
        assert leg_t2 is not None
        t1_price = leg_t2.tp
        t2_price = leg_t2.tp
        lot_t1 = 0.0
        lot_t2 = leg_t2.volume
        t1_ticket = None
        t2_ticket = leg_t2.ticket
        live_legs = 1

    # Capture split-fill orphan pending ticket if both open position and pending order exist
    if has_open and ord_legs:
        if t1_ticket is None and "T1" in ord_legs:
            t1_ticket = ord_legs["T1"].ticket
            lot_t1 = ord_legs["T1"].volume
            t1_price = ord_legs["T1"].tp
        if t2_ticket is None and "T2" in ord_legs:
            t2_ticket = ord_legs["T2"].ticket
            lot_t2 = ord_legs["T2"].volume
            t2_price = ord_legs["T2"].tp

    opened_at = _normalize_broker_time(primary.time_utc, now_utc)
    ttl_bars = _resolve_ttl_for_mode(mode, config) if is_pending_only else None
    risk_pct = _resolve_orphan_risk_pct(mode, live_legs, config)

    adopted = TrackedIdea(
        idea_id=idea_id,
        pair=pair,
        mode=mode,
        setup=setup,
        side=side,
        edge=edge,
        order_type=order_type,
        entry=entry,
        stop=stop,
        t1=t1_price,
        t2=t2_price,
        lot_t1=lot_t1,
        lot_t2=lot_t2,
        opened_bar_close_utc=opened_at,
        bars_held=0,
        bars_elapsed=0,
        limit_ttl_bars=ttl_bars,
        t1_ticket=t1_ticket,
        t2_ticket=t2_ticket,
        status="PENDING_LIMIT" if is_pending_only else "OPEN",
        risk_pct=risk_pct,
    )

    orphan_warnings = [
        ReconciliationWarning(
            code="ADOPTED_ORPHAN",
            message=(
                f"Adopted orphan broker idea {idea_id!r} ({pair} {mode} {side}, "
                f"status={adopted.status}, t1_ticket={t1_ticket}, t2_ticket={t2_ticket})"
            ),
            idea_id=idea_id,
            pair=pair,
            mode=mode,
        )
    ]
    if live_legs == 1:
        orphan_warnings.append(
            ReconciliationWarning(
                code="SINGLE_LEG_ACTIVE",
                message=(
                    f"Adopted orphan {idea_id!r} has only one active broker leg "
                    f"(t1_ticket={t1_ticket}, t2_ticket={t2_ticket})"
                ),
                idea_id=idea_id,
                pair=pair,
                mode=mode,
            )
        )
    if stop <= 0.0:
        orphan_warnings.append(
            ReconciliationWarning(
                code="MISSING_STOP_LOSS",
                message=f"Adopted orphan {idea_id!r} has stop={stop} on broker",
                idea_id=idea_id,
                pair=pair,
                mode=mode,
            )
        )

    return adopted, orphan_warnings


@dataclass(slots=True)
class _ReconcileCounters:
    limits_filled: int = 0
    limits_gone_external: int = 0
    t1_closed_offline: int = 0
    closed_external: int = 0
    adopted_orphans: int = 0
    unchanged_open: int = 0
    unchanged_pending: int = 0
    partial_leg_warnings: int = 0
    unrecognized_comments: int = 0


def _reconcile_persisted_pending(
    idea: TrackedIdea,
    pos_legs: Mapping[Literal["T1", "T2"], BrokerPosition],
    ord_legs: Mapping[Literal["T1", "T2"], BrokerPendingOrder],
    counters: _ReconcileCounters,
    events: list[ReconciliationEvent],
    warnings: list[ReconciliationWarning],
) -> TrackedIdea | None:
    """Reconcile a persisted ``PENDING_LIMIT`` idea against live broker legs."""
    pos_t1, pos_t2 = pos_legs.get("T1"), pos_legs.get("T2")
    ord_t1, ord_t2 = ord_legs.get("T1"), ord_legs.get("T2")

    if pos_legs:
        new_t1 = (
            pos_t1.ticket
            if pos_t1 is not None
            else (ord_t1.ticket if ord_t1 is not None else None)
        )
        new_t2 = (
            pos_t2.ticket
            if pos_t2 is not None
            else (ord_t2.ticket if ord_t2 is not None else None)
        )
        counters.limits_filled += 1
        events.append(
            ReconciliationEvent(
                idea_id=idea.idea_id,
                event="LIMIT_FILLED_OFFLINE",
                pair=idea.pair,
                mode=idea.mode,
                detail=f"t1_ticket={new_t1}, t2_ticket={new_t2}",
            )
        )
        if ord_legs:
            counters.partial_leg_warnings += 1
            warnings.append(
                ReconciliationWarning(
                    code="SINGLE_LEG_ACTIVE",
                    message=(
                        f"Pending limit {idea.idea_id!r} partially filled while offline "
                        f"(t1_ticket={new_t1}, t2_ticket={new_t2})"
                    ),
                    idea_id=idea.idea_id,
                    pair=idea.pair,
                    mode=idea.mode,
                )
            )
        return replace(
            idea,
            status="OPEN",
            bars_held=0,
            t1_ticket=new_t1,
            t2_ticket=new_t2,
        )

    if ord_legs:
        new_t1 = ord_t1.ticket if ord_t1 is not None else None
        new_t2 = ord_t2.ticket if ord_t2 is not None else None
        counters.unchanged_pending += 1
        events.append(
            ReconciliationEvent(
                idea_id=idea.idea_id,
                event="STILL_PENDING",
                pair=idea.pair,
                mode=idea.mode,
            )
        )
        if (new_t1 is None) != (new_t2 is None):
            counters.partial_leg_warnings += 1
            warnings.append(
                ReconciliationWarning(
                    code="SINGLE_LEG_ACTIVE",
                    message=(
                        f"Pending limit {idea.idea_id!r} has only one broker order active "
                        f"(t1_ticket={new_t1}, t2_ticket={new_t2})"
                    ),
                    idea_id=idea.idea_id,
                    pair=idea.pair,
                    mode=idea.mode,
                )
            )
        return replace(idea, t1_ticket=new_t1, t2_ticket=new_t2)

    counters.limits_gone_external += 1
    events.append(
        ReconciliationEvent(
            idea_id=idea.idea_id,
            event="LIMIT_GONE_EXTERNAL",
            pair=idea.pair,
            mode=idea.mode,
        )
    )
    return None


def _reconcile_persisted_open(
    idea: TrackedIdea,
    pos_legs: Mapping[Literal["T1", "T2"], BrokerPosition],
    ord_legs: Mapping[Literal["T1", "T2"], BrokerPendingOrder],
    counters: _ReconcileCounters,
    events: list[ReconciliationEvent],
    warnings: list[ReconciliationWarning],
) -> TrackedIdea | None:
    """Reconcile a persisted ``OPEN`` or ``PARTIAL_FILL`` idea against broker legs."""
    pos_t1, pos_t2 = pos_legs.get("T1"), pos_legs.get("T2")
    ord_t1, ord_t2 = ord_legs.get("T1"), ord_legs.get("T2")

    if not pos_legs and not ord_legs:
        counters.closed_external += 1
        events.append(
            ReconciliationEvent(
                idea_id=idea.idea_id,
                event="CLOSED_EXTERNAL",
                pair=idea.pair,
                mode=idea.mode,
            )
        )
        return None

    if idea.status == "PARTIAL_FILL":
        if pos_t1 is not None and pos_t2 is not None:
            counters.unchanged_open += 1
            events.append(
                ReconciliationEvent(
                    idea_id=idea.idea_id,
                    event="STILL_OPEN",
                    pair=idea.pair,
                    mode=idea.mode,
                )
            )
            return replace(
                idea, status="OPEN", t1_ticket=pos_t1.ticket, t2_ticket=pos_t2.ticket
            )
        live_t1 = (
            pos_t1.ticket
            if pos_t1 is not None
            else (ord_t1.ticket if ord_t1 is not None else None)
        )
        live_t2 = (
            pos_t2.ticket
            if pos_t2 is not None
            else (ord_t2.ticket if ord_t2 is not None else None)
        )
        counters.unchanged_open += 1
        counters.partial_leg_warnings += 1
        warnings.append(
            ReconciliationWarning(
                code="SINGLE_LEG_ACTIVE",
                message=(
                    f"Partial-fill idea {idea.idea_id!r} has single live leg "
                    f"(t1_ticket={live_t1}, t2_ticket={live_t2})"
                ),
                idea_id=idea.idea_id,
                pair=idea.pair,
                mode=idea.mode,
            )
        )
        events.append(
            ReconciliationEvent(
                idea_id=idea.idea_id,
                event="PARTIAL_LEG_ACTIVE",
                pair=idea.pair,
                mode=idea.mode,
            )
        )
        return replace(
            idea, status="PARTIAL_FILL", t1_ticket=live_t1, t2_ticket=live_t2
        )

    if pos_t1 is not None and pos_t2 is not None:
        counters.unchanged_open += 1
        events.append(
            ReconciliationEvent(
                idea_id=idea.idea_id,
                event="STILL_OPEN",
                pair=idea.pair,
                mode=idea.mode,
            )
        )
        return replace(
            idea, status="OPEN", t1_ticket=pos_t1.ticket, t2_ticket=pos_t2.ticket
        )

    if pos_t1 is None and pos_t2 is not None:
        if idea.t1_ticket is not None:
            counters.t1_closed_offline += 1
            new_risk = _scale_remaining_risk(
                idea.risk_pct, idea.lot_t2, idea.lot_t1, idea.lot_t2
            )
            events.append(
                ReconciliationEvent(
                    idea_id=idea.idea_id,
                    event="T1_CLOSED_OFFLINE",
                    pair=idea.pair,
                    mode=idea.mode,
                    detail=f"remaining t2_ticket={pos_t2.ticket}",
                )
            )
        else:
            counters.unchanged_open += 1
            new_risk = idea.risk_pct
            events.append(
                ReconciliationEvent(
                    idea_id=idea.idea_id,
                    event="STILL_OPEN",
                    pair=idea.pair,
                    mode=idea.mode,
                )
            )
        return replace(
            idea,
            status="OPEN",
            t1_ticket=None,
            t2_ticket=pos_t2.ticket,
            risk_pct=new_risk,
        )

    if pos_t1 is not None and pos_t2 is None:
        new_risk = (
            _scale_remaining_risk(
                idea.risk_pct, idea.lot_t1, idea.lot_t1, idea.lot_t2
            )
            if idea.t2_ticket is not None
            else idea.risk_pct
        )
        counters.unchanged_open += 1
        counters.partial_leg_warnings += 1
        warnings.append(
            ReconciliationWarning(
                code="SINGLE_LEG_ACTIVE",
                message=(
                    f"Open idea {idea.idea_id!r} missing T2 leg on broker "
                    f"(t1_ticket={pos_t1.ticket}, t2_ticket=None)"
                ),
                idea_id=idea.idea_id,
                pair=idea.pair,
                mode=idea.mode,
            )
        )
        events.append(
            ReconciliationEvent(
                idea_id=idea.idea_id,
                event="SINGLE_LEG_ACTIVE",
                pair=idea.pair,
                mode=idea.mode,
            )
        )
        return replace(
            idea,
            status="OPEN",
            t1_ticket=pos_t1.ticket,
            t2_ticket=None,
            risk_pct=new_risk,
        )

    new_t1 = ord_t1.ticket if ord_t1 is not None else None
    new_t2 = ord_t2.ticket if ord_t2 is not None else None
    counters.unchanged_open += 1
    if (new_t1 is None) != (new_t2 is None):
        counters.partial_leg_warnings += 1
        warnings.append(
            ReconciliationWarning(
                code="SINGLE_LEG_ACTIVE",
                message=(
                    f"Idea {idea.idea_id!r} has only one active broker leg "
                    f"(t1_ticket={new_t1}, t2_ticket={new_t2})"
                ),
                idea_id=idea.idea_id,
                pair=idea.pair,
                mode=idea.mode,
            )
        )
    return replace(idea, t1_ticket=new_t1, t2_ticket=new_t2)


def reconcile_with_broker(
    state: RuntimeState,
    broker_positions: Sequence[BrokerPosition],
    broker_orders: Sequence[BrokerPendingOrder],
    now_utc: datetime,
    default_mode: Mode = "swing",
    *,
    magic_base: int = DEFAULT_MT5_MAGIC_BASE,
    managed_magics: Collection[int] | None = None,
    config: Mapping[str, Any] | None = None,
) -> tuple[RuntimeState, ReconciliationReport]:
    """Reconcile persisted ``RuntimeState`` deterministically against live MT5 state."""
    clean_now = _require_utc(now_utc, "now_utc")
    _require_literal(default_mode, ("scalp", "swing"), "default_mode")
    _require_non_bool_int(magic_base, "magic_base", minimum=1)

    allowed = _allowed_magics(magic_base, managed_magics)
    ticket_lookup: dict[int, tuple[str, Literal["T1", "T2"]]] = {}
    for idea_id, idea in state.tracked_ideas.items():
        if idea.t1_ticket is not None:
            ticket_lookup[idea.t1_ticket] = (idea_id, "T1")
        if idea.t2_ticket is not None:
            ticket_lookup[idea.t2_ticket] = (idea_id, "T2")

    warnings: list[ReconciliationWarning] = []
    pos_by_idea, pos_unrec = _group_managed_legs(
        broker_positions, allowed, ticket_lookup, warnings
    )
    ord_by_idea, ord_unrec = _group_managed_legs(
        broker_orders, allowed, ticket_lookup, warnings
    )

    counters = _ReconcileCounters(unrecognized_comments=pos_unrec + ord_unrec)
    reconciled_ideas: dict[str, TrackedIdea] = {}
    events: list[ReconciliationEvent] = []

    for idea_id, idea in state.tracked_ideas.items():
        pos_legs = pos_by_idea.get(idea_id, {})
        ord_legs = ord_by_idea.get(idea_id, {})
        updated = (
            _reconcile_persisted_pending(
                idea, pos_legs, ord_legs, counters, events, warnings
            )
            if idea.status == "PENDING_LIMIT"
            else _reconcile_persisted_open(
                idea, pos_legs, ord_legs, counters, events, warnings
            )
        )
        if updated is not None:
            reconciled_ideas[idea_id] = updated

    orphan_ids = sorted(
        (set(pos_by_idea) | set(ord_by_idea)) - set(state.tracked_ideas)
    )
    for orphan_id in orphan_ids:
        adopted, orphan_warnings = _adopt_orphan_idea(
            orphan_id,
            pos_by_idea.get(orphan_id, {}),
            ord_by_idea.get(orphan_id, {}),
            now_utc=clean_now,
            magic_base=magic_base,
            default_mode=default_mode,
            config=config,
        )
        reconciled_ideas[orphan_id] = adopted
        counters.adopted_orphans += 1
        for warn in orphan_warnings:
            warnings.append(warn)
            if warn.code == "SINGLE_LEG_ACTIVE":
                counters.partial_leg_warnings += 1
        events.append(
            ReconciliationEvent(
                idea_id=orphan_id,
                event="ADOPTED_ORPHAN",
                pair=adopted.pair,
                mode=adopted.mode,
                detail=f"status={adopted.status}",
            )
        )

    reconciled_state = RuntimeState(
        schema_version=state.schema_version,
        config_hash=state.config_hash,
        utc_day=state.utc_day,
        utc_day_start_equity=state.utc_day_start_equity,
        last_evaluated_bar_close_utc=dict(state.last_evaluated_bar_close_utc),
        brain_states=dict(state.brain_states),
        tracked_ideas=reconciled_ideas,
    )
    report = ReconciliationReport(
        limits_filled=counters.limits_filled,
        limits_gone_external=counters.limits_gone_external,
        t1_closed_offline=counters.t1_closed_offline,
        closed_external=counters.closed_external,
        adopted_orphans=counters.adopted_orphans,
        unchanged_open=counters.unchanged_open,
        unchanged_pending=counters.unchanged_pending,
        partial_leg_warnings=counters.partial_leg_warnings,
        unrecognized_comments=counters.unrecognized_comments,
        events=tuple(events),
        warnings=tuple(warnings),
    )
    return reconciled_state, report


def to_core_open_trades(state: RuntimeState) -> tuple[OpenTrade, ...]:
    """Convert active ``OPEN`` / ``PARTIAL_FILL`` tracked ideas into ``core.types.OpenTrade``s."""
    return tuple(
        OpenTrade(
            idea_id=idea.idea_id,
            pair=idea.pair,
            mode=idea.mode,
            side=idea.side,
            opened_bar_utc=idea.opened_bar_close_utc,
            bars_held=idea.bars_held,
            risk_pct=idea.risk_pct,
        )
        for idea in state.tracked_ideas.values()
        if idea.status in ("OPEN", "PARTIAL_FILL")
    )


def to_core_pending_orders(state: RuntimeState) -> tuple[PendingOrder, ...]:
    """Convert ``PENDING_LIMIT`` tracked ideas into ``core.types.PendingOrder``s."""
    orders: list[PendingOrder] = []
    for idea in state.tracked_ideas.values():
        if idea.status != "PENDING_LIMIT":
            continue
        ttl_bars = (
            idea.limit_ttl_bars
            if idea.limit_ttl_bars is not None
            else (DEFAULT_SCALP_TTL_BARS if idea.mode == "scalp" else DEFAULT_SWING_TTL_BARS)
        )
        orders.append(
            PendingOrder(
                idea_id=idea.idea_id,
                pair=idea.pair,
                mode=idea.mode,
                side=idea.side,
                placed_bar_utc=idea.opened_bar_close_utc,
                bars_elapsed=idea.bars_elapsed,
                ttl_bars=ttl_bars,
                entry=idea.entry,
                t1=idea.t1,
                risk_pct=idea.risk_pct,
            )
        )
    return tuple(orders)


__all__ = [
    "DEFAULT_REPLACE_ATTEMPTS",
    "DEFAULT_REPLACE_BACKOFF_SEC",
    "DEFAULT_SCALP_RISK_PCT",
    "DEFAULT_SCALP_TTL_BARS",
    "DEFAULT_SWING_RISK_PCT",
    "DEFAULT_SWING_TTL_BARS",
    "SCHEMA_VERSION",
    "IdeaStatus",
    "ReconciliationEvent",
    "ReconciliationReport",
    "ReconciliationWarning",
    "RuntimeState",
    "StateStore",
    "TrackedIdea",
    "compute_config_hash",
    "deserialize_runtime_state",
    "reconcile_with_broker",
    "roll_utc_day_if_needed",
    "serialize_runtime_state",
    "state_key",
    "to_core_open_trades",
    "to_core_pending_orders",
]
