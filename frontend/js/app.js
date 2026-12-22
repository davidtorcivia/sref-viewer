/**
 * Plume viewer: state, layout and data loading
 */

import {
    CONFIG, RUNS, READY_LAG_HOURS, store, getLatestRunWithDate, previousCycle,
    isMobile, setWindUnit, getWindUnit, convertWind, formatValue, cycleEpoch
} from './config.js?v=__V__';
import { fetchRun, hasSnowForecast, getEnsembleStats } from './api.js?v=__V__';
import { createChart, toggleCore, destroyAllCharts, exportChartPng, setZone, setMapPlace, zone } from './charts.js?v=__V__';
import { applySiteSettings } from './site.js?v=__V__';
import { setTabPlace } from './nav.js?v=__V__';
import { fieldColor } from './signal.js?v=__V__';
import { rebase, totalChange } from './forecast.js?v=__V__';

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

// What the charts draw, saved as the chart mode: 'bands', 'spaghetti' (the runs as lines) or 'both'.
// Bands are the only legible default at phone widths
const MODE_KEY = 'wx-plume-mode';
function hiddenKinds() {
    const mode = store.get(MODE_KEY) || (isMobile() ? 'bands' : 'both');
    return new Set(mode === 'bands' ? ['MEM', 'RRFS'] : mode === 'spaghetti' ? ['Band'] : []);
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
    hidden: hiddenKinds(),         // what the charts leave out: 'Mean', 'Band', 'MEM', 'RRFS'
    load: null,                    // AbortController of the load in progress
    drawn: null,                   // {place, run, date} of the charts on screen
    following: true,               // on the latest run: moves on to new ones, until another is picked
    behind: 0,                     // runs back from the latest, which is not out yet (or we are offline)
};

/** Follow the latest run from here on */
const toLatest = () => Object.assign(state, getLatestRunWithDate(), { following: true, behind: 0 });

/** Show this run, following from it when it is the latest. False when there can be no such run */
function pickRun(run, date) {
    const cycle = cycleEpoch(date, run), latest = getLatestRunWithDate();
    // (a February 30th parses, as March 2nd)
    if (!RUNS.includes(run) || !(cycle <= Date.now()) || new Date(cycle).toISOString().slice(0, 10) !== date) return false;
    Object.assign(state, { run, date, behind: 0, following: run === latest.run && date === latest.date });
    return true;
}

/** Ask again: for the latest run while following it */
function reload() {
    if (state.following) toLatest();
    loadAllCharts();
}

const COMPARE_CYCLES = 3;
const isRunVisible = run => state.visibleRuns[run] ?? true;   // the previous runs show unless turned off

// Each previous run has its own hue (--run-1 is the most recent previous
// cycle): the Earlier runs chips here, the lines and readout dots in charts.js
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
        'timeDisplay', 'reloadBtn', 'weatherSummary', 'trendText', 'status', 'lastUpdate', 'nextRun', 'helpDialog', 'plTop', 'ptypeStrip', 'layerBar']) {
        elements[id] = $(id);
    }

    // Share links carry the place (?at=lat,lon&name= or ?station=) and, when pinned, run/date
    const url = new URLSearchParams(location.search);
    const at = /^(-?\d{1,2}(?:\.\d+)?),(-?\d{1,3}(?:\.\d+)?)$/.exec(url.get('at') || '');
    if (at) state.place = { ...spot(Number(at[1]), Number(at[2]), (url.get('name') || '').slice(0, 60)), tz: url.get('tz') };
    else if (/^[A-Za-z]{3,4}$/.test(url.get('station') || '')) state.place = airport(url.get('station').toUpperCase());
    toLatest();
    // (a link from the SREF days names one of its runs, at 03, 09, 15 or 21Z: the latest instead)
    if (/^\d{4}-\d{2}-\d{2}$/.test(url.get('date') || '')) pickRun(url.get('run'), url.get('date'));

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
        // today's evening run is not out in the morning: the latest is then
        if (!pickRun(state.run, e.target.value)) toLatest();
        loadAllCharts();
    });
    elements.runSelect.addEventListener('change', e => {
        if (!pickRun(e.target.value, state.date)) toLatest();
        loadAllCharts();
    });
    elements.reloadBtn.addEventListener('click', reload);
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
    if (changed) { rebuildCharts(); paintField(); }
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
        toLatest();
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
    elements.nextRun.textContent = `Next run, ${next.run}Z, about ${readyAt.toLocaleTimeString('en-US', {
        hour: 'numeric', minute: '2-digit', timeZone: zone, timeZoneName: 'short'
    })}.`;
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
    reload();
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
    const fmt = (timeZone, hour12, timeZoneName) => new Date().toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit', timeZone, hour12, timeZoneName });
    elements.timeDisplay.textContent = `Times are ${zoneName()}. Now ${fmt(zone, true, 'short')}, ${fmt('UTC', false)}Z.`;
}

/** The overview's color field: this run's own temperatures, start to end */
function paintField() {
    const mean = state.data['3hrly-TMP']?.Mean;
    const dark = document.documentElement.dataset.theme === 'dark';
    elements.plTop.style.background = mean?.length > 1
        ? `linear-gradient(90deg, ${mean.filter((_, i) => i % 2 === 0).map((p, i, a) => `${fieldColor(p.y, dark)} ${(i / (a.length - 1) * 100).toFixed(1)}%`).join(', ')})` : '';
}

function setStatus(text, busy = false) {
    elements.status.replaceChildren(text);
    if (busy) elements.status.prepend(Object.assign(document.createElement('span'), { className: 'spinner' }));
}

// ============ Layout ============
// The key to the charts, each entry a switch for what it names
const LAYERS = [
    { key: 'Mean', label: 'Best estimate', tip: 'The best single forecast' },
    { key: 'Band', label: '8 in 10', tip: 'Where it lands 8 times in 10, the darker middle half the time' },
    { key: 'MEM', label: 'Members', tip: 'The five REFS members, each its own forecast' },
    { key: 'RRFS', label: 'RRFS', tip: 'The deterministic RRFS run (dashed)' },
];

const zoneName = () => new Intl.DateTimeFormat('en-US', { timeZone: zone, timeZoneName: 'longGeneric' }).formatToParts(new Date())
    .find(p => p.type === 'timeZoneName').value;

const activeParam = section => (section.viewType && state.currentView[section.viewType] === '3h' ? section.params[1] : section.params[0]);

function buildLayout() {
    destroyAllCharts();
    pendingRenders.clear();
    chartObserver?.disconnect();

    const sections = [];
    if (state.hasSnow) sections.push({ id: 'snow-section', title: 'Snowfall', unit: 'in', params: ['Total-SNO', '3hrly-SNO'], viewType: 'snow' });
    sections.push({ id: 'temp-section', title: 'Temperature', unit: '°F', params: ['3hrly-TMP'] });
    sections.push({ id: 'precip-section', title: state.hasSnow ? 'Rain and melted snow' : 'Rain', unit: 'in', params: ['Total-QPF', '3hrly-QPF'], viewType: 'precip' });
    sections.push({ id: 'wind-section', title: 'Wind', params: ['3h-10mWND'] });

    const pressed = on => `class="${on ? 'active' : ''}" aria-pressed="${on}"`;
    elements.mainContent.dataset.count = sections.length;
    elements.mainContent.innerHTML = sections.map(section => {
        const shown = activeParam(section), view = state.currentView[section.viewType];
        return `
            <section class="chart-section" id="${section.id}">
                <div class="section-header">
                    <h2 class="section-title">${section.title}${section.unit ? ` <small>${section.unit}</small>` : ''}</h2>
                    ${section.viewType ? `
                        <div class="view-toggle" data-type="${section.viewType}" role="group" aria-label="Total or per 3 hours">
                            <button ${pressed(view === 'total')} data-view="total">Total</button>
                            <button ${pressed(view === '3h')} data-view="3h">3-hour</button>
                        </div>` : ''}
                    ${section.id === 'wind-section' ? `
                        <div class="view-toggle" id="wind-unit" role="group" aria-label="Wind unit">
                            ${['kts', 'mph'].map(u => `<button ${pressed(u === getWindUnit())} data-unit="${u}">${u}</button>`).join('')}
                        </div>` : ''}
                    <button class="download-btn" data-params="${section.params.join(' ')}" title="Save this chart as a PNG">Save</button>
                </div>
                ${section.params.map(param => {
            const info = CONFIG.params[param];
            return `
                        <div class="chart-card" id="card-${param}" data-param="${param}" data-type="${info.type}" ${param !== shown ? 'hidden' : ''}>
                            <div class="take" id="take-${param}"></div>
                            <div class="chart-readout" id="readout-${param}"></div>
                            <div class="chart-body">
                                <div class="loading" id="loading-${param}">
                                    <div class="skeleton skeleton-chart"></div>
                                </div>
                                <canvas id="chart-${param}" role="img" tabindex="0" aria-label="${info.name} ensemble plume. Arrow keys step through the hours."></canvas>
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
    document.querySelectorAll('.view-toggle[data-type]').forEach(toggle => {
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

    document.querySelectorAll('.download-btn').forEach(btn => {
        btn.addEventListener('click', () => {
            const param = btn.dataset.params.split(' ').find(p => !$(`card-${p}`).hidden);
            exportChartPng(param,
                `REFS • ${state.drawn.place.label} • ${state.drawn.run}Z ${state.drawn.date}`,
                `REFS_${state.drawn.place.label.replace(/[^\w-]+/g, '-')}_${state.drawn.date}_${state.drawn.run}Z_${param}`);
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
            renderTake('3h-10mWND', data);
        }
    });
}

// ============ Lazy Chart Rendering ============
// Fetching is cheap (cached JSON) but instantiating the charts is not:
// charts below the fold render when they scroll near the viewport.
const pendingRenders = new Map(); // param -> data
let chartObserver = null;

const drawChart = (param, data) => createChart(param, data, getOverlayData(param), 'both', [...state.hidden]);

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
    renderTake(param, data);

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
    elements.pageTitle.textContent = place.label;
    document.title = `${place.label} · Plumes`;
    state.data = {};
    state.previousRuns = {};
    // A new run at the same place leaves the last charts up, dimmed; another place's must not stay under its name
    if (state.drawn?.place.path !== place.path || !elements.mainContent.querySelector('.chart-section')) {
        state.drawn = null;
        buildLayout();
        tellSummary('Loading the forecast');
        elements.trendText.textContent = '';
        elements.ptypeStrip.replaceChildren();
    }
    renderLayers();
    for (const el of [elements.mainContent, elements.plTop]) el.setAttribute('aria-busy', 'true');
    elements.lastUpdate.textContent = elements.nextRun.textContent = '';
    setStatus(`Loading the ${run}Z run…`, true);
    const stopProgress = watchProgress(run, date, signal);

    try {
        let failure = null;
        // What is still ahead, for the summary: only the latest run's odds say
        const odds = state.following ? Promise.resolve(located)
            .then(w => (place.path.includes(',') ? place.path.split(',') : [place.lat ?? w.lat, place.lon ?? w.lon]))
            .then(([lat, lon]) => fetch(`/api/odds?lat=${lat}&lon=${lon}`, { signal: AbortSignal.any([signal, AbortSignal.timeout(8000)]) }))
            .then(r => (r.ok ? r.json() : null)).catch(() => null) : null;
        const [all, where] = await Promise.all([fetchRun(place.path, run, date, signal).catch(err => { failure = err; return null; }), located]);
        if (signal.aborted) return;
        if (where?.tz) {
            Object.assign(place, { tz: where.tz, lat: where.lat, lon: where.lon });
            setZone(where.tz);
            updateTimeDisplay();
        }
        const at = place.path.includes(',') ? place.path.split(',').map(Number) : [place.lat, place.lon];
        setMapPlace(...at);
        setTabPlace({ lat: at[0], lon: at[1], name: place.label, tz: place.tz, station: place.path.includes(',') ? undefined : place.path });
        // The newest run can be later than usual: the one before it until it is out. Offline, the newest one kept.
        // (a place outside the forecast area, or asking too often, is no better with another run)
        const offline = failure?.offline || (failure instanceof TypeError && navigator.onLine === false);
        if (!all && state.following && ![400, 429].includes(failure?.status) && state.behind < (offline ? 4 : 1)) {
            Object.assign(state, previousCycle(date, run), { behind: state.behind + 1 });
            return loadAllCharts();
        }
        state.hasSnow = hasSnowForecast(all?.['Total-SNO']);
        const params = (state.hasSnow ? CONFIG.snowOrder : CONFIG.defaultOrder).filter(p => Object.keys(all?.[p] || {}).length);
        for (const el of [elements.mainContent, elements.plTop]) el.removeAttribute('aria-busy');
        renderNextRun();
        if (!params.length) {
            tellSummary(offline ? 'You are offline' : 'No plumes to show');
            setStatus(`${run}Z run, ${dateText(date)}.`);
            elements.ptypeStrip.replaceChildren();
            paintField();
            elements.trendText.textContent = '';
            state.drawn = null;
            return showMissing(failure, offline);
        }
        for (const p of params) state.data[p] = all[p];
        state.drawn = { place, run, date };
        buildLayout();
        for (const p of params) renderChart(p, all[p]);
        const ahead = await odds;
        if (signal.aborted) return;
        updateWeatherSummary(ahead);
        paintField();
        const kept = navigator.onLine === false ? 'You are offline: showing the' : 'REFS';
        setStatus(`${kept} ${run}Z run, ${dateText(date)}.`);
        elements.lastUpdate.textContent = `Loaded ${new Date().toLocaleTimeString('en-US', {
            hour: 'numeric', minute: '2-digit', timeZone: zone, timeZoneName: 'short'
        })}.`;
        showPtypeStrip(all.ptype);
        fetchPreviousRuns(place, signal);
    } finally {
        stopProgress();
    }
}

const dateText = date => new Date(`${date}T12:00:00Z`).toLocaleDateString('en-US', { weekday: 'short', month: 'short', day: 'numeric', timeZone: 'UTC' });

/** No run to draw: say why once, with a way on */
function showMissing(failure, offline) {
    destroyAllCharts();
    const box = Object.assign(document.createElement('div'), { className: 'missing' });
    box.setAttribute('role', 'alert');
    const text = (tag, t) => Object.assign(document.createElement(tag), { textContent: t });
    box.append(text('p', offline ? 'The charts load again once you are back.'
            : failure instanceof TypeError ? 'The charts did not load. Try again in a moment.'
            : 'REFS covers the lower 48 and Hawaii. This run may not be out yet, or may be too old to fetch.'));
    if (failure?.message && !offline && !(failure instanceof TypeError)) box.append(text('small', failure.message));
    const row = Object.assign(document.createElement('div'), { className: 'missing-actions' });
    const act = (label, cls, fn) => { const b = Object.assign(text('button', label), { type: 'button', className: cls }); b.addEventListener('click', fn); row.append(b); };
    act('Try again', 'btn', reload);
    if (!state.following) act('Latest run', 'btn btn-ghost', () => { toLatest(); loadAllCharts(); });
    box.append(row);
    elements.layerBar.replaceChildren();
    elements.mainContent.replaceChildren(box);
}

const span = (cls, text) => { const e = document.createElement('span'); e.className = cls; e.textContent = text; return e; };
const endText = x => new Date(x).toLocaleString('en-US', { weekday: 'short', hour: 'numeric', timeZone: zone });

/** What a chart says, over it: the best estimate in its range, on the shared range mark */
function renderTake(param, data) {
    const box = $(`take-${param}`);
    const total = param.startsWith('Total');
    const stats = getEnsembleStats(data, !total);
    if (!stats || !box) return;
    const type = CONFIG.params[param].type;
    const conv = v => (type === 'wind' ? convertWind(v) : v);
    const fmt = v => formatValue(type, conv(v));
    const unit = { snow: ' in', precip: ' in', wind: ` ${getWindUnit()}`, temp: '' }[type];
    // 3-hour snow has no learned range: what the runs say instead
    const ranged = param !== '3hrly-SNO';
    const mean = data.Mean || [];
    const one = (title, { min, mean: mid, max }, lo, hi) => {
        const item = document.createElement('div');
        item.className = 'take-item';
        const v = document.createElement('p');
        v.className = 'take-v';
        v.append(span('take-k', title), Object.assign(document.createElement('b'), { textContent: mid == null ? '--' : fmt(mid) + unit }));
        const r = document.createElement('div');
        r.className = 'take-r';
        const pos = x => `${Math.max(0, Math.min(100, (x - lo) / (hi - lo || 1) * 100)).toFixed(1)}%`;
        const mark = span(`rng${(max - min) / (hi - lo || 1) < 0.42 ? ' tight' : ''}`, '');
        mark.setAttribute('role', 'img');
        mark.setAttribute('aria-label', `${ranged ? '8 in 10' : 'Runs'}: ${fmt(min)} to ${fmt(max)}${unit}`);
        mark.style.setProperty('--lo', pos(min));
        mark.style.setProperty('--mid', pos(mid ?? min));
        mark.style.setProperty('--hi', pos(max));
        mark.append(span('rng-band', ''), span('rng-mid', ''), span('rng-lo', fmt(min)), span('rng-hi', fmt(max)));
        const words = document.createElement('p');
        words.append(ranged ? 'Lands here 8 times in 10' : 'Range of the runs');
        if (ranged) words.title = `1 in 10 below ${fmt(min)}${unit}, 1 in 10 above ${fmt(max)}${unit}. A spread of ${fmt(max - min)}${unit}.`;
        r.append(mark, words);
        item.append(v, r);
        return item;
    };
    if (type === 'temp' && mean.length && mean[0].p10 !== undefined) {
        // the warmest and the coldest hour, each in its range, on one scale
        const least = k => Math.min(...mean.map(p => p[k]));
        const low = { min: least('p10'), mean: least('y'), max: least('p90') };
        const lo = low.min - 2, hi = stats.max + 2;
        box.replaceChildren(one('High', stats, lo, hi), one('Low', low, lo, hi));
        return;
    }
    const top = stats.max * 1.15 || 1;
    box.replaceChildren(one(total && mean.length ? `${endText(mean[0].x)} to ${endText(mean[mean.length - 1].x)}` : type === 'wind' ? 'Peak' : 'Heaviest 3 hours', stats, 0, top));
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
        const own = state.previousRuns[run]?.[param]?.['Mean'], shown = state.data[param]?.Mean;
        // a total counts from its own run's start: from the shown run's, to compare
        const mean = own && param.startsWith('Total') && shown?.length ? rebase(own, shown) : own;
        if (isRunVisible(run) && mean?.length) {
            overlays.push({ label: `${run}Z Mean`, data: mean, rank: i });
        }
    }
    return overlays;
}

/** The key and switches over the charts: what they draw, and the previous runs to compare */
function renderLayers() {
    const bar = elements.layerBar;
    const chip = (attrs, on, tip, label) => `<button type="button" class="layer" aria-pressed="${on}" title="${tip}" ${attrs}><i></i>${label}</button>`;
    bar.innerHTML = `
        <div class="layers" role="group" aria-label="Show on the charts">
            ${LAYERS.map(l => chip(`data-core="${l.key}"`, !state.hidden.has(l.key), l.tip, l.label)).join('')}
        </div>
        <div class="layers" role="group" aria-label="Compare earlier runs">
            <span class="layers-k">Earlier runs</span>
            ${comparisonCycles().map(({ run, date }, i) => chip(`data-run="${run}" data-date="${date}" style="--dot: var(${runToken(i)})"`, isRunVisible(run) && Boolean(state.previousRuns[run]), `Best estimate of the ${run}Z run, ${dateText(date)}`, `${run}Z`)).join('')}
        </div>`;
    bar.onclick = e => {
        const b = e.target.closest('.layer');
        if (!b) return;
        const { core, run, date } = b.dataset, on = b.getAttribute('aria-pressed') !== 'true';
        b.setAttribute('aria-pressed', String(on));
        if (run) {
            state.visibleRuns[run] = on;
            if (on && !state.previousRuns[run]) comparePast(run, date);
            else rebuildCharts();
            return;
        }
        if (on) state.hidden.delete(core); else state.hidden.add(core);
        const lines = !state.hidden.has('MEM') || !state.hidden.has('RRFS');
        store.set(MODE_KEY, state.hidden.has('Band') ? 'spaghetti' : lines ? 'both' : 'bands');
        for (const param of Object.keys(state.data)) toggleCore(param, core);
    };
}

function caret(dir) {
    const el = document.createElement('span');
    el.className = 'caret';
    el.dataset.dir = dir;
    return el;
}

const trendParam = () => state.hasSnow ? 'Total-SNO' : 'Total-QPF';

/** An earlier run asked for: the server may have to fetch it first */
async function comparePast(run, date) {
    const { place, load: { signal } } = state, was = elements.status.textContent;
    setStatus(`Fetching the ${run}Z run to compare…`, true);
    const all = await fetchRun(place.path, run, date, signal).catch(() => null);
    if (signal.aborted) return;
    setStatus(all ? was : `${was} The ${run}Z run could not be fetched.`);
    if (all) state.previousRuns[run] = all; else state.visibleRuns[run] = false;
    renderLayers();
    rebuildCharts();
}

async function fetchPreviousRuns(place, signal) {
    const cycles = comparisonCycles();
    await Promise.all(cycles.map(async ({ run, date }) => {
        const all = await fetchRun(place.path, run, date, signal, { onDisk: true }).catch(() => null);   // its switch fetches it
        if (all && !signal.aborted) state.previousRuns[run] = all;
    }));
    if (signal.aborted) return;
    updateTrendText();
    renderLayers();
    if (cycles.some(c => isRunVisible(c.run))) rebuildCharts();
}

// ============ Weather Summary ============
// Range widths (inches) that count as narrow and moderate
const CONFIDENCE = { snow: [1, 3], precip: [0.25, 0.75] };

function confidence(type, spread) {
    const [high, moderate] = CONFIDENCE[type];
    return spread < high ? 'narrow range' : spread < moderate ? 'moderate range' : 'wide range';
}

/** The top of the page: what to expect, how much, and the fine print */
function tellSummary(lead, figure, note, tag) {
    const p = (cls, t) => Object.assign(document.createElement('p'), { className: cls, textContent: t });
    const f = p('sum-figure', figure || '');
    if (tag) f.append(span('sum-tag', tag));
    elements.weatherSummary.replaceChildren(p(`sum-lead${figure ? '' : ' is-alone'}`, lead), ...(figure ? [f] : []), p('sum-note', note || ''));
}

/** odds: what is still to come (/api/odds), when they are of the run shown. Else its totals, over a window they name */
function updateWeatherSummary(odds) {
    const mean = state.data['Total-QPF']?.Mean || [], end = mean.at(-1)?.x;
    const ahead = odds?.times?.at(-1) * 1000 === end;
    const amount = (kind, param) => {
        if (!ahead) return getEnsembleStats(state.data[param], false);
        const [min, mid, max] = odds[kind].range;
        return { min, mean: mid, max, spread: max - min };
    };
    const snow = amount('snow', 'Total-SNO'), rain = amount('rain', 'Total-QPF');
    const when = !end ? '' : ahead ? `by ${endText(end)}` : `from ${endText(mean[0].x)} to ${endText(end)}`;
    let lead, stats, type, digits;
    // Likely: even the low end of the range has some
    if (snow && snow.max >= 0.5) [lead, stats, type, digits] = [snow.min >= 0.1 ? 'Snow likely' : 'Snow possible', snow, 'snow', 1];
    else if (rain && rain.max > 0.1) [lead, stats, type, digits] = [rain.min >= 0.01 ? 'Rain likely' : 'Rain possible', rain, 'precip', 2];
    else return tellSummary('Little or no rain or snow expected', '', when ? `${cap(when)}, the end of this run.` : '');
    const best = stats.mean == null ? '' : `Best estimate ${stats.mean.toFixed(digits)} in.`;
    const words = confidence(type, stats.spread);
    if (lead.endsWith('likely')) tellSummary(lead, `${stats.min.toFixed(digits)}\u2013${stats.max.toFixed(digits)} in`, `8 times in 10, ${when}. ${best}`, words);
    else tellSummary(lead, `Up to ${stats.max.toFixed(digits)} in`, `9 times in 10 no more than that, ${when}. ${best}`, words);
}
const cap = t => t.charAt(0).toUpperCase() + t.slice(1);

function updateTrendText() {
    const param = trendParam(), digits = state.hasSnow ? 1 : 2;
    const prev = previousCycle(state.date, state.run);
    const change = totalChange(state.data[param]?.Mean || [], state.previousRuns[prev.run]?.[param]?.Mean, 0);
    elements.trendText.textContent = '';
    if (!change || Math.abs(change.diff) < (state.hasSnow ? 0.1 : 0.05)) return;
    elements.trendText.replaceChildren(caret(change.diff > 0 ? 'up' : 'down'),
        `${change.diff > 0 ? 'Higher' : 'Lower'} than the ${prev.run}Z run (${change.diff > 0 ? '+' : ''}${change.diff.toFixed(digits)} in by ${endText(change.x)})`);
}

// ============ Precip type ============
const PTYPE_DEFS = [
    // Same hues as the precipitation and snow charts (styles.css tokens)
    { key: 'snow', label: 'Snow', color: 'var(--c-snow)' },
    { key: 'rain', label: 'Rain', color: 'var(--c-rain)' },
    { key: 'zr', label: 'Freezing rain', color: 'var(--c-ice)' },
    { key: 'ip', label: 'Sleet', color: 'var(--c-sleet)' },
];

/** The days under the strip, each where it starts */
function stripDays(box, times) {
    const dayName = x => new Date(x).toLocaleDateString('en-US', { weekday: 'short', timeZone: zone });
    times.forEach((x, i) => {
        if (!i || dayName(x) === dayName(times[i - 1])) return;
        const d = span('', dayName(x));
        d.style.left = `${i / times.length * 100}%`;
        box.append(d);
    });
}

/** Nothing falling: the run's temperatures as a line in their 8-in-10 range instead */
function showTempStrip() {
    const mean = state.data['3hrly-TMP']?.Mean;
    if (!(mean?.length > 1)) return elements.ptypeStrip.replaceChildren();
    const lo = p => p.p10 ?? p.y, hi = p => p.p90 ?? p.y;
    const min = Math.min(...mean.map(lo)) - 1, max = Math.max(...mean.map(hi)) + 1;
    const at = (p, i, v) => `${(i / (mean.length - 1) * 100).toFixed(2)} ${((max - v(p)) / (max - min) * 100).toFixed(2)}`;
    const line = v => mean.map((p, i) => at(p, i, v)).join('L');
    const band = `M${line(hi)}L${mean.map((p, i) => at(p, i, lo)).reverse().join('L')}Z`;
    const temps = mean.map(p => p.y);
    const text = Object.assign(document.createElement('h2'), {
        className: 'ptype-text',
        textContent: `Temperature between ${Math.round(Math.min(...temps))}\u00b0 and ${Math.round(Math.max(...temps))}\u00b0`,
    });
    const plot = Object.assign(document.createElement('div'), {
        className: 'ptype-bar is-temp',
        innerHTML: `<svg viewBox="0 0 100 100" preserveAspectRatio="none"><path class="t-band" d="${band}"/><path class="t-line" d="M${line(p => p.y)}"/></svg>`,
    });
    const days = Object.assign(document.createElement('div'), { className: 'ptype-days' });
    plot.setAttribute('aria-hidden', 'true');
    days.setAttribute('aria-hidden', 'true');
    stripDays(days, mean.map(p => p.x));
    elements.ptypeStrip.replaceChildren(text, plot, days);
}

/**
 * When it falls and as what: the dominant precip type per step (>=40% of the runs) over the
 * best estimate, under text like "Rain from Tue 7 PM > snow from Tue 11 PM" (caret-joined).
 */
function showPtypeStrip(data) {
    const strip = elements.ptypeStrip;
    if (!Array.isArray(data)) return showTempStrip();

    const steps = data.map(pt => {
        const best = PTYPE_DEFS.reduce((a, t) => (pt[t.key] > (pt[a?.key] ?? 0) ? t : a), null);
        // (some: the leading type even when few runs have it yet, for the color of its bar)
        return { x: pt.x, type: best && pt[best.key] >= 0.4 ? best : null, some: best };
    });
    if (!steps.some(h => h.type)) return showTempStrip();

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
        events.push(`${prevType ? seg.type.label.toLowerCase() : seg.type.label} from ${fmtTime(seg.startX)}`);
        prevType = seg.type;
    }

    const text = Object.assign(document.createElement('h2'), { className: 'ptype-text' });
    const shown = events.slice(0, 3);
    text.append(...(shown.length
        ? shown.flatMap((ev, i) => i ? [caret('right'), ev] : [ev])
        : ['Brief or mixed']));

    // The best estimate each 3 hours, as bars in the color of what falls, over the days
    const amounts = new Map((state.data['3hrly-QPF']?.Mean || []).map(p => [p.x, p.y]));
    const top = Math.max(0.05, ...amounts.values());
    const bar = Object.assign(document.createElement('div'), { className: 'ptype-bar' });
    const days = Object.assign(document.createElement('div'), { className: 'ptype-days' });
    bar.setAttribute('aria-hidden', 'true');
    days.setAttribute('aria-hidden', 'true');
    stripDays(days, steps.map(h => h.x));
    steps.forEach((h, i) => {
        const amount = amounts.get(h.x) || 0;
        const el = Object.assign(document.createElement('i'), {
            title: `${fmtTime(h.x)}: ${h.some ? h.some.label : 'No precip'}, ${amount.toFixed(2)} in of water in 3 hours`,
        });
        el.style.setProperty('--h', `${Math.round(amount / top * 100)}%`);
        if (h.some) el.style.setProperty('--c', h.some.color);
        bar.append(el);
    });
    strip.replaceChildren(text, bar, days);
}

document.addEventListener('DOMContentLoaded', init);
