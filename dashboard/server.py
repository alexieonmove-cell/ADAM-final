"""Localhost control supervisor and HTTP API server (`127.0.0.1:8630`) for ADAM V7."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
from typing import Any
from urllib.parse import parse_qs, urlparse

from dashboard import DEFAULT_HOST, DEFAULT_PORT
from dashboard.adapter_v7 import (
    OandaLivePriceCache,
    _pair_digits_and_pip,
    build_adam_dashboard_state,
    build_ticks_payload,
    resolve_runtime_state_path,
)
from dashboard.auth import (
    _header_get,
    allowed_cors_origin,
    authorize_request_with_role,
    redact_secrets,
    resolve_safe_static_file,
)
from execution.oanda_client import DEFAULT_CONFIG_PATH, load_strategy_config
from execution.runner import (
    DEFAULT_JOURNAL_PATH,
    DEFAULT_KILL_SWITCH_PATH,
    DEFAULT_LOCK_PATH,
    MAJOR_12_PAIRS,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_HTML_PATH = Path(__file__).resolve().parent / "adam_standard_preview.html"
DEFAULT_RUNNER_TASK_NAME = "ADAM_V7_Runner"
_STATIC_MIME_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".ico": "image/x-icon",
    ".webp": "image/webp",
}
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
_DETACHED = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
_FALLBACK_MT5_PATHS: tuple[Path, ...] = (
    Path(r"C:\Program Files\MetaTrader 5\terminal64.exe"),
    Path(r"C:\Program Files (x86)\MetaTrader 5\terminal64.exe"),
)
_CSP_HEADER = (
    "default-src 'self'; "
    "img-src 'self' data: blob:; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self' 'unsafe-inline'; "
    "connect-src 'self' ws://127.0.0.1:* ws://localhost:*; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "object-src 'none'"
)


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    os.replace(tmp_path, path)


def _read_json_safe(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def resolve_mt5_exe_path(project_root: Path = PROJECT_ROOT) -> str | None:
    """Resolve ``terminal64.exe`` from ``.env`` (`MT5_PATH`) or standard Windows paths."""
    env_val = os.environ.get("MT5_PATH", "").strip()
    if not env_val:
        env_file = project_root / ".env"
        if env_file.exists():
            for raw_line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                ln = raw_line.strip()
                if ln and not ln.startswith("#") and ln.startswith("MT5_PATH="):
                    env_val = ln.split("=", 1)[1].strip().strip('"').strip("'")
                    break
    candidates = ([Path(env_val)] if env_val else []) + list(_FALLBACK_MT5_PATHS)
    for cand in candidates:
        if cand.exists() and cand.is_file():
            return str(cand)
    return env_val or None


def default_mt5_process_running() -> bool:
    """Check quickly whether ``terminal64.exe`` is running without flashing a window."""
    if os.name != "nt":
        return False
    try:
        res = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq terminal64.exe", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=_NO_WINDOW,
        )
        return "terminal64.exe" in (res.stdout or "").lower()
    except Exception:
        return False


def _default_launch_mt5(exe_path: str) -> bool:
    path = Path(exe_path)
    if not path.exists():
        return False
    kwargs: dict[str, Any] = {
        "cwd": str(path.parent),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = _DETACHED | _NEW_GROUP
    subprocess.Popen([str(path)], **kwargs)
    return True


def _is_pid_running_python_worker(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            res = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=_NO_WINDOW,
            )
            out = (res.stdout or "").lower()
            return str(pid) in out and "python" in out
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _default_start_scheduled_task(task_name: str = DEFAULT_RUNNER_TASK_NAME) -> bool:
    """Trigger the existing Windows Scheduled Task instead of spawning a rival runner."""
    if os.name != "nt" or not re.fullmatch(r"[A-Za-z0-9_-]+", task_name):
        return False
    try:
        res = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                f"Start-ScheduledTask -TaskName '{task_name}'",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=_NO_WINDOW,
        )
        return res.returncode == 0
    except Exception:
        return False


def _normalize_host_port(host_value: str, default_scheme: str = "http") -> tuple[str, int] | None:
    """Normalize a ``Host`` header or URL netloc into ``(hostname, port)``."""
    raw = host_value.strip()
    if not raw or any(ch in raw for ch in ("/", "\\", "@", " ", "\t")):
        return None
    scheme = default_scheme.lower()
    if scheme not in {"http", "https"}:
        return None
    try:
        parsed = urlparse(f"{scheme}://{raw}")
    except ValueError:
        return None
    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return hostname, int(port)


def _tail_lines(path: Path, limit: int) -> tuple[bool, list[str]]:
    """Return ``(exists, last_n_lines)`` for a UTF-8 log file without raising."""
    if not path.exists() or not path.is_file():
        return False, []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return True, []
    if limit <= 0:
        return True, []
    return True, lines[-limit:]


_IST_OFFSET = timezone(timedelta(hours=5, minutes=30))
_LIMIT_CANCEL_REASONS: tuple[str, ...] = (
    "LIMIT_T1_RUNAWAY",
    "LIMIT_VA_UNFROZEN",
    "LIMIT_TTL_EXPIRED",
)


def _format_ist_clock(iso_str: str) -> str:
    if not iso_str:
        return "--:--:-- IST"
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(_IST_OFFSET).strftime("%H:%M:%S IST")
    except Exception:
        return "--:--:-- IST"


def _format_journal_event(item: dict[str, Any]) -> dict[str, Any]:
    """Return a normalized + human-formatted console entry for one ``live_events.jsonl`` record."""
    ev_name = str(item.get("event") or "EVENT").strip().upper()
    det = item.get("details") if isinstance(item.get("details"), dict) else {}
    pair = str(item.get("pair") or "SYSTEM")
    mode = str(item.get("mode") or "-")
    ts_str = str(item.get("ts_utc") or item.get("timestamp_utc") or "")
    ist_time = _format_ist_clock(ts_str)
    score = det.get("score_total")
    score_bit = f"score={float(score):.1f} " if isinstance(score, (int, float)) else ""

    decision = "SYSTEM"
    stage = ev_name
    reason = str(det.get("reason") or "")
    detail_msg = ""

    if ev_name == "BAR_EVAL":
        dk = str(det.get("decision_kind") or "REJECT").upper()
        decision = "ACCEPTED" if dk == "ORDER_PLAN" else "REJECTED"
        reason = str(det.get("reason") or dk)
        stage = "SIGNAL_EMITTED" if decision == "ACCEPTED" else reason
        if dk == "ORDER_PLAN":
            detail_msg = f"{det.get('side', '')} {det.get('setup', '')} @ {det.get('edge', '')} {score_bit}".strip()
        else:
            va_tag = "frozen" if det.get("is_frozen") else "dev"
            detail_msg = f"{reason} {score_bit}(va={va_tag})".strip()
    elif ev_name == "ORDER_EXEC":
        st = str(det.get("status") or "UNKNOWN").upper()
        decision = "REJECTED" if st == "REJECTED" else "ACCEPTED"
        stage = st
        reason = str(det.get("reason") or st)
        detail_msg = (
            f"{st} {det.get('side', '')} {det.get('order_type', '')} @ {det.get('entry', '--')} "
            f"SL={det.get('stop', '--')} T1={det.get('t1', '--')} T2={det.get('t2', '--')}"
        ).strip()
        if st == "REJECTED" and det.get("reason"):
            detail_msg = f"REJECTED({det.get('reason')}) {detail_msg}"
    elif ev_name == "RISK_REJECT":
        decision = "REJECTED"
        reason = str(det.get("reason") or "RISK_REJECT")
        stage = f"RISK_GATE:{reason}"
        spr = det.get("mt5_spread")
        spr_bit = f" spread={round(float(spr), 5)}" if isinstance(spr, (int, float)) else ""
        detail_msg = f"RISK_REJECT({reason}) {score_bit}{spr_bit}".strip()
    elif ev_name == "LIFECYCLE_ACTION":
        decision = "CLOSED"
        reason = str(det.get("reason") or det.get("action") or "LIFECYCLE").upper()
        stage = str(det.get("action") or "LIFECYCLE").upper()
        detail_msg = f"CANCEL({reason}) status={det.get('status', '--')}"
    elif ev_name == "SWEEP_TICK":
        outcome = str(det.get("outcome") or det.get("reason") or "SCAN")
        reason = outcome
        stage = "SCAN"
        if "ORDER_EXEC" in outcome and "REJECTED" not in outcome:
            decision = "ACCEPTED"
        elif "RISK_REJECT" in outcome:
            decision = "REJECTED"
        elif "CANCEL(" in outcome or "CLOSE(" in outcome:
            decision = "CLOSED"
        else:
            decision = "SYSTEM"
        bar_hhmm = str(det.get("bar_hhmm") or "")
        detail_msg = f"SCAN {pair} [{mode}] bar={bar_hhmm} -> {outcome}"
    elif ev_name == "SWEEP_DONE":
        decision = "SYSTEM"
        stage = "SWEEP_DONE"
        next_map = det.get("next_in_seconds") if isinstance(det.get("next_in_seconds"), dict) else {}
        next_txt = ", ".join(f"next {m} in {next_map[m]}s" for m in ("scalp", "swing") if m in next_map)
        reason = f"eval={det.get('evaluated', 0)} ord={det.get('orders', 0)} rej={det.get('rejects', 0)}"
        detail_msg = (
            f"SWEEP DONE mode={mode} evaluated={det.get('evaluated', 0)} "
            f"orders={det.get('orders', 0)} rejects={det.get('rejects', 0)}"
            + (f" | {next_txt}" if next_txt else "")
        )
    else:
        reason = str(det.get("reason") or det.get("error") or det.get("message") or ev_name)
        detail_msg = str(det.get("message") or reason or ev_name)

    text = f"[{ist_time}] {detail_msg}" if ev_name in {"SWEEP_TICK", "SWEEP_DONE"} else (
        f"[{ist_time}] [{ev_name}] {pair}/{mode} · {detail_msg}"
    )
    return {
        "ts_utc": ts_str,
        "ist_time": ist_time,
        "event": ev_name,
        "pair": pair,
        "mode": mode,
        "decision": decision,
        "stage": stage,
        "reason": reason,
        "confluence_score": score,
        "entry": det.get("entry"),
        "sl": det.get("stop"),
        "tp": det.get("t2") or det.get("t1"),
        "text": text,
    }


def _summarize_journal_since_startup(journal_path: Path) -> dict[str, Any]:
    """Summarize scans, orders, rejections, limit cancels, and errors since the latest ``STARTUP`` event."""
    def _new_empty() -> dict[str, Any]:
        return {
            "startup_utc": None,
            "scans": 0,
            "no_setup": 0,
            "score_below_threshold": 0,
            "spike_bar": 0,
            "order_plans": 0,
            "orders": 0,
            "orders_placed": 0,
            "orders_rejected": 0,
            "risk_rejects": 0,
            "lifecycle_actions": 0,
            "limit_cancels": 0,
            "limit_cancels_by_reason": {r: 0 for r in _LIMIT_CANCEL_REASONS},
            "limit_cancel_pairs": {},
            "stale_feeds": 0,
            "errors": 0,
            "reject_reasons": {},
            "last_sweep_done": None,
        }

    if not journal_path.exists() or not journal_path.is_file():
        return _new_empty()
    try:
        raw_lines = journal_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return _new_empty()

    events: list[dict[str, Any]] = []
    last_startup_idx = 0
    for ln in raw_lines[-8000:]:
        stripped = ln.strip()
        if not stripped:
            continue
        try:
            item = json.loads(stripped)
        except Exception:
            continue
        if not isinstance(item, dict):
            continue
        if str(item.get("event") or "").strip().upper() == "STARTUP":
            last_startup_idx = len(events)
        events.append(item)

    if not events:
        return _new_empty()

    summary = _new_empty()
    reject_counts: dict[str, int] = {}
    reject_pairs: dict[str, set[str]] = {}
    cancel_pairs: dict[str, set[str]] = {}

    def _record_reject(reason: str, pair_name: str) -> None:
        key = reason or "UNKNOWN_REJECT"
        reject_counts[key] = reject_counts.get(key, 0) + 1
        if key not in reject_pairs:
            reject_pairs[key] = set()
        if pair_name and pair_name != "-":
            reject_pairs[key].add(pair_name)

    for ev in events[last_startup_idx:]:
        ev_name = str(ev.get("event") or "").strip().upper()
        det = ev.get("details") if isinstance(ev.get("details"), dict) else {}
        pair_name = str(ev.get("pair") or "-")

        if ev_name == "STARTUP":
            summary["startup_utc"] = str(ev.get("ts_utc") or "") or None
        elif ev_name == "BAR_EVAL":
            summary["scans"] += 1
            dk = str(det.get("decision_kind") or "").upper()
            rsn = str(det.get("reason") or "").upper()
            if dk == "ORDER_PLAN":
                summary["order_plans"] += 1
            elif rsn == "NO_SETUP":
                summary["no_setup"] += 1
            elif rsn == "SCORE_BELOW_THRESHOLD":
                summary["score_below_threshold"] += 1
            elif rsn == "SPIKE_BAR":
                summary["spike_bar"] += 1
        elif ev_name == "ORDER_EXEC":
            summary["orders"] += 1
            status = str(det.get("status") or "").upper()
            if status == "REJECTED":
                summary["orders_rejected"] += 1
                _record_reject(str(det.get("reason") or "ORDER_EXEC_REJECTED"), pair_name)
            else:
                summary["orders_placed"] += 1
        elif ev_name == "RISK_REJECT":
            summary["risk_rejects"] += 1
            _record_reject(str(det.get("reason") or "RISK_REJECT"), pair_name)
        elif ev_name == "LIFECYCLE_ACTION":
            summary["lifecycle_actions"] += 1
            lc_reason = str(det.get("reason") or "").strip().upper()
            lc_action = str(det.get("action") or "").strip().upper()
            if (
                lc_reason in _LIMIT_CANCEL_REASONS
                or "CANCEL" in lc_action
                or "LIMIT" in lc_reason
            ):
                cancel_key = lc_reason or "OTHER_LIMIT_CANCEL"
                summary["limit_cancels"] += 1
                by_reason = summary["limit_cancels_by_reason"]
                by_reason[cancel_key] = by_reason.get(cancel_key, 0) + 1
                if cancel_key not in cancel_pairs:
                    cancel_pairs[cancel_key] = set()
                if pair_name and pair_name != "-":
                    cancel_pairs[cancel_key].add(pair_name)
        elif ev_name == "SWEEP_DONE":
            summary["last_sweep_done"] = {
                "ts_utc": ev.get("ts_utc"),
                "mode": ev.get("mode"),
                "evaluated": det.get("evaluated"),
                "orders": det.get("orders"),
                "rejects": det.get("rejects"),
                "next_in_seconds": det.get("next_in_seconds"),
            }
        elif ev_name == "STALE_FEED":
            summary["stale_feeds"] += 1
        elif ev_name in {"ERROR", "ACCOUNT_MISMATCH_PAUSED", "TRADING_DISABLED_PAUSED"}:
            summary["errors"] += 1

    summary["reject_reasons"] = {
        rsn: {"count": cnt, "pairs": sorted(reject_pairs.get(rsn, set()))}
        for rsn, cnt in sorted(reject_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    }
    summary["limit_cancel_pairs"] = {
        rsn: sorted(pairs_set)
        for rsn, pairs_set in sorted(cancel_pairs.items())
    }
    return summary


def _normalize_v7_event(item: dict[str, Any], today_utc: Any) -> tuple[str, bool, dict[str, Any]]:
    raw_event = str(item.get("event") or "").strip().upper()
    details = item.get("details") if isinstance(item.get("details"), dict) else {}
    pair = str(item.get("pair") or "-")
    mode = str(item.get("mode") or "-")
    ts_str = str(item.get("ts_utc") or item.get("timestamp_utc") or "")

    is_today = False
    if ts_str:
        try:
            ts_dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            if ts_dt.tzinfo is None:
                ts_dt = ts_dt.replace(tzinfo=timezone.utc)
            is_today = ts_dt.astimezone(timezone.utc).date() == today_utc
        except Exception:
            pass

    if raw_event == "ORDER_EXEC":
        exec_status = str(details.get("status") or "").upper()
        norm_decision = "ACCEPTED" if exec_status in {"PLACED", "PARTIAL_FILL", "DRY_RUN"} else "REJECTED"
        stage = exec_status or "ORDER_EXEC"
        reason = str(details.get("reason") or f"{details.get('setup', 'setup')} @ {details.get('edge', 'va')}")
    elif raw_event == "BAR_EVAL":
        dec_kind = str(details.get("decision_kind") or "REJECT").upper()
        norm_decision = "ACCEPTED" if dec_kind == "ORDER_PLAN" else "REJECTED"
        reason = str(details.get("reason") or dec_kind)
        stage = "SIGNAL_EMITTED" if norm_decision == "ACCEPTED" else reason
    elif raw_event == "RISK_REJECT":
        norm_decision = "REJECTED"
        reason = str(details.get("reason") or "RISK_BLOCKED")
        stage = f"RISK_GATE:{reason}"
    elif raw_event == "LIFECYCLE_ACTION":
        norm_decision = "CLOSED"
        reason = str(details.get("reason") or details.get("action") or "LIFECYCLE")
        stage = str(details.get("action") or "LIFECYCLE").upper()
    elif raw_event == "SWEEP_TICK":
        norm_decision = "SYSTEM"
        stage = "SCAN"
        reason = str(details.get("outcome") or details.get("reason") or "SCAN")
    elif raw_event == "SWEEP_DONE":
        norm_decision = "SYSTEM"
        stage = "SWEEP_DONE"
        reason = (
            f"evaluated={details.get('evaluated', 0)} "
            f"orders={details.get('orders', 0)} rejects={details.get('rejects', 0)}"
        )
    else:
        norm_decision = "SYSTEM"
        stage = raw_event or "SYSTEM"
        reason = str(
            details.get("message")
            or details.get("reason")
            or details.get("error")
            or details.get("mode")
            or stage
        )

    side = str(details.get("side") or "").lower()
    direction = "BUY" if side == "long" else ("SELL" if side == "short" else "-")
    score = details.get("score_total")
    lot_t1 = details.get("lot_t1")
    lot_t2 = details.get("lot_t2")
    total_lots = (
        round(float(lot_t1) + float(lot_t2), 2)
        if isinstance(lot_t1, (int, float)) and isinstance(lot_t2, (int, float))
        else None
    )

    normalized = {
        "event": raw_event,
        "timestamp_utc": ts_str,
        "logged_at_utc": ts_str,
        "decision": norm_decision,
        "stage": stage,
        "status": str(details.get("status") or norm_decision),
        "mode": mode,
        "pair": pair,
        "idea_id": item.get("idea_id"),
        "direction": direction,
        "reason": reason,
        "confluence_score": score,
        "entry": details.get("entry"),
        "sl": details.get("stop"),
        "tp": details.get("t2") or details.get("t1"),
        "volume": total_lots,
        "ticket": details.get("leg_t1_ticket") or details.get("leg_t2_ticket"),
        "retcode": details.get("leg_t1_retcode"),
        "bar_close_utc": details.get("bar_close_utc"),
        "details": details,
    }
    return norm_decision, is_today, normalized


class DashboardSupervisor:
    """Supervises ``execution.runner`` via ``KILL_SWITCH``/lockfile and serves V7 telemetry."""

    def __init__(
        self,
        *,
        project_root: Path = PROJECT_ROOT,
        config_path: Path = DEFAULT_CONFIG_PATH,
        html_path: Path = DEFAULT_HTML_PATH,
        state_path: Path | None = None,
        journal_path: Path | None = None,
        lock_path: Path | None = None,
        kill_switch_path: Path | None = None,
        control_state_path: Path | None = None,
        worker_log_path: Path | None = None,
        python_exe: str | None = None,
        watchdog_interval_sec: float = 5.0,
        worker_spawner: Callable[[Path, str, Path], Any] | None = None,
        task_starter: Callable[[], bool] | None = None,
        task_name: str = DEFAULT_RUNNER_TASK_NAME,
        mt5_checker: Callable[[], bool] | None = None,
        mt5_launcher: Callable[[str], bool] | None = None,
        pricing_fetcher: Callable[[tuple[str, ...]], dict[str, Any]] | None = None,
        now_provider: Callable[[], datetime] | None = None,
    ) -> None:
        self.project_root = Path(project_root)
        cfg_p = Path(config_path)
        self.config_path = cfg_p if cfg_p.is_absolute() else (self.project_root / cfg_p)
        self.html_path = Path(html_path)
        self.static_root = self.html_path.parent
        self.cfg = load_strategy_config(self.config_path)

        self._explicit_state_path = Path(state_path) if state_path is not None else None
        self.journal_path = (
            Path(journal_path)
            if journal_path is not None
            else (self.project_root / DEFAULT_JOURNAL_PATH)
        )
        self.lock_path = (
            Path(lock_path) if lock_path is not None else (self.project_root / DEFAULT_LOCK_PATH)
        )
        self.kill_switch_path = (
            Path(kill_switch_path)
            if kill_switch_path is not None
            else (self.project_root / DEFAULT_KILL_SWITCH_PATH)
        )
        self.control_state_path = (
            Path(control_state_path)
            if control_state_path is not None
            else (self.project_root / "state" / "dashboard_control.json")
        )
        self.worker_log_path = (
            Path(worker_log_path)
            if worker_log_path is not None
            else (self.project_root / "logs" / "runner_console.log")
        )

        mt5_py = self.project_root / ".venv-mt5" / "Scripts" / "python.exe"
        self.python_exe = python_exe or (str(mt5_py) if mt5_py.exists() else sys.executable)
        self.watchdog_interval_sec = float(watchdog_interval_sec)
        self._task_name = str(task_name or DEFAULT_RUNNER_TASK_NAME)
        self._worker_spawner = worker_spawner
        self._task_starter = task_starter or (
            lambda: _default_start_scheduled_task(self._task_name)
        )
        self._mt5_checker = mt5_checker or default_mt5_process_running
        self._mt5_launcher = mt5_launcher or _default_launch_mt5
        self._now = now_provider or (lambda: datetime.now(timezone.utc))
        if pricing_fetcher is not None:
            self._pricing_cache = OandaLivePriceCache(
                fetcher=pricing_fetcher,
                min_refresh_sec=0.0,
                project_root=self.project_root,
            )
            self._live_pricing_bg = False
        elif worker_spawner is None and task_starter is None:
            self._pricing_cache = OandaLivePriceCache(
                fetcher=None,
                min_refresh_sec=0.85,
                project_root=self.project_root,
            )
            self._live_pricing_bg = True
        else:
            self._pricing_cache = OandaLivePriceCache(
                fetcher=lambda _pairs: {},
                min_refresh_sec=0.0,
                project_root=self.project_root,
            )
            self._live_pricing_bg = False

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._watchdog_thread: threading.Thread | None = None
        self._price_thread: threading.Thread | None = None
        self._worker_proc: Any = None
        self._external_pid: int | None = None
        self._cached_universe: dict[str, Any] = {}
        self._scanner_enabled = self._load_control_state()

    def _pricing_pairs(self) -> tuple[str, ...]:
        cfg_pairs = [str(p).strip().upper() for p in (self.cfg.get("pairs") or []) if p]
        merged = list(dict.fromkeys([*MAJOR_12_PAIRS, *cfg_pairs]))
        return tuple(merged)

    def _runtime_state_path(self) -> Path:
        return resolve_runtime_state_path(self.project_root, self._explicit_state_path)

    def _load_control_state(self) -> bool:
        if self.kill_switch_path.exists():
            return False
        alive, _ = self._read_lock_pid()
        return alive

    def _persist_control_state(self, enabled: bool) -> None:
        _write_json_atomic(
            self.control_state_path,
            {"scanner_enabled": bool(enabled), "updated_utc": self._now().isoformat()},
        )

    def _read_lock_pid(self) -> tuple[bool, int | None]:
        if self._worker_spawner is not None:
            return False, None
        lock_data = _read_json_safe(self.lock_path)
        pid = int(lock_data.get("pid") or 0)
        if pid > 0 and _is_pid_running_python_worker(pid):
            return True, pid
        return False, None

    def _is_managed_worker_alive_locked(self) -> tuple[bool, int | None]:
        if self._worker_proc is not None:
            if self._worker_proc.poll() is None:
                return True, int(self._worker_proc.pid)
            self._worker_proc = None

        if self._external_pid is not None:
            if _is_pid_running_python_worker(self._external_pid):
                return True, self._external_pid
            self._external_pid = None

        alive, lock_pid = self._read_lock_pid()
        if alive and lock_pid is not None:
            self._external_pid = lock_pid
            return True, lock_pid

        return False, None

    def _start_worker_locked(self) -> bool:
        if self.kill_switch_path.exists():
            try:
                self.kill_switch_path.unlink()
            except OSError:
                pass
        alive, _ = self._is_managed_worker_alive_locked()
        if alive:
            return False
        if self._worker_spawner is not None:
            self._worker_proc = self._worker_spawner(
                self.project_root, self.python_exe, self.worker_log_path
            )
            return True
        return bool(self._task_starter())

    def _stop_worker_locked(self) -> None:
        self.kill_switch_path.parent.mkdir(parents=True, exist_ok=True)
        self.kill_switch_path.write_text(
            f"Dashboard stop requested at {self._now().isoformat()}\n",
            encoding="utf-8",
        )
        proc = self._worker_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            self._worker_proc = None

        if self._external_pid is not None:
            self._external_pid = None

    def reconcile_once(self) -> None:
        """Monitor the external Task Scheduler runner read-only without auto-spawning."""
        with self._lock:
            alive, _ = self._is_managed_worker_alive_locked()
            if self.kill_switch_path.exists():
                self._scanner_enabled = False
            elif alive:
                self._scanner_enabled = True

    def _watchdog_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.reconcile_once()
            except Exception:
                pass
            if self._stop_event.wait(self.watchdog_interval_sec):
                break

    def _price_refresh_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._pricing_cache.refresh(self._pricing_pairs(), force=True)
            except Exception:
                pass
            if self._stop_event.wait(1.1):
                break

    def start_watchdog(self) -> None:
        with self._lock:
            if self._watchdog_thread is None or not self._watchdog_thread.is_alive():
                self._stop_event.clear()
                self._watchdog_thread = threading.Thread(
                    target=self._watchdog_loop, name="adam-v7-watchdog", daemon=True
                )
                self._watchdog_thread.start()
            if self._live_pricing_bg and (self._price_thread is None or not self._price_thread.is_alive()):
                self._price_thread = threading.Thread(
                    target=self._price_refresh_loop, name="adam-v7-oanda-ticks", daemon=True
                )
                self._price_thread.start()

    def shutdown(self, *, stop_worker: bool = False) -> None:
        self._stop_event.set()
        thread = self._watchdog_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        p_thread = self._price_thread
        if p_thread is not None and p_thread.is_alive():
            p_thread.join(timeout=2.0)
        self._pricing_cache.close()
        if stop_worker:
            with self._lock:
                self._stop_worker_locked()

    def start_scanner(self) -> dict[str, Any]:
        with self._lock:
            self._scanner_enabled = True
            self._persist_control_state(True)
            triggered = self._start_worker_locked()
            state = self.get_state()
            state["task_triggered"] = bool(triggered)
            return state

    def stop_scanner(self) -> dict[str, Any]:
        with self._lock:
            self._scanner_enabled = False
            self._persist_control_state(False)
            self._stop_worker_locked()
            return self.get_state()

    def launch_mt5(self) -> tuple[bool, dict[str, Any]]:
        exe_path = resolve_mt5_exe_path(self.project_root)
        if self._mt5_checker():
            return True, {"launched": False, "already_running": True, "path": exe_path, "state": self.get_state()}
        if not exe_path or not Path(exe_path).exists():
            if self._mt5_launcher is _default_launch_mt5:
                return False, {"launched": False, "error": "MetaTrader 5 executable not found"}
        ok = bool(self._mt5_launcher(exe_path or ""))
        return ok, {"launched": ok, "already_running": False, "path": exe_path, "state": self.get_state()}

    def get_state(self, *, readonly: bool = False) -> dict[str, Any]:
        with self._lock:
            alive, worker_pid = self._is_managed_worker_alive_locked()
            kill_switch_active = self.kill_switch_path.exists()
            scanner_enabled = bool(self._scanner_enabled and not kill_switch_active)
        runtime_path = self._runtime_state_path()
        return {
            "architecture": "ADAM_V7",
            "readonly": bool(readonly),
            "scanner_owner": self._task_name,
            "server_utc": self._now().isoformat(),
            "server_pid": os.getpid(),
            "scanner_enabled": scanner_enabled,
            "scanner_running": bool(alive and not kill_switch_active),
            "kill_switch_active": kill_switch_active,
            "worker_pid": worker_pid,
            "mt5_process_running": bool(self._mt5_checker()),
            "state_file": runtime_path.name,
        }

    def get_console(self, *, tail: int = 200) -> dict[str, Any]:
        """Tail ``logs/runner_console.log`` and ``logs/live_events.jsonl`` with formatted events & summary."""
        capped_tail = max(1, min(int(tail), 1000))
        console_exists, console_lines = _tail_lines(self.worker_log_path, capped_tail)
        events_exists, event_lines = _tail_lines(self.journal_path, capped_tail)
        formatted_events: list[dict[str, Any]] = []
        for raw_ev in event_lines:
            stripped = raw_ev.strip()
            if not stripped:
                continue
            try:
                parsed_ev = json.loads(stripped)
            except Exception:
                continue
            if isinstance(parsed_ev, dict):
                formatted_events.append(_format_journal_event(parsed_ev))
        summary = _summarize_journal_since_startup(self.journal_path)
        return redact_secrets(
            {
                "tail": capped_tail,
                "server_utc": self._now().isoformat(),
                "console_log_path": str(self.worker_log_path),
                "console_exists": console_exists,
                "console_lines": console_lines,
                "events_log_path": str(self.journal_path),
                "events_exists": events_exists,
                "event_lines": event_lines,
                "formatted_events": formatted_events,
                "summary": summary,
            }
        )

    def get_decisions(
        self,
        *,
        decision_filter: str = "ALL",
        limit: int = 100,
    ) -> dict[str, Any]:
        flt = decision_filter.strip().upper()
        if flt not in {"ALL", "ACCEPTED", "REJECTED", "CLOSED", "SYSTEM"}:
            flt = "ALL"
        capped_limit = max(1, min(int(limit), 500))
        today_utc = self._now().date()

        parsed: list[dict[str, Any]] = []
        accepted_today = 0
        rejected_today = 0

        if self.journal_path.exists():
            lines = self.journal_path.read_text(encoding="utf-8", errors="replace").splitlines()
            for raw_line in lines[-4000:]:
                ln = raw_line.strip()
                if not ln:
                    continue
                try:
                    item = json.loads(ln)
                except Exception:
                    continue
                if not isinstance(item, dict):
                    continue
                norm_dec, is_today, normalized = _normalize_v7_event(item, today_utc)
                if is_today:
                    if norm_dec == "ACCEPTED":
                        accepted_today += 1
                    elif norm_dec == "REJECTED":
                        rejected_today += 1
                parsed.append(normalized)

        newest_first = list(reversed(parsed))
        filtered = newest_first if flt == "ALL" else [ev for ev in newest_first if ev["decision"] == flt]

        return redact_secrets(
            {
                "filter": flt,
                "accepted_today": accepted_today,
                "rejected_today": rejected_today,
                "total_matched": len(filtered),
                "decisions": filtered[:capped_limit],
            }
        )

    def get_adam_dashboard_state(self, *, readonly: bool = False) -> dict[str, Any]:
        sup_state = self.get_state(readonly=readonly)
        dec_payload = self.get_decisions(decision_filter="ALL", limit=400)
        live_prices = self._pricing_cache.get_prices(self._pricing_pairs())
        payload = build_adam_dashboard_state(
            sup_state,
            dec_payload,
            self.cfg,
            runtime_state_path=self._runtime_state_path(),
            project_root=self.project_root,
            now_utc=self._now(),
            live_pricing=live_prices,
        )
        with self._lock:
            self._cached_universe = dict(payload.get("universe_instruments") or {})
        return payload

    def get_ticks(self) -> dict[str, Any]:
        pairs = self._pricing_pairs()
        live_prices = self._pricing_cache.get_prices(pairs)
        with self._lock:
            base_universe = {k: dict(v) for k, v in self._cached_universe.items() if isinstance(v, dict)}
        if not base_universe:
            return build_ticks_payload(self.get_adam_dashboard_state())
        for pair in pairs:
            live = live_prices.get(pair)
            if not live:
                continue
            digits, _ = _pair_digits_and_pip(pair)
            entry = base_universe.get(pair)
            if entry is None:
                entry = {"pair": pair, "symbol": pair.replace("_", ""), "digits": digits}
                base_universe[pair] = entry
            entry["price"] = live.get("mid")
            entry["bid"] = live.get("bid")
            entry["ask"] = live.get("ask")
            entry["live_spread_pips"] = live.get("spread_pips")
            entry["price_source"] = "OANDA_LIVE"
            entry["price_ts"] = live.get("ts")
        return build_ticks_payload(
            {
                "timestamp_utc": self._now().isoformat(),
                "universe_instruments": base_universe,
            }
        )


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _make_request_handler(supervisor: DashboardSupervisor) -> type[BaseHTTPRequestHandler]:
    class DashboardHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", _CSP_HEADER)
            self.send_header("Vary", "Origin")
            cors_origin = allowed_cors_origin(self.headers)
            if cors_origin:
                self.send_header("Access-Control-Allow-Origin", cors_origin)
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-ADAM-Token")

        def _authorize(self, query: str, *, require_admin: bool = False) -> bool:
            qs = parse_qs(query)
            q_tok = (qs.get("token") or [None])[0]
            remote_ip = self.client_address[0] if self.client_address else None
            ok, code, msg, set_cookie, role = authorize_request_with_role(
                self.headers, q_tok, remote_ip
            )
            if not ok:
                self._send_json(code, {"error": msg})
                return False
            if require_admin and role != "admin":
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"error": "Read-only share link: POST mutations are forbidden"},
                )
                return False
            self._pending_cookie = set_cookie
            self._auth_role = role
            self._is_https_proxy = _header_get(self.headers, "X-Forwarded-Proto").strip().lower() == "https"
            return True

        def _maybe_send_cookie(self) -> None:
            tok = getattr(self, "_pending_cookie", None)
            if tok:
                secure_attr = "; Secure" if getattr(self, "_is_https_proxy", False) else ""
                self.send_header(
                    "Set-Cookie",
                    f"adam_dash_auth={tok}; Path=/; HttpOnly; SameSite=Strict{secure_attr}",
                )
                self._pending_cookie = None

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            safe_payload = redact_secrets(payload)
            body = json.dumps(safe_payload, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self._send_security_headers()
            self._maybe_send_cookie()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, path: Path) -> None:
            if not path.exists():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Requested HTML template not found"})
                return
            body = path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self._send_security_headers()
            self._maybe_send_cookie()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_static_file(self, path: Path) -> None:
            if not path.exists():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Static asset not found"})
                return
            ctype = _STATIC_MIME_TYPES.get(path.suffix.lower(), "application/octet-stream")
            body = path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self._send_security_headers()
            self._maybe_send_cookie()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(HTTPStatus.NO_CONTENT)
            self._send_security_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if not self._authorize(parsed.query, require_admin=False):
                return
            route = parsed.path.rstrip("/") or "/"
            if route == "/":
                self._send_html(supervisor.html_path)
                return
            if route == "/favicon.ico":
                self.send_response(HTTPStatus.NO_CONTENT)
                self._send_security_headers()
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if route == "/legacy":
                self._send_html(supervisor.static_root / "index.html")
                return
            if route == "/advanced":
                self._send_html(supervisor.static_root / "adam_advanced_reference_v2.html")
                return
            is_ro = getattr(self, "_auth_role", "admin") == "readonly"
            if route == "/api/state":
                self._send_json(HTTPStatus.OK, supervisor.get_state(readonly=is_ro))
                return
            if route == "/api/decisions":
                qs = parse_qs(parsed.query)
                flt = (qs.get("filter") or ["ALL"])[0]
                raw_lim = (qs.get("limit") or ["100"])[0]
                try:
                    lim = int(raw_lim)
                except ValueError:
                    lim = 100
                self._send_json(HTTPStatus.OK, supervisor.get_decisions(decision_filter=flt, limit=lim))
                return
            if route == "/api/console":
                qs = parse_qs(parsed.query)
                raw_tail = (qs.get("tail") or ["200"])[0]
                try:
                    tail_n = int(raw_tail)
                except ValueError:
                    tail_n = 200
                self._send_json(HTTPStatus.OK, supervisor.get_console(tail=tail_n))
                return
            if route == "/api/ticks":
                self._send_json(HTTPStatus.OK, supervisor.get_ticks())
                return
            if route == "/adam_dashboard_state.json":
                self._send_json(HTTPStatus.OK, supervisor.get_adam_dashboard_state(readonly=is_ro))
                return
            static_file = resolve_safe_static_file(supervisor.static_root, parsed.path)
            if static_file is not None:
                self._send_static_file(static_file)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {parsed.path}"})

        def _read_bounded_body(self, max_bytes: int = 65_536) -> bool:
            raw_cl = _header_get(self.headers, "Content-Length").strip()
            if not raw_cl:
                return True
            try:
                content_len = int(raw_cl)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid Content-Length header"})
                self.close_connection = True
                return False
            if content_len < 0:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Negative Content-Length header"})
                self.close_connection = True
                return False
            if content_len > max_bytes:
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    {"error": f"Request body exceeds {max_bytes} byte limit"},
                )
                self.close_connection = True
                return False
            if content_len > 0:
                _ = self.rfile.read(content_len)
            return True

        def _enforce_csrf_protection(self) -> bool:
            sec_fetch_site = _header_get(self.headers, "Sec-Fetch-Site").strip().lower()
            if sec_fetch_site:
                if sec_fetch_site not in {"same-origin", "none"}:
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"error": "Forbidden: cross-origin Sec-Fetch-Site rejected"},
                    )
                    return False
                return True

            origin = _header_get(self.headers, "Origin").strip()
            if origin:
                try:
                    parsed_origin = urlparse(origin)
                except ValueError:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden: malformed Origin"})
                    return False
                if (
                    parsed_origin.scheme not in {"http", "https"}
                    or parsed_origin.username
                    or parsed_origin.password
                    or not parsed_origin.netloc
                ):
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden: invalid Origin"})
                    return False
                orig_hp = _normalize_host_port(parsed_origin.netloc, parsed_origin.scheme)
                host_hp = _normalize_host_port(_header_get(self.headers, "Host"), parsed_origin.scheme)
                if orig_hp is None or host_hp is None or orig_hp != host_hp:
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"error": "Forbidden: Origin host does not match Host header"},
                    )
                    return False
            return True

        def _prepare_mutation(self, query: str) -> bool:
            if not self._read_bounded_body():
                return False
            if not self._enforce_csrf_protection():
                return False
            return self._authorize(query, require_admin=True)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if not self._prepare_mutation(parsed.query):
                return
            route = parsed.path.rstrip("/")
            if route == "/api/scanner/start":
                self._send_json(HTTPStatus.OK, supervisor.start_scanner())
                return
            if route == "/api/scanner/stop":
                self._send_json(HTTPStatus.OK, supervisor.stop_scanner())
                return
            if route == "/api/mt5/launch":
                ok, res = supervisor.launch_mt5()
                self._send_json(HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND, res)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown POST route: {parsed.path}"})

        def do_PUT(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if not self._prepare_mutation(parsed.query):
                return
            self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "PUT method not allowed"})

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if not self._prepare_mutation(parsed.query):
                return
            self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "DELETE method not allowed"})

    return DashboardHandler


def create_server(
    supervisor: DashboardSupervisor,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> ThreadingHTTPServer:
    """Create the localhost-only HTTP control server bound strictly to ``host:port``."""
    handler_cls = _make_request_handler(supervisor)
    return _ReusableThreadingHTTPServer((host, int(port)), handler_cls)


def run_server(
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    config_path: Path = DEFAULT_CONFIG_PATH,
) -> int:
    """Serve the ADAM V7 localhost dashboard without disrupting an active runner."""
    if host not in {"127.0.0.1", "localhost"}:
        raise ValueError(f"Dashboard server must bind strictly to localhost/127.0.0.1, got {host!r}.")

    supervisor = DashboardSupervisor(config_path=config_path)
    httpd = create_server(supervisor, host=host, port=port)
    supervisor.start_watchdog()

    if threading.current_thread() is threading.main_thread():

        def _stop(_signum: int, _frame: Any) -> None:
            threading.Thread(target=httpd.shutdown, daemon=True).start()

        for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            sig_num = getattr(signal, sig_name, None)
            if sig_num is not None:
                signal.signal(sig_num, _stop)

    print(f"ADAM V7 Localhost Dashboard serving on http://{host}:{port}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        supervisor.shutdown(stop_worker=False)
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ADAM V7 Localhost Control Dashboard")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    return run_server(host=args.host, port=args.port, config_path=args.config)


if __name__ == "__main__":
    raise SystemExit(main())
