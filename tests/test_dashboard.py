"""Offline tests for the ADAM V7 dashboard backend, security, and LUCA-free UI."""

from __future__ import annotations

import ast
import http.client
import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_DIR = REPO_ROOT / "dashboard"


class _FakeProc:
    def __init__(self, pid: int = 43210) -> None:
        self.pid = pid
        self._alive = True

    def poll(self) -> int | None:
        return None if self._alive else 0

    def send_signal(self, _sig: int) -> None:
        self._alive = False

    def terminate(self) -> None:
        self._alive = False

    def kill(self) -> None:
        self._alive = False

    def wait(self, timeout: float | None = None) -> int:
        self._alive = False
        return 0


def _write_v7_fixture(tmp_path: Path) -> dict[str, Path]:
    """Create a realistic offline V7 runtime workspace in ``tmp_path``."""
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        """pairs: [EUR_USD]
data_source: oanda
guards:
  weekend_no_new_utc: "19:30"
  weekend_flat_utc: "20:45"
  max_basis_pips: 2.0
profile:
  atr_period: 14
  bin_atr_div: 8
  value_area_pct: 0.70
  tpo_bracket_min: 30
  unfreeze_closes: 6
  unfreeze_outside_closes: 12
  unfreeze_outside_atr: 1.0
  poc_migration_bars: 12
scalp:
  enabled: true
  allow_rejection: true
  allow_acceptance: true
  decision_tf_min: 5
  window_bars: 100
  accept_tf_min: 15
  accept_closes: 2
  reject_stop_extra_atr: 0.5
  reject_t1_mode: poc
  min_t1_r: 1.0
  accept_stop_atr: 2.0
  accept_t1_r: 1.5
  accept_t2_r: 3.0
  accept_limit_ttl_bars: 12
  max_hold_bars: 48
  spike_range_mult: 3.0
swing:
  enabled: true
  allow_rejection: true
  allow_acceptance: true
  decision_tf_min: 15
  window_bars: 500
  accept_tf_min: 240
  accept_closes: 2
  reject_stop_extra_atr: 0.5
  reject_t1_mode: r_mult
  reject_t1_r: 1.5
  min_t1_r: 1.0
  accept_stop_atr: 2.0
  accept_t1_r: 1.5
  accept_t2_r: 3.0
  accept_limit_ttl_bars: 16
  max_hold_bars: 288
  spike_range_mult: 3.0
score:
  threshold: 70
  weights:
    value: 30
    poc: 20
    agreement: 20
    participation: 15
    cost_room: 15
risk:
  scalp_pct: 0.25
  swing_pct: 0.50
  scale_at_70: 0.50
  scale_at_90: 1.00
  max_open_pct: 1.50
  max_per_currency: 2
  daily_loss_pct: 1.50
  max_spread_pips: 1.5
""",
        encoding="utf-8",
    )

    state_dir = tmp_path / "state"
    logs_dir = tmp_path / "logs"
    state_dir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)

    state_path = state_dir / "runtime_state_117248676.json"
    runtime_state = {
        "schema_version": 1,
        "config_hash": "abc123",
        "utc_day": "2026-12-16",
        "utc_day_start_equity": 100000.0,
        "tracked_ideas": {
            "GBPJPY_sc_1797434100": {
                "idea_id": "GBPJPY_sc_1797434100",
                "pair": "GBP_JPY",
                "mode": "scalp",
                "setup": "acceptance",
                "side": "short",
                "edge": "val",
                "order_type": "limit",
                "entry": 206.75,
                "stop": 206.979,
                "t1": 206.406,
                "t2": 206.062,
                "lot_t1": 0.88,
                "lot_t2": 0.88,
                "opened_bar_close_utc": "2026-12-16T15:15:00+00:00",
                "bars_held": 3,
                "bars_elapsed": 0,
                "limit_ttl_bars": 12,
                "t1_ticket": 11919503129,
                "t2_ticket": 11919503219,
                "status": "OPEN",
                "risk_pct": 0.249,
            },
            "EURUSD_sw_1797436800": {
                "idea_id": "EURUSD_sw_1797436800",
                "pair": "EUR_USD",
                "mode": "swing",
                "setup": "acceptance",
                "side": "short",
                "edge": "val",
                "order_type": "limit",
                "entry": 1.07288,
                "stop": 1.07472,
                "t1": 1.0701,
                "t2": 1.06733,
                "lot_t1": 1.01,
                "lot_t2": 1.01,
                "opened_bar_close_utc": "2026-12-16T16:00:00+00:00",
                "bars_held": 0,
                "bars_elapsed": 1,
                "limit_ttl_bars": 16,
                "t1_ticket": 11920481295,
                "t2_ticket": 11920481386,
                "status": "PENDING_LIMIT",
                "risk_pct": 0.3726,
            },
        },
        "brain_states": {
            "EUR_USD:swing": {
                "is_frozen": True,
                "ref_profile": {
                    "val": 1.0728,
                    "poc": 1.0742,
                    "vah": 1.0761,
                    "bin_size": 0.0002,
                    "total_volume": 42000.0,
                },
                "prev_dev_profile": {
                    "val": 1.0725,
                    "poc": 1.0740,
                    "vah": 1.0758,
                    "bin_size": 0.0002,
                    "total_volume": 41000.0,
                },
                "excursion_high": 1.0768,
                "excursion_low": 1.0719,
                "inside_close_count": 0,
                "outside_displace_count": 4,
                "poc_history": [1.0740] * 12,
                "attempts_val": 1,
                "attempts_vah": 0,
                "last_bar_utc": "2026-12-16T16:00:00+00:00",
            },
            "GBP_JPY:scalp": {
                "is_frozen": True,
                "ref_profile": {
                    "val": 206.75,
                    "poc": 206.90,
                    "vah": 207.12,
                    "bin_size": 0.01,
                    "total_volume": 58000.0,
                },
                "poc_history": [206.90] * 12,
                "attempts_val": 1,
                "attempts_vah": 0,
                "outside_displace_count": 3,
                "last_bar_utc": "2026-12-16T16:00:00+00:00",
            },
            "EUR_AUD:scalp": {
                "is_frozen": False,
                "ref_profile": {
                    "val": 1.6510,
                    "poc": 1.6540,
                    "vah": 1.6570,
                    "bin_size": 0.0004,
                    "total_volume": 19000.0,
                },
                "poc_history": [1.6540] * 12,
                "attempts_val": 0,
                "attempts_vah": 0,
                "outside_displace_count": 0,
                "last_bar_utc": "2026-12-16T16:00:00+00:00",
            },
        },
        "last_evaluated_bar_close_utc": {
            "EUR_USD:swing": "2026-12-16T16:00:00+00:00",
            "GBP_JPY:scalp": "2026-12-16T16:00:00+00:00",
            "EUR_AUD:scalp": "2026-12-16T16:00:00+00:00",
        },
    }
    state_path.write_text(json.dumps(runtime_state, indent=2), encoding="utf-8")

    journal_path = logs_dir / "live_events.jsonl"
    events = [
        {
            "ts_utc": "2026-12-16T15:04:14+00:00",
            "event": "STARTUP",
            "pair": None,
            "mode": None,
            "idea_id": None,
            "details": {
                "pairs": [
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
                ],
                "mode": "both",
                "active_modes": ["scalp", "swing"],
                "dry_run": False,
                "allow_real": False,
                "equity": 100000.0,
                "utc_day": "2026-12-16",
                "utc_day_start_equity": 100000.0,
            },
        },
        {
            "ts_utc": "2026-12-16T15:15:00+00:00",
            "event": "ORDER_EXEC",
            "pair": "GBP_JPY",
            "mode": "scalp",
            "idea_id": "GBPJPY_sc_1797434100",
            "details": {
                "status": "PLACED",
                "setup": "acceptance",
                "side": "short",
                "edge": "val",
                "order_type": "limit",
                "entry": 206.75,
                "stop": 206.979,
                "t1": 206.406,
                "t2": 206.062,
                "lot_t1": 0.88,
                "lot_t2": 0.88,
                "risk_pct": 0.249,
                "oanda_mid": 206.81,
                "basis": -0.004,
                "mt5_spread": 0.018,
                "leg_t1_ticket": 11919503129,
                "leg_t2_ticket": 11919503219,
                "leg_t1_retcode": 10009,
                "score_total": 75.0,
            },
        },
        {
            "ts_utc": "2026-12-16T16:00:00+00:00",
            "event": "BAR_EVAL",
            "pair": "EUR_AUD",
            "mode": "scalp",
            "idea_id": None,
            "details": {
                "bar_close_utc": "2026-12-16T16:00:00+00:00",
                "is_frozen": False,
                "decision_kind": "REJECT",
                "reason": "NO_SETUP",
                "score_total": 62.5,
            },
        },
        {
            "ts_utc": "2026-12-16T16:00:00+00:00",
            "event": "RISK_REJECT",
            "pair": "NZD_USD",
            "mode": "swing",
            "idea_id": None,
            "details": {
                "reason": "SPREAD_TOO_WIDE",
                "score_total": 77.5,
                "spread_pips": 2.4,
            },
        },
        {
            "ts_utc": "2026-12-16T16:02:14+00:00",
            "event": "LIFECYCLE_ACTION",
            "pair": "AUD_USD",
            "mode": "scalp",
            "idea_id": "AUDUSD_sc_1797434100",
            "details": {
                "action": "cancel_limit",
                "reason": "LIMIT_T1_RUNAWAY",
                "status": "COMPLETED",
                "succeeded_tickets": [11919495654, 11919495767],
            },
        },
        {
            "ts_utc": "2026-12-16T16:03:00+00:00",
            "event": "ERROR",
            "pair": "USD_CHF",
            "mode": None,
            "idea_id": None,
            "details": {
                "stage": "feed_poll",
                "error": "OandaApiError",
                "message": "Authorization: Bearer super-secret-oanda-key failed",
            },
        },
    ]
    journal_path.write_text(
        "\n".join(json.dumps(e) for e in events) + "\n",
        encoding="utf-8",
    )

    lock_path = state_dir / "runner.lock"
    lock_path.write_text(
        json.dumps({"pid": 999999, "started_at_utc": "2026-12-16T15:04:14+00:00"}),
        encoding="utf-8",
    )
    kill_switch_path = state_dir / "KILL_SWITCH"
    return {
        "root": tmp_path,
        "config": cfg_path,
        "state": state_path,
        "journal": journal_path,
        "lock": lock_path,
        "kill_switch": kill_switch_path,
    }


def test_luca_and_legacy_v5_v6_artifacts_removed() -> None:
    """LUCA page/state, dead V5/V6 bridges, and legacy references must be completely absent."""
    removed_paths = [
        DASHBOARD_DIR / "luca_audit_state.json",
        DASHBOARD_DIR / "adapter_v6.py",
        DASHBOARD_DIR / "telemetry_bridge.py",
        DASHBOARD_DIR / "telemetry",
        DASHBOARD_DIR / "adam_advanced_phase1.html",
        DASHBOARD_DIR / "public_tunnel_url.txt",
        DASHBOARD_DIR / "data" / "public_tunnel_url.txt",
    ]
    for path in removed_paths:
        assert not path.exists(), f"Legacy/LUCA artifact still exists: {path}"

    banned = re.compile(
        r"(luca|core\.data_feed|core\.exec_worker|terminal_engine|"
        r"ema21|ema50|hurst|8-layer|wick veto|0\.8r\s*breakeven|"
        r"breakeven ratchet|be locked|cad_?jpy|6301|6302|adam_v5)",
        re.IGNORECASE,
    )
    scanned = 0
    for path in sorted(DASHBOARD_DIR.rglob("*")):
        if not path.is_file():
            continue
        if any(p in path.parts for p in ("node_modules", "__pycache__", ".pytest_cache", "three")):
            continue
        if path.suffix.lower() not in {".py", ".html", ".js", ".css"}:
            continue
        if path.name == "adam-vendor.js":
            continue
        scanned += 1
        text = path.read_text(encoding="utf-8", errors="ignore")
        match = banned.search(text)
        assert match is None, f"Banned LUCA/legacy token {match.group(0)!r} found in {path.name}"
    assert scanned >= 8


def test_dashboard_python_has_no_top_level_mt5_import() -> None:
    """Dashboard backend modules must remain runnable on Python 3.15 without MetaTrader5."""
    for path in sorted(DASHBOARD_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "MetaTrader5", f"Top-level MetaTrader5 import in {path.name}"
            elif isinstance(node, ast.ImportFrom):
                assert node.module != "MetaTrader5", f"Top-level MetaTrader5 import in {path.name}"


def test_auth_hardening_cors_static_and_secrets(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Auth/CORS/static helpers must reject prefix spoofing, SVG XSS, and secret leaks."""
    import dashboard.auth as auth_mod
    from dashboard.auth import (
        allowed_cors_origin,
        is_authorized_request,
        redact_secrets,
        resolve_safe_static_file,
    )

    monkeypatch.setattr(auth_mod, "_read_dotenv_value", lambda k: os.environ.get(k, "").strip())
    monkeypatch.delenv("ADAM_DASHBOARD_TOKEN", raising=False)
    monkeypatch.delenv("ADAM_DASHBOARD_SHARE_TOKEN", raising=False)

    assert allowed_cors_origin({"Origin": "http://localhost:8630"}) == "http://localhost:8630"
    assert allowed_cors_origin({"Origin": "http://127.0.0.1:8630"}) == "http://127.0.0.1:8630"
    assert allowed_cors_origin({"Origin": "http://localhost.evil.com"}) is None
    assert allowed_cors_origin({"Origin": "https://127.0.0.1.attacker.tld:8630"}) is None
    assert allowed_cors_origin({"Origin": "http://user@localhost:8630"}) is None

    (tmp_path / "index.html").write_text("<h1>ok</h1>", encoding="utf-8")
    (tmp_path / "xss.svg").write_text("<svg onload='alert(1)'/>", encoding="utf-8")
    assert resolve_safe_static_file(tmp_path, "/index.html") == (tmp_path / "index.html").resolve()
    assert resolve_safe_static_file(tmp_path, "/xss.svg") is None
    assert resolve_safe_static_file(tmp_path, "/../secret.txt") is None

    monkeypatch.setenv("ADAM_DASHBOARD_TOKEN", "top-secret-token")
    ok_bad, code_bad, _, _ = is_authorized_request(
        {"Host": "example.com", "X-Forwarded-For": "8.8.8.8"},
        None,
        "127.0.0.1",
    )
    assert (ok_bad, code_bad) == (False, 401)

    ok_good, code_good, _, _ = is_authorized_request(
        {"Host": "127.0.0.1:8630", "Authorization": "Bearer top-secret-token"},
        None,
        "127.0.0.1",
    )
    assert (ok_good, code_good) == (True, 200)

    monkeypatch.delenv("ADAM_DASHBOARD_TOKEN", raising=False)
    ok_host_spoof, code_host_spoof, _, _ = is_authorized_request(
        {"Host": "evil.example.com"},
        None,
        "127.0.0.1",
    )
    assert not ok_host_spoof and code_host_spoof == 403

    redacted = redact_secrets("Authorization: Bearer secret123 OANDA_API_KEY=abc MT5_PASSWORD=xyz")
    assert "secret123" not in redacted
    assert "abc" not in redacted
    assert "xyz" not in redacted


def test_adapter_v7_builds_complete_telemetry_payload(tmp_path: Path) -> None:
    """V7 adapter maps runtime_state, live_events.jsonl, and config.yaml into dashboard JSON."""
    from dashboard.adapter_v7 import build_adam_dashboard_state, build_ticks_payload
    from execution.oanda_client import load_strategy_config

    paths = _write_v7_fixture(tmp_path)
    cfg = load_strategy_config(paths["config"])

    from dashboard.server import DashboardSupervisor

    sup = DashboardSupervisor(
        project_root=paths["root"],
        config_path=paths["config"],
        html_path=DASHBOARD_DIR / "adam_standard_preview.html",
        state_path=paths["state"],
        journal_path=paths["journal"],
        lock_path=paths["lock"],
        kill_switch_path=paths["kill_switch"],
        worker_spawner=lambda *_args: _FakeProc(),
        mt5_checker=lambda: True,
        mt5_launcher=lambda _p: True,
        now_provider=lambda: datetime(2026, 12, 16, 16, 5, 0, tzinfo=timezone.utc),
    )

    dec_payload = sup.get_decisions(decision_filter="ALL", limit=50)
    assert dec_payload["accepted_today"] >= 1
    assert dec_payload["rejected_today"] >= 2
    assert any("super-secret-oanda-key" not in json.dumps(d) for d in dec_payload["decisions"])
    assert "super-secret-oanda-key" not in json.dumps(dec_payload)

    dash = build_adam_dashboard_state(
        sup.get_state(),
        dec_payload,
        cfg,
        runtime_state_path=paths["state"],
        now_utc=datetime(2026, 12, 16, 16, 5, 0, tzinfo=timezone.utc),
    )
    assert dash["architecture"] == "ADAM_V7"
    assert "luca" not in json.dumps(dash).lower()
    assert len(dash["pair_matrix"]) == 12
    assert "EUR_AUD" in dash["universe_instruments"]
    assert "CAD_JPY" not in dash["universe_instruments"]

    sp = dash["scanner_process"]
    assert sp["brain_gate_threshold"] == 70.0
    assert sp["score_weights"]["value"] == 30
    assert sp["score_weights"]["poc"] == 20
    assert sp["score_weights"]["agreement"] == 20
    assert sp["score_weights"]["participation"] == 15
    assert sp["score_weights"]["cost_room"] == 15
    assert sp["swing"]["cadence_seconds"] == 300
    assert sp["scalp"]["cadence_seconds"] == 120
    assert sp["max_currency_cluster"] == 2

    eurusd = dash["universe_instruments"]["EUR_USD"]
    assert eurusd["swing"]["is_frozen"] is True
    assert eurusd["swing"]["poc_maturity"] == 12
    assert eurusd["swing"]["ref_profile"]["val"] == pytest.approx(1.0728)
    assert eurusd["swing"]["ref_profile"]["poc"] == pytest.approx(1.0742)
    assert eurusd["swing"]["ref_profile"]["vah"] == pytest.approx(1.0761)

    assert len(dash["active_positions"]) == 1
    assert dash["active_positions"][0]["pair"] == "GBP_JPY"
    assert dash["active_positions"][0]["t1"] == pytest.approx(206.406)
    assert dash["active_positions"][0]["t2"] == pytest.approx(206.062)
    assert len(dash["pending_orders"]) == 1
    assert dash["pending_orders"][0]["pair"] == "EUR_USD"

    ticks = build_ticks_payload(dash)
    assert ticks["type"] == "ticks"
    assert "EURAUD" in ticks["ticks"]
    assert ticks["ticks"]["EURAUD"]["pair"] == "EUR_AUD"


def test_supervisor_and_http_routes_v7(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """HTTP server serves V7 endpoints cleanly, enforces KILL_SWITCH & auth, and 404s LUCA."""
    import dashboard.auth as auth_mod

    monkeypatch.setattr(auth_mod, "_read_dotenv_value", lambda k: os.environ.get(k, "").strip())
    monkeypatch.delenv("ADAM_DASHBOARD_TOKEN", raising=False)
    monkeypatch.delenv("ADAM_DASHBOARD_SHARE_TOKEN", raising=False)
    monkeypatch.setenv("MT5_DEMO_LOGIN", "117248676")

    paths = _write_v7_fixture(tmp_path)
    spawned: list[_FakeProc] = []

    def _spawn(*_args: Any) -> _FakeProc:
        p = _FakeProc(pid=55000 + len(spawned))
        spawned.append(p)
        return p

    from dashboard.server import DashboardSupervisor, create_server

    sup = DashboardSupervisor(
        project_root=paths["root"],
        config_path=paths["config"],
        html_path=DASHBOARD_DIR / "adam_standard_preview.html",
        state_path=paths["state"],
        journal_path=paths["journal"],
        lock_path=paths["lock"],
        kill_switch_path=paths["kill_switch"],
        worker_spawner=_spawn,
        mt5_checker=lambda: True,
        mt5_launcher=lambda _p: True,
        now_provider=lambda: datetime(2026, 12, 16, 16, 5, 0, tzinfo=timezone.utc),
    )

    httpd = create_server(sup, host="127.0.0.1", port=0)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
        resp = conn.getresponse()
        html = resp.read().decode("utf-8")
        assert resp.status == 200
        assert resp.getheader("X-Content-Type-Options") == "nosniff"
        assert resp.getheader("X-Frame-Options") == "DENY"
        assert "lucaView" not in html
        assert "monitorView" in html
        assert "adam_terminal_monitor.js" in html

        conn.request("GET", "/luca_audit_state.json", headers={"Host": f"127.0.0.1:{port}"})
        luca_resp = conn.getresponse()
        luca_resp.read()
        assert luca_resp.status == 404

        conn.request("GET", "/legacy", headers={"Host": f"127.0.0.1:{port}"})
        leg_resp = conn.getresponse()
        leg_html = leg_resp.read().decode("utf-8")
        assert leg_resp.status == 200
        assert "ADAM V7" in leg_html

        conn.request("GET", "/advanced", headers={"Host": f"127.0.0.1:{port}"})
        adv_resp = conn.getresponse()
        adv_html = adv_resp.read().decode("utf-8")
        assert adv_resp.status == 200
        assert "ADAM V7" in adv_html

        conn.request("GET", "/adam_dashboard_state.json", headers={"Host": f"127.0.0.1:{port}"})
        state_resp = conn.getresponse()
        dash_json = json.loads(state_resp.read().decode("utf-8"))
        assert state_resp.status == 200
        assert dash_json["architecture"] == "ADAM_V7"
        assert "super-secret-oanda-key" not in json.dumps(dash_json)

        conn.request("POST", "/api/scanner/start", headers={"Host": f"127.0.0.1:{port}"})
        start_resp = conn.getresponse()
        start_body = json.loads(start_resp.read().decode("utf-8"))
        assert start_resp.status == 200
        assert start_body["scanner_running"] is True
        assert not paths["kill_switch"].exists()

        conn.request("POST", "/api/scanner/stop", headers={"Host": f"127.0.0.1:{port}"})
        stop_resp = conn.getresponse()
        stop_body = json.loads(stop_resp.read().decode("utf-8"))
        assert stop_resp.status == 200
        assert stop_body["scanner_enabled"] is False
        assert paths["kill_switch"].exists()

        conn.request(
            "GET",
            "/api/state",
            headers={"Host": f"127.0.0.1:{port}", "X-Forwarded-For": "203.0.113.5"},
        )
        remote_resp = conn.getresponse()
        remote_resp.read()
        assert remote_resp.status == 403
        conn.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        sup.shutdown(stop_worker=False)


def test_terminal_monitor_page_wired_cleanly() -> None:
    """Dashboard includes a dedicated PowerShell-style Live Monitor page with V7 timers & log stream."""
    monitor_js = DASHBOARD_DIR / "adam_terminal_monitor.js"
    assert monitor_js.exists(), "dashboard/adam_terminal_monitor.js is missing"

    js_text = monitor_js.read_text(encoding="utf-8")
    assert "monitorView" in js_text
    assert "/api/decisions" in js_text
    assert "/api/console" in js_text
    assert "/api/state" in js_text
    assert "reject_reasons" in js_text
    assert "Hide NO_SETUP" in js_text
    assert "Orders &amp; Cancels" in js_text or "Orders & Cancels" in js_text
    assert "formatted_events" in js_text
    assert "limit_cancels" in js_text
    assert "next_scan_seconds" in js_text
    assert "esc(" in js_text
    assert "PS D:\\\\adam final" in js_text or "PS D:\\adam final" in js_text

    html_text = (DASHBOARD_DIR / "adam_standard_preview.html").read_text(encoding="utf-8")
    assert 'id="monitorView"' in html_text
    assert "adam_terminal_monitor.js" in html_text

    prem_text = (DASHBOARD_DIR / "adam_premium_interactions.js").read_text(encoding="utf-8")
    assert 'monitor: $("#monitorView")' in prem_text or "monitor:" in prem_text
    assert "updateTerminalMonitorTelemetry" in prem_text

    about_text = (DASHBOARD_DIR / "adam_about.js").read_text(encoding="utf-8")
    assert "monitorView" in about_text


def test_oanda_live_pricing_cache_and_sweep_activity(tmp_path: Path) -> None:
    """Injected OANDA pricing populates live mid/spread ticks & sweep progress offline."""
    from dashboard.adapter_v7 import OandaLivePriceCache
    from dashboard.server import DashboardSupervisor

    paths = _write_v7_fixture(tmp_path)
    # Add 2 partial BAR_EVAL events for a new 16:05:00Z scalp sweep so sweep_activity tracks progress
    with paths["journal"].open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "ts_utc": "2026-12-16T16:05:00+00:00",
                    "event": "BAR_EVAL",
                    "pair": "EUR_USD",
                    "mode": "scalp",
                    "idea_id": None,
                    "details": {"bar_close_utc": "2026-12-16T16:05:00+00:00", "is_frozen": True, "decision_kind": "REJECT", "reason": "NO_SETUP", "score_total": None},
                }
            )
            + "\n"
        )
        fh.write(
            json.dumps(
                {
                    "ts_utc": "2026-12-16T16:05:00+00:00",
                    "event": "BAR_EVAL",
                    "pair": "GBP_USD",
                    "mode": "scalp",
                    "idea_id": None,
                    "details": {"bar_close_utc": "2026-12-16T16:05:00+00:00", "is_frozen": True, "decision_kind": "REJECT", "reason": "SCORE_BELOW_THRESHOLD", "score_total": 61.0},
                }
            )
            + "\n"
        )

    def _fake_oanda_fetcher(_pairs: tuple[str, ...]) -> dict[str, dict[str, Any]]:
        return {
            "EUR_USD": {"bid": 1.07100, "ask": 1.07110, "mid": 1.07105, "spread_pips": 1.0, "tradeable": True, "ts": "2026-12-16T16:05:02Z"},
            "USD_JPY": {"bid": 161.500, "ask": 161.512, "mid": 161.506, "spread_pips": 1.2, "tradeable": True, "ts": "2026-12-16T16:05:02Z"},
            "EUR_AUD": {"bid": 1.65200, "ask": 1.65218, "mid": 1.65209, "spread_pips": 1.8, "tradeable": True, "ts": "2026-12-16T16:05:02Z"},
        }

    cache = OandaLivePriceCache(fetcher=_fake_oanda_fetcher, min_refresh_sec=0.0)
    snap = cache.get_prices(("EUR_USD", "USD_JPY", "EUR_AUD"))
    assert snap["EUR_USD"]["mid"] == pytest.approx(1.07105)
    assert snap["EUR_AUD"]["spread_pips"] == pytest.approx(1.8)

    sup = DashboardSupervisor(
        project_root=paths["root"],
        config_path=paths["config"],
        html_path=DASHBOARD_DIR / "adam_standard_preview.html",
        state_path=paths["state"],
        journal_path=paths["journal"],
        lock_path=paths["lock"],
        kill_switch_path=paths["kill_switch"],
        worker_spawner=lambda *_args: _FakeProc(),
        mt5_checker=lambda: True,
        pricing_fetcher=_fake_oanda_fetcher,
        now_provider=lambda: datetime(2026, 12, 16, 16, 5, 10, tzinfo=timezone.utc),
    )

    dash = sup.get_adam_dashboard_state()
    assert dash["universe_instruments"]["EUR_USD"]["price"] == pytest.approx(1.07105)
    assert dash["universe_instruments"]["EUR_USD"]["live_spread_pips"] == pytest.approx(1.0)
    assert dash["universe_instruments"]["EUR_AUD"]["price"] == pytest.approx(1.65209)

    sweep = dash["scanner_process"]["sweep_activity"]
    assert sweep["active_mode"] == "SCALP"
    assert sweep["completed_pairs"] == 2
    assert sweep["total_pairs"] == 12
    assert sweep["last_pair"] == "GBP_USD"
    assert sweep["next_pair"] == "USD_JPY"
    assert sweep["in_progress"] is True

    ticks = sup.get_ticks()
    assert ticks["ticks"]["EURUSD"]["price"] == pytest.approx(1.07105)
    assert ticks["ticks"]["EURUSD"]["spread_pips"] == pytest.approx(1.0)
    assert ticks["ticks"]["USDJPY"]["price"] == pytest.approx(161.506)


def test_readonly_share_token_allows_get_and_blocks_post(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Remote share viewers can read live GET endpoints via cookie/token but cannot trigger POST mutations."""
    monkeypatch.delenv("ADAM_DASHBOARD_TOKEN", raising=False)
    monkeypatch.setenv("ADAM_DASHBOARD_SHARE_TOKEN", "share-view-secret-99")
    monkeypatch.setenv("MT5_DEMO_LOGIN", "117248676")

    paths = _write_v7_fixture(tmp_path)
    from dashboard.server import DashboardSupervisor, create_server

    sup = DashboardSupervisor(
        project_root=paths["root"],
        config_path=paths["config"],
        html_path=DASHBOARD_DIR / "adam_standard_preview.html",
        state_path=paths["state"],
        journal_path=paths["journal"],
        lock_path=paths["lock"],
        kill_switch_path=paths["kill_switch"],
        worker_spawner=lambda *_args: _FakeProc(),
        mt5_checker=lambda: True,
        pricing_fetcher=lambda _pairs: {},
        now_provider=lambda: datetime(2026, 12, 16, 16, 5, 0, tzinfo=timezone.utc),
    )

    httpd = create_server(sup, host="127.0.0.1", port=0)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        tunnel_hdrs = {
            "Host": "demo-share.trycloudflare.com",
            "CF-Connecting-IP": "198.51.100.10",
            "X-Forwarded-Proto": "https",
        }
        # First GET with ?token=... succeeds and returns HttpOnly SameSite=Strict cookie
        conn.request("GET", "/api/state?token=share-view-secret-99", headers=tunnel_hdrs)
        r_ok = conn.getresponse()
        body_ok = json.loads(r_ok.read().decode("utf-8"))
        cookie_hdr = r_ok.getheader("Set-Cookie") or ""
        assert r_ok.status == 200
        assert body_ok["readonly"] is True
        assert "adam_dash_auth=share-view-secret-99" in cookie_hdr
        assert "HttpOnly" in cookie_hdr

        # Follow-up GET with Cookie succeeds without ?token=
        conn.request(
            "GET",
            "/adam_dashboard_state.json",
            headers={**tunnel_hdrs, "Cookie": "adam_dash_auth=share-view-secret-99"},
        )
        r_dash = conn.getresponse()
        dash_payload = r_dash.read().decode("utf-8")
        assert r_dash.status == 200
        assert "share-view-secret-99" not in dash_payload

        # POST stop MUST fail closed with 403 for read-only guest and never write KILL_SWITCH
        conn.request(
            "POST",
            "/api/scanner/stop",
            headers={**tunnel_hdrs, "Cookie": "adam_dash_auth=share-view-secret-99"},
        )
        r_post = conn.getresponse()
        _ = r_post.read()
        assert r_post.status == 403
        assert not paths["kill_switch"].exists()

        # Wrong token returns 401
        conn.request("GET", "/api/state?token=wrong", headers=tunnel_hdrs)
        r_bad = conn.getresponse()
        _ = r_bad.read()
        assert r_bad.status == 401
        conn.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        sup.shutdown(stop_worker=False)


def test_simple_advanced_switch_and_live_tick_blink_wiring() -> None:
    """Overview and Live Monitor render live blinking ticks, sweep progress, and smooth Simple<->Advanced links."""
    std_html = (DASHBOARD_DIR / "adam_standard_preview.html").read_text(encoding="utf-8")
    assert "tick-up" in std_html and "tick-down" in std_html
    assert 'id="openMonitorBtn"' in std_html

    prem_js = (DASHBOARD_DIR / "adam_premium_interactions.js").read_text(encoding="utf-8")
    assert 'window.location.href = "/advanced"' in prem_js
    assert "/api/ticks" in prem_js
    assert "applyLiveTicks" in prem_js

    mon_js = (DASHBOARD_DIR / "adam_terminal_monitor.js").read_text(encoding="utf-8")
    assert "/api/ticks" in mon_js
    assert "sweep_activity" in mon_js

    adv_html = (DASHBOARD_DIR / "adam_advanced_reference_v2.html").read_text(encoding="utf-8")
    assert 'href="/"' in adv_html
    assert 'id="advSimpleSwitchBtn"' in adv_html

    adv_js = (DASHBOARD_DIR / "advanced_assets" / "advanced.js").read_text(encoding="utf-8")
    assert "/api/ticks" in adv_js


def test_supervisor_single_owner_no_autospawn_and_task_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Watchdog must never auto-spawn execution.runner; start triggers Scheduled Task."""
    import dashboard.auth as auth_mod

    monkeypatch.setattr(auth_mod, "_read_dotenv_value", lambda k: os.environ.get(k, "").strip())
    monkeypatch.delenv("ADAM_DASHBOARD_TOKEN", raising=False)
    monkeypatch.delenv("ADAM_DASHBOARD_SHARE_TOKEN", raising=False)

    paths = _write_v7_fixture(tmp_path)
    # Simulate stale dashboard_control.json requesting scanner_enabled=True with no runner.lock yet (boot race)
    control_path = paths["root"] / "state" / "dashboard_control.json"
    control_path.write_text(json.dumps({"scanner_enabled": True}), encoding="utf-8")
    paths["lock"].unlink(missing_ok=True)
    paths["kill_switch"].unlink(missing_ok=True)

    task_calls: list[str] = []

    def _fake_task_starter() -> bool:
        task_calls.append("ADAM_V7_Runner")
        return True

    from dashboard.server import DashboardSupervisor, create_server

    sup = DashboardSupervisor(
        project_root=paths["root"],
        config_path=paths["config"],
        html_path=DASHBOARD_DIR / "adam_standard_preview.html",
        state_path=paths["state"],
        journal_path=paths["journal"],
        lock_path=paths["lock"],
        kill_switch_path=paths["kill_switch"],
        control_state_path=control_path,
        mt5_checker=lambda: True,
        task_starter=_fake_task_starter,
        pricing_fetcher=lambda _pairs: {},
        now_provider=lambda: datetime(2026, 12, 17, 8, 40, 0, tzinfo=timezone.utc),
    )

    # Default read-only monitor must not auto-spawn runner or call task_starter during reconcile_once
    sup.reconcile_once()
    assert task_calls == []
    assert sup._worker_proc is None
    assert sup.get_state()["scanner_running"] is False

    # Even with KILL_SWITCH present, POST /api/scanner/start clears KILL_SWITCH and calls task_starter
    paths["kill_switch"].write_text("stopped\n", encoding="utf-8")
    httpd = create_server(sup, host="127.0.0.1", port=0)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("POST", "/api/scanner/start", headers={"Host": f"127.0.0.1:{port}"})
        resp = conn.getresponse()
        body = json.loads(resp.read().decode("utf-8"))
        assert resp.status == 200
        assert not paths["kill_switch"].exists()
        assert task_calls == ["ADAM_V7_Runner"]
        assert body["task_triggered"] is True
        assert body["scanner_owner"] == "ADAM_V7_Runner"
        conn.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        sup.shutdown(stop_worker=False)


def test_console_endpoint_tails_and_scrubs_secrets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """GET /api/console?tail=N returns scrubbed runner_console.log and live_events.jsonl tails."""
    import dashboard.auth as auth_mod

    monkeypatch.setattr(auth_mod, "_read_dotenv_value", lambda k: os.environ.get(k, "").strip())
    monkeypatch.delenv("ADAM_DASHBOARD_TOKEN", raising=False)
    monkeypatch.setenv("ADAM_DASHBOARD_SHARE_TOKEN", "console-share-tok-123")

    paths = _write_v7_fixture(tmp_path)
    with paths["journal"].open("a", encoding="utf-8") as fh:
        for reason in ("LIMIT_T1_RUNAWAY", "LIMIT_VA_UNFROZEN", "LIMIT_TTL_EXPIRED"):
            fh.write(
                json.dumps(
                    {
                        "ts_utc": "2026-12-16T16:10:00+00:00",
                        "event": "LIFECYCLE_ACTION",
                        "pair": "EUR_USD",
                        "mode": "scalp",
                        "idea_id": f"EURUSD_sc_{reason}",
                        "details": {"action": "cancel_limit", "reason": reason, "status": "COMPLETED"},
                    }
                )
                + "\n"
            )
        fh.write(
            json.dumps(
                {
                    "ts_utc": "2026-12-16T16:11:00+00:00",
                    "event": "SWEEP_DONE",
                    "pair": None,
                    "mode": "scalp",
                    "idea_id": None,
                    "details": {
                        "evaluated": 12,
                        "orders": 1,
                        "rejects": 1,
                        "message": "ok Bearer another-secret-token",
                    },
                }
            )
            + "\n"
        )
    console_log = paths["root"] / "logs" / "runner_console.log"
    console_log.write_text(
        "\n".join(
            [
                "[2026-12-17T08:33:53Z] Starting MT5 terminal...",
                "[2026-12-17T08:33:58Z] Waiting for network...",
                "[2026-12-17T08:36:38Z] Launching ADAM V7 runner: OANDA_API_KEY=super-secret-console-key",
                "[2026-12-17T08:36:39Z] Header Authorization: Bearer another-secret-token",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    from dashboard.server import DashboardSupervisor, create_server

    sup = DashboardSupervisor(
        project_root=paths["root"],
        config_path=paths["config"],
        html_path=DASHBOARD_DIR / "adam_standard_preview.html",
        state_path=paths["state"],
        journal_path=paths["journal"],
        lock_path=paths["lock"],
        kill_switch_path=paths["kill_switch"],
        worker_log_path=console_log,
        mt5_checker=lambda: True,
        pricing_fetcher=lambda _pairs: {},
        now_provider=lambda: datetime(2026, 12, 17, 8, 40, 0, tzinfo=timezone.utc),
    )

    httpd = create_server(sup, host="127.0.0.1", port=0)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/api/console?tail=3", headers={"Host": f"127.0.0.1:{port}"})
        r = conn.getresponse()
        payload = json.loads(r.read().decode("utf-8"))
        assert r.status == 200
        assert len(payload["console_lines"]) == 3
        assert len(payload["event_lines"]) <= 3
        assert isinstance(payload["formatted_events"], list)
        assert len(payload["formatted_events"]) == 3
        assert "text" in payload["formatted_events"][0]
        dumped = json.dumps(payload)
        assert "super-secret-console-key" not in dumped
        assert "another-secret-token" not in dumped
        assert "super-secret-oanda-key" not in dumped
        summary = payload["summary"]
        assert summary["scans"] == 1
        assert summary["no_setup"] == 1
        assert summary["orders"] == 1
        assert summary["orders_placed"] == 1
        assert summary["risk_rejects"] == 1
        assert summary["lifecycle_actions"] == 4
        assert summary["limit_cancels"] == 4
        assert summary["limit_cancels_by_reason"] == {
            "LIMIT_T1_RUNAWAY": 2,
            "LIMIT_VA_UNFROZEN": 1,
            "LIMIT_TTL_EXPIRED": 1,
        }
        assert summary["errors"] == 1
        assert summary["reject_reasons"]["SPREAD_TOO_WIDE"]["count"] == 1
        assert summary["reject_reasons"]["SPREAD_TOO_WIDE"]["pairs"] == ["NZD_USD"]

        # Share viewer can read /api/console with share token; unauthenticated remote gets 401
        tunnel_hdrs = {"Host": "share.trycloudflare.com", "CF-Connecting-IP": "198.51.100.9"}
        conn.request("GET", "/api/console?tail=2", headers=tunnel_hdrs)
        r_unauth = conn.getresponse()
        r_unauth.read()
        assert r_unauth.status == 401

        conn.request(
            "GET",
            "/api/console?tail=2&token=console-share-tok-123",
            headers=tunnel_hdrs,
        )
        r_ro = conn.getresponse()
        ro_body = json.loads(r_ro.read().decode("utf-8"))
        assert r_ro.status == 200
        assert len(ro_body["console_lines"]) == 2

        # Missing console log degrades gracefully
        console_log.unlink()
        conn.request("GET", "/api/console?tail=5", headers={"Host": f"127.0.0.1:{port}"})
        r_empty = conn.getresponse()
        empty_body = json.loads(r_empty.read().decode("utf-8"))
        assert r_empty.status == 200
        assert empty_body["console_lines"] == []
        conn.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        sup.shutdown(stop_worker=False)


def test_csrf_and_content_length_hardening_on_state_changing_routes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """POST/PUT/DELETE must reject cross-origin Sec-Fetch-Site/Origin and malformed Content-Length."""
    import dashboard.auth as auth_mod

    monkeypatch.setattr(auth_mod, "_read_dotenv_value", lambda k: os.environ.get(k, "").strip())
    monkeypatch.delenv("ADAM_DASHBOARD_TOKEN", raising=False)
    monkeypatch.delenv("ADAM_DASHBOARD_SHARE_TOKEN", raising=False)

    paths = _write_v7_fixture(tmp_path)
    from dashboard.server import DashboardSupervisor, create_server

    sup = DashboardSupervisor(
        project_root=paths["root"],
        config_path=paths["config"],
        html_path=DASHBOARD_DIR / "adam_standard_preview.html",
        state_path=paths["state"],
        journal_path=paths["journal"],
        lock_path=paths["lock"],
        kill_switch_path=paths["kill_switch"],
        mt5_checker=lambda: True,
        task_starter=lambda: True,
        pricing_fetcher=lambda _pairs: {},
        now_provider=lambda: datetime(2026, 12, 17, 8, 40, 0, tzinfo=timezone.utc),
    )

    httpd = create_server(sup, host="127.0.0.1", port=0)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        host_hdr = f"127.0.0.1:{port}"

        for bad_hdrs in (
            {"Host": host_hdr, "Sec-Fetch-Site": "cross-site"},
            {"Host": host_hdr, "Sec-Fetch-Site": "same-site"},
            {"Host": host_hdr, "Origin": "http://evil.example.com"},
            {"Host": host_hdr, "Origin": "http://127.0.0.1:3000"},
            {"Host": host_hdr, "Origin": "null"},
        ):
            conn.request("POST", "/api/scanner/stop", headers=bad_hdrs)
            resp = conn.getresponse()
            resp.read()
            assert resp.status == 403, f"Expected 403 for {bad_hdrs}, got {resp.status}"
            assert not paths["kill_switch"].exists()

        for method in ("PUT", "DELETE"):
            conn.request(method, "/api/scanner/stop", headers={"Host": host_hdr, "Sec-Fetch-Site": "cross-site"})
            resp = conn.getresponse()
            resp.read()
            assert resp.status == 403
            assert not paths["kill_switch"].exists()

        # Malformed, negative, and oversized Content-Length
        for cl_val, expected_code in (("abc", 400), ("-5", 400), ("9999999", 413)):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.putrequest("POST", "/api/scanner/stop")
            conn.putheader("Host", host_hdr)
            conn.putheader("Content-Length", cl_val)
            conn.endheaders()
            resp = conn.getresponse()
            resp.read()
            assert resp.status == expected_code, f"Expected {expected_code} for Content-Length={cl_val}, got {resp.status}"
            assert not paths["kill_switch"].exists()
            conn.close()

        # Valid same-origin POST succeeds
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(
            "POST",
            "/api/scanner/stop",
            headers={
                "Host": host_hdr,
                "Sec-Fetch-Site": "same-origin",
                "Origin": f"http://{host_hdr}",
            },
        )
        ok_resp = conn.getresponse()
        ok_resp.read()
        assert ok_resp.status == 200
        assert paths["kill_switch"].exists()
        conn.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        sup.shutdown(stop_worker=False)



