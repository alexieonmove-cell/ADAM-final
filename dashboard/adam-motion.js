/* ADAM — Unified Motion Engine & Chart Controller */

(() => {
    "use strict";

    if (window.AdamMotion) return;

    const reducedMotion = window.matchMedia(
        "(prefers-reduced-motion: reduce)"
    );

    const spring = "cubic-bezier(0.22, 1, 0.36, 1)";
    const metricAnimations = new WeakMap();
    const pageAnimations = new Set();

    let pointerFrame = 0;
    let pointerTarget = null;

    // Cursor-following glass reflection

    document.addEventListener("pointermove", event => {
        if (reducedMotion.matches) return;
        if (event.pointerType === "touch") return;

        const card = event.target.closest(
            ".adam-standard .adam-widget"
        );

        if (!card) return;

        pointerTarget = {
            card,
            x: event.clientX,
            y: event.clientY
        };

        if (pointerFrame) return;

        pointerFrame = requestAnimationFrame(() => {
            const target = pointerTarget;

            if (target?.card.isConnected) {
                const rect =
                    target.card.getBoundingClientRect();

                target.card.style.setProperty(
                    "--light-x",
                    `${target.x - rect.left}px`
                );

                target.card.style.setProperty(
                    "--light-y",
                    `${target.y - rect.top}px`
                );
            }

            pointerFrame = 0;
        });
    }, { passive: true });

    // Page entrance — call once after actual navigation

    function enterPage(page) {
        if (!page || reducedMotion.matches) return;

        for (const animation of pageAnimations) {
            animation.cancel();
        }

        pageAnimations.clear();

        const elements = page.querySelectorAll(
            ".adam-widget-header, .adam-widget-body, .adam-widget"
        );

        elements.forEach((element, index) => {
            const animation = element.animate([
                {
                    opacity: 0.65,
                    transform: "translateY(9px)"
                },
                {
                    opacity: 1,
                    transform: "translateY(0)"
                }
            ], {
                duration: 420,
                delay: Math.min(index * 22, 180),
                easing: spring
            });

            pageAnimations.add(animation);

            animation.finished
                .catch(() => {})
                .finally(() => {
                    pageAnimations.delete(animation);
                });
        });
    }

    // Financial value animation

    function animateMetric(
        element,
        nextValue,
        formatter = value => value.toLocaleString()
    ) {
        if (!element) return;

        const previous = metricAnimations.get(element);

        if (previous) {
            cancelAnimationFrame(previous.frame);
        }

        if (
            typeof nextValue !== "number" ||
            !Number.isFinite(nextValue)
        ) {
            metricAnimations.delete(element);
            delete element.dataset.motionValue;
            element.textContent = "—";
            return;
        }

        const current = Number(
            element.dataset.motionValue
        );

        if (
            reducedMotion.matches ||
            !Number.isFinite(current)
        ) {
            element.textContent = formatter(nextValue);
            element.dataset.motionValue = nextValue;
            return;
        }

        if (current === nextValue) return;

        const start = performance.now();
        const duration = 500;

        const tick = now => {
            if (!element.isConnected) return;

            const progress = Math.min(
                (now - start) / duration,
                1
            );

            const eased =
                1 - Math.pow(1 - progress, 3);

            const value =
                current + (nextValue - current) * eased;

            element.textContent = formatter(value);
            element.dataset.motionValue = value;

            if (progress < 1) {
                const frame = requestAnimationFrame(tick);

                metricAnimations.set(element, { frame });
            } else {
                element.textContent =
                    formatter(nextValue);

                element.dataset.motionValue = nextValue;
                metricAnimations.delete(element);
            }
        };

        const frame = requestAnimationFrame(tick);

        metricAnimations.set(element, { frame });
    }

    // Small highlight after meaningful updates

    function highlight(element) {
        if (!element || reducedMotion.matches) return;

        element.animate([
            {
                backgroundColor:
                    "rgba(89,156,255,0.16)"
            },
            {
                backgroundColor:
                    "rgba(89,156,255,0)"
            }
        ], {
            duration: 650,
            easing: spring
        });
    }

    // ADAM Canonical Chart Lifecycle Methods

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

    window.updateAdamChart = updateAdamChart;
    window.attachChartResize = attachChartResize;

    window.AdamMotion = {
        enterPage,
        animateMetric,
        highlight,
        updateAdamChart,
        attachChartResize
    };
})();
