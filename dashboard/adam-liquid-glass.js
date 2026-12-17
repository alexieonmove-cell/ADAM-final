/* ===================================================
   ADAM — LIQUID GLASS INTERACTION ENGINE
   =================================================== */

(() => {

    "use strict";

    if (window.ADAMGlass) return;

    const app = document.querySelector(".app");

    if (!app) return;

    const reducedMotion = matchMedia(
        "(prefers-reduced-motion: reduce)"
    );

    const hoverCapable = matchMedia(
        "(hover: hover) and (pointer: fine)"
    );

    let activeGlass = null;
    let pendingPointer = null;
    let pointerFrame = null;
    let activeAnimations = [];

    /* ============================
       PREPARE GLASS ELEMENTS
       ============================ */

    function initializeGlass(root = app) {

        root.querySelectorAll(".glass").forEach(panel => {

            if (panel.querySelector(
                ":scope > .adam-glass-reflection"
            )) return;

            const reflection =
                document.createElement("span");

            reflection.className =
                "adam-glass-reflection";

            reflection.setAttribute(
                "aria-hidden",
                "true"
            );

            panel.appendChild(reflection);

        });
    }

    /* ============================
       MOUSE-FOLLOWING REFLECTION
       ============================ */

    function clearReflection() {

        if (activeGlass) {

            activeGlass.removeAttribute(
                "data-glass-hot"
            );
        }

        activeGlass = null;
        pendingPointer = null;
    }

    function updateReflection() {

        pointerFrame = null;

        if (!pendingPointer) return;

        const {
            panel,
            clientX,
            clientY
        } = pendingPointer;

        if (!panel.isConnected) {
            clearReflection();
            return;
        }

        if (activeGlass !== panel) {

            clearReflection();

            activeGlass = panel;

            activeGlass.dataset.glassHot = "true";
        }

        const rect =
            panel.getBoundingClientRect();

        const lx = `${clientX - rect.left}px`;
        const ly = `${clientY - rect.top}px`;
        panel.style.setProperty("--glass-x", lx);
        panel.style.setProperty("--glass-y", ly);
        panel.style.setProperty("--light-x", lx);
        panel.style.setProperty("--light-y", ly);
    }

    app.addEventListener(
        "pointermove",
        event => {

            if (!hoverCapable.matches) return;

            const panel =
                event.target.closest(".glass");

            if (!panel) {

                clearReflection();
                return;
            }

            if (reducedMotion.matches) {

                if (activeGlass !== panel) {

                    clearReflection();

                    activeGlass = panel;

                    panel.dataset.glassHot = "true";
                }

                return;
            }

            pendingPointer = {
                panel,
                clientX: event.clientX,
                clientY: event.clientY
            };

            if (pointerFrame === null) {

                pointerFrame =
                    requestAnimationFrame(
                        updateReflection
                    );
            }

        },
        { passive: true }
    );

    app.addEventListener(
        "pointerleave",
        clearReflection
    );

    window.addEventListener(
        "blur",
        clearReflection
    );

    /* ============================
       WIDGET ENTRANCE ANIMATION
       ============================ */

    function revealPage(page) {

        if (!page || page.hidden) return;

        initializeGlass(page);

        activeAnimations.forEach(animation => {

            animation.cancel();

        });

        activeAnimations = [];

        if (reducedMotion.matches) return;

        const widgets = Array.from(

            page.querySelectorAll(".glass")

        ).filter(widget => {

            return widget.getClientRects().length &&
                !widget.parentElement?.closest(".glass");

        }).slice(0, 14);

        widgets.forEach((widget, index) => {

            const animation = widget.animate(

                [
                    {
                        opacity: .65,
                        transform:
                            "translateY(14px) scale(.992)"
                    },
                    {
                        opacity: 1,
                        transform:
                            "translateY(0) scale(1)"
                    }
                ],

                {
                    duration: 420,
                    delay: Math.min(index * 32, 192),
                    fill: "backwards",
                    easing:
                        "cubic-bezier(.16,1,.3,1)"
                }
            );

            activeAnimations.push(animation);

        });
    }

    /* ============================
       INTERACTIVE SELECTION PULSE
       ============================ */

    function pulse(element) {

        if (!element || reducedMotion.matches) return;

        element.animate(

            [
                {
                    filter: "brightness(1)"
                },

                {
                    filter: "brightness(1.24)"
                },

                {
                    filter: "brightness(1)"
                }
            ],

            {
                duration: 260,
                easing: "ease-out"
            }
        );
    }

    window.addEventListener(
        "click",
        event => {

            const target = event.target.closest(
                [
                    "#navigation button",
                    ".adam-segmented button",
                    ".adam-tool",
                    ".adam-widget-action",
                    ".mk-pair",
                    ".ac5-event",
                    ".position-row"
                ].join(",")
            );

            if (!target || !app.contains(target)) {
                return;
            }

            requestAnimationFrame(() => {

                if (target.isConnected) {

                    pulse(target);
                }
            });

        },
        true
    );

    /* ============================
       LIQUID BUTTON PRESS
       ============================ */

    app.addEventListener(
        "pointerdown",
        event => {

            if (reducedMotion.matches) return;

            const button = event.target.closest(
                ".adam-tool, .adam-widget-action"
            );

            if (!button || button.disabled) return;

            button.animate(

                [
                    {
                        transform: "scale(1)"
                    },

                    {
                        transform: "scale(.96)"
                    },

                    {
                        transform: "scale(1)"
                    }
                ],

                {
                    duration: 220,
                    easing:
                        "cubic-bezier(.2,.8,.2,1)"
                }
            );

        }
    );

    /* ============================
       INITIALIZATION
       ============================ */

    initializeGlass();

    window.ADAMGlass = {
        initializeGlass,
        revealPage,
        pulse,
        clearReflection
    };

    console.info(
        "[ADAM] Obsidian Liquid Glass initialized."
    );

})();
