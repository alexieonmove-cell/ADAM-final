"""Unified live/demo trading runner and structured JSONL telemetry for ADAM V7."""

from __future__ import annotations

import argparse
from bisect import bisect_right
import copy
import ctypes
import json
import logging
import math
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import requests

from core import brain, lifecycle, risk
from core.lifecycle import is_weekend_flat_utc
from core.resample import aggregate_bars
from core.types import (
    AccountState,
    BrainState,
    Decision,
    LifecycleAction,
    Mode,
    OrderPlan,
    Reject,
    SizedOrderPlan,
    Snapshot,
    SymbolSpec,
)
from execution.mt5_worker import (
    ActionResult,
    BrokerPosition,
    ExecutionResult,
    Mt5Backend,
    Mt5Config,
    Mt5ConnectionError,
    Mt5Error,
    Mt5SafetyError,
    Mt5SymbolError,
    Mt5Worker,
    build_idea_id,
    load_mt5_config,
)
from execution.oanda_client import (
    DEFAULT_CONFIG_PATH,
    OandaLiveFeed,
    default_tick_and_pip,
    is_fx_market_closed_utc,
    load_strategy_config,
    next_decision_close_utc,
)
from execution.oanda_download import (
    M1BidAskBar,
    OandaApiError,
    OandaConfig,
    load_oanda_config,
    validate_pair,
)
from execution.state_store import (
    ReconciliationReport,
    RuntimeState,
    StateStore,
    TrackedIdea,
    compute_config_hash,
    reconcile_with_broker,
    roll_utc_day_if_needed,
    state_key,
    to_core_open_trades,
    to_core_pending_orders,
)

LOGGER = logging.getLogger(__name__)

MAJOR_12_PAIRS: tuple[str, ...] = (
    "EUR_USD",
    "GBP_USD",
    "USD_JPY",
    "USD_CHF",
    "AUD_USD",
    "USD_CAD",
    "NZD_USD",
    "EUR_GBP",
    "EUR_JPY",
    "GBP_JPY",
    "EUR_AUD",
    "AUD_JPY",
)

DEFAULT_STATE_PATH = Path("state/runtime_state.json")
DEFAULT_JOURNAL_PATH = Path("logs/live_events.jsonl")
DEFAULT_KILL_SWITCH_PATH = Path("state/KILL_SWITCH")
DEFAULT_LOCK_PATH = Path("state/runner.lock")
DEFAULT_LOCAL_DATA_DIR = Path("data/oanda")
DEFAULT_SETTLE_SECONDS: float = 2.0
DEFAULT_POLL_INTERVAL_SECONDS: float = 1.0
DEFAULT_PAIR_DELAY_SECONDS: float = 0.5
DEFAULT_SCALP_INTERVAL_SECONDS: float = 120.0
DEFAULT_SWING_INTERVAL_SECONDS: float = 300.0
DEFAULT_MODE_STAGGER_SECONDS: float = 15.0
DEFAULT_ALIGN_TO_BAR_CLOSE: bool = True
DEFAULT_SCALP_ALIGN_OFFSET_SECONDS: float = 4.0
DEFAULT_SWING_ALIGN_OFFSET_SECONDS: float = 18.0
DEFAULT_MAX_SCALP_SIGNAL_AGE_SECONDS: float = 60.0
DEFAULT_MAX_SWING_SIGNAL_AGE_SECONDS: float = 120.0
DEFAULT_MIN_SIGNAL_AGE_SECONDS: float = -5.0
WAKE_JUMP_THRESHOLD_SECONDS: float = 30.0

RunnerMode = Literal["swing", "scalp", "both"]
_ZERO_OFFSET = timedelta(0)
_MODE_ORDER: tuple[Mode, ...] = ("scalp", "swing")

VALID_EVENTS: frozenset[str] = frozenset(
    {
        "STARTUP",
        "RECONCILE",
        "BAR_EVAL",
        "LIFECYCLE_ACTION",
        "BREAKEVEN_MOVE",
        "RISK_REJECT",
        "ORDER_EXEC",
        "SWEEP_TICK",
        "SWEEP_DONE",
        "STALE_FEED",
        "WEEKEND_FLAT",
        "WAKE_RECOVERY",
        "ACCOUNT_MISMATCH_PAUSED",
        "TRADING_DISABLED_PAUSED",
        "NON_DEMO_PAUSED",
        "IPC_DISCONNECTED",
        "ALREADY_RUNNING",
        "KILL_SWITCH",
        "SHUTDOWN",
        "ERROR",
    }
)

_SENSITIVE_KEY_TOKENS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "password",
    "passwd",
    "secret",
    "token",
    "authorization",
    "auth_header",
    "bearer",
    "credential",
    "oanda_api_key",
    "mt5_password",
)

_AUTH_HEADER_RE = re.compile(
    r"(?i)(authorization\s*[:=]\s*)(?:bearer\s+)?([^\s\"',;\]\}]+)"
)
_BEARER_RE = re.compile(r"(?i)(bearer\s+)([A-Za-z0-9._\-+/=]{4,})")
_KEY_VAL_RE = re.compile(
    r"(?i)\b(oanda_api_key|mt5_password|api_key|apikey|password|passwd|secret|access_token|token)\b"
    r"(\s*[:=]\s*)([^\s\"',;\]\}]+)"
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _require_utc(dt: Any, field_name: str) -> datetime:
    if (
        not isinstance(dt, datetime)
        or dt.tzinfo is None
        or dt.utcoffset() != _ZERO_OFFSET
    ):
        raise ValueError(f"{field_name} must be a timezone-aware UTC datetime, got {dt!r}")
    return dt.astimezone(UTC)


def _parse_iso_utc(raw: str) -> datetime:
    parsed = datetime.fromisoformat(raw.strip())
    if parsed.tzinfo is None or parsed.utcoffset() != _ZERO_OFFSET:
        raise ValueError(f"Expected UTC ISO timestamp, got {raw!r}")
    return parsed.astimezone(UTC)


def _require_non_negative_finite(value: Any, field_name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0.0
    ):
        raise ValueError(f"{field_name} must be finite and >= 0, got {value!r}")
    return float(value)


def _require_positive_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field_name} must be an integer > 0, got {value!r}")
    return value


def _coerce_path(value: Path | str, field_name: str) -> Path:
    if not isinstance(value, (Path, str)):
        raise TypeError(f"{field_name} must be a Path or str, got {type(value).__name__}")
    text = str(value)
    if not text.strip() or "\x00" in text:
        raise ValueError(f"{field_name} must be a non-empty valid path")
    return Path(text)


def _parse_pairs_list(raw_pairs: str | Sequence[str]) -> tuple[str, ...]:
    if isinstance(raw_pairs, str):
        items = [part.strip() for part in raw_pairs.split(",")]
    else:
        items = [str(part).strip() for part in raw_pairs]

    seen: set[str] = set()
    cleaned: list[str] = []
    for item in items:
        if not item:
            raise ValueError("pairs list must not contain empty entries")
        expanded = MAJOR_12_PAIRS if item.lower() == "major12" else (validate_pair(item),)
        for pair in expanded:
            if pair not in seen:
                seen.add(pair)
                cleaned.append(pair)

    if not cleaned:
        raise ValueError("At least one valid pair must be specified")
    return tuple(cleaned)


def _collect_runtime_secrets(extra: Sequence[str] = ()) -> tuple[str, ...]:
    candidates: list[str] = []
    for item in extra:
        if isinstance(item, str) and len(item) >= 4:
            candidates.append(item)
    for env_name in ("OANDA_API_KEY", "MT5_PASSWORD"):
        val = os.environ.get(env_name, "")
        if len(val) >= 4:
            candidates.append(val)
    seen: set[str] = set()
    unique: list[str] = []
    for item in candidates:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return tuple(unique)


def redact_secrets(text: str, secrets: Sequence[str] = ()) -> str:
    """Scrub exact secret values, Authorization headers, Bearer tokens, and key=val pairs."""
    scrubbed = text
    for secret in _collect_runtime_secrets(secrets):
        if secret in scrubbed:
            scrubbed = scrubbed.replace(secret, "[REDACTED]")
    scrubbed = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", scrubbed)
    scrubbed = _BEARER_RE.sub(r"\1[REDACTED]", scrubbed)
    scrubbed = _KEY_VAL_RE.sub(r"\1\2[REDACTED]", scrubbed)
    return scrubbed


def _is_sensitive_key(key: str) -> bool:
    norm = key.strip().lower().replace("-", "_")
    return any(tok in norm for tok in _SENSITIVE_KEY_TOKENS)


def _sanitize_json_value(
    key: str | None,
    value: Any,
    secrets: Sequence[str],
) -> Any:
    if key is not None and _is_sensitive_key(key):
        return "[REDACTED]"
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        return str(value)
    if isinstance(value, str):
        return redact_secrets(value, secrets)
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat() if value.tzinfo else value.isoformat()
    if isinstance(value, Path):
        return redact_secrets(str(value), secrets)
    if isinstance(value, Mapping):
        return {
            str(k): _sanitize_json_value(str(k), v, secrets)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize_json_value(None, item, secrets) for item in value]
    return redact_secrets(str(value), secrets)


@dataclass(frozen=True, slots=True)
class RunnerConfig:
    """Runtime CLI and execution configuration for ``LiveRunner``."""

    config_path: Path = DEFAULT_CONFIG_PATH
    pairs: tuple[str, ...] | None = None
    mode: RunnerMode = "swing"
    state_path: Path | None = None
    journal_path: Path = DEFAULT_JOURNAL_PATH
    kill_switch_path: Path = DEFAULT_KILL_SWITCH_PATH
    lock_path: Path = DEFAULT_LOCK_PATH
    local_data_dir: Path = DEFAULT_LOCAL_DATA_DIR
    settle_seconds: float = DEFAULT_SETTLE_SECONDS
    pair_delay_seconds: float = DEFAULT_PAIR_DELAY_SECONDS
    scalp_interval_seconds: float = DEFAULT_SCALP_INTERVAL_SECONDS
    swing_interval_seconds: float = DEFAULT_SWING_INTERVAL_SECONDS
    mode_stagger_seconds: float = DEFAULT_MODE_STAGGER_SECONDS
    align_to_bar_close: bool = DEFAULT_ALIGN_TO_BAR_CLOSE
    max_scalp_signal_age_seconds: float = DEFAULT_MAX_SCALP_SIGNAL_AGE_SECONDS
    max_swing_signal_age_seconds: float = DEFAULT_MAX_SWING_SIGNAL_AGE_SECONDS
    dry_run: bool = False
    once: bool = False
    max_cycles: int | None = None
    allow_real: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "config_path", _coerce_path(self.config_path, "config_path")
        )
        if self.state_path is not None:
            object.__setattr__(
                self, "state_path", _coerce_path(self.state_path, "state_path")
            )
        object.__setattr__(
            self, "journal_path", _coerce_path(self.journal_path, "journal_path")
        )
        object.__setattr__(
            self,
            "kill_switch_path",
            _coerce_path(self.kill_switch_path, "kill_switch_path"),
        )
        object.__setattr__(
            self, "lock_path", _coerce_path(self.lock_path, "lock_path")
        )
        object.__setattr__(
            self, "local_data_dir", _coerce_path(self.local_data_dir, "local_data_dir")
        )
        if self.pairs is not None:
            object.__setattr__(self, "pairs", _parse_pairs_list(self.pairs))
        if self.mode not in ("swing", "scalp", "both"):
            raise ValueError(
                f"mode must be 'swing', 'scalp', or 'both', got {self.mode!r}"
            )
        for field_name, raw_val in (
            ("settle_seconds", self.settle_seconds),
            ("pair_delay_seconds", self.pair_delay_seconds),
            ("scalp_interval_seconds", self.scalp_interval_seconds),
            ("swing_interval_seconds", self.swing_interval_seconds),
            ("mode_stagger_seconds", self.mode_stagger_seconds),
            ("max_scalp_signal_age_seconds", self.max_scalp_signal_age_seconds),
            ("max_swing_signal_age_seconds", self.max_swing_signal_age_seconds),
        ):
            object.__setattr__(
                self, field_name, _require_non_negative_finite(raw_val, field_name)
            )
        if self.max_cycles is not None:
            _require_positive_int(self.max_cycles, "max_cycles")
        for flag_name, flag_val in (
            ("align_to_bar_close", self.align_to_bar_close),
            ("dry_run", self.dry_run),
            ("once", self.once),
            ("allow_real", self.allow_real),
        ):
            if not isinstance(flag_val, bool):
                raise TypeError(f"{flag_name} must be a bool, got {type(flag_val).__name__}")


class RunnerAlreadyRunningError(RuntimeError):
    """Raised when another active runner PID holds the single-instance lockfile."""


def _is_pid_alive(pid: int) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        process_query_limited = 0x1000
        still_active = 259
        error_access_denied = 5
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(process_query_limited, False, int(pid))
        if not handle:
            return kernel32.GetLastError() == error_access_denied
        try:
            exit_code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _read_lock_pid(path: Path) -> int | None:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if isinstance(data, Mapping):
            pid_val = data.get("pid")
            if isinstance(pid_val, int) and not isinstance(pid_val, bool):
                return pid_val
    except json.JSONDecodeError:
        pass
    try:
        return int(raw)
    except ValueError:
        return None


class RunnerLock:
    """Exclusive single-instance PID lockfile with stale dead-PID reclamation."""

    def __init__(
        self,
        path: Path | str = DEFAULT_LOCK_PATH,
        *,
        clock_fn: Callable[[], datetime] = _utc_now,
        pid_alive_fn: Callable[[int], bool] | None = None,
    ) -> None:
        self._path = _coerce_path(path, "lock_path")
        self._clock_fn = clock_fn
        self._pid_alive_fn = _is_pid_alive if pid_alive_fn is None else pid_alive_fn
        self._pid = os.getpid()
        self._acquired = False

    @property
    def path(self) -> Path:
        """Return lockfile path."""
        return self._path

    @property
    def acquired(self) -> bool:
        """Return True if this instance currently holds the lock."""
        return self._acquired

    def acquire(self) -> None:
        """Create lockfile exclusively, reclaiming only dead/corrupt stale locks."""
        if self._acquired:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = (
            json.dumps(
                {
                    "pid": self._pid,
                    "started_at_utc": _require_utc(
                        self._clock_fn(), "clock_fn()"
                    ).isoformat(),
                },
                separators=(",", ":"),
            )
            + "\n"
        ).encode("utf-8")

        for _ in range(3):
            try:
                fd = os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                existing_pid = _read_lock_pid(self._path)
                if (
                    existing_pid is not None
                    and existing_pid != self._pid
                    and self._pid_alive_fn(existing_pid)
                ):
                    raise RunnerAlreadyRunningError(
                        f"Runner lock {self._path} is already held by active PID {existing_pid}"
                    )
                try:
                    self._path.unlink()
                except FileNotFoundError:
                    pass
                continue
            try:
                os.write(fd, payload)
            finally:
                os.close(fd)
            self._acquired = True
            return

        raise RunnerAlreadyRunningError(
            f"Unable to acquire runner lockfile {self._path} after stale cleanup retries"
        )

    def release(self) -> None:
        """Release lockfile if held by this PID."""
        if not self._acquired:
            return
        try:
            existing_pid = _read_lock_pid(self._path)
            if existing_pid is None or existing_pid == self._pid:
                self._path.unlink()
        except FileNotFoundError:
            pass
        finally:
            self._acquired = False


@dataclass(frozen=True, slots=True)
class StepResult:
    """Structured outcome from a single ``LiveRunner.step`` cycle."""

    bar_close_utc: datetime
    stopped: bool = False
    kill_switch_triggered: bool = False
    evaluated_keys: tuple[str, ...] = ()
    skipped_idempotent_keys: tuple[str, ...] = ()
    stale_pairs: tuple[str, ...] = ()
    orders_executed: int = 0
    risk_rejects: int = 0
    lifecycle_actions: int = 0
    dry_run_intents: int = 0


@dataclass(frozen=True, slots=True)
class RunSummary:
    """Exit summary returned by ``LiveRunner.run_forever``."""

    cycles_executed: int
    shutdown_reason: str
    kill_switch_triggered: bool


class EventLogger:
    """Append-only UTF-8 JSONL telemetry writer with automatic secret redaction."""

    def __init__(
        self,
        path: Path | str = DEFAULT_JOURNAL_PATH,
        *,
        secrets: Sequence[str] = (),
        clock_fn: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._path = _coerce_path(path, "journal_path")
        self._explicit_secrets = tuple(
            s for s in secrets if isinstance(s, str) and len(s) >= 4
        )
        self._clock_fn = clock_fn

    @property
    def path(self) -> Path:
        """Return target JSONL file path."""
        return self._path

    def log(
        self,
        event: str,
        *,
        pair: str | None = None,
        mode: Mode | None = None,
        idea_id: str | None = None,
        details: Mapping[str, Any] | None = None,
        ts_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Sanitize and append one structured telemetry event line to JSONL."""
        if event not in VALID_EVENTS:
            raise ValueError(f"Unsupported telemetry event {event!r}")
        effective_ts = _require_utc(
            self._clock_fn() if ts_utc is None else ts_utc,
            "ts_utc",
        )
        active_secrets = _collect_runtime_secrets(self._explicit_secrets)
        clean_details = _sanitize_json_value(
            None,
            dict(details) if details is not None else {},
            active_secrets,
        )
        record: dict[str, Any] = {
            "ts_utc": effective_ts.isoformat(),
            "event": event,
            "pair": pair,
            "mode": mode,
            "idea_id": (
                None
                if idea_id is None
                else redact_secrets(str(idea_id), active_secrets)
            ),
            "details": clean_details,
        }
        encoded = json.dumps(
            record,
            separators=(",", ":"),
            allow_nan=False,
        )
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(encoded)
            handle.write("\n")
            handle.flush()
        return record


def build_effective_config(
    raw_config: Mapping[str, Any],
    runner_config: RunnerConfig,
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Return a non-mutating effective config copy with CLI pair/mode overrides applied."""
    if not isinstance(raw_config, Mapping):
        raise TypeError("strategy_config must be a mapping")
    effective = copy.deepcopy(dict(raw_config))

    if runner_config.pairs is not None:
        resolved_pairs = runner_config.pairs
    else:
        raw_pairs = effective.get("pairs")
        if not isinstance(raw_pairs, Sequence) or isinstance(raw_pairs, (str, bytes)):
            raise ValueError("config['pairs'] must be a non-empty sequence of pairs")
        enabled_pairs: list[str] = []
        for entry in raw_pairs:
            if isinstance(entry, Mapping):
                if not bool(entry.get("enabled", True)):
                    continue
                if "pair" in entry:
                    enabled_pairs.append(str(entry["pair"]))
            else:
                enabled_pairs.append(str(entry))
        resolved_pairs = _parse_pairs_list(enabled_pairs)

    effective["pairs"] = list(resolved_pairs)

    for mode_name in _MODE_ORDER:
        if not isinstance(effective.get(mode_name), Mapping):
            raise ValueError(f"config[{mode_name!r}] must be a mapping")
        effective[mode_name] = dict(effective[mode_name])

    if runner_config.mode == "swing":
        effective["swing"]["enabled"] = True
        effective["scalp"]["enabled"] = False
    elif runner_config.mode == "scalp":
        effective["scalp"]["enabled"] = True
        effective["swing"]["enabled"] = False
    else:
        effective["scalp"]["enabled"] = True
        effective["swing"]["enabled"] = True

    return effective, resolved_pairs


def _is_bar_close_aligned(bar_close_utc: datetime, tf_minutes: int) -> bool:
    if bar_close_utc.second != 0 or bar_close_utc.microsecond != 0:
        return False
    total_minutes = bar_close_utc.hour * 60 + bar_close_utc.minute
    return total_minutes % tf_minutes == 0


def next_aligned_sweep_utc(
    now_utc: datetime,
    mode: Mode,
    tf_minutes: int,
    *,
    offset_seconds: float | None = None,
) -> datetime:
    """Return the next UTC bar-close timestamp + settle offset strictly after ``now_utc``."""
    clean_now = _require_utc(now_utc, "now_utc")
    _require_positive_int(tf_minutes, "tf_minutes")
    eff_offset = (
        (
            DEFAULT_SCALP_ALIGN_OFFSET_SECONDS
            if mode == "scalp"
            else DEFAULT_SWING_ALIGN_OFFSET_SECONDS
        )
        if offset_seconds is None
        else _require_non_negative_finite(offset_seconds, "offset_seconds")
    )
    step_sec = tf_minutes * 60
    now_ts = clean_now.timestamp()
    base_close = math.floor(now_ts / step_sec) * step_sec
    candidate = base_close + eff_offset
    if candidate <= now_ts:
        candidate = base_close + step_sec + eff_offset
    return datetime.fromtimestamp(candidate, tz=UTC)


def _latest_decision_close_utc(now_utc: datetime, tf_minutes: int) -> datetime:
    day_start = datetime(now_utc.year, now_utc.month, now_utc.day, tzinfo=UTC)
    tf_delta = timedelta(minutes=tf_minutes)
    bucket_idx = int((now_utc - day_start) // tf_delta)
    return day_start + bucket_idx * tf_delta


def _report_has_activity(report: ReconciliationReport) -> bool:
    return bool(
        report.limits_filled
        or report.limits_gone_external
        or report.t1_closed_offline
        or report.closed_external
        or report.adopted_orphans
        or report.partial_leg_warnings
        or report.unrecognized_comments
        or report.warnings
    )


def _reconcile_summary_details(report: ReconciliationReport) -> dict[str, Any]:
    return {
        "limits_filled": report.limits_filled,
        "limits_gone_external": report.limits_gone_external,
        "t1_closed_offline": report.t1_closed_offline,
        "closed_external": report.closed_external,
        "adopted_orphans": report.adopted_orphans,
        "unchanged_open": report.unchanged_open,
        "unchanged_pending": report.unchanged_pending,
        "partial_leg_warnings": report.partial_leg_warnings,
        "unrecognized_comments": report.unrecognized_comments,
        "events": [
            {
                "idea_id": ev.idea_id,
                "event": ev.event,
                "pair": ev.pair,
                "mode": ev.mode,
                "detail": ev.detail,
            }
            for ev in report.events
        ],
        "warnings": [
            {
                "code": w.code,
                "message": w.message,
                "idea_id": w.idea_id,
                "ticket": w.ticket,
                "pair": w.pair,
                "mode": w.mode,
            }
            for w in report.warnings
        ],
    }


def _apply_action_result_to_state(
    state: RuntimeState,
    action: LifecycleAction,
    action_res: ActionResult,
) -> None:
    if action_res.status in ("COMPLETED", "NO_OP"):
        state.tracked_ideas.pop(action.idea_id, None)
        return

    if action_res.status == "PARTIAL_FAILED":
        idea = state.tracked_ideas.get(action.idea_id)
        if idea is None:
            return
        succeeded_set = set(action_res.succeeded_tickets)
        new_t1_ticket = None if idea.t1_ticket in succeeded_set else idea.t1_ticket
        new_t2_ticket = None if idea.t2_ticket in succeeded_set else idea.t2_ticket
        if new_t1_ticket is None and new_t2_ticket is None:
            state.tracked_ideas.pop(action.idea_id, None)
            return

        total_lot = idea.lot_t1 + idea.lot_t2
        kept_lot = (
            (idea.lot_t1 if new_t1_ticket is not None else 0.0)
            + (idea.lot_t2 if new_t2_ticket is not None else 0.0)
        )
        new_risk = (
            round(idea.risk_pct * (kept_lot / total_lot), 10)
            if idea.risk_pct > 0.0 and total_lot > 0.0
            else idea.risk_pct
        )
        state.tracked_ideas[action.idea_id] = replace(
            idea,
            t1_ticket=new_t1_ticket,
            t2_ticket=new_t2_ticket,
            lot_t1=idea.lot_t1 if new_t1_ticket is not None else 0.0,
            lot_t2=idea.lot_t2 if new_t2_ticket is not None else 0.0,
            risk_pct=new_risk,
        )


def _tracked_idea_from_execution(
    plan: OrderPlan,
    sized_plan: SizedOrderPlan,
    exec_res: ExecutionResult,
    idea_id: str,
) -> TrackedIdea:
    if exec_res.status == "FILLED":
        status = "OPEN"
        lot_t1 = sized_plan.lot_t1
        lot_t2 = sized_plan.lot_t2
        risk_pct = sized_plan.total_risk_pct
    elif exec_res.status == "PLACED":
        status = "PENDING_LIMIT"
        lot_t1 = sized_plan.lot_t1
        lot_t2 = sized_plan.lot_t2
        risk_pct = sized_plan.total_risk_pct
    elif exec_res.status == "PARTIAL_FILL":
        status = "PARTIAL_FILL"
        has_t1 = exec_res.leg_t1_ticket is not None
        has_t2 = exec_res.leg_t2_ticket is not None
        lot_t1 = sized_plan.lot_t1 if has_t1 else 0.0
        lot_t2 = sized_plan.lot_t2 if has_t2 else 0.0
        total_orig = sized_plan.lot_t1 + sized_plan.lot_t2
        risk_pct = (
            round(sized_plan.total_risk_pct * ((lot_t1 + lot_t2) / total_orig), 10)
            if total_orig > 0.0
            else sized_plan.total_risk_pct
        )
    else:
        raise ValueError(f"Cannot build TrackedIdea from status={exec_res.status!r}")

    return TrackedIdea(
        idea_id=idea_id,
        pair=plan.pair,
        mode=plan.mode,
        setup=plan.setup,
        side=plan.side,
        edge=plan.edge,
        order_type=plan.order_type,
        entry=exec_res.fill_price
        if (exec_res.fill_price is not None and exec_res.fill_price > 0.0)
        else (exec_res.entry_price if exec_res.entry_price is not None else plan.entry),
        stop=exec_res.stop_price if exec_res.stop_price is not None else plan.stop,
        t1=exec_res.t1_price if exec_res.t1_price is not None else plan.t1,
        t2=exec_res.t2_price if exec_res.t2_price is not None else plan.t2,
        lot_t1=lot_t1,
        lot_t2=lot_t2,
        opened_bar_close_utc=plan.bar_close_utc,
        bars_held=0,
        bars_elapsed=0,
        limit_ttl_bars=plan.limit_ttl_bars,
        t1_ticket=exec_res.leg_t1_ticket,
        t2_ticket=exec_res.leg_t2_ticket,
        status=status,  # type: ignore[arg-type]
        risk_pct=risk_pct,
    )


class LiveRunner:
    """Crash-safe live/demo execution coordinator wiring OANDA feed, ``core/``, and MT5."""

    def __init__(
        self,
        runner_config: RunnerConfig,
        *,
        strategy_config: Mapping[str, Any] | None = None,
        mt5_worker: Mt5Worker | None = None,
        mt5_backend: Mt5Backend | None = None,
        mt5_config: Mt5Config | None = None,
        oanda_feed: OandaLiveFeed | None = None,
        oanda_config: OandaConfig | None = None,
        oanda_session: Any | None = None,
        state_store: StateStore | None = None,
        event_logger: EventLogger | None = None,
        clock_fn: Callable[[], datetime] = _utc_now,
        sleep_fn: Callable[[float], None] = time.sleep,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        pid_alive_fn: Callable[[int], bool] | None = None,
    ) -> None:
        self._runner_config = runner_config
        self._clock_fn = clock_fn
        self._sleep_fn = sleep_fn
        if (
            isinstance(poll_interval_seconds, bool)
            or not math.isfinite(poll_interval_seconds)
            or poll_interval_seconds <= 0.0
            or poll_interval_seconds > 1.0
        ):
            raise ValueError(
                f"poll_interval_seconds must be in (0.0, 1.0], got {poll_interval_seconds!r}"
            )
        self._poll_interval_seconds = float(poll_interval_seconds)

        raw_strategy_cfg = (
            load_strategy_config(runner_config.config_path)
            if strategy_config is None
            else strategy_config
        )
        self._effective_config, resolved_pairs = build_effective_config(
            raw_strategy_cfg, runner_config
        )
        self._configured_pairs: tuple[str, ...] = resolved_pairs
        self._pairs: tuple[str, ...] = resolved_pairs
        self._skipped_pairs: tuple[str, ...] = ()
        self._config_hash = compute_config_hash(self._effective_config)
        self._active_modes: tuple[Mode, ...] = tuple(
            m for m in _MODE_ORDER if bool(self._effective_config[m]["enabled"])
        )
        self._default_mode: Mode = "scalp" if self._active_modes == ("scalp",) else "swing"

        secrets: list[str] = []
        if mt5_worker is None:
            base_mt5_cfg = (
                load_mt5_config(
                    config_path=runner_config.config_path,
                    strategy_config=self._effective_config,
                )
                if mt5_config is None
                else mt5_config
            )
            eff_mt5_cfg = replace(
                base_mt5_cfg, allow_real_account=runner_config.allow_real
            )
            if eff_mt5_cfg.password:
                secrets.append(eff_mt5_cfg.password)
            self._mt5 = Mt5Worker(
                eff_mt5_cfg,
                backend=mt5_backend,
                clock_fn=clock_fn,
                sleep_fn=sleep_fn,
            )
        else:
            self._mt5 = mt5_worker
            if getattr(self._mt5.config, "password", None):
                secrets.append(str(self._mt5.config.password))

        if oanda_feed is None:
            eff_oanda_cfg = load_oanda_config() if oanda_config is None else oanda_config
            if eff_oanda_cfg.api_key:
                secrets.append(eff_oanda_cfg.api_key)
            raw_account = os.environ.get("OANDA_ACCOUNT_ID", "").strip()
            self._feed = OandaLiveFeed(
                eff_oanda_cfg,
                strategy_config=self._effective_config,
                account_id=raw_account or None,
                data_dir=runner_config.local_data_dir,
                session=oanda_session,
                clock_fn=clock_fn,
                sleep_fn=sleep_fn,
            )
            self._owns_feed = True
        else:
            self._feed = oanda_feed
            self._owns_feed = False

        self._secrets = _collect_runtime_secrets(secrets)
        self._resolved_state_path: Path | None = runner_config.state_path
        if state_store is not None:
            self._state_store: StateStore | None = state_store
            if self._resolved_state_path is None:
                self._resolved_state_path = getattr(state_store, "path", None)
        elif runner_config.state_path is not None:
            self._state_store = StateStore(
                runner_config.state_path,
                sleep_fn=sleep_fn,
                clock_fn=lambda: clock_fn().timestamp(),
            )
        else:
            self._state_store = None

        self._event_logger = (
            EventLogger(
                runner_config.journal_path,
                secrets=self._secrets,
                clock_fn=clock_fn,
            )
            if event_logger is None
            else event_logger
        )
        self._lock = RunnerLock(
            runner_config.lock_path,
            clock_fn=clock_fn,
            pid_alive_fn=pid_alive_fn,
        )

        self._state: RuntimeState | None = None
        self._stop_requested = False
        self._paused_on_mismatch = False
        self._paused_reason: str | None = None
        self._wake_recovered = False
        self._next_due: dict[Mode, datetime] = {}

    @property
    def runner_config(self) -> RunnerConfig:
        """Return runner CLI/runtime options."""
        return self._runner_config

    @property
    def state_path(self) -> Path | None:
        """Return resolved RuntimeState JSON path (available once connected/configured)."""
        return self._resolved_state_path

    @property
    def effective_config(self) -> dict[str, Any]:
        """Return an isolated copy of the effective strategy configuration."""
        return copy.deepcopy(self._effective_config)

    @property
    def config_hash(self) -> str:
        """Return SHA-256 hash of effective strategy configuration."""
        return self._config_hash

    @property
    def pairs(self) -> tuple[str, ...]:
        """Return configured canonical currency pairs."""
        return self._pairs

    @property
    def feed(self) -> OandaLiveFeed:
        """Return underlying OANDA live feed."""
        return self._feed

    @property
    def mt5(self) -> Mt5Worker:
        """Return underlying MT5 execution worker."""
        return self._mt5

    @property
    def state(self) -> RuntimeState | None:
        """Return current in-memory ``RuntimeState``, or None before ``startup()``."""
        return self._state

    @property
    def stop_requested(self) -> bool:
        """Return True when kill-switch or shutdown signal was detected."""
        return self._stop_requested

    def _fetch_and_roll_account(
        self, state: RuntimeState, now_utc: datetime
    ) -> AccountState:
        probe_day_start = (
            state.utc_day_start_equity if state.utc_day_start_equity > 0.0 else 1.0
        )
        account = self._mt5.get_account_state(probe_day_start, now_utc)
        roll_utc_day_if_needed(state, account.equity, now_utc)
        if (
            state.utc_day_start_equity > 0.0
            and account.utc_day_start_equity != state.utc_day_start_equity
        ):
            account = AccountState(
                equity=account.equity,
                utc_day_start_equity=state.utc_day_start_equity,
                realized_pnl_utc_today=account.realized_pnl_utc_today,
                floating_pnl=account.floating_pnl,
            )
        return account

    def _resolve_symbol_spec(
        self, pair: str, *, allow_default_fallback: bool
    ) -> SymbolSpec:
        try:
            return self._mt5.get_symbol_spec(pair)
        except Exception:
            if not allow_default_fallback:
                raise
            tick_size, pip_size = default_tick_and_pip(pair)
            return SymbolSpec(
                pair=pair,
                tick_size=tick_size,
                tick_value=1.0,
                pip_size=pip_size,
                volume_min=0.01,
                volume_step=0.01,
                volume_max=100.0,
            )

    def _build_lifecycle_snapshot(
        self,
        pair: str,
        mode: Mode,
        bar_close_utc: datetime,
        spec: SymbolSpec,
        *,
        has_bars: bool,
    ) -> Snapshot:
        if has_bars:
            return self._feed.build_snapshot(
                pair,
                mode,
                now_utc=bar_close_utc,
                tick_size=spec.tick_size,
                pip_size=spec.pip_size,
                use_live_pricing=False,
            )
        return Snapshot(
            pair=pair,
            mode=mode,
            now_utc=bar_close_utc,
            m1_bars=(),
            spread=0.0,
            tick_size=spec.tick_size,
            pip_size=spec.pip_size,
        )

    def _compute_oanda_mid(self, pair: str, bar_close_utc: datetime, snapshot: Snapshot) -> float:
        bars = self._feed.get_bars(pair, now_utc=bar_close_utc)
        if bars:
            latest = bars[-1]
            if hasattr(latest, "bid_c") and hasattr(latest, "ask_c"):
                return (float(latest.bid_c) + float(latest.ask_c)) / 2.0
        if snapshot.m1_bars:
            return snapshot.m1_bars[-1].close + (snapshot.spread / 2.0)
        raise RuntimeError(f"Cannot compute oanda_mid without OANDA bars for {pair}")

    def _emit_console(self, message: str, *, ts_utc: datetime | None = None) -> None:
        """Print one secret-redacted, UTC-timestamped line to stdout with immediate flush."""
        ts = _require_utc(self._clock_fn() if ts_utc is None else ts_utc, "ts_utc")
        stamp = ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        safe_msg = redact_secrets(str(message), self._secrets)
        print(f"[{stamp}] {safe_msg}", flush=True)

    def _check_kill_switch(self, ts_utc: datetime) -> bool:
        if not self._runner_config.kill_switch_path.exists():
            return False
        self._stop_requested = True
        self._event_logger.log(
            "KILL_SWITCH",
            ts_utc=ts_utc,
            details={"kill_switch_path": str(self._runner_config.kill_switch_path)},
        )
        return True

    def _log_error(
        self,
        stage: str,
        exc: Exception,
        *,
        ts_utc: datetime,
        pair: str | None = None,
        mode: Mode | None = None,
    ) -> None:
        safe_msg = redact_secrets(str(exc), self._secrets)
        LOGGER.error(
            "Runner error stage=%s pair=%s mode=%s exc=%s: %s",
            stage,
            pair,
            mode,
            type(exc).__name__,
            safe_msg,
        )
        self._event_logger.log(
            "ERROR",
            pair=pair,
            mode=mode,
            ts_utc=ts_utc,
            details={
                "stage": stage,
                "error": type(exc).__name__,
                "message": safe_msg,
            },
        )

    def _ensure_state_store(self) -> StateStore:
        if self._state_store is None:
            login = getattr(self._mt5, "connected_login", None)
            if login is None:
                login = self._mt5.config.login
            resolved = (
                Path(f"state/runtime_state_{login}.json")
                if login is not None
                else DEFAULT_STATE_PATH
            )
            self._resolved_state_path = resolved
            self._state_store = StateStore(
                resolved,
                sleep_fn=self._sleep_fn,
                clock_fn=lambda: self._clock_fn().timestamp(),
            )
        return self._state_store

    def _warmup_brain_states_for_pair(
        self,
        pair: str,
        bars: Sequence[M1BidAskBar],
        spec: SymbolSpec,
        now_utc: datetime,
    ) -> list[str]:
        assert self._state is not None
        closed_ba = sorted(
            (b for b in bars if b.close_time_utc <= now_utc),
            key=lambda b: b.open_time_utc,
        )
        if not closed_ba:
            return []

        bid_bars = [b.to_bid_bar() for b in closed_ba]
        close_times = [b.close_time_utc for b in closed_ba]
        spreads = [max(0.0, float(b.spread)) for b in closed_ba]
        poc_mig = int(self._effective_config["profile"]["poc_migration_bars"])
        warmup_limit = poc_mig + 2
        warmed: list[str] = []

        for mode in self._active_modes:
            s_key = state_key(pair, mode)
            if s_key in self._state.brain_states:
                continue

            mode_cfg = self._effective_config[mode]
            tf_min = int(mode_cfg["decision_tf_min"])
            window_bars = int(mode_cfg["window_bars"])
            decision_bars = aggregate_bars(bid_bars, tf_min, now_utc)
            latest_closed_close = _latest_decision_close_utc(now_utc, tf_min)
            eligible = [
                b for b in decision_bars if b.close_time_utc < latest_closed_close
            ]
            if len(eligible) < window_bars:
                continue

            warm_state = BrainState.initial()
            for d_bar in eligible[-warmup_limit:]:
                end_idx = bisect_right(close_times, d_bar.close_time_utc)
                if end_idx <= 0:
                    continue
                snap = Snapshot(
                    pair=pair,
                    mode=mode,
                    now_utc=d_bar.close_time_utc,
                    m1_bars=tuple(bid_bars[:end_idx]),
                    spread=spreads[end_idx - 1],
                    tick_size=spec.tick_size,
                    pip_size=spec.pip_size,
                )
                _, warm_state = brain.evaluate(
                    snap, warm_state, self._effective_config
                )

            if warm_state.last_bar_utc is not None:
                self._state.brain_states[s_key] = warm_state
                warmed.append(s_key)

        return warmed

    def startup(self, now_utc: datetime | None = None) -> RuntimeState:
        """Connect MT5, map pairs, reconcile broker, persist state, and bootstrap/warm up OANDA."""
        effective_now = _require_utc(
            self._clock_fn() if now_utc is None else now_utc,
            "now_utc",
        )
        self._mt5.connect()
        store = self._ensure_state_store()

        loaded_state = store.load(expected_config_hash=self._config_hash)
        config_hash_changed = bool(
            loaded_state.config_hash and loaded_state.config_hash != self._config_hash
        )

        broker_positions = self._mt5.get_managed_positions()
        broker_orders = self._mt5.get_managed_orders()
        reconciled_state, report = reconcile_with_broker(
            loaded_state,
            broker_positions,
            broker_orders,
            effective_now,
            default_mode=self._default_mode,
            magic_base=self._mt5.config.magic_base,
            config=self._effective_config,
        )
        account = self._fetch_and_roll_account(reconciled_state, effective_now)
        reconciled_state.config_hash = self._config_hash
        self._state = reconciled_state

        mapped_pairs: list[str] = []
        skipped_pairs: list[str] = []
        pair_specs: dict[str, SymbolSpec] = {}
        for pair in self._configured_pairs:
            try:
                self._mt5.map_pair_to_symbol(pair)
                pair_specs[pair] = self._mt5.get_symbol_spec(pair)
                mapped_pairs.append(pair)
            except (Mt5SymbolError, ValueError) as exc:
                safe_err = redact_secrets(str(exc), self._secrets)
                LOGGER.warning(
                    "Skipping unmapped/untradable MT5 pair %s: %s",
                    pair,
                    safe_err,
                )
                skipped_pairs.append(pair)

        if not mapped_pairs:
            raise Mt5SymbolError(
                f"No configured pairs mapped to tradable MT5 symbols: {self._configured_pairs!r}"
            )
        self._pairs = tuple(mapped_pairs)
        self._skipped_pairs = tuple(skipped_pairs)

        store.save(self._state)

        self._event_logger.log(
            "RECONCILE",
            ts_utc=effective_now,
            details=_reconcile_summary_details(report),
        )
        self._apply_t2_breakeven_if_eligible(effective_now, broker_positions)

        bootstrapped_bars: dict[str, int] = {}
        warmed_keys: list[str] = []
        for idx, pair in enumerate(self._pairs):
            if idx > 0 and self._runner_config.pair_delay_seconds > 0.0:
                if not self._sleep_chunked(self._runner_config.pair_delay_seconds):
                    break
            bars = self._feed.bootstrap(pair, now_utc=effective_now)
            bootstrapped_bars[pair] = len(bars)
            warmed_keys.extend(
                self._warmup_brain_states_for_pair(
                    pair,
                    bars,
                    pair_specs[pair],
                    effective_now,
                )
            )

        store.save(self._state)

        scalp_cfg = self._effective_config["scalp"]
        swing_cfg = self._effective_config["swing"]
        self._event_logger.log(
            "STARTUP",
            ts_utc=effective_now,
            details={
                "pairs": list(self._pairs),
                "skipped_pairs": list(self._skipped_pairs),
                "mode": self._runner_config.mode,
                "active_modes": list(self._active_modes),
                "timeframes": {
                    "scalp": {
                        "decision_tf_min": int(scalp_cfg["decision_tf_min"]),
                        "accept_tf_min": int(scalp_cfg["accept_tf_min"]),
                    },
                    "swing": {
                        "decision_tf_min": int(swing_cfg["decision_tf_min"]),
                        "accept_tf_min": int(swing_cfg["accept_tf_min"]),
                    },
                },
                "mt5_login": getattr(
                    self._mt5, "connected_login", self._mt5.config.login
                ),
                "demo_only": not self._runner_config.allow_real,
                "state_path": (
                    str(self._resolved_state_path)
                    if self._resolved_state_path is not None
                    else None
                ),
                "lock_path": str(self._runner_config.lock_path),
                "dry_run": self._runner_config.dry_run,
                "allow_real": self._runner_config.allow_real,
                "config_hash": self._config_hash,
                "config_hash_changed": config_hash_changed,
                "equity": account.equity,
                "utc_day": self._state.utc_day,
                "utc_day_start_equity": self._state.utc_day_start_equity,
                "bootstrapped_bars": bootstrapped_bars,
                "warmed_keys": warmed_keys,
            },
        )
        login_val = getattr(self._mt5, "connected_login", self._mt5.config.login)
        self._emit_console(
            f"STARTUP login={login_val} demo={not self._runner_config.allow_real} "
            f"equity={account.equity:.2f} pairs={len(self._pairs)} modes={','.join(self._active_modes)}",
            ts_utc=effective_now,
        )
        return self._state

    def _increment_idea_bars(self, pair: str, mode: Mode) -> None:
        assert self._state is not None
        for idea_id, idea in list(self._state.tracked_ideas.items()):
            if idea.pair != pair or idea.mode != mode:
                continue
            if idea.status in ("OPEN", "PARTIAL_FILL"):
                self._state.tracked_ideas[idea_id] = replace(
                    idea, bars_held=idea.bars_held + 1
                )
            elif idea.status == "PENDING_LIMIT":
                self._state.tracked_ideas[idea_id] = replace(
                    idea, bars_elapsed=idea.bars_elapsed + 1
                )

    def _handle_lifecycle_exits(
        self,
        pair: str,
        mode: Mode,
        bar_close_utc: datetime,
        lc_snapshot: Snapshot,
        brain_state: BrainState,
    ) -> int:
        actions_count, _, _ = self._handle_lifecycle_exits_with_tags(
            pair, mode, bar_close_utc, lc_snapshot, brain_state
        )
        return actions_count

    def _handle_lifecycle_exits_with_tags(
        self,
        pair: str,
        mode: Mode,
        bar_close_utc: datetime,
        lc_snapshot: Snapshot,
        brain_state: BrainState,
    ) -> tuple[int, list[str], list[str]]:
        assert self._state is not None
        self._increment_idea_bars(pair, mode)
        open_trades = to_core_open_trades(self._state)
        pending_orders = to_core_pending_orders(self._state)
        actions = lifecycle.check_exits(
            open_trades,
            pending_orders,
            lc_snapshot,
            brain_state,
            self._effective_config,
        )

        weekend_flat_actions: list[dict[str, Any]] = []
        actions_count = 0
        action_tags: list[str] = []
        action_reasons: list[str] = []

        def _format_lifecycle_tag(act: LifecycleAction) -> str:
            act_upper = str(act.action).upper()
            rsn_upper = str(act.reason).upper()
            verb = "CANCEL" if ("CANCEL" in act_upper or "LIMIT" in rsn_upper) else "CLOSE"
            return f"{verb}({rsn_upper})"

        for action in actions:
            actions_count += 1
            action_reasons.append(str(action.reason).upper())
            action_tags.append(_format_lifecycle_tag(action))
            if self._runner_config.dry_run:
                self._event_logger.log(
                    "LIFECYCLE_ACTION",
                    pair=pair,
                    mode=mode,
                    idea_id=action.idea_id,
                    ts_utc=bar_close_utc,
                    details={
                        "action": action.action,
                        "reason": action.reason,
                        "dry_run": True,
                        "status": "DRY_RUN",
                    },
                )
                if action.reason == "WEEKEND_FLAT":
                    weekend_flat_actions.append(
                        {"idea_id": action.idea_id, "action": action.action, "status": "DRY_RUN"}
                    )
                continue

            action_res = self._mt5.execute_action(action, pair, mode)
            _apply_action_result_to_state(self._state, action, action_res)
            self._event_logger.log(
                "LIFECYCLE_ACTION",
                pair=pair,
                mode=mode,
                idea_id=action.idea_id,
                ts_utc=bar_close_utc,
                details={
                    "action": action.action,
                    "reason": action.reason,
                    "dry_run": False,
                    "status": action_res.status,
                    "succeeded_tickets": list(action_res.succeeded_tickets),
                    "failed_tickets": list(action_res.failed_tickets),
                    "retcodes": [list(item) for item in action_res.retcodes],
                },
            )
            if action.reason == "WEEKEND_FLAT":
                weekend_flat_actions.append(
                    {
                        "idea_id": action.idea_id,
                        "action": action.action,
                        "status": action_res.status,
                    }
                )

        if weekend_flat_actions or (
            is_weekend_flat_utc(bar_close_utc, self._effective_config)
            and not is_fx_market_closed_utc(bar_close_utc)
        ):
            self._event_logger.log(
                "WEEKEND_FLAT",
                pair=pair,
                mode=mode,
                ts_utc=bar_close_utc,
                details={
                    "actions_count": len(weekend_flat_actions),
                    "actions": weekend_flat_actions,
                    "dry_run": self._runner_config.dry_run,
                },
            )

        return (actions_count, action_tags, action_reasons)

    def _handle_order_plan(
        self,
        pair: str,
        mode: Mode,
        bar_close_utc: datetime,
        plan: OrderPlan,
        snapshot: Snapshot,
        spec: SymbolSpec,
        *,
        oanda_now_utc: datetime | None = None,
    ) -> tuple[int, int, int]:
        ex, rj, dry, _, _ = self._handle_order_plan_with_outcome(
            pair, mode, bar_close_utc, plan, snapshot, spec, oanda_now_utc=oanda_now_utc
        )
        return (ex, rj, dry)

    def _handle_order_plan_with_outcome(
        self,
        pair: str,
        mode: Mode,
        bar_close_utc: datetime,
        plan: OrderPlan,
        snapshot: Snapshot,
        spec: SymbolSpec,
        *,
        oanda_now_utc: datetime | None = None,
    ) -> tuple[int, int, int, str, str]:
        assert self._state is not None
        quote_now = bar_close_utc if oanda_now_utc is None else oanda_now_utc
        eff_idea_id = build_idea_id(plan)
        signal_age_sec = (quote_now - bar_close_utc).total_seconds()
        max_signal_age_sec = (
            self._runner_config.max_scalp_signal_age_seconds
            if mode == "scalp"
            else self._runner_config.max_swing_signal_age_seconds
        )
        if plan.order_type == "market" and (
            signal_age_sec > max_signal_age_sec
            or signal_age_sec < DEFAULT_MIN_SIGNAL_AGE_SECONDS
        ):
            self._event_logger.log(
                "RISK_REJECT",
                pair=pair,
                mode=mode,
                idea_id=eff_idea_id,
                ts_utc=bar_close_utc,
                details={
                    "reason": "STALE_SIGNAL_ABORT",
                    "signal_age_sec": round(signal_age_sec, 3),
                    "max_signal_age_sec": max_signal_age_sec,
                    "bar_close_utc": bar_close_utc.isoformat(),
                    "order_type": plan.order_type,
                    "score_total": plan.score.total,
                },
            )
            self._emit_console(
                f"STALE_SIGNAL_ABORT {pair} [{mode}] idea={eff_idea_id} "
                f"bar={bar_close_utc.strftime('%H:%M:%SZ')} age={signal_age_sec:.1f}s "
                f"limit={max_signal_age_sec:.1f}s",
                ts_utc=quote_now,
            )
            return (0, 1, 0, "RISK_REJECT(STALE_SIGNAL_ABORT)", "STALE_SIGNAL_ABORT")

        account = self._fetch_and_roll_account(self._state, quote_now)
        open_trades = to_core_open_trades(self._state)
        pending_orders = to_core_pending_orders(self._state)
        mt5_quote = self._mt5.get_live_quote(pair)

        risk_res = risk.approve(
            plan,
            account,
            open_trades,
            pending_orders,
            spec,
            self._effective_config,
            live_spread=mt5_quote.spread,
        )

        if isinstance(risk_res, Reject):
            self._event_logger.log(
                "RISK_REJECT",
                pair=pair,
                mode=mode,
                idea_id=eff_idea_id,
                ts_utc=bar_close_utc,
                details={
                    "reason": risk_res.reason,
                    "score_total": plan.score.total,
                    "mt5_spread": mt5_quote.spread,
                    "equity": account.equity,
                },
            )
            return (0, 1, 0, f"RISK_REJECT({risk_res.reason})", str(risk_res.reason))

        oanda_mid = self._compute_oanda_mid(pair, quote_now, snapshot)
        if self._runner_config.dry_run:
            dry_basis = mt5_quote.mid - oanda_mid
            dry_quoted = mt5_quote.ask if plan.side == "long" else mt5_quote.bid
            dry_drift = (
                abs(dry_quoted - (plan.entry + dry_basis)) / spec.pip_size
                if plan.order_type == "market"
                else 0.0
            )
            self._event_logger.log(
                "ORDER_EXEC",
                pair=pair,
                mode=mode,
                idea_id=eff_idea_id,
                ts_utc=bar_close_utc,
                details={
                    "status": "DRY_RUN",
                    "dry_run": True,
                    "setup": plan.setup,
                    "side": plan.side,
                    "edge": plan.edge,
                    "order_type": plan.order_type,
                    "entry": plan.entry,
                    "plan_entry": plan.entry,
                    "quoted_entry": dry_quoted,
                    "fill_price": None,
                    "signal_age_sec": round(signal_age_sec, 3),
                    "entry_drift_pips": round(dry_drift, 3),
                    "stop": plan.stop,
                    "t1": plan.t1,
                    "t2": plan.t2,
                    "lot_t1": risk_res.lot_t1,
                    "lot_t2": risk_res.lot_t2,
                    "risk_pct": risk_res.total_risk_pct,
                    "oanda_mid": oanda_mid,
                    "mt5_mid": mt5_quote.mid,
                    "basis": dry_basis,
                    "mt5_spread": mt5_quote.spread,
                    "score_total": plan.score.total,
                },
            )
            return (0, 0, 1, "ORDER_EXEC(DRY_RUN)", "DRY_RUN")

        exec_res = self._mt5.execute_plan(
            risk_res,
            oanda_mid,
            self._effective_config,
            idea_id=eff_idea_id,
        )
        orders_executed = 0
        if exec_res.status in ("FILLED", "PLACED", "PARTIAL_FILL"):
            self._state.tracked_ideas[eff_idea_id] = _tracked_idea_from_execution(
                plan, risk_res, exec_res, eff_idea_id
            )
            orders_executed = 1

        logged_plan_entry = (
            exec_res.plan_entry if exec_res.plan_entry is not None else plan.entry
        )
        logged_quoted_entry = (
            exec_res.quoted_entry
            if exec_res.quoted_entry is not None
            else exec_res.entry_price
        )
        logged_fill_price = (
            exec_res.fill_price
            if (exec_res.fill_price is not None and exec_res.fill_price > 0.0)
            else logged_quoted_entry
        )
        logged_entry = (
            logged_fill_price
            if logged_fill_price is not None
            else (exec_res.entry_price if exec_res.entry_price is not None else plan.entry)
        )
        self._event_logger.log(
            "ORDER_EXEC",
            pair=pair,
            mode=mode,
            idea_id=eff_idea_id,
            ts_utc=bar_close_utc,
            details={
                "status": exec_res.status,
                "reason": exec_res.reason,
                "dry_run": False,
                "setup": plan.setup,
                "side": plan.side,
                "edge": plan.edge,
                "order_type": plan.order_type,
                "entry": logged_entry,
                "plan_entry": logged_plan_entry,
                "quoted_entry": logged_quoted_entry,
                "fill_price": logged_fill_price,
                "signal_age_sec": round(signal_age_sec, 3),
                "entry_drift_pips": (
                    round(exec_res.drift_pips, 3)
                    if exec_res.drift_pips is not None
                    else None
                ),
                "allowed_drift_pips": (
                    round(exec_res.allowed_drift_pips, 3)
                    if exec_res.allowed_drift_pips is not None
                    else None
                ),
                "stop": exec_res.stop_price if exec_res.stop_price is not None else plan.stop,
                "t1": exec_res.t1_price if exec_res.t1_price is not None else plan.t1,
                "t2": exec_res.t2_price if exec_res.t2_price is not None else plan.t2,
                "lot_t1": risk_res.lot_t1,
                "lot_t2": risk_res.lot_t2,
                "risk_pct": risk_res.total_risk_pct,
                "oanda_mid": oanda_mid,
                "basis": exec_res.basis,
                "mt5_spread": exec_res.mt5_spread,
                "leg_t1_ticket": exec_res.leg_t1_ticket,
                "leg_t2_ticket": exec_res.leg_t2_ticket,
                "leg_t1_retcode": exec_res.leg_t1_retcode,
                "leg_t2_retcode": exec_res.leg_t2_retcode,
                "score_total": plan.score.total,
            },
        )
        exec_tag = (
            f"ORDER_EXEC({exec_res.status}:{exec_res.reason})"
            if exec_res.status in ("REJECTED", "ABORTED") and exec_res.reason
            else f"ORDER_EXEC({exec_res.status})"
        )
        exec_reason = str(exec_res.reason or exec_res.status)
        return (orders_executed, 0, 0, exec_tag, exec_reason)

    def _log_bar_eval(
        self,
        pair: str,
        mode: Mode,
        bar_close_utc: datetime,
        decision: Decision,
        next_brain_state: BrainState,
    ) -> None:
        details: dict[str, Any] = {
            "bar_close_utc": bar_close_utc.isoformat(),
            "is_frozen": next_brain_state.is_frozen,
        }
        if isinstance(decision, OrderPlan):
            details.update(
                {
                    "decision_kind": "ORDER_PLAN",
                    "setup": decision.setup,
                    "side": decision.side,
                    "edge": decision.edge,
                    "order_type": decision.order_type,
                    "score_total": decision.score.total,
                }
            )
            idea_id: str | None = build_idea_id(decision)
        else:
            details.update(
                {
                    "decision_kind": "REJECT",
                    "reason": decision.reason,
                    "score_total": decision.score.total if decision.score is not None else None,
                }
            )
            idea_id = None

        self._event_logger.log(
            "BAR_EVAL",
            pair=pair,
            mode=mode,
            idea_id=idea_id,
            ts_utc=bar_close_utc,
            details=details,
        )

    def _apply_t2_breakeven_if_eligible(
        self,
        now_utc: datetime,
        broker_positions: Sequence[BrokerPosition],
    ) -> bool:
        """Move remaining leg ``T2`` SL to breakeven (+0.2p offset) when ``T1`` closed in profit."""
        assert self._state is not None
        pos_by_ticket = {pos.ticket: pos for pos in broker_positions}
        state_changed = False

        for idea_id, idea in list(self._state.tracked_ideas.items()):
            if (
                idea.status != "OPEN"
                or idea.t1_ticket is not None
                or idea.t2_ticket is None
                or idea.t2_breakeven_applied
            ):
                continue

            pos_t2 = pos_by_ticket.get(idea.t2_ticket)
            if pos_t2 is None or pos_t2.open_price <= 0.0:
                continue

            try:
                spec = self._resolve_symbol_spec(idea.pair, allow_default_fallback=True)
                quote = self._mt5.get_live_quote(idea.pair)
            except Mt5SafetyError:
                raise
            except (Mt5Error, ValueError) as exc:
                self._log_error(
                    "breakeven_quote",
                    exc,
                    ts_utc=now_utc,
                    pair=idea.pair,
                    mode=idea.mode,
                )
                continue

            in_profit = (
                quote.bid > pos_t2.open_price + 1e-12
                if idea.side == "long"
                else quote.ask < pos_t2.open_price - 1e-12
            )
            if not in_profit:
                continue

            be_offset = 0.2 * spec.pip_size
            raw_be_sl = (
                pos_t2.open_price + be_offset
                if idea.side == "long"
                else pos_t2.open_price - be_offset
            )
            existing_tp = pos_t2.tp if pos_t2.tp > 0.0 else idea.t2
            price_digits = 3 if spec.pip_size >= 0.005 else 5

            if self._runner_config.dry_run:
                dry_sl = round(raw_be_sl, price_digits)
                self._event_logger.log(
                    "BREAKEVEN_MOVE",
                    pair=idea.pair,
                    mode=idea.mode,
                    idea_id=idea.idea_id,
                    ts_utc=now_utc,
                    details={
                        "ticket": idea.t2_ticket,
                        "status": "DRY_RUN",
                        "dry_run": True,
                        "side": idea.side,
                        "open_price": pos_t2.open_price,
                        "old_sl": pos_t2.sl,
                        "new_sl": dry_sl,
                        "tp": existing_tp,
                        "retcode": None,
                        "reason": "DRY_RUN",
                    },
                )
                self._emit_console(
                    f"BREAKEVEN_MOVE {idea.pair} [{idea.mode}] ticket={idea.t2_ticket} "
                    f"{pos_t2.sl} -> {dry_sl} tp={existing_tp} (DRY_RUN)",
                    ts_utc=now_utc,
                )
                continue

            try:
                mod_res = self._mt5.modify_position_sltp(
                    idea.t2_ticket,
                    idea.pair,
                    raw_be_sl,
                    existing_tp,
                )
            except Mt5SafetyError:
                raise
            except (Mt5Error, ValueError) as exc:
                self._log_error(
                    "breakeven_modify",
                    exc,
                    ts_utc=now_utc,
                    pair=idea.pair,
                    mode=idea.mode,
                )
                continue

            if mod_res.status in ("MODIFIED", "NOOP"):
                updated_stop = mod_res.sl if mod_res.sl > 0.0 else idea.stop
                self._state.tracked_ideas[idea_id] = replace(
                    idea,
                    stop=updated_stop,
                    t2_breakeven_applied=True,
                )
                state_changed = True
                self._event_logger.log(
                    "BREAKEVEN_MOVE",
                    pair=idea.pair,
                    mode=idea.mode,
                    idea_id=idea.idea_id,
                    ts_utc=now_utc,
                    details={
                        "ticket": idea.t2_ticket,
                        "status": mod_res.status,
                        "dry_run": False,
                        "side": idea.side,
                        "open_price": pos_t2.open_price,
                        "old_sl": pos_t2.sl,
                        "new_sl": mod_res.sl,
                        "tp": mod_res.tp,
                        "retcode": mod_res.retcode,
                        "reason": mod_res.reason,
                    },
                )
                self._emit_console(
                    f"BREAKEVEN_MOVE {idea.pair} [{idea.mode}] ticket={idea.t2_ticket} "
                    f"{pos_t2.sl} -> {mod_res.sl} tp={mod_res.tp} ({mod_res.status})",
                    ts_utc=now_utc,
                )
            else:
                LOGGER.warning(
                    "Auto-BE skipped/deferred for %s ticket=%s status=%s reason=%s retcode=%s",
                    idea.idea_id,
                    idea.t2_ticket,
                    mod_res.status,
                    mod_res.reason,
                    mod_res.retcode,
                )

        if state_changed:
            self._ensure_state_store().save(self._state)
        return state_changed

    def _reconcile_and_roll(self, now_utc: datetime) -> None:
        assert self._state is not None
        broker_positions = self._mt5.get_managed_positions()
        broker_orders = self._mt5.get_managed_orders()
        reconciled_state, report = reconcile_with_broker(
            self._state,
            broker_positions,
            broker_orders,
            now_utc,
            default_mode=self._default_mode,
            magic_base=self._mt5.config.magic_base,
            config=self._effective_config,
        )
        self._state = reconciled_state
        if _report_has_activity(report):
            self._event_logger.log(
                "RECONCILE",
                ts_utc=now_utc,
                details=_reconcile_summary_details(report),
            )
        self._apply_t2_breakeven_if_eligible(now_utc, broker_positions)
        self._fetch_and_roll_account(self._state, now_utc)

    def _poll_pair_with_freshness(
        self, pair: str, now_utc: datetime
    ) -> tuple[bool, SymbolSpec]:
        poll_failed = False
        try:
            self._feed.poll(pair, now_utc=now_utc)
        except (OandaApiError, requests.RequestException) as exc:
            poll_failed = True
            self._log_error("feed_poll", exc, ts_utc=now_utc, pair=pair)

        market_closed = is_fx_market_closed_utc(now_utc)
        feed_stale = poll_failed or self._feed.is_stale(pair, now_utc=now_utc)
        if feed_stale and not market_closed:
            self._event_logger.log(
                "STALE_FEED",
                pair=pair,
                ts_utc=now_utc,
                details={
                    "poll_failed": poll_failed,
                    "latest_bar_close_utc": self._feed.latest_bar_close_utc(pair),
                },
            )
        spec = self._resolve_symbol_spec(pair, allow_default_fallback=feed_stale)
        return (feed_stale, spec)

    def _evaluate_pair_mode(
        self,
        pair: str,
        mode: Mode,
        eval_close_utc: datetime,
        oanda_now_utc: datetime,
        spec: SymbolSpec,
        *,
        feed_stale: bool,
    ) -> tuple[bool, bool, int, int, int, int]:
        """Evaluate one ``(pair, mode)`` at ``eval_close_utc``; returns (eval, skip, exec, rej, lc, dry)."""
        did_eval, did_skip, ex, rj, lc, dry, _, _ = self._evaluate_pair_mode_detail(
            pair,
            mode,
            eval_close_utc,
            oanda_now_utc,
            spec,
            feed_stale=feed_stale,
        )
        return (did_eval, did_skip, ex, rj, lc, dry)

    def _evaluate_pair_mode_detail(
        self,
        pair: str,
        mode: Mode,
        eval_close_utc: datetime,
        oanda_now_utc: datetime,
        spec: SymbolSpec,
        *,
        feed_stale: bool,
    ) -> tuple[bool, bool, int, int, int, int, str, str]:
        """Evaluate one ``(pair, mode)`` returning counts plus human-readable scan outcome/reason."""
        assert self._state is not None
        s_key = state_key(pair, mode)
        prev_mark = self._state.last_evaluated_bar_close_utc.get(s_key)
        if prev_mark is not None and _parse_iso_utc(prev_mark) >= eval_close_utc:
            return (False, True, 0, 0, 0, 0, "ALREADY_EVALUATED", "ALREADY_EVALUATED")

        prev_brain_state = self._state.brain_states.get(s_key, BrainState.initial())
        bars_for_eval = self._feed.get_bars(pair, now_utc=eval_close_utc)
        has_eval_bars = bool(bars_for_eval)
        decision: Decision | None = None
        outcome_tags: list[str] = []
        primary_reason = "NO_SETUP"

        if not feed_stale and has_eval_bars:
            snapshot = self._feed.build_snapshot(
                pair,
                mode,
                now_utc=eval_close_utc,
                tick_size=spec.tick_size,
                pip_size=spec.pip_size,
            )
            decision, next_brain_state = brain.evaluate(
                snapshot, prev_brain_state, self._effective_config
            )
            self._state.brain_states[s_key] = next_brain_state
            self._log_bar_eval(pair, mode, eval_close_utc, decision, next_brain_state)
            lc_snapshot = snapshot
            if not isinstance(decision, OrderPlan):
                primary_reason = str(decision.reason)
                if decision.reason != "NO_SETUP" and decision.score is not None:
                    outcome_tags.append(f"{decision.reason}({decision.score.total:.1f})")
                else:
                    outcome_tags.append(str(decision.reason))
        else:
            next_brain_state = prev_brain_state
            has_now_bars = bool(self._feed.get_bars(pair, now_utc=oanda_now_utc))
            lc_snapshot = self._build_lifecycle_snapshot(
                pair, mode, oanda_now_utc, spec, has_bars=has_now_bars
            )
            primary_reason = "STALE_FEED" if feed_stale else "NO_BARS"
            outcome_tags.append(primary_reason)

        lifecycle_actions, lc_tags, lc_reasons = self._handle_lifecycle_exits_with_tags(
            pair, mode, oanda_now_utc, lc_snapshot, next_brain_state
        )

        orders_executed = 0
        risk_rejects = 0
        dry_run_intents = 0
        if isinstance(decision, OrderPlan):
            orders_executed, risk_rejects, dry_run_intents, order_tag, order_reason = (
                self._handle_order_plan_with_outcome(
                    pair,
                    mode,
                    eval_close_utc,
                    decision,
                    lc_snapshot,
                    spec,
                    oanda_now_utc=oanda_now_utc,
                )
            )
            outcome_tags.append(order_tag)
            primary_reason = order_reason

        if lc_tags:
            if outcome_tags == ["NO_SETUP"]:
                outcome_tags = list(lc_tags)
            else:
                outcome_tags.extend(lc_tags)
            if primary_reason in {"NO_SETUP", "STALE_FEED", "NO_BARS"} and lc_reasons:
                primary_reason = lc_reasons[0]

        self._state.last_evaluated_bar_close_utc[s_key] = eval_close_utc.isoformat()
        outcome_str = redact_secrets(" | ".join(outcome_tags) if outcome_tags else "NO_SETUP", self._secrets)
        return (
            True,
            False,
            orders_executed,
            risk_rejects,
            lifecycle_actions,
            dry_run_intents,
            outcome_str,
            redact_secrets(primary_reason, self._secrets),
        )

    def step(self, bar_close_utc: datetime) -> StepResult:
        """Execute one deterministic bar-close evaluation and execution cycle."""
        if self._state is None:
            raise RuntimeError("LiveRunner.startup() must be called before step()")
        store = self._ensure_state_store()
        clean_close = _require_utc(bar_close_utc, "bar_close_utc")

        if self._check_kill_switch(clean_close):
            return StepResult(
                bar_close_utc=clean_close,
                stopped=True,
                kill_switch_triggered=True,
            )

        self._reconcile_and_roll(clean_close)

        evaluated_keys: list[str] = []
        skipped_keys: list[str] = []
        stale_pairs: list[str] = []
        orders_executed = 0
        risk_rejects = 0
        lifecycle_actions = 0
        dry_run_intents = 0

        for pair in self._pairs:
            feed_stale, spec = self._poll_pair_with_freshness(pair, clean_close)
            if feed_stale and not is_fx_market_closed_utc(clean_close):
                stale_pairs.append(pair)

            for mode in self._active_modes:
                tf_min = int(self._effective_config[mode]["decision_tf_min"])
                if not _is_bar_close_aligned(clean_close, tf_min):
                    continue
                did_eval, did_skip, ex, rj, lc, dry = self._evaluate_pair_mode(
                    pair, mode, clean_close, clean_close, spec, feed_stale=feed_stale
                )
                if did_eval:
                    evaluated_keys.append(state_key(pair, mode))
                if did_skip:
                    skipped_keys.append(state_key(pair, mode))
                orders_executed += ex
                risk_rejects += rj
                lifecycle_actions += lc
                dry_run_intents += dry

        store.save(self._state)
        return StepResult(
            bar_close_utc=clean_close,
            stopped=False,
            kill_switch_triggered=False,
            evaluated_keys=tuple(evaluated_keys),
            skipped_idempotent_keys=tuple(skipped_keys),
            stale_pairs=tuple(stale_pairs),
            orders_executed=orders_executed,
            risk_rejects=risk_rejects,
            lifecycle_actions=lifecycle_actions,
            dry_run_intents=dry_run_intents,
        )

    def _check_app_guard_for_sweep(self, sweep_now_utc: datetime) -> bool:
        check_fn = getattr(self._mt5, "check_app_guard", None)
        if check_fn is None:
            self._mt5.ensure_connected()
            return True

        ok, code, msg = check_fn(attach_only=self._paused_on_mismatch)
        if ok:
            self._paused_on_mismatch = False
            self._paused_reason = None
            return True

        safe_msg = redact_secrets(msg, self._secrets)
        self._paused_reason = code
        self._paused_on_mismatch = code in ("ACCOUNT_MISMATCH_PAUSED", "NON_DEMO_PAUSED")
        if code in VALID_EVENTS and code != "IPC_DISCONNECTED":
            self._event_logger.log(
                code,
                ts_utc=sweep_now_utc,
                details={
                    "reason": code,
                    "message": safe_msg,
                    "expected_login": self._mt5.config.login,
                    "connected_login": getattr(self._mt5, "connected_login", None),
                },
            )
        else:
            self._event_logger.log(
                "ERROR",
                ts_utc=sweep_now_utc,
                details={
                    "stage": "app_guard",
                    "error": code or "APP_GUARD_PAUSED",
                    "message": safe_msg,
                },
            )
        return False

    def run_mode_sweep(self, mode: Mode, now_utc: datetime | None = None) -> StepResult:
        """Execute one paced sequential sweep across all mapped pairs for a single ``mode``."""
        if self._state is None:
            raise RuntimeError("LiveRunner.startup() must be called before run_mode_sweep()")
        store = self._ensure_state_store()
        sweep_now = _require_utc(
            self._clock_fn() if now_utc is None else now_utc,
            "now_utc",
        )
        tf_min = int(self._effective_config[mode]["decision_tf_min"])
        eval_close = _latest_decision_close_utc(sweep_now, tf_min)

        if self._check_kill_switch(sweep_now):
            return StepResult(
                bar_close_utc=eval_close,
                stopped=True,
                kill_switch_triggered=True,
            )

        if not self._check_app_guard_for_sweep(sweep_now):
            self._emit_console(
                f"SWEEP PAUSED mode={mode} reason={self._paused_reason or 'APP_GUARD'}",
                ts_utc=sweep_now,
            )
            return StepResult(
                bar_close_utc=eval_close,
                stopped=False,
                kill_switch_triggered=False,
            )

        self._reconcile_and_roll(sweep_now)
        bar_hhmm = eval_close.astimezone(UTC).strftime("%H:%MZ")
        self._emit_console(
            f"SWEEP START mode={mode} pairs={len(self._pairs)} bar={bar_hhmm}",
            ts_utc=sweep_now,
        )

        evaluated_keys: list[str] = []
        skipped_keys: list[str] = []
        stale_pairs: list[str] = []
        orders_executed = 0
        risk_rejects = 0
        lifecycle_actions = 0
        dry_run_intents = 0

        for idx, pair in enumerate(self._pairs):
            pair_now = _require_utc(self._clock_fn(), "clock_fn()")
            if self._check_kill_switch(pair_now):
                store.save(self._state)
                self._emit_console(
                    f"SWEEP ABORTED mode={mode} reason=KILL_SWITCH",
                    ts_utc=pair_now,
                )
                return StepResult(
                    bar_close_utc=eval_close,
                    stopped=True,
                    kill_switch_triggered=True,
                    evaluated_keys=tuple(evaluated_keys),
                    skipped_idempotent_keys=tuple(skipped_keys),
                    stale_pairs=tuple(stale_pairs),
                    orders_executed=orders_executed,
                    risk_rejects=risk_rejects,
                    lifecycle_actions=lifecycle_actions,
                    dry_run_intents=dry_run_intents,
                )

            feed_stale, spec = self._poll_pair_with_freshness(pair, pair_now)
            if feed_stale and not is_fx_market_closed_utc(pair_now):
                stale_pairs.append(pair)

            did_eval, did_skip, ex, rj, lc, dry, outcome_str, primary_reason = (
                self._evaluate_pair_mode_detail(
                    pair,
                    mode,
                    eval_close,
                    pair_now,
                    spec,
                    feed_stale=feed_stale,
                )
            )
            if did_eval:
                evaluated_keys.append(state_key(pair, mode))
            if did_skip:
                skipped_keys.append(state_key(pair, mode))
            orders_executed += ex
            risk_rejects += rj
            lifecycle_actions += lc
            dry_run_intents += dry

            scan_ts = _require_utc(self._clock_fn(), "clock_fn()")
            self._emit_console(
                f"SCAN {pair} [{mode}] bar={bar_hhmm} -> {outcome_str}",
                ts_utc=scan_ts,
            )
            self._event_logger.log(
                "SWEEP_TICK",
                pair=pair,
                mode=mode,
                ts_utc=scan_ts,
                details={
                    "bar_close_utc": eval_close.isoformat(),
                    "bar_hhmm": bar_hhmm,
                    "outcome": outcome_str,
                    "reason": primary_reason,
                    "evaluated": did_eval,
                    "already_evaluated": did_skip,
                    "feed_stale": feed_stale,
                    "pair_index": idx + 1,
                    "total_pairs": len(self._pairs),
                },
            )

            if (
                idx + 1 < len(self._pairs)
                and self._runner_config.pair_delay_seconds > 0.0
            ):
                if not self._sleep_chunked(self._runner_config.pair_delay_seconds):
                    store.save(self._state)
                    self._emit_console(
                        f"SWEEP ABORTED mode={mode} reason=KILL_SWITCH",
                        ts_utc=_require_utc(self._clock_fn(), "clock_fn()"),
                    )
                    return StepResult(
                        bar_close_utc=eval_close,
                        stopped=True,
                        kill_switch_triggered=True,
                        evaluated_keys=tuple(evaluated_keys),
                        skipped_idempotent_keys=tuple(skipped_keys),
                        stale_pairs=tuple(stale_pairs),
                        orders_executed=orders_executed,
                        risk_rejects=risk_rejects,
                        lifecycle_actions=lifecycle_actions,
                        dry_run_intents=dry_run_intents,
                    )

        store.save(self._state)
        sweep_done_ts = _require_utc(self._clock_fn(), "clock_fn()")
        stagger_sec = max(0.0, float(self._runner_config.mode_stagger_seconds))
        min_next_start = sweep_done_ts + timedelta(seconds=stagger_sec)
        next_in_seconds: dict[str, int] = {}
        for active_m in self._active_modes:
            if active_m == mode:
                if self._runner_config.align_to_bar_close:
                    next_m_due = self._next_due_for_mode(active_m, sweep_done_ts)
                    rem_sec = max(0.0, (next_m_due - sweep_done_ts).total_seconds())
                else:
                    rem_sec = float(self._interval_for_mode(active_m))
            else:
                other_due = self._next_due.get(active_m)
                if self._runner_config.align_to_bar_close:
                    eff_due = (
                        self._next_due_for_mode(active_m, sweep_done_ts)
                        if other_due is None
                        else other_due
                    )
                else:
                    eff_due = (
                        min_next_start
                        if other_due is None
                        else (other_due if other_due >= min_next_start else min_next_start)
                    )
                rem_sec = max(0.0, (eff_due - sweep_done_ts).total_seconds())
            next_in_seconds[active_m] = max(0, int(round(rem_sec)))

        next_clause = ", ".join(
            f"next {active_m} in {next_in_seconds[active_m]}s"
            for active_m in self._active_modes
        )
        checked_count = len(evaluated_keys) + len(skipped_keys)
        extra_bits: list[str] = []
        if skipped_keys:
            extra_bits.append(f"skipped={len(skipped_keys)}")
        if lifecycle_actions:
            extra_bits.append(f"cancels={lifecycle_actions}")
        extra_suffix = f" {' '.join(extra_bits)}" if extra_bits else ""
        self._emit_console(
            f"SWEEP DONE mode={mode} evaluated={checked_count} orders={orders_executed} rejects={risk_rejects}{extra_suffix} | {next_clause}",
            ts_utc=sweep_done_ts,
        )
        self._event_logger.log(
            "SWEEP_DONE",
            mode=mode,
            ts_utc=sweep_done_ts,
            details={
                "bar_close_utc": eval_close.isoformat(),
                "bar_hhmm": bar_hhmm,
                "evaluated": checked_count,
                "new_evaluations": len(evaluated_keys),
                "skipped": len(skipped_keys),
                "pairs_total": len(self._pairs),
                "orders": orders_executed,
                "rejects": risk_rejects,
                "lifecycle_actions": lifecycle_actions,
                "dry_run_intents": dry_run_intents,
                "stale_pairs": list(stale_pairs),
                "next_in_seconds": next_in_seconds,
            },
        )
        return StepResult(
            bar_close_utc=eval_close,
            stopped=False,
            kill_switch_triggered=False,
            evaluated_keys=tuple(evaluated_keys),
            skipped_idempotent_keys=tuple(skipped_keys),
            stale_pairs=tuple(stale_pairs),
            orders_executed=orders_executed,
            risk_rejects=risk_rejects,
            lifecycle_actions=lifecycle_actions,
            dry_run_intents=dry_run_intents,
        )

    def _next_aligned_close_utc(self, now_utc: datetime) -> datetime:
        active_tfs = [
            int(self._effective_config[mode]["decision_tf_min"])
            for mode in self._active_modes
        ]
        return min(next_decision_close_utc(now_utc, tf) for tf in active_tfs)

    def _latest_aligned_close_utc(self, now_utc: datetime) -> datetime:
        active_tfs = [
            int(self._effective_config[mode]["decision_tf_min"])
            for mode in self._active_modes
        ]
        return max(_latest_decision_close_utc(now_utc, tf) for tf in active_tfs)

    def _recover_from_wake(self, wake_now_utc: datetime) -> None:
        self._event_logger.log(
            "WAKE_RECOVERY",
            ts_utc=wake_now_utc,
            details={"pairs": list(self._pairs)},
        )
        reconnect_fn = getattr(self._mt5, "reconnect", None)
        if reconnect_fn is not None:
            reconnect_fn()
        else:
            self._mt5.disconnect()
            self._mt5.connect()

        if self._check_app_guard_for_sweep(wake_now_utc) and self._state is not None:
            self._reconcile_and_roll(wake_now_utc)
            self._ensure_state_store().save(self._state)

        for pair in self._pairs:
            try:
                self._feed.poll(pair, now_utc=wake_now_utc)
            except (OandaApiError, requests.RequestException) as exc:
                self._log_error("wake_poll", exc, ts_utc=wake_now_utc, pair=pair)
        self._wake_recovered = True

    def _sleep_chunked(self, duration_seconds: float) -> bool:
        remaining = float(duration_seconds)
        while remaining > 0.0:
            now_before = _require_utc(self._clock_fn(), "clock_fn()")
            if self._check_kill_switch(now_before):
                return False
            chunk = min(self._poll_interval_seconds, remaining)
            self._sleep_fn(chunk)
            now_after = _require_utc(self._clock_fn(), "clock_fn()")
            elapsed = (now_after - now_before).total_seconds()
            if elapsed - chunk > WAKE_JUMP_THRESHOLD_SECONDS:
                self._recover_from_wake(now_after)
                return True
            remaining -= chunk
        return True

    def _wait_until_or_kill(self, wake_target_utc: datetime) -> bool:
        while True:
            now = _require_utc(self._clock_fn(), "clock_fn()")
            if self._check_kill_switch(now):
                return False

            if now >= wake_target_utc:
                return True

            remaining = (wake_target_utc - now).total_seconds()
            chunk = min(self._poll_interval_seconds, remaining)
            self._sleep_fn(chunk)
            now_after = _require_utc(self._clock_fn(), "clock_fn()")
            elapsed = (now_after - now).total_seconds()
            if elapsed - chunk > WAKE_JUMP_THRESHOLD_SECONDS:
                self._recover_from_wake(now_after)
                return True

    @staticmethod
    def _is_fatal_safety_error(exc: Exception) -> bool:
        if not isinstance(exc, Mt5SafetyError):
            return False
        msg = str(exc).lower()
        return "demo account required" in msg or "login mismatch" in msg

    def _interval_for_mode(self, mode: Mode) -> float:
        return (
            self._runner_config.scalp_interval_seconds
            if mode == "scalp"
            else self._runner_config.swing_interval_seconds
        )

    def _next_due_for_mode(self, mode: Mode, now_utc: datetime) -> datetime:
        if self._runner_config.align_to_bar_close:
            tf_min = int(self._effective_config[mode]["decision_tf_min"])
            return next_aligned_sweep_utc(now_utc, mode, tf_min)
        return now_utc + timedelta(seconds=self._interval_for_mode(mode))

    def run_forever(self) -> RunSummary:
        """Acquire instance lock, run startup, and execute paced sweeps until stop/interrupt."""
        try:
            self._lock.acquire()
        except RunnerAlreadyRunningError as exc:
            now = _require_utc(self._clock_fn(), "clock_fn()")
            safe_msg = redact_secrets(str(exc), self._secrets)
            self._event_logger.log(
                "ALREADY_RUNNING",
                ts_utc=now,
                details={
                    "lock_path": str(self._runner_config.lock_path),
                    "message": safe_msg,
                },
            )
            return RunSummary(
                cycles_executed=0,
                shutdown_reason="already_running",
                kill_switch_triggered=False,
            )

        cycles_executed = 0
        shutdown_reason = "completed"

        try:
            if self._state is None:
                self.startup()

            if self._runner_config.once:
                now = _require_utc(self._clock_fn(), "clock_fn()")
                if self._check_kill_switch(now):
                    shutdown_reason = "kill_switch"
                else:
                    for idx, mode in enumerate(self._active_modes):
                        if (
                            idx > 0
                            and self._runner_config.mode_stagger_seconds > 0.0
                        ):
                            if not self._sleep_chunked(
                                self._runner_config.mode_stagger_seconds
                            ):
                                shutdown_reason = "kill_switch"
                                break
                        sweep_now = _require_utc(self._clock_fn(), "clock_fn()")
                        step_res = self.run_mode_sweep(mode, sweep_now)
                        cycles_executed += 1
                        if step_res.kill_switch_triggered:
                            shutdown_reason = "kill_switch"
                            break
                    else:
                        shutdown_reason = "once"
            else:
                init_now = _require_utc(self._clock_fn(), "clock_fn()")
                next_due: dict[Mode, datetime] = {
                    m: (
                        self._next_due_for_mode(m, init_now)
                        if self._runner_config.align_to_bar_close
                        else init_now
                    )
                    for m in self._active_modes
                }
                self._next_due = next_due
                last_sweep_end_utc: datetime | None = None
                stagger_delta = timedelta(
                    seconds=self._runner_config.mode_stagger_seconds
                )

                while True:
                    if (
                        self._runner_config.max_cycles is not None
                        and cycles_executed >= self._runner_config.max_cycles
                    ):
                        shutdown_reason = "max_cycles"
                        break

                    now = _require_utc(self._clock_fn(), "clock_fn()")
                    if self._check_kill_switch(now):
                        shutdown_reason = "kill_switch"
                        break

                    min_next_start = (
                        last_sweep_end_utc + stagger_delta
                        if (
                            not self._runner_config.align_to_bar_close
                            and last_sweep_end_utc is not None
                            and self._runner_config.mode_stagger_seconds > 0.0
                        )
                        else now
                    )
                    effective_due: dict[Mode, datetime] = {
                        m: (due if due >= min_next_start else min_next_start)
                        for m, due in next_due.items()
                    }
                    chosen_mode = min(
                        self._active_modes,
                        key=lambda m: (effective_due[m], _MODE_ORDER.index(m)),
                    )
                    wake_target = effective_due[chosen_mode]

                    if not self._wait_until_or_kill(wake_target):
                        shutdown_reason = "kill_switch"
                        break

                    if self._wake_recovered:
                        self._wake_recovered = False
                        wake_now = _require_utc(self._clock_fn(), "clock_fn()")
                        next_due = {
                            m: (
                                self._next_due_for_mode(m, wake_now)
                                if self._runner_config.align_to_bar_close
                                else wake_now
                            )
                            for m in self._active_modes
                        }
                        self._next_due = next_due
                        last_sweep_end_utc = None
                        continue

                    self._next_due = next_due
                    sweep_start = _require_utc(self._clock_fn(), "clock_fn()")
                    try:
                        step_res = self.run_mode_sweep(chosen_mode, sweep_start)
                        cycles_executed += 1
                        sweep_end = _require_utc(self._clock_fn(), "clock_fn()")
                        last_sweep_end_utc = sweep_end
                        next_due[chosen_mode] = self._next_due_for_mode(
                            chosen_mode, sweep_end
                        )
                        self._next_due = next_due
                        if step_res.kill_switch_triggered:
                            shutdown_reason = "kill_switch"
                            break
                    except KeyboardInterrupt:
                        raise
                    except Exception as exc:
                        cycles_executed += 1
                        err_ts = _require_utc(self._clock_fn(), "clock_fn()")
                        last_sweep_end_utc = err_ts
                        next_due[chosen_mode] = self._next_due_for_mode(
                            chosen_mode, err_ts
                        )
                        self._next_due = next_due
                        self._log_error("step", exc, ts_utc=err_ts, mode=chosen_mode)
                        if self._is_fatal_safety_error(exc):
                            shutdown_reason = "fatal_safety_error"
                            raise
        except KeyboardInterrupt:
            shutdown_reason = "keyboard_interrupt"
        finally:
            try:
                shutdown_ts = _require_utc(self._clock_fn(), "clock_fn()")
                self._event_logger.log(
                    "SHUTDOWN",
                    ts_utc=shutdown_ts,
                    details={
                        "reason": shutdown_reason,
                        "cycles_executed": cycles_executed,
                        "kill_switch_triggered": self._stop_requested,
                    },
                )
            except Exception as exc:
                LOGGER.error(
                    "Failed to write SHUTDOWN event (%s): %s",
                    type(exc).__name__,
                    redact_secrets(str(exc), self._secrets),
                )
            self._mt5.disconnect()
            if self._owns_feed:
                self._feed.close()
            self._lock.release()

        return RunSummary(
            cycles_executed=cycles_executed,
            shutdown_reason=shutdown_reason,
            kill_switch_triggered=self._stop_requested,
        )


def build_arg_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for ``execution/runner.py``."""
    parser = argparse.ArgumentParser(
        description="ADAM V7 unified live/demo runner and JSONL telemetry daemon."
    )
    parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG_PATH),
        help="Path to strategy YAML configuration (default: config.yaml).",
    )
    parser.add_argument(
        "--pairs",
        default=None,
        help="Optional pair preset ('major12') or comma-separated list (e.g. EUR_USD,GBP_USD).",
    )
    parser.add_argument(
        "--mode",
        choices=("swing", "scalp", "both"),
        default="swing",
        help="Execution mode override in memory without mutating config.yaml (default: swing).",
    )
    parser.add_argument(
        "--state-path",
        default=None,
        help="Optional path to RuntimeState JSON (default: state/runtime_state_<login>.json).",
    )
    parser.add_argument(
        "--journal-path",
        default=str(DEFAULT_JOURNAL_PATH),
        help="Path to append-only JSONL telemetry log (default: logs/live_events.jsonl).",
    )
    parser.add_argument(
        "--kill-switch-path",
        default=str(DEFAULT_KILL_SWITCH_PATH),
        help="Path to KILL_SWITCH guard file (default: state/KILL_SWITCH).",
    )
    parser.add_argument(
        "--lock-path",
        default=str(DEFAULT_LOCK_PATH),
        help="Path to single-instance PID lockfile (default: state/runner.lock).",
    )
    parser.add_argument(
        "--local-data-dir",
        default=str(DEFAULT_LOCAL_DATA_DIR),
        help="Local OANDA M1 cache root for bootstrap seeding (default: data/oanda).",
    )
    parser.add_argument(
        "--settle-seconds",
        type=float,
        default=DEFAULT_SETTLE_SECONDS,
        help="Seconds to wait after UTC bar close before polling OANDA (default: 2.0).",
    )
    parser.add_argument(
        "--pair-delay-seconds",
        type=float,
        default=DEFAULT_PAIR_DELAY_SECONDS,
        help="Seconds to rest between sequential pairs during bootstrap and sweeps (default: 0.5).",
    )
    parser.add_argument(
        "--scalp-interval-seconds",
        type=float,
        default=DEFAULT_SCALP_INTERVAL_SECONDS,
        help="Seconds between Scalp (M5/M15) sweeps when --no-align-to-bar-close is set (default: 120.0).",
    )
    parser.add_argument(
        "--swing-interval-seconds",
        type=float,
        default=DEFAULT_SWING_INTERVAL_SECONDS,
        help="Seconds between Swing (M15/H4) sweeps when --no-align-to-bar-close is set (default: 300.0).",
    )
    parser.add_argument(
        "--mode-stagger-seconds",
        type=float,
        default=DEFAULT_MODE_STAGGER_SECONDS,
        help="Minimum gap in seconds between Scalp and Swing sweeps when --no-align-to-bar-close is set (default: 15.0).",
    )
    parser.add_argument(
        "--align-to-bar-close",
        dest="align_to_bar_close",
        action="store_true",
        default=DEFAULT_ALIGN_TO_BAR_CLOSE,
        help="Schedule Scalp at M5+4s and Swing at M15+18s UTC bar closes (default: enabled).",
    )
    parser.add_argument(
        "--no-align-to-bar-close",
        dest="align_to_bar_close",
        action="store_false",
        help="Use legacy interval/stagger scheduling instead of bar-close clock sync.",
    )
    parser.add_argument(
        "--max-scalp-signal-age-seconds",
        type=float,
        default=DEFAULT_MAX_SCALP_SIGNAL_AGE_SECONDS,
        help="Abort Market Scalp entries older than this age in seconds (default: 60.0).",
    )
    parser.add_argument(
        "--max-swing-signal-age-seconds",
        type=float,
        default=DEFAULT_MAX_SWING_SIGNAL_AGE_SECONDS,
        help="Abort Market Swing entries older than this age in seconds (default: 120.0).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Run feed/core/risk/MT5 reads and log intended actions without order_send.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        default=False,
        help="Run a single startup + evaluation cycle and exit cleanly.",
    )
    parser.add_argument(
        "--max-cycles",
        type=int,
        default=None,
        help="Optional cap on bar-close cycles for bounded soak runs.",
    )
    parser.add_argument(
        "--allow-real",
        action="store_true",
        default=False,
        help="Allow non-demo MT5 accounts (default False: locked to Demo trade_mode==0).",
    )
    return parser


def parse_args(argv: Sequence[str] | None = None) -> RunnerConfig:
    """Parse CLI arguments into a validated ``RunnerConfig``."""
    ns = build_arg_parser().parse_args(list(argv) if argv is not None else None)
    pairs = _parse_pairs_list(ns.pairs) if ns.pairs is not None else None
    return RunnerConfig(
        config_path=Path(ns.config),
        pairs=pairs,
        mode=ns.mode,
        state_path=Path(ns.state_path) if ns.state_path is not None else None,
        journal_path=Path(ns.journal_path),
        kill_switch_path=Path(ns.kill_switch_path),
        lock_path=Path(ns.lock_path),
        local_data_dir=Path(ns.local_data_dir),
        settle_seconds=ns.settle_seconds,
        pair_delay_seconds=ns.pair_delay_seconds,
        scalp_interval_seconds=ns.scalp_interval_seconds,
        swing_interval_seconds=ns.swing_interval_seconds,
        mode_stagger_seconds=ns.mode_stagger_seconds,
        align_to_bar_close=bool(ns.align_to_bar_close),
        max_scalp_signal_age_seconds=ns.max_scalp_signal_age_seconds,
        max_swing_signal_age_seconds=ns.max_swing_signal_age_seconds,
        dry_run=bool(ns.dry_run),
        once=bool(ns.once),
        max_cycles=ns.max_cycles,
        allow_real=bool(ns.allow_real),
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    mt5_backend: Mt5Backend | None = None,
    mt5_config: Mt5Config | None = None,
    oanda_config: OandaConfig | None = None,
    oanda_session: Any | None = None,
    clock_fn: Callable[[], datetime] = _utc_now,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int:
    """CLI entry point returning POSIX exit code 0 on clean shutdown."""
    runner_config = parse_args(argv)
    runner = LiveRunner(
        runner_config,
        mt5_backend=mt5_backend,
        mt5_config=mt5_config,
        oanda_config=oanda_config,
        oanda_session=oanda_session,
        clock_fn=clock_fn,
        sleep_fn=sleep_fn,
    )
    runner.run_forever()
    return 0


__all__ = [
    "DEFAULT_ALIGN_TO_BAR_CLOSE",
    "DEFAULT_CONFIG_PATH",
    "DEFAULT_JOURNAL_PATH",
    "DEFAULT_KILL_SWITCH_PATH",
    "DEFAULT_LOCAL_DATA_DIR",
    "DEFAULT_LOCK_PATH",
    "DEFAULT_MAX_SCALP_SIGNAL_AGE_SECONDS",
    "DEFAULT_MAX_SWING_SIGNAL_AGE_SECONDS",
    "DEFAULT_MIN_SIGNAL_AGE_SECONDS",
    "DEFAULT_MODE_STAGGER_SECONDS",
    "DEFAULT_PAIR_DELAY_SECONDS",
    "DEFAULT_POLL_INTERVAL_SECONDS",
    "DEFAULT_SCALP_ALIGN_OFFSET_SECONDS",
    "DEFAULT_SCALP_INTERVAL_SECONDS",
    "DEFAULT_SETTLE_SECONDS",
    "DEFAULT_STATE_PATH",
    "DEFAULT_SWING_ALIGN_OFFSET_SECONDS",
    "DEFAULT_SWING_INTERVAL_SECONDS",
    "MAJOR_12_PAIRS",
    "VALID_EVENTS",
    "WAKE_JUMP_THRESHOLD_SECONDS",
    "EventLogger",
    "LiveRunner",
    "RunSummary",
    "RunnerAlreadyRunningError",
    "RunnerConfig",
    "RunnerLock",
    "RunnerMode",
    "StepResult",
    "build_arg_parser",
    "build_effective_config",
    "main",
    "next_aligned_sweep_utc",
    "parse_args",
    "redact_secrets",
]

if __name__ == "__main__":
    raise SystemExit(main())
