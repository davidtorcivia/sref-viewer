/**
 * The page tabs: Weather, Plumes and Radar open on the place last looked at.
 * Kept for the browser tab only (sessionStorage): a new visit starts from the saved places.
 */
const KEY = 'wx-tab-place';

function fill(p) {
    const set = (page, href) => document.querySelector(`.wx-tabs a[data-page="${page}"]`)?.setAttribute('href', href);
    const at = `${Number(p.lat.toFixed(3))},${Number(p.lon.toFixed(3))}`;
    const q = extra => new URLSearchParams({ at, ...(p.name ? { name: p.name } : {}), ...extra }).toString().replace('%2C', ',');
    set('weather', `/?${q({})}`);
    set('plumes', p.station ? `/plumes?station=${p.station}` : `/plumes?${q(p.tz ? { tz: p.tz } : {})}`);
    set('radar', `/radar#8.5/${p.lat.toFixed(4)}/${p.lon.toFixed(4)}`);
}

/** The place on screen: { lat, lon, name, tz, station (an airport code, on the plume page) } */
export function setTabPlace(p) {
    if (!Number.isFinite(p?.lat) || !Number.isFinite(p?.lon)) return;
    try { sessionStorage.setItem(KEY, JSON.stringify(p)); } catch { /* the links still work for this page */ }
    fill(p);
}

try {
    const p = JSON.parse(sessionStorage.getItem(KEY));
    if (Number.isFinite(p?.lat) && Number.isFinite(p?.lon)) fill(p);
} catch { /* nothing kept */ }
