/* =========================================
   ADAM V7 — POWERSHELL LIVE MONITOR VIEW
   Dedicated terminal monitor inside the main
   dashboard showing live Sweep Timers (120s/300s),
   12-Pair Accepted vs Rejected Matrix, Open/Pending
   Brackets, and live JSONL event stream.
   ========================================= */
(() => {
  "use strict";

  const MAJOR_12 = [
    "EUR_USD", "GBP_USD", "USD_JPY", "USD_CHF",
    "AUD_USD", "USD_CAD", "NZD_USD", "EUR_GBP",
    "EUR_JPY", "GBP_JPY", "EUR_AUD", "AUD_JPY",
  ];

  const state = {
    mounted: false,
    dash: null,
    supState: null,
    decisions: [],
    consoleLines: [],
    consoleRawEvents: [],
    formattedEvents: [],
    consoleSummary: null,
    consoleLogPath: "logs/runner_console.log",
    acceptedToday: 0,
    rejectedToday: 0,
    totalMatched: 0,
    matrixFilter: "ALL",   // ALL | ACCEPT | WATCH | REJECT
    searchQuery: "",
    logFilter: "ALL",      // ALL | HIDE_NO_SETUP | ORDERS_EXITS | REJECTS | ERRORS
    swingTargetMs: 0,
    scalpTargetMs: 0,
    timerId: null,
    pollId: null,
    tickPollId: null,
    lastPrices: {},
    busyAction: false,
  };

  const esc = (v) =>
    String(v ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");

  const fmtPair = (raw) => {
    const clean = String(raw || "").trim().toUpperCase().replace("/", "_");
    if (clean.includes("_")) return clean;
    return clean.length === 6 ? `${clean.slice(0, 3)}_${clean.slice(3)}` : (clean || "SYSTEM");
  };

  const fmtPrice = (val, pair) => {
    const n = Number(val);
    if (!Number.isFinite(n) || n <= 0) return "--";
    const digits = String(pair || "").toUpperCase().includes("JPY") ? 3 : 5;
    return n.toFixed(digits);
  };

  const fmtClockUtc = (dt) =>
    dt.toISOString().slice(11, 19) + " UTC";

  const fmtClockIst = (dt) => {
    try {
      return new Intl.DateTimeFormat("en-IN", {
        timeZone: "Asia/Kolkata",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        hour12: false,
      }).format(dt) + " IST";
    } catch {
      return "--:--:-- IST";
    }
  };

  const fmtIsoTimes = (isoStr) => {
    if (!isoStr) return "--";
    const d = new Date(isoStr);
    if (Number.isNaN(d.getTime())) return String(isoStr);
    return `${fmtClockIst(d)} (${d.toISOString().slice(11, 19)}Z)`;
  };

  const fmtMmSs = (sec) => {
    if (!Number.isFinite(sec) || sec <= 0) return "00:00";
    const s = Math.max(0, Math.floor(sec));
    return `${String(Math.floor(s / 60)).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`;
  };

  function classifyModeStatus(diag, threshold) {
    if (!diag) return { cls: "reject", label: "PENDING" };
    const status = String(diag.status || "REJECTED").toUpperCase();
    const stage = String(diag.stage || "").toUpperCase();
    const score = Number(diag.score || 0);
    if (status === "PAUSED" || stage === "MODE_DISABLED") {
      return { cls: "paused", label: "PAUSED" };
    }
    if (status === "ACCEPTED" || stage === "SIGNAL_EMITTED" || stage === "MT5_ORDER_FILLED") {
      return { cls: "accept", label: "ACCEPTED" };
    }
    if (score >= Math.max(50, threshold - 20)) {
      return { cls: "watch", label: "WATCH" };
    }
    return { cls: "reject", label: "REJECTED" };
  }

  function ensureMounted() {
    const host = document.getElementById("monitorView");
    if (!host || state.mounted) return host;

    host.innerHTML = `
      <div class="tm-shell" id="tmShell">
        <!-- PowerShell Title & Prompt Strip -->
        <section class="glass tm-prompt-bar">
          <div class="tm-prompt-top">
            <div class="tm-prompt-title">
              <span class="tm-ps-badge">PS</span>
              <code>PS D:\\adam final&gt; .\\.venv-mt5\\Scripts\\python.exe -m execution.runner --mode both --pairs major12</code>
            </div>
            <div class="tm-prompt-actions">
              <span class="tm-clock num" id="tmClockUtc">--:--:-- UTC</span>
              <span class="tm-clock num" id="tmClockIst">--:--:-- IST</span>
              <button type="button" class="tm-btn" id="tmBtnLaunchMt5">Launch MT5</button>
              <button type="button" class="tm-btn tm-btn-primary" id="tmBtnToggleRunner">Runner Control</button>
            </div>
          </div>

          <div class="tm-status-strip">
            <span class="tm-chip" id="tmChipRunner">RUNNER: --</span>
            <span class="tm-chip" id="tmChipMt5">MT5: --</span>
            <span class="tm-chip" id="tmChipAccount">DEMO --</span>
            <span class="tm-chip" id="tmChipSession">SESSION: --</span>
            <span class="tm-chip num" id="tmChipSweep">SWEEP: SYNCING</span>
            <span class="tm-chip num" id="tmChipHeartbeat">HEARTBEAT: --</span>
          </div>
        </section>

        <!-- Row 1: Timers & Counters -->
        <section class="tm-kpi-grid">
          <article class="glass tm-kpi-card">
            <div class="tm-kpi-head">
              <span>NEXT SWING SWEEP (300s · H4→M15)</span>
              <span class="tm-kpi-sub" id="tmSwingFrozenBadge">VA 0/12</span>
            </div>
            <div class="tm-kpi-timer num" id="tmCdSwing">--:--</div>
            <div class="tm-progress-track"><div class="tm-progress-fill" id="tmBarSwing"></div></div>
            <div class="tm-kpi-foot num">
              <span id="tmSwingLastBar">Last Bar: --</span>
              <span id="tmSwingSignals">Sig 0 · Ord 0</span>
            </div>
          </article>

          <article class="glass tm-kpi-card">
            <div class="tm-kpi-head">
              <span>NEXT SCALP SWEEP (120s · M15→M5)</span>
              <span class="tm-kpi-sub" id="tmScalpFrozenBadge">VA 0/12</span>
            </div>
            <div class="tm-kpi-timer num" id="tmCdScalp">--:--</div>
            <div class="tm-progress-track"><div class="tm-progress-fill tm-fill-cyan" id="tmBarScalp"></div></div>
            <div class="tm-kpi-foot num">
              <span id="tmScalpLastBar">Last Bar: --</span>
              <span id="tmScalpSignals">Sig 0 · Ord 0</span>
            </div>
          </article>

          <article class="glass tm-kpi-card">
            <div class="tm-kpi-head">
              <span>DECISIONS TODAY (UTC)</span>
              <span class="tm-kpi-sub">Gate ≥ 70.0</span>
            </div>
            <div class="tm-kpi-timer num">
              <span class="tm-pos" id="tmKpiAccepted">0</span>
              <span class="tm-muted"> / </span>
              <span class="tm-neg" id="tmKpiRejected">0</span>
            </div>
            <div class="tm-kpi-foot">
              <span class="tm-pos">Accepted / Orders</span>
              <span class="tm-neg">Rejected / Filtered</span>
            </div>
          </article>

          <article class="glass tm-kpi-card">
            <div class="tm-kpi-head">
              <span>EXPOSURE &amp; RISK FIREWALL</span>
              <span class="tm-kpi-sub" id="tmRiskCapsLbl">Cap 1.50%</span>
            </div>
            <div class="tm-kpi-timer num" id="tmKpiEquity">$0.00</div>
            <div class="tm-kpi-foot num">
              <span id="tmKpiActiveCount">0 Open · 0 Pending</span>
              <span id="tmKpiDailyCap">Daily Cap -1.50%</span>
            </div>
          </article>
        </section>

        <!-- Row 2: 12-Pair Live Accepted vs Rejected Terminal Matrix -->
        <section class="glass tm-panel">
          <div class="tm-panel-head">
            <div>
              <h2>12-Pair Live Accepted vs Rejected Terminal Matrix</h2>
              <div class="tm-sub">Real-time V7 closed-bar verdicts, Value Area edges (VAL / POC / VAH), POC warmup, and exact gate reasons</div>
            </div>
            <div class="tm-controls">
              <div class="tm-pill-group" role="group" aria-label="Filter terminal matrix">
                <button type="button" class="tm-pill active" data-tm-matrix="ALL">All (12)</button>
                <button type="button" class="tm-pill" data-tm-matrix="ACCEPT">Accepted</button>
                <button type="button" class="tm-pill" data-tm-matrix="WATCH">Watch (50–69)</button>
                <button type="button" class="tm-pill" data-tm-matrix="REJECT">Rejected</button>
              </div>
              <input type="search" id="tmMatrixSearch" class="tm-search" placeholder="Search pair or reason..." aria-label="Search pairs">
            </div>
          </div>

          <div class="tm-table-wrap">
            <table class="tm-table">
              <thead>
                <tr>
                  <th>Pair &amp; Quote</th>
                  <th>SWING (H4→M15 · 300s)</th>
                  <th>SCALP (M15→M5 · 120s)</th>
                  <th>Ref Value Area (VAL / POC / VAH)</th>
                  <th>Spread / Basis</th>
                  <th>Verdict</th>
                </tr>
              </thead>
              <tbody id="tmMatrixBody">
                <tr><td colspan="6" class="tm-empty">Syncing live 12-pair V7 telemetry...</td></tr>
              </tbody>
            </table>
          </div>
        </section>

        <!-- Row 3: Live Open Positions & Pending Limits -->
        <section class="glass tm-panel">
          <div class="tm-panel-head">
            <div>
              <h2>Live Open Positions &amp; Pending Limit Brackets (Dual T1 / T2)</h2>
              <div class="tm-sub">Immutable server-side Hard SL · Auto-cancelled on LIMIT_T1_RUNAWAY, VA unfreeze, or TTL expiry</div>
            </div>
            <span class="tm-chip num" id="tmBracketSummary">0 Open · 0 Pending</span>
          </div>
          <div class="tm-table-wrap">
            <table class="tm-table">
              <thead>
                <tr>
                  <th>Idea / Tickets</th>
                  <th>Mode · Pair</th>
                  <th>Side · Setup</th>
                  <th>Lots</th>
                  <th>Entry</th>
                  <th>Hard SL</th>
                  <th>T1 (1.5R) / T2 (3.0R)</th>
                  <th>Risk %</th>
                  <th>Hold / TTL</th>
                  <th>Status</th>
                </tr>
              </thead>
              <tbody id="tmPositionsBody">
                <tr><td colspan="10" class="tm-empty">No open positions or pending limit orders right now.</td></tr>
              </tbody>
            </table>
          </div>
        </section>

        <!-- Row 4: PowerShell Live Event Console Stream -->
        <section class="glass tm-panel">
          <div class="tm-panel-head">
            <div>
              <h2>Background PowerShell Output (<code>logs/runner_console.log</code>)</h2>
              <div class="tm-sub">Live mirror of <code>GET /api/console?tail=200</code> from the active <code>ADAM_V7_Runner</code> background PowerShell task</div>
            </div>
            <span class="tm-sub num" id="tmPsConsoleMeta">0 lines</span>
          </div>
          <div class="tm-console" id="tmPsConsoleBody" style="max-height:220px;margin-bottom:14px;">
            <div class="tm-console-line muted">[INIT] Polling /api/console for live PowerShell output...</div>
          </div>

          <div class="tm-panel-head">
            <div>
              <h2>PowerShell Live Event Console (<code>logs/live_events.jsonl</code>)</h2>
              <div class="tm-sub">Live chronological event stream with acceptances, rejections, lifecycle cancellations, and runner state</div>
            </div>
            <div class="tm-controls">
              <div class="tm-pill-group" role="group" aria-label="Filter console events">
                <button type="button" class="tm-pill active" data-tm-log="ALL">All</button>
                <button type="button" class="tm-pill" data-tm-log="HIDE_NO_SETUP">Hide NO_SETUP</button>
                <button type="button" class="tm-pill" data-tm-log="ORDERS_CANCELS">Orders &amp; Cancels</button>
                <button type="button" class="tm-pill" data-tm-log="REJECTS">Rejects</button>
                <button type="button" class="tm-pill" data-tm-log="ERRORS">Errors</button>
              </div>
              <span class="tm-sub num" id="tmLogMeta">0 events</span>
            </div>
          </div>
          <div class="tm-status-strip" id="tmConsoleSummaryStrip" style="margin-bottom:10px;">
            <span class="tm-chip info num" id="tmSumScans">SCANS: 0</span>
            <span class="tm-chip ok num" id="tmSumOrders">ORDERS: 0</span>
            <span class="tm-chip num" id="tmSumCancels">CANCELS: 0</span>
            <span class="tm-chip num" id="tmSumRiskRejects">RISK REJECTS: 0</span>
            <span class="tm-chip num" id="tmSumErrors">ERRORS: 0</span>
            <span class="tm-chip num" id="tmSumRejectReasons">REJECT REASONS: None</span>
          </div>
          <div class="tm-console" id="tmConsoleBody">
            <div class="tm-console-line muted">[INIT] Connecting to ADAM V7 event journal...</div>
          </div>
        </section>
      </div>
    `;

    bindEvents(host);
    startTimers();
    state.mounted = true;
    return host;
  }

  function bindEvents(host) {
    host.addEventListener("click", async (e) => {
      const mBtn = e.target.closest("[data-tm-matrix]");
      if (mBtn) {
        state.matrixFilter = mBtn.dataset.tmMatrix || "ALL";
        host.querySelectorAll("[data-tm-matrix]").forEach((b) =>
          b.classList.toggle("active", b === mBtn)
        );
        renderMatrix();
        return;
      }

      const lBtn = e.target.closest("[data-tm-log]");
      if (lBtn) {
        state.logFilter = lBtn.dataset.tmLog || "ALL";
        host.querySelectorAll("[data-tm-log]").forEach((b) =>
          b.classList.toggle("active", b === lBtn)
        );
        renderConsoleLog();
        return;
      }

      if (e.target.id === "tmBtnToggleRunner") {
        await toggleRunner();
      } else if (e.target.id === "tmBtnLaunchMt5") {
        await launchMt5();
      }
    });

    const searchEl = document.getElementById("tmMatrixSearch");
    if (searchEl) {
      searchEl.addEventListener("input", (e) => {
        state.searchQuery = String(e.target.value || "").trim().toLowerCase();
        renderMatrix();
      });
    }
  }

  async function toggleRunner() {
    if (state.busyAction) return;
    state.busyAction = true;
    const btn = document.getElementById("tmBtnToggleRunner");
    if (btn) btn.disabled = true;
    try {
      const isRunning = Boolean(state.dash?.scanner_process?.is_running ?? state.supState?.scanner_running);
      const endpoint = isRunning ? "/api/scanner/stop" : "/api/scanner/start";
      const resp = await fetch(endpoint, { method: "POST" });
      if (resp.ok) {
        await pollMonitorFeeds();
      }
    } catch (err) {
      console.warn("[ADAM Terminal Monitor] Runner toggle error:", err);
    } finally {
      state.busyAction = false;
      if (btn) btn.disabled = false;
    }
  }

  async function launchMt5() {
    try {
      await fetch("/api/mt5/launch", { method: "POST" });
      await pollMonitorFeeds();
    } catch (err) {
      console.warn("[ADAM Terminal Monitor] MT5 launch error:", err);
    }
  }

  function startTimers() {
    if (!state.timerId) {
      state.timerId = window.setInterval(updateClocksAndCountdowns, 1000);
    }
    if (!state.pollId) {
      pollMonitorFeeds();
      state.pollId = window.setInterval(pollMonitorFeeds, 2500);
    }
    if (!state.tickPollId) {
      state.tickPollId = window.setInterval(pollMonitorTicks, 1000);
    }
  }

  async function pollMonitorTicks() {
    try {
      const resp = await fetch("/api/ticks?t=" + Date.now(), { cache: "no-store" });
      if (!resp.ok) return;
      const data = await resp.json();
      const ticks = data?.ticks || {};
      for (const [sym, tick] of Object.entries(ticks)) {
        if (!tick) continue;
        const priceEl = document.getElementById(`tmPrice_${sym}`);
        const spreadEl = document.getElementById(`tmSpread_${sym}`);
        const newPrice = typeof tick.price === "number" ? tick.price : parseFloat(tick.price);
        if (priceEl && !isNaN(newPrice) && newPrice > 0) {
          const digits = tick.digits || (sym.includes("JPY") ? 3 : 5);
          const oldPrice = state.lastPrices[sym] !== undefined ? state.lastPrices[sym] : parseFloat(priceEl.textContent);
          state.lastPrices[sym] = newPrice;
          priceEl.textContent = newPrice.toFixed(digits);
          if (!isNaN(oldPrice) && Math.abs(newPrice - oldPrice) > 1e-7) {
            const cls = newPrice > oldPrice ? "tm-price-flash-up" : "tm-price-flash-down";
            priceEl.classList.remove("tm-price-flash-up", "tm-price-flash-down");
            void priceEl.offsetWidth;
            priceEl.classList.add(cls);
            window.setTimeout(() => priceEl.classList.remove("tm-price-flash-up", "tm-price-flash-down"), 650);
          }
        }
        if (spreadEl && typeof tick.spread_pips === "number") {
          const existing = spreadEl.textContent.split("/");
          const basisTxt = existing[1] ? existing[1].trim() : "--";
          spreadEl.textContent = `${tick.spread_pips.toFixed(1)}p / ${basisTxt}`;
        }
      }
    } catch (_err) {
      // Non-fatal background tick error
    }
  }

  async function pollMonitorFeeds() {
    try {
      const [stResp, decResp, conResp] = await Promise.all([
        fetch("/api/state?t=" + Date.now(), { cache: "no-store" }),
        fetch(`/api/decisions?filter=ALL&limit=300&t=${Date.now()}`, { cache: "no-store" }),
        fetch("/api/console?tail=200&t=" + Date.now(), { cache: "no-store" }),
      ]);
      if (stResp.ok) {
        state.supState = await stResp.json();
      }
      if (decResp.ok) {
        const dJson = await decResp.json();
        state.acceptedToday = Number(dJson.accepted_today || 0);
        state.rejectedToday = Number(dJson.rejected_today || 0);
        state.totalMatched = Number(dJson.total_matched || 0);
        state.decisions = Array.isArray(dJson.decisions) ? dJson.decisions : [];
      }
      if (conResp.ok) {
        const cJson = await conResp.json();
        state.consoleLines = Array.isArray(cJson.console_lines) ? cJson.console_lines : [];
        state.consoleRawEvents = Array.isArray(cJson.event_lines) ? cJson.event_lines : [];
        state.formattedEvents = Array.isArray(cJson.formatted_events) ? cJson.formatted_events : [];
        state.consoleSummary = cJson.summary && typeof cJson.summary === "object" ? cJson.summary : null;
        if (cJson.console_log_path) state.consoleLogPath = String(cJson.console_log_path);
      }
      renderHeaderAndKpis();
      renderConsoleLog();
    } catch (err) {
      console.warn("[ADAM Terminal Monitor] Feed poll warning:", err);
    }
  }

  function updateClocksAndCountdowns() {
    const now = new Date();
    const utcEl = document.getElementById("tmClockUtc");
    const istEl = document.getElementById("tmClockIst");
    if (utcEl) utcEl.textContent = fmtClockUtc(now);
    if (istEl) istEl.textContent = fmtClockIst(now);

    const sp = state.dash?.scanner_process || {};
    const active = Boolean(sp.is_running) && Boolean(state.dash?.broker?.connected);
    const nowMs = Date.now();

    const updateBar = (cdId, barId, targetMs, intervalSec) => {
      const cdEl = document.getElementById(cdId);
      const barEl = document.getElementById(barId);
      if (!cdEl || !barEl) return;
      if (!active || !targetMs) {
        cdEl.textContent = active ? "--:--" : "PAUSED";
        barEl.style.width = "0%";
        return;
      }
      const remSec = Math.max(0, (targetMs - nowMs) / 1000);
      cdEl.textContent = fmtMmSs(remSec);
      const total = Math.max(1, Number(intervalSec || 120));
      const pct = Math.max(0, Math.min(100, ((total - remSec) / total) * 100));
      barEl.style.width = `${pct.toFixed(1)}%`;
    };

    updateBar("tmCdSwing", "tmBarSwing", state.swingTargetMs, sp.swing?.cadence_seconds || 300);
    updateBar("tmCdScalp", "tmBarScalp", state.scalpTargetMs, sp.scalp?.cadence_seconds || 120);
  }

  function renderHeaderAndKpis() {
    const dash = state.dash || {};
    const sup = state.supState || {};
    const sp = dash.scanner_process || {};
    const br = dash.broker || {};
    const matrix = Array.isArray(dash.pair_matrix) ? dash.pair_matrix : [];

    const isRunning = Boolean(sp.is_running ?? sup.scanner_running);
    const killSwitch = Boolean(sp.kill_switch_active ?? sup.kill_switch_active);
    const pid = sp.worker_pid ?? sup.worker_pid;
    const mt5Ok = Boolean(br.connected ?? sup.mt5_process_running);
    const hbSec = Number(sp.heartbeat_seconds_ago ?? 999);

    const setChip = (id, text, cls) => {
      const el = document.getElementById(id);
      if (!el) return;
      el.textContent = text;
      el.className = `tm-chip ${cls || ""}`.trim();
    };

    setChip(
      "tmChipRunner",
      killSwitch ? "RUNNER: KILL_SWITCH" : (isRunning ? `RUNNER: ACTIVE (PID ${pid || "--"})` : "RUNNER: STOPPED"),
      isRunning ? "ok" : "bad"
    );
    setChip("tmChipMt5", mt5Ok ? "MT5: CONNECTED" : "MT5: DISCONNECTED", mt5Ok ? "ok" : "bad");
    setChip("tmChipAccount", `${br.account_mode || "DEMO"} #${br.account || "--"} · ${br.server || "MetaQuotes-Demo"}`, "info");
    setChip(
      "tmChipSession",
      sp.session_active ? `24/5 FX ACTIVE (Flat ${sp.weekend_flat_utc || "20:45"} UTC)` : `WEEKEND FLAT (${sp.weekend_flat_utc || "20:45"} UTC)`,
      sp.session_active ? "ok" : "warn"
    );
    setChip("tmChipHeartbeat", hbSec < 900 ? `HEARTBEAT: ${hbSec.toFixed(0)}s AGO` : "HEARTBEAT: WAITING", hbSec < 360 ? "ok" : "warn");

    const swp = sp.sweep_activity || {};
    const swpText = swp.in_progress
      ? `SWEEPING ${swp.active_mode || "SCAN"} ${swp.completed_pairs ?? 0}/${swp.total_pairs ?? 12} · NEXT ${swp.next_pair || "--"}`
      : `SWEEP ${swp.completed_pairs ?? 0}/${swp.total_pairs ?? 12} · LAST ${swp.last_pair || "--"}`;
    setChip("tmChipSweep", swpText, swp.in_progress ? "warn" : "info");

    const isReadonly = Boolean(dash.readonly || sup.readonly);
    const toggleBtn = document.getElementById("tmBtnToggleRunner");
    if (toggleBtn) {
      if (isReadonly) {
        toggleBtn.disabled = true;
        toggleBtn.textContent = "🔒 Read-Only Share";
        toggleBtn.className = "tm-btn";
      } else {
        toggleBtn.disabled = false;
        toggleBtn.textContent = isRunning ? "■ Stop Runner (KILL_SWITCH)" : "▶ Start V7 Runner";
        toggleBtn.className = isRunning ? "tm-btn tm-btn-danger" : "tm-btn tm-btn-primary";
      }
    }
    const mt5Btn = document.getElementById("tmBtnLaunchMt5");
    if (mt5Btn) {
      mt5Btn.disabled = isReadonly;
      mt5Btn.textContent = mt5Ok ? "MT5 Running" : "Launch MT5";
    }

    const swFrozen = matrix.filter((r) => r.swing?.is_frozen).length;
    const scFrozen = matrix.filter((r) => r.scalp?.is_frozen).length;
    const swFrozenEl = document.getElementById("tmSwingFrozenBadge");
    const scFrozenEl = document.getElementById("tmScalpFrozenBadge");
    if (swFrozenEl) swFrozenEl.textContent = `Frozen VA ${swFrozen}/${matrix.length || 12}`;
    if (scFrozenEl) scFrozenEl.textContent = `Frozen VA ${scFrozen}/${matrix.length || 12}`;

    const swLast = document.getElementById("tmSwingLastBar");
    const scLast = document.getElementById("tmScalpLastBar");
    if (swLast) swLast.textContent = `Bar: ${fmtIsoTimes(sp.swing?.last_scan_utc)}`;
    if (scLast) scLast.textContent = `Bar: ${fmtIsoTimes(sp.scalp?.last_scan_utc)}`;

    const swSig = document.getElementById("tmSwingSignals");
    const scSig = document.getElementById("tmScalpSignals");
    if (swSig) swSig.textContent = `Sig ${sp.swing?.signals_emitted || 0} · Ord ${sp.swing?.orders_sent || 0}`;
    if (scSig) scSig.textContent = `Sig ${sp.scalp?.signals_emitted || 0} · Ord ${sp.scalp?.orders_sent || 0}`;

    const accEl = document.getElementById("tmKpiAccepted");
    const rejEl = document.getElementById("tmKpiRejected");
    if (accEl) accEl.textContent = String(state.acceptedToday);
    if (rejEl) rejEl.textContent = String(state.rejectedToday);

    const eqEl = document.getElementById("tmKpiEquity");
    if (eqEl) {
      const eq = Number(br.equity || 0);
      eqEl.textContent = "$" + eq.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    }
    const openCnt = Array.isArray(dash.active_positions) ? dash.active_positions.length : 0;
    const pendCnt = Array.isArray(dash.pending_orders) ? dash.pending_orders.length : 0;
    const actEl = document.getElementById("tmKpiActiveCount");
    const riskCapsEl = document.getElementById("tmRiskCapsLbl");
    const dailyEl = document.getElementById("tmKpiDailyCap");
    if (actEl) actEl.textContent = `${openCnt} Open · ${pendCnt} Pending`;
    if (riskCapsEl) riskCapsEl.textContent = `${Number(sp.scalp_risk_pct || 0.25).toFixed(2)}% / ${Number(sp.swing_risk_pct || 0.50).toFixed(2)}% Risk`;
    if (dailyEl) dailyEl.textContent = `Daily Cap -${Number(sp.daily_loss_pct || 1.50).toFixed(2)}%`;

    updateClocksAndCountdowns();
  }

  function renderMatrix() {
    const tbody = document.getElementById("tmMatrixBody");
    if (!tbody || !state.dash) return;

    const dash = state.dash;
    const threshold = Number(dash.scanner_process?.brain_gate_threshold || 70.0);
    const universe = dash.universe_instruments || {};
    const matrix = Array.isArray(dash.pair_matrix) ? dash.pair_matrix : [];
    const byPair = new Map(matrix.map((r) => [fmtPair(r.pair), r]));

    const rows = MAJOR_12.map((pair) => {
      const row = byPair.get(pair) || universe[pair] || { pair, symbol: pair.replace("_", "") };
      const sw = row.swing || {};
      const sc = row.scalp || {};
      const swCls = classifyModeStatus(sw, threshold);
      const scCls = classifyModeStatus(sc, threshold);
      const best = scCls.cls === "accept" || (scCls.cls !== "paused" && Number(sc.score || 0) >= Number(sw.score || 0) && swCls.cls !== "accept")
        ? { mode: "SCALP", diag: sc, tag: scCls }
        : { mode: "SWING", diag: sw, tag: swCls };
      return { pair, row, sw, sc, swCls, scCls, best };
    }).filter((item) => {
      if (state.matrixFilter === "ACCEPT" && item.best.tag.cls !== "accept") return false;
      if (state.matrixFilter === "WATCH" && item.best.tag.cls !== "watch") return false;
      if (state.matrixFilter === "REJECT" && item.best.tag.cls !== "reject" && item.best.tag.cls !== "paused") return false;
      if (state.searchQuery) {
        const hay = `${item.pair} ${item.sw.reason || ""} ${item.sw.stage || ""} ${item.sc.reason || ""} ${item.sc.stage || ""}`.toLowerCase();
        if (!hay.includes(state.searchQuery)) return false;
      }
      return true;
    });

    if (!rows.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="tm-empty">No pairs match the current filter.</td></tr>`;
      return;
    }

    const fmtCell = (diag, cls) => {
      const score = Number(diag.score || 0);
      const scoreTxt = score > 0 ? `${score.toFixed(1)}/100` : "--/100";
      const dir = diag.direction === "BUY" ? "▲ BUY" : (diag.direction === "SELL" ? "▼ SELL" : "— FLAT");
      const frozenTxt = diag.is_frozen ? "FROZEN VA" : "DEV VA";
      const pocTxt = `POC ${diag.poc_maturity ?? 0}/${diag.poc_required ?? 12}`;
      const stageReason = diag.reason && diag.reason !== diag.stage
        ? `${diag.stage || ""} · ${diag.reason}`
        : (diag.stage || diag.reason || "Awaiting bar");
      return `
        <div class="tm-cell-top">
          <span class="tm-badge ${cls.cls}">${esc(cls.label)}</span>
          <strong class="num">${esc(scoreTxt)}</strong>
          <span class="tm-dir">${esc(dir)}</span>
          <span class="tm-mini">${esc(frozenTxt)} · ${esc(pocTxt)}</span>
        </div>
        <div class="tm-cell-reason">${esc(stageReason)}</div>
      `;
    };

    tbody.innerHTML = rows.map((item) => {
      const { pair, row, sw, sc, swCls, scCls, best } = item;
      const openTag = row.has_open_position
        ? `<span class="tm-badge accept">OPEN</span>`
        : (row.has_pending_order ? `<span class="tm-badge watch">LIMIT</span>` : "");
      const refRp = best.diag.ref_profile || sw.ref_profile || sc.ref_profile;
      const vaTxt = refRp && refRp.poc
        ? `VAL ${fmtPrice(refRp.val, pair)} / POC ${fmtPrice(refRp.poc, pair)} / VAH ${fmtPrice(refRp.vah, pair)}`
        : "Warming VA...";
      const symClean = pair.replace("_", "");
      if (typeof row.price === "number" && row.price > 0 && state.lastPrices[symClean] === undefined) {
        state.lastPrices[symClean] = row.price;
      }
      const sprdVal = row.live_spread_pips != null ? row.live_spread_pips : best.diag.spread_pips;
      const sprd = sprdVal != null ? `${Number(sprdVal).toFixed(1)}p` : "--";
      const basis = best.diag.basis_pips != null ? `${Number(best.diag.basis_pips).toFixed(1)}p` : "--";

      return `
        <tr class="tm-row-${best.tag.cls}">
          <td>
            <div class="tm-pair-line"><strong>${esc(pair)}</strong> ${openTag}</div>
            <div class="tm-muted num" id="tmPrice_${esc(symClean)}">${esc(fmtPrice(row.price, pair))}</div>
          </td>
          <td>${fmtCell(sw, swCls)}</td>
          <td>${fmtCell(sc, scCls)}</td>
          <td class="num tm-va-cell">${esc(vaTxt)}</td>
          <td class="num" id="tmSpread_${esc(symClean)}">${esc(sprd)} / ${esc(basis)}</td>
          <td>
            <span class="tm-badge ${best.tag.cls}">${esc(best.tag.label)}</span>
            <div class="tm-muted">[${esc(best.mode)}]</div>
          </td>
        </tr>
      `;
    }).join("");
  }

  function renderBrackets() {
    const tbody = document.getElementById("tmPositionsBody");
    const summaryEl = document.getElementById("tmBracketSummary");
    if (!tbody || !state.dash) return;

    const open = Array.isArray(state.dash.active_positions) ? state.dash.active_positions : [];
    const pend = Array.isArray(state.dash.pending_orders) ? state.dash.pending_orders : [];
    if (summaryEl) summaryEl.textContent = `${open.length} Open · ${pend.length} Pending Limits`;

    const all = [...open, ...pend];
    if (!all.length) {
      tbody.innerHTML = `<tr><td colspan="10" class="tm-empty">No open positions or pending limit orders right now.</td></tr>`;
      return;
    }

    tbody.innerHTML = all.map((p) => {
      const statusCls = p.status === "OPEN" || p.status === "PARTIAL_FILL" ? "accept" : "watch";
      const sideCls = p.action === "BUY" ? "tm-pos" : "tm-neg";
      const timerTxt = p.status === "PENDING_LIMIT"
        ? `TTL ${p.bars_elapsed || 0}/${p.limit_ttl_bars || 12}`
        : `Hold ${p.bars_held || 0}/${p.max_hold_bars || 48}`;
      return `
        <tr>
          <td class="num"><strong>${esc(p.idea_id || "--")}</strong><div class="tm-muted">#${esc(p.t1_ticket || p.ticket || "--")} / #${esc(p.t2_ticket || "--")}</div></td>
          <td><strong>${esc(p.pair)}</strong><div class="tm-muted">${esc(String(p.mode || "").toUpperCase())}</div></td>
          <td><span class="${sideCls}"><strong>${esc(p.action)}</strong></span><div class="tm-muted">${esc(p.setup || "")}@${esc(p.edge || "")}</div></td>
          <td class="num">${Number(p.lots || 0).toFixed(2)}L</td>
          <td class="num">${esc(fmtPrice(p.open_price, p.pair))}</td>
          <td class="num tm-neg">${esc(fmtPrice(p.sl, p.pair))}</td>
          <td class="num tm-pos">${esc(fmtPrice(p.t1, p.pair))} / ${esc(fmtPrice(p.tp, p.pair))}</td>
          <td class="num">${Number(p.risk_pct || 0).toFixed(2)}%</td>
          <td class="num">${esc(timerTxt)}</td>
          <td><span class="tm-badge ${statusCls}">${esc(p.status || "OPEN")}</span></td>
        </tr>
      `;
    }).join("");
  }

  function _classifyConsoleLine(lineText) {
    const low = String(lineText || "").toLowerCase();
    if (low.includes("error") || low.includes("traceback") || low.includes("mismatch") || low.includes("stale_feed")) {
      return "reject";
    }
    if (low.includes("order_exec(placed") || low.includes("order_exec(filled") || low.includes("order_plan") || low.includes("sweep done")) {
      return "accept";
    }
    if (low.includes("risk_reject") || low.includes("cancel(") || low.includes("launching adam v7") || low.includes("sweep start")) {
      return "warn";
    }
    if (low.includes("-> no_setup") || low.includes("-> already_evaluated")) {
      return "muted";
    }
    return "info";
  }

  function renderConsoleLog() {
    const psBody = document.getElementById("tmPsConsoleBody");
    const psMeta = document.getElementById("tmPsConsoleMeta");

    // Merge runner_console.log lines with newer formatted_events so UI never stalls at "Launching ADAM V7 runner..."
    const mergedPsLines = [];
    for (const rawLine of state.consoleLines) {
      const txt = String(rawLine ?? "").trimEnd();
      if (txt) mergedPsLines.push(txt);
    }
    const lastTsMatch = mergedPsLines.length
      ? mergedPsLines[mergedPsLines.length - 1].match(/^\[(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)\]/)
      : null;
    const lastConsoleSec = lastTsMatch ? Math.floor(Date.parse(lastTsMatch[1]) / 1000) : 0;
    const needsMergedFallback =
      mergedPsLines.length === 0 ||
      mergedPsLines[mergedPsLines.length - 1].includes("Launching ADAM V7 runner");

    for (const ev of state.formattedEvents.slice(-80)) {
      const evSec = ev.ts_utc ? Math.floor(Date.parse(ev.ts_utc) / 1000) : 0;
      const lineTxt = String(ev.text || "").trim();
      if (!lineTxt) continue;
      const bodyTxt = lineTxt.replace(/^\[[^\]]+\]\s*/, "");
      if (
        needsMergedFallback ||
        (evSec > lastConsoleSec && (!bodyTxt || !mergedPsLines.some((l) => l.includes(bodyTxt))))
      ) {
        mergedPsLines.push(lineTxt);
      }
    }
    const tailMerged = mergedPsLines.slice(-120);

    if (psMeta) psMeta.textContent = `${tailMerged.length} live lines`;
    if (psBody) {
      if (!tailMerged.length) {
        psBody.innerHTML = `<div class="tm-console-line muted">[EMPTY] Awaiting live scanner output...</div>`;
      } else {
        psBody.innerHTML = tailMerged.map((line) => {
          const cls = _classifyConsoleLine(line);
          return `<div class="tm-console-line ${cls}">${esc(line)}</div>`;
        }).join("");
        psBody.scrollTop = psBody.scrollHeight;
      }
    }

    const sum = state.consoleSummary || {};
    const setSumChip = (id, text, cls) => {
      const el = document.getElementById(id);
      if (!el) return;
      el.textContent = text;
      el.className = `tm-chip num ${cls || ""}`.trim();
    };
    const scansCnt = Number(sum.scans || 0);
    const noSetupCnt = Number(sum.no_setup || 0);
    const belowCnt = Number(sum.score_below_threshold || 0);
    const ordersPlaced = Number(sum.orders_placed ?? sum.orders ?? 0);
    const ordersRej = Number(sum.orders_rejected || 0);
    const cancelsTotal = Number(sum.limit_cancels || 0);
    const cByR = sum.limit_cancels_by_reason && typeof sum.limit_cancels_by_reason === "object"
      ? sum.limit_cancels_by_reason
      : {};
    const cT1 = Number(cByR.LIMIT_T1_RUNAWAY || 0);
    const cVa = Number(cByR.LIMIT_VA_UNFROZEN || 0);
    const cTtl = Number(cByR.LIMIT_TTL_EXPIRED || 0);
    const riskRej = Number(sum.risk_rejects || 0);
    const errCnt = Number(sum.errors || 0);

    setSumChip("tmSumScans", `SCANS: ${scansCnt} (NO_SETUP ${noSetupCnt} · <70 ${belowCnt})`, "info");
    setSumChip(
      "tmSumOrders",
      ordersRej > 0 ? `ORDERS: ${ordersPlaced} placed (${ordersRej} rej)` : `ORDERS: ${ordersPlaced}`,
      ordersPlaced > 0 ? "ok" : "info"
    );
    setSumChip(
      "tmSumCancels",
      `CANCELS: ${cancelsTotal} (T1 ${cT1} · VA ${cVa} · TTL ${cTtl})`,
      cancelsTotal > 0 ? "warn" : "info"
    );
    setSumChip("tmSumRiskRejects", `RISK REJECTS: ${riskRej}`, riskRej > 0 ? "warn" : "info");
    setSumChip("tmSumErrors", `ERRORS: ${errCnt}`, errCnt > 0 ? "bad" : "ok");

    const rrMap = sum.reject_reasons && typeof sum.reject_reasons === "object" ? sum.reject_reasons : {};
    const rrEntries = Object.entries(rrMap).slice(0, 4).map(([rsn, info]) => {
      const cnt = typeof info === "object" && info !== null ? Number(info.count || 0) : Number(info || 0);
      const pairs = typeof info === "object" && info !== null && Array.isArray(info.pairs) && info.pairs.length
        ? ` (${info.pairs.join(",")})`
        : "";
      return `${rsn}=${cnt}${pairs}`;
    });
    setSumChip(
      "tmSumRejectReasons",
      rrEntries.length ? `TOP REJECTS: ${rrEntries.join(" · ")}` : "TOP REJECTS: None",
      rrEntries.length ? "warn" : ""
    );

    const body = document.getElementById("tmConsoleBody");
    const meta = document.getElementById("tmLogMeta");
    if (!body) return;

    const sourceEvents = state.formattedEvents.length
      ? [...state.formattedEvents].reverse()
      : state.decisions;

    const filteredEvents = sourceEvents.filter((ev) => {
      const evType = String(ev.event || "").toUpperCase();
      const dec = String(ev.decision || "").toUpperCase();
      const reason = String(ev.reason || "").toUpperCase();
      if (state.logFilter === "HIDE_NO_SETUP") {
        if (evType === "BAR_EVAL" && reason === "NO_SETUP") return false;
        if (
          evType === "SWEEP_TICK" &&
          (reason === "NO_SETUP" || reason === "ALREADY_EVALUATED")
        ) {
          return false;
        }
        return true;
      }
      if (state.logFilter === "ORDERS_CANCELS" || state.logFilter === "ORDERS_EXITS") {
        return (
          evType === "ORDER_EXEC" ||
          evType === "LIFECYCLE_ACTION" ||
          evType === "RECONCILE" ||
          (evType === "BAR_EVAL" && dec === "ACCEPTED") ||
          (evType === "SWEEP_TICK" && (reason.includes("ORDER_EXEC") || reason.includes("CANCEL(") || reason.includes("CLOSE(")))
        );
      }
      if (state.logFilter === "REJECTS") {
        return (
          evType === "RISK_REJECT" ||
          (evType === "ORDER_EXEC" && dec === "REJECTED") ||
          (evType === "BAR_EVAL" && dec === "REJECTED" && reason !== "NO_SETUP") ||
          (evType === "SWEEP_TICK" && (reason.includes("RISK_REJECT") || reason.includes("SCORE_BELOW_THRESHOLD") || reason.includes("SPIKE_BAR")))
        );
      }
      if (state.logFilter === "ERRORS") {
        return (
          evType === "ERROR" ||
          evType === "STALE_FEED" ||
          evType === "ACCOUNT_MISMATCH_PAUSED" ||
          evType === "TRADING_DISABLED_PAUSED" ||
          evType === "KILL_SWITCH" ||
          (evType === "SWEEP_TICK" && reason.includes("STALE_FEED"))
        );
      }
      return true;
    });

    if (meta) meta.textContent = `${filteredEvents.length} shown (${state.logFilter})`;

    if (!filteredEvents.length) {
      body.innerHTML = `<div class="tm-console-line muted">[EMPTY] No logged events for filter "${esc(state.logFilter)}".</div>`;
      return;
    }

    body.innerHTML = filteredEvents.slice(0, 100).map((ev) => {
      if (ev.text && ev.ts_utc) {
        const dec = String(ev.decision || "SYSTEM").toUpperCase();
        const rawEv = String(ev.event || "").toUpperCase();
        const cls = rawEv === "SWEEP_DONE"
          ? "info"
          : (rawEv === "SWEEP_TICK"
            ? _classifyConsoleLine(ev.text)
            : (dec === "ACCEPTED" ? "accept" : (dec === "CLOSED" ? "warn" : (dec === "SYSTEM" ? "info" : "reject"))));
        return `<div class="tm-console-line ${cls}">${esc(ev.text)}</div>`;
      }
      const dec = String(ev.decision || "SYSTEM").toUpperCase();
      const rawEv = String(ev.event || ev.stage || "EVENT").toUpperCase();
      const pair = ev.pair && ev.pair !== "-" ? ev.pair : "SYSTEM";
      const mode = ev.mode && ev.mode !== "-" ? ev.mode : "-";
      const scoreBit = ev.confluence_score != null ? `score=${Number(ev.confluence_score).toFixed(1)} ` : "";
      const bracketBit = ev.entry ? `@ ${ev.entry} SL ${ev.sl || "--"} T1/T2 ${ev.tp || "--"} ` : "";
      const cls = dec === "ACCEPTED" ? "accept" : (dec === "CLOSED" ? "warn" : (dec === "SYSTEM" ? "info" : "reject"));
      return `
        <div class="tm-console-line ${cls}">
          <span class="tm-ts">[${esc(fmtIsoTimes(ev.timestamp_utc))}]</span>
          <span class="tm-tag">[${esc(rawEv)}]</span>
          <span class="tm-pair">${esc(pair)}/${esc(mode)}</span>
          <span class="tm-msg">${esc(ev.stage || dec)} · ${esc(scoreBit)}${esc(bracketBit)}${esc(ev.reason || "")}</span>
        </div>
      `;
    }).join("");
  }

  function renderAll() {
    ensureMounted();
    if (!state.dash) return;
    renderHeaderAndKpis();
    renderMatrix();
    renderBrackets();
  }

  window.updateTerminalMonitorTelemetry = (data) => {
    state.dash = data;
    const sp = data?.scanner_process || {};
    const nowMs = Date.now();
    state.swingTargetMs = nowMs + Math.max(0, Number(sp.swing?.next_scan_seconds || 0)) * 1000;
    state.scalpTargetMs = nowMs + Math.max(0, Number(sp.scalp?.next_scan_seconds || 0)) * 1000;
    renderAll();
  };

  window.renderTerminalMonitor = () => {
    ensureMounted();
    if (window._latestTelemetry && !state.dash) {
      window.updateTerminalMonitorTelemetry(window._latestTelemetry);
    } else {
      renderAll();
    }
    pollMonitorFeeds();
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => ensureMounted());
  } else {
    ensureMounted();
  }
})();
