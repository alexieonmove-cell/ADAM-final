/* =========================================
   ADAM V7 — LIVE BRAIN RADAR OBSERVATORY
   Real-time 12-pair polar scanner scope,
   Auction Market Value Area & V7 Score telemetry.
   100% bound to `/adam_dashboard_state.json`.
   ========================================= */
(() => {
  "use strict";

  const PAIR_ORDER = [
    "EUR_USD", "GBP_USD", "USD_JPY", "USD_CHF",
    "AUD_USD", "USD_CAD", "NZD_USD", "EUR_GBP",
    "EUR_JPY", "GBP_JPY", "EUR_AUD", "AUD_JPY",
  ];

  const state = {
    data: null,
    modeFilter: "ALL",      // ALL | SWING | SCALP
    statusFilter: "ALL",    // ALL | ACCEPT | WATCH | REJECT
    search: "",
    selectedPair: "EUR_USD",
    hoverPair: null,
    lastSweptLabel: "",
    sweepAngle: -Math.PI / 2,
    lastFrameMs: 0,
    blips: [],
    pings: {},              // pair -> 0..1 glow decay when sweep beam crosses azimuth
    rafId: null,
    countdownTimerId: null,
    mounted: false,
    swingTargetMs: 0,
    scalpTargetMs: 0,
    lastTelemetryEpochMs: 0,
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
    if (clean.includes("_")) return clean.replace("_", "/");
    return clean.length === 6 ? `${clean.slice(0, 3)}/${clean.slice(3)}` : clean || "—";
  };

  const canonicalPair = (raw) => {
    const clean = String(raw || "").trim().toUpperCase().replace("/", "");
    return clean.includes("_")
      ? clean
      : (clean.length === 6 ? `${clean.slice(0, 3)}_${clean.slice(3)}` : clean);
  };

  const fmtCountdown = (sec) => {
    if (!Number.isFinite(sec) || sec <= 0) return "DUE";
    const s = Math.max(0, Math.floor(sec));
    const m = Math.floor(s / 60);
    const rem = s % 60;
    return `${String(m).padStart(2, "0")}:${String(rem).padStart(2, "0")}`;
  };

  const fmtShortUtc = (iso) => {
    if (!iso) return "—";
    const s = String(iso);
    if (s.length >= 19) return `${s.slice(11, 19)} UTC`;
    return s;
  };

  const fmtPrice = (val, pair) => {
    const n = Number(val);
    if (!Number.isFinite(n) || n <= 0) return "—";
    const digits = String(pair || "").toUpperCase().includes("JPY") ? 3 : 5;
    return n.toFixed(digits);
  };

  function isLightTheme() {
    return document.documentElement.dataset.theme === "light";
  }

  function normalizeEngineDiag(rawDiag, fallbackInstDiag, gateThreshold) {
    const d = rawDiag && typeof rawDiag === "object" ? rawDiag : null;
    const f = fallbackInstDiag && typeof fallbackInstDiag === "object" ? fallbackInstDiag : null;
    if (!d && !f) {
      return {
        available: false,
        score: 0,
        scoreComponents: {},
        direction: "NEUTRAL",
        stage: "PENDING",
        statusClass: "reject",
        statusLabel: "PENDING",
        reason: "Awaiting next aligned closed bar.",
        spreadPips: null,
        basisPips: null,
        isFrozen: false,
        pocMaturity: 0,
        pocRequired: 12,
        refProfile: null,
        setup: null,
        edge: null,
        entry: null,
        sl: null,
        t1: null,
        t2: null,
        barCloseUtc: null,
      };
    }

    const src = d || f;
    const score = Number(src.score ?? src.confluence_score ?? 0) || 0;
    const scoreComponents = (src.score_components && typeof src.score_components === "object")
      ? src.score_components
      : {};
    const stage = String(src.stage || "PENDING").toUpperCase();
    const rawStatus = String(src.status || "REJECTED").toUpperCase();
    const direction = String(src.direction || "NEUTRAL").toUpperCase();
    const reason = String(src.reason || src.verdict || stage);

    const isPaused = stage === "MODE_DISABLED" || rawStatus === "PAUSED";
    const isAccepted = !isPaused && (
      rawStatus === "ACCEPTED" || rawStatus === "ACCEPT" ||
      stage === "MT5_ORDER_FILLED" || stage === "SIGNAL_EMITTED"
    );
    const isWatch = !isPaused && !isAccepted && score >= Math.max(50, gateThreshold - 20);

    let statusClass = "reject";
    let statusLabel = "REJECTED";
    if (isPaused) {
      statusClass = "paused";
      statusLabel = "PAUSED";
    } else if (isAccepted) {
      statusClass = "accept";
      statusLabel = stage === "MT5_ORDER_FILLED" ? "FILLED" : "ACCEPTING";
    } else if (isWatch) {
      statusClass = "watch";
      statusLabel = "WATCHING";
    }

    return {
      available: true,
      score,
      scoreComponents,
      direction,
      stage,
      statusClass,
      statusLabel,
      reason,
      spreadPips: src.spread_pips ?? null,
      basisPips: src.basis_pips ?? null,
      isFrozen: Boolean(src.is_frozen),
      pocMaturity: Number(src.poc_maturity ?? 0),
      pocRequired: Number(src.poc_required ?? 12),
      refProfile: src.ref_profile || null,
      setup: src.setup || null,
      edge: src.edge || null,
      entry: src.entry ?? null,
      sl: src.sl ?? null,
      t1: src.t1 ?? null,
      t2: src.t2 ?? src.tp ?? null,
      barCloseUtc: src.bar_close_utc ?? null,
    };
  }

  function buildNormalizedPairs(data) {
    const sp = data?.scanner_process || {};
    const gateThreshold = Number(sp.brain_gate_threshold || 70);
    const matrix = Array.isArray(data?.pair_matrix) ? data.pair_matrix : [];
    const universe = data?.universe_instruments || {};
    const openList = Array.isArray(data?.active_positions) ? data.active_positions : [];

    const matrixMap = new Map();
    matrix.forEach((row) => {
      if (row && row.pair) matrixMap.set(canonicalPair(row.pair), row);
    });

    const openByPair = new Map();
    openList.forEach((pos) => {
      const p = canonicalPair(pos.pair || pos.symbol);
      if (!openByPair.has(p)) openByPair.set(p, []);
      openByPair.get(p).push(pos);
    });

    const orderedPairs = Array.from(
      new Set([
        ...PAIR_ORDER,
        ...matrix.map((r) => canonicalPair(r.pair)).filter(Boolean),
        ...Object.values(universe).map((u) => canonicalPair(u.pair || u.symbol)).filter(Boolean),
      ])
    ).slice(0, 12);

    return orderedPairs.map((pair, idx) => {
      const sym = pair.replace("_", "");
      const mRow = matrixMap.get(pair) || {};
      const uRow = universe[pair] || universe[sym] || {};

      const swing = normalizeEngineDiag(mRow.swing, uRow.swing, gateThreshold);
      const scalp = normalizeEngineDiag(mRow.scalp, uRow.scalp, gateThreshold);

      // Select focused diagnostic according to modeFilter
      let primary = swing;
      let primaryMode = "SWING";
      if (state.modeFilter === "SCALP") {
        primary = scalp;
        primaryMode = "SCALP";
      } else if (state.modeFilter === "SWING") {
        primary = swing;
        primaryMode = "SWING";
      } else {
        // ALL mode: prefer accepting engine, else higher score
        const swAcc = swing.statusClass === "accept" ? 1 : 0;
        const scAcc = scalp.statusClass === "accept" ? 1 : 0;
        if (scAcc > swAcc || (scAcc === swAcc && scalp.score > swing.score)) {
          primary = scalp;
          primaryMode = "SCALP";
        }
      }

      const positions = openByPair.get(pair) || [];
      return {
        index: idx,
        pair,
        symbol: sym,
        label: fmtPair(pair),
        price: Number(uRow.price || 0),
        digits: Number(uRow.digits || (sym.includes("JPY") ? 3 : 5)),
        swing,
        scalp,
        primary,
        primaryMode,
        openPositions: positions,
        hasPosition: positions.length > 0,
      };
    });
  }

  function ensureMounted() {
    const view = document.getElementById("activityView");
    if (!view || state.mounted) return view;

    view.innerHTML = `
      <div class="br-root" id="brainRadarRoot">
        <!-- Proof-of-Life Health Header -->
        <section class="glass br-health-strip" aria-label="Scanner Health Telemetry">
          <div class="br-health-main">
            <div class="br-status-badge" id="brEngineStatusBadge" data-state="offline">
              <span class="br-status-dot"></span>
              <span id="brEngineStatusText">SYNCING</span>
            </div>
            <div class="br-health-meta">
              <div class="br-health-title" id="brHealthHeadline">ADAM V7 Live Brain Radar</div>
              <div class="br-health-sub" id="brHealthSubline">
                Connecting to ADAM V7 OANDA + MT5 runtime telemetry...
              </div>
            </div>
          </div>

          <div class="br-clocks-group">
            <div class="br-clock-card">
              <div class="br-clock-top">
                <span class="br-clock-mode">SWING <small>H4→M15</small></span>
                <span class="br-clock-timer" id="brSwingTimer">--:--</span>
              </div>
              <div class="br-clock-stats" id="brSwingStats">0/12 scanned · Signals 0 · Orders 0</div>
            </div>
            <div class="br-clock-card">
              <div class="br-clock-top">
                <span class="br-clock-mode">SCALP <small>M15→M5</small></span>
                <span class="br-clock-timer" id="brScalpTimer">--:--</span>
              </div>
              <div class="br-clock-stats" id="brScalpStats">0/12 scanned · Signals 0 · Orders 0</div>
            </div>
          </div>
        </section>

        <!-- Primary 2-Column Radar Observatory -->
        <section class="br-hero-grid">
          <!-- Left: Polar Radar Scope -->
          <article class="glass br-panel br-scope-panel">
            <div class="br-panel-head">
              <div>
                <h2>12-Pair Polar Radar</h2>
                <div class="br-muted" id="brRadarSweepInfo">Waiting for next radar sweep...</div>
              </div>
              <div class="br-mode-tabs" role="group" aria-label="Engine horizon filter">
                <button type="button" class="br-pill active" data-br-mode="ALL">Best</button>
                <button type="button" class="br-pill" data-br-mode="SWING">Swing</button>
                <button type="button" class="br-pill" data-br-mode="SCALP">Scalp</button>
              </div>
            </div>

            <div class="br-canvas-stage" id="brCanvasStage">
              <canvas id="brainRadarCanvas" aria-label="Live 12-pair brain scanner radar"></canvas>
              <div class="br-hover-tip" id="brHoverTip" hidden></div>
            </div>

            <div class="br-legend">
              <span class="br-legend-item"><i class="br-dot accept"></i> Accepting (&ge;70 Bullseye)</span>
              <span class="br-legend-item"><i class="br-dot watch"></i> Watching (50–69 Middle Ring)</span>
              <span class="br-legend-item"><i class="br-dot reject"></i> Rejecting (&lt;50 Outer Ring)</span>
              <span class="br-legend-item"><i class="br-dot open"></i> Open MT5 Position</span>
            </div>
          </article>

          <!-- Right: Live Tallies + Selected Pair Gate Inspector -->
          <div class="br-right-col">
            <div class="br-tallies">
              <article class="glass br-tally accept">
                <div class="br-tally-label">Accepting (&ge;70)</div>
                <div class="br-tally-val" id="brCountAccept">0</div>
                <div class="br-tally-sub" id="brListAccept">None ready yet</div>
              </article>
              <article class="glass br-tally watch">
                <div class="br-tally-label">Forming (50–69)</div>
                <div class="br-tally-val" id="brCountWatch">0</div>
                <div class="br-tally-sub" id="brListWatch">Monitoring structure</div>
              </article>
              <article class="glass br-tally reject">
                <div class="br-tally-label">Rejecting / Blocked</div>
                <div class="br-tally-val" id="brCountReject">12</div>
                <div class="br-tally-sub" id="brListReject">Protected by V7 gates</div>
              </article>
            </div>

            <article class="glass br-panel br-inspector" id="brInspectorPanel">
              <div class="br-panel-head">
                <div>
                  <h2 id="brInspPairTitle">EUR/USD — Gate Inspector</h2>
                  <div class="br-muted" id="brInspPairSub">Click any radar blip or pair row below to inspect gates</div>
                </div>
                <span class="br-verdict-badge reject" id="brInspOverallBadge">REJECTED</span>
              </div>

              <div class="br-insp-grid" id="brInspectorBody"></div>
            </article>
          </div>
        </section>

        <!-- Bottom: Full 12-Pair Accept/Reject Matrix + Recent Decisions -->
        <section class="glass br-panel br-matrix-panel">
          <div class="br-matrix-toolbar">
            <div>
              <h2>Live 12-Pair Brain Decisions (Accepting vs Rejecting)</h2>
              <div class="br-muted" id="brMatrixSub">Real-time dual-engine gate status across all 12 configured pairs</div>
            </div>

            <div class="br-toolbar-controls">
              <div class="br-filter-group" role="group" aria-label="Filter pairs by brain decision">
                <button type="button" class="br-pill active" data-br-filter="ALL">All (12)</button>
                <button type="button" class="br-pill" data-br-filter="ACCEPT">Accepting</button>
                <button type="button" class="br-pill" data-br-filter="WATCH">Watching</button>
                <button type="button" class="br-pill" data-br-filter="REJECT">Rejecting</button>
              </div>
              <input
                type="search"
                id="radarSearch"
                class="br-search"
                aria-label="Search pairs or rejection reasons"
                placeholder="Search pair, gate, or reason...">
            </div>
          </div>

          <div class="br-table-wrap">
            <table class="br-table">
              <thead>
                <tr>
                  <th>Pair &amp; Quote</th>
                  <th>SWING (H4→M15)</th>
                  <th>SCALP (M15→M5)</th>
                  <th>Status</th>
                  <th>Spread / Basis</th>
                  <th>Brain Gate Reason</th>
                </tr>
              </thead>
              <tbody id="brMatrixBody"></tbody>
            </table>
          </div>
        </section>

        <section class="glass br-panel br-feed-panel">
          <div class="br-panel-head">
            <div>
              <h2>Recent Execution &amp; Gate Log</h2>
              <div class="br-muted">Latest live records from logs/live_events.jsonl (Accepted, Lifecycle, System &amp; Filtered)</div>
            </div>
            <span class="br-muted" id="brFeedCounts">—</span>
          </div>
          <div class="br-feed-list" id="brFeedList"></div>
        </section>
      </div>
    `;

    bindEvents(view);
    ensureRadarLoop();
    state.mounted = true;
    return view;
  }

  function bindEvents(view) {
    view.addEventListener("click", (e) => {
      const modeBtn = e.target.closest("[data-br-mode]");
      if (modeBtn) {
        state.modeFilter = modeBtn.dataset.brMode || "ALL";
        view.querySelectorAll("[data-br-mode]").forEach((b) =>
          b.classList.toggle("active", b === modeBtn)
        );
        renderAll();
        return;
      }

      const fltBtn = e.target.closest("[data-br-filter]");
      if (fltBtn) {
        state.statusFilter = fltBtn.dataset.brFilter || "ALL";
        view.querySelectorAll("[data-br-filter]").forEach((b) =>
          b.classList.toggle("active", b === fltBtn)
        );
        renderMatrixTable();
        return;
      }

      const row = e.target.closest("[data-br-pair]");
      if (row) {
        state.selectedPair = row.dataset.brPair;
        renderInspector();
        renderMatrixTable();
      }
    });

    const searchInput = document.getElementById("radarSearch");
    if (searchInput) {
      searchInput.addEventListener("input", (e) => {
        state.search = String(e.target.value || "").trim().toLowerCase();
        renderMatrixTable();
      });
    }

    const canvas = document.getElementById("brainRadarCanvas");
    const hoverTip = document.getElementById("brHoverTip");
    if (canvas) {
      const findNearestBlip = (clientX, clientY) => {
        const rect = canvas.getBoundingClientRect();
        const x = clientX - rect.left;
        const y = clientY - rect.top;
        let best = null;
        let bestDist = 22;
        for (const b of state.blips) {
          const dist = Math.hypot(b.x - x, b.y - y);
          if (dist <= bestDist) {
            bestDist = dist;
            best = b;
          }
        }
        return best;
      };

      canvas.addEventListener("mousemove", (e) => {
        const hit = findNearestBlip(e.clientX, e.clientY);
        state.hoverPair = hit ? hit.item.pair : null;
        canvas.style.cursor = hit ? "pointer" : "crosshair";
        if (hoverTip) {
          if (hit) {
            const p = hit.item;
            const d = p.primary;
            hoverTip.hidden = false;
            hoverTip.innerHTML = `
              <strong>${esc(p.label)}</strong> [${esc(p.primaryMode)}] · <b>${d.score.toFixed(0)}/100</b>
              <div style="opacity:0.85;margin-top:2px;">${esc(d.statusLabel)} · ${esc(d.stage)}</div>
            `;
            const rect = canvas.getBoundingClientRect();
            const px = Math.min(Math.max(12, e.clientX - rect.left + 12), rect.width - 210);
            const py = Math.min(Math.max(12, e.clientY - rect.top - 48), rect.height - 56);
            hoverTip.style.left = `${px}px`;
            hoverTip.style.top = `${py}px`;
          } else {
            hoverTip.hidden = true;
          }
        }
      });

      canvas.addEventListener("mouseleave", () => {
        state.hoverPair = null;
        if (hoverTip) hoverTip.hidden = true;
      });

      canvas.addEventListener("click", (e) => {
        const hit = findNearestBlip(e.clientX, e.clientY);
        if (hit) {
          state.selectedPair = hit.item.pair;
          renderInspector();
          renderMatrixTable();
        }
      });
    }
  }

  function renderHealthAndClocks(items) {
    const data = state.data;
    if (!data) return;
    const sp = data.scanner_process || {};
    const broker = data.broker || {};
    const isRunning = sp.is_running === true;
    const mt5Ok = broker.connected === true;
    const hb = Number(sp.heartbeat_seconds_ago ?? 999);
    const gate = Number(sp.brain_gate_threshold || 70);

    let stateKey = "offline";
    let statusLabel = "SCANNER STOPPED";
    if (!mt5Ok) {
      stateKey = "offline";
      statusLabel = "MT5 DISCONNECTED";
    } else if (!isRunning) {
      stateKey = "offline";
      statusLabel = "SCANNER PAUSED";
    } else if (hb > 30) {
      stateKey = "stale";
      statusLabel = `STALE (${hb.toFixed(0)}s)`;
    } else {
      stateKey = "live";
      statusLabel = "SCANNING LIVE";
    }

    const badge = document.getElementById("brEngineStatusBadge");
    const statusText = document.getElementById("brEngineStatusText");
    if (badge) badge.dataset.state = stateKey;
    if (statusText) statusText.textContent = statusLabel;

    const headline = document.getElementById("brHealthHeadline");
    const subline = document.getElementById("brHealthSubline");
    if (headline) {
      headline.textContent = isRunning && mt5Ok
        ? `ADAM V7 Engine Active — ${items.length} Pairs Monitored (${sp.active_engine || "SWING+SCALP"})`
        : `ADAM V7 Engine Not Active — ${statusLabel}`;
    }
    if (subline) {
      const pid = sp.worker_pid ? `Worker PID #${sp.worker_pid}` : "Worker Inactive";
      const acct = broker.account ? `MT5 #${broker.account} (${broker.account_mode || "DEMO"})` : "MT5 Offline";
      const openCnt = Array.isArray(data.active_positions) ? data.active_positions.length : 0;
      subline.textContent = `${pid} · ${acct} · Heartbeat ${hb.toFixed(1)}s ago · Gate >= ${gate.toFixed(0)}/100 · ${openCnt} Open Position(s)`;
    }

    const sw = sp.swing || {};
    const sc = sp.scalp || {};
    const swStats = document.getElementById("brSwingStats");
    const scStats = document.getElementById("brScalpStats");
    if (swStats) {
      swStats.textContent = `${sw.sweep_count || 0}/12 scanned · Signals ${sw.signals_emitted || 0} · Orders ${sw.orders_sent || 0} · ${fmtShortUtc(sw.last_scan_utc)}`;
    }
    if (scStats) {
      scStats.textContent = sp.scalp_enabled === false
        ? "SCALP Engine Disabled in Config"
        : `${sc.sweep_count || 0}/12 scanned · Signals ${sc.signals_emitted || 0} · Orders ${sc.orders_sent || 0} · ${fmtShortUtc(sc.last_scan_utc)}`;
    }

    updateLiveCountdowns();
  }

  function updateLiveCountdowns() {
    const data = state.data;
    if (!data) return;
    const sp = data.scanner_process || {};
    const swTimerEl = document.getElementById("brSwingTimer");
    const scTimerEl = document.getElementById("brScalpTimer");
    const active = sp.is_running === true && data.broker?.connected === true;
    const nowMs = Date.now();

    if (swTimerEl) {
      const rem = active ? Math.max(0, (state.swingTargetMs - nowMs) / 1000) : 0;
      swTimerEl.textContent = active ? fmtCountdown(rem) : "STOPPED";
    }
    if (scTimerEl) {
      if (sp.scalp_enabled === false) {
        scTimerEl.textContent = "PAUSED";
      } else {
        const rem = active ? Math.max(0, (state.scalpTargetMs - nowMs) / 1000) : 0;
        scTimerEl.textContent = active ? fmtCountdown(rem) : "STOPPED";
      }
    }
  }

  function renderTallies(items) {
    const acc = items.filter((p) => p.primary.statusClass === "accept");
    const wat = items.filter((p) => p.primary.statusClass === "watch");
    const rej = items.filter((p) => p.primary.statusClass === "reject" || p.primary.statusClass === "paused");

    const setEl = (id, text) => {
      const el = document.getElementById(id);
      if (el) el.textContent = text;
    };

    setEl("brCountAccept", String(acc.length));
    setEl("brListAccept", acc.length ? acc.map((x) => `${x.label} (${x.primaryMode} ${x.primary.score.toFixed(0)})`).join(", ") : "Awaiting >= 70 confluence setup");

    setEl("brCountWatch", String(wat.length));
    setEl("brListWatch", wat.length ? wat.map((x) => `${x.label} (${x.primary.score.toFixed(0)})`).join(", ") : "No pairs between 50 and 69 pts");

    setEl("brCountReject", String(rej.length));
    setEl("brListReject", rej.length ? `${rej.length} pair(s) filtered by V7 Auction & Risk Gates` : "All pairs qualifying");
  }

  function renderEngineCard(modeLabel, diag, pair) {
    const score = diag.score || 0;
    const badgeCls = diag.statusClass;
    const dirTag = diag.direction === "BUY"
      ? `<span class="br-dir buy">BUY</span>`
      : (diag.direction === "SELL" ? `<span class="br-dir sell">SELL</span>` : `<span class="br-dir flat">NEUTRAL</span>`);

    const pRow = (label, val, maxPts) => {
      const n = val == null ? null : Number(val);
      const pct = n == null || !Number.isFinite(n) ? 0 : Math.max(0, Math.min(100, (n / maxPts) * 100));
      const valTxt = n == null || !Number.isFinite(n) ? `— / ${maxPts}` : `${n.toFixed(0)} / ${maxPts}`;
      return `
        <div class="br-pillar">
          <div class="br-pillar-top"><span>${esc(label)}</span><span>${esc(valTxt)}</span></div>
          <div class="br-bar"><div class="br-bar-fill ${badgeCls}" style="width:${pct.toFixed(0)}%;"></div></div>
        </div>
      `;
    };

    const levelsHtml = diag.entry
      ? `<div class="br-levels">Entry <code>${fmtPrice(diag.entry, pair)}</code> · SL <code>${fmtPrice(diag.sl, pair)}</code> · T1 <code>${fmtPrice(diag.t1, pair)}</code> · T2 <code>${fmtPrice(diag.t2, pair)}</code></div>`
      : "";

    const va = diag.refProfile;
    const vaHtml = va && va.val && va.poc && va.vah
      ? `<div class="br-levels">Ref VA (${diag.isFrozen ? "FROZEN" : "DEV"}): VAL <code>${fmtPrice(va.val, pair)}</code> · POC <code>${fmtPrice(va.poc, pair)}</code> · VAH <code>${fmtPrice(va.vah, pair)}</code></div>`
      : `<div class="br-levels">Auction State: <code>${diag.isFrozen ? "FROZEN_VA" : "DEVELOPING"}</code> · POC Warmup <code>${diag.pocMaturity}/${diag.pocRequired}</code></div>`;

    const sprd = diag.spreadPips != null ? `${Number(diag.spreadPips).toFixed(1)}p spread` : "Spread n/a";
    const basis = diag.basisPips != null ? ` · Basis ${Number(diag.basisPips).toFixed(1)}p` : "";
    const sc = diag.scoreComponents || {};

    return `
      <div class="br-eng-card ${badgeCls}">
        <div class="br-eng-head">
          <div>
            <strong>${esc(modeLabel)}</strong> ${dirTag}
          </div>
          <div class="br-eng-score">
            <span class="br-score-num">${score.toFixed(0)}</span><small>/100</small>
            <span class="br-verdict-badge ${badgeCls}">${esc(diag.statusLabel)}</span>
          </div>
        </div>
        <div class="br-pillars">
          ${pRow("Value Location", sc.value, 30)}
          ${pRow("POC Migration", sc.poc, 20)}
          ${pRow("HTF Agreement", sc.agreement, 20)}
          ${pRow("Participation", sc.participation, 15)}
          ${pRow("Cost Room", sc.cost_room, 15)}
        </div>
        <div class="br-eng-stage">Gate: <code>${esc(diag.stage)}</code> · POC ${diag.pocMaturity}/${diag.pocRequired} · ${esc(sprd + basis)}</div>
        ${vaHtml}
        ${levelsHtml}
        <div class="br-eng-reason">${esc(diag.reason)}</div>
        <div class="br-eng-time">Closed candle: ${esc(fmtShortUtc(diag.barCloseUtc))}</div>
      </div>
    `;
  }

  function renderInspector(itemsOpt) {
    const items = itemsOpt || (state.data ? buildNormalizedPairs(state.data) : []);
    if (!items.length) return;
    const item = items.find((p) => p.pair === state.selectedPair) || items[0];
    if (!item) return;

    const title = document.getElementById("brInspPairTitle");
    const sub = document.getElementById("brInspPairSub");
    const badge = document.getElementById("brInspOverallBadge");
    const body = document.getElementById("brInspectorBody");

    if (title) {
      title.textContent = `${item.label} (${item.symbol}) — Gate Inspector`;
    }
    if (sub) {
      const px = item.price > 0 ? fmtPrice(item.price, item.pair) : "—";
      const posTxt = item.hasPosition ? ` · LIVE MT5 POSITION OPEN (${item.openPositions.map((p) => p.mode + " " + p.action).join(", ")})` : "";
      sub.textContent = `Quote: ${px} · Best Engine: ${item.primaryMode} (${item.primary.score.toFixed(0)}/100)${posTxt}`;
    }
    if (badge) {
      badge.className = `br-verdict-badge ${item.primary.statusClass}`;
      badge.textContent = item.primary.statusLabel;
    }
    if (body) {
      body.innerHTML =
        renderEngineCard("SWING (H4→M15)", item.swing, item.pair) +
        renderEngineCard("SCALP (M15→M5)", item.scalp, item.pair);
    }
  }

  function renderMatrixTable(itemsOpt) {
    const items = itemsOpt || (state.data ? buildNormalizedPairs(state.data) : []);
    const tbody = document.getElementById("brMatrixBody");
    if (!tbody) return;

    const flt = state.statusFilter;
    const q = state.search;
    const filtered = items.filter((item) => {
      if (flt === "ACCEPT" && item.primary.statusClass !== "accept") return false;
      if (flt === "WATCH" && item.primary.statusClass !== "watch") return false;
      if (flt === "REJECT" && item.primary.statusClass !== "reject" && item.primary.statusClass !== "paused") return false;
      if (q) {
        const hay = `${item.pair} ${item.label} ${item.swing.stage} ${item.swing.reason} ${item.scalp.stage} ${item.scalp.reason}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    if (!filtered.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="br-empty-row">No pairs match the current filter.</td></tr>`;
      return;
    }

    const fmtCell = (d) => `
      <div class="br-cell-score">
        <span class="br-badge-mini ${d.statusClass}">${d.score.toFixed(0)}</span>
        <span class="br-cell-dir">${d.direction === "BUY" ? "▲ BUY" : (d.direction === "SELL" ? "▼ SELL" : "—")}</span>
      </div>
      <div class="br-cell-stage">${esc(d.stage)}</div>
    `;

    tbody.innerHTML = filtered.map((item) => {
      const selCls = item.pair === state.selectedPair ? "is-selected" : "";
      const rowCls = item.primary.statusClass;
      const px = item.price > 0 ? fmtPrice(item.price, item.pair) : "—";
      const sprd = item.primary.spreadPips != null ? `${Number(item.primary.spreadPips).toFixed(1)}p` : "—";
      const basis = item.primary.basisPips != null ? ` / ${Number(item.primary.basisPips).toFixed(1)}p` : "";
      const posBadge = item.hasPosition ? `<span class="br-open-pill">LIVE</span>` : "";

      return `
        <tr class="br-row status-${rowCls} ${selCls}" data-br-pair="${esc(item.pair)}">
          <td>
            <div class="br-pair-name">${esc(item.label)} ${posBadge}</div>
            <div class="br-pair-px">${esc(px)}</div>
          </td>
          <td>${fmtCell(item.swing)}</td>
          <td>${fmtCell(item.scalp)}</td>
          <td><span class="br-verdict-badge ${rowCls}">${esc(item.primary.statusLabel)}</span></td>
          <td class="br-mono">${esc(sprd + basis)}</td>
          <td class="br-reason-cell">
            <strong>[${esc(item.primaryMode)}]</strong> ${esc(item.primary.reason)}
          </td>
        </tr>
      `;
    }).join("");
  }

  function renderRecentFeed() {
    const data = state.data;
    const feedEl = document.getElementById("brFeedList");
    const countsEl = document.getElementById("brFeedCounts");
    if (!feedEl || !data) return;

    const ds = data.decisions_summary || {};
    const recent = Array.isArray(ds.recent) ? ds.recent.slice(0, 12) : [];
    if (countsEl) {
      countsEl.textContent = `Today: ${ds.accepted_today || 0} Accepted · ${ds.rejected_today || 0} Rejected`;
    }
    if (!recent.length) {
      feedEl.innerHTML = `<div class="br-empty-row">No execution decisions recorded yet today. Live rejections &amp; fills will stream here automatically.</div>`;
      return;
    }

    feedEl.innerHTML = recent.map((ev) => {
      const dec = String(ev.decision || ev.status || "INFO").toUpperCase();
      const stage = String(ev.stage || ev.status || "");
      const cls = dec === "ACCEPTED" ? "accept" : (dec === "CLOSED" ? "open" : (dec === "SYSTEM" ? "watch" : "reject"));
      const ts = fmtShortUtc(ev.logged_at_utc || ev.timestamp_utc);
      const pair = ev.pair && ev.pair !== "-" ? fmtPair(ev.pair) : "SYSTEM";
      const mode = ev.mode && ev.mode !== "-" ? `[${ev.mode}]` : "";
      const score = ev.confluence_score != null ? ` · Score ${ev.confluence_score}` : "";
      return `
        <div class="br-feed-row">
          <span class="br-verdict-badge ${cls}">${esc(dec)}</span>
          <span class="br-feed-title">${esc(pair)} ${esc(mode)} <code>${esc(stage)}</code>${esc(score)}</span>
          <span class="br-feed-reason">${esc(ev.reason || "")}</span>
          <span class="br-feed-time">${esc(ts)}</span>
        </div>
      `;
    }).join("");
  }

  function drawRadarFrame(nowMs) {
    const view = document.getElementById("activityView");
    const canvas = document.getElementById("brainRadarCanvas");
    const stage = document.getElementById("brCanvasStage");
    if (!view || view.hidden || !canvas || !stage) return;

    const rect = stage.getBoundingClientRect();
    const cssSize = Math.max(260, Math.min(rect.width || 440, 460));
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    if (canvas.width !== Math.round(cssSize * dpr) || canvas.height !== Math.round(cssSize * dpr)) {
      canvas.width = Math.round(cssSize * dpr);
      canvas.height = Math.round(cssSize * dpr);
      canvas.style.width = `${cssSize}px`;
      canvas.style.height = `${cssSize}px`;
    }

    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cssSize, cssSize);

    const cx = cssSize / 2;
    const cy = cssSize / 2;
    const R = (cssSize / 2) - 34;

    const light = isLightTheme();
    const sp = state.data?.scanner_process || {};
    const mt5Ok = state.data?.broker?.connected === true;
    const isRunning = sp.is_running === true;
    const hb = Number(sp.heartbeat_seconds_ago ?? 999);
    const active = isRunning && mt5Ok;
    const reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    const dt = state.lastFrameMs ? Math.min(0.1, (nowMs - state.lastFrameMs) / 1000) : 0.016;
    state.lastFrameMs = nowMs;
    if (active && !reduced) {
      state.sweepAngle = (state.sweepAngle + dt * 1.45) % (Math.PI * 2);
    }

    // Radar dish backdrop
    const bgGrad = ctx.createRadialGradient(cx, cy, R * 0.05, cx, cy, R * 1.05);
    if (light) {
      bgGrad.addColorStop(0, "rgba(8, 125, 86, 0.12)");
      bgGrad.addColorStop(0.55, "rgba(40, 106, 216, 0.06)");
      bgGrad.addColorStop(1, "rgba(255, 255, 255, 0.55)");
    } else {
      bgGrad.addColorStop(0, active ? "rgba(56, 212, 154, 0.12)" : "rgba(255, 105, 120, 0.10)");
      bgGrad.addColorStop(0.55, "rgba(18, 28, 36, 0.72)");
      bgGrad.addColorStop(1, "rgba(6, 8, 12, 0.92)");
    }
    ctx.beginPath();
    ctx.arc(cx, cy, R, 0, Math.PI * 2);
    ctx.fillStyle = bgGrad;
    ctx.fill();

    // Concentric range rings: 0.34 (ACCEPT >=70), 0.60 (WATCH 50-69), 0.90 (OUTER)
    const rings = [
      { frac: 0.34, color: active ? "rgba(56, 212, 154, 0.50)" : "rgba(255, 105, 120, 0.35)", dash: [4, 4], label: "70+" },
      { frac: 0.60, color: light ? "rgba(180, 120, 20, 0.28)" : "rgba(255, 184, 77, 0.28)", dash: [3, 5], label: "50" },
      { frac: 0.90, color: light ? "rgba(30, 45, 65, 0.20)" : "rgba(255, 255, 255, 0.16)", dash: [], label: "" },
    ];
    rings.forEach((ring) => {
      ctx.save();
      ctx.beginPath();
      ctx.setLineDash(ring.dash);
      ctx.arc(cx, cy, R * ring.frac, 0, Math.PI * 2);
      ctx.strokeStyle = ring.color;
      ctx.lineWidth = ring.frac === 0.34 ? 1.5 : 1;
      ctx.stroke();
      ctx.restore();

      if (ring.label) {
        ctx.fillStyle = light ? "rgba(17, 18, 23, 0.55)" : "rgba(245, 245, 247, 0.55)";
        ctx.font = "600 9.5px ui-monospace, SFMono-Regular, monospace";
        ctx.textAlign = "center";
        ctx.fillText(ring.label, cx, cy - R * ring.frac + 11);
      }
    });

    // 12 radial spokes
    for (let i = 0; i < 12; i++) {
      const a = -Math.PI / 2 + (i * Math.PI * 2) / 12;
      ctx.beginPath();
      ctx.moveTo(cx, cy);
      ctx.lineTo(cx + Math.cos(a) * R * 0.90, cy + Math.sin(a) * R * 0.90);
      ctx.strokeStyle = light ? "rgba(30, 45, 65, 0.08)" : "rgba(255, 255, 255, 0.065)";
      ctx.lineWidth = 1;
      ctx.stroke();
    }

    // Sweep wedge wake (24 stepped arc slices for silky phosphor fade)
    const beamRgb = !active ? "255, 105, 120" : (hb > 30 ? "255, 184, 77" : "56, 212, 154");
    const wakeSpan = 0.95;
    const steps = 22;
    for (let s = 0; s < steps; s++) {
      const t0 = s / steps;
      const t1 = (s + 1) / steps;
      const a0 = state.sweepAngle - wakeSpan * (1 - t0);
      const a1 = state.sweepAngle - wakeSpan * (1 - t1);
      ctx.beginPath();
      ctx.moveTo(cx, cy);
      ctx.arc(cx, cy, R * 0.90, a0, a1);
      ctx.closePath();
      ctx.fillStyle = `rgba(${beamRgb}, ${(0.24 * Math.pow(t1, 1.8)).toFixed(3)})`;
      ctx.fill();
    }

    // Leading sweep laser
    ctx.beginPath();
    ctx.moveTo(cx, cy);
    ctx.lineTo(
      cx + Math.cos(state.sweepAngle) * R * 0.90,
      cy + Math.sin(state.sweepAngle) * R * 0.90
    );
    ctx.strokeStyle = `rgba(${beamRgb}, 0.92)`;
    ctx.lineWidth = 2;
    ctx.stroke();

    // Draw 12 pair blips + trigger sonar pings on sweep pass
    const items = state.data ? buildNormalizedPairs(state.data) : PAIR_ORDER.map((pair, index) => ({
      index,
      pair,
      label: fmtPair(pair),
      primary: { score: 0, statusClass: "reject", statusLabel: "SYNCING", stage: "PENDING" },
      primaryMode: "SWING",
      hasPosition: false,
    }));

    const nextBlips = [];
    let sweepingLabel = "";
    items.forEach((item, idx) => {
      const theta = -Math.PI / 2 + (idx * Math.PI * 2) / 12;
      const d = item.primary;
      const score = Math.max(0, Math.min(100, d.score || 0));

      let rNorm = 0.86;
      if (d.statusClass === "accept") {
        rNorm = 0.30 - ((score - 70) / 30) * 0.14;
      } else if (d.statusClass === "watch") {
        rNorm = 0.56 - ((score - 50) / 20) * 0.16;
      } else {
        rNorm = 0.87 - (score / 50) * 0.18;
      }

      const bx = cx + Math.cos(theta) * R * rNorm;
      const by = cy + Math.sin(theta) * R * rNorm;

      // Angular difference mod 2pi to detect sweep passing blip
      let diff = (state.sweepAngle - theta) % (Math.PI * 2);
      if (diff < 0) diff += Math.PI * 2;
      if (active && diff < 0.36) {
        state.pings[item.pair] = 1.0;
        sweepingLabel = `Sweeping ${item.label} [${item.primaryMode}] · ${score.toFixed(0)}/100 ${d.statusLabel}`;
        state.lastSweptLabel = sweepingLabel;
      } else {
        state.pings[item.pair] = (state.pings[item.pair] || 0) * 0.935;
      }
      const pingVal = state.pings[item.pair] || 0;

      const dotColor = d.statusClass === "accept"
        ? "#38d49a"
        : (d.statusClass === "watch" ? "#ffb84d" : "#ff6978");

      // Sonar ping ripple
      if (pingVal > 0.08) {
        ctx.beginPath();
        ctx.arc(bx, by, 6 + (1 - pingVal) * 16, 0, Math.PI * 2);
        ctx.strokeStyle = d.statusClass === "accept"
          ? `rgba(56, 212, 154, ${(pingVal * 0.85).toFixed(2)})`
          : `rgba(${beamRgb}, ${(pingVal * 0.55).toFixed(2)})`;
        ctx.lineWidth = 1.5;
        ctx.stroke();
      }

      // Open MT5 position halo
      if (item.hasPosition) {
        ctx.beginPath();
        ctx.arc(bx, by, 10, 0, Math.PI * 2);
        ctx.strokeStyle = "#79aaff";
        ctx.lineWidth = 1.6;
        ctx.stroke();
      }

      // Selected or hovered reticle
      const isSel = item.pair === state.selectedPair;
      const isHov = item.pair === state.hoverPair;
      if (isSel || isHov) {
        ctx.beginPath();
        ctx.arc(bx, by, isSel ? 12 : 9, 0, Math.PI * 2);
        ctx.strokeStyle = light ? "rgba(17, 18, 23, 0.8)" : "rgba(255, 255, 255, 0.88)";
        ctx.lineWidth = isSel ? 1.8 : 1.2;
        ctx.stroke();
      }

      // Main blip dot
      ctx.beginPath();
      ctx.arc(bx, by, d.statusClass === "accept" ? 6.2 : (isSel ? 5.5 : 4.2), 0, Math.PI * 2);
      ctx.fillStyle = dotColor;
      ctx.shadowColor = dotColor;
      ctx.shadowBlur = d.statusClass === "accept" || pingVal > 0.25 ? 10 : 0;
      ctx.fill();
      ctx.shadowBlur = 0;

      // Perimeter pair label outside 0.90 ring
      const lx = cx + Math.cos(theta) * (R * 1.03);
      const ly = cy + Math.sin(theta) * (R * 1.03);
      ctx.fillStyle = isSel
        ? (light ? "#111217" : "#ffffff")
        : (light ? "rgba(17, 18, 23, 0.72)" : "rgba(245, 245, 247, 0.72)");
      ctx.font = isSel
        ? "700 10.5px ui-monospace, SFMono-Regular, monospace"
        : "600 9.5px ui-monospace, SFMono-Regular, monospace";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText(item.pair.replace("_", ""), lx, ly);

      nextBlips.push({ x: bx, y: by, item });
    });

    state.blips = nextBlips;

    // Center core pill
    ctx.beginPath();
    ctx.arc(cx, cy, 18, 0, Math.PI * 2);
    ctx.fillStyle = light ? "rgba(255, 255, 255, 0.94)" : "rgba(10, 14, 18, 0.94)";
    ctx.fill();
    ctx.strokeStyle = `rgba(${beamRgb}, 0.7)`;
    ctx.lineWidth = 1.6;
    ctx.stroke();

    ctx.fillStyle = active ? (light ? "#087d56" : "#38d49a") : "#ff6978";
    ctx.font = "700 8.5px ui-monospace, SFMono-Regular, monospace";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(active ? "LIVE" : "OFF", cx, cy);

    const sweepEl = document.getElementById("brRadarSweepInfo");
    if (sweepEl) {
      sweepEl.textContent = !active
        ? `Scanner offline / paused (${mt5Ok ? "Start scanner to resume" : "MT5 disconnected"})`
        : (sweepingLabel || state.lastSweptLabel || "Sweeping 12-pair universe every 4.3s...");
    }
  }

  function ensureRadarLoop() {
    if (!state.rafId) {
      const tick = (nowMs) => {
        drawRadarFrame(nowMs);
        state.rafId = window.requestAnimationFrame(tick);
      };
      state.rafId = window.requestAnimationFrame(tick);
    }
    if (!state.countdownTimerId) {
      state.countdownTimerId = window.setInterval(updateLiveCountdowns, 1000);
    }
  }

  function renderAll() {
    ensureMounted();
    if (!state.data) return;
    const items = buildNormalizedPairs(state.data);
    renderHealthAndClocks(items);
    renderTallies(items);
    renderInspector(items);
    renderMatrixTable(items);
    renderRecentFeed();
  }

  window.updateBrainRadarTelemetry = (data) => {
    state.data = data;
    const nowMs = Date.now();
    state.lastTelemetryEpochMs = nowMs;
    const sp = data?.scanner_process || {};
    state.swingTargetMs = nowMs + Math.max(0, Number(sp.swing?.next_scan_seconds || 0)) * 1000;
    state.scalpTargetMs = nowMs + Math.max(0, Number(sp.scalp?.next_scan_seconds || 0)) * 1000;
    renderAll();
  };

  window.renderBrainRadar = () => {
    ensureMounted();
    if (window._latestTelemetry && !state.data) {
      window.updateBrainRadarTelemetry(window._latestTelemetry);
    } else {
      renderAll();
    }
    drawRadarFrame(performance.now());
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => ensureMounted());
  } else {
    ensureMounted();
  }
})();
