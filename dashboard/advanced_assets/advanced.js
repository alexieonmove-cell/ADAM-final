/* ============================================================================
   ADAM V7 — Advanced Command Centre Interactive Logic
   ============================================================================ */

(() => {
  'use strict';
  if (window.ADAMAdvancedReference) return;

  const $ = (s) => document.querySelector(s);
  const $$ = (s) => Array.from(document.querySelectorAll(s));
  const adv = $('#adv');
  if (!adv) return;

  let navTimer;
  const sidebar = $('#advSidebar');
  const edge = $('#advEdge');
  const handle = $('#advHandle');

  // ============================================================================
  // Auto-Hiding Left-Edge Sidebar Navigation
  // ============================================================================
  function openNav() {
    clearTimeout(navTimer);
    adv.classList.add('nav-open');
    sidebar.inert = false;
    handle.setAttribute('aria-expanded', 'true');
  }

  function closeNav() {
    clearTimeout(navTimer);
    adv.classList.remove('nav-open');
    sidebar.inert = true;
    handle.setAttribute('aria-expanded', 'false');
  }

  function delayedClose() {
    clearTimeout(navTimer);
    navTimer = setTimeout(() => {
      if (!sidebar.matches(':hover') && !edge.matches(':hover') && !sidebar.contains(document.activeElement)) {
        closeNav();
      }
    }, 320);
  }

  sidebar.inert = true;
  edge.addEventListener('pointerenter', openNav);
  edge.addEventListener('pointerleave', delayedClose);
  sidebar.addEventListener('pointerenter', openNav);
  sidebar.addEventListener('pointerleave', delayedClose);
  sidebar.addEventListener('focusin', openNav);
  sidebar.addEventListener('focusout', delayedClose);

  handle.addEventListener('click', () => {
    if (adv.classList.contains('nav-open')) {
      closeNav();
    } else {
      openNav();
      $('#advNav .current')?.focus();
    }
  });

  document.addEventListener('pointerdown', (e) => {
    if (
      adv.classList.contains('nav-open') &&
      !sidebar.contains(e.target) &&
      e.target !== handle &&
      e.target !== edge
    ) {
      closeNav();
    }
  });

  document.addEventListener('keydown', (e) => {
    if (e.ctrlKey && e.key.toLowerCase() === 'b') {
      e.preventDefault();
      openNav();
      $('#advNav .current')?.focus();
    } else if (e.key === 'Escape') {
      closeNav();
    }
  });

  // Route Switching across 10 Advanced Modules
  function route(name) {
    $$('#advNav button').forEach((b) => {
      const active = b.dataset.route === name;
      b.classList.toggle('current', active);
      if (active) b.setAttribute('aria-current', 'page');
      else b.removeAttribute('aria-current');
    });
    const isHome = name === 'Command Centre';
    $('#commandStage').style.display = isHome ? '' : 'none';
    $('#otherPage').style.display = isHome ? 'none' : 'grid';
    $('#pageTitle').textContent = name;
    $('#otherTitle').textContent = name;
    closeNav();
    window.scrollTo({ top: 0, behavior: 'instant' });
  }

  $('#advNav').addEventListener('click', (e) => {
    const b = e.target.closest('button[data-route]');
    if (b) route(b.dataset.route);
  });

  $('#journalButton')?.addEventListener('click', () => route('Journal & Events'));

  // ============================================================================
  // Live UTC Clock
  // ============================================================================
  function updateClock() {
    const d = new Date();
    const clk = $('#utcClock');
    const dt = $('#utcDate');
    if (clk) clk.textContent = 'UTC ' + d.toLocaleTimeString('en-GB', { timeZone: 'UTC', hourCycle: 'h23' });
    if (dt) dt.textContent = d.toLocaleDateString('en-GB', { timeZone: 'UTC', weekday: 'short', day: 'numeric', month: 'short', year: 'numeric' });
  }
  updateClock();
  setInterval(updateClock, 1000);

  // ============================================================================
  // Market Matrix (12 V7 Instruments — Live Updated)
  // ============================================================================
  let pairs = [
    ['EURUSD', 'Neutral', 0, 'V7', 'reject', '1.0800', [1.0900, 1.0850, 1.0800, 1.0750, 1.0700]],
    ['GBPUSD', 'Neutral', 0, 'V7', 'reject', '1.2600', [1.2700, 1.2650, 1.2600, 1.2550, 1.2500]],
    ['USDJPY', 'Neutral', 0, 'V7', 'reject', '153.00', [154.00, 153.50, 153.00, 152.50, 152.00]],
    ['USDCHF', 'Neutral', 0, 'V7', 'reject', '0.8800', [0.8900, 0.8850, 0.8800, 0.8750, 0.8700]],
    ['AUDUSD', 'Neutral', 0, 'V7', 'reject', '0.6500', [0.6600, 0.6550, 0.6500, 0.6450, 0.6400]],
    ['USDCAD', 'Neutral', 0, 'V7', 'reject', '1.4200', [1.4300, 1.4250, 1.4200, 1.4150, 1.4100]],
    ['NZDUSD', 'Neutral', 0, 'V7', 'reject', '0.5900', [0.6000, 0.5950, 0.5900, 0.5850, 0.5800]],
    ['EURGBP', 'Neutral', 0, 'V7', 'reject', '0.8300', [0.8400, 0.8350, 0.8300, 0.8250, 0.8200]],
    ['EURJPY', 'Neutral', 0, 'V7', 'reject', '165.00', [166.00, 165.50, 165.00, 164.50, 164.00]],
    ['GBPJPY', 'Neutral', 0, 'V7', 'reject', '208.00', [209.00, 208.50, 208.00, 207.50, 207.00]],
    ['EURAUD', 'Neutral', 0, 'V7', 'reject', '1.6500', [1.6600, 1.6550, 1.6500, 1.6450, 1.6400]],
    ['AUDJPY', 'Neutral', 0, 'V7', 'reject', '105.00', [106.00, 105.50, 105.00, 104.50, 104.00]],
  ];

  let selectedSymbol = 'EURUSD';
  let activeFocusTab = 'Structure';
  let currentMatrixFilter = 'all';

  const esc = (v) =>
    String(v ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');

  function renderMarket(filter = 'all') {
    currentMatrixFilter = filter;
    const tbody = $('#marketBody');
    if (!tbody) return;
    tbody.replaceChildren();
    for (const [symbol, bias, score, regime, state, pocLabel] of pairs.filter((p) => filter === 'all' || p[4] === filter)) {
      const tr = document.createElement('tr');
      tr.dataset.symbol = symbol;
      const cls = bias === 'Bullish' ? 'ok' : bias === 'Bearish' ? 'bad' : 'muted';
      const sym = bias === 'Bullish' ? '▲ ' : bias === 'Bearish' ? '▼ ' : '• ';
      const safeSym = esc(symbol);
      tr.innerHTML =
        `<td><strong>${safeSym}</strong><small id="advPrice_${safeSym}" style="display:block;font-size:10px;color:#9aa7b8;font-family:monospace;">${esc(pocLabel || '--')}</small></td>` +
        `<td class="${cls}">${sym}${esc(bias)}</td>` +
        `<td>${esc(score)}%</td>` +
        `<td>${esc(regime)}</td>` +
        `<td><span class="status ${esc(state)}">${esc(String(state).toUpperCase())}</span></td>`;
      tr.addEventListener('click', () => selectInstrument(symbol));
      tbody.append(tr);
    }
    $$('#marketBody tr').forEach((tr) => tr.classList.toggle('selected', tr.dataset.symbol === selectedSymbol));
  }

  function selectInstrument(symbol) {
    selectedSymbol = symbol;
    const lbl = $('#focusSymbol');
    if (lbl) lbl.textContent = symbol;
    $$('#marketBody tr').forEach((tr) => tr.classList.toggle('selected', tr.dataset.symbol === symbol));
    drawFocusChart();
  }

  $('#matrixFilters')?.addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (!b) return;
    $$('#matrixFilters button').forEach((x) => x.setAttribute('aria-pressed', String(x === b)));
    renderMarket(b.dataset.filter);
  });

  renderMarket('all');

  // ============================================================================
  // Decision Intelligence Feed + Live Events Timeline
  // ============================================================================
  let evts = [
    { time: '--:--:--', symbol: 'SYSTEM', type: 'watch', reason: 'Syncing live V7 decision log...' },
  ];

  const feedOrder = ['all', 'accept', 'watch', 'reject'];
  let feedIdx = 0;

  function renderFeed(filter = 'all') {
    const feed = $('#decisionFeed');
    if (!feed) return;
    feed.replaceChildren();
    for (const ev of evts.filter((e) => filter === 'all' || e.type === filter)) {
      const el = document.createElement('div');
      el.className = 'decision-event ' + ev.type;
      el.innerHTML =
        `<time>${ev.time}</time>` +
        `<div><strong>${ev.symbol} — ${ev.type.toUpperCase()}</strong><div class="reason">${ev.reason}</div></div>` +
        `<span class="ev-arrow">›</span>`;
      el.addEventListener('click', () => {
        if (pairs.some((p) => p[0] === ev.symbol)) selectInstrument(ev.symbol);
      });
      feed.append(el);
    }
  }

  function renderTimeline() {
    const timelineItems = $('#timelineItems');
    if (!timelineItems) return;
    timelineItems.replaceChildren();
    for (const ev of evts.slice(0, 6)) {
      const tick = document.createElement('div');
      tick.className = 'tick ' + ev.type;
      tick.innerHTML = `<small>${ev.time}</small><strong>${ev.symbol} ${ev.type.toUpperCase()}</strong>`;
      tick.addEventListener('click', () => {
        if (pairs.some((p) => p[0] === ev.symbol)) selectInstrument(ev.symbol);
      });
      timelineItems.append(tick);
    }
  }

  renderTimeline();
  renderFeed('all');

  const feedFilterBtn = $('#feedFilterBtn');
  feedFilterBtn?.addEventListener('click', () => {
    feedIdx = (feedIdx + 1) % feedOrder.length;
    const mode = feedOrder[feedIdx];
    feedFilterBtn.title = `Filter events (current: ${mode.toUpperCase()})`;
    renderFeed(mode);
  });

  // ============================================================================
  // Focus Instrument Chart (Candlesticks + Volume Bars + Profile + Y-Axis + POC)
  // ============================================================================
  function svgEl(tag, attrs = {}) {
    const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
    return el;
  }

  function drawFocusChart() {
    const svg = $('#focusChart');
    if (!svg) return;
    svg.replaceChildren();

    const pairRow = pairs.find((p) => p[0] === selectedSymbol) || pairs[0];
    const pocLabel = pairRow[5];
    const ticks = pairRow[6];

    // Background grid (chart area: x 4..262, y 6..122; profile: x 266..312; axis: x 316..356)
    const gridRows = 5;
    for (let i = 0; i < gridRows; i++) {
      const gy = 14 + i * 24;
      svg.append(svgEl('path', { d: `M 4 ${gy} H 314`, stroke: 'rgba(255,255,255,0.065)', 'stroke-width': 0.8 }));
      const txt = svgEl('text', {
        x: 356,
        y: gy + 3,
        fill: '#97a0aa',
        'font-size': 9,
        'text-anchor': 'end',
      });
      const decimals = pocLabel.includes('.') ? pocLabel.split('.')[1].length : 2;
      txt.textContent = ticks[i].toFixed(decimals);
      svg.append(txt);
    }

    for (let gx = 28; gx < 262; gx += 38) {
      svg.append(svgEl('path', { d: `M ${gx} 6 V 122`, stroke: 'rgba(255,255,255,0.045)', 'stroke-width': 0.7 }));
    }

    // Deterministic candlestick series per selected symbol
    const count = 30;
    let priceY = 92;
    const baseChar = selectedSymbol.charCodeAt(1) + selectedSymbol.charCodeAt(3);

    for (let i = 0; i < count; i++) {
      const seed = (i * 17 + baseChar) % 19;
      const openY = priceY;
      // Upward slant matching EURUSD chart rhythm + local oscillation
      const delta = ((seed - 9.4) * 1.65) - 1.35;
      priceY = Math.max(18, Math.min(104, priceY + delta));
      const closeY = priceY;
      const isBull = closeY < openY;
      const col = isBull ? '#32e49e' : '#ff636e';

      const cx = 9 + i * 8.1;
      const wickTop = Math.min(openY, closeY) - 4 - (seed % 7);
      const wickBot = Math.max(openY, closeY) + 4 + ((seed * 3) % 6);
      const bodyTop = Math.min(openY, closeY);
      const bodyH = Math.max(2.2, Math.abs(closeY - openY));

      // Subtle vertical volume bar at bottom
      const volH = 6 + ((seed * 5) % 16);
      svg.append(svgEl('rect', {
        x: cx - 2.1,
        y: 123 - volH,
        width: 4.2,
        height: volH,
        rx: 0.6,
        fill: isBull ? 'rgba(50, 228, 158, 0.25)' : 'rgba(255, 99, 110, 0.22)',
      }));

      // Candle wick & body
      svg.append(svgEl('path', {
        d: `M ${cx} ${wickTop} V ${wickBot}`,
        stroke: col,
        'stroke-width': 1.05,
      }));
      svg.append(svgEl('rect', {
        x: cx - 2.1,
        y: bodyTop,
        width: 4.2,
        height: bodyH,
        rx: 0.6,
        fill: col,
      }));
    }

    // Optional Order-Flow / HTF visual band depending on selected Focus tab
    if (activeFocusTab === 'HTF Context' || activeFocusTab === 'Order Flow') {
      svg.append(svgEl('rect', {
        x: 4,
        y: activeFocusTab === 'HTF Context' ? 22 : 46,
        width: 258,
        height: 22,
        fill: activeFocusTab === 'HTF Context' ? 'rgba(84, 240, 173, 0.08)' : 'rgba(114, 196, 255, 0.08)',
      }));
    }

    // Right-side horizontal Volume Profile bars (centered around POC row)
    const pocY = 62;
    for (let j = 0; j < 24; j++) {
      const py = 10 + j * 4.7;
      const dist = (j - 11) / 4.2;
      const len = 6 + 38 * Math.exp(-dist * dist) * (0.72 + 0.25 * Math.sin(j * 1.9 + baseChar));
      const nearPoc = Math.abs(py - pocY) < 6;
      svg.append(svgEl('rect', {
        x: 266,
        y: py,
        width: len,
        height: 3.3,
        rx: 0.8,
        fill: nearPoc ? '#f4c752' : '#bcc4ce',
        opacity: nearPoc ? 0.95 : activeFocusTab === 'Volume Profile' ? 0.85 : 0.58,
      }));
    }

    // Golden horizontal dashed POC line + golden POC badge pill on Y-axis
    svg.append(svgEl('path', {
      d: `M 4 ${pocY} H 312`,
      stroke: '#f4c752',
      'stroke-width': 1.05,
      'stroke-dasharray': '3.5 3',
      opacity: 0.9,
    }));

    svg.append(svgEl('rect', {
      x: 314,
      y: pocY - 8.5,
      width: 44,
      height: 17,
      rx: 4,
      fill: '#f5c74f',
    }));

    const pocTxt = svgEl('text', {
      x: 336,
      y: pocY + 3.2,
      fill: '#0b0d10',
      'font-size': 9.2,
      'font-weight': 700,
      'text-anchor': 'middle',
    });
    pocTxt.textContent = pocLabel;
    svg.append(pocTxt);
  }

  drawFocusChart();

  $('#focusTabs')?.addEventListener('click', (e) => {
    const b = e.target.closest('button[data-tab]');
    if (!b) return;
    activeFocusTab = b.dataset.tab;
    $$('#focusTabs button').forEach((x) => x.classList.toggle('active', x === b));
    drawFocusChart();
  });

  // ============================================================================
  // Segmented Market Regime Spectrum Arc Builder
  // ============================================================================
  function buildRegimeSegments() {
    const group = $('#regimeArcSegments');
    if (!group) return;
    group.replaceChildren();

    const cx = 150;
    const cy = 128;
    const radius = 92;
    const segCount = 10;
    const activeSegs = 6; // Bolder emerald wedges matching reference gauge
    const gapDeg = 2.8;
    const totalDeg = 180;
    const step = totalDeg / segCount;

    for (let i = 0; i < segCount; i++) {
      const a0 = 180 + i * step + gapDeg * 0.5;
      const a1 = 180 + (i + 1) * step - gapDeg * 0.5;
      const r0 = (a0 * Math.PI) / 180;
      const r1 = (a1 * Math.PI) / 180;

      const x0 = cx + radius * Math.cos(r0);
      const y0 = cy + radius * Math.sin(r0);
      const x1 = cx + radius * Math.cos(r1);
      const y1 = cy + radius * Math.sin(r1);

      const isActive = i < activeSegs;
      const ratio = i / Math.max(1, activeSegs - 1);
      const strokeColor = isActive
        ? `rgb(${Math.round(32 + ratio * 48)}, ${Math.round(205 + ratio * 44)}, ${Math.round(132 + ratio * 52)})`
        : '#272c31';

      const seg = svgEl('path', {
        d: `M ${x0.toFixed(2)} ${y0.toFixed(2)} A ${radius} ${radius} 0 0 1 ${x1.toFixed(2)} ${y1.toFixed(2)}`,
        fill: 'none',
        stroke: strokeColor,
        'stroke-width': 23,
      });
      if (isActive) seg.setAttribute('filter', 'url(#regimeGlow)');
      group.append(seg);
    }
  }
  buildRegimeSegments();

  // ============================================================================
  // Currency Influence Network Selection
  // ============================================================================
  $$('#networkSvg .netnode').forEach((node) => {
    node.addEventListener('click', () => {
      $$('#networkSvg .netnode').forEach((n) => n.classList.toggle('core', n === node));
    });
  });

  // ============================================================================
  // Pointer Glass Sheen Across Panels
  // ============================================================================
  const finePointer = window.matchMedia('(hover: hover) and (pointer: fine)');
  adv.addEventListener('pointermove', (e) => {
    if (!finePointer.matches) return;
    const card = e.target.closest('.glass');
    if (!card) return;
    const r = card.getBoundingClientRect();
    card.style.setProperty('--px', (e.clientX - r.left) + 'px');
    card.style.setProperty('--py', (e.clientY - r.top) + 'px');
  }, { passive: true });

  // ============================================================================
  // Live V7 Telemetry Sync & Scanner Control
  // ============================================================================
  let advScannerRunning = true;
  let advReadonly = false;
  let advLastPrices = {};

  function formatCountdown(sec) {
    const s = Math.max(0, Math.round(Number(sec) || 0));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return `00:${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}`;
  }

  async function syncAdvancedTelemetry() {
    try {
      const [stateResp, decResp] = await Promise.all([
        fetch('adam_dashboard_state.json?t=' + Date.now()),
        fetch('/api/decisions?limit=25&t=' + Date.now()),
      ]);
      if (!stateResp.ok) return;
      const data = await stateResp.json();
      const sp = data.scanner_process || {};
      const broker = data.broker || {};
      const pm = data.persistent_memory || {};
      const instruments = Object.values(data.universe_instruments || {});

      advScannerRunning = Boolean(sp.is_running);
      advReadonly = Boolean(data.readonly);
      const toggleChip = $('#advScannerToggleChip');
      if (toggleChip) {
        toggleChip.style.opacity = advReadonly ? '0.65' : '1';
        toggleChip.style.cursor = advReadonly ? 'not-allowed' : 'pointer';
        toggleChip.title = advReadonly ? 'Read-only share view: controls disabled' : 'Click to Start / Stop Scanner';
      }

      // Update Top Chips
      const chipEng = $('#advChipEngine');
      if (chipEng) {
        const iconSvg = chipEng.querySelector('svg');
        chipEng.textContent = sp.active_engine || 'SWING+SCALP';
        if (iconSvg) chipEng.prepend(iconSvg);
      }
      const chipScan = $('#advChipScanner');
      if (chipScan) {
        chipScan.className = advScannerRunning ? 'ok' : 'bad';
        chipScan.innerHTML = `<i class="dot-live" style="background:${advScannerRunning ? '' : '#ff636e'}"></i>${advScannerRunning ? 'Running' : 'Stopped'}`;
      }
      const chipCycle = $('#advChipCycle');
      if (chipCycle && typeof broker.equity === 'number') {
        chipCycle.textContent = '$' + broker.equity.toLocaleString('en-US', { maximumFractionDigits: 0 });
      }
      const nextSecs = Math.min(
        Number(sp.swing?.next_scan_seconds || 300),
        sp.scalp_enabled ? Number(sp.scalp?.next_scan_seconds || 120) : 999
      );
      const chipSweep = $('#advChipNextSweep');
      if (chipSweep) chipSweep.textContent = formatCountdown(nextSecs);

      // Update Hero Session Label
      const sessLbl = $('#activeSessionLabel');
      if (sessLbl) sessLbl.textContent = sp.session_active ? 'London / NY Active' : 'Off-Hours Standby';

      // Update Market Matrix rows from live confluence
      if (instruments.length > 0) {
        pairs = instruments.map((inst) => {
          const sw = inst.swing || {};
          const sc = inst.scalp || {};
          const pick = Number(sc.score || 0) > Number(sw.score || 0) && sc.trend !== 'PAUSED' ? sc : sw;
          const bias = pick.trend === 'BULLISH' ? 'Bullish' : (pick.trend === 'BEARISH' ? 'Bearish' : 'Neutral');
          const score = Math.round(Number(pick.score || 0));
          const regime = Number(sc.score || 0) >= Number(sw.score || 0) && sc.trend !== 'PAUSED' ? 'Scalp' : 'Swing';
          const state = score >= Number(sp.brain_gate_threshold || 70) ? 'accept' : (score >= 50 ? 'watch' : 'reject');
          const decimals = inst.digits || (inst.symbol.includes('JPY') ? 3 : 5);
          const step = inst.symbol.includes('JPY') ? 0.4 : 0.004;
          const mid = typeof inst.price === 'number' && inst.price > 0 ? inst.price : (decimals === 3 ? 150.0 : 1.0);
          const pocLabel = mid.toFixed(decimals);
          const ticks = [mid + step * 2, mid + step, mid, mid - step, mid - step * 2];
          return [inst.symbol, bias, score, regime, state, pocLabel, ticks];
        });

        const accCnt = pairs.filter((p) => p[4] === 'accept').length;
        const watchCnt = pairs.filter((p) => p[4] === 'watch').length;
        const rejCnt = pairs.filter((p) => p[4] === 'reject').length;
        const btnA = $('#matrixFilters button[data-filter="accept"]');
        const btnW = $('#matrixFilters button[data-filter="watch"]');
        const btnR = $('#matrixFilters button[data-filter="reject"]');
        if (btnA) btnA.textContent = `Accept (${accCnt})`;
        if (btnW) btnW.textContent = `Watch (${watchCnt})`;
        if (btnR) btnR.textContent = `Reject (${rejCnt})`;

        renderMarket(currentMatrixFilter);
        drawFocusChart();

        // Update Currency Status Panel lines with real sweep_activity
        const swp = sp.sweep_activity || {};
        const scanLines = $$('.scan .scan-line strong');
        if (scanLines.length >= 7) {
          scanLines[0].textContent = `${swp.completed_pairs ?? pairs.length} / ${swp.total_pairs ?? pairs.length}`;
          scanLines[1].textContent = swp.in_progress
            ? `${swp.last_pair || '--'} -> ${swp.next_pair || '--'}`
            : (data.timestamp_utc || '--').slice(11, 19);
          scanLines[2].textContent = formatCountdown(nextSecs);
          scanLines[3].textContent = sp.active_engine || 'SWING+SCALP';
          scanLines[4].textContent = String(accCnt);
          scanLines[5].textContent = String(watchCnt);
          scanLines[6].textContent = String(rejCnt);
        }
        const scanCtr = $('.scan-ring-center strong');
        if (scanCtr) scanCtr.textContent = `${swp.completed_pairs ?? pairs.length} / ${swp.total_pairs ?? pairs.length}`;
      }

      // Update Currency Focus in Network from active positions or top V7 pair
      const focusSym = sp.active_scanning_symbol || pairs[0]?.[0] || 'EURUSD';
      const topCcy = String(focusSym).replace('_', '').slice(0, 3);
      if (topCcy) {
        $$('#networkSvg .netnode').forEach((n) => n.classList.toggle('core', n.dataset.currency === topCcy));
      }

      // Update Risk & Exposure panel
      const activePositions = Array.isArray(data.active_positions) ? data.active_positions : [];
      const totalLots = activePositions.reduce((s, p) => s + Number(p.lots || 0), 0);
      const grossNotional = totalLots * 100000;
      const equity = Number(broker.equity || 0);
      const usedMargin = (grossNotional / Number(broker.leverage || 100));
      const marginPct = equity > 0 ? (usedMargin / equity) * 100 : 0.0;
      const peakEq = Number(pm.peak_equity || equity || 0);
      const curDd = peakEq > 0 ? Math.max(0, ((peakEq - equity) / peakEq) * 100) : 0.0;
      const riskVals = $$('.risk .risk-metric strong');
      if (riskVals.length >= 4) {
        riskVals[0].textContent = `${Number(sp.daily_loss_pct || 1.50).toFixed(2)}%`;
        riskVals[1].textContent = `${curDd.toFixed(2)}%`;
        riskVals[2].textContent = '$' + grossNotional.toLocaleString('en-US', { maximumFractionDigits: 0 });
        riskVals[3].textContent = `${marginPct.toFixed(1)}%`;
      }
      const riskCtr = $('.risk-center strong');
      if (riskCtr) riskCtr.textContent = `${Math.min(100, Math.round((activePositions.length / (sp.max_concurrency || 6)) * 100))}%`;

      // Update System Telemetry Lines
      const telStates = $$('.telemetry .system-line .tel-state');
      if (telStates.length >= 5) {
        telStates[0].innerHTML = `<i></i>${broker.connected ? 'MT5 Live' : 'Offline'}`;
        telStates[1].innerHTML = `<i></i>${broker.connected ? 'Connected' : 'Disconnected'}`;
        telStates[2].innerHTML = `<i></i>${advScannerRunning ? 'Running' : 'Stopped'}`;
        telStates[3].innerHTML = `<i></i>100%`;
        telStates[4].innerHTML = `<i></i>JSONL Active`;
      }

      // Update Decision Feed + Timeline
      if (decResp && decResp.ok) {
        const decData = await decResp.json();
        const rawList = Array.isArray(decData.decisions) ? decData.decisions : [];
        if (rawList.length > 0) {
          evts = rawList.slice(0, 15).map((d) => {
            const sym = String(d.pair || 'SYSTEM').replace('_', '');
            const dec = String(d.decision || d.status || 'WATCH').toUpperCase();
            const type = dec === 'ACCEPTED' ? 'accept' : (dec === 'SYSTEM' ? 'watch' : 'reject');
            const tm = String(d.timestamp_utc || '').slice(11, 19) || '--:--:--';
            const scoreBit = typeof d.confluence_score === 'number' ? `[Score ${d.confluence_score}] ` : '';
            return { time: tm, symbol: sym, type, reason: `${scoreBit}${d.stage || ''} · ${d.reason || ''}` };
          });
          renderFeed(feedOrder[feedIdx]);
          renderTimeline();
        }
      }
    } catch (err) {
      console.warn('[ADAM Advanced] Telemetry sync warning:', err);
    }
  }

  async function pollAdvTicks() {
    try {
      const resp = await fetch('/api/ticks?t=' + Date.now(), { cache: 'no-store' });
      if (!resp.ok) return;
      const payload = await resp.json();
      const ticks = payload?.ticks || {};
      let selectedUpdated = false;
      for (const [sym, tick] of Object.entries(ticks)) {
        if (!tick || typeof tick.price !== 'number' || tick.price <= 0) continue;
        const decimals = tick.digits || (sym.includes('JPY') ? 3 : 5);
        const oldVal = advLastPrices[sym];
        advLastPrices[sym] = tick.price;
        const pEl = document.getElementById(`advPrice_${sym}`);
        if (pEl) {
          const spreadNote = typeof tick.spread_pips === 'number' ? ` (${tick.spread_pips.toFixed(1)}p)` : '';
          pEl.textContent = `${tick.price.toFixed(decimals)}${spreadNote}`;
          if (typeof oldVal === 'number' && Math.abs(tick.price - oldVal) > 1e-7) {
            pEl.style.color = tick.price > oldVal ? '#32e49e' : '#ff636e';
            window.setTimeout(() => { pEl.style.color = '#9aa7b8'; }, 650);
          }
        }
        const row = pairs.find((r) => r[0] === sym);
        if (row) {
          row[5] = tick.price.toFixed(decimals);
          const step = sym.includes('JPY') ? 0.4 : 0.004;
          row[6] = [tick.price + step * 2, tick.price + step, tick.price, tick.price - step, tick.price - step * 2];
          if (sym === selectedSymbol) selectedUpdated = true;
        }
      }
      if (selectedUpdated) drawFocusChart();
    } catch (_err) {
      // Non-fatal background tick poll error
    }
  }

  $('#advScannerToggleChip')?.addEventListener('click', async () => {
    if (advReadonly) return;
    const endpoint = advScannerRunning ? '/api/scanner/stop' : '/api/scanner/start';
    try {
      const resp = await fetch(endpoint, { method: 'POST' });
      if (resp.ok) await syncAdvancedTelemetry();
    } catch (err) {
      console.warn('[ADAM Advanced] Scanner toggle failed:', err);
    }
  });

  syncAdvancedTelemetry();
  pollAdvTicks();
  setInterval(syncAdvancedTelemetry, 2500);
  setInterval(pollAdvTicks, 1000);

  window.ADAMAdvancedReference = {
    route,
    selectInstrument,
    openNavigation: openNav,
    closeNavigation: closeNav,
  };
})();
