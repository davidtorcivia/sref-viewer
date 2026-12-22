/**
 * Display units for the overview (settings sheet): temperature, wind,
 * precipitation and clock. Data stays in °F, mph and inches internally;
 * these convert and format at the edge. Checked by frontend/forecast.test.cjs.
 */

export const UNIT_CHOICES = {
    temp: [['F', '°F'], ['C', '°C']],
    wind: [['mph', 'mph'], ['kmh', 'km/h'], ['kts', 'knots']],
    precip: [['in', 'inches'], ['mm', 'mm']],
    clock: [['12', '12-hour'], ['24', '24-hour']],
};
export const DEFAULT_UNITS = { temp: 'F', wind: 'mph', precip: 'in', clock: '12' };

/** Units from a stored JSON string; unknown or missing keys fall back to the defaults */
export function parseUnits(raw) {
    let u = {};
    try { u = JSON.parse(raw) || {}; } catch { /* defaults */ }
    const out = { ...DEFAULT_UNITS };
    for (const [k, opts] of Object.entries(UNIT_CHOICES)) {
        if (opts.some(([v]) => v === u[k])) out[k] = u[k];
    }
    return out;
}

export const toTemp = (f, u) => (u.temp === 'C' ? (f - 32) * 5 / 9 : f);
/** A temperature difference (spread): no offset */
export const toTempDelta = (df, u) => (u.temp === 'C' ? df * 5 / 9 : df);
export const deg = (f, u) => (f == null || Number.isNaN(f) ? '--' : `${Math.round(toTemp(f, u))}°`);

const WIND = { mph: [1, 'mph'], kmh: [1.609344, 'km/h'], kts: [0.868976, 'kt'] };
export const toWind = (mph, u) => mph * WIND[u.wind][0];
export const windUnit = u => WIND[u.wind][1];
export const wind = (mph, u) => `${Math.round(toWind(mph, u))} ${windUnit(u)}`;

/** Precipitation: inches to 2 decimals ("0.25\"") or whole millimetres ("6 mm"), snow to 1 decimal / cm */
export function precip(inches, u, snow = false) {
    if (u.precip === 'mm') {
        if (snow) return `${(inches * 2.54).toFixed(1)} cm`;
        const mm = inches * 25.4;
        return mm > 0 && mm < 0.5 ? '<1 mm' : `${Math.round(mm)} mm`;
    }
    return `${inches.toFixed(snow ? 1 : 2)}"`;
}

/** The same of a storm, as closely as radar knows it: 0.05" steps to half an inch, then 0.1"; whole mm */
export function stormRain(inches, u, zero = false) {
    const mm = u.precip === 'mm', least = mm ? '<3 mm' : '<0.1"';
    if (inches < (zero ? 0.05 : 0.1)) return zero ? (mm ? '0 mm' : '0"') : least;
    if (mm) return `${Math.round(inches * 25.4)} mm`;
    const step = inches < 0.525 ? 0.05 : 0.1;
    return `${+(Math.round(inches / step) * step).toFixed(2)}"`;
}
export const stormSnow = (inches, u) => (u.precip === 'mm' ? `${Math.round(inches * 2.54)} cm` : `${Math.round(inches)}"`);

// Distances go with the amounts: miles beside inches, km beside mm
export const distanceUnit = u => (u.precip === 'mm' ? 'km' : 'mi');
export const distance = (km, u) => (u.precip === 'mm' ? km : km / 1.609344);
/** A round distance in miles, as round in km: "10 mi", "15 km" */
export const near = (miles, u) => (u.precip === 'mm' ? `${5 * Math.round(miles * 1.609344 / 5)} km` : `${miles} mi`);

// timeZone: the place's IANA zone; undefined formats in the device's
export function clock(ms, u, minutes = true, timeZone) {
    const opts = { timeZone, ...(u.clock === '24'
        ? { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }
        : { hour: 'numeric', ...(minutes ? { minute: '2-digit' } : {}) }) };
    const s = new Date(ms).toLocaleTimeString('en-US', opts);
    return u.clock === '24' && !minutes ? s.slice(0, 2) : s.replace(' ', minutes ? ' ' : '');
}

/** An hour for sentences and hovers: "3 PM" or "15:00" (clock(..., false) is the compact "3PM" of axes) */
export function hourText(ms, u, timeZone) {
    if (u.clock === '24') return `${clock(ms, u, false, timeZone)}:00`;
    return new Date(ms).toLocaleTimeString('en-US', { timeZone, hour: 'numeric' });
}

/** A range of two formatted values sharing a unit: "57–59°", "5–8 mph"; one value when they match */
export function span(a, b) {
    if (a === b) return b;
    const unit = b.match(/[^\d.]*$/)[0];
    const lo = unit && a.endsWith(unit) ? a.slice(0, -unit.length) : a;
    // a minus sign beside an en dash is hard to read: "-5 to -3°"
    return /^-/.test(lo) || /^-/.test(b) ? `${lo} to ${b}` : `${lo}–${b}`;
}
