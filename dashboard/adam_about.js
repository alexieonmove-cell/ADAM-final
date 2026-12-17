
(() => {
    "use strict";

    if (document.getElementById("aboutView")) return;

    const workspace = document.querySelector(".workspace");
    const navigation = document.getElementById("navigation");

    if (!workspace || !navigation) {
        console.error("ADAM About: layout not found.");
        return;
    }

    const icons = {
        analysis: `
            <path d="M3 3v18h18"/>
            <path d="M6 15l5-5 4 3 6-7"/>
        `,
        risk: `
            <path d="M12 3l8 3v6c0 5-5 8-8 10-3-2-8-5-8-10V6z"/>
            <path d="M9 12l2 2 4-4"/>
        `,
        transparency: `
            <path d="M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12z"/>
            <circle cx="12" cy="12" r="3"/>
        `
    };

    function icon(name) {
        return `
            <svg viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                stroke-width="1.6"
                stroke-linecap="round"
                stroke-linejoin="round"
                aria-hidden="true">
                ${icons[name]}
            </svg>
        `;
    }

    const principles = [
        {
            icon: "analysis",
            title: "Systematic intelligence",
            description:
                "Structured market analysis combines directional context, market structure and volume-derived information to evaluate potential trading opportunities."
        },
        {
            icon: "risk",
            title: "Risk-conscious execution",
            description:
                "Trading decisions pass through defined validation and rejection conditions. The methodology emphasizes selective participation rather than constant market exposure."
        },
        {
            icon: "transparency",
            title: "Operational transparency",
            description:
                "Market assessments, rejected opportunities, account activity and available execution records are organized into a traceable operational journal."
        }
    ];

    const stages = [
        [
            "01",
            "Observe",
            "Collect and organize market information."
        ],
        [
            "02",
            "Evaluate",
            "Assess opportunities using quantitative criteria."
        ],
        [
            "03",
            "Validate",
            "Check entry conditions and protective restrictions."
        ],
        [
            "04",
            "Monitor",
            "Track recorded decisions and existing positions."
        ]
    ];

    const specifications = [
        ["Platform","ADAM V7"],
        ["Methodology","Auction Market Theory (VP + TPO)"],
        ["Market coverage","12 Major FX pairs"],
        ["Market data","OANDA M1 Feed & Live MT5 Quotes"],
        ["Broker integration","MetaTrader 5 (Demo Lock)"],
        ["Cadence","Scalp 120s (M5/M15) · Swing 300s (M15/H4)"],
        ["Interface","Standard + Advanced Mode"]
    ];

    const view = document.createElement("section");

    view.id = "aboutView";
    view.className = "about-view";
    view.hidden = true;

    view.innerHTML = `

        <article class="glass ab6-hero">

            <div class="ab6-hero-content">

                <div class="ab6-eyebrow">
                    Quantitative Investing Technology
                </div>

                <h1 class="ab6-brand">ADAM.</h1>

                <div class="ab6-tagline">
                    Intelligence through discipline.
                </div>

                <p class="ab6-description">
                    A quantitative trading research platform designed
                    to evaluate financial markets through structured
                    analysis, disciplined decision-making and
                    transparent performance monitoring.
                </p>

                <span class="ab6-badge">
                    V7 · Auction Market Brain
                </span>

            </div>

        </article>

        <div class="ab6-grid">

            ${principles.map(item => `
                <article class="glass ab6-card">

                    <div class="ab6-icon">
                        ${icon(item.icon)}
                    </div>

                    <h2>${item.title}</h2>
                    <p>${item.description}</p>

                </article>
            `).join("")}

        </div>

        <article class="glass ab6-panel">

            <h2>How ADAM works</h2>

            <p class="ab6-description">
                A systematic approach to evaluating market
                opportunities and monitoring outcomes.
            </p>

            <div class="ab6-process">

                ${stages.map(([number,title,description]) => `
                    <div class="ab6-stage">

                        <div class="ab6-stage-number">
                            ${number}
                        </div>

                        <div class="ab6-stage-title">
                            ${title}
                        </div>

                        <div class="ab6-stage-description">
                            ${description}
                        </div>

                    </div>
                `).join("")}

            </div>

        </article>

        <div class="ab6-bottom">

            <article class="glass ab6-panel">

                <h2>Platform specifications</h2>

                ${specifications.map(([label,value]) => `
                    <div class="ab6-spec">
                        <span>${label}</span>
                        <strong>${value}</strong>
                    </div>
                `).join("")}

            </article>

            <article class="glass ab6-panel">

                <h2>Our philosophy</h2>

                <p class="ab6-description">
                    Markets are uncertain. A systematic approach
                    cannot eliminate that uncertainty, but it can
                    establish a consistent framework for making
                    and reviewing decisions.
                </p>

                <p class="ab6-description">
                    ADAM is being developed around three principles:
                    disciplined market participation, measurable
                    research and transparent operational records.
                </p>

                <p class="ab6-description">
                    The platform remains under development and
                    evaluation in a demonstration environment.
                    Historical research results do not establish
                    future profitability.
                </p>

            </article>

        </div>

        <footer class="ab6-footer">

            ADAM — Quantitative Investing Technology

            <br>

            Research and demonstration platform.
            Trading involves risk, including loss of capital.

        </footer>
    `;

    workspace.appendChild(view);

    function existingViews() {
        return [
            document.getElementById("overviewView") ||
                document.querySelector(".dashboard"),
            document.getElementById("portfolioView"),
            document.getElementById("marketsView"),
            document.getElementById("performanceView"),
            document.getElementById("activityView"),
            document.getElementById("monitorView")
        ].filter(Boolean);
    }

    const observer = new MutationObserver(() => {
        if (
            !view.hidden &&
            existingViews().some(page => !page.hidden)
        ) {
            view.hidden = true;
        }
    });

    existingViews().forEach(page => {
        observer.observe(page,{
            attributes:true,
            attributeFilter:["hidden"]
        });
    });

    window.addEventListener("click",event => {

        const button = event.target.closest("button");

        if (!button || !navigation.contains(button)) return;

        const name = (
            button.getAttribute("aria-label") ||
            button.textContent
        ).trim().toLowerCase();

        if (name !== "about" && name !== "about adam") return;

        event.preventDefault();
        event.stopImmediatePropagation();

        existingViews().forEach(page => {
            page.hidden = true;
        });

        view.hidden = false;

        const title = document.querySelector(".page-title");

        if (title) title.textContent = "About";

        navigation.querySelectorAll("button").forEach(item => {

            const active = item === button;

            item.classList.toggle("active",active);
            item.classList.toggle("selected",active);

            if (active) {
                item.setAttribute("aria-current","page");
            } else {
                item.removeAttribute("aria-current");
            }
        });

        workspace.scrollTop = 0;
        window.scrollTo(0,0);

    },true);

})();
