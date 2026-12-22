/**
 * Configuration: parameters, runs, preferences
 */

export const CONFIG = {
    params: {
        'Total-SNO': { name: 'Total Snowfall', unit: 'in', type: 'snow' },
        '3hrly-SNO': { name: '3-Hour Snowfall', unit: 'in', type: 'snow' },
        'Total-QPF': { name: 'Total Precipitation', unit: 'in', type: 'precip' },
        '3hrly-QPF': { name: '3-Hour Precipitation', unit: 'in', type: 'precip' },
        '3hrly-TMP': { name: 'Temperature', unit: '°F', type: 'temp' },
        '3h-10mWND': { name: '10m Wind Speed', unit: 'kts', type: 'wind' },
    },

    defaultOrder: ['3hrly-TMP', 'Total-QPF', '3hrly-QPF', '3h-10mWND'],
    snowOrder: ['Total-SNO', '3hrly-SNO', '3hrly-TMP', 'Total-QPF', '3hrly-QPF', '3h-10mWND'],
};

/**
 * REFS, the RRFS ensemble: five members and the deterministic RRFS at 3 km, every
 * 3 hours to 60. A run is typically complete READY_LAG_HOURS after its cycle time.
 */
export const RUNS = ['00', '06', '12', '18'];
const RUN_STEP = 6;
export const READY_LAG_HOURS = 4;

// localStorage throws in some privacy modes: preferences are best-effort
export const store = {
    get(key) { try { return localStorage.getItem(key); } catch { return null; } },
    set(key, value) { try { localStorage.setItem(key, value); } catch { /* not persisted */ } },
};

export const preferences = {
    windUnit: store.get('sref-wind-unit') === 'mph' ? 'mph' : 'kts'
};

export function setWindUnit(unit) {
    preferences.windUnit = unit;
    store.set('sref-wind-unit', unit);
}

/** One display format per variable (wind values already in the chosen unit) */
export function formatValue(type, v) {
    if (type === 'temp') return Math.round(v) + '°';
    if (type === 'wind') return Math.round(v).toString();
    if (type === 'snow') return v.toFixed(1);
    return v.toFixed(2);
}

/** Knots -> the preferred wind unit */
export function convertWind(kts) {
    return preferences.windUnit === 'mph' ? kts * 1.15078 : kts;
}

export function getWindUnit() {
    return preferences.windUnit;
}

const HOUR = 3600000;
const isoDate = epoch => new Date(epoch).toISOString().slice(0, 10);

/** UTC epoch of a model cycle */
export function cycleEpoch(date, run) {
    return Date.parse(`${date}T${run}:00:00Z`);
}

/** The cycle `k` steps before (date, run), across day boundaries */
export function previousCycle(date, run, k = 1) {
    const epoch = cycleEpoch(date, run) - k * RUN_STEP * HOUR;
    return { run: new Date(epoch).toISOString().slice(11, 13), date: isoDate(epoch) };
}

/** The most recent run whose data should be out, with its UTC date */
export function getLatestRunWithDate() {
    const step = RUN_STEP * HOUR;
    const epoch = Math.floor((Date.now() - READY_LAG_HOURS * HOUR) / step) * step;
    return { run: new Date(epoch).toISOString().slice(11, 13), date: isoDate(epoch) };
}

/** Matches the CSS mobile breakpoint in styles.css */
export function isMobile() {
    return window.innerWidth <= 768;
}

/** Touch-primary device (affects tooltip behavior) */
export function isTouchDevice() {
    return window.matchMedia('(pointer: coarse)').matches;
}
