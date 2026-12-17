"""Pure read-only ADAM V7 telemetry adapter mapping runtime state and JSONL events."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import threading
import time
from typing import Any

import requests

from core.lifecycle import is_weekend_flat_utc
from dashboard.auth import _read_dotenv_value, redact_secrets
from execution.oanda_client import is_fx_market_closed_utc
from execution.oanda_download import OANDA_URLS
from execution.runner import MAJOR_12_PAIRS

DEFAULT_SCALP_INTERVAL_SEC = 120.0
DEFAULT_SWING_INTERVAL_SEC = 300.0
DEFAULT_MODE_STAGGER_SEC = 15.0
DEFAULT_PAIR_DELAY_SEC = 3.0


def _read_oanda_credentials(project_root: Path) -> tuple[str, str, str]:
    api_key = os.environ.get("OANDA_API_KEY", "").strip()
    account_id = os.environ.get("OANDA_ACCOUNT_ID", "").strip()
    env_name = os.environ.get("OANDA_ENV", "").strip().lower()
    env_path = project_root / ".env"
    if (not api_key or not account_id or not env_name) and env_path.exists():
        try:
            for raw_line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                ln = raw_line.strip()
                if not ln or ln.startswith("#") or "=" not in ln:
                    continue
                k, v = ln.split("=", 1)
                val = v.strip().strip('"').strip("'")
                kk = k.strip()
                if kk == "OANDA_API_KEY" and not api_key:
                    api_key = val
                elif kk == "OANDA_ACCOUNT_ID" and not account_id:
                    account_id = val
                elif kk == "OANDA_ENV" and not env_name:
                    env_name = val.lower()
        except OSError:
            pass
    if not env_name:
        env_name = _read_dotenv_value("OANDA_ENV").lower() or "practice"
    if env_name not in OANDA_URLS:
        env_name = "practice"
    if not api_key:
        api_key = _read_dotenv_value("OANDA_API_KEY")
    if not account_id:
        account_id = _read_dotenv_value("OANDA_ACCOUNT_ID")
    return api_key, account_id, env_name


class OandaLivePriceCache:
    """Thread-safe persistent-session OANDA live pricing cache for dashboard ticks."""

    def __init__(
        self,
        *,
        fetcher: Callable[[tuple[str, ...]], Mapping[str, Any]] | None = None,
        min_refresh_sec: float = 0.9,
        project_root: Path | None = None,
    ) -> None:
        self._fetcher = fetcher
        self._min_refresh_sec = max(0.0, float(min_refresh_sec))
        self._project_root = (
            Path(project_root) if project_root is not None else Path(__file__).resolve().parent.parent
        )
        self._cache_lock = threading.RLock()
        self._fetch_lock = threading.Lock()
        self._session: requests.Session | None = None
        self._prices: dict[str, dict[str, Any]] = {}
        self._last_fetch_mono: float = 0.0
        self._last_error: str = ""

    def _fetch_from_oanda(self, pairs: tuple[str, ...]) -> dict[str, dict[str, Any]]:
        if not pairs:
            return {}
        api_key, account_id, env_name = _read_oanda_credentials(self._project_root)
        if not api_key or not account_id:
            return {}
        if self._session is None:
            sess = requests.Session()
            sess.headers.update(
                {
                    "Authorization": f"Bearer {api_key}",
                    "Accept": "application/json",
                }
            )
            self._session = sess
        base_url = OANDA_URLS[env_name]  # type: ignore[index]
        url = f"{base_url}/v3/accounts/{account_id}/pricing"
        resp = self._session.get(
            url,
            params={"instruments": ",".join(pairs)},
            timeout=(3.0, 5.0),
        )
        resp.raise_for_status()
        payload = resp.json()
        out: dict[str, dict[str, Any]] = {}
        for item in payload.get("prices") or []:
            if not isinstance(item, Mapping):
                continue
            pair = str(item.get("instrument") or "").strip().upper()
            if not pair:
                continue
            bids = item.get("bids") or []
            asks = item.get("asks") or []
            try:
                bid_raw = item.get("closeoutBid") or (bids[0].get("price") if bids else None)
                ask_raw = item.get("closeoutAsk") or (asks[0].get("price") if asks else None)
                if bid_raw is None or ask_raw is None:
                    continue
                bid = float(bid_raw)
                ask = float(ask_raw)
            except (TypeError, ValueError, KeyError, IndexError):
                continue
            digits, pip_size = _pair_digits_and_pip(pair)
            mid = round((bid + ask) * 0.5, digits + 1)
            spread_pips = round(max(0.0, (ask - bid) / pip_size), 2)
            out[pair] = {
                "bid": round(bid, digits),
                "ask": round(ask, digits),
                "mid": mid,
                "spread_pips": spread_pips,
                "tradeable": bool(item.get("tradeable", True)),
                "ts": str(item.get("time") or payload.get("time") or ""),
            }
        return out

    def get_cached_prices(self) -> dict[str, dict[str, Any]]:
        with self._cache_lock:
            return {k: dict(v) for k, v in self._prices.items()}

    def refresh(self, pairs: tuple[str, ...], *, force: bool = False) -> dict[str, dict[str, Any]]:
        clean_pairs = tuple(dict.fromkeys(str(p).strip().upper() for p in pairs if p))
        if not clean_pairs:
            return self.get_cached_prices()
        now_m = time.monotonic()
        with self._cache_lock:
            has_all = all(p in self._prices for p in clean_pairs)
            if not force and has_all and (now_m - self._last_fetch_mono) < self._min_refresh_sec:
                return {k: dict(v) for k, v in self._prices.items()}
        with self._fetch_lock:
            now_m2 = time.monotonic()
            with self._cache_lock:
                has_all2 = all(p in self._prices for p in clean_pairs)
                if not force and has_all2 and (now_m2 - self._last_fetch_mono) < self._min_refresh_sec:
                    return {k: dict(v) for k, v in self._prices.items()}
            try:
                fetched = (
                    self._fetcher(clean_pairs)
                    if self._fetcher is not None
                    else self._fetch_from_oanda(clean_pairs)
                )
            except Exception as exc:
                with self._cache_lock:
                    self._last_error = str(redact_secrets(type(exc).__name__))
                    self._last_fetch_mono = time.monotonic()
                    return {k: dict(v) for k, v in self._prices.items()}
            with self._cache_lock:
                for p, row in (fetched or {}).items():
                    if isinstance(row, Mapping):
                        self._prices[str(p).upper()] = dict(row)
                self._last_fetch_mono = time.monotonic()
                self._last_error = ""
                return {k: dict(v) for k, v in self._prices.items()}

    def get_prices(self, pairs: tuple[str, ...]) -> dict[str, dict[str, Any]]:
        return self.refresh(pairs, force=(self._min_refresh_sec == 0.0))

    def close(self) -> None:
        if self._session is not None:
            try:
                self._session.close()
            except Exception:
                pass
            self._session = None


def _read_dotenv_nonsecret(project_root: Path, key: str, default: str = "") -> str:
    env_val = os.environ.get(key, "").strip()
    if env_val:
        return env_val
    if key not in {"MT5_DEMO_LOGIN", "MT5_SERVER", "OANDA_ENV"}:
        return default
    env_path = project_root / ".env"
    if not env_path.exists():
        return default
    try:
        for raw_line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            ln = raw_line.strip()
            if not ln or ln.startswith("#") or "=" not in ln:
                continue
            k, v = ln.split("=", 1)
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
    except OSError:
        return default
    return default


def resolve_runtime_state_path(project_root: Path, explicit_path: Path | None = None) -> Path:
    """Locate the active V7 `runtime_state_<login>.json` or default runtime state file."""
    if explicit_path is not None:
        return Path(explicit_path)
    state_dir = project_root / "state"
    login = _read_dotenv_nonsecret(project_root, "MT5_DEMO_LOGIN", "")
    if login:
        candidate = state_dir / f"runtime_state_{login}.json"
        if candidate.exists():
            return candidate
    if state_dir.exists():
        candidates = sorted(
            state_dir.glob("runtime_state_*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if candidates:
            return candidates[0]
    return state_dir / "runtime_state.json"


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return {}
        loaded = json.loads(raw)
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def _parse_iso_utc(ts_str: str | None) -> datetime | None:
    if not ts_str:
        return None
    try:
        dt = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _pair_digits_and_pip(pair: str) -> tuple[int, float]:
    is_jpy = "JPY" in pair.upper()
    return (3 if is_jpy else 5), (0.01 if is_jpy else 0.0001)


def _resolve_universe_pairs(
    cfg: Mapping[str, Any],
    runtime_state: Mapping[str, Any],
    decisions: list[dict[str, Any]],
) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()

    def _add(pair: str) -> None:
        clean = str(pair or "").strip().upper()
        if clean and clean not in seen and clean != "SYSTEM":
            seen.add(clean)
            ordered.append(clean)

    # 1. Latest STARTUP pairs (authoritative for --pairs major12 runs).
    for ev in decisions:
        if ev.get("event") == "STARTUP":
            details = ev.get("details") or {}
            startup_pairs = details.get("pairs")
            if isinstance(startup_pairs, list) and startup_pairs:
                for p in startup_pairs:
                    _add(str(p))
                if ordered:
                    return ordered

    # 2. Keys stored in active brain_states (preserving MAJOR_12_PAIRS ordering first).
    brain_states = runtime_state.get("brain_states") or {}
    if isinstance(brain_states, Mapping) and brain_states:
        bs_pairs = {str(k).split(":", 1)[0].strip().upper() for k in brain_states.keys()}
        for p in MAJOR_12_PAIRS:
            if p in bs_pairs:
                _add(p)
        for p in sorted(bs_pairs):
            _add(p)
        if ordered:
            return ordered

    # 3. Configured pairs from config.yaml (or MAJOR_12_PAIRS fallback).
    cfg_pairs = cfg.get("pairs")
    if isinstance(cfg_pairs, list) and cfg_pairs:
        for p in cfg_pairs:
            _add(str(p))
    for p in MAJOR_12_PAIRS:
        if len(ordered) == 0:
            _add(p)
    return ordered


def _extract_mode_telemetry(
    *,
    pair: str,
    mode: str,
    mode_cfg: Mapping[str, Any],
    threshold: float,
    poc_req: int,
    brain_state: Mapping[str, Any],
    latest_event: Mapping[str, Any] | None,
) -> dict[str, Any]:
    enabled = bool(mode_cfg.get("enabled", True))
    is_frozen = bool(brain_state.get("is_frozen", False))
    poc_history = brain_state.get("poc_history") or []
    poc_maturity = len(poc_history) if isinstance(poc_history, list) else 0
    ref_profile_raw = brain_state.get("ref_profile")
    ref_profile = (
        {
            "val": ref_profile_raw.get("val"),
            "poc": ref_profile_raw.get("poc"),
            "vah": ref_profile_raw.get("vah"),
            "bin_size": ref_profile_raw.get("bin_size"),
            "total_volume": ref_profile_raw.get("total_volume"),
        }
        if isinstance(ref_profile_raw, Mapping)
        else None
    )
    prev_dev_raw = brain_state.get("prev_dev_profile")
    prev_dev_profile = (
        {
            "val": prev_dev_raw.get("val"),
            "poc": prev_dev_raw.get("poc"),
            "vah": prev_dev_raw.get("vah"),
        }
        if isinstance(prev_dev_raw, Mapping)
        else None
    )

    ev = dict(latest_event or {})
    details = dict(ev.get("details") or {}) if isinstance(ev.get("details"), Mapping) else {}
    raw_event_type = str(ev.get("event") or "").upper()
    raw_reason = str(ev.get("reason") or details.get("reason") or "").strip()
    raw_score = ev.get("confluence_score")
    if raw_score is None:
        raw_score = details.get("score_total")
    score = float(raw_score) if isinstance(raw_score, (int, float)) else 0.0

    side_raw = str(details.get("side") or ev.get("direction") or "").lower()
    if side_raw in {"long", "buy"}:
        direction = "BUY"
    elif side_raw in {"short", "sell"}:
        direction = "SELL"
    else:
        direction = "NEUTRAL"

    spread_pips = details.get("spread_pips")
    if spread_pips is None and isinstance(details.get("mt5_spread"), (int, float)):
        _, pip_size = _pair_digits_and_pip(pair)
        spread_pips = round(float(details["mt5_spread"]) / pip_size, 2)

    basis_pips = None
    if isinstance(details.get("basis"), (int, float)):
        _, pip_size = _pair_digits_and_pip(pair)
        basis_pips = round(abs(float(details["basis"])) / pip_size, 2)

    if not enabled:
        stage = "MODE_DISABLED"
        status = "PAUSED"
        verdict = f"{mode.upper()} mode disabled in config"
    elif raw_event_type == "ORDER_EXEC" and str(details.get("status", "")).upper() in {"PLACED", "PARTIAL_FILL"}:
        stage = "MT5_ORDER_FILLED"
        status = "ACCEPTED"
        verdict = f"Order placed ({details.get('setup', 'setup')} @ {details.get('edge', 'va')})"
    elif raw_event_type == "ORDER_EXEC" and details.get("dry_run"):
        stage = "SIGNAL_EMITTED"
        status = "ACCEPTED"
        verdict = f"Dry-run signal ({details.get('setup', 'setup')} @ {details.get('edge', 'va')})"
    elif raw_event_type == "BAR_EVAL" and str(details.get("decision_kind", "")).upper() == "ORDER_PLAN":
        stage = "SIGNAL_EMITTED"
        status = "ACCEPTED"
        verdict = f"OrderPlan score {score:.1f} >= {threshold:.0f}"
    elif raw_event_type == "RISK_REJECT":
        stage = f"RISK_GATE:{raw_reason or 'BLOCKED'}"
        status = "REJECTED"
        verdict = f"Risk blocked: {raw_reason or 'RULE_LIMIT'}"
    elif raw_reason == "NOT_MATURE" or (poc_maturity < poc_req and not raw_reason):
        stage = "WAIT_MATURITY"
        status = "REJECTED"
        verdict = f"POC warmup ({poc_maturity}/{poc_req} bars)"
    elif raw_reason:
        stage = raw_reason
        status = "REJECTED"
        verdict = raw_reason.replace("_", " ").title()
    else:
        stage = "FROZEN_VA" if is_frozen else "DEVELOPING_VA"
        status = "REJECTED"
        verdict = "Awaiting next aligned closed bar"

    bar_close_utc = (
        ev.get("bar_close_utc")
        or details.get("bar_close_utc")
        or brain_state.get("last_bar_utc")
        or ev.get("timestamp_utc")
    )

    score_components = details.get("score_components")
    if not isinstance(score_components, Mapping):
        score_components = {}

    return {
        "mode": mode,
        "enabled": enabled,
        "status": status,
        "stage": stage,
        "verdict": verdict,
        "reason": raw_reason or verdict,
        "score": round(score, 2),
        "threshold": threshold,
        "score_components": {
            "value": score_components.get("value"),
            "poc": score_components.get("poc"),
            "agreement": score_components.get("agreement"),
            "participation": score_components.get("participation"),
            "cost_room": score_components.get("cost_room"),
        },
        "direction": direction,
        "trend": "BULLISH" if direction == "BUY" else ("BEARISH" if direction == "SELL" else "NEUTRAL"),
        "setup": details.get("setup"),
        "edge": details.get("edge"),
        "is_frozen": is_frozen,
        "poc_maturity": poc_maturity,
        "poc_required": poc_req,
        "attempts_val": int(brain_state.get("attempts_val") or 0),
        "attempts_vah": int(brain_state.get("attempts_vah") or 0),
        "outside_displace_count": int(brain_state.get("outside_displace_count") or 0),
        "ref_profile": ref_profile,
        "prev_dev_profile": prev_dev_profile,
        "spread_pips": spread_pips,
        "basis_pips": basis_pips,
        "entry": details.get("entry"),
        "sl": details.get("stop"),
        "tp": details.get("t2") or details.get("t1"),
        "t1": details.get("t1"),
        "t2": details.get("t2"),
        "bar_close_utc": bar_close_utc,
    }


def _next_interval_countdown(last_scan_iso: str | None, interval_sec: float, now_utc: datetime) -> float:
    dt = _parse_iso_utc(last_scan_iso)
    if dt is None:
        return interval_sec
    elapsed = max(0.0, (now_utc - dt).total_seconds())
    rem = interval_sec - elapsed
    while rem <= 0.0 and interval_sec > 0.0:
        rem += interval_sec
    return round(max(0.0, rem), 1)


def _compute_sweep_activity(
    decisions: list[dict[str, Any]],
    pairs: list[str],
    *,
    last_scan_by_mode: Mapping[str, str | None],
) -> dict[str, Any]:
    """Summarize live/latest sequential sweep batch across the configured pairs."""
    total_pairs = len(pairs)
    active_mode: str | None = None
    batch_bar_key: str | None = None
    seen_order: list[str] = []
    seen_set: set[str] = set()

    for ev in decisions:
        ev_type = str(ev.get("event") or "").upper()
        if ev_type == "STARTUP":
            if active_mode is not None:
                break
            continue
        if ev_type != "BAR_EVAL":
            continue
        ev_mode = str(ev.get("mode") or "").upper()
        ev_pair = str(ev.get("pair") or "").upper()
        if ev_mode not in {"SCALP", "SWING"} or not ev_pair or ev_pair == "SYSTEM":
            continue
        details = ev.get("details") if isinstance(ev.get("details"), Mapping) else {}
        bar_key = str(
            ev.get("bar_close_utc")
            or details.get("bar_close_utc")
            or ev.get("timestamp_utc")
            or ""
        )
        if active_mode is None:
            active_mode = ev_mode
            batch_bar_key = bar_key
        elif ev_mode != active_mode or (batch_bar_key and bar_key and bar_key != batch_bar_key):
            break
        if ev_pair not in seen_set:
            seen_set.add(ev_pair)
            seen_order.append(ev_pair)

    last_pair = seen_order[0] if seen_order else (pairs[0] if pairs else "")
    completed_pairs = len(seen_order)
    in_progress = bool(total_pairs > 0 and 0 < completed_pairs < total_pairs)

    next_pair = ""
    if pairs:
        remaining = [p for p in pairs if p not in seen_set]
        if remaining:
            if last_pair in pairs:
                idx = pairs.index(last_pair)
                after = [p for p in pairs[idx + 1 :] if p not in seen_set]
                next_pair = after[0] if after else remaining[0]
            else:
                next_pair = remaining[0]
        else:
            next_pair = pairs[0]

    recent_swept = list(reversed(seen_order))
    last_activity_utc = None
    if decisions:
        last_activity_utc = decisions[0].get("timestamp_utc")
    if not last_activity_utc:
        last_activity_utc = last_scan_by_mode.get("scalp") or last_scan_by_mode.get("swing")

    return {
        "active_mode": active_mode or "IDLE",
        "bar_close_utc": batch_bar_key,
        "completed_pairs": completed_pairs,
        "total_pairs": total_pairs,
        "last_pair": last_pair,
        "next_pair": next_pair,
        "in_progress": in_progress,
        "recent_swept_pairs": recent_swept,
        "last_activity_utc": last_activity_utc,
    }


def build_adam_dashboard_state(
    supervisor_state: Mapping[str, Any],
    decisions_payload: Mapping[str, Any],
    cfg: Mapping[str, Any],
    *,
    runtime_state_path: Path | None = None,
    project_root: Path | None = None,
    now_utc: datetime | None = None,
    live_pricing: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Convert V7 supervisor state, RuntimeState, and live JSONL events into dashboard JSON."""
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    root = Path(project_root) if project_root is not None else Path(__file__).resolve().parent.parent
    resolved_state_path = resolve_runtime_state_path(root, runtime_state_path)
    runtime_state = _read_json_dict(resolved_state_path)

    decisions = list(decisions_payload.get("decisions") or [])
    pairs = _resolve_universe_pairs(cfg, runtime_state, decisions)

    guards_cfg = cfg.get("guards") or {}
    profile_cfg = cfg.get("profile") or {}
    scalp_cfg = cfg.get("scalp") or {}
    swing_cfg = cfg.get("swing") or {}
    score_cfg = cfg.get("score") or {}
    risk_cfg = cfg.get("risk") or {}

    threshold = float(score_cfg.get("threshold", 70.0))
    weights = dict(score_cfg.get("weights") or {})
    poc_req = int(profile_cfg.get("poc_migration_bars", 12))

    # Map latest event per (pair, mode) and collect STARTUP equity history
    latest_pair_mode: dict[tuple[str, str], dict[str, Any]] = {}
    latest_mid_by_pair: dict[str, float] = {}
    latest_startup: dict[str, Any] = {}
    equity_snapshots: list[dict[str, Any]] = []
    mode_counts: dict[str, dict[str, int]] = {
        "swing": {"signals": 0, "orders": 0},
        "scalp": {"signals": 0, "orders": 0},
    }
    mode_last_scan: dict[str, str | None] = {"swing": None, "scalp": None}
    latest_event_dt: datetime | None = None

    for ev in decisions:
        ev_type = str(ev.get("event") or "").upper()
        ev_pair = str(ev.get("pair") or "").upper()
        ev_mode = str(ev.get("mode") or "").lower()
        ev_ts = str(ev.get("timestamp_utc") or "")
        ev_dt = _parse_iso_utc(ev_ts)
        if ev_dt is not None and (latest_event_dt is None or ev_dt > latest_event_dt):
            latest_event_dt = ev_dt

        details = ev.get("details") if isinstance(ev.get("details"), Mapping) else {}
        if ev_type == "STARTUP":
            if not latest_startup:
                latest_startup = dict(details)
            eq_val = details.get("equity")
            if isinstance(eq_val, (int, float)) and ev_ts:
                equity_snapshots.append({"iso": ev_ts, "equity": float(eq_val)})

        if ev_pair and ev_pair != "SYSTEM" and ev_mode in {"swing", "scalp"}:
            if ev_type in {"BAR_EVAL", "ORDER_EXEC", "RISK_REJECT"}:
                key = (ev_pair, ev_mode)
                if key not in latest_pair_mode:
                    latest_pair_mode[key] = ev
                if mode_last_scan[ev_mode] is None and ev_ts:
                    mode_last_scan[ev_mode] = ev_ts

            if ev_type == "ORDER_EXEC":
                mode_counts[ev_mode]["signals"] += 1
                if str(details.get("status", "")).upper() in {"PLACED", "PARTIAL_FILL"}:
                    mode_counts[ev_mode]["orders"] += 1
                mid = details.get("oanda_mid") or details.get("entry")
                if ev_pair not in latest_mid_by_pair and isinstance(mid, (int, float)) and mid > 0:
                    latest_mid_by_pair[ev_pair] = float(mid)

    brain_states_raw = runtime_state.get("brain_states") or {}
    tracked_raw = runtime_state.get("tracked_ideas") or {}

    # Seed reference price from brain_state POC if no newer ORDER_EXEC mid exists,
    # then overlay live OANDA streaming/pricing ticks when available.
    for pair in pairs:
        if pair not in latest_mid_by_pair:
            for m in ("scalp", "swing"):
                bs = brain_states_raw.get(f"{pair}:{m}")
                if isinstance(bs, Mapping):
                    rp = bs.get("ref_profile") or bs.get("prev_dev_profile") or {}
                    poc = rp.get("poc") if isinstance(rp, Mapping) else None
                    if isinstance(poc, (int, float)) and poc > 0:
                        latest_mid_by_pair[pair] = float(poc)
                        break

    pricing_map: dict[str, Mapping[str, Any]] = {}
    if isinstance(live_pricing, Mapping):
        for k, row in live_pricing.items():
            if isinstance(row, Mapping):
                pricing_map[str(k).upper()] = row
                mid_val = row.get("mid")
                if isinstance(mid_val, (int, float)) and mid_val > 0:
                    latest_mid_by_pair[str(k).upper()] = float(mid_val)

    sweep_activity = _compute_sweep_activity(decisions, pairs, last_scan_by_mode=mode_last_scan)

    active_positions: list[dict[str, Any]] = []
    pending_orders: list[dict[str, Any]] = []
    open_pairs: set[str] = set()
    pending_pairs: set[str] = set()

    if isinstance(tracked_raw, Mapping):
        for idea_id, item in tracked_raw.items():
            if not isinstance(item, Mapping):
                continue
            pair = str(item.get("pair") or "").upper()
            mode = str(item.get("mode") or "swing").lower()
            setup = str(item.get("setup") or "acceptance").lower()
            side = str(item.get("side") or "long").lower()
            status = str(item.get("status") or "OPEN").upper()
            entry = float(item.get("entry") or 0.0)
            stop = float(item.get("stop") or 0.0)
            t1 = float(item.get("t1") or 0.0)
            t2 = float(item.get("t2") or 0.0)
            lot_t1 = float(item.get("lot_t1") or 0.0)
            lot_t2 = float(item.get("lot_t2") or 0.0)
            max_hold = int(
                scalp_cfg.get("max_hold_bars", 48)
                if mode == "scalp"
                else swing_cfg.get("max_hold_bars", 288)
            )
            cur_price = latest_mid_by_pair.get(pair, entry)
            row = {
                "idea_id": str(item.get("idea_id") or idea_id),
                "ticket": item.get("t1_ticket") or item.get("t2_ticket"),
                "t1_ticket": item.get("t1_ticket"),
                "t2_ticket": item.get("t2_ticket"),
                "pair": pair,
                "symbol": pair.replace("_", ""),
                "mode": mode,
                "strategy": f"V7_{mode.upper()}_{setup.upper()}",
                "setup": setup,
                "edge": str(item.get("edge") or ""),
                "order_type": str(item.get("order_type") or "limit"),
                "action": "BUY" if side == "long" else "SELL",
                "lots": round(lot_t1 + lot_t2, 2),
                "lot_t1": lot_t1,
                "lot_t2": lot_t2,
                "open_price": entry,
                "current_price": cur_price,
                "sl": stop,
                "tp": t2 or t1,
                "t1": t1,
                "t2": t2,
                "risk_pct": float(item.get("risk_pct") or 0.0),
                "bars_held": int(item.get("bars_held") or 0),
                "bars_elapsed": int(item.get("bars_elapsed") or 0),
                "limit_ttl_bars": int(item.get("limit_ttl_bars") or 0),
                "max_hold_bars": max_hold,
                "status": status,
                "profit_usd": 0.0,
                "pips": 0.0,
                "open_time": item.get("opened_bar_close_utc"),
                "protection_status": "HARD SL · T1/T2",
            }
            if status in {"OPEN", "PARTIAL_FILL"}:
                active_positions.append(row)
                open_pairs.add(pair)
            elif status == "PENDING_LIMIT":
                pending_orders.append(row)
                pending_pairs.add(pair)

    universe_instruments: dict[str, Any] = {}
    pair_matrix: list[dict[str, Any]] = []
    top_pair = ""
    top_score = -1.0

    for pair in pairs:
        digits, pip_size = _pair_digits_and_pip(pair)
        sw_diag = _extract_mode_telemetry(
            pair=pair,
            mode="swing",
            mode_cfg=swing_cfg,
            threshold=threshold,
            poc_req=poc_req,
            brain_state=brain_states_raw.get(f"{pair}:swing") or {},
            latest_event=latest_pair_mode.get((pair, "swing")),
        )
        sc_diag = _extract_mode_telemetry(
            pair=pair,
            mode="scalp",
            mode_cfg=scalp_cfg,
            threshold=threshold,
            poc_req=poc_req,
            brain_state=brain_states_raw.get(f"{pair}:scalp") or {},
            latest_event=latest_pair_mode.get((pair, "scalp")),
        )

        best_diag = sc_diag if (sc_diag["enabled"] and sc_diag["score"] >= sw_diag["score"]) else sw_diag
        primary_mode = best_diag["mode"].upper()
        if best_diag["score"] > top_score:
            top_score = best_diag["score"]
            top_pair = pair

        ref_price = latest_mid_by_pair.get(pair)
        live_row = pricing_map.get(pair) or {}
        live_spread_pips = live_row.get("spread_pips")
        if isinstance(live_spread_pips, (int, float)):
            if sw_diag.get("spread_pips") is None:
                sw_diag["spread_pips"] = round(float(live_spread_pips), 2)
            if sc_diag.get("spread_pips") is None:
                sc_diag["spread_pips"] = round(float(live_spread_pips), 2)
        symbol = pair.replace("_", "")
        inst_payload = {
            "pair": pair,
            "symbol": symbol,
            "digits": digits,
            "pip_size": pip_size,
            "price": ref_price,
            "bid": live_row.get("bid"),
            "ask": live_row.get("ask"),
            "live_spread_pips": round(float(live_spread_pips), 2)
            if isinstance(live_spread_pips, (int, float))
            else (best_diag.get("spread_pips")),
            "price_ts": live_row.get("ts"),
            "price_source": "OANDA_LIVE" if live_row else ("REF_PROFILE" if ref_price is not None else "NONE"),
            "has_open_position": pair in open_pairs,
            "has_pending_order": pair in pending_pairs,
            "swing": sw_diag,
            "scalp": sc_diag,
            "primary_mode": primary_mode,
            "best_score": best_diag["score"],
        }
        universe_instruments[pair] = inst_payload
        pair_matrix.append(inst_payload)

    # Heartbeat age derived safely from latest journal event or runtime_state mtime
    hb_candidates: list[datetime] = []
    if latest_event_dt is not None:
        hb_candidates.append(latest_event_dt)
    if resolved_state_path.exists():
        hb_candidates.append(
            datetime.fromtimestamp(resolved_state_path.stat().st_mtime, tz=timezone.utc)
        )
    newest_hb = max(hb_candidates) if hb_candidates else None
    heartbeat_age = max(0.0, (now - newest_hb).total_seconds()) if newest_hb else 999.0

    scalp_enabled = bool(scalp_cfg.get("enabled", True))
    swing_enabled = bool(swing_cfg.get("enabled", True))
    if swing_enabled and scalp_enabled:
        active_engine = "SWING+SCALP"
    elif swing_enabled:
        active_engine = "SWING-ONLY"
    elif scalp_enabled:
        active_engine = "SCALP-ONLY"
    else:
        active_engine = "PAUSED"

    is_running = bool(supervisor_state.get("scanner_running"))
    kill_switch_active = bool(supervisor_state.get("kill_switch_active"))
    mt5_running = bool(supervisor_state.get("mt5_process_running"))
    login_str = _read_dotenv_nonsecret(root, "MT5_DEMO_LOGIN", "")
    server_str = _read_dotenv_nonsecret(root, "MT5_SERVER", "MetaQuotes-Demo") or "MetaQuotes-Demo"

    start_eq = float(
        runtime_state.get("utc_day_start_equity")
        or latest_startup.get("utc_day_start_equity")
        or latest_startup.get("equity")
        or 0.0
    )
    current_eq = float(latest_startup.get("equity") or start_eq)
    if not equity_snapshots and current_eq > 0:
        equity_snapshots.append({"iso": now.isoformat(), "equity": current_eq})
    equity_snapshots = sorted(equity_snapshots, key=lambda x: x["iso"])[-100:]
    peak_eq = max([s["equity"] for s in equity_snapshots] + [current_eq, start_eq, 0.0])

    min_mode_risk = min(float(risk_cfg.get("scalp_pct", 0.25)), float(risk_cfg.get("swing_pct", 0.50)))
    max_open_pct = float(risk_cfg.get("max_open_pct", 1.50))
    max_slots = max(1, int(round(max_open_pct / max(min_mode_risk, 0.05))))

    weekend_no_new = str(guards_cfg.get("weekend_no_new_utc", "19:30"))
    weekend_flat = str(guards_cfg.get("weekend_flat_utc", "20:45"))
    fx_closed = is_fx_market_closed_utc(now) or is_weekend_flat_utc(now, cfg)

    payload: dict[str, Any] = {
        "architecture": "ADAM_V7",
        "readonly": bool(supervisor_state.get("readonly", False)),
        "timestamp_utc": now.isoformat(),
        "epoch_timestamp": now.timestamp(),
        "timezone": "UTC",
        "broker": {
            "connected": bool(mt5_running and (is_running or bool(login_str))),
            "account": int(login_str) if login_str.isdigit() else login_str,
            "server": server_str,
            "account_mode": "DEMO",
            "equity": current_eq,
            "balance": current_eq,
            "utc_day": runtime_state.get("utc_day") or now.date().isoformat(),
            "utc_day_start_equity": start_eq,
            "profit": round(current_eq - start_eq, 2) if start_eq > 0 else 0.0,
            "leverage": 100,
        },
        "scanner_process": {
            "architecture": "ADAM_V7",
            "is_running": is_running,
            "status": "KILL_SWITCH" if kill_switch_active else ("ACTIVE" if is_running else "STOPPED"),
            "worker_pid": supervisor_state.get("worker_pid"),
            "kill_switch_active": kill_switch_active,
            "heartbeat_seconds_ago": round(heartbeat_age, 1),
            "active_scanning_symbol": sweep_activity["last_pair"] or top_pair,
            "sweep_activity": sweep_activity,
            "active_engine": active_engine,
            "scalp_enabled": scalp_enabled,
            "swing_enabled": swing_enabled,
            "session_active": not fx_closed,
            "weekend_no_new_utc": weekend_no_new,
            "weekend_flat_utc": weekend_flat,
            "max_basis_pips": float(guards_cfg.get("max_basis_pips", 2.0)),
            "brain_gate_threshold": threshold,
            "score_weights": {
                "value": weights.get("value", 30),
                "poc": weights.get("poc", 20),
                "agreement": weights.get("agreement", 20),
                "participation": weights.get("participation", 15),
                "cost_room": weights.get("cost_room", 15),
            },
            "scalp_risk_pct": float(risk_cfg.get("scalp_pct", 0.25)),
            "swing_risk_pct": float(risk_cfg.get("swing_pct", 0.50)),
            "max_open_pct": max_open_pct,
            "daily_loss_pct": float(risk_cfg.get("daily_loss_pct", 1.50)),
            "max_spread_pips": float(risk_cfg.get("max_spread_pips", 1.5)),
            "max_currency_cluster": int(risk_cfg.get("max_per_currency", 2)),
            "max_concurrency": max_slots,
            "poc_migration_bars": poc_req,
            "mode_stagger_seconds": DEFAULT_MODE_STAGGER_SEC,
            "pair_delay_seconds": DEFAULT_PAIR_DELAY_SEC,
            "swing": {
                "enabled": swing_enabled,
                "decision_tf_min": int(swing_cfg.get("decision_tf_min", 15)),
                "accept_tf_min": int(swing_cfg.get("accept_tf_min", 240)),
                "window_bars": int(swing_cfg.get("window_bars", 500)),
                "max_hold_bars": int(swing_cfg.get("max_hold_bars", 288)),
                "cadence_seconds": int(DEFAULT_SWING_INTERVAL_SEC),
                "sweep_count": len(pairs),
                "last_scan_utc": mode_last_scan["swing"],
                "next_scan_seconds": _next_interval_countdown(mode_last_scan["swing"], DEFAULT_SWING_INTERVAL_SEC, now),
                "signals_emitted": mode_counts["swing"]["signals"],
                "orders_sent": mode_counts["swing"]["orders"],
            },
            "scalp": {
                "enabled": scalp_enabled,
                "decision_tf_min": int(scalp_cfg.get("decision_tf_min", 5)),
                "accept_tf_min": int(scalp_cfg.get("accept_tf_min", 15)),
                "window_bars": int(scalp_cfg.get("window_bars", 100)),
                "max_hold_bars": int(scalp_cfg.get("max_hold_bars", 48)),
                "cadence_seconds": int(DEFAULT_SCALP_INTERVAL_SEC),
                "sweep_count": len(pairs),
                "last_scan_utc": mode_last_scan["scalp"],
                "next_scan_seconds": _next_interval_countdown(mode_last_scan["scalp"], DEFAULT_SCALP_INTERVAL_SEC, now),
                "signals_emitted": mode_counts["scalp"]["signals"],
                "orders_sent": mode_counts["scalp"]["orders"],
            },
        },
        "universe_instruments": universe_instruments,
        "pair_matrix": pair_matrix,
        "active_positions": active_positions,
        "pending_orders": pending_orders,
        "decisions_summary": {
            "accepted_today": int(decisions_payload.get("accepted_today") or 0),
            "rejected_today": int(decisions_payload.get("rejected_today") or 0),
            "recent": decisions[:25],
        },
        "persistent_memory": {
            "peak_equity": peak_eq,
            "max_drawdown_pct": round(((peak_eq - current_eq) / peak_eq) * 100.0, 2) if peak_eq > 0 else 0.0,
            "current_equity": current_eq,
            "start_equity": start_eq,
            "closed_deals": [],
            "equity_snapshots": equity_snapshots,
        },
    }
    return redact_secrets(payload)


def build_ticks_payload(dashboard_state: Mapping[str, Any]) -> dict[str, Any]:
    """Build lightweight REST tick snapshot payload from ``universe_instruments``."""
    ticks: dict[str, dict[str, Any]] = {}
    universe = dashboard_state.get("universe_instruments") or {}
    if isinstance(universe, Mapping):
        for pair, inst in universe.items():
            if not isinstance(inst, Mapping):
                continue
            sym = str(inst.get("symbol") or pair.replace("_", ""))
            ticks[sym] = {
                "pair": pair,
                "price": inst.get("price"),
                "bid": inst.get("bid"),
                "ask": inst.get("ask"),
                "spread_pips": inst.get("live_spread_pips"),
                "digits": inst.get("digits", 5),
                "price_source": inst.get("price_source"),
                "price_ts": inst.get("price_ts"),
            }
    return {
        "type": "ticks",
        "timestamp_utc": dashboard_state.get("timestamp_utc"),
        "oanda_live_count": sum(1 for row in ticks.values() if row.get("price_source") == "OANDA_LIVE"),
        "ticks": ticks,
    }
