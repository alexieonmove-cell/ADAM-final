/* ============================================================================
   ADAM v5.3 — Photorealistic 3D Night-Lights Earth & Brushed Chrome Pedestal
   Offline Three.js (./three/three.module.js) with procedural studio IBL envMap,
   multi-tap golden coastal/city bloom, drifting cloud mist, & recessed light base.
   ============================================================================ */

(async () => {
  'use strict';

  const stage = document.getElementById('globeStage');
  const canvas = document.getElementById('earthCanvas');
  if (!stage || !canvas) return;

  let T;
  try {
    T = await import('./three/three.module.js');
  } catch (err) {
    console.warn('[ADAM] Local Three.js unavailable; keeping fallback poster.', err);
    return;
  }

  let renderer;
  try {
    renderer = new T.WebGLRenderer({
      canvas,
      alpha: true,
      antialias: true,
      preserveDrawingBuffer: true,
      powerPreference: 'high-performance',
    });
  } catch (err) {
    console.warn('[ADAM] WebGL unavailable; keeping fallback poster.', err);
    return;
  }

  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  renderer.outputColorSpace = T.SRGBColorSpace;
  renderer.toneMapping = T.ACESFilmicToneMapping;
  renderer.toneMappingExposure = 1.28;

  const scene = new T.Scene();
  const camera = new T.PerspectiveCamera(34, 1, 0.1, 100);
  camera.position.set(0, 0.22, 4.72);
  camera.lookAt(0, -0.10, 0);

  // ============================================================================
  // Procedural Studio HDR Environment Map for Realistic Brushed Chrome Pedestal
  // ============================================================================
  function buildStudioEnvMap() {
    const ec = document.createElement('canvas');
    ec.width = 512;
    ec.height = 256;
    const ectx = ec.getContext('2d');

    const bg = ectx.createLinearGradient(0, 0, 0, 256);
    bg.addColorStop(0.0, '#09121e');
    bg.addColorStop(0.45, '#132436');
    bg.addColorStop(0.55, '#040608');
    bg.addColorStop(1.0, '#010203');
    ectx.fillStyle = bg;
    ectx.fillRect(0, 0, 512, 256);

    // Cool cyan overhead studio strip
    const strip1 = ectx.createRadialGradient(140, 62, 6, 140, 62, 130);
    strip1.addColorStop(0.0, 'rgba(170, 232, 255, 0.98)');
    strip1.addColorStop(0.45, 'rgba(92, 178, 240, 0.45)');
    strip1.addColorStop(1.0, 'rgba(0,0,0,0)');
    ectx.fillStyle = strip1;
    ectx.fillRect(0, 0, 512, 256);

    // Warm champagne titanium studio bounce on right
    const strip2 = ectx.createRadialGradient(385, 76, 8, 385, 76, 120);
    strip2.addColorStop(0.0, 'rgba(255, 226, 182, 0.85)');
    strip2.addColorStop(0.5, 'rgba(195, 148, 96, 0.25)');
    strip2.addColorStop(1.0, 'rgba(0,0,0,0)');
    ectx.fillStyle = strip2;
    ectx.fillRect(0, 0, 512, 256);

    const tex = new T.CanvasTexture(ec);
    tex.mapping = T.EquirectangularReflectionMapping;
    tex.colorSpace = T.SRGBColorSpace;
    const pmrem = new T.PMREMGenerator(renderer);
    const rt = pmrem.fromEquirectangular(tex);
    tex.dispose();
    pmrem.dispose();
    return rt.texture;
  }

  scene.environment = buildStudioEnvMap();

  function makeRadialTexture(stops) {
    const c = document.createElement('canvas');
    c.width = 256;
    c.height = 256;
    const ctx = c.getContext('2d');
    const g = ctx.createRadialGradient(128, 128, 2, 128, 128, 128);
    for (const [off, col] of stops) g.addColorStop(off, col);
    ctx.fillStyle = g;
    ctx.fillRect(0, 0, 256, 256);
    const tex = new T.CanvasTexture(c);
    tex.colorSpace = T.SRGBColorSpace;
    return tex;
  }

  // Load offline planetary maps
  const texLoader = new T.TextureLoader();
  const loadTex = async (url, isColor = true) => {
    try {
      const t = await texLoader.loadAsync(url);
      t.colorSpace = isColor ? T.SRGBColorSpace : T.NoColorSpace;
      t.anisotropy = Math.min(8, renderer.capabilities.getMaxAnisotropy());
      if (!isColor || url.includes('clouds')) t.wrapS = T.RepeatWrapping;
      return t;
    } catch {
      return null;
    }
  };

  const [lightsTex, specTex, normalTex, cloudsTex] = await Promise.all([
    loadTex('./advanced_assets/textures/earth_lights_2048.png', true),
    loadTex('./advanced_assets/textures/earth_specular_2048.jpg', false),
    loadTex('./advanced_assets/textures/earth_normal_2048.jpg', false),
    loadTex('./advanced_assets/textures/earth_clouds_1024.png', false),
  ]);

  if (cloudsTex) cloudsTex.wrapS = T.RepeatWrapping;
  if (lightsTex) lightsTex.wrapS = T.RepeatWrapping;

  const fallbackBlack = new T.DataTexture(new Uint8Array([0, 0, 0, 255]), 1, 1);
  fallbackBlack.needsUpdate = true;

  const globeCenterY = 0.14;
  const globeRadius = 0.96;
  const earthRoot = new T.Group();
  earthRoot.position.y = globeCenterY;
  earthRoot.rotation.set(0.22, -1.78, 0.05); // Centered on Europe, Mediterranean & Africa
  scene.add(earthRoot);

  // Custom Photorealistic GLSL Earth Shader:
  // Deep midnight marine ocean + sculpted rock continents + multi-ring amber-gold
  // city & coastal bloom + drifting atmospheric silver cloud wisps + icy Fresnel rim.
  const earthShaderMat = new T.ShaderMaterial({
    uniforms: {
      uLightsMap: { value: lightsTex || fallbackBlack },
      uSpecMap:   { value: specTex || fallbackBlack },
      uNormalMap: { value: normalTex || fallbackBlack },
      uCloudsMap: { value: cloudsTex || fallbackBlack },
      uHasSpec:   { value: specTex ? 1.0 : 0.0 },
      uHasNorm:   { value: normalTex ? 1.0 : 0.0 },
      uHasClouds: { value: cloudsTex ? 1.0 : 0.0 },
      uCloudShift:{ value: 0.0 },
      uLightDir:  { value: new T.Vector3(-0.76, 0.58, 0.58).normalize() },
      uRimDir:    { value: new T.Vector3(0.75, 0.18, -0.35).normalize() },
    },
    vertexShader: `
      varying vec2 vUv;
      varying vec3 vWorldNormal;
      varying vec3 vViewPosition;
      void main() {
        vUv = uv;
        vec4 mvPosition = modelViewMatrix * vec4(position, 1.0);
        vViewPosition = -mvPosition.xyz;
        vWorldNormal = normalize(mat3(modelMatrix) * normal);
        gl_Position = projectionMatrix * mvPosition;
      }
    `,
    fragmentShader: `
      uniform sampler2D uLightsMap;
      uniform sampler2D uSpecMap;
      uniform sampler2D uNormalMap;
      uniform sampler2D uCloudsMap;
      uniform float uHasSpec;
      uniform float uHasNorm;
      uniform float uHasClouds;
      uniform float uCloudShift;
      uniform vec3 uLightDir;
      uniform vec3 uRimDir;

      varying vec2 vUv;
      varying vec3 vWorldNormal;
      varying vec3 vViewPosition;

      float lightStrength(vec2 uv) {
        vec3 c = texture2D(uLightsMap, uv).rgb;
        return max(max(c.r, c.g), c.b);
      }

      void main() {
        vec3 N = normalize(vWorldNormal);
        vec3 V = normalize(vViewPosition);
        vec3 Nview = normalize((viewMatrix * vec4(N, 0.0)).xyz);
        vec3 Lview = normalize((viewMatrix * vec4(uLightDir, 0.0)).xyz);

        float specSample = uHasSpec > 0.5 ? texture2D(uSpecMap, vUv).r : 0.5;
        vec3 normSample = uHasNorm > 0.5 ? (texture2D(uNormalMap, vUv).xyz * 2.0 - 1.0) : vec3(0.0, 0.0, 1.0);
        float cloudSample = uHasClouds > 0.5 ? texture2D(uCloudsMap, vec2(vUv.x + uCloudShift, vUv.y)).r : 0.0;

        float oceanMask = smoothstep(0.28, 0.68, specSample);
        float landMask = 1.0 - oceanMask;

        // Topographic continent relief sculpted by directional key light
        float relief = dot(normalize(vec3(normSample.xy * 1.15, 1.0)), normalize(vec3(-0.65, 0.55, 0.72)));
        float nDotL = clamp(dot(Nview, Lview), 0.0, 1.0);
        float wrapLight = clamp((dot(Nview, Lview) + 0.28) / 1.28, 0.0, 1.0);

        // Oceans: moody obsidian-marine navy catching a cool icy specular sheen on upper-left
        vec3 deepSea = vec3(0.010, 0.028, 0.064);
        vec3 litSea  = vec3(0.048, 0.165, 0.305);
        vec3 H = normalize(Lview + V);
        float seaSpec = pow(max(dot(Nview, H), 0.0), 42.0) * oceanMask;
        vec3 oceanCol = mix(deepSea, litSea, pow(wrapLight, 1.45)) + vec3(0.42, 0.72, 0.96) * seaSpec * 0.55;

        // Land: dark metallic charcoal rock with crisp silver coastline edge
        vec3 darkLand = vec3(0.022, 0.028, 0.036);
        vec3 litLand  = vec3(0.115, 0.140, 0.175) * (0.70 + 0.55 * relief);
        vec3 landCol  = mix(darkLand, litLand, pow(wrapLight, 1.35));
        float coastRim = smoothstep(0.18, 0.5, oceanMask) * smoothstep(0.82, 0.5, oceanMask);
        vec3 coastHighlight = vec3(0.35, 0.68, 0.95) * coastRim * (0.28 + 0.45 * wrapLight);

        vec3 surfaceCol = mix(landCol, oceanCol, oceanMask) + coastHighlight;

        // Subtle atmospheric cloud wisps catching silvery-ice upper-left illumination
        float cloudWisps = smoothstep(0.22, 0.78, cloudSample) * pow(wrapLight, 0.9);
        surfaceCol = mix(surfaceCol, vec3(0.42, 0.62, 0.80), cloudWisps * 0.38);

        // Multi-ring radial sampling of earth_lights for authentic warm golden halo + sharp cores
        float c0 = lightStrength(vUv);
        vec2 o1 = vec2(0.0020, 0.0020);
        vec2 o2 = vec2(0.0048, 0.0048);
        float ring1 = (
          lightStrength(vUv + vec2( o1.x,  0.0)) + lightStrength(vUv + vec2(-o1.x,  0.0)) +
          lightStrength(vUv + vec2( 0.0,  o1.y)) + lightStrength(vUv + vec2( 0.0, -o1.y))
        ) * 0.25;
        float ring2 = (
          lightStrength(vUv + vec2( o2.x,  o2.y)) + lightStrength(vUv + vec2(-o2.x,  o2.y)) +
          lightStrength(vUv + vec2( o2.x, -o2.y)) + lightStrength(vUv + vec2(-o2.x, -o2.y))
        ) * 0.25;

        float coreMask = smoothstep(0.08, 0.44, c0);
        float haloMask = smoothstep(0.06, 0.40, ring1 * 0.65 + ring2 * 0.35);

        vec3 warmHaloCol = vec3(1.0, 0.54, 0.16) * pow(haloMask, 1.15) * 1.45;
        vec3 brightCoreCol = mix(vec3(1.0, 0.78, 0.34), vec3(1.0, 0.96, 0.84), coreMask) * coreMask * 2.55;
        float nightWeight = mix(1.05, 0.68, nDotL);
        float cloudOcclusion = 1.0 - cloudWisps * 0.32;
        vec3 cityEmissive = (warmHaloCol + brightCoreCol) * nightWeight * cloudOcclusion * (0.45 + 0.55 * landMask + 0.2 * coreMask);

        // Delicate icy-blue grazing atmosphere rim + warm right rim edge
        float ndv = clamp(dot(Nview, V), 0.0, 1.0);
        float fresnel = pow(1.0 - ndv, 3.3);
        float crispLimb = pow(1.0 - ndv, 6.2);
        vec3 atmosRim =
          vec3(0.28, 0.66, 1.0) * fresnel * (0.55 + 0.65 * wrapLight) +
          vec3(0.84, 0.95, 1.0) * crispLimb * 0.75;

        float warmRight = clamp(dot(N, uRimDir), 0.0, 1.0);
        vec3 warmRimCol = vec3(0.96, 0.72, 0.44) * pow(1.0 - ndv, 3.1) * warmRight * 0.55;

        vec3 finalCol = surfaceCol + cityEmissive + atmosRim + warmRimCol;
        gl_FragColor = vec4(finalCol, 1.0);
      }
    `,
  });

  const earthMesh = new T.Mesh(new T.SphereGeometry(globeRadius, 128, 96), earthShaderMat);
  earthRoot.add(earthMesh);

  // Soft outer volumetric atmospheric halo (BackSide Fresnel glow)
  const haloMat = new T.ShaderMaterial({
    transparent: true,
    depthWrite: false,
    side: T.BackSide,
    blending: T.AdditiveBlending,
    vertexShader: `
      varying vec3 vNormalView;
      varying vec3 vViewDir;
      void main() {
        vec4 mv = modelViewMatrix * vec4(position, 1.0);
        vViewDir = normalize(-mv.xyz);
        vNormalView = normalize(normalMatrix * normal);
        gl_Position = projectionMatrix * mv;
      }
    `,
    fragmentShader: `
      varying vec3 vNormalView;
      varying vec3 vViewDir;
      void main() {
        float rim = pow(clamp(0.70 - dot(vNormalView, vViewDir), 0.0, 1.0), 3.6);
        vec3 col = mix(vec3(0.22, 0.60, 1.0), vec3(0.82, 0.95, 1.0), rim);
        gl_FragColor = vec4(col, rim * 0.50);
      }
    `,
  });
  const outerHalo = new T.Mesh(new T.SphereGeometry(globeRadius * 1.13, 64, 48), haloMat);
  outerHalo.position.y = globeCenterY;
  scene.add(outerHalo);

  // Delicate Orbital Trajectory Filaments & Warm Fiery Light Motes (zero boxy wireframe grid!)
  const orbitGroup = new T.Group();
  orbitGroup.position.y = globeCenterY;
  scene.add(orbitGroup);

  const sparkTex = makeRadialTexture([
    [0.0, 'rgba(255, 250, 235, 1.0)'],
    [0.3, 'rgba(255, 206, 138, 0.65)'],
    [1.0, 'rgba(0, 0, 0, 0.0)'],
  ]);
  const coolSparkTex = makeRadialTexture([
    [0.0, 'rgba(240, 252, 255, 1.0)'],
    [0.3, 'rgba(130, 212, 255, 0.55)'],
    [1.0, 'rgba(0, 0, 0, 0.0)'],
  ]);

  const orbitConfigs = [
    { rx: 1.24, ry: 1.13, rotX: 1.24, rotY: 0.25,  rotZ: -0.22, color: 0xf7cf98, op: 0.28, speed:  0.34, phase: 0.4, warm: true },
    { rx: 1.29, ry: 1.16, rotX: 0.86, rotY: -0.36, rotZ:  0.34, color: 0x9cd8ff, op: 0.26, speed: -0.27, phase: 2.1, warm: false },
    { rx: 1.19, ry: 1.14, rotX: 1.48, rotY: 0.46,  rotZ:  0.14, color: 0xffe2ba, op: 0.22, speed:  0.22, phase: 3.9, warm: true },
  ];

  const orbitSparks = [];
  for (const cfg of orbitConfigs) {
    const plane = new T.Group();
    plane.rotation.set(cfg.rotX, cfg.rotY, cfg.rotZ);
    orbitGroup.add(plane);

    const pts = new T.EllipseCurve(0, 0, cfg.rx, cfg.ry, 0, Math.PI * 2, false, 0)
      .getPoints(180)
      .map((p) => new T.Vector3(p.x, p.y, 0));
    const lineMat = new T.LineBasicMaterial({
      color: cfg.color,
      transparent: true,
      opacity: cfg.op,
      blending: T.AdditiveBlending,
      depthWrite: false,
    });
    plane.add(new T.LineLoop(new T.BufferGeometry().setFromPoints(pts), lineMat));

    for (let s = 0; s < 2; s++) {
      const sprite = new T.Sprite(
        new T.SpriteMaterial({
          map: cfg.warm ? sparkTex : coolSparkTex,
          transparent: true,
          opacity: 0.95,
          blending: T.AdditiveBlending,
          depthWrite: false,
        })
      );
      sprite.scale.set(0.095, 0.095, 1);
      plane.add(sprite);
      orbitSparks.push({ sprite, rx: cfg.rx, ry: cfg.ry, speed: cfg.speed, phase: cfg.phase + s * Math.PI });
    }
  }

  // ============================================================================
  // Heavy Machined Chrome & Lit Cyan-Glass Architectural Pedestal
  // ============================================================================
  const pedestal = new T.Group();
  pedestal.position.y = -0.86;
  scene.add(pedestal);

  // Wide observatory ambient floor light flare underneath pedestal
  const floorFlareTex = makeRadialTexture([
    [0.0, 'rgba(138, 224, 255, 0.48)'],
    [0.35, 'rgba(54, 152, 214, 0.16)'],
    [0.75, 'rgba(20, 62, 102, 0.04)'],
    [1.0, 'rgba(0, 0, 0, 0.0)'],
  ]);
  const floorGlow = new T.Mesh(
    new T.PlaneGeometry(4.4, 1.5),
    new T.MeshBasicMaterial({
      map: floorFlareTex,
      transparent: true,
      opacity: 0.92,
      blending: T.AdditiveBlending,
      depthWrite: false,
      side: T.DoubleSide,
    })
  );
  floorGlow.rotation.x = -Math.PI / 2;
  floorGlow.position.y = -0.05;
  pedestal.add(floorGlow);

  // Horizontal observatory floor sheen streaks extending left & right
  const floorStreak = new T.Sprite(
    new T.SpriteMaterial({
      map: makeRadialTexture([
        [0.0, 'rgba(165, 226, 255, 0.34)'],
        [0.4, 'rgba(72, 156, 212, 0.10)'],
        [1.0, 'rgba(0, 0, 0, 0.0)'],
      ]),
      transparent: true,
      opacity: 0.8,
      blending: T.AdditiveBlending,
      depthWrite: false,
    })
  );
  floorStreak.position.y = -0.04;
  floorStreak.scale.set(4.5, 0.34, 1);
  pedestal.add(floorStreak);

  // PBR Brushed Gunmetal Chrome & Clearcoat Smoked Glass Materials
  const brushedChromeMat = new T.MeshPhysicalMaterial({
    color: 0x16202a,
    metalness: 0.92,
    roughness: 0.22,
    clearcoat: 0.85,
    clearcoatRoughness: 0.15,
    envMapIntensity: 2.35,
  });

  const brightTrimMat = new T.MeshPhysicalMaterial({
    color: 0x5c6e80,
    metalness: 0.96,
    roughness: 0.14,
    clearcoat: 1.0,
    envMapIntensity: 2.8,
  });

  // Tiered stepped pedestal discs
  const outerBase = new T.Mesh(new T.CylinderGeometry(1.18, 1.32, 0.052, 96), brushedChromeMat);
  outerBase.position.y = -0.036;
  pedestal.add(outerBase);

  const midTier = new T.Mesh(new T.CylinderGeometry(0.90, 0.98, 0.048, 96), brushedChromeMat);
  midTier.position.y = -0.008;
  pedestal.add(midTier);

  const innerCoreCap = new T.Mesh(new T.CylinderGeometry(0.60, 0.68, 0.042, 96), brushedChromeMat);
  innerCoreCap.position.y = 0.016;
  pedestal.add(innerCoreCap);

  // Precision machined chrome rim bevels + recessed glowing ice-cyan LED channels
  const hardwareRings = [
    { r: 0.60, tube: 0.011, y: 0.036, mat: brightTrimMat },
    { r: 0.89, tube: 0.012, y: 0.015, mat: brightTrimMat },
    { r: 1.18, tube: 0.012, y: -0.012, mat: brightTrimMat },
  ];
  for (const hr of hardwareRings) {
    const m = new T.Mesh(new T.TorusGeometry(hr.r, hr.tube, 14, 144), hr.mat);
    m.rotation.x = Math.PI / 2;
    m.position.y = hr.y;
    pedestal.add(m);
  }

  const lightChannels = [
    { r: 0.67, tube: 0.011, y: 0.021, color: 0xdffaff, op: 0.95 },
    { r: 0.97, tube: 0.011, y: -0.006, color: 0x76d9ff, op: 0.90 },
    { r: 1.24, tube: 0.009, y: -0.034, color: 0xa4e6ff, op: 0.72 },
  ];
  for (const lc of lightChannels) {
    const glowRing = new T.Mesh(
      new T.TorusGeometry(lc.r, lc.tube, 14, 160),
      new T.MeshBasicMaterial({
        color: lc.color,
        transparent: true,
        opacity: lc.op,
        blending: T.AdditiveBlending,
        depthWrite: false,
      })
    );
    glowRing.rotation.x = Math.PI / 2;
    glowRing.position.y = lc.y;
    pedestal.add(glowRing);
  }

  // Upward subtle cyan energy cradle reflecting onto south pole of Earth
  const cradleGlow = new T.Sprite(
    new T.SpriteMaterial({
      map: makeRadialTexture([
        [0.0, 'rgba(138, 228, 255, 0.34)'],
        [0.45, 'rgba(56, 148, 224, 0.10)'],
        [1.0, 'rgba(0, 0, 0, 0.0)'],
      ]),
      transparent: true,
      opacity: 0.75,
      blending: T.AdditiveBlending,
      depthWrite: false,
    })
  );
  cradleGlow.position.y = 0.14;
  cradleGlow.scale.set(1.6, 0.42, 1);
  pedestal.add(cradleGlow);

  // ============================================================================
  // Geographic Trading Session Centres (Indicative Local UTC Windows)
  // ============================================================================
  const sessions = [
    { name: 'London',   lat: 51.50,  lon: -0.12,  tz: 'Europe/London',    start: 7,  end: 16, utcStr: '07:00-16:00 UTC' },
    { name: 'New York', lat: 40.71,  lon: -74.00, tz: 'America/New_York', start: 8,  end: 17, utcStr: '12:00-20:00 UTC' },
    { name: 'Tokyo',    lat: 35.67,  lon: 139.65, tz: 'Asia/Tokyo',       start: 9,  end: 18, utcStr: '00:00-09:00 UTC' },
    { name: 'Sydney',   lat: -33.86, lon: 151.20, tz: 'Australia/Sydney', start: 8,  end: 17, utcStr: '22:00-07:00 UTC' },
  ];

  function latLonToVec3(lat, lon, radius = globeRadius * 1.015) {
    const phi = (90 - lat) * (Math.PI / 180);
    const theta = (lon + 180) * (Math.PI / 180);
    return new T.Vector3(
      -radius * Math.sin(phi) * Math.cos(theta),
       radius * Math.cos(phi),
       radius * Math.sin(phi) * Math.sin(theta)
    );
  }

  const markerHaloTex = makeRadialTexture([
    [0.0, 'rgba(255, 220, 148, 1.0)'],
    [0.38, 'rgba(255, 174, 68, 0.42)'],
    [1.0, 'rgba(0, 0, 0, 0.0)'],
  ]);

  const markers = sessions.map((c) => {
    const pos = latLonToVec3(c.lat, c.lon);
    const dot = new T.Mesh(
      new T.SphereGeometry(0.016, 12, 12),
      new T.MeshBasicMaterial({ color: 0x7e8792 })
    );
    dot.position.copy(pos);
    earthRoot.add(dot);

    const halo = new T.Sprite(
      new T.SpriteMaterial({
        map: markerHaloTex,
        transparent: true,
        opacity: 0,
        blending: T.AdditiveBlending,
        depthWrite: false,
      })
    );
    halo.position.copy(pos.clone().multiplyScalar(1.012));
    halo.scale.set(0.14, 0.14, 1);
    earthRoot.add(halo);

    return {
      c,
      dot,
      halo,
      fmt: new Intl.DateTimeFormat('en-US', {
        timeZone: c.tz,
        weekday: 'short',
        hour: '2-digit',
        hourCycle: 'h23',
      }),
    };
  });

  function updateSessions() {
    const activeNames = [];
    const now = new Date();
    for (const m of markers) {
      const parts = m.fmt.formatToParts(now);
      const weekday = parts.find((p) => p.type === 'weekday')?.value;
      const hour = Number(parts.find((p) => p.type === 'hour')?.value);
      const isOpen = !['Sat', 'Sun'].includes(weekday) && hour >= m.c.start && hour < m.c.end;

      m.dot.material.color.setHex(isOpen ? 0xffcf82 : 0x7b838e);
      m.halo.material.opacity = isOpen ? 0.94 : 0.06;

      const row = document.querySelector(`[data-city="${m.c.name}"]`);
      if (row) {
        row.classList.toggle('open', isOpen);
        const sm = row.querySelector('.session-status-text');
        if (sm) sm.textContent = isOpen ? `Live · ${m.c.utcStr}` : 'Closed';
      }
      if (isOpen) activeNames.push(m.c.name);
    }
    const activeLabel = document.getElementById('activeSessionLabel');
    if (activeLabel) activeLabel.textContent = activeNames.length ? activeNames.join(' + ') : 'Off-Hours';
  }

  updateSessions();
  setInterval(updateSessions, 60000);

  // ============================================================================
  // Resize & Smooth Drag + Continuous Rotation
  // ============================================================================
  function resize() {
    const w = canvas.clientWidth;
    const h = canvas.clientHeight;
    if (!w || !h) return;
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
    renderer.setSize(w, h, false);
    renderer.render(scene, camera);
  }

  new ResizeObserver(resize).observe(canvas);
  resize();

  let dragging = false;
  let lastX = 0;
  let lastY = 0;
  let manualRotY = 0;
  let manualRotX = 0;
  let autoSpin = 0;
  let prevTs = 0;

  const reduced = window.matchMedia('(prefers-reduced-motion: reduce)');

  canvas.addEventListener('pointerdown', (e) => {
    dragging = true;
    lastX = e.clientX;
    lastY = e.clientY;
    canvas.setPointerCapture(e.pointerId);
  });

  canvas.addEventListener('pointermove', (e) => {
    if (!dragging) return;
    manualRotY += (e.clientX - lastX) * 0.006;
    manualRotX = Math.max(-0.45, Math.min(0.45, manualRotX + (e.clientY - lastY) * 0.004));
    lastX = e.clientX;
    lastY = e.clientY;
  });

  ['pointerup', 'pointercancel', 'lostpointercapture'].forEach((evt) => {
    canvas.addEventListener(evt, () => { dragging = false; });
  });

  stage.classList.add('ready');

  function animate(ts) {
    if (!document.hidden) {
      const dt = prevTs ? Math.min(ts - prevTs, 50) : 16;
      if (!dragging && !reduced.matches) {
        autoSpin += dt * 0.000042;
        earthShaderMat.uniforms.uCloudShift.value = (ts * 0.000004) % 1.0;
      }

      earthRoot.rotation.y = -1.78 + autoSpin + manualRotY;
      earthRoot.rotation.x = 0.22 + manualRotX;

      if (!reduced.matches) {
        orbitGroup.rotation.y = ts * 0.000035;
        const sec = ts * 0.001;
        for (const sp of orbitSparks) {
          const angle = sp.phase + sec * sp.speed;
          sp.sprite.position.set(sp.rx * Math.cos(angle), sp.ry * Math.sin(angle), 0);
        }
      }

      renderer.render(scene, camera);
    }
    prevTs = ts;
    requestAnimationFrame(animate);
  }

  requestAnimationFrame(animate);
})();
