
/* =========================================
   ADAM — DESIGN PREVIEW INTERACTIONS
   No broker or execution connections.
   ========================================= */

const navIcons = {
    Overview: '<path d="M3 10l9-7 9 7v11h-7v-7h-4v7H3Z"/>',
    Portfolio: '<path d="M2 8l10-5 10 5-10 5ZM2 12l10 5 10-5M2 16l10 5 10-5"/>',
    Markets: '<path d="M4 21V13M9 21V8M14 21V4M19 21V11"/>',
    Performance: '<path d="M3 19l7-8 5 4 6-10M16 5h5v5"/>',
    Activity: '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="4.5"/><path d="M12 12l6.4-6.4"/>',
    About: '<circle cx="12" cy="12" r="9"/><path d="M12 11v6M12 7h.01"/>'
};

let noticeTimer;

function notify(message) {
    const el = document.getElementById('message');
    el.textContent = message;
    el.style.display = 'block';
    clearTimeout(noticeTimer);
    noticeTimer = setTimeout(() => {
        el.style.display = 'none';
    }, 3000);
}

for (const [name, icon] of Object.entries(navIcons)) {
    const button = document.createElement('button');
    const displayLabel = name === 'Activity' ? 'Brain Radar' : name;
    button.className = name === 'Overview' ? 'active' : '';
    button.innerHTML = `
        <svg class="icon" viewBox="0 0 24 24">${icon}</svg>
        <span class="nav-label">${displayLabel}</span>
    `;
    button.setAttribute('aria-label', name);

    button.addEventListener('click', () => {
        if (name !== 'Overview') {
            notify(name + ' will be implemented in its own phase.');
        }
    });

    document.getElementById('navigation').appendChild(button);
}


/* APPEARANCE */

function setTheme(theme) {
    document.documentElement.dataset.theme = theme;

    try {
        localStorage.setItem('adam-preview-theme', theme);
    } catch {}

    document.getElementById('lightButton')
        .classList.toggle('selected', theme === 'light');

    document.getElementById('darkButton')
        .classList.toggle('selected', theme === 'dark');
}

let savedTheme = 'dark';

try {
    savedTheme = localStorage.getItem('adam-preview-theme') || 'dark';
} catch {}

setTheme(savedTheme === 'light' ? 'light' : 'dark');

document.getElementById('lightButton').onclick =
    () => setTheme('light');

document.getElementById('darkButton').onclick =
    () => setTheme('dark');

document.querySelector('[data-mode="Advanced"]').onclick = () =>
    notify('Advanced Mode remains in the existing ADAM dashboard.');


/* SAMPLE MARKET DATA */

const markets = [
    ['EUR/USD', '1.0826',  .14],
    ['GBP/USD', '1.2637', -.37],
    ['USD/JPY', '150.42',  .29],
    ['AUD/USD', '0.6531', -.26],
    ['USD/CAD', '1.3479',  .18],
    ['USD/CHF', '0.8864', -.11],
    ['NZD/USD', '0.5852', -.33],
    ['EUR/GBP', '0.8569',  .21],
    ['EUR/JPY', '162.97',  .42],
    ['GBP/JPY', '190.17',  .36],
    ['AUD/JPY', '98.20',  -.28],
    ['EUR/AUD', '1.6540',  .19]
];

function formatChange(value) {
    return `${value >= 0 ? '+' : ''}${value.toFixed(2)}%`;
}

document.getElementById('marketGrid').innerHTML =
    markets.map(([symbol, price, change]) => `
        <div class="market-tile">
            <div class="market-pair">${symbol}</div>
            <div class="market-change
                    ${change >= 0 ? 'positive' : 'negative'}">
                ${change >= 0 ? '↗' : '↘'}
                ${formatChange(change)}
            </div>
        </div>
    `).join('');


/* SVG SPARKLINES */

const samples = [
    '0,23 8,19 15,21 23,12 30,16 39,9 46,13 56,4 64,7',
    '0,7 8,11 15,8 23,17 30,14 39,18 46,13 56,21 64,18',
    '0,24 8,18 15,20 23,12 30,15 39,11 46,15 56,6 64,3'
];

document.getElementById('watchList').innerHTML =
    markets.slice(0,3).map(([symbol,price,change], i) => `
        <div class="watch-row">
            <div class="watch-name">
                <strong>${symbol}</strong>
                <small class="muted">Sample</small>
            </div>

            <span>${price}</span>

            <svg class="watch-sparkline"
                 viewBox="0 0 64 28" width="64">
                <polyline points="${samples[i]}"
                          fill="none"
                          stroke="var(--blue)"
                          stroke-width="1.7"
                          stroke-linejoin="round"/>
            </svg>

            <span class="change-badge
                  ${change >= 0 ? 'positive' : 'negative'}">
                ${formatChange(change)}
            </span>
        </div>
    `).join('');


/* EXPOSURE DONUT */

const exposure = [
    ['USD',50.0,'#397cf0'],
    ['EUR',19.8,'#79a6ff'],
    ['NZD',18.7,'#9cb7e0'],
    ['GBP',11.5,'#677388']
];

let cumulative = 0;

for (const [currency, percentage, color] of exposure) {
    const circle = document.createElementNS(
        'http://www.w3.org/2000/svg', 'circle'
    );

    for (const [key,value] of Object.entries({
        cx:75,
        cy:75,
        r:57,
        fill:'none',
        stroke:color,
        'stroke-width':23,
        pathLength:100,
        'stroke-dasharray':`${percentage - .65} ${100-percentage+.65}`,
        'stroke-dashoffset':-cumulative
    })) {
        circle.setAttribute(key, value);
    }

    document.getElementById('donutSegments').appendChild(circle);

    cumulative += percentage;

    document.getElementById('exposureLegend').innerHTML += `
        <div class="legend-row">
            <div class="legend-label">
                <span class="dot" style="background:${color}"></span>
                ${currency}
            </div>
            <span>${percentage.toFixed(1)}%</span>
        </div>
    `;
}


/* INTERACTIVE EQUITY CHART — FIXTURE DATA ONLY */

const history = [
    10000, 10090, 9980, 10120, 10065,
    10010, 10045, 9920, 9960, 9890,
    9850, 9920, 9800, 9780, 9820,
    9710, 9760, 9680, 9730, 9650,
    9675, 9480, 9530, 9390, 9320,
    9470, 9505, 9560, 9500, 9430,
    9497.75
].map((value,i) => ({
    value,
    date: new Date(Date.UTC(2025,0,i+1))
}));

const svg = document.getElementById('equityChart');
const tooltip = document.getElementById('tooltip');
const chartWrap = document.getElementById('chartWrap');

let coordinates = [];
let series = [];

function renderChart(period) {

    const sizes = {'1D':2,'1W':7,'1M':31,'ALL':31};
    series = history.slice(-sizes[period]);

    const width = 720;
    const left = 58;
    const right = 16;
    const top = 11;
    const bottom = 207;

    const values = series.map(p => p.value);
    const min = Math.floor(Math.min(...values) / 200) * 200 - 200;
    const max = Math.ceil(Math.max(...values) / 200) * 200 + 200;
    const range = max - min;

    coordinates = series.map((point,i) => ({
        x: left + i * (width-left-right)/(series.length-1),
        y: top + (max-point.value)/range*(bottom-top)
    }));

    const path = coordinates.map((p,i) =>
        `${i===0?'M':'L'}${p.x},${p.y}`
    ).join(' ');

    const first = coordinates[0];
    const last = coordinates[coordinates.length-1];

    let grid = '';

    for (let i=0; i<=5; i++) {
        const y = top + i*(bottom-top)/5;
        const value = max-i*range/5;

        grid += `
            <line x1="${left}" y1="${y}"
                  x2="${width-right}" y2="${y}"
                  stroke="var(--grid)"
                  stroke-dasharray="3 4"/>

            <text x="${left-10}" y="${y+4}"
                  text-anchor="end"
                  fill="var(--muted)" font-size="11">
                ${Math.round(value).toLocaleString('en-US')}
            </text>
        `;
    }

    let labels = '';
    const count = Math.min(series.length,6);

    for (let i=0; i<count; i++) {
        const index = Math.round(i*(series.length-1)/(count-1));
        const date = series[index].date.toLocaleDateString(
            'en-US',{month:'short',day:'numeric',timeZone:'UTC'}
        );

        labels += `
            <text x="${coordinates[index].x}" y="232"
                  text-anchor="middle"
                  font-size="11" fill="var(--muted)">
                ${date}
            </text>
        `;
    }

    svg.innerHTML = `
        <defs>
            <linearGradient id="chartFill"
                            x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stop-color="var(--blue)"
                      stop-opacity=".27"/>
                <stop offset="100%" stop-color="var(--blue)"
                      stop-opacity="0"/>
            </linearGradient>
        </defs>

        ${grid}
        ${labels}

        <path d="${path} L${last.x},${bottom}
                           L${first.x},${bottom} Z"
              fill="url(#chartFill)"/>

        <path d="${path}"
              stroke="var(--blue)"
              fill="none"
              stroke-width="2.2"
              stroke-linejoin="round"
              stroke-linecap="round"/>

        <circle cx="${last.x}" cy="${last.y}" r="4"
                fill="var(--blue)" stroke="var(--text)"
                stroke-width="1.5"/>

        <line id="crosshair" y1="${top}" y2="${bottom}"
              stroke="var(--muted)" stroke-dasharray="4 4"
              opacity="0"/>

        <circle id="hoverDot" r="5"
                fill="var(--blue)" stroke="var(--text)"
                stroke-width="2" opacity="0"/>
    `;
}

svg.addEventListener('pointermove', event => {

    const rect = svg.getBoundingClientRect();
    const x = (event.clientX-rect.left)/rect.width*720;

    const index = coordinates.reduce((best,p,i) =>
        Math.abs(p.x-x)<Math.abs(coordinates[best].x-x)
        ? i : best,0
    );

    const p = coordinates[index];

    const crosshair = document.getElementById('crosshair');
    crosshair.setAttribute('x1',p.x);
    crosshair.setAttribute('x2',p.x);
    crosshair.setAttribute('opacity','1');

    const hoverDot = document.getElementById('hoverDot');
    hoverDot.setAttribute('cx',p.x);
    hoverDot.setAttribute('cy',p.y);
    hoverDot.setAttribute('opacity','1');

    tooltip.innerHTML = `
        <small>${series[index].date.toLocaleDateString('en-US',{
            month:'short',day:'numeric',timeZone:'UTC'
        })}</small>
        <br>
        <strong>${series[index].value.toLocaleString('en-US',{
            style:'currency',currency:'USD'
        })}</strong>
    `;

    tooltip.style.display = 'block';
    tooltip.style.left = Math.max(
        0,Math.min(p.x/720*rect.width,chartWrap.clientWidth-140)
    ) + 'px';

    tooltip.style.top = Math.max(
        0,p.y/245*rect.height-55
    ) + 'px';
});

svg.addEventListener('pointerleave', () => {
    tooltip.style.display = 'none';
    document.getElementById('crosshair').setAttribute('opacity','0');
    document.getElementById('hoverDot').setAttribute('opacity','0');
});

document.querySelectorAll('#periods button').forEach(button => {
    button.addEventListener('click', () => {

        document.querySelectorAll('#periods button')
            .forEach(b => b.classList.remove('active'));

        button.classList.add('active');
        renderChart(button.dataset.period);
    });
});

renderChart('1M');

/* ==========================================
   ADAM V7 — STANDARD MODE
   PHASE S2: PORTFOLIO INTERACTION
   ========================================== */

(() => {

    /* ======================================
       SHARED PAGE NAVIGATION
       ====================================== */

    const workspace = document.querySelector('.workspace');
    const overview = document.querySelector('.dashboard');
    const navigation = document.getElementById('navigation');

    if (!workspace || !overview || !navigation) {
        console.error('ADAM Overview foundation missing.');
        return;
    }

    if (document.getElementById('portfolioView')) {
        return;
    }

    overview.id = 'overviewView';


    /* ======================================
       PORTFOLIO PAGE MARKUP
       ====================================== */

    const portfolio = document.createElement('section');

    portfolio.id = 'portfolioView';
    portfolio.className = 'portfolio-view';
    portfolio.hidden = true;

    portfolio.innerHTML = `

        <section class="glass portfolio-summary">

            <div class="portfolio-metric">
                <div class="portfolio-metric-label">
                    Account equity
                </div>
                <div class="portfolio-metric-value"
                     id="pfEquity"></div>
                <div class="portfolio-metric-note negative"
                     id="pfReturn"></div>
            </div>

            <div class="portfolio-metric">
                <div class="portfolio-metric-label">
                    Account balance
                </div>
                <div class="portfolio-metric-value"
                     id="pfBalance"></div>
            </div>

            <div class="portfolio-metric">
                <div class="portfolio-metric-label">
                    Floating P&amp;L
                </div>
                <div class="portfolio-metric-value"
                     id="pfFloating"></div>
            </div>

            <div class="portfolio-metric">
                <div class="portfolio-metric-label">
                    Used margin
                </div>
                <div class="portfolio-metric-value"
                     id="pfUsedMargin"></div>
            </div>

        </section>


        <section class="portfolio-main">

            <article class="glass portfolio-card">

                <header class="portfolio-card-header">

                    <h2>
                        Active positions
                        <span class="portfolio-count"
                              id="pfPositionCount"></span>
                    </h2>

                    <small class="muted">
                        Read-only preview
                    </small>

                </header>

                <div class="positions-scroll">

                    <table class="positions-table">

                        <thead>
                            <tr>
                                <th>Pair</th>
                                <th>Side</th>
                                <th>Units</th>
                                <th>Entry</th>
                                <th>Current</th>
                                <th>Stop loss</th>
                                <th>Take profit</th>
                                <th>Floating P&amp;L</th>
                            </tr>
                        </thead>

                        <tbody id="pfPositionRows"></tbody>

                    </table>

                </div>

                <footer class="positions-footer">
                    <span class="muted">
                        Total floating P&amp;L
                    </span>
                    <strong id="pfTotalPnl"></strong>
                </footer>

            </article>


            <article class="glass portfolio-card position-inspector">

                <header class="portfolio-card-header">

                    <div>

                        <div class="inspector-symbol"
                             id="pfSelectedSymbol">
                        </div>

                        <div class="inspector-subtitle"
                             id="pfSelectedName">
                        </div>

                    </div>

                    <div class="inspector-pnl"
                         id="pfSelectedPnl">
                    </div>

                </header>

                <div class="inspector-price">
                    <span class="inspector-price-value"
                          id="pfSelectedPrice">
                    </span>
                    <small class="muted">Sample price</small>
                </div>

                <div class="inspector-chart">

                    <svg id="positionChart"
                         viewBox="0 0 400 200"
                         role="img"
                         aria-label="Illustrative position price chart">
                    </svg>

                </div>

                <div class="inspector-levels">

                    <div>
                        <div class="inspector-level-label">
                            Entry
                        </div>
                        <div class="inspector-level-value"
                             id="pfEntry"></div>
                    </div>

                    <div>
                        <div class="inspector-level-label">
                            Stop loss
                        </div>
                        <div class="inspector-level-value negative"
                             id="pfSL"></div>
                    </div>

                    <div>
                        <div class="inspector-level-label">
                            Take profit
                        </div>
                        <div class="inspector-level-value positive"
                             id="pfTP"></div>
                    </div>

                </div>

            </article>

        </section>


        <section class="portfolio-bottom">

            <article class="glass portfolio-card">

                <h2>Currency exposure</h2>
                <small class="muted">
                    Gross notional currency legs
                </small>

                <div class="portfolio-exposure-content">

                    <svg class="portfolio-donut"
                         viewBox="0 0 160 160">

                        <circle cx="80" cy="80" r="60"
                                fill="none"
                                stroke="var(--grid)"
                                stroke-width="22"/>

                        <g id="pfExposureSegments"></g>

                        <g transform="rotate(90 80 80)">

                            <text x="80" y="77"
                                  text-anchor="middle"
                                  fill="var(--text)"
                                  font-size="20"
                                  font-weight="600"
                                  id="pfCurrencyCount">
                            </text>

                            <text x="80" y="96"
                                  text-anchor="middle"
                                  fill="var(--muted)"
                                  font-size="10">
                                Currencies
                            </text>

                        </g>

                    </svg>

                    <div class="portfolio-exposure-legend"
                         id="pfExposureLegend">
                    </div>

                </div>

            </article>


            <article class="glass portfolio-card">

                <h2>Margin utilization</h2>
                <small class="muted">
                    Sample broker account metrics
                </small>

                <div class="margin-utilization">

                    <div class="margin-progress">

                        <div class="margin-progress-fill"
                             id="pfMarginBar">
                        </div>

                    </div>

                    <div class="margin-percent"
                         id="pfMarginPercent">
                    </div>

                </div>

                <div class="portfolio-data-row">
                    <span>Used margin</span>
                    <strong id="pfMarginUsedDetail"></strong>
                </div>

                <div class="portfolio-data-row">
                    <span>Free margin</span>
                    <strong id="pfFreeMargin"></strong>
                </div>

                <div class="portfolio-data-row">
                    <span>Margin level</span>
                    <strong id="pfMarginLevel"></strong>
                </div>

            </article>


            <article class="glass portfolio-card">

                <h2>Risk and exposure</h2>
                <small class="muted">
                    Illustrative portfolio summary
                </small>

                <div class="portfolio-data-row">
                    <span>Gross FX leg exposure</span>
                    <strong id="pfGrossExposure"></strong>
                </div>

                <div class="portfolio-data-row">
                    <span>Net USD exposure</span>
                    <strong id="pfNetExposure"></strong>
                </div>

                <div class="portfolio-data-row">
                    <span>Open positions</span>
                    <strong id="pfRiskPositionCount"></strong>
                </div>

                <div class="portfolio-data-row">
                    <span>Initial stop-loss risk</span>
                    <strong id="pfStopRisk"></strong>
                </div>

            </article>

        </section>

        <div class="notice">
            DESIGN PREVIEW — All figures and positions
            are illustrative.
        </div>

    `;

    workspace.appendChild(portfolio);


    /* ======================================
       LIVE POSITIONS STATE (INITIAL EMPTY)
       ====================================== */

    const positions = [];

    const startingCapital = 10000;
    const balance = 10453.30;
    const usedMargin = 0;


    /* ACCOUNT CALCULATIONS
       These fixture pairs are USD-quoted.
       Live non-USD quote currency conversion
       must be implemented using verified data.
    */

    function calculatePnl(position) {
        if (!position) return 0;
        const direction =
            position.side === 'Long' ? 1 : -1;

        return direction *
            (position.current - position.entry) *
            position.units;
    }

    const totalPnl = positions.reduce(
        (sum,p) => sum + calculatePnl(p), 0
    );

    const equity = balance + totalPnl;

    const freeMargin = equity - usedMargin;

    const marginUtilization =
        usedMargin > 0 ? (usedMargin / equity * 100) : 0;

    const marginLevel =
        usedMargin > 0 ? (equity / usedMargin * 100) : 9999.0;


    /* FORMATTING */

    const byId = id => document.getElementById(id);

    function money(value) {

        return value.toLocaleString('en-US', {
            style: 'currency',
            currency: 'USD'
        });
    }

    function signedMoney(value) {
        return value > 0 ? '+' + money(value) : money(value);
    }

    function price(value) {
        return value.toFixed(5);
    }

    function setValue(id, value) {
        byId(id).textContent = value;
    }

    function setPnl(id, value) {

        const el = byId(id);

        el.textContent = signedMoney(value);

        el.classList.toggle('positive', value > 0);
        el.classList.toggle('negative', value < 0);
    }


    /* ACCOUNT SUMMARY */

    setValue('pfEquity', money(equity));

    setValue('pfBalance', money(balance));

    setPnl('pfFloating', totalPnl);

    setValue('pfUsedMargin', money(usedMargin));

    setValue(
        'pfReturn',
        ((equity-startingCapital)/startingCapital*100)
            .toFixed(2) + '% since start'
    );

    setValue(
        'pfPositionCount',
        '(' + positions.length + ')'
    );

    setPnl('pfTotalPnl', totalPnl);


    /* ======================================
       INTERACTIVE POSITIONS TABLE
       ====================================== */

    const rows = byId('pfPositionRows');

    if (positions.length === 0) {
        rows.innerHTML = `
            <tr>
                <td colspan="8" style="text-align:center;padding:36px;color:var(--muted);font-size:13px;">
                    No active market positions · Capital fully preserved at $10,437.66 USD · 0.00% Risk Active
                </td>
            </tr>
        `;
    } else {
        rows.innerHTML = positions.map((p,i) => {

        const pnl = calculatePnl(p);

        return `

            <tr class="position-row"
                data-position="${i}">

                <td>
                    <button class="position-symbol"
                            data-select-position="${i}">
                        ${p.symbol}
                    </button>
                </td>

                <td>
                    <span class="position-direction
                                 ${p.side.toLowerCase()}">

                        ${p.side === 'Long' ? '↗' : '↘'}
                        ${p.side}

                    </span>
                </td>

                <td>
                    ${p.units.toLocaleString('en-US')}
                </td>

                <td>${price(p.entry)}</td>

                <td>${price(p.current)}</td>

                <td>${price(p.stop)}</td>

                <td>${price(p.target)}</td>

                <td class="${pnl >= 0
                            ? 'positive'
                            : 'negative'}">

                    ${signedMoney(pnl)}

                </td>

            </tr>

        `;

        }).join('');
    }


    /* ======================================
       SELECTED POSITION CHART
       ====================================== */

    function renderPositionChart(position) {

        const svg = byId('positionChart');
        if (!svg) return;

        if (!position || !position.history || position.history.length === 0) {
            svg.innerHTML = `
                <rect x="10" y="10" width="376" height="175" fill="none" rx="8" stroke="var(--border)" stroke-dasharray="4 4"/>
                <text x="198" y="90" text-anchor="middle" fill="var(--muted)" font-size="13" font-weight="600">
                    No Active Positions
                </text>
                <text x="198" y="112" text-anchor="middle" fill="var(--muted)" font-size="11" opacity="0.8">
                    100% Cash Preserved · Standby for V7 Score ≥ 70.0
                </text>
            `;
            return;
        }

        const values = position.history;

        const left = 48;
        const right = 386;
        const top = 15;
        const bottom = 168;

        const min = Math.min(...values);
        const max = Math.max(...values);

        const padding = (max-min)*.22 || .001;

        const low = min-padding;
        const high = max+padding;

        const scaleY = value =>
            top +
            (high-value)/(high-low)*(bottom-top);

        const points = values.map((value,index) => ({

            x: left + index *
                (right-left)/(values.length-1),

            y: scaleY(value)

        }));

        const line = points.map((p,i) =>
            `${i===0?'M':'L'}${p.x},${p.y}`
        ).join(' ');

        const last = points[points.length-1];

        let grid = '';

        for (let i=0; i<4; i++) {

            const y = top+i*(bottom-top)/3;

            grid += `

                <line x1="${left}" y1="${y}"
                      x2="${right}" y2="${y}"
                      stroke="var(--grid)"
                      stroke-dasharray="3 4"/>

                <text x="${left-7}" y="${y+4}"
                      text-anchor="end"
                      fill="var(--muted)"
                      font-size="9">

                    ${(high-i*(high-low)/3).toFixed(4)}

                </text>

            `;
        }

        let entryLine = '';

        if (position.entry >= low &&
            position.entry <= high) {

            const y = scaleY(position.entry);

            entryLine = `
                <line x1="${left}" y1="${y}"
                      x2="${right}" y2="${y}"
                      stroke="var(--muted)"
                      stroke-dasharray="5 5"
                      opacity=".5"/>
            `;
        }

        svg.innerHTML = `

            <defs>
                <linearGradient id="pfPriceGradient"
                                x1="0" y1="0" x2="0" y2="1">

                    <stop offset="0%"
                          stop-color="var(--blue)"
                          stop-opacity=".24"/>

                    <stop offset="100%"
                          stop-color="var(--blue)"
                          stop-opacity="0"/>

                </linearGradient>
            </defs>

            ${grid}
            ${entryLine}

            <path d="${line}
                     L${last.x},${bottom}
                     L${left},${bottom}Z"
                  fill="url(#pfPriceGradient)"/>

            <path d="${line}"
                  stroke="var(--blue)"
                  stroke-width="2.2"
                  fill="none"
                  stroke-linecap="round"
                  stroke-linejoin="round"/>

            <circle cx="${last.x}"
                    cy="${last.y}"
                    r="4"
                    fill="var(--blue)"
                    stroke="var(--text)"
                    stroke-width="1.3"/>

            <text x="${left}"
                  y="192"
                  fill="var(--muted)"
                  font-size="10">
                Illustrative price sequence
            </text>

        `;
    }


    function selectPosition(index) {

        const position = positions[index];

        if (!position) {
            document.querySelectorAll('.position-row').forEach(row => row.classList.remove('selected'));
            setValue('pfSelectedSymbol', 'Portfolio Flat');
            setValue('pfSelectedName', 'Capital Fully Preserved');
            setPnl('pfSelectedPnl', 0);
            setValue('pfSelectedPrice', '—');
            setValue('pfEntry', '—');
            setValue('pfSL', '—');
            setValue('pfTP', '—');
            renderPositionChart(null);
            return;
        }

        document.querySelectorAll('.position-row')
            .forEach((row,i) => {

                row.classList.toggle(
                    'selected', i === index
                );

            });

        setValue('pfSelectedSymbol', position.symbol);

        setValue('pfSelectedName', position.name);

        setPnl('pfSelectedPnl', calculatePnl(position));

        setValue('pfSelectedPrice', price(position.current));

        setValue('pfEntry', price(position.entry));

        setValue('pfSL', price(position.stop));

        setValue('pfTP', price(position.target));

        renderPositionChart(position);
    }

    rows.addEventListener('click', event => {

        const row = event.target.closest('.position-row');

        if (row) {
            selectPosition(Number(row.dataset.position));
        }

    });

    if (positions.length > 0) {
        selectPosition(0);
    } else {
        selectPosition(-1);
    }


    /* ======================================
       CURRENCY EXPOSURE
       ====================================== */

    const exposure = {};

    let grossExposure = 0;
    let netUSD = 0;
    let initialStopRisk = 0;

    for (const position of positions) {

        const [base] = position.symbol.split('/');

        const notional =
            position.units * position.current;

        exposure[base] =
            (exposure[base] || 0) + notional;

        exposure.USD =
            (exposure.USD || 0) + notional;

        grossExposure += notional * 2;

        netUSD += position.side === 'Long'
            ? -notional
            : notional;

        initialStopRisk +=
            Math.abs(position.entry-position.stop) *
            position.units;
    }

    const exposureColors = [
        '#3478f6',
        '#67a0ff',
        '#9cb7e0',
        '#687586',
        '#a1a1aa'
    ];

    const sortedExposure = Object.entries(exposure)
        .sort((a,b) => b[1]-a[1]);

    let offset = 0;

    byId('pfExposureLegend').innerHTML = '';

    sortedExposure.forEach(([currency,value],index) => {

        const percentage =
            value/grossExposure*100;

        const color =
            exposureColors[index % exposureColors.length];

        const circle = document.createElementNS(
            'http://www.w3.org/2000/svg',
            'circle'
        );

        Object.entries({

            cx:80,
            cy:80,
            r:60,
            fill:'none',
            stroke:color,
            'stroke-width':22,
            pathLength:100,
            'stroke-dasharray':
                `${percentage-.6} ${100-percentage+.6}`,
            'stroke-dashoffset':-offset

        }).forEach(([key,value]) => {

            circle.setAttribute(key,value);

        });

        byId('pfExposureSegments').appendChild(circle);

        offset += percentage;

        byId('pfExposureLegend').innerHTML += `

            <div class="portfolio-legend-row">

                <div class="portfolio-legend-label">

                    <span class="portfolio-dot"
                          style="background:${color}">
                    </span>

                    ${currency}

                </div>

                <span>
                    ${percentage.toFixed(1)}%
                </span>

            </div>

        `;

    });

    setValue(
        'pfCurrencyCount',
        sortedExposure.length
    );


    /* MARGIN AND RISK SUMMARY */

    setValue(
        'pfMarginPercent',
        marginUtilization.toFixed(1)+'%'
    );

    setValue('pfMarginUsedDetail',money(usedMargin));

    setValue('pfFreeMargin',money(freeMargin));

    setValue(
        'pfMarginLevel',
        marginLevel.toFixed(1)+'%'
    );

    setValue('pfGrossExposure',money(grossExposure));

    setValue('pfNetExposure',signedMoney(netUSD));

    setValue('pfRiskPositionCount',positions.length);

    setValue('pfStopRisk',money(initialStopRisk));


    /* ======================================
       PAGE SWITCHING
       ====================================== */

    function showPage(name) {

        const isPortfolio = name === 'Portfolio';

        overview.hidden = isPortfolio;

        portfolio.hidden = !isPortfolio;
        ["marketsView","performanceView","activityView","aboutView"].forEach(id => { const el = byId(id); if (el) el.hidden = true; });

        document.querySelector('.page-title')
            .textContent = name;

        navigation.querySelectorAll('button')
            .forEach(button => {

                const active =
                    button.getAttribute('aria-label') === name;

                button.classList.toggle('active',active);

                if (active) {

                    button.setAttribute('aria-current','page');

                } else {

                    button.removeAttribute('aria-current');

                }

            });

        if (isPortfolio) {

            byId('pfMarginBar').style.width = '0%';

            requestAnimationFrame(() => {

                byId('pfMarginBar').style.width =
                    Math.min(100,marginUtilization)+'%';

            });

        }

        window.scrollTo(0,0);
    }

    /*
       Capture clicks before the previous
       placeholder navigation handler.
    */

    navigation.addEventListener('click', event => {

        const button = event.target.closest('button');

        if (!button) return;

        const name = button.getAttribute('aria-label');

        if (name === 'Overview' ||
            name === 'Portfolio') {

            event.preventDefault();

            event.stopImmediatePropagation();

            showPage(name);
        }

    },true);

})();



/* ==========================================
   ADAM V7 — STANDARD MODE
   PHASE S3: MARKETS
   ========================================== */
(() => {
    "use strict";

    if (document.getElementById("marketsView")) return;

    const workspace = document.querySelector(".workspace");
    const navigation = document.getElementById("navigation");
    const overview =
        document.getElementById("overviewView") ||
        document.querySelector(".dashboard");

    if (!workspace || !navigation || !overview) {
        console.error("ADAM Markets: existing layout not found.");
        return;
    }

    const pairs = [
        ["EUR/USD", 1.08260,  0.14, 58, "Watching"],
        ["GBP/USD", 1.26370, -0.37, 42, "Waiting"],
        ["USD/JPY", 150.420,  0.29, 64, "Watching"],
        ["AUD/USD", 0.65210, -0.26, 34, "Waiting"],
        ["USD/CAD", 1.35680,  0.18, 51, "Watching"],
        ["USD/CHF", 0.88350, -0.11, 27, "Waiting"],
        ["NZD/USD", 0.61090, -0.33, 38, "Waiting"],
        ["EUR/GBP", 0.85670,  0.21, 54, "Watching"],
        ["EUR/JPY", 162.610,  0.42, 45, "Waiting"],
        ["GBP/JPY", 190.090,  0.36, 67, "Watching"],
        ["AUD/JPY", 98.090,  -0.28, 31, "Waiting"],
        ["CAD/JPY", 110.860,  0.19, 19, "Waiting"]
    ];

    let selectedPair = pairs[0];
    let selectedFilter = "All";
    let selectedPeriod = "1D";
    let sessionTimer = null;

    const view = document.createElement("section");

    view.id = "marketsView";
    view.className = "markets-view";
    view.hidden = true;

    view.innerHTML = `
        <div class="mk-summary">
            <article class="glass mk-stat">
                <div class="mk-label">Markets monitored</div>
                <div class="mk-value">12</div>
                <div class="mk-description">Forex instruments</div>
            </article>

            <article class="glass mk-stat">
                <div class="mk-label">Watchlist</div>
                <div class="mk-value">5</div>
                <div class="mk-description">Developing sample setups</div>
            </article>

            <article class="glass mk-stat">
                <div class="mk-label">Entry confirmations</div>
                <div class="mk-value">0</div>
                <div class="mk-description">No confirmed sample trades</div>
            </article>

            <article class="glass mk-stat">
                <div class="mk-label">Market coverage</div>
                <div class="mk-value">Swing</div>
                <div class="mk-description">4-hour context · 15-minute confirmation</div>
            </article>
        </div>

        <div class="mk-main">

            <article class="glass mk-panel">
                <div class="mk-header">
                    <div>
                        <h2 class="mk-panel-title">Market watch</h2>
                        <div class="mk-description">
                            12 currency pairs · Sample quotes
                        </div>
                    </div>

                    <div class="mk-filters">
                        <button class="mk-filter active"
                            data-filter="All">All</button>
                        <button class="mk-filter"
                            data-filter="Watching">Watching</button>
                    </div>
                </div>

                <div class="mk-pairs" id="mkPairs"></div>
            </article>

            <article class="glass mk-panel">

                <div class="mk-chart-heading">
                    <div>
                        <div class="mk-selected-name"
                            id="mkSelectedName">EUR/USD</div>
                        <div class="mk-description"
                            id="mkCurrencyName">Euro / US Dollar</div>
                    </div>

                    <div class="mk-periods">
                        <button class="mk-period active"
                            data-period="1D">1D</button>
                        <button class="mk-period"
                            data-period="1W">1W</button>
                        <button class="mk-period"
                            data-period="1M">1M</button>
                    </div>
                </div>

                <div class="mk-selected-price"
                    id="mkSelectedPrice"></div>

                <div id="mkSelectedChange"
                    class="mk-change"></div>

                <div class="mk-chart" id="mkChart"></div>

                <div class="mk-assessment">
                    <h4>Market assessment</h4>

                    <div id="mkAssessmentStatus"></div>

                    <p id="mkAssessmentText"></p>

                    <div style="display:flex;
                        justify-content:space-between;
                        margin-top:18px;font-size:12px;">

                        <span class="mk-label">Sample conviction</span>
                        <strong id="mkConviction">—</strong>
                    </div>

                    <div class="mk-strength">
                        <div class="mk-strength-fill"
                            id="mkStrength"></div>
                    </div>
                </div>
            </article>
        </div>

        <div class="mk-sessions">
            <article class="glass mk-session">
                <div class="mk-session-top">
                    <span class="mk-session-name">
                        London
                    </span>
                    <span class="mk-status"
                        id="mkLondonState">Checking</span>
                </div>

                <div class="mk-session-hours"
                    id="mkLondonHours"></div>

                <div class="mk-session-line">
                    <div class="mk-session-band"
                        id="mkLondonBand"></div>

                    <div class="mk-session-marker"
                        id="mkLondonMarker"></div>
                </div>

                <div class="mk-session-scale">
                    <span>00:00</span><span>06:00</span>
                    <span>12:00</span><span>18:00</span>
                    <span>24:00 UTC</span>
                </div>
            </article>

            <article class="glass mk-session">
                <div class="mk-session-top">
                    <span class="mk-session-name">
                        New York
                    </span>
                    <span class="mk-status"
                        id="mkNewYorkState">Checking</span>
                </div>

                <div class="mk-session-hours"
                    id="mkNewYorkHours"></div>

                <div class="mk-session-line">
                    <div class="mk-session-band"
                        id="mkNewYorkBand"></div>

                    <div class="mk-session-marker"
                        id="mkNewYorkMarker"></div>
                </div>

                <div class="mk-session-scale">
                    <span>00:00</span><span>06:00</span>
                    <span>12:00</span><span>18:00</span>
                    <span>24:00 UTC</span>
                </div>
            </article>
        </div>

        <div class="mk-disclaimer">
            Demonstration data only. Session clocks are indicative,
            not ADAM execution permissions.
        </div>
    `;

    workspace.appendChild(view);

    const byId = id => document.getElementById(id);

    const currencyNames = {
        EUR: "Euro",
        GBP: "British Pound",
        USD: "US Dollar",
        JPY: "Japanese Yen",
        AUD: "Australian Dollar",
        NZD: "New Zealand Dollar",
        CAD: "Canadian Dollar",
        CHF: "Swiss Franc"
    };

    function priceFormat(pair, price = pair[1]) {
        return price.toFixed(
            pair[0].endsWith("JPY") ? 3 : 5
        );
    }

    function changeFormat(value) {
        return `${value >= 0 ? "+" : ""}${value.toFixed(2)}%`;
    }

    function colorFor(pair) {
        return pair[2] >= 0
            ? "var(--green, #22c58e)"
            : "var(--red, #ef6464)";
    }

    function series(pair, period, count = 30) {
        const seed = pairs.indexOf(pair) + 1;
        const scale = period === "1M" ? 7
            : period === "1W" ? 3 : 1;

        const end = pair[1];
        const start = end / (1 + pair[2] / 100 * scale);

        return Array.from({length: count}, (_, i) => {
            const t = i / (count - 1);

            const variation =
                Math.sin(t * Math.PI) *
                (
                    Math.sin(t * 18 + seed) +
                    Math.cos(t * 37 + seed)
                ) * end * 0.0012 * scale;

            return start + (end - start) * t + variation;
        });
    }

    function pathFor(values, x, y, width, height) {
        const min = Math.min(...values);
        const max = Math.max(...values);
        const range = max - min || 1;

        return values.map((v, i) => {
            const px = x + i / (values.length - 1) * width;
            const py = y + height -
                (v - min) / range * height;

            return `${i === 0 ? "M" : "L"}
                ${px.toFixed(2)} ${py.toFixed(2)}`;
        }).join(" ");
    }

    function renderPairs() {
        const visible = pairs.filter(pair =>
            selectedFilter === "All" ||
            pair[4] === selectedFilter
        );

        byId("mkPairs").innerHTML = visible.map(pair => `
            <button class="mk-pair
                ${pair === selectedPair ? "selected" : ""}"
                data-symbol="${pair[0]}"
                aria-pressed="${pair === selectedPair}">

                <div class="mk-pair-top">
                    <span class="mk-symbol">${pair[0]}</span>
                    <span class="mk-dot
                        ${pair[4] === "Watching" ? "watch" : ""}">
                    </span>
                </div>

                <div class="mk-pair-price">
                    ${priceFormat(pair)}
                </div>

                <div class="mk-pair-bottom">
                    <span class="mk-change"
                        style="color:${colorFor(pair)}">
                        ${changeFormat(pair[2])}
                    </span>

                    <svg class="mk-spark"
                        viewBox="0 0 64 28"
                        aria-hidden="true">
                        <path
                            d="${pathFor(series(pair, "1D"),
                                2, 3, 60, 22)}"
                            fill="none"
                            stroke="${colorFor(pair)}"
                            stroke-width="1.6"
                            stroke-linejoin="round"
                            stroke-linecap="round"/>
                    </svg>
                </div>
            </button>
        `).join("");
    }

    function renderChart() {
        const values = series(selectedPair, selectedPeriod, 36);

        const min = Math.min(...values);
        const max = Math.max(...values);
        const range = max - min || 1;

        const path = pathFor(values, 8, 20, 500, 170);
        const color = colorFor(selectedPair);

        const finalY = 190 -
            (values.at(-1) - min) / range * 170;

        const grid = Array.from({length: 5}, (_, i) => {
            const y = 20 + i * 42.5;
            const value = max - i / 4 * range;

            return `
                <line x1="8" y1="${y}"
                    x2="508" y2="${y}"
                    stroke="var(--border)"
                    stroke-dasharray="3 5"/>

                <text x="518" y="${y + 4}"
                    fill="var(--muted)" font-size="10">
                    ${priceFormat(selectedPair,value)}
                </text>
            `;
        }).join("");

        const labels = selectedPeriod === "1D"
            ? ["00:00","06:00","12:00","18:00","24:00"]
            : selectedPeriod === "1W"
            ? ["Mon","Tue","Wed","Thu","Fri"]
            : ["Week 1","Week 2","Week 3","Week 4","End"];

        byId("mkChart").innerHTML = `
            <svg viewBox="0 0 580 229"
                role="img"
                aria-label="Illustrative ${selectedPair[0]} chart">

                <defs>
                    <linearGradient id="mkGradient"
                        x1="0" y1="0" x2="0" y2="1">
                        <stop offset="0%"
                            stop-color="${color}" stop-opacity=".21"/>
                        <stop offset="100%"
                            stop-color="${color}" stop-opacity="0"/>
                    </linearGradient>
                </defs>

                ${grid}

                <path d="${path} L 508 190 L 8 190 Z"
                    fill="url(#mkGradient)"/>

                <path d="${path}"
                    stroke="${color}"
                    fill="none"
                    stroke-width="2.4"
                    stroke-linejoin="round"
                    stroke-linecap="round"
                    pathLength="1"
                    stroke-dasharray="1">

                    ${matchMedia(
                        "(prefers-reduced-motion: reduce)"
                    ).matches ? "" : `
                        <animate attributeName="stroke-dashoffset"
                            from="1" to="0"
                            dur=".7s" fill="freeze"/>
                    `}
                </path>

                <circle cx="508" cy="${finalY}"
                    r="4" fill="${color}"
                    stroke="var(--text)" stroke-width="1.3"/>

                ${labels.map((label,i) => `
                    <text x="${8 + i * 125}"
                        y="219"
                        text-anchor="${i === 0 ? "start"
                            : i === 4 ? "end" : "middle"}"
                        fill="var(--muted)"
                        font-size="10">${label}</text>
                `).join("")}

            </svg>
        `;
    }

    function renderDetails() {
        const pair = selectedPair;
        const [base, quote] = pair[0].split("/");

        byId("mkSelectedName").textContent = pair[0];
        byId("mkCurrencyName").textContent =
            `${currencyNames[base]} / ${currencyNames[quote]}`;

        byId("mkSelectedPrice").textContent = priceFormat(pair);

        byId("mkSelectedChange").textContent =
            `${changeFormat(pair[2])} · Sample daily change`;

        byId("mkSelectedChange").style.color = colorFor(pair);

        byId("mkAssessmentStatus").innerHTML = `
            <span class="mk-status ${
                pair[4] === "Watching" ? "watch" : "waiting"
            }">
                ${pair[4] === "Watching"
                    ? "Developing setup"
                    : "Awaiting opportunity"}
            </span>
        `;

        byId("mkAssessmentText").textContent =
            pair[4] === "Watching"
                ? "This sample market is on the watchlist. Entry conditions have not yet been confirmed. No trading action has been approved."
                : "The sample market does not currently meet the required entry conditions. ADAM is represented as waiting for a clearer opportunity.";

        byId("mkConviction").textContent =
            `${pair[3]} / 100`;

        byId("mkStrength").style.width =
            `${pair[3]}%`;

        renderChart();
    }

    function updateSessions() {
        const now = new Date();

        const utcHour = now.getUTCHours() +
            now.getUTCMinutes() / 60;

        function update(name, timeZone) {
            const parts = new Intl.DateTimeFormat("en-US", {
                timeZone,
                hour: "2-digit",
                minute: "2-digit",
                weekday: "short",
                hourCycle: "h23"
            }).formatToParts(now);

            const get = type =>
                parts.find(p => p.type === type)?.value;

            const localHour =
                Number(get("hour")) + Number(get("minute")) / 60;

            const offset =
                Math.round((localHour - utcHour + 36) % 24 - 12);

            const start = 8 - offset;
            const end = 17 - offset;

            const weekend = ["Sat", "Sun"].includes(get("weekday"));
            const active = !weekend &&
                localHour >= 8 && localHour < 17;

            const state = byId(`mk${name}State`);

            state.textContent = weekend
                ? "Weekend"
                : active ? "Session open" : "Session closed";

            state.className =
                `mk-status ${active ? "watch" : ""}`;

            byId(`mk${name}Hours`).textContent =
                `${String(start).padStart(2,"0")}:00 – ` +
                `${String(end).padStart(2,"0")}:00 UTC`;

            byId(`mk${name}Band`).style.left =
                `${start / 24 * 100}%`;

            byId(`mk${name}Band`).style.width =
                `${(end - start) / 24 * 100}%`;

            byId(`mk${name}Marker`).style.left =
                `${utcHour / 24 * 100}%`;
        }

        update("London", "Europe/London");
        update("NewYork", "America/New_York");
    }

    view.addEventListener("click", event => {
        const pairButton = event.target.closest("[data-symbol]");
        const filter = event.target.closest("[data-filter]");
        const period = event.target.closest("[data-period]");

        if (pairButton) {
            selectedPair = pairs.find(
                p => p[0] === pairButton.dataset.symbol
            );

            renderPairs();
            renderDetails();
        }

        if (filter) {
            selectedFilter = filter.dataset.filter;

            view.querySelectorAll(".mk-filter").forEach(button =>
                button.classList.toggle("active", button === filter)
            );

            if (
                selectedFilter !== "All" &&
                selectedPair[4] !== selectedFilter
            ) {
                selectedPair = pairs.find(
                    p => p[4] === selectedFilter
                );
            }

            renderPairs();
            renderDetails();
        }

        if (period) {
            selectedPeriod = period.dataset.period;

            view.querySelectorAll(".mk-period").forEach(button =>
                button.classList.toggle("active", button === period)
            );

            renderChart();
        }
    });

    // Integrate with the existing Overview and Portfolio navigation.
    // Capture at document level before earlier sidebar handlers.

    document.addEventListener("click", event => {
        const button = event.target.closest("button");

        if (!button || !navigation.contains(button)) return;

        const name = (
            button.getAttribute("aria-label") ||
            button.textContent
        ).trim().toLowerCase();

        if (name === "overview" || name === "portfolio" || name === "performance" || name === "activity" || name === "about") {
            view.hidden = true;
            clearInterval(sessionTimer);
            sessionTimer = null;
            return;
        }

        if (name !== "markets") return;

        event.preventDefault();
        event.stopImmediatePropagation();

        overview.hidden = true;

        const portfolio = byId("portfolioView");
        if (portfolio) portfolio.hidden = true;
        ["performanceView","activityView","aboutView"].forEach(id => { const el = byId(id); if (el) el.hidden = true; });

        view.hidden = false;

        const title = document.querySelector(".page-title");
        if (title) title.textContent = "Markets";

        navigation.querySelectorAll("button").forEach(item => {
            item.classList.toggle("active", item === button);
            item.classList.toggle("selected", item === button);

            if (item === button) {
                item.setAttribute("aria-current", "page");
            } else {
                item.removeAttribute("aria-current");
            }
        });

        renderPairs();
        renderDetails();
        updateSessions();

        clearInterval(sessionTimer);
        sessionTimer = setInterval(updateSessions, 30000);

        workspace.scrollTop = 0;
        window.scrollTo(0,0);

    }, true);

    renderPairs();
    renderDetails();
    updateSessions();

})();



/* ==========================================
   ADAM V7 — STANDARD MODE
   PHASE S4: PERFORMANCE
   ========================================== */
(() => {
    "use strict";

    if (document.getElementById("performanceView")) return;

    const workspace = document.querySelector(".workspace");
    const navigation = document.getElementById("navigation");

    if (!workspace || !navigation) {
        console.error("ADAM Performance: layout not found.");
        return;
    }

    // Illustrative equity history, not broker records.
    const equity = [
        10000, 10090, 9980, 10120, 10065,
        10010, 10045, 9920, 9960, 9890,
        9850, 9920, 9800, 9780, 9820,
        9710, 9760, 9680, 9730, 9650,
        9675, 9480, 9530, 9390, 9320,
        9470, 9505, 9560, 9500, 9430,
        9497.75
    ];

    const strategies = [
        {
            name: "Bot 1 (Backtest Baseline)",
            description: "Original Radar (Backtest)",
            pnl: -5890.89,
            return: -58.9,
            drawdown: 21.6,
            trades: "3,300+"
        },
        {
            name: "ADAM V4 (Backtest Benchmark)",
            description: "Previous Generation (Backtest)",
            pnl: -1342.67,
            return: -13.4,
            drawdown: 3.2,
            trades: "148"
        },
        {
            name: "ADAM V7 (Auction Market Brain)",
            description: "VP + TPO Validation Baseline",
            pnl: 1000.71,
            return: 10.0,
            drawdown: 4.0,
            trades: "216"
        }
    ];

    const goldenBasket = [
        {pair:"GBP/JPY", pnl:1001.47, pf:9.53, win:71.4},
        {pair:"USD/JPY", pnl:604.08, pf:2.12, win:61.1},
        {pair:"USD/CAD", pnl:596.99, pf:2.06, win:58.8},
        {pair:"EUR/GBP", pnl:465.94, pf:1.47, win:46.4},
        {pair:"NZD/USD", pnl:369.84, pf:2.16, win:42.9},
        {pair:"AUD/JPY", pnl:42.54, pf:1.10, win:35.7}
    ];

    let selectedDays = 30;
    let selectedMode = "demo";

    const view = document.createElement("section");

    view.id = "performanceView";
    view.className = "performance-view";
    view.hidden = true;

    view.innerHTML = `
        <div class="pf4-toolbar">
            <div class="pf4-switch">
                <button data-pf4-mode="demo" class="active"
                    aria-pressed="true">
                    Demo account
                </button>

                <button data-pf4-mode="backtest"
                    aria-pressed="false">
                    Historical backtest
                </button>
            </div>

            <div class="pf4-source" id="pf4Source">
                <span class="pf4-badge-dot"></span>
                Illustrative account history
            </div>
        </div>

        <section class="pf4-demo" id="pf4Demo">

            <div class="pf4-metrics">

                <article class="glass pf4-card">
                    <div class="pf4-label">Account equity</div>
                    <div class="pf4-number" id="pf4Equity"></div>
                    <div class="pf4-muted">Illustrative closing equity</div>
                </article>

                <article class="glass pf4-card">
                    <div class="pf4-label">Period return</div>
                    <div class="pf4-number" id="pf4Return"></div>
                    <div class="pf4-muted" id="pf4ReturnLabel"></div>
                </article>

                <article class="glass pf4-card">
                    <div class="pf4-label">Net change</div>
                    <div class="pf4-number" id="pf4Change"></div>
                    <div class="pf4-muted">
                        Equity change during selected period
                    </div>
                </article>

                <article class="glass pf4-card">
                    <div class="pf4-label">Maximum drawdown</div>
                    <div class="pf4-number" id="pf4MaxDrawdown"></div>
                    <div class="pf4-muted">
                        Peak-to-trough decline in sample history
                    </div>
                </article>

            </div>

            <div class="pf4-main-grid">

                <article class="glass pf4-panel">
                    <div class="pf4-header">

                        <div>
                            <h2>Equity performance</h2>
                            <div class="pf4-muted">
                                Account value over time
                            </div>
                        </div>

                        <div class="pf4-periods">
                            <button data-pf4-days="7">7D</button>
                            <button data-pf4-days="14">14D</button>
                            <button data-pf4-days="30"
                                class="active">30D</button>
                        </div>

                    </div>

                    <div class="pf4-chart"
                        id="pf4EquityChart"></div>
                </article>

                <article class="glass pf4-panel">
                    <div class="pf4-header">
                        <div>
                            <h2>Risk summary</h2>
                            <div class="pf4-muted">
                                Capital preservation metrics
                            </div>
                        </div>
                    </div>

                    <div class="pf4-risk-list">

                        <div class="pf4-risk-row">
                            <span class="pf4-muted">Initial capital</span>
                            <strong>$10,000.00</strong>
                        </div>

                        <div class="pf4-risk-row">
                            <span class="pf4-muted">Peak equity</span>
                            <strong id="pf4Peak"></strong>
                        </div>

                        <div class="pf4-risk-row">
                            <span class="pf4-muted">Current drawdown</span>
                            <strong class="pf4-negative"
                                id="pf4CurrentDD"></strong>
                        </div>

                        <div class="pf4-risk-row">
                            <span class="pf4-muted">Profit factor</span>
                            <strong>—</strong>
                        </div>

                        <div class="pf4-risk-row">
                            <span class="pf4-muted">Win rate</span>
                            <strong>—</strong>
                        </div>

                        <div class="pf4-risk-row">
                            <span class="pf4-muted">Account environment</span>
                            <span class="pf4-badge">Demo</span>
                        </div>

                    </div>
                </article>

            </div>

            <article class="glass pf4-panel">
                <div class="pf4-header">
                    <div>
                        <h2>Drawdown history</h2>
                        <div class="pf4-muted">
                            Percentage decline from previous equity peak
                        </div>
                    </div>

                    <span class="pf4-badge">
                        Risk monitoring
                    </span>
                </div>

                <div class="pf4-chart" id="pf4DrawdownChart"></div>
            </article>

            <div class="pf4-note">
                This preview uses illustrative equity history.
                Profit factor and win rate remain unavailable until
                verified closed-trade records are connected.
            </div>

        </section>

        <section class="pf4-backtest" id="pf4Backtest" hidden>

            <div class="pf4-metrics">

                <article class="glass pf4-card">
                    <div class="pf4-label">ADAM V7 offline validation</div>
                    <div class="pf4-number pf4-positive">+10.0%</div>
                    <div class="pf4-muted">12-pair historical test</div>
                </article>

                <article class="glass pf4-card">
                    <div class="pf4-label">Golden Basket return</div>
                    <div class="pf4-number pf4-positive">+30.8%</div>
                    <div class="pf4-muted">
                        Selected six-pair historical subset
                    </div>
                </article>

                <article class="glass pf4-card">
                    <div class="pf4-label">Basket maximum drawdown</div>
                    <div class="pf4-number">2.6%</div>
                    <div class="pf4-muted">Reported historical result</div>
                </article>

                <article class="glass pf4-card">
                    <div class="pf4-label">Basket net profit</div>
                    <div class="pf4-number pf4-positive">
                        +$3,080.86
                    </div>
                    <div class="pf4-muted">105 reported trades</div>
                </article>

            </div>

            <article class="glass pf4-panel">
                <div class="pf4-header">
                    <div>
                        <h2>Strategy evolution</h2>
                        <div class="pf4-muted">
                            Comparison of reported one-year backtests
                        </div>
                    </div>

                    <span class="pf4-badge">
                        Historical simulation
                    </span>
                </div>

                <div class="pf4-table-wrap">
                    <table class="pf4-table">
                        <thead>
                            <tr>
                                <th>Strategy</th>
                                <th>Net profit / loss</th>
                                <th>Return</th>
                                <th>Max. drawdown</th>
                                <th>Trades</th>
                            </tr>
                        </thead>

                        <tbody id="pf4StrategyRows"></tbody>
                    </table>
                </div>
            </article>

            <div class="pf4-main-grid">

                <article class="glass pf4-panel">
                    <div class="pf4-header">
                        <div>
                            <h2>Golden Basket</h2>
                            <div class="pf4-muted">
                                Historical profit contribution by pair
                            </div>
                        </div>
                    </div>

                    <div class="pf4-pair-list"
                        id="pf4BasketBars"></div>
                </article>

                <article class="glass pf4-panel">
                    <div class="pf4-header">
                        <div>
                            <h2>Instrument statistics</h2>
                            <div class="pf4-muted">
                                Reported backtest results
                            </div>
                        </div>
                    </div>

                    <div class="pf4-table-wrap">
                        <table class="pf4-table">
                            <thead>
                                <tr>
                                    <th>Pair</th>
                                    <th>Profit factor</th>
                                    <th>Win rate</th>
                                </tr>
                            </thead>

                            <tbody id="pf4BasketTable"></tbody>
                        </table>
                    </div>
                </article>

            </div>

            <div class="pf4-note">
                Reported historical research results supplied by the
                project owner, pending independent reconciliation
                against the original trade logs. The Golden Basket
                was selected using historical results and may be
                subject to selection bias. Backtested performance
                is not actual investor performance.
            </div>

        </section>
    `;

    workspace.appendChild(view);

    const byId = id => document.getElementById(id);

    const usd = new Intl.NumberFormat("en-US", {
        style: "currency",
        currency: "USD"
    });

    function signedMoney(value) {
        return `${value >= 0 ? "+" : ""}${usd.format(value)}`;
    }

    function signedPercent(value, digits = 2) {
        return `${value >= 0 ? "+" : ""}${value.toFixed(digits)}%`;
    }

    function setMetric(id, value, text) {
        const element = byId(id);

        element.textContent = text;
        element.classList.remove("pf4-positive", "pf4-negative");

        if (value > 0) element.classList.add("pf4-positive");
        if (value < 0) element.classList.add("pf4-negative");
    }

    function drawdowns(values) {
        let peak = values[0];

        return values.map(value => {
            peak = Math.max(peak, value);

            return (value - peak) / peak * 100;
        });
    }

    function renderChart(containerId, values, isDrawdown = false) {

        const container = byId(containerId);
        const width = 850;
        const height = isDrawdown ? 210 : 325;

        const left = 65;
        const right = width - 20;
        const top = 15;
        const bottom = height - 35;

        const minValue = Math.min(...values);
        const maxValue = Math.max(...values);

        const padding = Math.max(
            (maxValue - minValue) * .12,
            isDrawdown ? .1 : 20
        );

        const min = minValue - padding;
        const max = isDrawdown ? 0 : maxValue + padding;

        const range = max - min || 1;

        const x = i =>
            left + i / (values.length - 1) * (right - left);

        const y = value =>
            bottom - (value - min) / range * (bottom - top);

        const format = value => isDrawdown
            ? `${value.toFixed(1)}%`
            : usd.format(value);

        const color = isDrawdown
            ? "#e46e76"
            : "var(--blue, #4b91f9)";

        const points = values.map((value, i) =>
            `${i === 0 ? "M" : "L"}
             ${x(i).toFixed(2)} ${y(value).toFixed(2)}`
        ).join(" ");

        const baseline = isDrawdown ? y(0) : bottom;

        const area = `
            ${points}
            L ${right} ${baseline}
            L ${left} ${baseline}
            Z
        `;

        const gradientID = `${containerId}Gradient`;

        const grid = Array.from({length:5}, (_,i) => {
            const value = max - i / 4 * range;

            return `
                <line x1="${left}" y1="${y(value)}"
                    x2="${right}" y2="${y(value)}"
                    stroke="var(--border)"
                    stroke-dasharray="3 5"/>

                <text x="${left - 10}" y="${y(value) + 4}"
                    text-anchor="end"
                    fill="var(--muted)"
                    font-size="10">
                    ${isDrawdown
                        ? value.toFixed(1) + "%"
                        : "$" + Math.round(value).toLocaleString("en-US")}
                </text>
            `;
        }).join("");

        const indexes = Array.from({length:5}, (_,i) =>
            Math.round(i * (values.length - 1) / 4)
        );

        const labels = indexes.map((index,i) => `
            <text x="${x(index)}" y="${height - 6}"
                text-anchor="${i === 0
                    ? "start" : i === 4 ? "end" : "middle"}"
                fill="var(--muted)"
                font-size="11">
                ${index === values.length - 1
                    ? "Latest"
                    : `${values.length - 1 - index}d ago`}
            </text>
        `).join("");

        const reducedMotion = matchMedia(
            "(prefers-reduced-motion: reduce)"
        ).matches;

        container.innerHTML = `
            <svg viewBox="0 0 ${width} ${height}"
                role="img"
                aria-label="Illustrative ${
                    isDrawdown ? "drawdown" : "equity"
                } history">

                <defs>
                    <linearGradient id="${gradientID}"
                        x1="0" y1="0" x2="0" y2="1">

                        <stop offset="0%"
                            stop-color="${color}"
                            stop-opacity="${isDrawdown ? .04 : .28}"/>

                        <stop offset="100%"
                            stop-color="${color}"
                            stop-opacity="${isDrawdown ? .23 : 0}"/>

                    </linearGradient>
                </defs>

                ${grid}

                <path d="${area}"
                    fill="url(#${gradientID})"/>

                <path d="${points}"
                    fill="none"
                    stroke="${color}"
                    stroke-width="2.6"
                    stroke-linecap="round"
                    stroke-linejoin="round"
                    pathLength="1"
                    stroke-dasharray="1">

                    ${reducedMotion ? "" : `
                        <animate
                            attributeName="stroke-dashoffset"
                            from="1" to="0"
                            dur=".85s"
                            fill="freeze"/>
                    `}

                </path>

                <circle cx="${right}"
                    cy="${y(values.at(-1))}"
                    r="4.5"
                    stroke="var(--text)"
                    stroke-width="1.5"
                    fill="${color}"/>

                ${values.map((value,i) => `
                    <circle cx="${x(i)}"
                        cy="${y(value)}"
                        r="7"
                        fill="${color}"
                        class="pf4-chart-point"
                        tabindex="0">

                        <title>
                            ${values.length - 1 - i} days ago:
                            ${format(value)}
                        </title>
                    </circle>
                `).join("")}

                ${labels}

            </svg>
        `;
    }

    function renderDemo() {
        const values = equity.slice(-(selectedDays + 1));

        const end = values.at(-1);
        const start = values[0];
        const change = end - start;
        const result = change / start * 100;

        const fullDD = drawdowns(equity);
        const allTimeMaxDD = Math.min(...fullDD);

        const visibleDD = fullDD.slice(-(selectedDays + 1));

        byId("pf4Equity").textContent = usd.format(end);

        setMetric(
            "pf4Return",
            result,
            signedPercent(result)
        );

        setMetric(
            "pf4Change",
            change,
            signedMoney(change)
        );

        byId("pf4MaxDrawdown").textContent =
            `${Math.abs(allTimeMaxDD).toFixed(2)}%`;

        byId("pf4ReturnLabel").textContent =
            `Previous ${selectedDays} days · Sample`;

        byId("pf4Peak").textContent =
            usd.format(Math.max(...equity));

        byId("pf4CurrentDD").textContent =
            `${Math.abs(fullDD.at(-1)).toFixed(2)}%`;

        renderChart("pf4EquityChart", values);
        renderChart("pf4DrawdownChart", visibleDD, true);
    }

    function renderBacktest() {

        byId("pf4StrategyRows").innerHTML =
            strategies.map(strategy => `
                <tr class="${
                    strategy.name.includes("ADAM V7")
                        ? "pf4-current" : ""
                }">

                    <td>
                        <strong>${strategy.name}</strong>
                        <div class="pf4-muted">
                            ${strategy.description}
                        </div>
                    </td>

                    <td class="${strategy.pnl >= 0
                        ? "pf4-positive" : "pf4-negative"}">

                        ${signedMoney(strategy.pnl)}
                    </td>

                    <td class="${strategy.return >= 0
                        ? "pf4-positive" : "pf4-negative"}">

                        ${signedPercent(strategy.return,1)}
                    </td>

                    <td>${strategy.drawdown.toFixed(1)}%</td>
                    <td>${strategy.trades}</td>
                </tr>
            `).join("");

        const maxProfit = Math.max(
            ...goldenBasket.map(pair => pair.pnl)
        );

        byId("pf4BasketBars").innerHTML =
            goldenBasket.map(pair => `
                <div>
                    <div class="pf4-pair-heading">
                        <strong>${pair.pair}</strong>
                        <span class="pf4-positive">
                            ${signedMoney(pair.pnl)}
                        </span>
                    </div>

                    <div class="pf4-track">
                        <div class="pf4-fill"
                            style="width:${pair.pnl / maxProfit * 100}%">
                        </div>
                    </div>
                </div>
            `).join("");

        byId("pf4BasketTable").innerHTML =
            goldenBasket.map(pair => `
                <tr>
                    <td><strong>${pair.pair}</strong></td>
                    <td>${pair.pf.toFixed(2)}</td>
                    <td>${pair.win.toFixed(1)}%</td>
                </tr>
            `).join("");
    }

    function changeMode(mode) {
        selectedMode = mode;

        byId("pf4Demo").hidden = mode !== "demo";
        byId("pf4Backtest").hidden = mode !== "backtest";

        view.querySelectorAll("[data-pf4-mode]").forEach(button => {

            const active = button.dataset.pf4Mode === mode;

            button.classList.toggle("active", active);
            button.setAttribute("aria-pressed", active);
        });

        byId("pf4Source").innerHTML = `
            <span class="pf4-badge-dot"></span>
            ${mode === "demo"
                ? "Illustrative account history"
                : "Reported historical research"}
        `;

        if (mode === "demo") renderDemo();
        else renderBacktest();
    }

    view.addEventListener("click", event => {

        const modeButton = event.target.closest("[data-pf4-mode]");
        const periodButton = event.target.closest("[data-pf4-days]");

        if (modeButton) {
            changeMode(modeButton.dataset.pf4Mode);
        }

        if (periodButton) {

            selectedDays = Number(periodButton.dataset.pf4Days);

            view.querySelectorAll("[data-pf4-days]").forEach(button => {
                const active = button === periodButton;

                button.classList.toggle("active", active);
                button.setAttribute("aria-pressed", active);
            });

            renderDemo();
        }
    });

    // Navigation integration.
    // Window capture runs before previous page handlers.

    window.addEventListener("click", event => {

        const button = event.target.closest("button");

        if (!button || !navigation.contains(button)) return;

        const name = (
            button.getAttribute("aria-label") ||
            button.textContent
        ).trim().toLowerCase();

        if (["overview","portfolio","markets","activity","about"].includes(name)) {
            view.hidden = true;
            return;
        }

        if (name !== "performance") return;

        event.preventDefault();
        event.stopImmediatePropagation();

        const overview =
            byId("overviewView") ||
            document.querySelector(".dashboard");

        if (overview) overview.hidden = true;

        ["portfolioView","marketsView","activityView","aboutView"].forEach(id => {
            const element = byId(id);
            if (element) element.hidden = true;
        });

        view.hidden = false;

        const title = document.querySelector(".page-title");

        if (title) title.textContent = "Performance";

        navigation.querySelectorAll("button").forEach(item => {

            item.classList.toggle("active", item === button);
            item.classList.toggle("selected", item === button);

            if (item === button) {
                item.setAttribute("aria-current","page");
            } else {
                item.removeAttribute("aria-current");
            }
        });

        changeMode(selectedMode);

        workspace.scrollTop = 0;
        window.scrollTo(0,0);

    }, true);

    renderDemo();
    renderBacktest();

})();

/* ==========================================
   ADAM V7 - LIVE BRAIN RADAR VIEW HOST
   ========================================== */
(() => {
    const w = document.querySelector('.workspace');
    if (!w || document.getElementById('activityView')) return;
    const v = document.createElement('section');
    v.id = 'activityView';
    v.className = 'activity-view';
    v.hidden = true;
    w.appendChild(v);
})();
