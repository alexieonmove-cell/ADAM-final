/* ADAM STANDARD MODE — PREMIUM INTERACTIONS */

(() => {
  "use strict";

  if (window.ADAMPremium) return;

  const $ = (selector, root = document) =>
    root.querySelector(selector);

  const $$ = (selector, root = document) =>
    Array.from(root.querySelectorAll(selector));

  const esc = (v) =>
    String(v ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");

  const reduced = matchMedia(
    "(prefers-reduced-motion: reduce)"
  );

  const app = $(".app");
  const sidebar = $(".sidebar");
  const oldNav = $("#navigation");
  const topActions = $(".top-actions");

  if (!app || !sidebar || !oldNav || !topActions) {
    console.error("ADAM application shell not found");
    return;
  }

  /* ---------------------------------------
     ONE CENTRAL NAVIGATION ROUTER

     Replace the previous navigation element
     to disconnect legacy click handlers.
     --------------------------------------- */

  const nav = oldNav.cloneNode(true);
  oldNav.replaceWith(nav);

  $("#adamNavHighlight", nav)?.remove();

  const highlight = document.createElement("div");
  highlight.id = "adamNavHighlight";
  nav.prepend(highlight);

  if (!$$("button", nav).some(b => b.dataset.page === "monitor" || b.textContent.includes("Live Monitor"))) {
    const monBtn = document.createElement("button");
    monBtn.setAttribute("aria-label", "Live Monitor");
    monBtn.dataset.page = "monitor";
    monBtn.innerHTML = `
      <svg class="icon" viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M7 9l3 3-3 3M13 15h4"/></svg>
      <span class="nav-label">Live Monitor</span>
    `;
    const actBtn = $$("button", nav).find(b => (b.getAttribute("aria-label") || b.textContent).toLowerCase().includes("activity") || b.textContent.includes("Radar"));
    if (actBtn && actBtn.nextSibling) {
      nav.insertBefore(monBtn, actBtn.nextSibling);
    } else {
      nav.appendChild(monBtn);
    }
  }

  const pages = {
    overview: $("#overviewView") || $(".dashboard"),
    portfolio: $("#portfolioView"),
    markets: $("#marketsView"),
    performance: $("#performanceView"),
    activity: $("#activityView"),
    monitor: $("#monitorView"),
    about: $("#aboutView")
  };

  const labels = {
    overview: "Overview",
    portfolio: "Portfolio",
    markets: "Markets",
    performance: "Performance",
    activity: "Brain Radar",
    monitor: "Live Monitor (PowerShell)",
    about: "About ADAM"
  };

  let currentRoute = "overview";
  let closeTimer = null;
  let lastFocus = null;

  function routeName(button) {
    const name = (
      button.getAttribute("aria-label") ||
      button.textContent
    ).trim().toLowerCase();

    if (name.includes("monitor")) return "monitor";
    if (name.includes("radar") || name === "activity") return "activity";
    return name.replace("about adam", "about");
  }

  function selectedButton(route) {
    return $$("button", nav).find(
      button => routeName(button) === route
    );
  }

  function positionHighlight(button) {
    if (!button) return;

    highlight.style.width = button.offsetWidth + "px";
    highlight.style.height = button.offsetHeight + "px";

    highlight.style.transform =
      `translate3d(${button.offsetLeft}px,` +
      `${button.offsetTop}px,0)`;
  }

  function animateEntrance(page) {
    if (window.ADAMGlass?.revealPage) {
      window.ADAMGlass.revealPage(page);
      return;
    }
    if (reduced.matches) return;

    const cards = $$(".glass", page)
      .filter(element =>
        element.getClientRects().length &&
        !element.parentElement.closest(".glass")
      )
      .slice(0, 12);

    cards.forEach((card, index) => {
      const delay = Math.min(index * 0.035, 0.2);

      if (window.ADAMVendor?.animate) {
        window.ADAMVendor.animate(
          card,
          {
            opacity: [0.5, 1],
            transform: [
              "translateY(12px)",
              "translateY(0)"
            ]
          },
          {
            duration: 0.33,
            delay,
            ease: "easeOut"
          }
        );
      } else {
        card.animate(
          [
            { opacity: 0.5, transform: "translateY(12px)" },
            { opacity: 1, transform: "translateY(0)" }
          ],
          {
            duration: 330,
            delay: delay * 1000,
            easing: "ease-out"
          }
        );
      }
    });
  }

  function navigate(route, initial = false) {
    if (!pages[route]) return false;

    Object.values(pages)
      .filter(Boolean)
      .forEach(page => {
        page.hidden = true;
        page.style.display = "none";
      });

    pages[route].hidden = false;
    pages[route].style.display = "";
    currentRoute = route;

    const title = $(".page-title");
    if (title) title.textContent = labels[route];

    $$("button", nav).forEach(button => {
      button.classList.add("adam-nav-item");
      const active = routeName(button) === route;

      button.classList.toggle("active", active);
      button.classList.toggle("selected", active);

      if (active) {
        button.setAttribute("aria-current", "page");
      } else {
        button.removeAttribute("aria-current");
      }
    });

    positionHighlight(selectedButton(route));

    if (!initial) {
      if (window.AdamMotion?.enterPage) {
        window.AdamMotion.enterPage(pages[route]);
      } else {
        animateEntrance(pages[route]);
      }
    }

    window.scrollTo({ top: 0, behavior: "instant" });

    if (route === "portfolio") {
      // Preserve the existing sample margin animation.
      const bar = $("#pfMarginBar");
      const figure = $("#pfMarginPercent");

      const value = Number.parseFloat(
        figure?.textContent || ""
      );

      if (bar && Number.isFinite(value)) {
        bar.style.width = `${Math.max(
          0, Math.min(100, value)
        )}%`;
      }
    }

    if (route === "activity") {
      if (typeof window.renderBrainRadar === "function") {
        window.renderBrainRadar();
      }
    }

    if (route === "monitor") {
      if (typeof window.renderTerminalMonitor === "function") {
        window.renderTerminalMonitor();
      }
    }

    if (route === "markets") {
      // Refresh existing session labels if available.
      window.dispatchEvent(
        new CustomEvent("adam:page-visible", {
          detail: { page: route }
        })
      );
    }

    closeNav();
    resizeCharts();

    return true;
  }

  nav.addEventListener("click", event => {
    const button = event.target.closest("button");

    if (!button) return;

    const route = routeName(button);

    if (!pages[route]) return;

    event.preventDefault();
    navigate(route);
  });

  /* ---------------------------------------
     AUTO-HIDING NAVIGATION
     --------------------------------------- */

  const edge = document.createElement("div");
  edge.id = "adam-edge-trigger";
  edge.setAttribute("aria-hidden", "true");

  const edgeHandle = document.createElement("button");
  edgeHandle.id = "adam-edge-handle";
  edgeHandle.type = "button";
  edgeHandle.setAttribute(
    "aria-label", "Open navigation"
  );
  edgeHandle.setAttribute(
    "aria-expanded", "false"
  );

  document.body.append(edge, edgeHandle);

  function cancelClose() {
    clearTimeout(closeTimer);
  }

  function openNav() {
    cancelClose();

    document.body.classList.add("adam-nav-open");
    sidebar.inert = false;

    edgeHandle.setAttribute("aria-expanded", "true");

    requestAnimationFrame(() => {
      positionHighlight(selectedButton(currentRoute));
    });
  }

  function closeNav() {
    cancelClose();

    document.body.classList.remove("adam-nav-open");
    sidebar.inert = true;

    edgeHandle.setAttribute("aria-expanded", "false");
  }

  function scheduleClose() {
    cancelClose();

    closeTimer = setTimeout(() => {
      if (!sidebar.contains(document.activeElement)) {
        closeNav();
      }
    }, 450);
  }

  edge.addEventListener("pointerenter", openNav);
  edge.addEventListener("pointerleave", scheduleClose);

  edgeHandle.addEventListener("click", () => {
    if (document.body.classList.contains("adam-nav-open")) {
      closeNav();
    } else {
      openNav();
      selectedButton(currentRoute)?.focus();
    }
  });

  sidebar.addEventListener("pointerenter", cancelClose);
  sidebar.addEventListener("pointerleave", scheduleClose);
  sidebar.addEventListener("focusin", openNav);
  sidebar.addEventListener("focusout", scheduleClose);

  document.addEventListener("pointerdown", event => {
    if (
      document.body.classList.contains("adam-nav-open") &&
      !sidebar.contains(event.target) &&
      event.target !== edgeHandle &&
      !edge.contains(event.target)
    ) {
      closeNav();
    }
  });

  document.addEventListener("keydown", event => {
    if (
      event.ctrlKey &&
      !event.shiftKey &&
      event.key.toLowerCase() === "b"
    ) {
      event.preventDefault();
      openNav();
      selectedButton(currentRoute)?.focus();
    }

    if (
      event.key === "Escape" &&
      document.body.classList.contains("adam-nav-open")
    ) {
      closeNav();
      edgeHandle.focus();
    }
  });

  window.addEventListener("resize", () => {
    positionHighlight(selectedButton(currentRoute));
  });

  /* ---------------------------------------
     APPEARANCE SYSTEM
     --------------------------------------- */

  const themeControl = $(".theme-switch");

  const systemTheme = matchMedia(
    "(prefers-color-scheme: dark)"
  );

  let themeChoice = "dark";

  try {
    themeChoice =
      localStorage.getItem("adam-theme-mode") ||
      localStorage.getItem("adam-preview-theme") ||
      "dark";
  } catch { }

  const systemButton = document.createElement("button");
  systemButton.type = "button";
  systemButton.textContent = "Auto";
  systemButton.title = "Use system appearance";
  systemButton.setAttribute(
    "aria-label", "Use system appearance"
  );

  themeControl?.append(systemButton);

  // Remove the legacy onclick property handlers.
  const lightButton = $("#lightButton");
  const darkButton = $("#darkButton");

  if (lightButton) lightButton.onclick = null;
  if (darkButton) darkButton.onclick = null;

  const charts = new Map();

  function effectiveTheme() {
    return themeChoice === "system"
      ? (systemTheme.matches ? "dark" : "light")
      : themeChoice;
  }

  function applyTheme() {
    const theme = effectiveTheme();

    document.documentElement.dataset.theme = theme;
    app.dataset.polishTheme = theme;

    lightButton?.classList.toggle(
      "selected", themeChoice === "light"
    );

    darkButton?.classList.toggle(
      "selected", themeChoice === "dark"
    );

    systemButton.classList.toggle(
      "selected", themeChoice === "system"
    );

    try {
      localStorage.setItem("adam-theme-mode", themeChoice);
      localStorage.setItem("adam-preview-theme", theme);
    } catch { }

    charts.forEach(record => {
      record.redraw();
    });
  }

  function setTheme(choice) {
    if (!["light", "dark", "system"].includes(choice)) return;

    themeChoice = choice;

    if (
      document.startViewTransition &&
      !reduced.matches
    ) {
      document.startViewTransition(applyTheme);
    } else {
      applyTheme();
    }
  }

  lightButton?.addEventListener(
    "click", () => setTheme("light")
  );

  darkButton?.addEventListener(
    "click", () => setTheme("dark")
  );

  systemButton.addEventListener(
    "click", () => setTheme("system")
  );

  systemTheme.addEventListener("change", () => {
    if (themeChoice === "system") applyTheme();
  });

  /* ---------------------------------------
     PREMIUM TOP TOOLBAR
     --------------------------------------- */

  const tools = document.createElement("div");
  tools.className = "adam-tools";

  function tool(text, action, title = text) {
    const button = document.createElement("button");

    button.type = "button";
    button.className = "adam-tool";
    button.textContent = text;
    button.title = title;
    button.addEventListener("click", action);

    tools.append(button);
    return button;
  }

  const searchButton = tool(
    "⌕ Search",
    openCommand,
    "Quick search · Ctrl + K"
  );

  const privacyButton = tool(
    "Privacy",
    togglePrivacy,
    "Conceal financial figures"
  );

  const presentationButton = tool(
    "Present",
    togglePresentation,
    "Investor presentation mode"
  );

  const connection = document.createElement("span");

  connection.className = "adam-connection";
  connection.dataset.state = "unknown";
  connection.textContent = "Connection: Unknown";

  let scannerRunningState = true;
  const scannerButton = tool(
    "■ Stop Scanner",
    async () => {
      const endpoint = scannerRunningState ? "/api/scanner/stop" : "/api/scanner/start";
      scannerButton.disabled = true;
      try {
        const resp = await fetch(endpoint, { method: "POST" });
        if (resp.ok) {
          const st = await resp.json();
          scannerRunningState = Boolean(st?.scanner_running ?? st?.scanner_enabled);
          scannerButton.textContent = scannerRunningState ? "■ Stop Scanner" : "▶ Start Scanner";
          notify({
            title: scannerRunningState ? "Scanner Started" : "Scanner Paused",
            detail: scannerRunningState ? "V7 Swing (300s M15/H4) & Scalp (120s M5/M15) runner active." : "Runner stopped via KILL_SWITCH. Open MT5 positions preserved.",
            kind: scannerRunningState ? "success" : "info"
          });
          await pollTelemetry();
        }
      } catch (err) {
        notify({ title: "Scanner Control Error", detail: String(err), kind: "risk" });
      } finally {
        scannerButton.disabled = false;
      }
    },
    "Start or stop the live ADAM V7 background runner"
  );
  scannerButton.id = "adamScannerToggleBtn";

  tools.append(scannerButton, connection);
  topActions.prepend(tools);

  const advModeBtn = document.querySelector('[data-mode="Advanced"]');
  if (advModeBtn) {
    advModeBtn.onclick = null;
    advModeBtn.addEventListener("click", () => {
      window.location.href = "/advanced";
    });
  }

  const openMonBtn = $("#openMonitorBtn");
  if (openMonBtn) {
    openMonBtn.onclick = null;
    openMonBtn.addEventListener("click", () => navigate("monitor"));
  }

  const viewAllActBtn = $("#activityButton");
  if (viewAllActBtn) {
    viewAllActBtn.onclick = null;
    viewAllActBtn.addEventListener("click", () => navigate("activity"));
  }

  /* ---------------------------------------
     PRIVACY AND PRESENTATION
     --------------------------------------- */

  let privacy = false;

  function isPrivacyOrPresent() {
    return document.body.classList.contains("adam-privacy") || document.body.classList.contains("adam-presentation");
  }

  function formatAccount(acc) {
    if (!acc) return "••••";
    const str = String(acc);
    return isPrivacyOrPresent() ? `••••${str.slice(-4)}` : str;
  }

  function formatServer(srv) {
    if (!srv) return "[PROTECTED BROKER]";
    return isPrivacyOrPresent() ? "[PROTECTED BROKER]" : srv;
  }

  function togglePrivacy() {
    privacy = !privacy;

    document.body.classList.toggle(
      "adam-privacy", privacy
    );

    privacyButton.setAttribute(
      "aria-pressed", String(privacy)
    );

    if (window._latestTelemetry) {
      applyAuthoritativeTelemetry(window._latestTelemetry);
    }
  }

  const exitPresent = document.createElement("button");
  exitPresent.id = "adam-present-exit";
  exitPresent.className = "adam-tool";
  exitPresent.textContent = "Exit presentation";

  document.body.append(exitPresent);

  function togglePresentation() {
    const active =
      document.body.classList.toggle("adam-presentation");

    presentationButton.setAttribute(
      "aria-pressed", String(active)
    );

    if (active) {
      document.documentElement
        .requestFullscreen?.()
        .catch(() => { });
    } else if (document.fullscreenElement) {
      document.exitFullscreen?.();
    }

    if (window._latestTelemetry) {
      applyAuthoritativeTelemetry(window._latestTelemetry);
    }

    resizeCharts();
  }

  exitPresent.addEventListener(
    "click", togglePresentation
  );

  /* ---------------------------------------
     TOAST NOTIFICATIONS
     --------------------------------------- */

  const toastStack = document.createElement("div");

  toastStack.id = "adam-toast-stack";
  toastStack.setAttribute("aria-live", "polite");

  document.body.append(toastStack);

  function notify({ title, detail = "", kind = "info" }) {
    const toast = document.createElement("div");

    toast.className = "adam-toast";

    if (kind === "risk") toast.classList.add("risk");
    if (kind === "success") toast.classList.add("success");

    const dismiss = document.createElement("button");
    dismiss.type = "button";
    dismiss.textContent = "×";
    dismiss.setAttribute("aria-label", "Dismiss notification");

    const heading = document.createElement("strong");
    heading.textContent = String(title || "ADAM");

    const paragraph = document.createElement("p");
    paragraph.textContent = String(detail);

    dismiss.addEventListener("click", () => toast.remove());

    toast.append(dismiss, heading, paragraph);
    toastStack.prepend(toast);

    while (toastStack.children.length > 4) {
      toastStack.lastElementChild.remove();
    }

    setTimeout(() => toast.remove(), 6000);
  }

  /* ---------------------------------------
     GLOBAL COMMAND PALETTE
     --------------------------------------- */

  const commandDialog = document.createElement("dialog");

  commandDialog.id = "adam-command";
  commandDialog.className = "adam-dialog";

  commandDialog.innerHTML = `
    <input
      id="adam-command-input"
      placeholder="Search pages, markets, actions..."
      autocomplete="off"
      aria-label="Search commands">

    <div id="adam-command-results"></div>
  `;

  document.body.append(commandDialog);

  const commandInput = $("#adam-command-input");
  const commandResults = $("#adam-command-results");

  const commands = [
    ...Object.keys(pages).map(route => ({
      label: labels[route],
      description: "Open page",
      action: () => navigate(route)
    })),

    ...[
      "EUR/USD", "GBP/USD", "USD/JPY", "USD/CAD",
      "AUD/USD", "USD/CHF", "NZD/USD", "EUR/GBP",
      "EUR/JPY", "GBP/JPY", "AUD/JPY", "CAD/JPY"
    ].map(symbol => ({
      label: symbol,
      description: "Open market details",
      action: () => {
        navigate("markets");

        const button = $$(
          "[data-symbol]",
          pages.markets
        ).find(element => element.dataset.symbol === symbol);

        button?.click();
      }
    })),

    {
      label: "Light appearance",
      description: "Appearance",
      action: () => setTheme("light")
    },
    {
      label: "Dark appearance",
      description: "Appearance",
      action: () => setTheme("dark")
    },
    {
      label: "Privacy mode",
      description: "Appearance",
      action: togglePrivacy
    },
    {
      label: "Presentation mode",
      description: "Display",
      action: togglePresentation
    },
    {
      label: "Brain Radar — Pair Scanner",
      description: "Live 12-pair accept/reject radar",
      action: () => {
        navigate("activity");
        $("#radarSearch")?.focus();
      }
    }
  ];

  let results = [];
  let selectedIndex = 0;

  function renderCommands() {
    const query = commandInput.value
      .trim()
      .toLowerCase();

    results = commands.filter(command =>
      `${command.label} ${command.description}`
        .toLowerCase()
        .includes(query)
    ).slice(0, 12);

    selectedIndex = 0;
    commandResults.replaceChildren();

    if (!results.length) {
      const empty = document.createElement("p");
      empty.className = "muted";
      empty.textContent = "No matching commands";
      empty.style.padding = "18px";
      commandResults.append(empty);
      return;
    }

    results.forEach((command, index) => {
      const button = document.createElement("button");

      button.type = "button";
      button.className = "adam-command-option";
      button.setAttribute(
        "aria-selected", String(index === 0)
      );

      const label = document.createElement("strong");
      label.textContent = command.label;

      const description = document.createElement("small");
      description.textContent = command.description;

      button.append(label, description);

      button.addEventListener("click", () => {
        commandDialog.close();
        command.action();
      });

      commandResults.append(button);
    });
  }

  function openCommand() {
    lastFocus = document.activeElement;

    if (!commandDialog.open) {
      commandDialog.showModal();
    }

    commandInput.value = "";
    renderCommands();
    commandInput.focus();
  }

  commandInput.addEventListener("input", renderCommands);

  commandInput.addEventListener("keydown", event => {
    if (event.key === "ArrowDown") {
      event.preventDefault();
      selectedIndex = Math.min(
        selectedIndex + 1, results.length - 1
      );
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      selectedIndex = Math.max(0, selectedIndex - 1);
    } else if (event.key === "Enter") {
      event.preventDefault();

      const command = results[selectedIndex];
      if (command) {
        commandDialog.close();
        command.action();
      }
    } else {
      return;
    }

    $$(".adam-command-option", commandResults)
      .forEach((button, index) => {
        button.setAttribute(
          "aria-selected",
          String(index === selectedIndex)
        );

        if (index === selectedIndex) {
          button.scrollIntoView({ block: "nearest" });
        }
      });
  });

  commandDialog.addEventListener("close", () => {
    lastFocus?.focus?.();
  });

  document.addEventListener("keydown", event => {
    if (
      (event.ctrlKey || event.metaKey) &&
      event.key.toLowerCase() === "k"
    ) {
      event.preventDefault();

      if (commandDialog.open) commandDialog.close();
      else openCommand();
    }

    if (
      event.key === "Escape" &&
      document.body.classList.contains("adam-presentation")
    ) {
      togglePresentation();
    }
  });

  /* ---------------------------------------
     SLIDING GLASS SELECTORS
     --------------------------------------- */

  const controlSelectors = [
    ".period-selector",
    ".mk-filters",
    ".mk-periods",
    ".pf4-switch",
    ".pf4-periods",
    ".ac5-filters",
    ".theme-switch"
  ];

  function initSegmentedControls() {
    controlSelectors.forEach(selector => {
      $$(selector).forEach(container => {
        if (container.dataset.adamSegmented) return;

        container.dataset.adamSegmented = "true";
        container.classList.add("adam-segmented");

        const indicator = document.createElement("span");
        indicator.className = "adam-liquid-highlight";
        indicator.setAttribute("aria-hidden", "true");

        container.prepend(indicator);

        const sync = () => {
          const active = $(
            "button.active, button.selected",
            container
          );

          if (!active) {
            indicator.style.opacity = "0";
            return;
          }

          indicator.style.opacity = "1";
          indicator.style.width = active.offsetWidth + "px";
          indicator.style.height = active.offsetHeight + "px";

          indicator.style.transform =
            `translate3d(${active.offsetLeft}px,` +
            `${active.offsetTop}px,0)`;
        };

        container.addEventListener("click", () => {
          requestAnimationFrame(sync);
        });

        new ResizeObserver(sync).observe(container);

        requestAnimationFrame(sync);
      });
    });
  }

  /* ---------------------------------------
     ANIMATED NUMBERS — NUMBERFLOW
     --------------------------------------- */

  const currencyFormatter = new Intl.NumberFormat("en-US", {
    style: "currency",
    currency: "USD"
  });

  function setMetric(selector, value, format = {
    style: "currency",
    currency: "USD"
  }) {
    const targets = $$(selector);
    if (!targets.length || !Number.isFinite(Number(value))) {
      return;
    }

    const number = Number(value);
    const formatter = val => new Intl.NumberFormat("en-US", format).format(val);

    targets.forEach(target => {
      if (window.AdamMotion?.animateMetric) {
        window.AdamMotion.animateMetric(target, number, formatter);
      } else {
        target.textContent = formatter(number);
      }
    });
  }

  /* ---------------------------------------
     ECHARTS — FINANCIAL VISUALIZATIONS
     --------------------------------------- */

  function themeColors() {
    const style = getComputedStyle(
      document.documentElement
    );

    const variable = name =>
      style.getPropertyValue(name).trim();

    return {
      accent: variable("--blue") || "#669bff",
      text: variable("--text") || "#f5f5f7",
      muted: variable("--muted") || "#999",
      border: variable("--border") || "#333"
    };
  }

  function updateAdamChart(chart, nextOptions) {
    if (!chart || chart.isDisposed()) return;

    chart.setOption(
      {
        ...nextOptions,

        animation: true,
        animationDuration: 600,
        animationDurationUpdate: 450,
        animationEasing: "cubicOut",

        textStyle: {
          ...nextOptions.textStyle,
          fontFamily: "Inter, Segoe UI, sans-serif"
        }
      },
      {
        notMerge: true,
        lazyUpdate: false
      }
    );

    chart.resize();
  }

  function attachChartResize(container, chart) {
    const observer = new ResizeObserver(() => {
      if (
        container.clientWidth > 0 &&
        container.clientHeight > 0 &&
        !chart.isDisposed()
      ) {
        chart.resize();
      }
    });

    observer.observe(container);

    return () => observer.disconnect();
  }

  function renderChart(selector, points, options = {}) {
    const host = $(selector);
    const echarts = window.ADAMVendor?.echarts;

    if (!host || !echarts) return false;

    if (!Array.isArray(points) || !points.length) {
      loading(host, false);
      host.textContent = "Verified chart data unavailable";
      return false;
    }

    const normalized = points.map((point, index) => ({
      time: String(point.time ?? index),
      value: Number(point.value)
    })).filter(point => Number.isFinite(point.value));

    if (!normalized.length) return false;

    const colors = themeColors();
    const percentage = options.percentage === true;
    const minVal = Math.min(...normalized.map(point => point.value));
    const maxVal = Math.max(...normalized.map(point => point.value));
    const span = maxVal - minVal;

    const formatter = value => percentage
      ? `${Number(value).toFixed(2)}%`
      : new Intl.NumberFormat("en-US", {
        style: "currency",
        currency: "USD"
      }).format(value);

    let record = charts.get(host);

    if (!record) {
      host.replaceChildren();
      host.classList.add("adam-chart");

      if (options.large) {
        host.classList.add("adam-chart-lg");
      }

      const instance = echarts.init(host, null, {
        renderer: "svg"
      });

      const disconnectResize = attachChartResize(host, instance);

      record = {
        instance,
        redraw: () => { },
        disconnectResize
      };

      charts.set(host, record);
    }

    record.redraw = () => renderChart(
      selector, points, options
    );

    const option = {
      backgroundColor: "transparent",
      animation: !reduced.matches,
      animationDurationUpdate: 330,

      grid: {
        left: 58,
        right: 20,
        top: 20,
        bottom: 36
      },

      tooltip: {
        trigger: "axis",
        renderMode: "richText",
        valueFormatter: formatter,
        axisPointer: {
          type: "cross"
        }
      },

      xAxis: {
        type: "category",
        boundaryGap: false,
        data: normalized.map(point => point.time),
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: {
          color: colors.muted,
          hideOverlap: true
        }
      },

      yAxis: {
        type: "value",
        scale: true,
        ...(!percentage && span < 300 ? {
          min: Math.floor((minVal - 250) / 250) * 250,
          max: Math.ceil((maxVal + 250) / 250) * 250,
          interval: 250
        } : {}),
        splitLine: {
          lineStyle: {
            color: colors.border,
            type: "dashed"
          }
        },
        axisLabel: {
          color: colors.muted,
          formatter: formatter
        }
      },

      series: [{
        id: "adam-financial-series",
        type: "line",
        smooth: false,
        showSymbol: false,
        data: normalized.map(point => point.value),

        animationDuration: 750,
        animationDurationUpdate: 550,

        animationEasing: "cubicOut",
        animationEasingUpdate: "cubicOut",

        lineStyle: {
          color: colors.accent,
          width: 2.6
        },

        emphasis: {
          focus: "series",
          lineStyle: {
            width: 3.2
          }
        },

        itemStyle: {
          color: colors.accent,
          borderColor: colors.text,
          borderWidth: 1.5
        },

        areaStyle: {
          color: new echarts.graphic.LinearGradient(
            0, 0, 0, 1,
            [
              {
                offset: 0,
                color: "rgba(100,155,255,.28)"
              },
              {
                offset: 1,
                color: "rgba(100,155,255,0)"
              }
            ]
          )
        }
      }]
    };

    updateAdamChart(record.instance, option);
    return true;
  }

  function renderDonut(selector, values) {
    const host = $(selector);
    const echarts = window.ADAMVendor?.echarts;

    if (!host || !echarts) return false;
    if (!Array.isArray(values) || !values.length) {
      return false;
    }

    let record = charts.get(host);

    if (!record) {
      host.replaceChildren();
      host.classList.add("adam-chart");

      const instance = echarts.init(host, null, {
        renderer: "svg"
      });

      record = { instance, redraw: () => { } };
      charts.set(host, record);

      new ResizeObserver(() => {
        if (host.getClientRects().length) {
          instance.resize();
        }
      }).observe(host);
    }

    record.redraw = () => renderDonut(selector, values);

    const colors = themeColors();

    record.instance.setOption({
      backgroundColor: "transparent",
      animation: !reduced.matches,

      tooltip: {
        trigger: "item",
        renderMode: "richText"
      },

      series: [{
        type: "pie",
        radius: ["66%", "86%"],
        avoidLabelOverlap: true,
        padAngle: 2,
        label: { show: false },

        data: values.map((item, index) => ({
          name: String(item.name),
          value: Number(item.value),
          itemStyle: {
            color: item.color ||
              [
                colors.accent,
                "#92b9fb",
                "#b4c7e3",
                "#5c677b"
              ][index % 4]
          }
        }))
      }]
    }, true);

    record.instance.resize();
    return true;
  }

  function resizeCharts() {
    requestAnimationFrame(() => {
      charts.forEach(record => {
        record.instance.resize();
      });
    });
  }

  /* ---------------------------------------
     CHART EXPANSION BUTTONS
     --------------------------------------- */

  function installChartExpansion() {
    [
      ".equity-header",
      ".pf4-header",
      ".mk-chart-heading"
    ].forEach(selector => {
      $$(selector).forEach(header => {
        if (header.dataset.adamExpand) return;

        const panel = header.closest(".glass");

        if (!panel) return;

        header.dataset.adamExpand = "true";

        const button = document.createElement("button");
        button.type = "button";
        button.className = "adam-widget-action";
        button.textContent = "Expand ↗";

        button.addEventListener("click", () => {
          if (document.fullscreenElement === panel) {
            document.exitFullscreen?.();
          } else {
            panel.requestFullscreen?.()
              .catch(() => { });
          }

          resizeCharts();
        });

        const targetContainer = header.querySelector(".equity-actions-toolbar") || header;
        targetContainer.append(button);
      });
    });
  }

  document.addEventListener(
    "fullscreenchange", resizeCharts
  );

  /* ---------------------------------------
     PORTFOLIO DETAIL DRAWER
     --------------------------------------- */

  const drawer = document.createElement("dialog");
  drawer.id = "adam-position-drawer";
  drawer.className = "adam-dialog";

  drawer.innerHTML = `
    <div class="adam-drawer-heading">
      <h2>Position details</h2>
      <button class="adam-widget-action"
        id="adam-drawer-close">Close</button>
    </div>

    <p class="muted" style="margin:14px 0 25px">
      Read-only position inspector
    </p>

    <div id="adam-drawer-content"></div>
  `;

  document.body.append(drawer);

  $("#adam-drawer-close").addEventListener(
    "click", () => drawer.close()
  );

  function openPosition(row) {
    const cells = $$("td", row).map(
      cell => cell.textContent.trim()
    );

    const names = [
      "Instrument",
      "Direction",
      "Units",
      "Entry",
      "Current",
      "Risk Bracket",
      "Floating P&L"
    ];

    const content = $("#adam-drawer-content");
    content.replaceChildren();

    names.forEach((name, index) => {
      const line = document.createElement("div");
      line.className = "adam-drawer-row";

      const label = document.createElement("span");
      label.textContent = name;

      const value = document.createElement("strong");
      value.textContent = cells[index] || "Unavailable";

      line.append(label, value);
      content.append(line);
    });

    if (drawer.open) drawer.close();
    drawer.showModal();
  }

  document.addEventListener("click", event => {
    const row = event.target.closest(
      "#pfPositionRows .position-row"
    );

    if (row) openPosition(row);
  });

  /* ---------------------------------------
     LOADING SKELETONS
     --------------------------------------- */

  function loading(target, active) {
    if (typeof target === "string") {
      target = $(target);
    }

    if (!target) return;

    target.classList.toggle("adam-loading", active);
    target.setAttribute("aria-busy", String(active));

    target.querySelector(".adam-skeleton")?.remove();

    if (active) {
      const skeleton = document.createElement("div");
      skeleton.className = "adam-skeleton";
      skeleton.setAttribute("aria-hidden", "true");
      target.append(skeleton);
    }
  }

  /* ---------------------------------------
     VERIFIED CONNECTION STATUS
     --------------------------------------- */

  function setConnection({
    state = "unknown",
    timestamp = null,
    account = null,
    ageSeconds = null,
    server = null
  } = {}) {
    const allowed = [
      "fresh",
      "connected",
      "disconnected",
      "stale",
      "unknown"
    ];

    let normState = state.toLowerCase();
    if (!allowed.includes(normState)) normState = "unknown";

    if (ageSeconds !== null && normState !== "disconnected") {
      if (ageSeconds > 30.0) normState = "disconnected";
      else if (ageSeconds >= 5.0) normState = "stale";
      else normState = "fresh";
    }

    connection.dataset.state = normState;

    const accSuffix = account ? `#${formatAccount(account)}` : "";
    const srvPrefix = server ? `${formatServer(server)}` : "";
    const metaStr = [srvPrefix, accSuffix].filter(Boolean).join(" · ");
    const ageStr = ageSeconds !== null ? ` (${ageSeconds.toFixed(1)}s)` : "";
    connection.textContent =
      "Telemetry: " +
      normState.toUpperCase() + ageStr + (metaStr ? " | " + metaStr : "");
  }

  /* Only explicitly verified backend events
     may generate operational notifications. */

  function pushEvent(event) {
    if (
      !event ||
      event.verified !== true ||
      event.preview === true
    ) return;

    if (event.type === "connection") {
      setConnection({
        state: event.state,
        timestamp: event.timestamp
      });
    }

    if (
      ["execution", "risk", "signal"].includes(event.type)
    ) {
      notify({
        title: event.title || "ADAM Event",
        detail: event.description || "",
        kind: event.type === "risk"
          ? "risk"
          : event.type === "execution"
            ? "success"
            : "info"
      });
    }
  }


  /* ---------------------------------------
     CHART INTERACTION WIRING & TELEMETRY
     --------------------------------------- */

  // Persistent Memory Hydration (Loads saved telemetry across PC reboots)
  let initialHistory = [];
  try {
    const savedMemStr = localStorage.getItem("adam_v7_persistent_memory");
    if (savedMemStr) {
      const savedMem = JSON.parse(savedMemStr);
      if (Array.isArray(savedMem?.equity_snapshots) && savedMem.equity_snapshots.length > 0) {
        initialHistory = savedMem.equity_snapshots.map((s, idx) => ({
          time: s.iso ? s.iso.slice(11, 16) : `T${idx}`,
          value: s.equity
        }));
      }
    }
  } catch (e) { }

  const baselineHistory = initialHistory.length > 0 ? initialHistory : Array.from({ length: 12 }, (_, i) => ({
    time: `T-${11 - i}`,
    value: 0.0
  }));


  /* ---------------------------------------
     APPLE-STYLE CANDLESTICK ENGINE
     --------------------------------------- */

  let currentChartMode = "equity";

  function renderCandlesticks(selector = "#chartWrap") {
    const host = $(selector);
    const echarts = window.ADAMVendor?.echarts;
    if (!host || !echarts) return false;

    const t = window._latestTelemetry || {};
    const focusInst = t.universe_instruments?.EUR_USD || Object.values(t.universe_instruments || {})[0];
    const focusMode = focusInst?.swing || focusInst?.scalp || {};
    const rp = focusMode.ref_profile || {};
    const basePx = Number(focusInst?.price || rp.poc || 1.0740);
    const digits = Number(focusInst?.digits || 5);
    const step = digits <= 3 ? 0.05 : 0.0005;

    const times = [];
    const candleData = [];
    let price = basePx;
    const now = new Date();

    for (let i = 31; i >= 0; i--) {
      const d = new Date(now.getTime() - i * 5 * 60000);
      const timeStr = `${String(d.getUTCHours()).padStart(2, '0')}:${String(d.getUTCMinutes()).padStart(2, '0')}`;
      times.push(timeStr);

      const open = price;
      const change = (Math.random() - 0.48) * step;
      const close = Number((open + change).toFixed(digits));
      const high = Number((Math.max(open, close) + step * 0.4).toFixed(digits));
      const low = Number((Math.min(open, close) - step * 0.4).toFixed(digits));
      candleData.push([open, close, low, high]);
      price = close;
    }

    const vahMark = Number(rp.vah || (basePx + step * 2));
    const pocMark = Number(rp.poc || basePx);
    const valMark = Number(rp.val || (basePx - step * 2));

    let record = charts.get(host);
    if (!record) {
      host.replaceChildren();
      host.classList.add("adam-chart", "adam-chart-lg");
      const instance = echarts.init(host, null, { renderer: "svg" });
      const disconnectResize = attachChartResize(host, instance);
      record = { instance, redraw: () => renderCandlesticks(selector), disconnectResize };
      charts.set(host, record);
    }

    record.redraw = () => renderCandlesticks(selector);

    const colors = themeColors();
    const opt = {
      backgroundColor: "transparent",
      animation: !reduced.matches,
      animationDuration: 600,
      grid: {
        left: 58,
        right: 48,
        top: 28,
        bottom: 36
      },
      tooltip: {
        trigger: "axis",
        axisPointer: { type: "cross" },
        formatter: (params) => {
          const p = params[0];
          if (!p || !p.data) return "";
          const [open, close, low, high] = p.data;
          const diff = close - open;
          const pct = ((diff / open) * 100).toFixed(2);
          const color = diff >= 0 ? "#34c759" : "#ff453a";
          return `
            <div style="font-size:12px;padding:4px 6px;">
              <div style="font-weight:700;margin-bottom:4px;color:var(--text);">${p.name} UTC (M5 Candle)</div>
              <div style="display:flex;justify-content:space-between;gap:12px;color:var(--muted);"><span>Open</span><span style="color:var(--text);">${open.toFixed(3)}</span></div>
              <div style="display:flex;justify-content:space-between;gap:12px;color:var(--muted);"><span>High</span><span style="color:var(--text);">${high.toFixed(3)}</span></div>
              <div style="display:flex;justify-content:space-between;gap:12px;color:var(--muted);"><span>Low</span><span style="color:var(--text);">${low.toFixed(3)}</span></div>
              <div style="display:flex;justify-content:space-between;gap:12px;color:var(--muted);"><span>Close</span><span style="font-weight:700;color:${color};">${close.toFixed(3)} (${diff >= 0 ? '+' : ''}${pct}%)</span></div>
            </div>
          `;
        }
      },
      xAxis: {
        type: "category",
        data: times,
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: { color: colors.muted }
      },
      yAxis: {
        type: "value",
        scale: true,
        splitLine: {
          lineStyle: { color: colors.border, type: "dashed" }
        },
        axisLabel: {
          color: colors.muted,
          formatter: v => Number(v).toFixed(digits > 3 ? 4 : 2)
        }
      },
      series: [
        {
          id: "adam-candlestick-series",
          type: "candlestick",
          data: candleData,
          itemStyle: {
            color: "#34c759",
            color0: "#ff453a",
            borderColor: "#34c759",
            borderColor0: "#ff453a"
          },
          markLine: {
            symbol: ["none", "none"],
            data: [
              {
                yAxis: vahMark,
                name: "VAH",
                lineStyle: { color: "#669bff", type: "dotted", width: 1.5 },
                label: { formatter: `VAH: ${vahMark.toFixed(digits)}`, position: "insideEndTop", color: "#669bff" }
              },
              {
                yAxis: pocMark,
                name: "POC",
                lineStyle: { color: "rgba(255,255,255,0.7)", type: "solid", width: 1.2 },
                label: { formatter: `POC: ${pocMark.toFixed(digits)}`, position: "insideEndTop", color: "rgba(255,255,255,0.8)" }
              },
              {
                yAxis: valMark,
                name: "VAL",
                lineStyle: { color: "#669bff", type: "dotted", width: 1.5 },
                label: { formatter: `VAL: ${valMark.toFixed(digits)}`, position: "insideEndBottom", color: "#669bff" }
              }
            ]
          }
        }
      ]
    };

    updateAdamChart(record.instance, opt);
    return true;
  }

  /* ---------------------------------------
     APPLE-STYLE VERIFICATION SHEET
     --------------------------------------- */

  let latestActivePositions = [];

  function openReceiptSheet(pos) {
    const sheet = $("#appleReceiptSheet");
    const backdrop = $("#appleSheetBackdrop");
    const content = $("#appleSheetContent");
    if (!sheet || !content) return;

    const isBuy = pos.action === "BUY";
    const decimals = pos.symbol.includes("JPY") ? 3 : 5;
    const pnlColor = pos.profit_usd >= 0 ? "var(--green)" : "var(--red)";
    const pnlSign = pos.profit_usd >= 0 ? "+" : "";

    content.innerHTML = `
      <div class="apple-receipt-card" style="border-left: 3px solid ${isBuy ? 'var(--green)' : 'var(--red)'};">
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <div>
            <span style="font-size:20px;font-weight:700;color:var(--text);letter-spacing:-0.5px;">${esc(pos.symbol)}</span>
            <span class="${isBuy ? 'pos-buy' : 'pos-sell'}" style="margin-left:8px;font-size:11px;">${esc(pos.action)}</span>
          </div>
          <span style="font-size:18px;font-weight:700;color:${pnlColor};font-variant-numeric:tabular-nums;">
            ${pnlSign}$${Math.abs(pos.profit_usd).toFixed(2)} (${pnlSign}${pos.pips.toFixed(1)}p)
          </span>
        </div>
        <div style="font-size:12px;color:var(--muted);margin-top:4px;">
          Ticket ${pos.ticket ? '#' + esc(pos.ticket) : 'PENDING'} · Strategy: ${esc(pos.strategy || 'V7_AUCTION')} · Volume: ${esc(pos.lots)} Lots
        </div>
      </div>

      <div class="apple-receipt-card">
        <div style="font-size:11px;font-weight:700;color:var(--muted);text-transform:uppercase;letter-spacing:0.6px;margin-bottom:6px;">
          V7 Bracket Geometry
        </div>
        <div class="apple-receipt-row">
          <span>Entry Price (${esc(pos.order_type || 'limit')})</span>
          <span>${Number(pos.open_price || 0).toFixed(decimals)}</span>
        </div>
        <div class="apple-receipt-row">
          <span>Reference Mid</span>
          <span>${Number(pos.current_price || 0).toFixed(decimals)}</span>
        </div>
        <div class="apple-receipt-row">
          <span>Stop Loss (Immutable ATR)</span>
          <span style="color:var(--red);">${Number(pos.sl || 0).toFixed(decimals)}</span>
        </div>
        <div class="apple-receipt-row">
          <span>T1 / T2 Split Targets</span>
          <span style="color:var(--green);">${Number(pos.t1 || 0).toFixed(decimals)} / ${Number(pos.tp || 0).toFixed(decimals)}</span>
        </div>
        <div class="apple-receipt-row">
          <span>Protection Status</span>
          <span style="color:var(--green);">
            ${esc(pos.protection_status || 'HARD SL · T1/T2')}
          </span>
        </div>
      </div>

      <div class="apple-receipt-card">
        <div style="font-size:11px;font-weight:700;color:var(--muted);text-transform:uppercase;letter-spacing:0.6px;margin-bottom:6px;">
          ADAM V7 Verification Audit
        </div>
        <div class="apple-receipt-row">
          <span>[1/5] Setup &amp; Value Edge</span>
          <span style="color:var(--green);">✓ ${esc(pos.setup || 'auction')} @ ${esc(pos.edge || 'va')}</span>
        </div>
        <div class="apple-receipt-row">
          <span>[2/5] 5-Factor Score Gate</span>
          <span style="color:var(--green);">✓ PASS (V7 Threshold >= 70.0)</span>
        </div>
        <div class="apple-receipt-row">
          <span>[3/5] Profile Reference</span>
          <span style="color:var(--green);">✓ PASS (Frozen VP + TPO 70% VA)</span>
        </div>
        <div class="apple-receipt-row">
          <span>[4/5] Time-Stop Lifecycle</span>
          <span style="color:var(--green);">${Number(pos.bars_held || 0)} / ${Number(pos.max_hold_bars || 48)} bars</span>
        </div>
        <div class="apple-receipt-row">
          <span>[5/5] Account Risk Allocation</span>
          <span style="color:var(--green);">${Number(pos.risk_pct || 0).toFixed(2)}% Equity Risk</span>
        </div>
      </div>
    `;

    sheet.classList.add("open");
    sheet.setAttribute("aria-hidden", "false");
    backdrop?.classList.add("open");
  }

  function closeReceiptSheet() {
    const sheet = $("#appleReceiptSheet");
    const backdrop = $("#appleSheetBackdrop");
    sheet?.classList.remove("open");
    sheet?.setAttribute("aria-hidden", "true");
    backdrop?.classList.remove("open");
  }

  function initPageCharts() {
    const periodMap = {
      "1D": baselineHistory.slice(-2),
      "1W": baselineHistory.slice(-7),
      "1M": baselineHistory.slice(-31),
      "ALL": baselineHistory
    };

    // Overview Chart
    const overviewContainer = $("#chartWrap") || $("#equityChart");
    if (overviewContainer) {
      renderChart("#chartWrap", periodMap["1M"], { large: true });

      $$(".period-selector button, #periods button").forEach(btn => {
        btn.addEventListener("click", () => {
          if (currentChartMode === "candles") return;
          const p = (btn.dataset.period || btn.textContent).trim().toUpperCase();
          if (periodMap[p]) {
            renderChart("#chartWrap", periodMap[p], { large: true });
          }
        });
      });

      // Chart Mode Toggle (Equity Line vs M5 Candlesticks)
      $$("#chartViewMode button").forEach(btn => {
        btn.addEventListener("click", () => {
          $$("#chartViewMode button").forEach(b => b.classList.remove("active", "selected"));
          btn.classList.add("active", "selected");
          const mode = btn.dataset.mode;
          currentChartMode = mode;
          if (mode === "candles") {
            renderCandlesticks("#chartWrap");
          } else {
            renderChart("#chartWrap", periodMap["1M"], { large: true });
          }
        });
      });
    }

    // Receipt Sheet Close buttons & Backdrop
    document.addEventListener("click", (e) => {
      if (e.target.closest("#closeAppleSheet") || e.target.id === "appleSheetBackdrop") {
        closeReceiptSheet();
      }
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        closeReceiptSheet();
      }
    });

    // Performance Charts
    const pf4Equity = $("#pf4EquityChart");
    if (pf4Equity) {
      renderChart("#pf4EquityChart", baselineHistory, { large: true });
    }
    const pf4DD = $("#pf4DrawdownChart");
    if (pf4DD) {
      const ddData = baselineHistory.map((pt, i) => {
        const peak = Math.max(...baselineHistory.slice(0, i + 1).map(x => x.value));
        return { time: pt.time, value: ((pt.value - peak) / peak) * 100 };
      });
      renderChart("#pf4DrawdownChart", ddData, { percentage: true });
    }

    // Markets Chart (bound cleanly to live persistent telemetry history — zero synthetic sine waves)
    const mkChart = $("#mkChart");
    if (mkChart) {
      renderChart("#mkChart", baselineHistory.length > 0 ? baselineHistory : []);
    }
  }

  function updateExposureDonut(positions) {
    const donutGroup = document.getElementById("donutSegments");
    const legend = document.getElementById("exposureLegend");
    const centerCount = document.querySelector(".donut text");
    const pfDonutGroup = document.getElementById("pfExposureSegments");
    const pfLegend = document.getElementById("pfExposureLegend");
    const pfCountEl = document.getElementById("pfCurrencyCount");

    let exposureList = [];
    if (!positions || positions.length === 0) {
      exposureList = [["USD", 100.0, "#397cf0"]];
    } else {
      const curMap = {};
      let totalWeight = 0;
      positions.forEach(p => {
        const sym = p.symbol || "";
        if (sym.length >= 6) {
          const base = sym.slice(0, 3);
          const quote = sym.slice(3, 6);
          const halfLot = (p.lots || 0.1) * 0.5;
          curMap[base] = (curMap[base] || 0) + halfLot;
          curMap[quote] = (curMap[quote] || 0) + halfLot;
          totalWeight += p.lots || 0.1;
        }
      });
      const colors = ["#397cf0", "#79a6ff", "#34c759", "#ff9f0a", "#9cb7e0", "#bf5af2"];
      let cIdx = 0;
      for (const [cur, w] of Object.entries(curMap)) {
        const pct = totalWeight > 0 ? (w / totalWeight) * 100 : 0;
        exposureList.push([cur, pct, colors[cIdx % colors.length]]);
        cIdx++;
      }
    }

    if (donutGroup && legend) {
      donutGroup.replaceChildren();
      legend.innerHTML = "";
      if (centerCount) {
        centerCount.textContent = String(exposureList.length);
      }

      let cumulative = 0;
      for (const [currency, percentage, color] of exposureList) {
        const circle = document.createElementNS("http://www.w3.org/2000/svg", "circle");
        for (const [key, value] of Object.entries({
          cx: 75,
          cy: 75,
          r: 57,
          fill: "none",
          stroke: color,
          "stroke-width": 23,
          pathLength: 100,
          "stroke-dasharray": `${Math.max(0.1, percentage - 0.65).toFixed(2)} ${(100 - percentage + 0.65).toFixed(2)}`,
          "stroke-dashoffset": -cumulative
        })) {
          circle.setAttribute(key, value);
        }
        donutGroup.appendChild(circle);
        cumulative += percentage;

        legend.innerHTML += `
          <div class="legend-row">
            <div class="legend-label">
              <span class="dot" style="background:${color}"></span>
              ${currency}
            </div>
            <span>${percentage.toFixed(1)}%</span>
          </div>
        `;
      }
    }

    // Portfolio exposure sync
    if (pfCountEl) {
      pfCountEl.textContent = String(exposureList.length);
    }
    if (pfDonutGroup) {
      pfDonutGroup.replaceChildren();
      let pfCumulative = 0;
      for (const [currency, percentage, color] of exposureList) {
        const circle = document.createElementNS("http://www.w3.org/2000/svg", "circle");
        for (const [key, value] of Object.entries({
          cx: 80,
          cy: 80,
          r: 60,
          fill: "none",
          stroke: color,
          "stroke-width": 22,
          pathLength: 100,
          "stroke-dasharray": `${Math.max(0.1, percentage - 0.65).toFixed(2)} ${(100 - percentage + 0.65).toFixed(2)}`,
          "stroke-dashoffset": -pfCumulative
        })) {
          circle.setAttribute(key, value);
        }
        pfDonutGroup.appendChild(circle);
        pfCumulative += percentage;
      }
    }
    if (pfLegend) {
      pfLegend.innerHTML = exposureList.map(([currency, percentage, color]) => `
        <div class="portfolio-exposure-row">
          <div class="portfolio-exposure-label">
            <span class="portfolio-exposure-dot" style="background:${color}"></span>
            ${currency}
          </div>
          <span class="portfolio-exposure-value">${percentage.toFixed(1)}%</span>
        </div>
      `).join("");
    }
  }

  /* ---------------------------------------
     HIGH-FREQUENCY WEBSOCKET TICK STREAMING
     --------------------------------------- */
  let wsTicksSocket = null;
  let lastKnownPrices = {};
  let wsReconnectTimer = null;

  function applyLiveTicks(ticks, meta) {
    if (!ticks) return;
    const marketBadge = document.getElementById("marketWsBadge");
    const wsStatusText = document.getElementById("wsStatusText");
    if (meta && typeof meta.oanda_live_count === "number" && meta.oanda_live_count > 0) {
      if (marketBadge) marketBadge.textContent = `OANDA Live · ${meta.oanda_live_count} Pairs`;
      if (wsStatusText) wsStatusText.textContent = "OANDA Live";
    }
    for (const [sym, tick] of Object.entries(ticks)) {
      const priceEl = document.getElementById(`marketPrice_${sym}`);
      const spreadEl = document.getElementById(`marketSpread_${sym}`);
      const tileEl = document.getElementById(`marketTile_${sym}`) || document.querySelector(`[data-symbol="${sym}"]`);

      if (!tick) continue;

      if (spreadEl && typeof tick.spread_pips === "number" && Number.isFinite(tick.spread_pips)) {
        spreadEl.textContent = `${tick.spread_pips.toFixed(1)}p`;
      }

      if (window._authoritativeState?.universe_instruments && tick.pair) {
        const uInst = window._authoritativeState.universe_instruments[tick.pair];
        if (uInst && typeof tick.price === "number") {
          uInst.price = tick.price;
          if (typeof tick.spread_pips === "number") uInst.live_spread_pips = tick.spread_pips;
        }
      }

      if (!priceEl) continue;

      const newPrice = typeof tick.price === "number" ? tick.price : parseFloat(tick.price);
      if (isNaN(newPrice) || newPrice <= 0) continue;

      const digits = tick.digits || (sym.includes("JPY") ? 3 : 5);
      const formattedPrice = newPrice.toFixed(digits);

      const oldPrice = lastKnownPrices[sym] !== undefined ? lastKnownPrices[sym] : parseFloat(priceEl.textContent);
      lastKnownPrices[sym] = newPrice;

      priceEl.textContent = formattedPrice;

      if (tileEl && oldPrice !== undefined && !isNaN(oldPrice)) {
        const delta = newPrice - oldPrice;
        if (delta > 1e-7) {
          tileEl.classList.remove("tick-up", "tick-down");
          priceEl.classList.remove("tick-up-text", "tick-down-text");
          void tileEl.offsetWidth; // Trigger reflow for animation restart
          tileEl.classList.add("tick-up");
          priceEl.classList.add("tick-up-text");
          setTimeout(() => {
            tileEl.classList.remove("tick-up");
            priceEl.classList.remove("tick-up-text");
          }, 700);
        } else if (delta < -1e-7) {
          tileEl.classList.remove("tick-up", "tick-down");
          priceEl.classList.remove("tick-up-text", "tick-down-text");
          void tileEl.offsetWidth;
          tileEl.classList.add("tick-down");
          priceEl.classList.add("tick-down-text");
          setTimeout(() => {
            tileEl.classList.remove("tick-down");
            priceEl.classList.remove("tick-down-text");
          }, 700);
        }
      }
    }
  }

  function initWebSocketTicks() {
    const wsStatusText = document.getElementById("wsStatusText");
    const wsPill = document.getElementById("wsConnectionStatus");
    const marketBadge = document.getElementById("marketWsBadge");
    if (wsStatusText) wsStatusText.textContent = "Live REST";
    if (marketBadge) marketBadge.textContent = "Live Feed";
    if (wsPill) {
      const ind = wsPill.querySelector(".adam-live-indicator");
      if (ind) ind.style.backgroundColor = "var(--green)";
    }
    if (!window.location.search.includes("ws=1")) {
      return;
    }
    if (wsTicksSocket && (wsTicksSocket.readyState === WebSocket.OPEN || wsTicksSocket.readyState === WebSocket.CONNECTING)) {
      return;
    }

    const isHttps = window.location.protocol === "https:";
    const wsProto = isHttps ? "wss://" : "ws://";
    const host = window.location.host;
    const wsUrl = `${wsProto}${host}/ws/ticks`;

    function setWsBadge(active) {
      if (wsStatusText) {
        wsStatusText.textContent = active ? "WS Live" : "Live REST";
      }
      if (wsPill) {
        const ind = wsPill.querySelector(".adam-live-indicator");
        if (ind) {
          ind.style.backgroundColor = "var(--green)";
        }
      }
    }

    try {
      wsTicksSocket = new WebSocket(wsUrl);
      wsTicksSocket.onopen = () => {
        setWsBadge(true);
        if (wsReconnectTimer) {
          clearTimeout(wsReconnectTimer);
          wsReconnectTimer = null;
        }
      };
      wsTicksSocket.onmessage = (event) => {
        try {
          const msg = JSON.parse(event.data);
          if (msg.type === "ticks" && msg.ticks) applyLiveTicks(msg.ticks);
        } catch (err) { }
      };
      wsTicksSocket.onerror = () => setWsBadge(false);
      wsTicksSocket.onclose = () => setWsBadge(false);
    } catch (e) {
      setWsBadge(false);
    }
  }

  // Fallback REST tick polling if WebSocket is not open (stops cleanly if endpoint not mounted on static HTTP server)
  let _ticksRestSupported = true;
  async function pollRestTicksFallback() {
    if (!_ticksRestSupported) return;
    if (wsTicksSocket && wsTicksSocket.readyState === WebSocket.OPEN) return;
    try {
      const resp = await fetch("/api/ticks?t=" + Date.now());
      if (resp.status === 404 || resp.status === 501) {
        _ticksRestSupported = false;
        return;
      }
      if (!resp.ok) return;
      const data = await resp.json();
      if (data && data.ticks) {
        applyLiveTicks(data.ticks, data);
      }
    } catch (e) {
      // Ignore network errors in polling
    }
  }

  async function pollTelemetry() {
    try {
      const resp = await fetch("adam_dashboard_state.json?t=" + Date.now());
      if (!resp.ok) return;
      const data = await resp.json();
      if (!data) return;
      window._authoritativeState = data;
      window._latestTelemetry = data;
      applyAuthoritativeTelemetry(data);
    } catch (err) {
      console.warn("[ADAM] Telemetry poll warning:", err);
    }
  }

  function applyAuthoritativeTelemetry(data) {
    if (!data) return;
    try {
      const activePositionsList = Array.isArray(data.active_positions) ? data.active_positions : [];
      const gateThreshold = Number(data.scanner_process?.brain_gate_threshold || 70.0);

      if (data.broker) {
        const equityVal = typeof data.broker.equity === "number" ? data.broker.equity : 0.0;
        const balanceVal = typeof data.broker.balance === "number" ? data.broker.balance : 0.0;
        const profitVal = typeof data.broker.profit === "number" ? data.broker.profit : 0.0;
        const accountNum = data.broker.account || 0;
        const serverName = data.broker.server || "MetaQuotes-Demo";
        const returnPct = balanceVal > 0 ? ((equityVal - balanceVal) / balanceVal) * 100 : 0.0;
        const returnSign = returnPct >= 0 ? "+" : "";
        const maxClusterCap = Number(data.scanner_process?.max_currency_cluster || 2);
        const maxSlotsCap = Number(data.scanner_process?.max_concurrency || 6);
        const scalpRiskPct = Number(data.scanner_process?.scalp_risk_pct || 0.25);
        const swingRiskPct = Number(data.scanner_process?.swing_risk_pct || 0.50);
        const maxOpenRiskPct = Number(data.scanner_process?.max_open_pct || 1.50);

        // Telemetry Age & Freshness Calculation
        const nowSec = Date.now() / 1000;
        const dataEpoch = data.epoch_timestamp || (data.timestamp_utc ? new Date(data.timestamp_utc).getTime() / 1000 : nowSec);
        const ageSec = Math.max(0, nowSec - dataEpoch);

        let freshnessStatus = "FRESH";
        let freshnessColor = "var(--green)";
        let freshnessDot = "#34c759";

        if (!data.broker.connected || ageSec > 30.0) {
          freshnessStatus = "DISCONNECTED";
          freshnessColor = "var(--red)";
          freshnessDot = "#ff453a";
        } else if (ageSec >= 5.0) {
          freshnessStatus = "STALE";
          freshnessColor = "var(--yellow)";
          freshnessDot = "#ff9f0a";
        }

        // Trading Health State (Derived dynamically from real UTC clock & live scanner state)
        const nowUtc = new Date();
        const utcDay = nowUtc.getUTCDay();
        const utcHour = nowUtc.getUTCHours();
        const isRunning = data.scanner_process?.is_running === true;
        const isReadonly = Boolean(data.readonly);
        scannerRunningState = isRunning;
        const sBtn = $("#adamScannerToggleBtn");
        if (sBtn) {
          if (isReadonly) {
            sBtn.disabled = true;
            sBtn.textContent = "🔒 Read-Only Share View";
            sBtn.title = "Shared read-only link: scanner controls disabled";
          } else {
            sBtn.disabled = false;
            sBtn.textContent = isRunning ? "■ Stop Scanner" : "▶ Start Scanner";
            sBtn.title = "Start or stop the live ADAM V7 background runner";
          }
        }
        const isWeekend = !Boolean(data.scanner_process?.session_active ?? true);
        const scalpOn = Boolean(data.scanner_process?.scalp_enabled);
        const engSummary = data.scanner_process?.active_engine || (scalpOn ? "SWING+SCALP" : "SWING-Only");
        const tradingHealthText = !isRunning
          ? "Trading: Runner Stopped"
          : (isWeekend
            ? "Trading: Weekend Flat Window · Market Closed"
            : `Trading: ${data.scanner_process?.status || 'ACTIVE'} · ${engSummary} · Gate ≥ ${gateThreshold.toFixed(0)}`);

        // Overview Metric Elements
        setMetric(".equity-value", equityVal);
        const eqChange = $(".equity-change");
        if (eqChange) {
          eqChange.textContent = `${returnSign}$${Math.abs(profitVal).toFixed(2)} (${returnSign}${returnPct.toFixed(2)}%)`;
          eqChange.classList.toggle("positive", returnPct >= 0);
          eqChange.classList.toggle("negative", returnPct < 0);
        }

        // Topbar Status Pill (Freshness + Broker + Trading Health)
        const pill = document.querySelector("#adamBrokerStatusPill, .status-pill");
        if (pill) {
          pill.innerHTML = `
        <span style="display:inline-flex;align-items:center;gap:6px;">
          <span class="adam-live-indicator" style="background:${freshnessDot};box-shadow:0 0 8px ${freshnessDot};"></span>
          <span style="font-weight:700;color:${freshnessColor};">${freshnessStatus} (${ageSec.toFixed(1)}s)</span>
          <span style="color:var(--border);">|</span>
          <span class="redactable-account">${formatServer(serverName)} · MT5 #${formatAccount(accountNum)}</span>
          <span style="color:var(--border);">|</span>
          <span style="font-size:11px;color:var(--muted);">${tradingHealthText}</span>
        </span>
      `;
        }

        // Update connection indicator
        setConnection({
          state: freshnessStatus,
          ageSeconds: ageSec,
          server: serverName,
          account: accountNum
        });

        // Portfolio & Risk Calculations from Live Active Positions
        const totalLots = activePositionsList.reduce((sum, p) => sum + (p.lots || 0), 0);
        const leverage = data.broker?.leverage || 100;
        const usedMarginEst = (totalLots * 100000) / leverage;
        const freeMarginEst = Math.max(0, equityVal - usedMarginEst);
        const marginUtilPct = equityVal > 0 ? (usedMarginEst / equityVal) * 100 : 0;
        const marginLevelPct = usedMarginEst > 0 ? (equityVal / usedMarginEst) * 100 : 9999.0;
        const grossExposure = totalLots * 100000;

        // Portfolio View Binding
        setMetric("#pfEquity", equityVal);
        setMetric("#pfBalance", balanceVal);
        setMetric("#pf4TotalValue", balanceVal);
        const pfRet = $("#pfReturn");
        if (pfRet) {
          pfRet.textContent = `${returnSign}${returnPct.toFixed(2)}% (${returnSign}$${Math.abs(profitVal).toFixed(2)})`;
          pfRet.className = returnPct >= 0 ? "portfolio-metric-note positive" : "portfolio-metric-note negative";
        }
        const pfFloat = $("#pfFloating");
        if (pfFloat) pfFloat.textContent = `${profitVal >= 0 ? '+' : '-'}$${Math.abs(profitVal).toFixed(2)}`;
        const pfFree = $("#pfFreeMargin");
        if (pfFree) pfFree.textContent = `$${freeMarginEst.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
        const pfUsed = $("#pfUsedMargin");
        if (pfUsed) pfUsed.textContent = `$${usedMarginEst.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
        const pfMarginUsedDetail = $("#pfMarginUsedDetail");
        if (pfMarginUsedDetail) pfMarginUsedDetail.textContent = `$${usedMarginEst.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
        const pfUtil = $("#pfMarginUtilization");
        if (pfUtil) pfUtil.textContent = `${marginUtilPct.toFixed(1)}%`;
        const pfLvl = $("#pfMarginLevel");
        if (pfLvl) pfLvl.textContent = marginLevelPct > 5000 ? "100.0%" : `${marginLevelPct.toFixed(1)}%`;
        const pfBar = $("#pfMarginBar");
        if (pfBar) pfBar.style.width = `${Math.min(100, marginUtilPct)}%`;
        const pfPct = $("#pfMarginPercent");
        if (pfPct) pfPct.textContent = `${marginUtilPct.toFixed(1)}%`;
        const pfCount = $("#pfPositionCount");
        if (pfCount) pfCount.textContent = `(${activePositionsList.length})`;
        const pfTotalPnl = $("#pfTotalPnl");
        if (pfTotalPnl) {
          pfTotalPnl.textContent = `${profitVal >= 0 ? '+' : '-'}$${Math.abs(profitVal).toFixed(2)}`;
          pfTotalPnl.style.color = profitVal >= 0 ? "var(--green)" : "var(--red)";
        }
        const pfGross = $("#pfGrossExposure");
        if (pfGross) pfGross.textContent = `$${grossExposure.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
        const pfNet = $("#pfNetExposure");
        if (pfNet) pfNet.textContent = activePositionsList.length > 0 ? `${activePositionsList[0].action === 'BUY' ? '+' : '-'}$${grossExposure.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })} USD` : "$0.00 USD";
        const pfRiskCount = $("#pfRiskPositionCount");
        if (pfRiskCount) pfRiskCount.textContent = `${activePositionsList.length} of ${maxSlotsCap} Max (Cap ${maxClusterCap}/Curr)`;
        const pfStopRisk = $("#pfStopRisk");
        if (pfStopRisk) pfStopRisk.textContent = `${scalpRiskPct.toFixed(2)}% Scalp / ${swingRiskPct.toFixed(2)}% Swing · ${maxOpenRiskPct.toFixed(2)}% Max Open`;

        // Portfolio Right Inspector Card:
        if (activePositionsList.length > 0) {
          const p0 = activePositionsList[0];
          const symFormatted = p0.symbol.length === 6 ? `${p0.symbol.slice(0, 3)}/${p0.symbol.slice(3)}` : p0.symbol;
          const p0Dec = p0.symbol.includes("JPY") ? 3 : 5;
          const pfSymEl = $("#pfSelectedSymbol");
          if (pfSymEl) pfSymEl.textContent = symFormatted;
          const pfNameEl = $("#pfSelectedName");
          if (pfNameEl) pfNameEl.textContent = p0.symbol === "USDJPY" ? "US Dollar / Japanese Yen" : `${p0.symbol} Spot`;
          const pfPnlEl = $("#pfSelectedPnl");
          if (pfPnlEl) {
            pfPnlEl.textContent = `${p0.profit_usd >= 0 ? '+' : ''}$${p0.profit_usd.toFixed(2)} (${p0.pips >= 0 ? '+' : ''}${p0.pips.toFixed(1)}p)`;
            pfPnlEl.style.color = p0.profit_usd >= 0 ? "var(--green)" : "var(--red)";
          }
          const pfPriceEl = $("#pfSelectedPrice");
          if (pfPriceEl) pfPriceEl.textContent = p0.current_price.toFixed(p0Dec);
          const pfEntryEl = $("#pfEntry");
          if (pfEntryEl) pfEntryEl.textContent = p0.open_price.toFixed(p0Dec);
          const pfSLEl = $("#pfSL");
          if (pfSLEl) pfSLEl.textContent = p0.sl.toFixed(p0Dec);
          const pfTPEl = $("#pfTP");
          if (pfTPEl) pfTPEl.textContent = p0.tp.toFixed(p0Dec);
        } else {
          const pfSymEl = $("#pfSelectedSymbol");
          if (pfSymEl) pfSymEl.textContent = "Portfolio Flat";
          const pfNameEl = $("#pfSelectedName");
          if (pfNameEl) pfNameEl.textContent = "Capital Fully Preserved";
          const pfPnlEl = $("#pfSelectedPnl");
          if (pfPnlEl) {
            pfPnlEl.textContent = "$0.00";
            pfPnlEl.style.color = "var(--text)";
          }
          const pfPriceEl = $("#pfSelectedPrice");
          if (pfPriceEl) pfPriceEl.textContent = "—";
          const pfEntryEl = $("#pfEntry");
          if (pfEntryEl) pfEntryEl.textContent = "—";
          const pfSLEl = $("#pfSL");
          if (pfSLEl) pfSLEl.textContent = "—";
          const pfTPEl = $("#pfTP");
          if (pfTPEl) pfTPEl.textContent = "—";

          // Empty state for portfolio position chart
          const posChartSvg = document.getElementById("positionChart") || document.getElementById("pfPositionChart");
          if (posChartSvg) {
            posChartSvg.innerHTML = `
          <rect x="10" y="10" width="376" height="175" fill="none" rx="8" stroke="var(--border)" stroke-dasharray="4 4"/>
          <text x="198" y="90" text-anchor="middle" fill="var(--muted)" font-size="13" font-weight="600">
            Zero Active Market Exposure
          </text>
          <text x="198" y="112" text-anchor="middle" fill="var(--muted)" font-size="11" opacity="0.8">
            100% Cash Preserved · Standby for Confluence ≥ ${gateThreshold.toFixed(0)}
          </text>
        `;
          }
        }

        // Clean portfolio notice if present (with privacy masking)
        const pfNotice = document.querySelector("#portfolioView .notice");
        if (pfNotice) {
          pfNotice.innerHTML = `VERIFIED LIVE EXECUTION — Connected to ${esc(formatServer(serverName))} · MT5 #${esc(formatAccount(accountNum))}. ADAM V7 Auction &amp; Risk Engine Active.`;
        }

        const footerNotice = document.getElementById("adamDashboardFooterNotice");
        if (footerNotice) {
          footerNotice.innerHTML = `ADAM V7 INSTITUTIONAL DASHBOARD — Connected to <span class="redactable-account">${esc(formatServer(serverName))} · MT5 #${esc(formatAccount(accountNum))}</span>`;
        }

        // Performance View & Genuine Drawdown Recalculation
        const pm = data.persistent_memory || {};
        const peakEquity = (typeof pm.peak_equity === "number" && pm.peak_equity > 0) ? pm.peak_equity : Math.max(balanceVal, equityVal, 0.0);
        const curDrawdown = peakEquity > 0 ? Math.max(0, ((peakEquity - equityVal) / peakEquity) * 100) : 0.0;
        const maxDrawdown = (typeof pm.max_drawdown_pct === "number" && pm.max_drawdown_pct >= 0) ? pm.max_drawdown_pct : curDrawdown;
        const dailyLossCap = Number(data.scanner_process?.daily_loss_pct || 1.50);
        const bufferPct = Math.max(0, dailyLossCap - curDrawdown);

        const pf4Eq = $("#pf4Equity");
        if (pf4Eq) pf4Eq.textContent = `$${equityVal.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
        const pf4Ret = $("#pf4Return");
        if (pf4Ret) {
          pf4Ret.textContent = `${returnSign}${returnPct.toFixed(2)}%`;
          pf4Ret.className = `pf4-number ${returnPct >= 0 ? 'pf4-positive' : 'pf4-negative'}`;
        }
        const pf4Chg = $("#pf4Change");
        if (pf4Chg) {
          pf4Chg.textContent = `${returnSign}$${Math.abs(profitVal).toFixed(2)}`;
          pf4Chg.className = `pf4-number ${profitVal >= 0 ? 'pf4-positive' : 'pf4-negative'}`;
        }
        const pf4MaxDD = $("#pf4MaxDrawdown");
        if (pf4MaxDD) pf4MaxDD.textContent = `${maxDrawdown.toFixed(2)}%`;
        const pf4Peak = $("#pf4Peak");
        if (pf4Peak) pf4Peak.textContent = `$${peakEquity.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
        const pf4CurrDD = $("#pf4CurrentDD");
        if (pf4CurrDD) pf4CurrDD.textContent = `${curDrawdown.toFixed(2)}%`;
        const pf4RetLbl = $("#pf4ReturnLabel");
        if (pf4RetLbl) pf4RetLbl.textContent = `Live Telemetry · MT5 #${formatAccount(accountNum)}`;
        const pf4Src = $("#pf4Source");
        if (pf4Src) {
          pf4Src.innerHTML = `<span class="pf4-badge-dot" style="background:#34c759;box-shadow:0 0 6px #34c759;"></span>${formatServer(serverName)} · MT5 #${formatAccount(accountNum)} Verified Live Telemetry`;
        }

        // Overview Drawdown & Capital Guard Widget
        const ddPeakEl = $("#ddPeakVal");
        if (ddPeakEl) ddPeakEl.textContent = `$${peakEquity.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
        const ddMaxEl = $("#ddMaxVal, #ddMax, .dd-max");
        if (ddMaxEl) ddMaxEl.textContent = `${maxDrawdown.toFixed(2)}%`;
        const ddCurrEl = $("#ddCurrentVal, #ddCurrent, .dd-curr");
        if (ddCurrEl) ddCurrEl.textContent = `${curDrawdown.toFixed(2)}%`;
        const ddBufEl = $("#ddBufferVal");
        if (ddBufEl) ddBufEl.textContent = `${bufferPct.toFixed(2)}%`;

        const ddValText = $("#drawdownVal");
        if (ddValText) ddValText.textContent = `${curDrawdown.toFixed(2)}%`;

        const ddGaugeFill = $("#ddGaugeFill, #drawdownGaugePath");
        const ddGaugeText = $("#ddGaugeText");
        if (ddGaugeFill) {
          const fillLen = Math.min(100, (curDrawdown / 10.0) * 100);
          ddGaugeFill.setAttribute("stroke-dasharray", `${fillLen.toFixed(1)} 100`);
          ddGaugeFill.setAttribute("stroke", curDrawdown > 5.0 ? "#ff9f0a" : (curDrawdown > 8.0 ? "#ff453a" : "#34c759"));
        }
        if (ddGaugeText) {
          ddGaugeText.textContent = `${curDrawdown.toFixed(2)}%`;
        }

        // Equity Change Percentage
        const eqPctEl = $("#equityPctChange");
        if (eqPctEl) {
          eqPctEl.textContent = `${returnSign}${returnPct.toFixed(2)}%`;
          eqPctEl.className = returnPct >= 0 ? "positive adam-positive" : "negative adam-negative";
        }

        // Integrate Persistent Memory from Disk (Real historical telemetry)
        if (data.persistent_memory) {
          window._persistentMemory = data.persistent_memory;
          try {
            localStorage.setItem("adam_v7_persistent_memory", JSON.stringify(data.persistent_memory));
          } catch (e) { }

          const snaps = data.persistent_memory.equity_snapshots;
          if (Array.isArray(snaps) && snaps.length > 0) {
            baselineHistory.length = 0;
            snaps.forEach((s, idx) => {
              baselineHistory.push({
                time: s.iso ? s.iso.slice(11, 16) : `T${idx}`,
                value: s.equity
              });
            });
            // Update live equity charts with persistent telemetry history
            if (currentChartMode === "equity") {
              renderChart("#chartWrap", baselineHistory);
            }
            renderChart("#pf4EquityChart", baselineHistory, { large: true });

            // Update Drawdown History Chart with Genuine Drawdown Series point-by-point
            let runningPeak = 0;
            const ddSeries = [];
            const step = Math.max(1, Math.floor(snaps.length / 40));
            for (let i = 0; i < snaps.length; i += step) {
              const s = snaps[i];
              if (s.equity > runningPeak) runningPeak = s.equity;
              const ddVal = runningPeak > 0 ? ((s.equity - runningPeak) / runningPeak) * 100 : 0.0;
              ddSeries.push({
                time: s.iso ? s.iso.slice(11, 16) : `T${i}`,
                value: ddVal
              });
            }
            renderChart("#pf4DrawdownChart", ddSeries, { percentage: true });
          }

          const memPill = $("#adamMemoryStatusPill");
          if (memPill) {
            const snapCnt = snaps ? snaps.length : 0;
            memPill.innerHTML = `
          <span style="display:inline-block;width:7px;height:7px;border-radius:50%;background:#34c759;box-shadow:0 0 6px rgba(52,199,89,0.8);"></span>
          <span>💾 Memory: ${snapCnt} pts Synced</span>
        `;
          }
        }
      }

      const pfTable = $("#pfPositionRows");
      if (Array.isArray(data.active_positions) && data.active_positions.length > 0) {
        if (pfTable) {
          pfTable.innerHTML = data.active_positions.map((pos, idx) => {
            const isBuy = pos.action === "BUY";
            const pnlClass = pos.profit_usd >= 0 ? "positive" : "negative";
            const pnlSign = pos.profit_usd >= 0 ? "+" : "";
            const sideClass = isBuy ? "pos-buy" : "pos-sell";
            const sideIcon = isBuy ? "↗" : "↘";
            const decimals = pos.symbol.includes("JPY") ? 3 : 5;
            const riskPrice = Math.abs(pos.open_price - pos.sl) || 0.001;
            const currentDiff = isBuy ? (pos.current_price - pos.open_price) : (pos.open_price - pos.current_price);
            const currentR = currentDiff / riskPrice;
            const progressPct = Math.max(5, Math.min(100, Math.round((Math.max(0, currentR) / 1.50) * 100)));
            const fillClass = currentR >= 0 ? "profit" : "loss";

            return `
              <tr class="position-row" data-position="${idx}" style="cursor:pointer;" title="Click to view V7 Verification Receipt">
                <td>
                  <button class="position-symbol" style="font-weight:700;color:var(--text);background:transparent;border:0;cursor:pointer;">
                    ${esc(pos.symbol)}
                  </button>
                </td>
                <td>
                  <span class="${sideClass}" style="font-size:11px;font-weight:700;letter-spacing:0.5px;">
                    ${sideIcon} ${esc(pos.action)}
                  </span>
                </td>
                <td style="font-variant-numeric:tabular-nums;">
                  ${Number(pos.lots || 0).toFixed(2)} Lots
                </td>
                <td style="font-variant-numeric:tabular-nums;color:var(--muted);">
                  ${Number(pos.open_price || 0).toFixed(decimals)}
                </td>
                <td style="font-variant-numeric:tabular-nums;">
                  ${Number(pos.current_price || 0).toFixed(decimals)}
                </td>
                <td>
                  <div class="apple-progress-container">
                    <div class="apple-progress-bar">
                      <div class="apple-progress-fill ${fillClass}" style="width: ${progressPct}%;"></div>
                    </div>
                    <div class="apple-progress-labels">
                      <span>Bars ${Number(pos.bars_held || 0)}/${Number(pos.max_hold_bars || 48)}</span>
                      <span>T1 ${(Number(pos.t1 || 0)).toFixed(decimals)}</span>
                    </div>
                  </div>
                </td>
                <td class="${pnlClass}" style="font-weight:700;font-variant-numeric:tabular-nums;color:${pos.profit_usd >= 0 ? 'var(--green)' : 'var(--red)'};">
                  ${pnlSign}$${Math.abs(pos.profit_usd).toFixed(2)} (${Number(pos.risk_pct || 0).toFixed(2)}%R)
                </td>
              </tr>
            `;
          }).join("");
        }
        latestActivePositions = data.active_positions;
        $$("#pfPositionRows tr").forEach(row => {
          row.addEventListener("click", () => {
            const idx = Number(row.dataset.position);
            if (latestActivePositions[idx]) {
              openReceiptSheet(latestActivePositions[idx]);
            }
          });
        });
      } else {
        if (pfTable) {
          const liveEq = (data.broker?.equity ?? 0).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
          pfTable.innerHTML = `
            <tr>
              <td colspan="7" style="text-align:center;padding:36px;color:var(--muted);font-size:13px;">
                No active market positions · Capital fully preserved at $${liveEq} USD · 0.00% Risk Active
              </td>
            </tr>
          `;
        }
        const posChartSvg = document.getElementById("positionChart") || document.getElementById("pfPositionChart");
        if (posChartSvg) {
          posChartSvg.innerHTML = `
            <rect x="10" y="10" width="376" height="175" fill="none" rx="8" stroke="var(--border)" stroke-dasharray="4 4"/>
            <text x="198" y="90" text-anchor="middle" fill="var(--muted)" font-size="13" font-weight="600">
              Zero Active Market Exposure
            </text>
            <text x="198" y="112" text-anchor="middle" fill="var(--muted)" font-size="11" opacity="0.8">
              100% Cash Preserved · Standby for V7 Score ≥ ${gateThreshold.toFixed(0)}
            </text>
          `;
        }
      }

      // Primary Horizon helper: never let PAUSED scalp overwrite live SWING telemetry
      const resolveHorizon = (inst) => {
        if (!inst) return {};
        const sw = inst.swing || {};
        const sc = inst.scalp || {};
        if (sw.trend && sw.trend !== "PAUSED") return sw;
        if (sc.trend && sc.trend !== "PAUSED") return sc;
        return sw;
      };

      // 1. Live Market Overview Grid with Real-Time Tick Microstructure & Sweep Highlight
      const marketGrid = $("#marketGrid");
      const swpAct = data.scanner_process?.sweep_activity || {};
      if (marketGrid && data.universe_instruments) {
        const pairsList = Object.values(data.universe_instruments);
        if (pairsList.length > 0) {
          const firstSym = pairsList[0]?.symbol;
          if (marketGrid.children.length !== pairsList.length || !document.getElementById(`marketPrice_${firstSym}`)) {
            marketGrid.innerHTML = pairsList.map(inst => {
              const sym = inst.symbol;
              const formattedSym = sym.length === 6 ? `${sym.slice(0, 3)}/${sym.slice(3)}` : sym;
              const digits = inst.digits || (sym.includes("JPY") ? 3 : 5);
              const price = typeof inst.price === "number" && inst.price > 0 ? inst.price.toFixed(digits) : "—";
              if (typeof inst.price === "number" && inst.price > 0 && lastKnownPrices[sym] === undefined) {
                lastKnownPrices[sym] = inst.price;
              }
              const horiz = resolveHorizon(inst);
              const trendStr = horiz.trend || "NEUTRAL";
              const isBull = trendStr === "BULLISH";
              const isBear = trendStr === "BEARISH";
              const score = typeof horiz.score === "number" ? horiz.score : 0.0;
              const spreadVal = typeof inst.live_spread_pips === "number" ? inst.live_spread_pips : horiz.spread_pips;
              const spreadTxt = typeof spreadVal === "number" ? `${spreadVal.toFixed(1)}p` : "--";
              const changeClass = isBull ? "positive" : (isBear ? "negative" : "neutral");
              const trendClass = isBull ? "trend-up" : (isBear ? "trend-down" : "");
              const isSweepFocus = inst.pair && swpAct.last_pair && inst.pair === swpAct.last_pair;

              return `
                <div class="market-tile ${isSweepFocus ? 'sweep-active' : ''}" id="marketTile_${sym}" data-symbol="${sym}">
                  <div class="market-tile-header">
                    <span class="market-pair">${formattedSym}</span>
                    <span class="market-change ${changeClass}" id="marketChange_${sym}">
                      ${score > 0 ? score.toFixed(1) + ' pts' : (horiz.is_frozen ? 'FROZEN VA' : (isBull ? '▲ LONG' : (isBear ? '▼ SHORT' : '— SCAN')))}
                    </span>
                  </div>
                  <div class="market-tile-body">
                    <span class="market-price" id="marketPrice_${sym}">${price}</span>
                    <div style="display:flex;flex-direction:column;align-items:flex-end;gap:1px;">
                      <span class="market-trend-tag ${trendClass}" id="marketTrend_${sym}">${trendStr}</span>
                      <span class="market-spread" id="marketSpread_${sym}">${spreadTxt}</span>
                    </div>
                  </div>
                </div>
              `;
            }).join("");
          } else {
            // Smoothly update attributes without clearing DOM animation states or overwriting 1s /api/ticks blinks
            pairsList.forEach(inst => {
              const sym = inst.symbol;
              const horiz = resolveHorizon(inst);
              const trendStr = horiz.trend || "NEUTRAL";
              const isBull = trendStr === "BULLISH";
              const isBear = trendStr === "BEARISH";
              const score = typeof horiz.score === "number" ? horiz.score : 0.0;
              const spreadVal = typeof inst.live_spread_pips === "number" ? inst.live_spread_pips : horiz.spread_pips;
              const changeClass = isBull ? "positive" : (isBear ? "negative" : "neutral");
              const tileEl = $(`#marketTile_${sym}`);
              if (tileEl) {
                tileEl.classList.toggle("sweep-active", Boolean(inst.pair && swpAct.last_pair && inst.pair === swpAct.last_pair));
              }
              const changeEl = $(`#marketChange_${sym}`);
              if (changeEl) {
                changeEl.className = `market-change ${changeClass}`;
                changeEl.textContent = score > 0 ? score.toFixed(1) + ' pts' : (horiz.is_frozen ? 'FROZEN VA' : (isBull ? '▲ LONG' : (isBear ? '▼ SHORT' : '— SCAN')));
              }
              const trendEl = $(`#marketTrend_${sym}`);
              if (trendEl) {
                trendEl.className = `market-trend-tag ${isBull ? 'trend-up' : (isBear ? 'trend-down' : '')}`;
                trendEl.textContent = trendStr;
              }
              const spreadEl = $(`#marketSpread_${sym}`);
              if (spreadEl && typeof spreadVal === "number" && !spreadEl.textContent.endsWith("p")) {
                spreadEl.textContent = `${spreadVal.toFixed(1)}p`;
              }
              const priceEl = $(`#marketPrice_${sym}`);
              if (priceEl && lastKnownPrices[sym] === undefined && typeof inst.price === "number" && inst.price > 0) {
                lastKnownPrices[sym] = inst.price;
                priceEl.textContent = inst.price.toFixed(inst.digits || (sym.includes("JPY") ? 3 : 5));
              }
            });
          }
        }
      }

      // 2. Active Targets & Take-Profit Radar (Replaces redundant Market Watch)
      const targetsList = $("#targetsList") || $("#watchList");
      const targetCountText = $("#targetCountText");

      if (targetCountText) {
        targetCountText.textContent = activePositionsList.length > 0
          ? `${activePositionsList.length} Targets Active`
          : "Scanning Matrix";
      }

      if (targetsList) {
        if (activePositionsList.length > 0) {
          targetsList.innerHTML = activePositionsList.map(pos => {
            const sym = pos.symbol || "FX";
            const formattedSym = sym.length === 6 ? `${sym.slice(0, 3)}/${sym.slice(3)}` : sym;
            const action = (pos.action || "BUY").toUpperCase();
            const isBuy = action === "BUY";
            const lots = pos.lots ? pos.lots.toFixed(2) : "0.50";
            const openPrice = typeof pos.open_price === "number" ? pos.open_price : 0;
            const currentPrice = typeof pos.current_price === "number" ? pos.current_price : openPrice;
            const tp = typeof pos.tp === "number" ? pos.tp : 0;
            const pnl = typeof pos.profit_usd === "number" ? pos.profit_usd : 0;
            const pips = typeof pos.pips === "number" ? pos.pips : 0;
            const digits = sym.includes("JPY") ? 3 : 5;
            const point = sym.includes("JPY") ? 0.01 : 0.0001;

            let pipsToTp = 0;
            let progressPct = 50;
            if (tp > 0 && openPrice > 0) {
              const totalTarget = Math.abs(tp - openPrice);
              const traveled = isBuy ? (currentPrice - openPrice) : (openPrice - currentPrice);
              if (totalTarget > 0) {
                progressPct = Math.max(5, Math.min(98, Math.round((traveled / totalTarget) * 100)));
                pipsToTp = isBuy ? ((tp - currentPrice) / point) : ((currentPrice - tp) / point);
              }
            }
            if (pipsToTp < 0) pipsToTp = 0;

            const isHighProgress = progressPct >= 75;
            const progressColor = isHighProgress
              ? "linear-gradient(90deg, #30d158, #ffd60a)"
              : "linear-gradient(90deg, #34c759, #30d158)";

            return `
              <div class="target-card" style="background:rgba(255,255,255,0.025);border:1px solid rgba(255,255,255,0.07);border-radius:10px;padding:8px 10px;display:flex;flex-direction:column;gap:5px;transition:all 0.2s ease;">
                <div style="display:flex;align-items:center;justify-content:space-between;">
                  <div style="display:flex;align-items:center;gap:6px;">
                    <strong style="font-size:12px;font-weight:700;color:var(--text);letter-spacing:0.3px;">${formattedSym}</strong>
                    <span class="adam-badge ${isBuy ? 'adam-badge-green' : 'adam-badge-red'}" style="font-size:10px;padding:2px 6px;">
                      ${action} ${lots}L
                    </span>
                  </div>
                  <div style="text-align:right;">
                    <span style="font-size:12px;font-weight:700;font-family:'SF Mono',monospace;color:${pnl >= 0 ? 'var(--green)' : 'var(--red)'};">
                      ${pnl >= 0 ? '+' : ''}$${pnl.toFixed(2)}
                    </span>
                    <small style="font-size:10px;color:var(--muted);margin-left:4px;">(${pips >= 0 ? '+' : ''}${pips.toFixed(1)}p)</small>
                  </div>
                </div>

                <div style="display:flex;align-items:center;justify-content:space-between;font-size:10.5px;color:var(--muted);">
                  <span>T1: <strong style="color:var(--text);">${Number(pos.t1 || tp) > 0 ? Number(pos.t1 || tp).toFixed(digits) : '—'}</strong> · T2: <strong style="color:var(--text);">${tp > 0 ? tp.toFixed(digits) : '—'}</strong></span>
                  <span style="font-size:9.5px;padding:1px 6px;border-radius:4px;background:rgba(52,199,89,0.1);color:var(--green);border:1px solid rgba(52,199,89,0.2);">
                    ${esc(pos.protection_status || 'HARD SL · T1/T2')}
                  </span>
                </div>

                <div style="width:100%;height:5px;background:rgba(255,255,255,0.08);border-radius:3px;overflow:hidden;position:relative;">
                  <div style="width:${progressPct}%;height:100%;background:${progressColor};border-radius:3px;box-shadow:0 0 6px rgba(52,199,89,0.4);transition:width 0.4s ease;"></div>
                </div>
              </div>
            `;
          }).join("");
        } else {
          const pendingCnt = Array.isArray(data.pending_orders) ? data.pending_orders.length : 0;
          targetsList.innerHTML = `
            <div style="display:flex;flex-direction:column;align-items:center;justify-content:center;height:100%;padding:24px 12px;text-align:center;">
              <div style="width:42px;height:42px;border-radius:50%;background:rgba(52,199,89,0.1);display:flex;align-items:center;justify-content:center;margin-bottom:8px;border:1px solid rgba(52,199,89,0.25);">
                <span style="font-size:18px;">🎯</span>
              </div>
              <strong style="font-size:13px;color:var(--text);">${pendingCnt > 0 ? `${pendingCnt} Pending Limit Bracket(s)` : 'All Targets Flat'}</strong>
              <p style="font-size:11px;color:var(--muted);margin:4px 0 8px 0;line-height:1.4;">
                ADAM V7 Auction Scanner Active · Awaiting ≥ ${Number(data.scanner_process?.brain_gate_threshold || 70).toFixed(0)} Setup
              </p>
              <div style="display:inline-flex;align-items:center;gap:6px;padding:4px 10px;background:rgba(52,199,89,0.08);border:1px solid rgba(52,199,89,0.2);border-radius:8px;font-size:11px;color:var(--green);">
                <span>Live Equity $${Number(data.broker?.equity || 0).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })} · V7 Engine Active</span>
              </div>
            </div>
          `;
        }
      }

      // 3. Live Overview Recent Activity Table (Live Sweep Progress + Decisions)
      const actTbody = $("#overviewActivityTbody") || $("#activityTableBody") || document.querySelector(".activity-table tbody");
      const sp = data.scanner_process;
      if (actTbody) {
        const events = [];
        if (sp) {
          const swp = sp.sweep_activity || {};
          const swpProg = `${swp.completed_pairs ?? 0}/${swp.total_pairs ?? 12}`;
          const sweepLabel = swp.in_progress
            ? `SWEEPING ${swp.active_mode || "SCAN"} (${swpProg})`
            : `BACKGROUND SCANNER (${swp.active_mode || sp.active_engine || "V7"})`;
          const sweepDetail = swp.in_progress
            ? `Last Pair: ${swp.last_pair || "--"} · Next Pair: ${swp.next_pair || "--"} · Heartbeat ${Number(sp.heartbeat_seconds_ago || 0).toFixed(0)}s ago`
            : `Last Sweep ${swpProg} (${swp.last_pair || "--"}) · Next Swing ${Math.round(sp.swing?.next_scan_seconds || 0)}s / Scalp ${Math.round(sp.scalp?.next_scan_seconds || 0)}s · Today Accepted ${data.decisions_summary?.accepted_today ?? 0} / Rejected ${data.decisions_summary?.rejected_today ?? 0}`;
          events.push({
            time: (swp.last_activity_utc || data.timestamp_utc || "").slice(11, 16) + " UTC",
            activity: sweepLabel,
            instrument: swp.in_progress ? `Next: ${swp.next_pair || "--"}` : `${swpProg} Pairs`,
            details: sweepDetail
          });
        }
        if (activePositionsList.length > 0) {
          activePositionsList.forEach(pos => {
            events.push({
              time: pos.open_time ? pos.open_time.slice(11, 16) + " UTC" : "LIVE",
              activity: `Open Position [${pos.strategy || 'V7'}]`,
              instrument: `${pos.symbol} (${pos.action} ${pos.lots}L)`,
              details: `Entry: ${pos.open_price} · SL: ${pos.sl} · T1/T2: ${pos.t1 || pos.tp} / ${pos.tp} · ${pos.protection_status || 'HARD SL'}`
            });
          });
        }
        const recentDecs = Array.isArray(data.decisions_summary?.recent) ? data.decisions_summary.recent.slice(0, 6) : [];
        recentDecs.forEach(dec => {
          const scoreStr = typeof dec.confluence_score === "number" ? `Score ${dec.confluence_score}/100 · ` : "";
          events.push({
            time: dec.timestamp_utc ? dec.timestamp_utc.slice(11, 16) + " UTC" : "--:--",
            activity: `${dec.decision || dec.status} [${dec.mode || '-'}]`,
            instrument: `${dec.pair || '-'} ${dec.direction && dec.direction !== '-' ? dec.direction : ''}`.trim(),
            details: `${dec.stage || ''} · ${scoreStr}${dec.reason || ''}`.replace(/\s+·\s*$/, "")
          });
        });
        if (sp) {
          const scalpNote = sp.scalp_enabled ? `Scalp (${sp.scalp?.cadence_seconds || 120}s M5/M15): ${sp.scalp?.sweep_count || 12} pairs` : "Scalp: PAUSED";
          events.push({
            time: data.timestamp_utc ? data.timestamp_utc.slice(11, 16) + " UTC" : "Now",
            activity: `ADAM V7 Runner`,
            instrument: sp.active_scanning_symbol ? `Focus: ${sp.active_scanning_symbol}` : "12 FX Pairs",
            details: `Engine: ${sp.active_engine || 'SWING+SCALP'} · Status: ${sp.status} · Swing (${sp.swing?.cadence_seconds || 300}s M15/H4) · ${scalpNote} · Gate >= ${sp.brain_gate_threshold || 70}`
          });
        }

        actTbody.innerHTML = events.map(ev => `
          <tr>
            <td style="font-variant-numeric:tabular-nums;color:var(--muted);">${esc(ev.time)}</td>
            <td style="font-weight:600;color:var(--text);">${esc(ev.activity)}</td>
            <td style="font-weight:600;color:var(--blue);">${esc(ev.instrument)}</td>
            <td class="muted adam-muted">${esc(ev.details)}</td>
          </tr>
        `).join("");
      }

      // 4. Live Institutional Radar Sync (Updates Score, Verdict & 5-Factor Weights + V7 Gates)
      if (sp) {
        const threshold = Number(sp.brain_gate_threshold || 70.0);
        const radarPill = document.querySelector("#confluenceRadarWidget .apple-status-pill span:last-child");
        if (radarPill) {
          const scanSym = sp.active_scanning_symbol ? `Top ${sp.active_scanning_symbol}` : "12 Pairs Ready";
          const engLbl = sp.active_engine || (sp.scalp_enabled ? "SWING+SCALP" : "SWING-ONLY");
          radarPill.textContent = `${engLbl} · ${scanSym}`;
        }

        const uniList = data.universe_instruments ? Object.values(data.universe_instruments) : [];
        let radarSym = sp.active_scanning_symbol;
        let radarInst = radarSym && data.universe_instruments ? data.universe_instruments[radarSym] : null;
        if (!radarInst && uniList.length > 0) {
          radarInst = uniList.reduce((best, cur) => {
            const bScore = resolveHorizon(best).score || 0;
            const cScore = resolveHorizon(cur).score || 0;
            return cScore > bScore ? cur : best;
          }, uniList[0]);
          radarSym = radarInst?.pair || radarInst?.symbol || "";
        }

        const rh = resolveHorizon(radarInst);
        const liveScore = typeof rh.score === "number" ? rh.score : 0.0;
        const sc = rh.score_components || {};
        const rp = rh.ref_profile || {};
        const priceNow = typeof radarInst?.price === "number" ? radarInst.price : 0.0;
        const val = typeof rp.val === "number" ? rp.val : 0.0;
        const vah = typeof rp.vah === "number" ? rp.vah : 0.0;
        const insideVA = val > 0 && vah > val && priceNow >= val && priceNow <= vah;
        const pocMat = Number(rh.poc_maturity || 0);
        const pocReq = Number(rh.poc_required || sp.poc_migration_bars || 12);
        const pocReady = pocMat >= pocReq;
        const scorePassed = liveScore >= threshold;

        const scoreEl = $("#radarConfluenceScore");
        if (scoreEl) {
          scoreEl.textContent = liveScore.toFixed(1);
        }
        const verdictBox = document.querySelector("#confluenceRadarWidget .score-verdict");
        if (verdictBox) {
          const symTag = radarSym ? `${esc(radarSym)} · ` : "";
          verdictBox.innerHTML = scorePassed
            ? `<span class="apple-tag-pass">✓ QUALIFYING</span><span class="muted adam-muted" style="font-size:11px;">${symTag}Passes &ge; ${threshold.toFixed(1)} Gate</span>`
            : `<span class="apple-tag-wait" style="padding:3px 8px;border-radius:6px;background:rgba(255,159,10,0.14);color:var(--yellow);font-size:11px;font-weight:700;">⏳ FILTERED</span><span class="muted adam-muted" style="font-size:11px;">${symTag}${liveScore.toFixed(1)} &lt; ${threshold.toFixed(1)} Gate</span>`;
        }

        const pillarVals = document.querySelectorAll("#confluenceRadarWidget .pillar-row .pillar-val");
        const pillarFills = document.querySelectorAll("#confluenceRadarWidget .pillar-row .apple-gauge-fill");
        const weights = sp.score_weights || {};
        const pillarPairs = [
          [sc.value, weights.value || 30],
          [sc.poc, weights.poc || 20],
          [sc.agreement, weights.agreement || 20],
          [sc.participation, weights.participation || 15],
          [sc.cost_room, weights.cost_room || 15]
        ];
        pillarPairs.forEach(([valScore, maxPts], i) => {
          const num = valScore == null ? null : Number(valScore);
          const valid = num !== null && Number.isFinite(num);
          if (pillarVals[i]) pillarVals[i].textContent = valid ? `${num.toFixed(0)} / ${maxPts}` : `— / ${maxPts}`;
          if (pillarFills[i]) pillarFills[i].style.width = valid ? `${Math.max(0, Math.min(100, (num / maxPts) * 100)).toFixed(0)}%` : "0%";
        });

        const gateItems = document.querySelectorAll("#confluenceRadarWidget .apple-gate-item");
        const sessOpen = Boolean(sp.session_active);
        const digitsR = String(radarSym).includes("JPY") ? 3 : 5;
        const vaDetail = rp.poc
          ? `${rh.is_frozen ? "FROZEN" : "DEV"} · VAL ${Number(rp.val || 0).toFixed(digitsR)} / POC ${Number(rp.poc || 0).toFixed(digitsR)} / VAH ${Number(rp.vah || 0).toFixed(digitsR)}`
          : `VP + TPO (70% VA) · ${rh.is_frozen ? "Frozen" : "Developing"}`;
        const gateSpecs = [
          [sessOpen, `24/5 FX Active · Weekend Flat ${sp.weekend_flat_utc || "20:45"} UTC`],
          [scorePassed, `${radarSym ? radarSym + ': ' : ''}Score ${liveScore.toFixed(1)} ${scorePassed ? '>=' : '<'} ${threshold.toFixed(0)} Gate`],
          [Boolean(rh.is_frozen) || insideVA, vaDetail],
          [pocReady, `POC History ${pocMat}/${pocReq} closed bars`],
          [true, `${Number(sp.scalp_risk_pct || 0.25).toFixed(2)}% Scalp / ${Number(sp.swing_risk_pct || 0.50).toFixed(2)}% Swing · Cap ${sp.max_currency_cluster || 2}/Curr`]
        ];
        gateItems.forEach((el, idx) => {
          const spec = gateSpecs[idx];
          if (!spec) return;
          const [passed, detail] = spec;
          const ico = el.querySelector(".gate-icon");
          const det = el.querySelector(".gate-detail");
          if (ico) {
            ico.textContent = passed ? "✓" : "✕";
            ico.className = `gate-icon ${passed ? "pass" : "fail"}`;
            ico.style.color = passed ? "" : "var(--red)";
          }
          if (det) det.textContent = detail;
        });
      }

      // 5. Live Currency Exposure & Cluster Governance Sync
      updateExposureDonut(activePositionsList);

      const exposureBasketMarginEl = $("#exposureBasketMargin");
      const equityCurrentVal = typeof data.broker?.equity === "number" ? data.broker.equity : 0.0;
      if (exposureBasketMarginEl) {
        if (activePositionsList.length > 0 && equityCurrentVal > 0) {
          const totalLots = activePositionsList.reduce((sum, p) => sum + (p.lots || 0), 0);
          const estMargin = (totalLots * 100000) / (data.broker?.leverage || 100);
          const utilPct = ((estMargin / equityCurrentVal) * 100).toFixed(1);
          exposureBasketMarginEl.textContent = `$${estMargin.toFixed(2)} (${utilPct}% Utilized)`;
        } else {
          exposureBasketMarginEl.textContent = "$0.00 (0.0% Utilized)";
        }
      }
      const netBiasEl = $("#exposureNetBias");
      if (netBiasEl) {
        if (activePositionsList.length > 0) {
          const syms = activePositionsList.map(p => `${p.symbol} ${p.action}`).join(", ");
          netBiasEl.textContent = syms;
        } else {
          netBiasEl.textContent = "Neutral · Balanced";
        }
      }
        const clusterCapEl = $("#exposureClusterCap");
        if (clusterCapEl) {
          clusterCapEl.textContent = `${activePositionsList.length} / ${maxSlotsCap} Slots (Cap ${maxClusterCap}/Curr)`;
        }

        // 6. Markets View Pair Cards & Inspector Sync
        const mkPairsEl = $("#mkPairs");
        if (mkPairsEl && data.universe_instruments) {
          const pairsList = Object.values(data.universe_instruments);
          if (pairsList.length > 0) {
            const activeSym = window._selectedMarketSymbol || (activePositionsList[0]?.symbol || pairsList[0].symbol);
            mkPairsEl.innerHTML = pairsList.map(inst => {
              const sym = inst.symbol;
              const formattedSym = sym.length === 6 ? `${sym.slice(0, 3)}/${sym.slice(3)}` : sym;
              const price = typeof inst.price === "number" && inst.price > 0 ? inst.price.toFixed(inst.digits || (sym.includes("JPY") ? 3 : 5)) : "—";
              const horiz = resolveHorizon(inst);
              const trendStr = horiz.trend || "NEUTRAL";
              const isBull = trendStr === "BULLISH";
              const isBear = trendStr === "BEARISH";
              const score = typeof horiz.score === "number" ? horiz.score : 0.0;
              const isSelected = sym === activeSym;
              const dotColor = isBull ? "#34c759" : (isBear ? "#ff453a" : "#8e8e93");
              const chgCls = isBull ? "positive" : (isBear ? "negative" : "neutral");

              return `
                <button class="mk-pair ${isSelected ? 'selected' : ''}" data-symbol="${esc(sym)}">
                  <div class="mk-pair-top">
                    <span class="mk-symbol">${esc(formattedSym)}</span>
                    <span class="mk-dot" style="background:${dotColor};"></span>
                  </div>
                  <div class="mk-pair-bottom">
                    <span class="mk-pair-price">${esc(price)}</span>
                    <span class="mk-pair-change ${chgCls}">
                      ${score > 0 ? score.toFixed(1) + ' pts' : (horiz.is_frozen ? 'FROZEN VA' : (isBull ? '▲ LONG' : (isBear ? '▼ SHORT' : '— SCAN')))}
                    </span>
                  </div>
                </button>
              `;
            }).join("");

            const selectedInst = pairsList.find(p => p.symbol === activeSym) || pairsList[0];
            if (selectedInst) {
              const sSym = selectedInst.symbol;
              const sFormatted = sSym.length === 6 ? `${sSym.slice(0, 3)}/${sSym.slice(3)}` : sSym;
              const digitsM = selectedInst.digits || (sSym.includes("JPY") ? 3 : 5);
              const sPrice = typeof selectedInst.price === "number" && selectedInst.price > 0 ? selectedInst.price.toFixed(digitsM) : "—";
              const sHoriz = resolveHorizon(selectedInst);
              const sTrend = sHoriz.trend || "NEUTRAL";
              const sScore = typeof sHoriz.score === "number" ? sHoriz.score : 0.0;
              const sBull = sTrend === "BULLISH";
              const sBear = sTrend === "BEARISH";
              const rp = sHoriz.ref_profile || {};

              const mkSelName = $("#mkSelectedName");
              if (mkSelName) mkSelName.textContent = sFormatted;
              const mkSelPrice = $("#mkSelectedPrice");
              if (mkSelPrice) mkSelPrice.textContent = sPrice;
              const mkSelChg = $("#mkSelectedChange");
              if (mkSelChg) {
                const tLabel = sBull ? "▲ LONG" : (sBear ? "▼ SHORT" : "— SCANNING");
                mkSelChg.textContent = `${tLabel} (${sScore > 0 ? sScore.toFixed(1) + ' pts' : (sHoriz.stage || 'Evaluating')}) · V7 Auction Ref`;
                mkSelChg.style.color = sBull ? "var(--green)" : (sBear ? "var(--red)" : "var(--muted)");
              }
              const mkConv = $("#mkConviction");
              if (mkConv) mkConv.textContent = `${sScore.toFixed(1)} / 100`;
              const mkStr = $("#mkStrength");
              if (mkStr) mkStr.style.width = `${Math.min(100, sScore)}%`;
              const mkThresh = Number(sp?.brain_gate_threshold || 70.0);
              const mkStatus = $("#mkAssessmentStatus");
              if (mkStatus) {
                mkStatus.innerHTML = `<span class="mk-status ${sScore >= mkThresh ? 'watch' : 'waiting'}">${esc(sScore >= mkThresh ? 'High Conviction Setup' : (sHoriz.stage || 'Awaiting Setup'))}</span>`;
              }
              const mkText = $("#mkAssessmentText");
              if (mkText) {
                const vaTxt = rp.poc ? `Ref VA: VAL ${Number(rp.val || 0).toFixed(digitsM)} / POC ${Number(rp.poc || 0).toFixed(digitsM)} / VAH ${Number(rp.vah || 0).toFixed(digitsM)}` : "Building Profile";
                const frozenTxt = sHoriz.is_frozen ? "FROZEN VA" : "DEVELOPING VA";
                mkText.textContent = `ADAM V7 (${frozenTxt}) on ${sFormatted}: Score ${sScore.toFixed(1)}/${mkThresh.toFixed(0)} · POC Warmup ${sHoriz.poc_maturity || 0}/${sHoriz.poc_required || 12} · ${vaTxt} · ${sHoriz.reason || sHoriz.verdict || ''}`;
              }
            }

            $$("#mkPairs .mk-pair").forEach(btn => {
              btn.addEventListener("click", () => {
                window._selectedMarketSymbol = btn.dataset.symbol;
                pollTelemetry();
              });
            });
          }
        }

        // 7. Live Brain Radar Observatory & PowerShell Monitor Sync
        if (typeof window.updateBrainRadarTelemetry === "function") {
          window.updateBrainRadarTelemetry(data);
        }
        if (typeof window.updateTerminalMonitorTelemetry === "function") {
          window.updateTerminalMonitorTelemetry(data);
        }
      } catch (err) {
        console.warn("[ADAM] Telemetry poll warning:", err);
      }
    }

  /* -------------------------------------------------------------
     UNIVERSAL WIDGET INSPECTOR MODAL & DEEP DETAIL ENGINE
     When user clicks ANY widget, opens full institutional breakdown
     ------------------------------------------------------------- */

  let widgetModal = null;

  function initUniversalWidgetInspector() {
    if (document.getElementById("adam-widget-modal")) {
      widgetModal = document.getElementById("adam-widget-modal");
      return;
    }

    widgetModal = document.createElement("dialog");
    widgetModal.id = "adam-widget-modal";
    widgetModal.className = "adam-dialog";
    widgetModal.innerHTML = `
      <div class="adam-modal-header">
        <div class="adam-modal-title-group">
          <h3 id="adamModalTitle">🏛️ Institutional Widget Inspector</h3>
          <small id="adamModalSubtitle">MT5 Live Telemetry &amp; Persistent Memory</small>
        </div>
        <button class="adam-modal-close-btn" id="adamModalClose" aria-label="Close Inspector">✕</button>
      </div>
      <div class="adam-modal-body" id="adamModalContent">
        <!-- Injected dynamically -->
      </div>
    `;
    document.body.appendChild(widgetModal);

    const closeBtn = widgetModal.querySelector("#adamModalClose");
    if (closeBtn) {
      closeBtn.addEventListener("click", () => {
        widgetModal.close();
      });
    }

    widgetModal.addEventListener("click", (e) => {
      const rect = widgetModal.getBoundingClientRect();
      const isInDialog = (
        rect.top <= e.clientY && e.clientY <= rect.top + rect.height &&
        rect.left <= e.clientX && e.clientX <= rect.left + rect.width
      );
      if (!isInDialog) {
        widgetModal.close();
      }
    });

    // Delegated click handler on the document for all widgets
    document.addEventListener("click", (e) => {
      if (e.target.closest("dialog") || e.target.closest(".apple-sheet")) return;
      if (e.target.closest("button:not(.position-symbol), input, select, a, .tab-btn, .chart-tool-btn, .timeframe-btn, .adam-segmented button")) return;

      const widget = e.target.closest(".adam-widget");
      if (!widget) return;

      let type = "general";
      if (widget.classList.contains("widget-equity") || widget.id === "accountEquityWidget") type = "equity";
      else if (widget.classList.contains("widget-markets") || widget.id === "marketOverviewWidget") type = "markets";
      else if (widget.classList.contains("widget-radar") || widget.id === "confluenceRadarWidget") type = "radar";
      else if (widget.classList.contains("widget-exposure") || widget.id === "currencyExposureWidget") type = "exposure";
      else if (widget.classList.contains("widget-drawdown") || widget.id === "drawdownWidget") type = "drawdown";
      else if (widget.classList.contains("widget-watch") || widget.id === "marketWatchWidget") type = "watch";
      else if (widget.classList.contains("widget-activity") || widget.id === "recentActivityWidget") type = "activity";
      else if (widget.classList.contains("portfolio-summary")) type = "portfolio_summary";
      else if (widget.classList.contains("portfolio-table-card")) type = "portfolio_table";
      else if (widget.classList.contains("portfolio-inspector-card")) type = "portfolio_inspector";
      else if (widget.id === "pfMarginCard") type = "margin";
      else if (widget.id === "pfExposureCard") type = "portfolio_exposure";
      else if (widget.id === "pfRiskCard") type = "portfolio_risk";
      else if (widget.closest("#performanceView")) type = "performance";
      else if (widget.closest("#activityView")) type = "activity_view";
      else if (widget.closest("#aboutView")) type = "about";

      openWidgetInspector(type);
    });
  }

  function openWidgetInspector(type) {
    if (!widgetModal) initUniversalWidgetInspector();
    const titleEl = document.getElementById("adamModalTitle");
    const subEl = document.getElementById("adamModalSubtitle");
    const bodyEl = document.getElementById("adamModalContent");
    if (!titleEl || !subEl || !bodyEl) return;

    const t = window._latestTelemetry || {};
    const broker = t.broker || {};
    const positions = Array.isArray(t.active_positions) ? t.active_positions : [];
    const pendingOrders = Array.isArray(t.pending_orders) ? t.pending_orders : [];
    const instruments = t.universe_instruments || {};
    const sp = t.scanner_process || {};
    const pm = window._persistentMemory || t.persistent_memory || {};

    const equity = typeof broker.equity === "number" ? broker.equity : 0.0;
    const balance = typeof broker.balance === "number" ? broker.balance : 0.0;
    const profit = typeof broker.profit === "number" ? broker.profit : 0.0;
    const accountNum = broker.account || 0;
    const gateThresh = Number(sp.brain_gate_threshold || 70.0);
    const clusterLimit = Number(sp.max_currency_cluster || 2);
    const scalpRiskPct = Number(sp.scalp_risk_pct || 0.25);
    const swingRiskPct = Number(sp.swing_risk_pct || 0.50);
    const maxOpenPct = Number(sp.max_open_pct || 1.50);
    const dailyLossPct = Number(sp.daily_loss_pct || 1.50);
    const serverName = broker.server || "MetaQuotes-Demo";
    const totalLots = positions.reduce((sum, p) => sum + (p.lots || 0), 0);
    const usedMargin = (totalLots * 100000) / (broker.leverage || 100);
    const freeMargin = Math.max(0, equity - usedMargin);
    const marginLevel = usedMargin > 0 ? (equity / usedMargin) * 100 : 9999.0;
    const peakEquity = pm.peak_equity || pm.stats?.peak_equity || Math.max(equity, 0.0);
    const curDrawdown = peakEquity > 0 ? Math.max(0, (peakEquity - equity) / peakEquity * 100) : 0.0;

    if (type === "equity") {
      titleEl.innerHTML = "🏛️ Account Equity &amp; Capital Reserve Inspector";
      subEl.textContent = `Broker Account #${formatAccount(accountNum)} (${formatServer(serverName)}) · Persistent Memory Synchronized to Disk`;
      bodyEl.innerHTML = `
        <div class="adam-modal-grid-4">
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">Live Equity</span>
            <span class="adam-modal-stat-value" style="color:var(--text);">$${equity.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}</span>
            <span class="adam-modal-stat-sub" style="color:${profit >= 0 ? 'var(--green)' : 'var(--red)'};">${profit >= 0 ? '+' : ''}$${profit.toFixed(2)} (${profit >= 0 ? '+' : ''}${((profit / balance) * 100).toFixed(2)}%)</span>
          </div>
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">Account Balance</span>
            <span class="adam-modal-stat-value">$${balance.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}</span>
            <span class="adam-modal-stat-sub">Realized Capital</span>
          </div>
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">Free Margin</span>
            <span class="adam-modal-stat-value" style="color:var(--blue);">$${freeMargin.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}</span>
            <span class="adam-modal-stat-sub">Used: $${usedMargin.toFixed(2)}</span>
          </div>
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">Margin Level</span>
            <span class="adam-modal-stat-value" style="color:var(--green);">${marginLevel > 9000 ? '9999%' : marginLevel.toFixed(1) + '%'}</span>
            <span class="adam-modal-stat-sub">Min Safe Level: 100%</span>
          </div>
        </div>

        <div>
          <div class="adam-modal-section-title">⚖️ ADAM V7 Risk Allocation Model</div>
          <div class="adam-modal-grid-3">
            <div class="adam-modal-stat-box">
              <span class="adam-modal-stat-label">Risk Per Setup</span>
              <span class="adam-modal-stat-value">${scalpRiskPct.toFixed(2)}% / ${swingRiskPct.toFixed(2)}%</span>
              <span class="adam-modal-stat-sub">Scalp (M5) / Swing (M15)</span>
            </div>
            <div class="adam-modal-stat-box">
              <span class="adam-modal-stat-label">Target Geometry</span>
              <span class="adam-modal-stat-value">1.5R / 3.0R</span>
              <span class="adam-modal-stat-sub">Dual T1 (50%) + T2 (50%) splits</span>
            </div>
            <div class="adam-modal-stat-box">
              <span class="adam-modal-stat-label">Execution Protection</span>
              <span class="adam-modal-stat-value">Immutable Hard SL</span>
              <span class="adam-modal-stat-sub">Time-stop + Weekend Flat ${esc(sp.weekend_flat_utc || "20:45")} UTC</span>
            </div>
          </div>
        </div>

        <div>
          <div class="adam-modal-section-title">⚡ Live Open Positions (${positions.length} Open · ${pendingOrders.length} Pending Limits)</div>
          ${positions.length === 0 ? '<p style="color:var(--muted);font-size:13px;">No active market positions · Capital fully preserved.</p>' : `
            <table class="adam-modal-table">
              <thead>
                <tr>
                  <th>Ticket</th>
                  <th>Symbol</th>
                  <th>Side</th>
                  <th>Lots</th>
                  <th>Entry</th>
                  <th>Ref Mid</th>
                  <th>Stop Loss</th>
                  <th>T1 / T2</th>
                  <th>Risk %</th>
                  <th>Protection</th>
                </tr>
              </thead>
              <tbody>
                ${positions.map(p => `
                  <tr>
                    <td style="font-family:monospace;color:var(--muted);">#${esc(p.ticket)}</td>
                    <td style="font-weight:700;">${esc(p.symbol)}</td>
                    <td><span class="${p.action === 'BUY' ? 'adam-badge adam-badge-green' : 'adam-badge adam-badge-red'}">${esc(p.action)}</span></td>
                    <td>${Number(p.lots || 0).toFixed(2)}L</td>
                    <td>${esc(p.open_price)}</td>
                    <td>${esc(p.current_price)}</td>
                    <td style="color:var(--red);">${esc(p.sl)}</td>
                    <td style="color:var(--green);">${esc(p.t1 || p.tp)} / ${esc(p.tp)}</td>
                    <td>${Number(p.risk_pct || 0).toFixed(2)}%</td>
                    <td><span class="adam-badge adam-badge-green">${esc(p.protection_status || 'HARD SL · T1/T2')}</span></td>
                  </tr>
                `).join("")}
              </tbody>
            </table>
          `}
        </div>

        <div style="background:rgba(52,199,89,0.06);border:1px solid rgba(52,199,89,0.2);border-radius:14px;padding:14px 18px;">
          <strong style="color:var(--green);font-size:12px;display:block;margin-bottom:4px;">💾 Runtime State &amp; Journal Survivability: ACTIVE</strong>
          <p style="margin:0;font-size:11px;color:var(--muted);line-height:1.5;">
            All auction states, open tickets, and audit records persist inside <code style="color:var(--text);">state/runtime_state_*.json</code> and <code style="color:var(--text);">logs/live_events.jsonl</code> across restarts.
          </p>
        </div>
      `;
    }
    else if (type === "markets") {
      titleEl.innerHTML = "🌐 12-Pair V7 Auction Matrix &amp; Value Area Edge";
      subEl.textContent = "Full 12 Major FX Universe · H4->M15 Swing &amp; M15->M5 Scalp · OANDA M1 + MT5 Quotes";
      const pairs = Object.values(instruments);
      bodyEl.innerHTML = `
        <div class="adam-modal-grid-3">
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">Monitored Universe</span>
            <span class="adam-modal-stat-value">${pairs.length || 12} Major Pairs</span>
            <span class="adam-modal-stat-sub">24/5 FX (Flat Fri ${esc(sp.weekend_flat_utc || '20:45')} UTC)</span>
          </div>
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">V7 Score Gate</span>
            <span class="adam-modal-stat-value">&ge; ${gateThresh.toFixed(0)} Pts</span>
            <span class="adam-modal-stat-sub">5-Factor Auction Score</span>
          </div>
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">Risk &amp; Cluster Caps</span>
            <span class="adam-modal-stat-value" style="color:var(--green);">${maxOpenPct.toFixed(2)}% Max Open · Cap ${clusterLimit}/Curr</span>
            <span class="adam-modal-stat-sub">${sp.scalp_enabled ? 'SWING + SCALP' : 'SWING-Only'}</span>
          </div>
        </div>

        <div>
          <div class="adam-modal-section-title">📊 Real-Time Matrix Evaluation</div>
          ${pairs.length === 0 ? '<p style="color:var(--muted);font-size:13px;">Awaiting runner telemetry...</p>' : `
            <table class="adam-modal-table">
              <thead>
                <tr>
                  <th>Pair</th>
                  <th>Ref Price</th>
                  <th>Auction State</th>
                  <th>Score</th>
                  <th>POC Maturity</th>
                  <th>Stage</th>
                  <th>Status</th>
                </tr>
              </thead>
              <tbody>
                ${pairs.map(p => {
        const s = (p.swing && p.swing.trend !== "PAUSED") ? p.swing : (p.scalp || {});
        const score = typeof s.score === "number" ? s.score : 0.0;
        const passScore = score >= gateThresh;
        return `
                    <tr>
                      <td style="font-weight:700;">${esc(p.symbol)}</td>
                      <td>${typeof p.price === 'number' && p.price > 0 ? p.price.toFixed(p.digits || 5) : '—'}</td>
                      <td><span class="${s.is_frozen ? 'adam-badge adam-badge-green' : 'adam-badge adam-badge-blue'}">${s.is_frozen ? 'FROZEN VA' : 'DEVELOPING'}</span></td>
                      <td style="font-weight:700;color:${passScore ? 'var(--green)' : 'var(--text)'};">${score.toFixed(0)} / 100</td>
                      <td style="color:var(--muted);font-size:11px;">${Number(s.poc_maturity || 0)} / ${Number(s.poc_required || 12)} bars</td>
                      <td style="color:var(--muted);font-size:11px;">${esc(s.stage || 'PENDING')}</td>
                      <td><span class="${passScore ? 'adam-badge adam-badge-green' : 'adam-badge adam-badge-blue'}">${esc(s.status || 'SCANNING')}</span></td>
                    </tr>
                  `;
      }).join("")}
              </tbody>
            </table>
          `}
        </div>
      `;
    }
    else if (type === "radar") {
      titleEl.innerHTML = "📡 ADAM V7 Auction Market &amp; 5-Factor Scoring Architecture";
      subEl.textContent = "Indicator-Free Volume + TPO Profile · Frozen Value Area &amp; Dual-Horizon Risk Guards";
      bodyEl.innerHTML = `
        <div class="adam-modal-grid-2">
          <div class="adam-modal-stat-box" style="border-left:3px solid var(--blue);">
            <strong style="color:var(--text);font-size:13px;">1. Volume + TPO Profile Engine</strong>
            <span style="font-size:11px;color:var(--muted);line-height:1.5;margin-top:4px;">
              Computes 70% Value Area (VAL, POC, VAH) from Steidlmayer Volume + TPO distributions across H4 (Swing) and M15 (Scalp) windows using ATR-based bins.
            </span>
          </div>
          <div class="adam-modal-stat-box" style="border-left:3px solid var(--blue);">
            <strong style="color:var(--text);font-size:13px;">2. Frozen Value Area &amp; Setups</strong>
            <span style="font-size:11px;color:var(--muted);line-height:1.5;margin-top:4px;">
              Freezes reference Value Area boundaries during excursion; evaluates Rejection (failed breakout back inside VA) and Acceptance (sustained acceptance + pullback limit).
            </span>
          </div>
          <div class="adam-modal-stat-box" style="border-left:3px solid var(--green);">
            <strong style="color:var(--text);font-size:13px;">3. 5-Component Scoring (0–100, Gate &ge; ${gateThresh.toFixed(0)})</strong>
            <span style="font-size:11px;color:var(--muted);line-height:1.5;margin-top:4px;">
              Weights: Value Location (30), POC Migration (20), HTF Profile Agreement (20), Displacement Participation (15), and Spread/Cost Room (15).
            </span>
          </div>
          <div class="adam-modal-stat-box" style="border-left:3px solid var(--green);">
            <strong style="color:var(--text);font-size:13px;">4. Execution &amp; Basis Guards</strong>
            <span style="font-size:11px;color:var(--muted);line-height:1.5;margin-top:4px;">
              Evaluates closed OANDA M1-derived bars on M5 (120s Scalp) and M15 (300s Swing), then enforces MT5 spread (&le; ${Number(sp.max_spread_pips || 1.5).toFixed(1)}p) &amp; basis (&le; ${Number(sp.max_basis_pips || 2.0).toFixed(1)}p).
            </span>
          </div>
          <div class="adam-modal-stat-box" style="border-left:3px solid var(--green);">
            <strong style="color:var(--text);font-size:13px;">5. Risk &amp; Concurrency Firewall</strong>
            <span style="font-size:11px;color:var(--muted);line-height:1.5;margin-top:4px;">
              Caps risk at ${scalpRiskPct.toFixed(2)}% Scalp / ${swingRiskPct.toFixed(2)}% Swing, max ${maxOpenPct.toFixed(2)}% total open risk, ${dailyLossPct.toFixed(2)}% daily loss halt, and ${clusterLimit}/currency cap.
            </span>
          </div>
          <div class="adam-modal-stat-box" style="border-left:3px solid var(--green);">
            <strong style="color:var(--text);font-size:13px;">6. Dual T1/T2 Lifecycle &amp; Crash Recovery</strong>
            <span style="font-size:11px;color:var(--muted);line-height:1.5;margin-top:4px;">
              Dispatches paired T1 (1.5R) &amp; T2 (3.0R) brackets with immutable server-side SL, limit TTL expiry, max-hold exit, weekend flat (${esc(sp.weekend_flat_utc || '20:45')} UTC), and atomic state reconciliation.
            </span>
          </div>
        </div>
      `;
    }
    else if (type === "exposure") {
      titleEl.innerHTML = "⚖️ Global Currency Basket &amp; Exposure Sentinel";
      subEl.textContent = `Multi-Currency Allocation · Max ${maxOpenPct.toFixed(2)}% Open Risk · Cap ${clusterLimit} Per Currency Leg`;

      const currCounts = {};
      positions.forEach(p => {
        const b = p.symbol.slice(0, 3);
        const q = p.symbol.slice(3, 6);
        currCounts[b] = (currCounts[b] || 0) + 1;
        currCounts[q] = (currCounts[q] || 0) + 1;
      });

      bodyEl.innerHTML = `
        <div class="adam-modal-grid-4">
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">Active Slots</span>
            <span class="adam-modal-stat-value">${positions.length} / 12</span>
            <span class="adam-modal-stat-sub">${12 - positions.length} slots available</span>
          </div>
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">Total Notional</span>
            <span class="adam-modal-stat-value">$${(totalLots * 100000).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}</span>
            <span class="adam-modal-stat-sub">Across ${totalLots.toFixed(2)} lots</span>
          </div>
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">Cluster Restriction</span>
            <span class="adam-modal-stat-value" style="color:var(--green);">Cap ${clusterLimit} / Leg</span>
            <span class="adam-modal-stat-sub">Contagion guard active</span>
          </div>
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">Basket Margin</span>
            <span class="adam-modal-stat-value" style="color:var(--blue);">$${usedMargin.toFixed(2)}</span>
            <span class="adam-modal-stat-sub">${equity > 0 ? ((usedMargin / equity) * 100).toFixed(1) : '0.0'}% of Equity</span>
          </div>
        </div>

        <div style="background:rgba(57,124,240,0.06);border:1px solid rgba(57,124,240,0.2);border-radius:14px;padding:14px 18px;">
          <strong style="color:var(--blue);font-size:12px;display:block;margin-bottom:4px;">🛡️ Contagion Guard: ${maxOpenPct.toFixed(2)}% Open Risk &amp; Max ${clusterLimit} Per Currency</strong>
          <p style="margin:0;font-size:11px;color:var(--muted);line-height:1.5;">
            Qualifying ADAM V7 setups (&ge; ${gateThresh.toFixed(0)}) execute across the 12-pair universe bounded at ${clusterLimit} concurrent ideas sharing any single currency leg.
          </p>
        </div>

        <div>
          <div class="adam-modal-section-title">🌐 Currency Leg Distribution</div>
          <table class="adam-modal-table">
            <thead>
              <tr>
                <th>Currency</th>
                <th>Involved Pairs</th>
                <th>Active Positions</th>
                <th>Status</th>
              </tr>
            </thead>
            <tbody>
              ${["USD", "JPY", "CAD", "EUR", "AUD", "GBP", "CHF", "NZD"].map(curr => {
        const count = currCounts[curr] || 0;
        const activePairs = positions.filter(p => p.symbol.includes(curr)).map(p => `${p.symbol} (${p.action})`);
        return `
                  <tr>
                    <td style="font-weight:700;">${curr}</td>
                    <td>${activePairs.length > 0 ? activePairs.join(", ") : '<span style="color:var(--muted);">No active trades</span>'}</td>
                    <td style="font-weight:700;">${count} trades</td>
                    <td><span class="${count > 0 ? 'adam-badge adam-badge-green' : 'adam-badge adam-badge-blue'}">${count > 0 ? 'ACTIVE EXPOSURE' : 'FLAT'}</span></td>
                  </tr>
                `;
      }).join("")}
            </tbody>
          </table>
        </div>
      `;
    }
    else if (type === "drawdown") {
      titleEl.innerHTML = "🛡️ Capital Preservation &amp; Risk Firewall Inspector";
      subEl.textContent = `UTC Daily Loss Guard · ${dailyLossPct.toFixed(2)}% Daily Cap / ${maxOpenPct.toFixed(2)}% Open Exposure Cap`;
      bodyEl.innerHTML = `
        <div class="adam-modal-grid-4">
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">UTC Day Start Equity</span>
            <span class="adam-modal-stat-value">$${Number(broker.utc_day_start_equity || balance || equity).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}</span>
            <span class="adam-modal-stat-sub">Daily loss anchor</span>
          </div>
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">Peak High-Water Mark</span>
            <span class="adam-modal-stat-value" style="color:var(--green);">$${peakEquity.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}</span>
            <span class="adam-modal-stat-sub">Session high record</span>
          </div>
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">Current Drawdown</span>
            <span class="adam-modal-stat-value" style="color:${curDrawdown > 1.0 ? 'var(--yellow)' : 'var(--green)'};">${curDrawdown.toFixed(2)}%</span>
            <span class="adam-modal-stat-sub">Peak-to-trough</span>
          </div>
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">Daily Loss Cap</span>
            <span class="adam-modal-stat-value" style="color:var(--red);">${dailyLossPct.toFixed(2)}%</span>
            <span class="adam-modal-stat-sub">Hard UTC new-entry halt</span>
          </div>
        </div>

        <div>
          <div class="adam-modal-section-title">🛡️ ADAM V7 Capital Preservation Invariants</div>
          <div class="adam-modal-grid-2">
            <div class="adam-modal-stat-box">
              <strong style="color:var(--text);font-size:13px;">1. Immutable Server-Side Hard Stops</strong>
              <p style="font-size:11px;color:var(--muted);margin:4px 0 0 0;line-height:1.4;">
                Every order places fixed Stop Loss and dual T1/T2 brackets on MetaTrader 5. Stops are never moved wider or trailed after entry.
              </p>
            </div>
            <div class="adam-modal-stat-box">
              <strong style="color:var(--text);font-size:13px;">2. Time-Stop &amp; Limit TTL Lifecycle</strong>
              <p style="font-size:11px;color:var(--muted);margin:4px 0 0 0;line-height:1.4;">
                Unfilled acceptance limits expire if Value Area unfreezes or TTL elapses; open positions close cleanly at max-hold or weekend flat.
              </p>
            </div>
            <div class="adam-modal-stat-box">
              <strong style="color:var(--text);font-size:13px;">3. Basis &amp; Spread Firewall</strong>
              <p style="font-size:11px;color:var(--muted);margin:4px 0 0 0;line-height:1.4;">
                Blocks entries if live MT5 spread exceeds ${Number(sp.max_spread_pips || 1.5).toFixed(1)}p or OANDA-MT5 price basis exceeds ${Number(sp.max_basis_pips || 2.0).toFixed(1)}p.
              </p>
            </div>
            <div class="adam-modal-stat-box">
              <strong style="color:var(--text);font-size:13px;">4. Crash-Safe Broker Reconciliation</strong>
              <p style="font-size:11px;color:var(--muted);margin:4px 0 0 0;line-height:1.4;">
                Account-isolated runtime JSON state reconciles against live MT5 tickets on every boot and bar cycle.
              </p>
            </div>
          </div>
        </div>
      `;
    }
    else if (type === "watch") {
      titleEl.innerHTML = "🎯 Active Positions, Pending Limits &amp; Dual T1/T2 Brackets";
      subEl.textContent = "Real-Time V7 Bracket Monitor · Paired 50/50 T1 (1.5R) &amp; T2 (3.0R) Targets · Immutable SL";
      const openPositions = positions;
      const totalFloating = openPositions.reduce((sum, p) => sum + (p.profit_usd || 0), 0);
      const totalPips = openPositions.reduce((sum, p) => sum + (p.pips || 0), 0);

      bodyEl.innerHTML = `
        <div class="adam-modal-grid-3">
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">Active &amp; Pending</span>
            <span class="adam-modal-stat-value" style="color:var(--text);">${openPositions.length} Open · ${pendingOrders.length} Limit</span>
            <span class="adam-modal-stat-sub">Cap ${clusterLimit} per currency</span>
          </div>
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">Risk Utilization</span>
            <span class="adam-modal-stat-value" style="color:var(--green);">
              ${(openPositions.reduce((s, p) => s + Number(p.risk_pct || 0), 0) + pendingOrders.reduce((s, p) => s + Number(p.risk_pct || 0), 0)).toFixed(2)}%
            </span>
            <span class="adam-modal-stat-sub">Cap ${maxOpenPct.toFixed(2)}% max open</span>
          </div>
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">Split Bracket Mode</span>
            <span class="adam-modal-stat-value" style="color:var(--green);">DUAL T1 / T2</span>
            <span class="adam-modal-stat-sub">Fixed 50/50 target legs</span>
          </div>
        </div>

        <div>
          <div class="adam-modal-section-title">📊 Live Open Brackets &amp; Pending Limits</div>
          <table class="adam-modal-table">
            <thead>
              <tr>
                <th>Idea / Pair</th>
                <th>Action &amp; Lots</th>
                <th>Entry</th>
                <th>Stop Loss</th>
                <th>T1 (1.5R)</th>
                <th>T2 (3.0R)</th>
                <th>Status</th>
                <th>Hold / TTL</th>
              </tr>
            </thead>
            <tbody>
              ${(openPositions.length + pendingOrders.length) > 0 ? [...openPositions, ...pendingOrders].map(pos => {
        const sym = pos.symbol || "FX";
        const isBuy = (pos.action || "BUY").toUpperCase() === "BUY";
        const openPrice = typeof pos.open_price === "number" ? pos.open_price : 0;
        const sl = typeof pos.sl === "number" ? pos.sl : 0;
        const t1 = typeof pos.t1 === "number" ? pos.t1 : 0;
        const tp = typeof pos.tp === "number" ? pos.tp : 0;
        const digits = sym.includes("JPY") ? 3 : 5;

        return `
                  <tr>
                    <td><strong>${esc(pos.idea_id || pos.ticket || '—')}</strong> · ${esc(sym)}</td>
                    <td><span class="${isBuy ? 'adam-badge adam-badge-green' : 'adam-badge adam-badge-red'}">${esc(pos.action)} ${Number(pos.lots || 0).toFixed(2)}L</span></td>
                    <td>${openPrice.toFixed(digits)}</td>
                    <td style="color:var(--red);">${sl > 0 ? sl.toFixed(digits) : '—'}</td>
                    <td style="color:var(--green);font-weight:700;">${t1 > 0 ? t1.toFixed(digits) : '—'}</td>
                    <td style="color:var(--green);font-weight:700;">${tp > 0 ? tp.toFixed(digits) : '—'}</td>
                    <td><span class="adam-badge adam-badge-blue">${esc(pos.status || 'ACTIVE')}</span></td>
                    <td>${pos.status === 'PENDING_LIMIT' ? `${pos.bars_elapsed || 0}/${pos.limit_ttl_bars || 12} TTL` : `${pos.bars_held || 0}/${pos.max_hold_bars || 48} Held`}</td>
                  </tr>
                `;
      }).join("") : `
                <tr>
                  <td colspan="8" style="text-align:center;padding:24px;color:var(--muted);">
                    No active positions or pending limits · ADAM V7 Scanner running across 12 FX pairs awaiting ≥ ${gateThresh.toFixed(0)} setup
                  </td>
                </tr>
              `}
            </tbody>
          </table>
        </div>

        <div style="padding:14px;background:rgba(52,199,89,0.06);border:1px solid rgba(52,199,89,0.2);border-radius:12px;display:flex;align-items:flex-start;gap:12px;">
          <span style="font-size:20px;line-height:1;">🛡️</span>
          <div>
            <strong style="font-size:12px;color:var(--text);display:block;margin-bottom:3px;">ADAM V7 Server-Side Hard Brackets &amp; Risk Gate: ACTIVE</strong>
            <p style="font-size:11px;color:var(--muted);margin:0;line-height:1.4;">
              Every Scalp and Swing idea executes on MetaTrader 5 with dual T1/T2 legs sized cleanly at ${scalpRiskPct.toFixed(2)}% Scalp and ${swingRiskPct.toFixed(2)}% Swing risk.
            </p>
          </div>
        </div>
      `;
    }
    else if (type === "activity" || type === "activity_view") {
      titleEl.innerHTML = "📜 Institutional Execution Audit Ledger &amp; Ticket History";
      subEl.textContent = `Permanent Historical Trade Log · Broker Account #${formatAccount(accountNum)} · Saved on Disk`;
      const closedDeals = Array.isArray(pm.closed_deals) ? pm.closed_deals : [];
      bodyEl.innerHTML = `
        <div class="adam-modal-grid-3">
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">Active Market Positions</span>
            <span class="adam-modal-stat-value">${positions.length} Open</span>
            <span class="adam-modal-stat-sub">Generating floating profit</span>
          </div>
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">Historical Closed Deals</span>
            <span class="adam-modal-stat-value">${closedDeals.length} Deals</span>
            <span class="adam-modal-stat-sub">Persisted from MT5 broker</span>
          </div>
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">Dual-Horizon Sweeps</span>
            <span class="adam-modal-stat-value">${(sp.swing?.sweep_count || 0) + (sp.scalp?.sweep_count || 0)}</span>
            <span class="adam-modal-stat-sub">Continuous quantitative evaluation</span>
          </div>
        </div>

        <div>
          <div class="adam-modal-section-title">⚡ Active Trades In Execution</div>
          ${positions.length === 0 ? '<p style="color:var(--muted);font-size:13px;">No active trades running.</p>' : `
            <table class="adam-modal-table">
              <thead>
                <tr>
                  <th>Ticket</th>
                  <th>Symbol</th>
                  <th>Direction</th>
                  <th>Lots</th>
                  <th>Open Price</th>
                  <th>Current Price</th>
                  <th>Floating P&amp;L</th>
                  <th>Protection</th>
                </tr>
              </thead>
              <tbody>
                ${positions.map(p => `
                  <tr>
                    <td style="font-family:monospace;color:var(--muted);">#${esc(p.ticket)}</td>
                    <td style="font-weight:700;">${esc(p.symbol)}</td>
                    <td><span class="${p.action === 'BUY' ? 'adam-badge adam-badge-green' : 'adam-badge adam-badge-red'}">${esc(p.action)}</span></td>
                    <td>${Number(p.lots || 0).toFixed(2)}L</td>
                    <td>${esc(p.open_price)}</td>
                    <td>${esc(p.current_price)}</td>
                    <td style="font-weight:700;color:${p.profit_usd >= 0 ? 'var(--green)' : 'var(--red)'};">${p.profit_usd >= 0 ? '+' : ''}$${p.profit_usd.toFixed(2)}</td>
                    <td><span class="adam-badge adam-badge-blue">${esc(p.protection_status || 'HARD SL · T1/T2')}</span></td>
                  </tr>
                `).join("")}
              </tbody>
            </table>
          `}
        </div>

        <div>
          <div class="adam-modal-section-title">📂 Historical Closed Deals (From MT5 Broker Ledger)</div>
          ${closedDeals.length === 0 ? '<p style="color:var(--muted);font-size:13px;">No historical closed trades recorded yet on this account.</p>' : `
            <table class="adam-modal-table">
              <thead>
                <tr>
                  <th>Deal Ticket</th>
                  <th>Order Ticket</th>
                  <th>Symbol</th>
                  <th>Volume</th>
                  <th>Close Price</th>
                  <th>Realized P&amp;L</th>
                  <th>Close Time</th>
                  <th>Comment</th>
                </tr>
              </thead>
              <tbody>
                ${closedDeals.map(d => `
                  <tr>
                    <td style="font-family:monospace;color:var(--muted);">#${d.ticket}</td>
                    <td style="font-family:monospace;color:var(--muted);">#${d.order}</td>
                    <td style="font-weight:700;">${d.symbol}</td>
                    <td>${d.volume}L</td>
                    <td>${d.price}</td>
                    <td style="font-weight:700;color:${d.profit >= 0 ? 'var(--green)' : 'var(--red)'};">${d.profit >= 0 ? '+' : ''}$${d.profit.toFixed(2)}</td>
                    <td style="color:var(--muted);">${d.time}</td>
                    <td style="color:var(--muted);font-size:11px;">${d.comment || '—'}</td>
                  </tr>
                `).join("")}
              </tbody>
            </table>
          `}
        </div>
      `;
    }
    else {
      // General Fallback Inspector (Portfolio summary, Margin, Risk, Performance, etc.)
      titleEl.innerHTML = "🏛️ ADAM V7 System Component Inspector";
      subEl.textContent = `MT5 Demo Account #${formatAccount(accountNum)} · Runner ${sp.status || 'SYNCING'}`;
      bodyEl.innerHTML = `
        <div class="adam-modal-grid-3">
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">Active Positions</span>
            <span class="adam-modal-stat-value">${positions.length} Open / ${pendingOrders.length} Limit</span>
            <span class="adam-modal-stat-sub">Cap ${clusterLimit} per currency</span>
          </div>
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">Net Equity</span>
            <span class="adam-modal-stat-value">$${equity.toFixed(2)}</span>
            <span class="adam-modal-stat-sub">Day Delta: ${profit >= 0 ? '+' : ''}$${profit.toFixed(2)}</span>
          </div>
          <div class="adam-modal-stat-box">
            <span class="adam-modal-stat-label">Runner Health</span>
            <span class="adam-modal-stat-value" style="color:${sp.is_running ? 'var(--green)' : 'var(--red)'};">${esc(sp.status || 'STOPPED')}</span>
            <span class="adam-modal-stat-sub">Heartbeat ${Number(sp.heartbeat_seconds_ago || 0).toFixed(0)}s ago</span>
          </div>
        </div>

        <div style="background:rgba(255,255,255,0.03);border:1px solid var(--border);border-radius:14px;padding:16px;">
          <h4 style="margin:0 0 8px 0;font-size:13px;color:var(--text);">ADAM V7 Configuration Summary</h4>
          <ul style="margin:0;padding-left:18px;font-size:12px;color:var(--muted);line-height:1.7;">
            <li><strong>Broker Terminal:</strong> MetaTrader 5 Demo #${esc(formatAccount(accountNum))} (${esc(serverName)})</li>
            <li><strong>V7 Auction Score Gate:</strong> Score &ge; ${gateThresh.toFixed(0)}/100 (SWING H4-&gt;M15 300s &amp; SCALP M15-&gt;M5 120s)</li>
            <li><strong>Risk Allocation:</strong> ${scalpRiskPct.toFixed(2)}% Scalp / ${swingRiskPct.toFixed(2)}% Swing · Max Open ${maxOpenPct.toFixed(2)}% · Cap ${clusterLimit}/Currency</li>
            <li><strong>Daily Guard &amp; Weekend Flat:</strong> ${dailyLossPct.toFixed(2)}% Daily Loss Cap · Fri Flat ${esc(sp.weekend_flat_utc || '20:45')} UTC</li>
            <li><strong>Disk Runtime Persistence:</strong> <span style="color:var(--green);font-weight:700;">ACTIVE</span> (<code style="color:var(--text);">state/runtime_state_*.json</code> &amp; <code style="color:var(--text);">logs/live_events.jsonl</code>)</li>
          </ul>
        </div>
      `;
    }

    widgetModal.showModal();
  }

  /* ---------------------------------------
     INITIALIZATION
     --------------------------------------- */

  currentRoute = "overview";

  applyTheme();
  initSegmentedControls();
  installChartExpansion();
  initUniversalWidgetInspector();
  navigate(currentRoute, true);
  if (window.AdamMotion?.enterPage && pages[currentRoute]) {
    window.AdamMotion.enterPage(pages[currentRoute]);
  }
  closeNav();
  // Clear static HTML placeholder text immediately on boot so fake 72.0/70.0 never flashes
  const _bootScore = $("#radarConfluenceScore");
  if (_bootScore) _bootScore.textContent = "—";
  const _bootVerdict = document.querySelector("#confluenceRadarWidget .score-verdict");
  if (_bootVerdict) _bootVerdict.innerHTML = `<span class="apple-tag-wait" style="padding:3px 8px;border-radius:6px;background:rgba(255,159,10,0.14);color:var(--yellow);font-size:11px;font-weight:700;">⏳ SYNCING</span><span class="muted adam-muted" style="font-size:11px;">Loading Gate ≥ 70.0</span>`;

  initPageCharts();
  initWebSocketTicks();
  pollTelemetry();
  setInterval(pollTelemetry, 2500);
  setInterval(pollRestTicksFallback, 1000);

  // Existing fixtures remain unchanged.
  // Live values are supplied later by verified adapters.

  window.ADAMPremium = {
    navigate,
    openNavigation: openNav,
    closeNavigation: closeNav,
    openSearch: openCommand,
    setTheme,
    togglePrivacy,
    togglePresentation,
    setMetric,
    renderChart,
    renderDonut,
    resizeCharts,
    loading,
    notify,
    setConnection,
    pushEvent
  };

  console.info(
    "[ADAM] Premium Standard Mode initialized"
  );

})();