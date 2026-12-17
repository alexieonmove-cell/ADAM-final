/* ============================================================================
   ADAM v5.3 — Market Dynamics Theatre (Volumetric 3D Particle Mountain Ridges)
   Renders layered volumetric gradient mountain silhouettes + star-dot particle
   mesh + glowing white/emerald crests + aligned frosted glass label pills.
   ============================================================================ */

(() => {
  'use strict';

  const canvas = document.getElementById('waveCanvas');
  const stage = canvas?.closest('.theatre-stage');
  if (!canvas || !stage) return;

  const ctx = canvas.getContext('2d');
  const reduced = window.matchMedia('(prefers-reduced-motion: reduce)');

  let width = 1;
  let height = 1;
  let activeLayer = 'liquidity';

  // Peak geometry calibrated to reference stepped silhouette:
  // USDCHF (low left) -> EURUSD (tall left-mid) -> XAUUSD (tallest crest) -> GBPJPY -> AUDUSD
  const peaks = [
    { symbol: 'USDCHF', dir: 'down', x: 0.13, amp: 34,  spread: 0.050, zFocus: 0.50, rgb: '218, 232, 240', pillGap: 36 },
    { symbol: 'EURUSD', dir: 'up',   x: 0.28, amp: 76,  spread: 0.056, zFocus: 0.56, rgb: '64, 242, 168',  pillGap: 44 },
    { symbol: 'XAUUSD', dir: 'up',   x: 0.49, amp: 108, spread: 0.064, zFocus: 0.60, rgb: '88, 250, 182',  pillGap: 34 },
    { symbol: 'GBPJPY', dir: 'down', x: 0.70, amp: 68,  spread: 0.054, zFocus: 0.54, rgb: '218, 232, 240', pillGap: 40 },
    { symbol: 'AUDUSD', dir: 'up',   x: 0.88, amp: 52,  spread: 0.052, zFocus: 0.55, rgb: '72, 242, 170',  pillGap: 42 },
  ];

  const labelLayer = document.getElementById('waveLabels');
  const pillEls = peaks.map((p) => {
    const el = document.createElement('div');
    el.className = 'wave-pill';
    el.innerHTML = `${p.symbol} <b class="${p.dir === 'up' ? 'ok' : 'bad'}">${p.dir === 'up' ? '▲' : '▼'}</b>`;
    labelLayer?.appendChild(el);
    return el;
  });

  function resize() {
    const rect = canvas.getBoundingClientRect();
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    width = Math.max(1, rect.width);
    height = Math.max(1, rect.height);
    canvas.width = Math.floor(width * dpr);
    canvas.height = Math.floor(height * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  new ResizeObserver(resize).observe(canvas);
  resize();

  function layerMultiplier() {
    if (activeLayer === 'volatility') return 1.12;
    if (activeLayer === 'momentum') return 0.95;
    return 1.0;
  }

  function ridgeHeight(nx, nz, time) {
    const scale = layerMultiplier();
    let elev = 0;
    for (const p of peaks) {
      const dx = (nx - p.x) / p.spread;
      const dz = (nz - p.zFocus) / 0.36;
      elev += p.amp * scale * Math.exp(-0.5 * (dx * dx + dz * dz));
    }
    const ripple =
      Math.sin(nx * 22 + time * 1.1 + nz * 4.2) * 3.8 +
      Math.cos(nx * 10 - time * 0.7 + nz * 2.0) * 2.6;
    const envelope = Math.sin(nz * Math.PI);
    return Math.max(0, elev + ripple * (0.35 + 0.65 * envelope));
  }

  function project(nx, nz, elev) {
    const depthScale = 0.89 + nz * 0.13;
    const px = width * 0.5 + (nx - 0.5) * width * 0.98 * depthScale;
    const baseY = height * 0.88 - nz * (height * 0.14);
    const py = baseY - elev * (height / 192);
    return { x: px, y: py, baseY };
  }

  function paletteFor(nx) {
    if (activeLayer === 'volatility') {
      const mid = Math.exp(-Math.pow((nx - 0.48) / 0.28, 2));
      return mid > 0.45 ? '255, 118, 134' : '222, 228, 236';
    }
    if (activeLayer === 'momentum') {
      const em = Math.exp(-Math.pow((nx - 0.45) / 0.26, 2));
      return em > 0.36 ? '92, 242, 182' : '212, 228, 236';
    }
    const greenZone =
      Math.exp(-Math.pow((nx - 0.39) / 0.18, 2)) +
      0.85 * Math.exp(-Math.pow((nx - 0.87) / 0.08, 2));
    return greenZone > 0.40 ? '58, 242, 166' : '214, 228, 236';
  }

  let simTime = 0;
  let lastTs = 0;

  function render(ts) {
    const dt = lastTs ? Math.min(50, ts - lastTs) : 16;
    lastTs = ts;
    if (!reduced.matches && !document.hidden) {
      simTime += dt * 0.00052;
    }

    ctx.clearRect(0, 0, width, height);

    // Subtle luminous base mist beneath mountains
    const floorMist = ctx.createLinearGradient(0, height * 0.62, 0, height);
    floorMist.addColorStop(0.0, 'rgba(38, 175, 118, 0.0)');
    floorMist.addColorStop(0.65, 'rgba(42, 210, 140, 0.09)');
    floorMist.addColorStop(1.0, 'rgba(4, 6, 8, 0.94)');
    ctx.fillStyle = floorMist;
    ctx.fillRect(0, height * 0.62, width, height * 0.38);

    const depthSlices = 20;
    const xCols = 112;

    for (let zi = 0; zi < depthSlices; zi++) {
      const nz = zi / (depthSlices - 1);
      const isMajorBand = zi === 7 || zi === 12 || zi === 16;

      // Volumetric translucent mountain body fill on major bands (gives rich 3D depth)
      if (isMajorBand) {
        ctx.beginPath();
        const pts = [];
        for (let xi = 0; xi <= 112; xi++) {
          const nx = xi / 112;
          const elev = ridgeHeight(nx, nz, simTime);
          const pt = project(nx, nz, elev);
          pts.push(pt);
          if (xi === 0) ctx.moveTo(pt.x, pt.y);
          else ctx.lineTo(pt.x, pt.y);
        }
        const last = pts[pts.length - 1];
        const first = pts[0];
        ctx.lineTo(last.x, height * 0.92);
        ctx.lineTo(first.x, height * 0.92);
        ctx.closePath();

        const volGrad = ctx.createLinearGradient(0, height * 0.25, 0, height * 0.92);
        if (activeLayer === 'volatility') {
          volGrad.addColorStop(0.0, 'rgba(255, 108, 128, 0.14)');
          volGrad.addColorStop(0.6, 'rgba(92, 42, 54, 0.06)');
          volGrad.addColorStop(1.0, 'rgba(4, 6, 8, 0.0)');
        } else {
          volGrad.addColorStop(0.0, zi === 12 ? 'rgba(66, 245, 172, 0.20)' : 'rgba(130, 214, 198, 0.11)');
          volGrad.addColorStop(0.55, 'rgba(24, 98, 72, 0.07)');
          volGrad.addColorStop(1.0, 'rgba(4, 6, 8, 0.0)');
        }
        ctx.fillStyle = volGrad;
        ctx.fill();
      }

      // Wireframe contour thread
      ctx.beginPath();
      for (let xi = 0; xi <= 108; xi++) {
        const nx = xi / 108;
        const elev = ridgeHeight(nx, nz, simTime);
        const pt = project(nx, nz, elev);
        if (xi === 0) ctx.moveTo(pt.x, pt.y);
        else ctx.lineTo(pt.x, pt.y);
      }
      const alpha = 0.08 + Math.sin(nz * Math.PI) * 0.28;
      ctx.strokeStyle = isMajorBand
        ? `rgba(186, 255, 228, ${(alpha * 1.1).toFixed(3)})`
        : `rgba(195, 220, 228, ${(alpha * 0.42).toFixed(3)})`;
      ctx.lineWidth = isMajorBand ? 1.05 : 0.55;
      ctx.stroke();

      // Glowing starlight dot matrix across terrain
      for (let xi = 0; xi <= xCols; xi++) {
        const nx = xi / xCols;
        const elev = ridgeHeight(nx, nz, simTime);
        const pt = project(nx, nz, elev);
        const crestBoost = Math.min(1, elev / 68);
        const rgb = paletteFor(nx);
        const dotAlpha = Math.min(0.95, 0.14 + crestBoost * 0.78 * Math.sin(nz * Math.PI * 0.92 + 0.12));
        const dotSize = elev > 42 ? 1.45 : 0.98;

        ctx.fillStyle = `rgba(${rgb}, ${dotAlpha.toFixed(3)})`;
        ctx.fillRect(pt.x - dotSize * 0.5, pt.y - dotSize * 0.5, dotSize, dotSize);

        if (zi > 15 && crestBoost > 0.42) {
          const mirrorY = height * 0.91 + (height * 0.91 - pt.y) * 0.12;
          if (mirrorY < height - 2) {
            ctx.fillStyle = `rgba(${rgb}, ${(dotAlpha * 0.20).toFixed(3)})`;
            ctx.fillRect(pt.x, mirrorY, 1.0, 1.0);
          }
        }
      }
    }

    // Incandescent bright cyber-emerald / icy-white main horizon crest ribbon
    const crestZ = 0.56;
    ctx.save();
    ctx.beginPath();
    for (let xi = 0; xi <= 150; xi++) {
      const nx = xi / 150;
      const elev = ridgeHeight(nx, crestZ, simTime);
      const pt = project(nx, crestZ, elev);
      if (xi === 0) ctx.moveTo(pt.x, pt.y);
      else ctx.lineTo(pt.x, pt.y);
    }
    ctx.strokeStyle = 'rgba(228, 255, 244, 0.88)';
    ctx.lineWidth = 1.75;
    ctx.shadowBlur = 14;
    ctx.shadowColor = activeLayer === 'volatility' ? '#ff6f80' : '#45f4a8';
    ctx.stroke();
    ctx.restore();

    // Glowing vertical needles + bright peak beacons + synced frosted-glass pills
    for (let i = 0; i < peaks.length; i++) {
      const p = peaks[i];
      const elev = ridgeHeight(p.x, p.zFocus, simTime);
      const pt = project(p.x, p.zFocus, elev);
      const pillTopY = Math.max(28, pt.y - p.pillGap);

      const lineGrad = ctx.createLinearGradient(pt.x, pillTopY, pt.x, pt.y);
      lineGrad.addColorStop(0, 'rgba(255, 255, 255, 0.42)');
      lineGrad.addColorStop(1, `rgba(${p.rgb}, 0.88)`);
      ctx.beginPath();
      ctx.moveTo(pt.x, pillTopY);
      ctx.lineTo(pt.x, pt.y);
      ctx.strokeStyle = lineGrad;
      ctx.lineWidth = 1.05;
      ctx.stroke();

      ctx.save();
      ctx.beginPath();
      ctx.arc(pt.x, pt.y, 3.2, 0, Math.PI * 2);
      ctx.fillStyle = '#ffffff';
      ctx.shadowBlur = 14;
      ctx.shadowColor = `rgb(${p.rgb})`;
      ctx.fill();
      ctx.restore();

      const pillEl = pillEls[i];
      if (pillEl) {
        const clampedX = Math.max(46, Math.min(width - 46, pt.x));
        pillEl.style.left = `${clampedX.toFixed(1)}px`;
        pillEl.style.top = `${pillTopY.toFixed(1)}px`;
      }
    }

    requestAnimationFrame(render);
  }

  requestAnimationFrame(render);

  const controls = document.getElementById('theatreControls');
  controls?.addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-layer]');
    if (!btn) return;
    activeLayer = btn.dataset.layer;
    controls.querySelectorAll('button').forEach((b) => {
      const isAct = b === btn;
      b.classList.toggle('active', isAct);
      b.setAttribute('aria-pressed', String(isAct));
    });
  });
})();
