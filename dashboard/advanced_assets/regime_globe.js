/* ============================================================================
   ADAM v5.3 — Mini Illuminated Night-Earth Dome inside Market Regime Spectrum
   Crisp 148px spherical dome LUT over ./textures/earth_lights_2048.png.
   ============================================================================ */

(() => {
  'use strict';

  const canvas = document.getElementById('regimeEarth');
  if (!canvas) return;

  const ctx = canvas.getContext('2d');
  const reduced = window.matchMedia('(prefers-reduced-motion: reduce)');
  const size = 132;
  const totalPx = size * size;
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  canvas.width = size * dpr;
  canvas.height = size * dpr;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

  const texW = 512;
  const texH = 256;
  const texCanvas = document.createElement('canvas');
  texCanvas.width = texW;
  texCanvas.height = texH;
  const tctx = texCanvas.getContext('2d', { willReadFrequently: true });
  let texPixels = null;

  const lutInside = new Uint8Array(totalPx);
  const lutU = new Float32Array(totalPx);
  const lutYIdx = new Int32Array(totalPx);
  const lutBaseR = new Uint8Array(totalPx);
  const lutBaseG = new Uint8Array(totalPx);
  const lutBaseB = new Uint8Array(totalPx);

  const cx = size * 0.5;
  const cy = size * 0.52;
  const r = size * 0.48;
  const tilt = 0.36;
  const cosTilt = Math.cos(tilt);
  const sinTilt = Math.sin(tilt);

  for (let y = 0; y < size; y++) {
    const ny = -(y - cy) / r;
    for (let x = 0; x < size; x++) {
      const idx = y * size + x;
      const nx = (x - cx) / r;
      const d2 = nx * nx + ny * ny;
      if (d2 > 1.0) continue;

      lutInside[idx] = 1;
      const nz = Math.sqrt(Math.max(0, 1.0 - d2));
      const ry = ny * cosTilt + nz * sinTilt;
      const rz = -ny * sinTilt + nz * cosTilt;

      const lat = Math.asin(Math.max(-1, Math.min(1, ry)));
      const lon = Math.atan2(nx, rz);

      lutU[idx] = lon / (Math.PI * 2) + 0.5;
      const v = 0.5 - lat / Math.PI;
      lutYIdx[idx] = Math.min(texH - 1, Math.max(0, (v * texH) | 0)) * texW;

      const fresnel = Math.pow(1.0 - nz, 2.8);
      const sunDot = Math.max(0, -nx * 0.45 + ny * 0.68 + nz * 0.55);
      lutBaseR[idx] = Math.min(255, (7 + sunDot * 22 + fresnel * 112) | 0);
      lutBaseG[idx] = Math.min(255, (14 + sunDot * 34 + fresnel * 178) | 0);
      lutBaseB[idx] = Math.min(255, (26 + sunDot * 54 + fresnel * 244) | 0);
    }
  }

  const outBuf = document.createElement('canvas');
  outBuf.width = size;
  outBuf.height = size;
  const octx = outBuf.getContext('2d');
  const outImg = octx.createImageData(size, size);
  const outData = outImg.data;

  let yawNorm = 0.06;
  let lastDrawTs = 0;

  function drawDome(yawOffset) {
    for (let idx = 0; idx < totalPx; idx++) {
      const p4 = idx * 4;
      if (!lutInside[idx]) {
        outData[p4] = 0;
        outData[p4 + 1] = 0;
        outData[p4 + 2] = 0;
        outData[p4 + 3] = 0;
        continue;
      }

      let cr = lutBaseR[idx];
      let cg = lutBaseG[idx];
      let cb = lutBaseB[idx];

      if (texPixels) {
        let u = lutU[idx] + yawOffset;
        u = u - Math.floor(u);
        const tx = Math.min(texW - 1, (u * texW) | 0);
        const ti = (lutYIdx[idx] + tx) * 4;
        const lr = texPixels[ti];
        const lg = texPixels[ti + 1];
        const lb = texPixels[ti + 2];
        const peak = lr > lg ? (lr > lb ? lr : lb) : (lg > lb ? lg : lb);
        if (peak > 34) {
          const boost = ((peak - 34) / 221) * 2.45;
          cr += (255 * boost * 0.96) | 0;
          cg += (212 * boost * 0.86) | 0;
          cb += (142 * boost * 0.62) | 0;
        }
      }

      outData[p4] = cr > 255 ? 255 : cr;
      outData[p4 + 1] = cg > 255 ? 255 : cg;
      outData[p4 + 2] = cb > 255 ? 255 : cb;
      outData[p4 + 3] = 255;
    }

    octx.putImageData(outImg, 0, 0);
    ctx.clearRect(0, 0, size, size);
    ctx.drawImage(outBuf, 0, 0, size, size);
  }

  const img = new Image();
  img.onload = () => {
    tctx.drawImage(img, 0, 0, texW, texH);
    try {
      texPixels = tctx.getImageData(0, 0, texW, texH).data;
    } catch {
      texPixels = null;
    }
    drawDome(yawNorm);
  };
  img.src = './advanced_assets/textures/earth_lights_2048.png';

  function loop(ts) {
    if (!reduced.matches && !document.hidden) {
      if (ts - lastDrawTs >= 55) {
        const dt = lastDrawTs ? Math.min(120, ts - lastDrawTs) : 55;
        lastDrawTs = ts;
        yawNorm = (yawNorm + dt * 0.000028) % 1.0;
        drawDome(yawNorm);
      }
    }
    requestAnimationFrame(loop);
  }

  drawDome(yawNorm);
  requestAnimationFrame(loop);
})();
