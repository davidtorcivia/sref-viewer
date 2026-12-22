/**
 * Plume viewer: state, layout and data loading
 */

import {
    CONFIG, RUNS, READY_LAG_HOURS, store, getLatestRunWithDate, previousCycle,
    isMobile, setWindUnit, getWindUnit, convertWind, formatValue, cycleEpoch
} from './config.js?v=__V__';
import { fetchRun, hasSnowForecast, getEnsembleStats } from './api.js?v=__V__';
import { createChart, toggleCore, destroyAllCharts, exportChartPng, setZone, zone } from './charts.js?v=__V__';
import { applySiteSettings } from './site.js?v=__V__';

// ============ State ============
// A place is an airport or any spot: {path: 'JFK' | '40.713,-74.006', label, tz (once known)}
const PLACE_KEY = 'wx-plume-place';
const airport = code => ({ path: code, label: code });
const spot = (lat, lon, name) => ({ path: `${lat.toFixed(3)},${lon.toFixed(3)}`, label: name || `${lat.toFixed(2)}, ${lon.toFixed(2)}` });
function savedPlace() {
    try {
        const p = JSON.parse(store.get(PLACE_KEY));
        if (p?.path && p.label) return p;
    } catch { /* none saved */ }
    return airport(store.get('sref-last-station') || 'JFK');
}

const state = {
    place: savedPlace(),
    date: null,
    run: null,
    data: {},                      // param -> ensemble data for the shown run
    hasSnow: false,
    currentView: { snow: 'total', precip: 'total' },
    previousRuns: {},              // run hour -> { param: data } for the preceding cycles
    visibleRuns: {},               // run hour -> overlay shown (default: shown)
    // Bands are the only legible default at phone widths
    chartViewMode: store.get('wx-plume-mode') || (isMobile() ? 'bands' : 'both'),
    load: null,                    // AbortController of the load in progress
    following: true,               // showing the latest run: auto-advance to new ones
    behind: false,                 // the latest run was not out yet: showing the one before it
};

const COMPARE_CYCLES = 3;
const isRunVisible = run => state.visibleRuns[run] ?? true;   // the previous runs show unless turned off

// Each previous run has its own hue (--run-1 is the most recent previous
// cycle): the Compare chips here, the lines and readout dots in charts.js
const runToken = i => `--run-${i + 1}`;

const $ = id => document.getElementById(id);
const elements = {};

function setPressed(buttons, isOn) {
    for (const b of buttons) {
        const on = Boolean(isOn(b));
        b.classList.toggle('active', on);
        b.setAttribute('aria-pressed', String(on));
    }
}

// ============ Initialization ============
function init() {
    for (const id of ['pageTitle', 'mainContent', 'stationBtns', 'placeInput', 'placeResults', 'dateInput', 'runSelect',
        'timeDisplay', 'reloadBtn', 'weatherSummary', 'trendText', 'status', 'lastUpdate', 'nextRun', 'helpDialog']) {
        elements[id] = $(id);
    }
    elements.defaultTitle = elements.pageTitle.textContent.trim();

    // Share links carry the place (?at=lat,lon&name= or ?station=) and, when pinned, run/date
    const url = new URLSearchParams(location.search);
    const at = /^(-?\d{1,2}(?:\.\d+)?),(-?\d{1,3}(?:\.\d+)?)$/.exec(url.get('at') || '');
    if (at) state.place = { ...spot(Number(at[1]), Number(at[2]), (url.get('name') || '').slice(0, 60)), tz: url.get('tz') };
    else if (/^[A-Za-z]{3,4}$/.test(url.get('station') || '')) state.place = airport(url.get('station').toUpperCase());
    Object.assign(state, getLatestRunWithDate());
    // (a link from the SREF days names one of its runs, at 03, 09, 15 or 21Z: the latest instead)
    if (RUNS.includes(url.get('run')) && /^\d{4}-\d{2}-\d{2}$/.test(url.get('date') || '')) {
        Object.assign(state, { run: url.get('run'), date: url.get('date') });
    }

    elements.dateInput.max = new Date().toISOString().slice(0, 10);

    elements.stationBtns.addEventListener('click', e => {
        if (e.target.dataset.val) selectPlace(airport(e.target.dataset.val));
    });
    $('placeForm').addEventListener('submit', e => { e.preventDefault(); searchPlace(); });
    elements.placeInput.addEventListener('input', () => { elements.placeResults.hidden = true; });
    elements.placeInput.addEventListener('focus', () => elements.placeInput.select());
    document.addEventListener('click', e => { if (!e.target.closest('#placeForm')) elements.placeResults.hidden = true; });
    document.addEventListener('keydown', e => { if (e.key === 'Escape') elements.placeResults.hidden = true; });
    elements.dateInput.addEventListener('change', e => {
        if (!e.target.value) return;
        state.date = e.target.value;
        state.behind = false;
        loadAllCharts();
    });
    elements.runSelect.addEventListener('change', e => {
        state.run = e.target.value;
        state.behind = false;
        loadAllCharts();
    });
    elements.reloadBtn.addEventListener('click', loadAllCharts);
    $('shareBtn').addEventListener('click', shareLink);
    $('helpBtn').addEventListener('click', () => elements.helpDialog.showModal());
    // Backdrop click closes (the inner wrapper fills the dialog box)
    elements.helpDialog.addEventListener('click', e => {
        if (e.target === elements.helpDialog) elements.helpDialog.close();
    });

    updateTimeDisplay();
    setInterval(() => {
        updateTimeDisplay();
        if (elements.nextRun.textContent) renderNextRun();
        checkForNewRun();
    }, 60000);
    document.addEventListener('visibilitychange', checkForNewRun);

    // Rebuild on width changes only: mobile browsers fire resize when the
    // address bar shows/hides, and rebuilding mid-scroll causes jank
    let resizeTimeout;
    let lastWidth = window.innerWidth;
    window.addEventListener('resize', () => {
        clearTimeout(resizeTimeout);
        resizeTimeout = setTimeout(() => {
            if (window.innerWidth === lastWidth) return;
            lastWidth = window.innerWidth;
            updateTimeDisplay();
            rebuildCharts();
        }, 250);
    });
    // Chart colors are baked in at creation: redraw on theme switch. The
    // system setting only applies while no choice is saved.
    $('themeBtn').addEventListener('click', () =>
        setTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark', true));
    window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', e => {
        if (!store.get('sref-theme')) setTheme(e.matches ? 'dark' : 'light');
    });
    setTheme(document.documentElement.dataset.theme);

    // Settings only affect chrome: don't hold the first data fetch for them
    applySiteSettings().then(s => {
        if (s.defaultStations?.length) renderStationButtons(s.defaultStations);
    });

    loadAllCharts();
}

function setTheme(theme, save = false) {
    const changed = document.documentElement.dataset.theme !== theme;
    document.documentElement.dataset.theme = theme;
    if (save) store.set('sref-theme', theme);
    $('themeColor').content = theme === 'dark' ? '#151413' : '#f3f0e8';
    $('themeBtn').setAttribute('aria-label', `Switch to ${theme === 'dark' ? 'light' : 'dark'} theme`);
    if (changed) rebuildCharts();
}

function renderStationButtons(stations) {
    elements.stationBtns.querySelectorAll('button[data-val]').forEach(b => b.remove());
    for (const s of stations) {
        const b = Object.assign(document.createElement('button'), { textContent: s });
        b.dataset.val = s;
        elements.stationBtns.append(b);
    }
    syncControls();
}

/** Reflect state in the header controls and the address bar. */
function syncControls() {
    setPressed(elements.stationBtns.querySelectorAll('button[data-val]'), b => b.dataset.val === state.place.path);
    if (document.activeElement !== elements.placeInput) elements.placeInput.value = state.place.label;
    elements.runSelect.replaceChildren(...RUNS.map(r => new Option(`${r}Z`, r)));
    elements.runSelect.value = state.run;
    elements.dateInput.value = state.date;

    // The address bar pins run/date only when they aren't the latest, so a
    // reload or bookmark keeps following new runs
    const latest = getLatestRunWithDate();
    state.following = state.behind || (latest.run === state.run && latest.date === state.date);
    history.replaceState(null, '', shareUrl(!state.following));
}

// ============ New runs ============
let probing = false;
let lastProbe = 0;
const PROBE_INTERVAL = 5 * 60000;  // a probe can start a server-side build

/**
 * While the latest run is on screen, move to the next one once it's out.
 * "Ready" is an estimate, so ask for it first: never swap a good run for an
 * empty one.
 */
async function checkForNewRun() {
    elements.dateInput.max = new Date().toISOString().slice(0, 10);
    if (document.hidden || !state.following || probing || Date.now() - lastProbe < PROBE_INTERVAL) return;
    const { place } = state;
    const latest = getLatestRunWithDate();
    if (latest.run === state.run && latest.date === state.date) return;
    probing = true;
    lastProbe = Date.now();
    try {
        await fetchRun(place.path, latest.run, latest.date);
        // The user may have moved on while the probe ran
        if (!state.following || state.place !== place) return;
        Object.assign(state, latest, { behind: false });
        loadAllCharts();
    } catch { /* not published yet: try again next minute */ }
    finally { probing = false; }
}

/** "Next run 18Z ~5:00 PM" from the cycle spacing and ready lag */
function renderNextRun() {
    const latest = getLatestRunWithDate();
    const next = previousCycle(latest.date, latest.run, -1);
    const cycle = cycleEpoch(next.date, next.run);
    // Rounded to 5 min: the lag is an estimate, not a schedule
    const readyAt = new Date(Math.round((cycle + READY_LAG_HOURS * 3600000) / 300000) * 300000);
    elements.nextRun.textContent = `Next ${next.run}Z ~${readyAt.toLocaleTimeString('en-US', {
        hour: 'numeric', minute: '2-digit', timeZone: zone, timeZoneName: 'short'
    })}`;
}

function shareUrl(pinRun = true) {
    const { path, label, tz } = state.place;
    const p = new URLSearchParams(path.includes(',') ? { at: path, name: label, ...(tz ? { tz } : {}) } : { station: path });
    if (pinRun) {
        p.set('run', state.run);
        p.set('date', state.date);
    }
    return `${location.pathname}?${p}`.replace(/%2C/g, ',');
}

async function shareLink() {
    const btn = $('shareBtn');
    // A shared forecast is pinned to the run on screen
    const link = new URL(shareUrl(), location.href).href;
    try {
        await navigator.clipboard.writeText(link);
        btn.textContent = 'Copied!';
        setTimeout(() => { btn.textContent = 'Share'; }, 1500);
    } catch {
        prompt('Copy this link:', link);
    }
}

// ============ Event Handlers ============
function selectPlace(place) {
    elements.placeResults.hidden = true;
    elements.placeInput.blur();
    state.place = place;
    store.set(PLACE_KEY, JSON.stringify(place));
    loadAllCharts();
}

/** An airport code goes straight there; anything else is looked up, and asked about when it is not one place */
async function searchPlace() {
    const text = elements.placeInput.value.trim();
    if (text.length < 2 || text === state.place.label) return;
    const show = (...nodes) => { elements.placeResults.replaceChildren(...nodes); elements.placeResults.hidden = false; };
    const note = t => Object.assign(document.createElement('p'), { textContent: t });
    show(note('Searching…'));
    try {
        const at = /^(-?\d{1,2}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)$/.exec(text);
        if (at) return selectPlace(spot(Number(at[1]), Number(at[2])));
        if (/^[A-Za-z]{3,4}$/.test(text) && (await fetch(`/api/place/${text}`)).ok) return selectPlace(airport(text.toUpperCase()));
        const res = await fetch(`/api/geocode?q=${encodeURIComponent(text)}`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const found = (await res.json()).slice(0, 6);
        if (elements.placeInput.value.trim() !== text) return;
        if (!found.length) return show(note('Nothing found. Try a city and state, a ZIP code or an airport code.'));
        const go = r => selectPlace(spot(r.lat, r.lon, r.name));
        if (found.length === 1) return go(found[0]);
        show(...found.map(r => {
            const b = Object.assign(document.createElement('button'), { type: 'button', textContent: r.name, title: r.detail || r.name });
            b.append(Object.assign(document.createElement('small'), { textContent: r.detail || '' }));
            b.addEventListener('click', () => go(r));
            return b;
        }));
        elements.placeResults.querySelector('button').focus();
    } catch {
        show(note('Place search is unavailable. Airport codes and "lat,lon" still work.'));
    }
}

// ============ Header ============
function updateTimeDisplay() {
    const fmt = (timeZone, hour12, timeZoneName) => new Date().toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit', timeZone, hour12, timeZoneName });
    elements.timeDisplay.textContent = isMobile()
        ? fmt(zone, true)
        : `${fmt(zone, true, 'short')} / ${fmt('UTC', false)}Z`;
}

function renderTitle() {
    elements.pageTitle.textContent = elements.defaultTitle;
    if (state.hasSnow) {
        elements.pageTitle.appendChild(Object.assign(document.createElement('span'), { className: 'snow-alert', textContent: 'SNOW' }));
    }
}

function setStatus(text, busy = false) {
    elements.status.replaceChildren(text);
    if (busy) elements.status.prepend(Object.assign(document.createElement('span'), { className: 'spinner' }));
}

// ============ Layout ============
const LINES = [
    { key: 'MEM', label: 'Members', tooltip: 'The five REFS members, each its own forecast' },
    { key: 'RRFS', label: 'RRFS', tooltip: 'The deterministic RRFS run (dashed)' },
    { key: 'Mean', label: 'Best', tooltip: 'Best estimate, and the range it lands in 8 times in 10' },
];

const zoneName = () => new Intl.DateTimeFormat('en-US', { timeZone: zone, timeZoneName: 'longGeneric' }).formatToParts(new Date())
    .find(p => p.type === 'timeZoneName').value;

function buildLayout() {
    destroyAllCharts();
    pendingRenders.clear();
    chartObserver?.disconnect();

    const sections = [];
    if (state.hasSnow) {
        sections.push({ id: 'snow-section', title: 'Snowfall', featured: true, params: ['Total-SNO', '3hrly-SNO'], viewType: 'snow' });
    }
    sections.push({ id: 'temp-section', title: 'Temperature', params: ['3hrly-TMP'] });
    sections.push({ id: 'precip-section', title: 'Precipitation', params: ['Total-QPF', '3hrly-QPF'], viewType: 'precip' });
    sections.push({ id: 'wind-section', title: 'Wind', params: ['3h-10mWND'] });

    elements.mainContent.innerHTML = sections.map(section => {
        const view = state.currentView[section.viewType];
        const activeParam = section.viewType ? section.params[view === 'total' ? 0 : 1] : section.params[0];

        return `
            <section class="chart-section" id="${section.id}">
                <div class="section-header">
                    <h2 class="section-title">${section.title}</h2>
                    ${section.viewType ? `
                        <div class="view-toggle" data-type="${section.viewType}">
                            <button class="${view === 'total' ? 'active' : ''}" aria-pressed="${view === 'total'}" data-view="total">Total</button>
                            <button class="${view === '3h' ? 'active' : ''}" aria-pressed="${view === '3h'}" data-view="3h">3-Hour</button>
                        </div>
                    ` : ''}
                    <div class="mean-legend"><div class="mean-line"></div> Best estimate</div>
                </div>
                ${section.params.map((param, idx) => {
            const info = CONFIG.params[param];
            const isWind = info.type === 'wind';
            // 3-hour snow has no learned range: what the runs say instead
            const ranged = param !== '3hrly-SNO';
            const [loLabel, hiLabel, midLabel] = ranged ? ['1 in 10 below', '1 in 10 above', 'Best estimate'] : ['Lowest run', 'Highest run', 'Average'];
            return `
                        <div class="chart-card ${section.featured && idx === 0 ? 'featured' : ''}"
                             id="card-${param}" data-param="${param}" data-type="${info.type}" ${param !== activeParam ? 'hidden' : ''}>
                            <div class="chart-header">
                                <div class="chart-title-area">
                                    <h3 class="chart-title">${info.name}</h3>
                                    ${isWind ? `
                                        <div class="seg seg-sm" id="wind-unit" role="group" aria-label="Wind unit">
                                            ${['kts', 'mph'].map(u => `<button class="${u === getWindUnit() ? 'active' : ''}" aria-pressed="${u === getWindUnit()}" data-unit="${u}">${u}</button>`).join('')}
                                        </div>` : `<div class="chart-subtitle">${info.unit}</div>`}
                                </div>
                                <div class="chart-actions">
                                    ${LINES.map(line => `
                                        <button class="active tooltip-trigger" aria-pressed="true" data-core="${line.key}" data-param="${param}" data-tooltip="${line.tooltip}">${line.label}</button>
                                    `).join('')}
                                </div>
                            </div>
                            <div class="chart-readout" id="readout-${param}"></div>
                            <div class="chart-body">
                                <div class="loading" id="loading-${param}">
                                    <div class="skeleton skeleton-chart"></div>
                                </div>
                                <canvas id="chart-${param}" role="img" aria-label="${info.name} ensemble plume"></canvas>
                            </div>
                            <div class="axis-label">Forecast time (${zoneName()})</div>
                            <div class="summary-row" id="summary-${param}" hidden>
                                ${[['mean', `${midLabel}${param.startsWith('Total') ? '' : ', peak'}`], ['min', loLabel], ['max', hiLabel], ['spread', 'Spread']]
                    .map(([key, label]) => `
                                    <div class="summary-item">
                                        <span class="summary-label">${label}</span>
                                        <span class="summary-value ${info.type}" id="${key}-${param}">--</span>
                                    </div>`).join('')}
                                <button class="download-btn" data-param="${param}" title="Download as PNG"><span class="caret" data-dir="down"></span>Save</button>
                            </div>
                        </div>
                    `;
        }).join('')}
            </section>
        `;
    }).join('');

    attachEventHandlers();
}

function attachEventHandlers() {
    document.querySelectorAll('.view-toggle').forEach(toggle => {
        toggle.addEventListener('click', e => {
            if (!e.target.dataset.view) return;
            state.currentView[toggle.dataset.type] = e.target.dataset.view;
            setPressed(toggle.querySelectorAll('button'), b => b === e.target);
            const showTotal = e.target.dataset.view === 'total';
            toggle.closest('.chart-section').querySelectorAll('.chart-card').forEach(card => {
                card.hidden = card.dataset.param.startsWith('Total') !== showTotal;
            });
        });
    });

    document.querySelectorAll('.chart-actions button[data-core]').forEach(btn => {
        btn.addEventListener('click', () => {
            setPressed([btn], () => !btn.classList.contains('active'));
            toggleCore(btn.dataset.param, btn.dataset.core);
        });
    });

    document.querySelectorAll('.download-btn').forEach(btn => {
        btn.addEventListener('click', () => {
            exportChartPng(btn.dataset.param,
                `REFS • ${state.place.label} • ${state.run}Z ${state.date}`,
                `REFS_${state.place.label.replace(/[^\w-]+/g, '-')}_${state.date}_${state.run}Z_${btn.dataset.param}`);
        });
    });

    $('wind-unit')?.addEventListener('click', e => {
        const unit = e.target.dataset.unit;
        if (!unit || unit === getWindUnit()) return;
        setWindUnit(unit);
        setPressed($('wind-unit').querySelectorAll('button'), b => b.dataset.unit === unit);
        const data = state.data['3h-10mWND'];
        if (data) {
            drawChart('3h-10mWND', data);
            updateSummary('3h-10mWND', data);
        }
    });
}

// ============ Lazy Chart Rendering ============
// Fetching is cheap (cached JSON) but instantiating the charts is not:
// charts below the fold render when they scroll near the viewport.
const pendingRenders = new Map(); // param -> data
let chartObserver = null;

const drawChart = (param, data) => createChart(param, data, getOverlayData(param), state.chartViewMode);

function ensureChartObserver() {
    chartObserver ??= new IntersectionObserver((entries) => {
        for (const entry of entries) {
            if (!entry.isIntersecting) continue;
            const param = entry.target.dataset.param;
            const data = pendingRenders.get(param);
            if (data) {
                pendingRenders.delete(param);
                drawChart(param, data);
            }
            chartObserver.unobserve(entry.target);
        }
    }, { rootMargin: '250px' });
    return chartObserver;
}

function renderChart(param, data) {
    $(`loading-${param}`)?.classList.add('hidden');
    updateSummary(param, data);

    const card = $(`card-${param}`);
    const rect = card?.getBoundingClientRect();
    if (!card || (rect.top < window.innerHeight + 250 && rect.bottom > -250)) {
        drawChart(param, data);
    } else {
        pendingRenders.set(param, data);
        ensureChartObserver().observe(card);
    }
}

function rebuildCharts() {
    if (Object.keys(state.data).length === 0) return;
    buildLayout();
    for (const [param, data] of Object.entries(state.data)) renderChart(param, data);
}

// ============ Data Loading ============
/**
 * Load the selected run. A newer load aborts this one: every step after an
 * await checks the signal before touching state or the DOM.
 */
async function loadAllCharts() {
    state.load?.abort();
    const load = state.load = new AbortController();
    const { signal } = load;
    const { place, run, date } = state;
    if (place.tz) setZone(place.tz);
    updateTimeDisplay();
    // The place's own time zone, needed before anything is drawn with a time on it
    const located = place.tz ? null : fetch(`/api/place/${place.path}`, { signal }).then(r => (r.ok ? r.json() : null)).catch(() => null);

    syncControls();
    state.data = {};
    state.previousRuns = {};
    elements.trendText.textContent = '';
    setStatus('Loading…', true);
    const stopProgress = watchProgress(run, date, signal);

    try {
        let failure = null;
        const [all, where] = await Promise.all([fetchRun(place.path, run, date, signal).catch(err => { failure = err; return null; }), located]);
        if (signal.aborted) return;
        if (where?.tz) {
            place.tz = where.tz;
            setZone(where.tz);
            updateTimeDisplay();
        }
        // The newest run can be later than usual: the one before it until it is out
        const latest = getLatestRunWithDate();
        if (!all && !state.behind && run === latest.run && date === latest.date) {
            Object.assign(state, previousCycle(date, run), { behind: true });
            return loadAllCharts();
        }
        state.hasSnow = hasSnowForecast(all?.['Total-SNO']);
        renderTitle();
        buildLayout();
        renderComparisonControls();

        const params = state.hasSnow ? CONFIG.snowOrder : CONFIG.defaultOrder;
        const ok = params.map(p => showChart(p, all?.[p], failure)).some(Boolean);
        setStatus(ok ? `REFS • ${place.label} • ${run}Z ${date}`
            : `No REFS data for ${place.label}, ${run}Z ${date}. REFS covers the lower 48 and Hawaii; this run may not be out, or be too old to fetch.`);
        renderNextRun();
        elements.lastUpdate.textContent = `Updated ${new Date().toLocaleTimeString('en-US', {
            hour: 'numeric', minute: '2-digit', timeZone: zone, timeZoneName: 'short'
        })}`;
        updateWeatherSummary(ok);
        if (!ok) return $('ptypeStrip')?.remove();

        showPtypeStrip(all.ptype);
        fetchPreviousRuns(place, signal);
    } finally {
        stopProgress();
    }
}

function showChart(param, data, failure) {
    if (data && Object.keys(data).length > 0) {
        state.data[param] = data;
        renderChart(param, data);
        return true;
    }
    const label = Object.assign(document.createElement('span'), { className: 'error', textContent: 'No data' });
    const detail = Object.assign(document.createElement('small'), { className: 'error-detail', textContent: failure?.message || 'Nothing for this place' });
    $(`loading-${param}`)?.replaceChildren(label, detail);
    return false;
}

function updateSummary(param, data) {
    const summaryEl = $(`summary-${param}`);
    const stats = getEnsembleStats(data, !param.startsWith('Total'));
    if (!stats || !summaryEl) return;

    const type = CONFIG.params[param].type;
    const fmt = v => formatValue(type, type === 'wind' ? convertWind(v) : v);
    $(`mean-${param}`).textContent = stats.mean !== null ? fmt(stats.mean) : '--';
    $(`max-${param}`).textContent = fmt(stats.max);
    $(`min-${param}`).textContent = fmt(stats.min);
    $(`spread-${param}`).textContent = fmt(stats.spread);
    summaryEl.hidden = false;
}

/** While a run is being built server-side, show how far along it is. Returns a stop fn. */
function watchProgress(run, date, signal) {
    let stopped = false;
    const timer = setInterval(async () => {
        try {
            const p = await (await fetch(`/api/refs/status/${run}?date=${date}`, { signal })).json();
            // A response landing after loading finished must not repaint the final status
            if (stopped || signal.aborted || !p.busy) return;
            setStatus(`Fetching the ${run}Z run: ${p.of ? `${Math.round(p.done / p.of * 100)}%` : 'starting'} (${p.elapsed}s)`, true);
        } catch { /* status is best-effort */ }
    }, 1000);
    return () => { stopped = true; clearInterval(timer); };
}

// ============ Run Comparison ============
/** The cycles before the one shown, most recent first */
function comparisonCycles() {
    return Array.from({ length: COMPARE_CYCLES }, (_, i) => previousCycle(state.date, state.run, i + 1));
}

function getOverlayData(param) {
    const overlays = [];
    for (const [i, { run }] of comparisonCycles().entries()) {
        const mean = state.previousRuns[run]?.[param]?.['Mean'];
        if (isRunVisible(run) && mean) {
            overlays.push({ label: `${run}Z Mean`, data: mean, rank: i });
        }
    }
    return overlays;
}

function renderComparisonControls() {
    let controls = $('runComparison');
    if (!controls) {
        controls = Object.assign(document.createElement('div'), { id: 'runComparison', className: 'run-comparison' });
        elements.weatherSummary.parentElement.appendChild(controls);
    }

    const modes = [
        ['spaghetti', 'Lines', 'Show every run as a line'],
        ['bands', 'Bands', 'Show the range it lands in 8 times in 10'],
        ['both', 'Both', 'Show both lines and bands'],
    ];
    controls.innerHTML = `
        <span class="comp-label">Compare</span>
        ${comparisonCycles().map(({ run, date }, i) => `
            <label class="run-toggle" style="--dot: var(${runToken(i)})" title="${date} ${run}Z run">
                <input type="checkbox" value="${run}" ${isRunVisible(run) ? 'checked' : ''}>
                ${run}Z
            </label>
        `).join('')}
        <div class="chart-mode-toggle">
            <span class="comp-label">Chart</span>
            <div class="seg" role="group" aria-label="Chart style">
            ${modes.map(([mode, label, title]) => `
                <button class="mode-btn ${state.chartViewMode === mode ? 'active' : ''}" aria-pressed="${state.chartViewMode === mode}"
                    data-mode="${mode}" title="${title}">${label}</button>
            `).join('')}
            </div>
        </div>
    `;

    controls.querySelectorAll('input').forEach(input => {
        input.addEventListener('change', () => {
            state.visibleRuns[input.value] = input.checked;
            rebuildCharts();
        });
    });

    controls.querySelectorAll('.mode-btn').forEach(btn => {
        btn.addEventListener('click', () => {
            if (btn.dataset.mode === state.chartViewMode) return;
            state.chartViewMode = btn.dataset.mode;
            store.set('wx-plume-mode', state.chartViewMode);
            setPressed(controls.querySelectorAll('.mode-btn'), b => b === btn);
            rebuildCharts();
        });
    });
}

function caret(dir) {
    const el = document.createElement('span');
    el.className = 'caret';
    el.dataset.dir = dir;
    return el;
}

const trendParam = () => state.hasSnow ? 'Total-SNO' : 'Total-QPF';

async function fetchPreviousRuns(place, signal) {
    const cycles = comparisonCycles();
    await Promise.all(cycles.map(async ({ run, date }) => {
        const all = await fetchRun(place.path, run, date, signal).catch(() => null);   // that one isn't available
        if (all && !signal.aborted) state.previousRuns[run] = all;
    }));
    if (signal.aborted) return;
    updateTrendText();
    if (cycles.some(c => isRunVisible(c.run))) rebuildCharts();
}

// ============ Weather Summary ============
// Range widths (inches) that count as narrow and moderate
const CONFIDENCE = { snow: [1, 3], precip: [0.25, 0.75] };

function confidence(type, spread) {
    const [high, moderate] = CONFIDENCE[type];
    if (spread < high) return { text: 'narrow range', cls: 'high-confidence' };
    if (spread < moderate) return { text: 'moderate range', cls: 'moderate-confidence' };
    return { text: 'wide range', cls: 'low-confidence' };
}

function updateWeatherSummary(hasData) {
    const el = elements.weatherSummary;
    if (!hasData) {
        el.textContent = 'No forecast data';
        return;
    }
    const snow = getEnsembleStats(state.data['Total-SNO'], false);
    const rain = getEnsembleStats(state.data['Total-QPF'], false);
    let lead, stats, type, digits;
    // Likely: even the low end of the range has some
    if (snow && snow.max >= 0.5) [lead, stats, type, digits] = [snow.min >= 0.1 ? 'Snow likely:' : 'Snow possible:', snow, 'snow', 1];
    else if (rain && rain.max > 0.1) [lead, stats, type, digits] = [rain.min >= 0.01 ? 'Rain likely:' : 'Rain possible:', rain, 'precip', 2];
    else {
        el.textContent = 'Little or no rain or snow expected';
        return;
    }
    const c = confidence(type, stats.spread);
    const span = lead.includes('likely') ? `${stats.min.toFixed(digits)}\u2013${stats.max.toFixed(digits)} in, 8 times in 10`
        : `best estimate ${stats.mean.toFixed(digits)} in, up to ${stats.max.toFixed(digits)}`;
    el.innerHTML = `<strong>${lead}</strong> ${span}
        <span class="${c.cls}">${c.text}</span>`;
}

function updateTrendText() {
    const param = trendParam();
    const prev = previousCycle(state.date, state.run);
    const now = getEnsembleStats(state.data[param], false);
    const before = getEnsembleStats(state.previousRuns[prev.run]?.[param], false);
    if (!now || !before || now.mean === null || before.mean === null) return;

    const delta = now.mean - before.mean;
    if (Math.abs(delta) < (state.hasSnow ? 0.1 : 0.05)) return;
    const sign = delta > 0 ? '+' : '';
    elements.trendText.replaceChildren(caret(delta > 0 ? 'up' : 'down'),
        `Trending ${delta > 0 ? 'higher' : 'lower'} vs ${prev.run}Z (${sign}${delta.toFixed(state.hasSnow ? 1 : 2)} in)`);
}

// ============ Precip type ============
const PTYPE_DEFS = [
    // Same hues as the precipitation and snow charts (styles.css tokens)
    { key: 'snow', label: 'Snow', color: 'var(--c-snow)' },
    { key: 'rain', label: 'Rain', color: 'var(--c-rain)' },
    { key: 'zr', label: 'Frz rain', color: 'var(--c-ice)' },
    { key: 'ip', label: 'Sleet', color: 'var(--c-sleet)' },
];

/**
 * Timeline strip of the dominant precip type per step (>=40% of the runs)
 * plus transition text like "Rain Tue 7 PM > snow Tue 11 PM" (caret-joined).
 */
function showPtypeStrip(data) {
    const remove = () => $('ptypeStrip')?.remove();
    if (!Array.isArray(data)) return remove();

    const steps = data.map(pt => {
        const best = PTYPE_DEFS.reduce((a, t) => (pt[t.key] > (pt[a?.key] ?? 0) ? t : a), null);
        return { x: pt.x, type: best && pt[best.key] >= 0.4 ? best : null };
    });
    if (!steps.some(h => h.type)) return remove();

    // Merge consecutive steps into segments
    const segments = [];
    for (const h of steps) {
        const last = segments[segments.length - 1];
        if (last && last.type === h.type) last.count++;
        else segments.push({ type: h.type, count: 1, startX: h.x });
    }

    // Onset and type changes
    const fmtTime = x => new Date(x).toLocaleString('en-US', { weekday: 'short', hour: 'numeric', timeZone: zone });
    const events = [];
    let prevType = null;
    for (const seg of segments) {
        if (!seg.type || seg.type === prevType) continue;
        events.push(`${prevType ? seg.type.label.toLowerCase() : seg.type.label} ${fmtTime(seg.startX)}`);
        prevType = seg.type;
    }

    let strip = $('ptypeStrip');
    if (!strip) {
        strip = Object.assign(document.createElement('div'), { id: 'ptypeStrip', className: 'ptype-strip' });
        elements.weatherSummary.parentElement.appendChild(strip);
    }
    const text = Object.assign(document.createElement('div'), { className: 'ptype-text' });
    const shown = events.slice(0, 3);
    text.append('Precip type: ', ...(shown.length
        ? shown.flatMap((ev, i) => i ? [caret('right'), ev] : [ev])
        : ['brief/mixed']));
    const bar = Object.assign(document.createElement('div'), { className: 'ptype-bar' });
    for (const seg of segments) {
        const el = Object.assign(document.createElement('div'), {
            className: 'ptype-seg',
            title: `${seg.type ? seg.type.label : 'No precip'} from ${fmtTime(seg.startX)}`
        });
        el.style.flexGrow = String(seg.count);
        el.style.background = seg.type ? seg.type.color : 'transparent';
        bar.appendChild(el);
    }
    strip.replaceChildren(text, bar);
}

document.addEventListener('DOMContentLoaded', init);
