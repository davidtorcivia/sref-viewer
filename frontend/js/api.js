/**
 * Data access and ensemble statistics
 */

const BUILDING_WAIT_MS = 3000;
const BUILDING_TRIES = 50;   // waits without progress before giving up

/**
 * One run at a place, waiting while it is being built.
 * @param {string} place - airport code or "lat,lon"
 * onDisk: only if the server already has the run, instead of making it fetch a gigabyte for it
 * @returns {Promise<Object>} { param: { member: [{x, y}], Mean: [...] }, ptype: [...] }
 */
export async function fetchRun(place, run, date, signal, { onDisk = false } = {}) {
    let seen = null;
    for (let i = 0; i < BUILDING_TRIES; i++) {
        const response = await fetch(`/api/refs/${place}/${run}/all?date=${date}${onDisk ? '&disk=1' : ''}`, { signal });
        if (!response.ok) {
            const error = await response.json().catch(() => ({}));
            throw Object.assign(new Error(error.details || error.error || `HTTP ${response.status}`), { status: response.status, offline: !!error.offline });
        }
        if (response.status !== 202) return response.json();
        await new Promise(r => setTimeout(r, BUILDING_WAIT_MS));
        signal?.throwIfAborted();
        // A slow one is waited for as long as it moves
        const { busy, done } = await fetch(`/api/refs/status/${run}?date=${date}`, { signal }).then(r => r.json()).catch(() => ({}));
        if (busy && done !== seen) [seen, i] = [done, 0];
    }
    throw new Error('Still being built. Try again in a minute.');
}

/**
 * Check if snow is forecast (half an inch in any run or at the top of the range)
 * @param {Object} snowData - Total snow data object
 * @returns {boolean} True if snow is forecast
 */
export function hasSnowForecast(snowData) {
    if (!snowData) return false;

    for (const [label, points] of Object.entries(snowData)) {
        const last = points[points.length - 1];
        if (label === 'Mean') {
            // The upper end of the range counts
            if (last && last.p90 >= 0.5) return true;
            continue;
        }
        if ((last?.y || 0) >= 0.5) return true;
    }

    return false;
}

/**
 * Get summary statistics from ensemble data
 * @param {Object} data - Ensemble data object
 * @param {boolean} useMax - Use max value instead of final value
 * @returns {Object} Statistics object
 */
export function getEnsembleStats(data, useMax = false) {
    if (!data) return null;

    const memberValues = [];
    let meanValue = null;

    for (const [label, points] of Object.entries(data)) {
        if (!points || points.length === 0) continue;

        const values = points.map(p => p.y);
        const val = useMax ? Math.max(...values) : values[values.length - 1];

        if (label === 'Mean') {
            meanValue = val;
        } else {
            memberValues.push(val);
        }
    }

    // The learned range where there is one, else the runs' extremes below
    const mean = data['Mean'];
    const last = mean && mean[mean.length - 1];
    if (last && last.p10 !== undefined) {
        const pts = useMax ? mean : [last];
        // Peak semantics: spread at the peak, not the range over time
        const lo = Math.max(...pts.map(p => p.p10));
        const hi = Math.max(...pts.map(p => p.p90));
        return { mean: meanValue, max: hi, min: lo, spread: hi - lo };
    }

    if (memberValues.length === 0) return null;

    return {
        mean: meanValue,
        max: Math.max(...memberValues),
        min: Math.min(...memberValues),
        spread: Math.max(...memberValues) - Math.min(...memberValues)
    };
}

/**
 * The range a series' 'Mean' points carry (p10, p25, p75, p90 as [{x, y}] each), or null without one
 * (3-hour snow, which has no record to learn a range from)
 */
export function getPercentileBands(data) {
    const mean = data?.Mean;
    if (!mean?.length || mean[0].p10 === undefined) return null;
    const series = key => mean.map(p => ({ x: p.x, y: p[key] }));
    return { p10: series('p10'), p25: series('p25'), p75: series('p75'), p90: series('p90') };
}
