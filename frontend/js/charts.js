/**
 * Chart.js Configuration and Rendering
 * Handles all chart creation and updates
 */
import { CONFIG, isMobile, isTouchDevice, convertWind, getWindUnit, formatValue } from './config.js?v=__V__';
import { getPercentileBands } from './api.js?v=__V__';
import { rampColor } from './signal.js?v=__V__';

// Store chart instances for cleanup
const chartInstances = {};

/**
 * Get responsive chart options based on screen size
 */
function getResponsiveOptions() {
    const mobile = isMobile();
    return {
        tickFontSize: 12,
        meanLineWidth: 4,
        memberLineWidth: mobile ? 1.3 : 1.1,
    };
}

Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;

/**
 * Theme colors come from the stylesheet tokens so charts match the chrome
 * in both color schemes
 */
function getThemeColors() {
    const css = getComputedStyle(document.documentElement);
    const token = name => css.getPropertyValue(name).trim();
    return {
        gridColor: token('--chart-grid'),
        dayColor: token('--chart-day'),
        tickColor: token('--chart-tick'),
        meanLineColor: token('--chart-mean'),
        runs: [1, 2, 3].map(i => token(`--run-${i}`)),
        hue: { precip: token('--c-rain'), snow: token('--c-snow'), wind: token('--c-wind') },
        dark: document.documentElement?.dataset.theme === 'dark',
        surface: token('--surface'),
        crosshair: token('--chart-crosshair'),
        nowLineColor: token('--chart-now'),
        nowLabelBg: token('--chart-mean'),
        nowLabelText: token('--surface'),
    };
}

// Line and fill alphas: members and bands are tints of the variable's color
const ALPHA = { member: 0.34, bandOuter: 0.15, bandInner: 0.28 };

/** oklch(L C h) with an alpha; other color formats pass through */
const withAlpha = (c, a) => a >= 1 || !/^oklch\([^/]*\)$/.test(c) ? c : c.replace(')', ` / ${a})`);

/**
 * The overview's temperature ramp, with lightness clamped so a line stays
 * legible: capped on paper (the ramp's pale yellows), floored on dark
 */
function tempColor(f, a, dark) {
    const [l, c, h] = rampColor(f).match(/[\d.]+/g).map(Number);
    const L = dark ? Math.max(l, 0.68) : Math.min(l, 0.64);
    return `oklch(${L.toFixed(3)} ${(c * 1.2).toFixed(3)} ${h}${a < 1 ? ` / ${a}` : ''})`;
}

/**
 * How a variable is painted. at(y, a): the color at value y (readout dots,
 * crosshair rings). stroke(a): a canvas color for lines and fills; for
 * temperature a vertical gradient over the y axis, so warm stretches of a
 * line run orange and cool ones blue.
 */
function seriesPaint(type, theme) {
    if (type !== 'temp') {
        const base = theme.hue[type] || theme.meanLineColor;
        return { at: (y, a = 1) => withAlpha(base, a), stroke: (a = 1) => withAlpha(base, a) };
    }
    const at = (y, a = 1) => tempColor(y, a, theme.dark);
    const stroke = (a = 1) => ({ chart }) => {
        const { chartArea: area, scales: { y } } = chart;
        if (!area || !y) return at(50, a);
        const key = `${area.top},${area.bottom},${y.min},${y.max}`;
        const cache = chart.$gradients ??= {};
        if (cache[a]?.key === key) return cache[a].g;
        const g = chart.ctx.createLinearGradient(0, area.bottom, 0, area.top);
        if (!g?.addColorStop) return at(50, a);
        for (let i = 0; i <= 8; i++) g.addColorStop(i / 8, at(y.min + (y.max - y.min) * i / 8, a));
        cache[a] = { key, g };
        return g;
    };
    return { at, stroke };
}

/**
 * Create or update a chart
 * @param {string} param - Parameter name
 * @param {Object} data - Ensemble data
 * @param {Array} overlayData - Array of { label, data, color } for overlays
 * @param {string} viewMode - 'spaghetti' (every run), 'bands' (the range) or 'both'
 * @param {Array} hide - kinds drawn hidden: 'Mean', 'Band', 'MEM', 'RRFS'
 * @returns {Chart} Chart instance
 */
export function createChart(param, data, overlayData = [], viewMode = 'spaghetti', hide = []) {
    const info = CONFIG.params[param];
    const responsive = getResponsiveOptions();
    const theme = getThemeColors();
    const paint = seriesPaint(info.type, theme);
    const datasets = [];

    // Check if this is wind data - we may need to convert
    const isWind = info.type === 'wind';

    // 1. Find the time range from main data to truncate overlays
    let minTime = Infinity, maxTime = -Infinity;
    for (const points of Object.values(data)) {
        if (!points || points.length === 0) continue;
        for (const p of points) {
            if (p.x < minTime) minTime = p.x;
            if (p.x > maxTime) maxTime = p.x;
        }
    }

    // 2. Add Overlay Datasets (Previous Runs) - TRUNCATED to main data range
    if (overlayData && overlayData.length > 0) {
        for (const overlay of overlayData) {
            const points = overlay.data;
            if (!points || points.length === 0) continue;

            const filteredPoints = points.filter(p => p.x >= minTime && p.x <= maxTime);
            if (filteredPoints.length === 0) continue;

            const chartPoints = isWind
                ? filteredPoints.map(p => ({ x: p.x, y: convertWind(p.y) }))
                : filteredPoints;

            datasets.push({
                label: overlay.label,
                data: chartPoints,
                // Previous runs: one hue per run (--run-N, as on the Compare
                // chips), solid and clearly visible under the heavier mean
                borderColor: theme.runs[overlay.rank] || theme.meanLineColor,
                _colorAt: () => theme.runs[overlay.rank] || theme.meanLineColor,
                borderWidth: 2.25,
                pointRadius: 0,
                pointHitRadius: 20,
                pointHoverRadius: 0,
                tension: 0.3,
                fill: false,
                order: 5,
                _overlay: true,
            });
        }
    }

    // 3. Add main datasets based on view mode
    // Add confidence bands (for 'bands' or 'both' mode)
    if (viewMode === 'bands' || viewMode === 'both') {
        // Convert wind data if needed
        const convertPoints = (points) => isWind
            ? points.map(p => ({ x: p.x, y: convertWind(p.y) }))
            : points;

        const bands = getPercentileBands(data);
        if (bands) {
            // Outer band: P90 filling down to a hidden P10 boundary
            // Inner band: P75 filling down to a hidden P25 boundary (darker)
            const layers = [
                { lo: bands.p10, hi: bands.p90, loName: 'P10', hiName: 'P90', order: 4, fill: paint.stroke(ALPHA.bandOuter) },
                { lo: bands.p25, hi: bands.p75, loName: 'P25', hiName: 'P75', order: 3, fill: paint.stroke(ALPHA.bandInner) },
            ];
            for (const layer of layers) {
                datasets.push({
                    label: layer.loName,
                    data: convertPoints(layer.lo),
                    borderColor: 'transparent',
                    borderWidth: 0,
                    pointRadius: 0,
                    pointHitRadius: 0,
                    pointHoverRadius: 0,
                    tension: 0.3,
                    fill: false,
                    order: layer.order,
                    _band: true,
                    _core: 'Mean'
                });
                datasets.push({
                    label: layer.hiName,
                    data: convertPoints(layer.hi),
                    borderColor: 'transparent',
                    borderWidth: 0,
                    pointRadius: 0,
                    pointHitRadius: 0,
                    pointHoverRadius: 0,
                    tension: 0.3,
                    // Fill in backgroundColor: it is scriptable (the gradient)
                    backgroundColor: layer.fill,
                    fill: { target: datasets.length - 1 },
                    order: layer.order,
                    _band: true,
                    _core: 'Mean'
                });
            }
        }

        // Add Mean line on top (only if in pure bands mode - otherwise it comes with spaghetti)
        if (viewMode === 'bands') {
            const meanPoints = data['Mean'];
            if (meanPoints && meanPoints.length > 0) {
                const chartPoints = isWind
                    ? meanPoints.map(p => ({ x: p.x, y: convertWind(p.y) }))
                    : meanPoints;

                datasets.push({
                    label: 'Mean',
                    data: chartPoints,
                    borderColor: paint.stroke(),
                    _colorAt: y => paint.at(y),
                    borderWidth: responsive.meanLineWidth,
                    pointRadius: 0,
                    pointHitRadius: 20,
                    pointHoverRadius: 0,
                    tension: 0.3,
                    fill: false,
                    order: 0,
                    _core: 'Mean'
                });
            }
        }
    }

    // Add spaghetti lines (for 'spaghetti' or 'both' mode)
    if (viewMode === 'spaghetti' || viewMode === 'both') {
        for (const [label, points] of Object.entries(data)) {
            if (points.length === 0) continue;

            const isMean = label === 'Mean';
            const isRRFS = label === 'RRFS';

            const chartPoints = isWind
                ? points.map(p => ({ x: p.x, y: convertWind(p.y) }))
                : points;

            // Ink throughout: the best estimate heavy, RRFS (deterministic) dashed,
            // members faint
            datasets.push({
                label,
                data: chartPoints,
                borderColor: paint.stroke(isMean || isRRFS ? 1 : ALPHA.member),
                _colorAt: y => paint.at(y),
                borderWidth: isMean ? responsive.meanLineWidth : isRRFS ? 1.75 : responsive.memberLineWidth,
                borderDash: isRRFS ? [6, 4] : [],
                pointRadius: 0,
                pointHitRadius: 20,
                pointHoverRadius: 0,
                tension: 0.3,
                fill: false,
                order: isMean ? 0 : 1,
                _core: isMean ? 'Mean' : isRRFS ? 'RRFS' : 'MEM'
            });
        }
    }

    for (const ds of datasets) if (hide.includes(kindOf(ds))) ds.hidden = true;

    // Destroy existing chart if present
    if (chartInstances[param]) {
        chartInstances[param].destroy();
    }

    const canvas = document.getElementById(`chart-${param}`);
    if (!canvas) {
        console.warn(`[CHART] Canvas not found for ${param}, skipping`);
        return null;
    }

    const touch = isTouchDevice();
    // The now line only within the run: outside it, it would stretch the axis to today
    const [runStart, runEnd] = dataRange({ data: { datasets } });
    const inRun = Date.now() >= runStart && Date.now() <= runEnd;
    const chart = chartInstances[param] = new Chart(canvas.getContext('2d'), {
        type: 'line',
        data: { datasets },
        plugins: [crosshairPlugin, runLabelPlugin],
        options: {
            responsive: true,
            maintainAspectRatio: false,
            animation: { duration: matchMedia_('(prefers-reduced-motion: reduce)') ? 0 : 300 },
            layout: { padding: { right: 8 } },
            // Nearest in time, not by array index: REFS mixes hourly RRFS
            // with 3-hourly ensemble series
            interaction: { mode: 'nearest', axis: 'x', intersect: false },
            // Touch: no compat mouse/click events, which would re-arm the
            // crosshair at the tap point after the finger lifts
            events: touch ? ['touchstart', 'touchmove', 'mouseout'] : ['mousemove', 'mouseout', 'touchstart', 'touchmove'],
            plugins: {
                legend: { display: false },
                annotation: {
                    annotations: !inRun ? {} : {
                        nowLine: {
                            type: 'line',
                            xMin: Date.now(),
                            xMax: Date.now(),
                            borderColor: theme.nowLineColor,
                            borderWidth: 1.5,
                            borderDash: [3, 4],
                            label: {
                                display: true,
                                content: 'NOW',
                                position: 'start',
                                backgroundColor: theme.nowLabelBg,
                                borderWidth: 0,
                                borderRadius: 4,
                                padding: { x: 6, y: 3 },
                                color: theme.nowLabelText,
                                font: { size: 10, weight: '700' }
                            }
                        }
                    }
                },
                // The floating box sat under the finger on phones: values go
                // to the readout strip above the plot (crosshairPlugin)
                tooltip: { enabled: false }
            },
            scales: {
                x: {
                    type: 'time',
                    time: { unit: 'hour' },
                    // Round hours in the place's zone; a midnight is the new day's name, on a line
                    afterBuildTicks: axis => { axis.ticks = zoneTicks(axis); },
                    grid: { color: c => (c.tick?.midnight ? theme.dayColor : 'transparent'), drawTicks: false },
                    border: { display: false },
                    ticks: {
                        color: theme.tickColor,
                        padding: 8,
                        maxRotation: 0,
                        autoSkip: false,
                        font: c => ({ size: responsive.tickFontSize, weight: c.tick?.midnight ? '800' : '500' }),
                        callback: (value, i, ticks) => (ticks[i]?.midnight ? dayOf(value) : hourOf(value))
                    }
                },
                y: {
                    beginAtZero: info.type !== 'temp',
                    // a trace should look like one
                    suggestedMax: { precip: 0.1, snow: 1 }[info.type],
                    grid: { color: theme.gridColor, drawTicks: false },
                    border: { display: false },
                    ticks: {
                        color: theme.tickColor,
                        padding: 8,
                        maxTicksLimit: 7,
                        font: { size: responsive.tickFontSize },
                        callback: (v) => {
                            if (info.type === 'temp') return v.toFixed(0) + '°';
                            if (info.type === 'wind') return v.toFixed(0);
                            // Small precip totals: 0.0 on every tick says nothing
                            return v.toFixed(Math.abs(v) < 1 && v !== 0 ? 2 : 1);
                        }
                    }
                }
            }
        }
    });
    chart.$type = info.type;
    chart.$param = param;
    chart.$theme = theme;
    chart.$paint = paint;

    canvas.onkeydown = e => {
        const by = { ArrowRight: 1, ArrowUp: 1, ArrowLeft: -1, ArrowDown: -1 }[e.key];
        if (e.key === 'Escape') return scrubAll(null);
        if (!by) return;
        e.preventDefault();
        scrubAll(clampTo((chart.$scrubX ?? restX(chart)) + by * 2 * STEP, dataRange(chart)));
    };
    // The readout keeps the hour while the mouse or the keyboard is on its way to its map link
    canvas.onblur = e => { if (!e.relatedTarget?.closest?.('.chart-readout')) scrubAll(null); };
    const readout = document.getElementById(`readout-${param}`), card = document.getElementById(`card-${param}`);
    if (readout) {
        // a press leaves the focus on the canvas: its blur would rebuild the link under the pointer, losing the click
        readout.onmousedown = e => e.preventDefault();
        readout.addEventListener('focusout', leaveReadout);   // (no onfocusout in browsers; the same function is added once)
    }
    if (card) card.onmouseleave = () => scrubAll(null);

    // Lifting the finger returns the readout to "now" after a short hold
    canvas.ontouchstart = () => clearTimeout(chart.$hold);
    canvas.ontouchend = canvas.ontouchcancel = () => {
        clearTimeout(chart.$hold);
        chart.$hold = setTimeout(() => {
            if (!chart.canvas) return;   // destroyed meanwhile (station/model switch)
            scrubAll(null);
        }, HOLD_MS);
    };
    chart.draw();
    return chart;
}

// ============ Scrub readout ============
// Times read in the place's zone, set once it is known (app.js)
export let zone = 'America/New_York';
export function setZone(tz) {
    try {
        new Intl.DateTimeFormat('en-US', { timeZone: tz });
        zone = tz;
    } catch { /* keep the last one */ }
}
const dayOf = x => new Date(x).toLocaleDateString('en-US', { weekday: 'short', timeZone: zone });
const hourOf = x => new Date(x).toLocaleTimeString('en-US', { hour: 'numeric', timeZone: zone }).replace(' ', '');
const hour24 = x => Number(new Date(x).toLocaleTimeString('en-US', { hour: '2-digit', hourCycle: 'h23', timeZone: zone }));

/** Ticks on the zone's round hours, as many as the axis has room for */
function zoneTicks(axis) {
    const H = 3600000, hours = (axis.max - axis.min) / H;
    const step = [3, 6, 12, 24].find(s => hours / s * 46 < axis.width) ?? 24;
    const out = [];
    for (let t = Math.ceil(axis.min / H) * H; t <= axis.max; t += H) {
        const h = hour24(t);
        if (h % step === 0) out.push({ value: t, midnight: h === 0 });
    }
    return out;
}
const matchMedia_ = q => window.matchMedia(q).matches;

const STEP = 30 * 60000;  // scrub resolution
const snap = x => Math.round(x / STEP) * STEP;

/**
 * Dataset i's value at time x, read off the drawn (smoothed) line so rings
 * sit on the curve between model steps. Null outside the series.
 */
function valueAt(chart, i, x) {
    let p = chart.getDatasetMeta(i).dataset?.interpolate({ x: chart.scales.x.getPixelForValue(x) }, 'x');
    if (Array.isArray(p)) p = p[0];
    return p ? { x, y: chart.scales.y.getValueForPixel(p.y) } : null;
}

/** Everything the readout and crosshair show at time x */
function valuesAt(chart, x) {
    const out = { mean: null, rrfs: null, lo: null, hi: null, bands: false, overlays: [] };
    const members = [], band = [];
    chart.data.datasets.forEach((ds, i) => {
        if (!chart.isDatasetVisible(i)) return;
        if (ds._band && !/^P(10|90)$/.test(ds.label)) return;
        const p = valueAt(chart, i, x);
        if (!p) return;
        if (ds._overlay) out.overlays.push({ label: ds.label.replace(' Mean', ''), color: ds._colorAt(p.y), p });
        else if (ds.label === 'Mean') out.mean = p;
        else if (ds.label === 'RRFS') out.rrfs = p;
        else if (ds._band) band.push(p.y);
        else members.push(p.y);
    });
    // The learned range when it is drawn, else what the runs span
    const range = band.length ? band : members;
    if (range.length) Object.assign(out, { lo: Math.min(...range), hi: Math.max(...range), bands: band.length > 0 });
    return out;
}

/** Time span of the chart's data */
function dataRange(chart) {
    const xs = chart.data.datasets.flatMap(ds => ds.data.length ? [ds.data[0].x, ds.data[ds.data.length - 1].x] : []);
    return [Math.min(...xs), Math.max(...xs)];
}

const clampTo = (x, [lo, hi]) => Math.min(Math.max(x, lo), hi);

/** Rest state shows the forecast at "now" (clamped into the run) */
const restX = chart => clampTo(snap(Date.now()), dataRange(chart));

// Radar page overlay for each plume chart (3-hour precip maps best to simulated radar)
const MAP_LAYER = { 'Total-SNO': 'snow', '3hrly-SNO': 'snow', 'Total-QPF': 'precip', '3hrly-QPF': 'radar',
    '3hrly-TMP': 'temp', '3h-10mWND': 'wind' };
const HOLD_MS = 3000;   // readout stays on the scrubbed time after a touch, so its map link can be tapped

// The place on the map, once known (app.js)
let mapAt = '';
export function setMapPlace(lat, lon) { mapAt = Number.isFinite(lat) && Number.isFinite(lon) ? `#7.5/${lat.toFixed(4)}/${lon.toFixed(4)}` : ''; }

const fmtReadoutTime = x => new Date(x).toLocaleString('en-US', {
    weekday: 'short', hour: 'numeric', minute: '2-digit', timeZone: zone
});

function renderReadout(chart) {
    const el = document.getElementById(`readout-${chart.$param}`);
    if (!el) return;
    const live = chart.$scrubX != null;
    const x = live ? chart.$scrubX : restX(chart);
    const v = valuesAt(chart, x);
    const f = y => formatValue(chart.$type, y);
    const hours = Math.round((x - Date.now()) / STEP) / 2;
    const [from, to] = dataRange(chart);
    const when = !live ? (Date.now() > to ? 'End of run' : Date.now() < from ? 'Start of run' : 'Now') : hours === 0 ? 'now' : hours > 0 ? `+${hours}h` : `\u2212${-hours}h`;

    const item = (label, value, color) => `<div class="ro-item">
        <span class="ro-label">${color ? `<i style="background:${color}"></i>` : ''}${label}</span>
        <span class="ro-value">${value}</span></div>`;
    const items = [];
    if (v.mean) items.push(item(chart.$param === '3hrly-SNO' ? 'Average' : 'Best estimate', f(v.mean.y)));
    if (v.lo !== null) items.push(item(v.bands ? 'Range' : 'Members', `${f(v.lo)}\u2013${f(v.hi)}`));
    if (v.rrfs) items.push(item('RRFS', f(v.rrfs.y)));
    for (const o of v.overlays) items.push(item(o.label, f(o.p.y), o.color));

    el.classList.toggle('live', live);
    const layer = MAP_LAYER[chart.$param] || 'radar';
    const html = `<div class="ro-time"><span class="ro-when">${when}</span><span class="ro-at">${fmtReadoutTime(x)}</span></div>
        <div class="ro-items">${items.join('')}</div>
        <a class="ro-map" href="/radar?layer=${layer}&t=${Math.round(x / 1000)}${zone ? `&tz=${encodeURIComponent(zone)}` : ''}${mapAt}" title="Open the map at this time">Map<span class="caret" data-dir="right"></span></a>`;
    // drawn on every frame of an animation: the same link stays, or a click on it would be lost
    if (html !== chart.$readout) el.innerHTML = chart.$readout = html;
}

/** Every chart follows the one being scrubbed: the same hour on all of them; null is back to now */
function scrubAll(x) {
    for (const chart of Object.values(chartInstances)) {
        if (chart.$scrubX === x || !chart.canvas) continue;
        chart.$scrubX = x == null ? null : clampTo(x, dataRange(chart));
        renderReadout(chart);
        chart.draw();
    }
}

/** Focus left a map link: back to now, unless it went to a chart (read once settled: the link keeps it when only the window lost it) */
const leaveReadout = () => setTimeout(() => { if (!document.activeElement?.closest('.chart-readout, canvas')) scrubAll(null); });

/** Each previous run named where its line ends */
const runLabelPlugin = {
    id: 'runLabels',
    afterDatasetsDraw(chart) {
        const { ctx, chartArea: area } = chart, taken = [];
        chart.data.datasets.forEach((ds, i) => {
            if (!ds._overlay || !chart.isDatasetVisible(i)) return;
            const p = chart.getDatasetMeta(i).data.at(-1);
            if (!p) return;
            const text = ds.label.replace(' Mean', '');
            ctx.save();
            ctx.font = `700 12px ${Chart.defaults.font.family}`;
            const x = Math.min(p.x + 6, area.right - 26);
            let y = Math.min(area.bottom - 8, Math.max(area.top + 8, p.y));
            while (taken.some(q => Math.abs(q.x - x) < 28 && Math.abs(q.y - y) < 13)) y -= 13;
            taken.push({ x, y });
            ctx.textBaseline = 'middle';
            ctx.lineWidth = 4;
            ctx.lineJoin = 'round';
            ctx.strokeStyle = chart.$theme?.surface ?? 'transparent';
            ctx.strokeText(text, x, y);
            ctx.fillStyle = chart.$theme?.meanLineColor;
            ctx.fillText(text, x, y);
            ctx.restore();
        });
    },
};

/** Pointer-driven scrub on a 30-min grid, with a vertical crosshair and a
 *  ring on each tracked line */
const crosshairPlugin = {
    id: 'crosshair',
    afterEvent(chart, args) {
        const e = args.event;
        let x = chart.$scrubX;
        // Chart.js reports touchstart/touchmove as mousedown/mousemove
        // Leaving for the readout (to click its map link), over the gap between, keeps the scrubbed time
        if (e.type === 'mouseout') x = e.native?.relatedTarget?.closest?.('.chart-card') ? x : null;
        else if (e.type === 'mousemove' || e.type === 'mousedown') {
            x = clampTo(snap(chart.scales.x.getValueForPixel(e.x)), dataRange(chart));
        } else return;
        if (x === chart.$scrubX) return;
        scrubAll(x);
        args.changed = true;
    },
    afterDatasetsDraw(chart) {
        renderReadout(chart);
        const x = chart.$scrubX;
        if (x == null) return;
        const { ctx, chartArea, scales } = chart;
        const px = scales.x.getPixelForValue(x);
        const v = valuesAt(chart, x);
        const t = chart.$theme;

        ctx.save();
        ctx.strokeStyle = t.crosshair;
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(px, chartArea.top);
        ctx.lineTo(px, chartArea.bottom);
        ctx.stroke();

        const ring = (p, color) => {
            ctx.beginPath();
            ctx.arc(scales.x.getPixelForValue(p.x), scales.y.getPixelForValue(p.y), 5, 0, Math.PI * 2);
            ctx.fillStyle = t.surface;
            ctx.fill();
            ctx.lineWidth = 2.5;
            ctx.strokeStyle = color;
            ctx.stroke();
        };
        for (const o of v.overlays) ring(o.p, o.color);
        const colorAt = p => chart.$paint.at(p.y);
        if (v.rrfs) ring(v.rrfs, colorAt(v.rrfs));
        if (v.mean) ring(v.mean, colorAt(v.mean));
        ctx.restore();
    }
};

/** What a dataset is: 'Mean', its range ('Band'), 'MEM', 'RRFS'; undefined for previous runs */
const kindOf = ds => (ds._band ? 'Band' : ds._core);

/**
 * Toggle visibility of a kind of line
 * @param {string} param - Parameter name
 * @param {string} core - 'MEM', 'RRFS', 'Mean' or 'Band' (its range)
 */
export function toggleCore(param, core) {
    const chart = chartInstances[param];
    if (!chart) return;

    chart.data.datasets.forEach((ds, i) => {
        if (kindOf(ds) === core) {
            const isVisible = chart.isDatasetVisible(i);
            chart.setDatasetVisibility(i, !isVisible);
        }
    });
    chart.update();
}

/** Destroy every chart (their canvases are about to be replaced) */
export function destroyAllCharts() {
    for (const param of Object.keys(chartInstances)) {
        chartInstances[param].destroy();
        delete chartInstances[param];
    }
}

/**
 * Download a chart as PNG with a title block, in the page's current theme
 * @param {string} param - Parameter name
 * @param {string} subtitle - e.g. "REFS • JFK • 12Z 2026-09-24"
 * @param {string} filename - without extension
 */
export function exportChartPng(param, subtitle, filename) {
    const chart = chartInstances[param];
    if (!chart) return;

    const info = CONFIG.params[param];
    const unit = info.type === 'wind' ? getWindUnit() : info.unit;
    const css = getComputedStyle(document.documentElement);
    const color = name => css.getPropertyValue(name).trim();
    // The canvas is in device pixels: scale the title block to match
    const dpr = window.devicePixelRatio || 1;
    const font = (weight, px) => `${weight} ${px * dpr}px Anybody, system-ui, sans-serif`;

    const src = chart.canvas;
    const top = 60 * dpr, bottom = 30 * dpr;
    const out = document.createElement('canvas');
    out.width = src.width;
    out.height = src.height + top + bottom;
    const ctx = out.getContext('2d');

    ctx.fillStyle = color('--surface');
    ctx.fillRect(0, 0, out.width, out.height);
    ctx.textAlign = 'center';
    ctx.fillStyle = color('--text');
    ctx.font = font('bold', 20);
    ctx.fillText(info.name, out.width / 2, 28 * dpr);
    ctx.fillStyle = color('--text-dim');
    ctx.font = font('normal', 14);
    ctx.fillText(`${subtitle} • ${unit}`, out.width / 2, 48 * dpr);
    ctx.drawImage(src, 0, top);
    ctx.font = font('normal', 11);
    ctx.textAlign = 'right';
    ctx.fillText(location.host, out.width - 10 * dpr, out.height - 10 * dpr);

    const link = document.createElement('a');
    link.download = `${filename}.png`;
    link.href = out.toDataURL('image/png');
    link.click();
}
