"""Unified live/demo trading runner and structured JSONL telemetry for ADAM V7."""

from __future__ import annotations

import argparse
import copy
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
    ExecutionResult,
    Mt5Backend,
    Mt5Config,
    Mt5SafetyError,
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
from execution.oanda_download import OandaApiError, OandaConfig, load_oanda_config, validate_pair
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

DEFAULT_STATE_PATH = Path("state/runtime_state.json")
DEFAULT_JOURNAL_PATH = Path("logs/live_events.jsonl")
DEFAULT_KILL_SWITCH_PATH = Path("state/KILL_SWITCH")
DEFAULT_LOCAL_DATA_DIR = Path("data/oanda")
DEFAULT_SETTLE_SECONDS: float = 2.0
DEFAULT_POLL_INTERVAL_SECONDS: float = 1.0

RunnerMode = Literal["swing", "scalp", "both"]
_ZERO_OFFSET = timedelta(0)
_MODE_ORDER: tuple[Mode, ...] = ("scalp", "swing")

VALID_EVENTS: frozenset[str] = frozenset(
    {
        "STARTUP",
        "RECONCILE",
        "BAR_EVAL",
        "LIFECYCLE_ACTION",
        "RISK_REJECT",
        "ORDER_EXEC",
        "STALE_FEED",
        "WEEKEND_FLAT",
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
        pair = validate_pair(item)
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
    state_path: Path = DEFAULT_STATE_PATH
    journal_path: Path = DEFAULT_JOURNAL_PATH
    kill_switch_path: Path = DEFAULT_KILL_SWITCH_PATH
    local_data_dir: Path = DEFAULT_LOCAL_DATA_DIR
    settle_seconds: float = DEFAULT_SETTLE_SECONDS
    dry_run: bool = False
    once: bool = False
    max_cycles: int | None = None
    allow_real: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "config_path", _coerce_path(self.config_path, "config_path")
        )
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
            self, "local_data_dir", _coerce_path(self.local_data_dir, "local_data_dir")
        )
        if self.pairs is not None:
            object.__setattr__(self, "pairs", _parse_pairs_list(self.pairs))
        if self.mode not in ("swing", "scalp", "both"):
            raise ValueError(
                f"mode must be 'swing', 'scalp', or 'both', got {self.mode!r}"
            )
        object.__setattr__(
            self,
            "settle_seconds",
            _require_non_negative_finite(self.settle_seconds, "settle_seconds"),
        )
        if self.max_cycles is not None:
            _require_positive_int(self.max_cycles, "max_cycles")
        for flag_name, flag_val in (
            ("dry_run", self.dry_run),
            ("once", self.once),
            ("allow_real", self.allow_real),
        ):
            if not isinstance(flag_val, bool):
                raise TypeError(f"{flag_name} must be a bool, got {type(flag_val).__name__}")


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
        entry=exec_res.entry_price if exec_res.entry_price is not None else plan.entry,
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
        self._effective_config, self._pairs = build_effective_config(
            raw_strategy_cfg, runner_config
        )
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
        self._state_store = (
            StateStore(
                runner_config.state_path,
                sleep_fn=sleep_fn,
                clock_fn=lambda: clock_fn().timestamp(),
            )
            if state_store is None
            else state_store
        )
        self._event_logger = (
            EventLogger(
                runner_config.journal_path,
                secrets=self._secrets,
                clock_fn=clock_fn,
            )
            if event_logger is None
            else event_logger
        )

        self._state: RuntimeState | None = None
        self._stop_requested = False

    @property
    def runner_config(self) -> RunnerConfig:
        """Return runner CLI/runtime options."""
        return self._runner_config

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

    def startup(self, now_utc: datetime | None = None) -> RuntimeState:
        """Connect MT5, reconcile broker positions/orders, persist state, and bootstrap OANDA."""
        effective_now = _require_utc(
            self._clock_fn() if now_utc is None else now_utc,
            "now_utc",
        )
        self._mt5.connect()

        loaded_state = self._state_store.load(expected_config_hash=self._config_hash)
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
        self._state_store.save(self._state)

        self._event_logger.log(
            "RECONCILE",
            ts_utc=effective_now,
            details=_reconcile_summary_details(report),
        )

        bootstrapped_bars: dict[str, int] = {}
        for pair in self._pairs:
            bars = self._feed.bootstrap(pair, now_utc=effective_now)
            bootstrapped_bars[pair] = len(bars)

        self._event_logger.log(
            "STARTUP",
            ts_utc=effective_now,
            details={
                "pairs": list(self._pairs),
                "mode": self._runner_config.mode,
                "active_modes": list(self._active_modes),
                "dry_run": self._runner_config.dry_run,
                "allow_real": self._runner_config.allow_real,
                "config_hash": self._config_hash,
                "config_hash_changed": config_hash_changed,
                "equity": account.equity,
                "utc_day": self._state.utc_day,
                "utc_day_start_equity": self._state.utc_day_start_equity,
                "bootstrapped_bars": bootstrapped_bars,
            },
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

        for action in actions:
            actions_count += 1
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

        return actions_count

    def _handle_order_plan(
        self,
        pair: str,
        mode: Mode,
        bar_close_utc: datetime,
        plan: OrderPlan,
        snapshot: Snapshot,
        spec: SymbolSpec,
    ) -> tuple[int, int, int]:
        assert self._state is not None
        account = self._fetch_and_roll_account(self._state, bar_close_utc)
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
        eff_idea_id = build_idea_id(plan)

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
            return (0, 1, 0)

        oanda_mid = self._compute_oanda_mid(pair, bar_close_utc, snapshot)
        if self._runner_config.dry_run:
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
                    "stop": plan.stop,
                    "t1": plan.t1,
                    "t2": plan.t2,
                    "lot_t1": risk_res.lot_t1,
                    "lot_t2": risk_res.lot_t2,
                    "risk_pct": risk_res.total_risk_pct,
                    "oanda_mid": oanda_mid,
                    "mt5_mid": mt5_quote.mid,
                    "basis": mt5_quote.mid - oanda_mid,
                    "mt5_spread": mt5_quote.spread,
                    "score_total": plan.score.total,
                },
            )
            return (0, 0, 1)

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
                "entry": exec_res.entry_price if exec_res.entry_price is not None else plan.entry,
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
        return (orders_executed, 0, 0)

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

    def step(self, bar_close_utc: datetime) -> StepResult:
        """Execute one deterministic bar-close evaluation and execution cycle."""
        if self._state is None:
            raise RuntimeError("LiveRunner.startup() must be called before step()")
        clean_close = _require_utc(bar_close_utc, "bar_close_utc")

        if self._check_kill_switch(clean_close):
            return StepResult(
                bar_close_utc=clean_close,
                stopped=True,
                kill_switch_triggered=True,
            )

        broker_positions = self._mt5.get_managed_positions()
        broker_orders = self._mt5.get_managed_orders()
        reconciled_state, report = reconcile_with_broker(
            self._state,
            broker_positions,
            broker_orders,
            clean_close,
            default_mode=self._default_mode,
            magic_base=self._mt5.config.magic_base,
            config=self._effective_config,
        )
        self._state = reconciled_state
        if _report_has_activity(report):
            self._event_logger.log(
                "RECONCILE",
                ts_utc=clean_close,
                details=_reconcile_summary_details(report),
            )
        self._fetch_and_roll_account(self._state, clean_close)

        evaluated_keys: list[str] = []
        skipped_keys: list[str] = []
        stale_pairs: list[str] = []
        orders_executed = 0
        risk_rejects = 0
        lifecycle_actions = 0
        dry_run_intents = 0

        for pair in self._pairs:
            poll_failed = False
            try:
                self._feed.poll(pair, now_utc=clean_close)
            except (OandaApiError, requests.RequestException) as exc:
                poll_failed = True
                self._log_error("feed_poll", exc, ts_utc=clean_close, pair=pair)

            market_closed = is_fx_market_closed_utc(clean_close)
            feed_stale = poll_failed or self._feed.is_stale(pair, now_utc=clean_close)
            if feed_stale and not market_closed:
                stale_pairs.append(pair)
                self._event_logger.log(
                    "STALE_FEED",
                    pair=pair,
                    ts_utc=clean_close,
                    details={
                        "poll_failed": poll_failed,
                        "latest_bar_close_utc": self._feed.latest_bar_close_utc(pair),
                    },
                )

            spec = self._resolve_symbol_spec(pair, allow_default_fallback=feed_stale)

            for mode in self._active_modes:
                tf_min = int(self._effective_config[mode]["decision_tf_min"])
                if not _is_bar_close_aligned(clean_close, tf_min):
                    continue

                s_key = state_key(pair, mode)
                prev_mark = self._state.last_evaluated_bar_close_utc.get(s_key)
                if prev_mark is not None and _parse_iso_utc(prev_mark) >= clean_close:
                    skipped_keys.append(s_key)
                    continue

                prev_brain_state = self._state.brain_states.get(
                    s_key, BrainState.initial()
                )
                has_bars = bool(self._feed.get_bars(pair, now_utc=clean_close))
                decision: Decision | None = None

                if not feed_stale and has_bars:
                    snapshot = self._feed.build_snapshot(
                        pair,
                        mode,
                        now_utc=clean_close,
                        tick_size=spec.tick_size,
                        pip_size=spec.pip_size,
                    )
                    decision, next_brain_state = brain.evaluate(
                        snapshot, prev_brain_state, self._effective_config
                    )
                    self._state.brain_states[s_key] = next_brain_state
                    self._log_bar_eval(pair, mode, clean_close, decision, next_brain_state)
                    lc_snapshot = snapshot
                else:
                    next_brain_state = prev_brain_state
                    lc_snapshot = self._build_lifecycle_snapshot(
                        pair, mode, clean_close, spec, has_bars=has_bars
                    )

                lifecycle_actions += self._handle_lifecycle_exits(
                    pair, mode, clean_close, lc_snapshot, next_brain_state
                )

                if isinstance(decision, OrderPlan):
                    executed, rejected, dry = self._handle_order_plan(
                        pair, mode, clean_close, decision, lc_snapshot, spec
                    )
                    orders_executed += executed
                    risk_rejects += rejected
                    dry_run_intents += dry

                self._state.last_evaluated_bar_close_utc[s_key] = clean_close.isoformat()
                evaluated_keys.append(s_key)

        self._state_store.save(self._state)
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

    def _wait_until_or_kill(self, wake_target_utc: datetime) -> bool:
        while True:
            now = _require_utc(self._clock_fn(), "clock_fn()")
            if self._check_kill_switch(now):
                return False

            if now >= wake_target_utc:
                return True

            remaining = (wake_target_utc - now).total_seconds()
            self._sleep_fn(min(self._poll_interval_seconds, remaining))

    @staticmethod
    def _is_fatal_safety_error(exc: Exception) -> bool:
        if not isinstance(exc, Mt5SafetyError):
            return False
        msg = str(exc).lower()
        return "demo account required" in msg or "login mismatch" in msg

    def run_forever(self) -> RunSummary:
        """Run startup and loop bar-close cycles until kill-switch, cap, or interrupt."""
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
                    bar_close = self._latest_aligned_close_utc(now)
                    step_res = self.step(bar_close)
                    cycles_executed += 1
                    shutdown_reason = (
                        "kill_switch" if step_res.kill_switch_triggered else "once"
                    )
            else:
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

                    target_close = self._next_aligned_close_utc(now)
                    wake_target = target_close + timedelta(
                        seconds=self._runner_config.settle_seconds
                    )

                    if not self._wait_until_or_kill(wake_target):
                        shutdown_reason = "kill_switch"
                        break

                    try:
                        step_res = self.step(target_close)
                        cycles_executed += 1
                        if step_res.kill_switch_triggered:
                            shutdown_reason = "kill_switch"
                            break
                    except KeyboardInterrupt:
                        raise
                    except Exception as exc:
                        cycles_executed += 1
                        err_ts = _require_utc(self._clock_fn(), "clock_fn()")
                        self._log_error("step", exc, ts_utc=err_ts)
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
        help="Optional comma-separated pair list (e.g. EUR_USD,GBP_USD).",
    )
    parser.add_argument(
        "--mode",
        choices=("swing", "scalp", "both"),
        default="swing",
        help="Execution mode override in memory without mutating config.yaml (default: swing).",
    )
    parser.add_argument(
        "--state-path",
        default=str(DEFAULT_STATE_PATH),
        help="Path to atomic RuntimeState JSON file (default: state/runtime_state.json).",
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
        state_path=Path(ns.state_path),
        journal_path=Path(ns.journal_path),
        kill_switch_path=Path(ns.kill_switch_path),
        local_data_dir=Path(ns.local_data_dir),
        settle_seconds=ns.settle_seconds,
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
    "DEFAULT_CONFIG_PATH",
    "DEFAULT_JOURNAL_PATH",
    "DEFAULT_KILL_SWITCH_PATH",
    "DEFAULT_LOCAL_DATA_DIR",
    "DEFAULT_POLL_INTERVAL_SECONDS",
    "DEFAULT_SETTLE_SECONDS",
    "DEFAULT_STATE_PATH",
    "VALID_EVENTS",
    "EventLogger",
    "LiveRunner",
    "RunSummary",
    "RunnerConfig",
    "RunnerMode",
    "StepResult",
    "build_arg_parser",
    "build_effective_config",
    "main",
    "parse_args",
    "redact_secrets",
]

if __name__ == "__main__":
    raise SystemExit(main())
