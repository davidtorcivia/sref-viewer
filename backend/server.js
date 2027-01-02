const express = require('express');
const path = require('path');
const fs = require('fs');
const crypto = require('crypto');

const PORT = process.env.PORT || 3001;
const EXTRACTOR_URL = process.env.EXTRACTOR_URL || 'http://extractor:3002';
const USER_AGENT = 'WX-Plumes/3.0 (Personal Weather Tool)';
const MINUTE = 60 * 1000;
const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;

const app = express();

// nginx (one hop) resolves the real client IP and sends it as X-Forwarded-For
app.set('trust proxy', 1);

const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const REFS_RUNS = ['00', '06', '12', '18'];

const round2 = v => Math.round(v * 100) / 100;

/**
 * GET a URL with a timeout. Non-2xx responses throw an Error carrying
 * `status` and, when the upstream sent a JSON { error }, its message.
 */
async function httpGet(url, timeoutMs) {
    const res = await fetch(url, {
        headers: { 'User-Agent': USER_AGENT },
        signal: AbortSignal.timeout(timeoutMs)
    });
    if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        const err = new Error(body.error || `${new URL(url).host} returned ${res.status}`);
        err.status = res.status;
        throw err;
    }
    return res;
}

const getJson = async (url, timeoutMs) => (await httpGet(url, timeoutMs)).json();

// ============ Files ============
const DATA_DIR = process.env.DATA_DIR || path.join(__dirname, 'data');   // (the tests use their own)
const UPLOADS_DIR = path.join(DATA_DIR, 'uploads');
const SETTINGS_FILE = path.join(DATA_DIR, 'settings.json');
fs.mkdirSync(UPLOADS_DIR, { recursive: true });

// ============ Rate Limiting (token buckets, per client IP) ============
const apiBuckets = new Map();
const tileBuckets = new Map();

function takeToken(ip, buckets = apiBuckets, max = 50, perSecond = 1) {
    const now = Date.now();
    let bucket = buckets.get(ip);
    if (!bucket) {
        bucket = { tokens: max, lastRefill: now };
        buckets.set(ip, bucket);
    }
    // Only advance lastRefill by whole seconds, else sub-second traffic never refills
    const secs = Math.floor((now - bucket.lastRefill) / 1000);
    if (secs > 0) {
        bucket.tokens = Math.min(max, bucket.tokens + secs * perSecond);
        bucket.lastRefill = now;
    }
    if (bucket.tokens > 0) {
        bucket.tokens--;
        return true;
    }
    return false;
}

function rateLimited(req, res, buckets, max, perSecond) {
    if (takeToken(req.ip, buckets, max, perSecond)) return false;
    res.status(429).json({ error: 'Too many requests. Please slow down.' });
    return true;
}

// ============ Routes ============

app.get('/health', (req, res) => {
    res.json({ status: 'ok', uptime: process.uptime() });
});

// ============ Admin ============
const ADMIN_USER = process.env.ADMIN_USERNAME || 'admin';
const ADMIN_PASS = process.env.ADMIN_PASSWORD || '';
const ADMIN_ENABLED = ADMIN_PASS !== '' && ADMIN_PASS !== 'changeme';
if (!ADMIN_ENABLED) console.warn('[ADMIN] Disabled: set ADMIN_PASSWORD (not "changeme") to enable');

const DEFAULT_SETTINGS = {
    siteName: 'WX-Plumes',
    favicon: '',
    defaultStations: ['JFK', 'LGA', 'EWR'],
    analyticsScript: '',
    analyticsEnabled: false,
    customCss: ''
};

let settings = null;
function loadSettings() {
    if (!settings) {
        settings = { ...DEFAULT_SETTINGS };
        try {
            Object.assign(settings, pickSettings(JSON.parse(fs.readFileSync(SETTINGS_FILE, 'utf8'))));
        } catch (err) {
            if (err.code !== 'ENOENT') console.error('[ADMIN] Failed to load settings:', err.message);
        }
    }
    return settings;
}

function saveSettings(next) {
    fs.writeFileSync(SETTINGS_FILE, JSON.stringify(next, null, 2));
    settings = next;
}

/** Known keys only, each with its default's type; stations must look like ICAO codes. */
function pickSettings(input) {
    const out = {};
    for (const [key, def] of Object.entries(DEFAULT_SETTINGS)) {
        const v = input?.[key];
        if (Array.isArray(def)) {
            if (Array.isArray(v) && v.length && v.every(s => typeof s === 'string' && /^[A-Z]{3,4}$/.test(s))) {
                out[key] = v.slice(0, 8);
            }
        } else if (typeof v === typeof def) {
            out[key] = v;
        }
    }
    return out;
}

function safeEqual(a, b) {
    // Hash first: equal-length inputs for timingSafeEqual, no length leak
    const h = s => crypto.createHash('sha256').update(String(s ?? '')).digest();
    return crypto.timingSafeEqual(h(a), h(b));
}

const SESSION_TTL_MS = DAY;
const sessions = new Map();  // token -> created (in-memory, cleared on restart)

function requireAuth(req, res, next) {
    const token = (req.headers.authorization || '').replace(/^Bearer /, '');
    const created = sessions.get(token);
    if (!created || Date.now() - created > SESSION_TTL_MS) {
        sessions.delete(token);
        return res.status(401).json({ error: 'Unauthorized' });
    }
    next();
}

// Failed logins per IP within the window
const LOGIN_WINDOW_MS = 15 * MINUTE;
const LOGIN_MAX_FAILURES = 5;
const loginFailures = new Map();  // ip -> [timestamps]

function recentFailures(ip) {
    const now = Date.now();
    const recent = (loginFailures.get(ip) || []).filter(t => now - t < LOGIN_WINDOW_MS);
    if (recent.length) loginFailures.set(ip, recent);
    else loginFailures.delete(ip);
    return recent;
}

const smallJson = express.json({ limit: '100kb' });

app.post('/api/admin/login', smallJson, (req, res) => {
    if (!ADMIN_ENABLED) return res.status(503).json({ error: 'Admin is disabled: ADMIN_PASSWORD is not set' });
    const failures = recentFailures(req.ip);
    if (failures.length >= LOGIN_MAX_FAILURES) {
        return res.status(429).json({ error: 'Too many login attempts. Try again later.' });
    }
    const { username, password } = req.body || {};
    // Both compared unconditionally so timing doesn't reveal which was wrong
    const userOk = safeEqual(username, ADMIN_USER);
    const passOk = safeEqual(password, ADMIN_PASS);
    if (userOk && passOk) {
        const token = crypto.randomBytes(32).toString('hex');
        sessions.set(token, Date.now());
        console.log('[ADMIN] Login successful');
        return res.json({ token });
    }
    loginFailures.set(req.ip, [...failures, Date.now()]);
    console.log(`[ADMIN] Login failed from ${req.ip}`);
    res.status(401).json({ error: 'Invalid credentials' });
});

app.get('/api/admin/check', requireAuth, (req, res) => res.json({ authenticated: true }));

app.get('/api/admin/settings', requireAuth, (req, res) => res.json(loadSettings()));

app.post('/api/admin/settings', requireAuth, smallJson, (req, res) => {
    const picked = pickSettings(req.body);
    if (req.body?.defaultStations !== undefined && !picked.defaultStations) {
        return res.status(400).json({ error: 'Stations must be 1-8 codes of 3-4 letters' });
    }
    const updated = { ...loadSettings(), ...picked };
    try {
        saveSettings(updated);
        console.log('[ADMIN] Settings updated');
        res.json(updated);
    } catch (err) {
        console.error('[ADMIN] Failed to save settings:', err.message);
        res.status(500).json({ error: 'Failed to save settings' });
    }
});

// Base64 JSON upload; the large body limit applies only after auth
const FAVICON_EXTS = ['.ico', '.png', '.svg'];
app.post('/api/admin/upload/favicon', requireAuth, express.json({ limit: '2mb' }), (req, res) => {
    const { data, filename } = req.body || {};
    if (typeof data !== 'string' || typeof filename !== 'string') {
        return res.status(400).json({ error: 'Missing data or filename' });
    }
    const ext = path.extname(filename).toLowerCase();
    if (!FAVICON_EXTS.includes(ext)) {
        return res.status(400).json({ error: `Invalid file type. Allowed: ${FAVICON_EXTS.join(', ')}` });
    }
    const safeName = `favicon${ext}`;
    try {
        fs.writeFileSync(path.join(UPLOADS_DIR, safeName), Buffer.from(data, 'base64'));
        // Version the URL so browsers pick up a replaced icon
        const url = `/uploads/${safeName}?v=${Date.now()}`;
        saveSettings({ ...loadSettings(), favicon: url });
        console.log(`[ADMIN] Uploaded ${safeName}`);
        res.json({ path: url });
    } catch (err) {
        console.error('[ADMIN] Upload error:', err.message);
        res.status(500).json({ error: 'Upload failed' });
    }
});

// Uploaded SVGs are same-origin: serve them inert
app.use('/uploads', express.static(UPLOADS_DIR, {
    setHeaders: res => res.set('Content-Security-Policy', "default-src 'none'; style-src 'unsafe-inline'; sandbox")
}));

// Public site config for the frontend
app.get('/api/settings', (req, res) => {
    const s = loadSettings();
    res.json({
        siteName: s.siteName,
        favicon: s.favicon,
        defaultStations: s.defaultStations,
        analyticsScript: s.analyticsEnabled ? s.analyticsScript : '',
        customCss: s.customCss
    });
});

// ============ Ensemble plumes ============
// The extractor holds every REFS member for the lower 48 and Hawaii: a plume is a point in it.
// This shapes one into the { line: [{x, y}] } the charts draw: the members (M01...), the
// deterministic RRFS, and 'Mean', the best estimate, whose points carry p10/p25/p75/p90: the range
// that has been right 80% (and 50%) of the time, not how far the members happen to spread.

let airports = { list: null, at: 0 };

// The list has ICAO codes; people type three letters. The lower 48 add a K; Hawaii's follow no rule
const HAWAII_ICAO = { HNL: 'PHNL', OGG: 'PHOG', KOA: 'PHKO', LIH: 'PHLI', ITO: 'PHTO', MKK: 'PHMK', LNY: 'PHNY', JHM: 'PHJH', HNM: 'PHHN' };
const airportOf = (list, id) => (id.length === 3 && (list?.[HAWAII_ICAO[id]] || list?.[`K${id}`])) || list?.[id] || null;

/** "lat,lon" as a place, or null: malformed, or off the globe */
function parseLatLon(text) {
    const m = /^(-?\d{1,2}(?:\.\d{1,6})?),(-?\d{1,3}(?:\.\d{1,6})?)$/.exec(text);
    const [lat, lon] = m ? [Number(m[1]), Number(m[2])] : [NaN, NaN];
    return Math.abs(lat) <= 90 && Math.abs(lon) <= 180 ? { lat, lon } : null;
}

/** A plume's place from its URL segment: an airport code (JFK, KJFK, HNL) or "lat,lon". Null when neither. */
async function plumePlace(text) {
    const at = parseLatLon(text);
    if (at) return at;
    const id = text.toUpperCase();
    if (!/^[A-Z]{3,4}$/.test(id)) return null;
    if (!airports.list || Date.now() - airports.at > 6 * HOUR) {
        try {
            airports = { list: (await getJson(`${EXTRACTOR_URL}/stations`, 10000)).stations, at: Date.now() };
        } catch (err) {
            console.log('[PLUME] Airport list unavailable:', err.message);
        }
    }
    if (!airports.list) throw new Error('Airport list unavailable');
    return airportOf(airports.list, id);
}

// A plume as the extractor gives it, shared for ten minutes: every param is cut from the same one
const plumes = new Map();   // query -> {until, promise}
const PLUMES_MAX = 300;     // ~20 KB each
function fetchPlume(place, ymd, run, onDisk) {
    const any = `lat=${place.lat.toFixed(3)}&lon=${place.lon.toFixed(3)}&date=${ymd}&cycle=${run}`;
    const key = onDisk ? `${any}&disk=1` : any;   // apart: "not on disk" is not "not published"
    const hit = [plumes.get(any), plumes.get(key)].find(h => h && Date.now() < h.until);
    if (hit) return hit.promise;
    const promise = getJson(`${EXTRACTOR_URL}/plume?${key}`, 30000);
    const entry = { until: Date.now() + 10 * MINUTE, promise };
    const forget = () => { if (plumes.get(key) === entry) plumes.delete(key); };
    // 404: not published yet. Worth a minute, since each asking costs the extractor five requests to S3
    promise.then(p => { if (p.building || p.partial) forget(); }, err => { if (err.status === 404) entry.until = Date.now() + MINUTE; else forget(); });
    plumes.delete(key);
    if (plumes.size >= PLUMES_MAX) plumes.delete(plumes.keys().next().value);
    plumes.set(key, entry);
    return promise;
}

const MPH_TO_KTS = 0.868976;
// param -> the members' series, the best line it goes with, the unit's factor, and whether it is a 3-hour amount
const PLUME_PARAMS = {
    '3hrly-TMP': { key: 'tmp', best: 'tmp' },
    '3h-10mWND': { key: 'wnd', best: 'wnd', k: MPH_TO_KTS },
    'Total-QPF': { key: 'qpf', best: 'total' },
    '3hrly-QPF': { key: 'qpf', best: 'step', step: true },
    'Total-SNO': { key: 'sno', best: 'snow' },
    '3hrly-SNO': { key: 'sno', best: null, step: true },   // no record of 3-hour snow to learn a range from
};

function shapePlume(plume, param) {
    const { key, best, k = 1, step } = PLUME_PARAMS[param];
    const xs = plume.leads.map(h => (plume.start + h * 3600) * 1000);
    const points = ys => xs.map((x, i) => ({ x, y: ys[i] })).filter(p => p.y != null).map(p => ({ x: p.x, y: round2(p.y * k) }));
    const each = a => a.map((v, i) => (v == null || (i && a[i - 1] == null) ? null : Math.max(0, v - (i ? a[i - 1] : 0))));
    const out = {};
    for (const [name, run] of Object.entries(plume.runs)) {
        // NBM is in the best line already; drawn as a member it would read as a seventh opinion
        if (name === 'NBM' || !run[key]) continue;
        out[name] = points(step ? each(run[key]) : run[key]);
    }
    const b = best && plume.best[best];
    if (b) {
        out.Mean = xs.map((x, i) => ({ x, y: b.mid[i], p10: b.p10[i], p25: b.p25[i], p75: b.p75[i], p90: b.p90[i] }))
            .filter(p => p.y != null && p.p10 != null)
            .map(p => Object.fromEntries(Object.entries(p).map(([n, v]) => [n, n === 'x' ? v : round2(v * k)])));
    } else {
        const members = Object.keys(out).filter(n => n !== 'RRFS');
        out.Mean = xs.map(x => {
            const ys = members.map(n => out[n].find(p => p.x === x)?.y).filter(y => y != null);
            return { x, y: ys.length ? round2(ys.reduce((a, y) => a + y, 0) / ys.length) : null };
        }).filter(p => p.y != null);
    }
    return out;
}

/** Per step, the share of the runs with each precip type. */
const shapePtype = plume => plume.leads.map((h, i) => ({
    x: (plume.start + h * 3600) * 1000,
    snow: plume.ptype.snow[i], rain: plume.ptype.rain[i], zr: plume.ptype.zr[i], ip: plume.ptype.ip[i],
}));

// Where a plume place is and its time zone: /api/place/JFK or /api/place/39.74,-104.99
app.get('/api/place/:place', async (req, res) => {
    if (rateLimited(req, res)) return;
    try {
        const place = await plumePlace(req.params.place);
        if (!place) return res.status(404).json({ error: 'No such place' });
        // Asked alongside the plume, so it can wait for NWS; a guess must not stick
        const { tz, guess } = await findZone(place.lat, place.lon, 5000);
        res.set('Cache-Control', guess ? 'no-store' : 'public, max-age=3600').json({ lat: place.lat, lon: place.lon, tz });
    } catch (err) {
        res.status(502).json({ error: 'Place unavailable', details: err.message });
    }
});

// What the extractor is doing for a cycle right now (drives the UI status line)
const statusCache = new Map();
app.get('/api/refs/status/:run', async (req, res) => {
    const date = String(req.query.date || '');
    if (!REFS_RUNS.includes(req.params.run) || !DATE_RE.test(date)) {
        return res.status(400).json({ error: 'Invalid run or date' });
    }
    // 1s shared TTL: N viewers polling a cold cycle cost one extractor hit
    const key = `${date}_${req.params.run}`;
    const hit = statusCache.get(key);
    if (hit && Date.now() - hit.at < 1000) return res.json(hit.data);
    let data;
    try {
        data = await getJson(`${EXTRACTOR_URL}/status?date=${date.replace(/-/g, '')}&cycle=${req.params.run}`, 5000);
    } catch {
        data = { busy: false };
    }
    if (statusCache.size > 64) statusCache.clear();  // client-chosen dates must not grow the map
    statusCache.set(key, { at: Date.now(), data });
    res.json(data);
});

// A run at a place: one param, 'ptype', or 'all' of them in one answer ({param: ...}).
// disk=1: only a run already fetched, else 404
app.get('/api/refs/:place/:run/:param', async (req, res) => {
    const { run, param } = req.params;
    const date = String(req.query.date || new Date().toISOString().slice(0, 10));

    if (!REFS_RUNS.includes(run)) return res.status(400).json({ error: 'Invalid run time' });
    if (!PLUME_PARAMS[param] && param !== 'ptype' && param !== 'all') return res.status(400).json({ error: 'Invalid parameter' });
    if (!DATE_RE.test(date)) return res.status(400).json({ error: 'Invalid date' });
    if (rateLimited(req, res)) return;
    try {
        const place = await plumePlace(req.params.place);
        if (!place) return res.status(400).json({ error: 'Unknown place. Use an airport code (JFK, KORD) or lat,lon.' });
        const plume = await fetchPlume(place, date.replace(/-/g, ''), run, req.query.disk === '1');
        // The run is being fetched (an older one, or the newest minutes after it came out): ask again
        if (plume.building) return res.status(202).set('Cache-Control', 'no-store').json({ building: true });
        const shape = p => (p === 'ptype' ? shapePtype(plume) : shapePlume(plume, p));
        // partial: without this hour's correction, which its place was not ready for
        res.set('Cache-Control', plume.partial ? 'no-store' : 'public, max-age=600')
            .json(param === 'all' ? Object.fromEntries([...Object.keys(PLUME_PARAMS), 'ptype'].map(p => [p, shape(p)])) : shape(param));
    } catch (err) {
        console.error(`[PLUME] ${req.params.place} ${date} ${run}Z:`, err.message);
        res.status([400, 404].includes(err.status) ? err.status : 502).json({ error: 'Ensemble data unavailable', details: err.message });
    }
});

// ============ Odds ============
// The chance of rain and snow amounts from now on, from every member and how past forecasts like
// this one turned out. /api/forecast carries the same; these are for asking just that.

const placeOf = req => {
    const [lat, lon] = [Number(req.query.lat ?? NaN), Number(req.query.lon ?? NaN)];
    return Math.abs(lat) <= 90 && Math.abs(lon) <= 180 ? { lat, lon } : null;
};
const fetchOdds = p => getJson(`${EXTRACTOR_URL}/odds?lat=${p.lat.toFixed(3)}&lon=${p.lon.toFixed(3)}`, 15000);

app.get('/api/odds', async (req, res) => {
    const place = placeOf(req);
    if (!place) return res.status(400).json({ error: 'Invalid lat/lon' });
    if (rateLimited(req, res)) return;
    try {
        const odds = await fetchOdds(place);   // before the header: an error must not be cached
        res.set('Cache-Control', 'public, max-age=600').json(odds);
    } catch (err) {
        res.status(err.status === 400 ? 400 : 503).json({ error: 'Odds unavailable', details: err.message });
    }
});

/** The chance of at least `amount` inches by each hour ahead, between the amounts the odds carry. */
function chanceOf(odds, kind, amount) {
    const rows = Object.entries(odds?.[kind]?.chance || {}).map(([a, c]) => [Number(a), c]).sort((a, b) => a[0] - b[0]);
    const k = rows.findIndex(([a]) => a >= amount);
    if (!rows.length || k < 0 || (k === 0 && rows[0][0] > amount)) return null;
    if (rows[k][0] === amount) return rows[k][1];
    const [[a0, c0], [a1, c1]] = [rows[k - 1], rows[k]];
    const w = (Math.sqrt(amount) - Math.sqrt(a0)) / (Math.sqrt(a1) - Math.sqrt(a0));
    return c0.map((c, i) => c + (c1[i] - c) * w);
}

// Amounts in a message, as the overview words them (amountText()): inches unless `precip` is 'mm'
const amountIn = (inches, snow, precip) => (precip !== 'mm' ? `${inches} in`
    : snow ? `${Math.round(inches * 2.54)} cm` : `${+(inches * 25.4).toFixed(inches < 0.2 ? 1 : 0)} mm`);

const near5 = p => 5 * Math.round(p / 5);   // as the page shows them (forecast.js percent())

/** Whether to tell someone who asked about `amount` of `kind` at `chance` percent. `units`: {precip, clock} for the text */
function shapeOddsNotify(odds, kind, amount, chance, tz, units = {}) {
    const by = chanceOf(odds, kind, amount);
    if (!by) return null;
    const p = by[by.length - 1];
    // The first hour that already has the percent named: an earlier one would overstate it (forecast.js settled())
    const at = odds.times[by.findIndex(c => near5(c * 100) >= near5(p * 100))];
    const when = new Date(at * 1000).toLocaleString('en-US', { weekday: 'long', timeZone: tz,
        ...(units.clock === '24' ? { hour: '2-digit', hourCycle: 'h23' } : { hour: 'numeric' }) }) + (units.clock === '24' ? ':00' : '');
    const near = near5(p * 100), percent = Math.min(95, Math.max(5, near));   // never certain
    // Rain counts melted snow: say so when there may be some (the overview's rule)
    const what = kind === 'rain' && (odds.snow?.chance?.['1']?.at(-1) ?? 0) >= 0.1 ? 'rain and melted snow' : kind;
    return {
        notify: near >= chance, chance: percent, kind, amount, by: at,
        text: `${near > 95 ? 'Over ' : near < 5 ? 'Under ' : ''}${percent}% chance of at least ${amountIn(amount, kind === 'snow', units.precip)} of ${what} by ${when.replace(/ at |, /, ' ')}`,
    };
}

/** What is wrong with an ask for `amount` inches of `kind` at `chance` percent, or null */
function oddsAskError(kind, amount, chance) {
    const [least, most] = kind === 'snow' ? [1, 12] : [0.1, 3];
    if (!['rain', 'snow'].includes(kind) || !(amount >= least && amount <= most)) return 'Give rain (0.1 to 3) or snow (1 to 12), in inches';
    return chance >= 5 && chance <= 95 ? null : 'chance is 5 to 95 (percent)';
}

app.get('/api/odds/notify', async (req, res) => {
    const place = placeOf(req);
    const kind = req.query.snow !== undefined ? 'snow' : 'rain';
    const amount = Number(req.query[kind]);
    const chance = req.query.chance === undefined ? 60 : Number(req.query.chance);
    if (!place) return res.status(400).json({ error: 'Invalid lat/lon' });
    const no = oddsAskError(kind, amount, chance);
    if (no) return res.status(400).json({ error: no });
    if (rateLimited(req, res)) return;
    try {
        const [odds, tz] = await Promise.all([fetchOdds(place), placeZone(place.lat, place.lon)]);
        const out = shapeOddsNotify(odds, kind, amount, chance, tz);
        if (!out) return res.status(503).json({ error: 'Odds unavailable' });
        res.set('Cache-Control', 'no-store').json(out);
    } catch (err) {
        res.status(err.status === 400 ? 400 : 503).json({ error: 'Odds unavailable', details: err.message });
    }
});

// ============ Radar Frame Index ============
// Radar is NOAA MRMS, a scan every 2 minutes, held in RAM and rendered by the
// extractor (no nowcast). LibreWXR's index still supplies the satellite
// frames, and its radar stands in while MRMS has nothing recent (extractor
// restarting and backfilling, or a feed outage). All visitors share one
// LibreWXR request per minute.
const LIBRE_HOST = 'https://api.librewxr.net';
const MRMS_TTL_MS = 15 * 1000;       // local call; a new scan shows within 15s of the extractor having it
const MRMS_STALE_S = 20 * 60;        // newest scan older than this: fall back to LibreWXR
let radarFramesCache = { data: null, fetchedAt: 0 };
let radarFramesInFlight = null;
let mrmsCache = { times: [], snow: false, fetchedAt: 0 };
let mrmsInFlight = null;

async function getLibreFrames() {
    if (radarFramesCache.data && Date.now() - radarFramesCache.fetchedAt < MINUTE) {
        return radarFramesCache.data;
    }
    // Many tile misses can expire the index at once: one upstream fetch for all
    radarFramesInFlight ??= getJson(`${LIBRE_HOST}/public/weather-maps.json`, 10000)
        .then(data => {
            radarFramesCache = { data, fetchedAt: Date.now() };
            return data;
        })
        .catch(err => {
            console.error('[RADAR]', err.message);
            if (!radarFramesCache.data) throw err;
            // Serve stale for a TTL rather than retrying upstream per tile batch
            radarFramesCache.fetchedAt = Date.now();
            return radarFramesCache.data;
        })
        .finally(() => { radarFramesInFlight = null; });
    return radarFramesInFlight;
}

// Scan times (epoch seconds, oldest first) in the extractor's ring; [] when it is unreachable.
// mrmsCache.snow: MRMS PrecipFlag has snow somewhere in the newest scan
function getMrmsTimes() {
    if (Date.now() - mrmsCache.fetchedAt < MRMS_TTL_MS) return Promise.resolve(mrmsCache.times);
    mrmsInFlight ??= getJson(`${EXTRACTOR_URL}/mrms`, 5000)
        .catch(err => { console.error('[MRMS]', err.message); return { frames: [] }; })
        .then(d => { mrmsCache = { times: d.frames, snow: !!d.snow, fetchedAt: Date.now() }; return d.frames; })
        .finally(() => { mrmsInFlight = null; });
    return mrmsInFlight;
}

// NEXRAD composite frames in the extractor: { frames, revs, snow } (revs: a frame is
// rebuilt when a nearer scan lands, and its crops are cached per rev); empty when unreachable
let nexradCache = { index: null, fetchedAt: 0 };
let nexradInFlight = null;
function getNexrad() {
    if (Date.now() - nexradCache.fetchedAt < MRMS_TTL_MS) return Promise.resolve(nexradCache.index);
    nexradInFlight ??= getJson(`${EXTRACTOR_URL}/nexrad`, 5000)
        .catch(err => { console.error('[NEXRAD]', err.message); return null; })
        .then(index => { nexradCache = { index, fetchedAt: Date.now() }; return index; })
        .finally(() => { nexradInFlight = null; });
    return nexradInFlight;
}

/**
 * The page's frame index: LibreWXR's (satellite included) with radar.past
 * from MRMS while it is current, else LibreWXR's own past frames. Never a
 * nowcast. radar.source says which ('mrms' | 'librewxr'). An MRMS frame
 * with a NEXRAD composite at its time carries the composite's rev as nx, and
 * radar.snow says whether any composite frame (or mrmsSnow: MRMS PrecipFlag) has snow.
 */
function shapeRadarFrames(libre, mrms, now = Date.now() / 1000, nexrad = null, mrmsSnow = false) {
    const live = mrms.length > 0 && now - mrms[mrms.length - 1] < MRMS_STALE_S;
    const nx = new Map((nexrad?.frames || []).map((t, i) => [t, nexrad.revs[i]]));
    return {
        ...libre,
        radar: live
            ? { source: 'mrms', nowcast: [], ...(nx.size || mrmsSnow ? { snow: !!nexrad?.snow || mrmsSnow } : {}),
                past: mrms.map(time => ({ time, path: `/mrms/${time}`, ...(nx.has(time) ? { nx: nx.get(time) } : {}) })) }
            : { source: 'librewxr', past: libre?.radar?.past || [], nowcast: [] },
    };
}

async function getRadarFrames() {
    const [libre, mrms, nexrad] = await Promise.all([getLibreFrames().catch(() => null), getMrmsTimes(), getNexrad()]);
    if (!libre && !mrms.length) throw new Error('No radar source reachable');
    return shapeRadarFrames(libre, mrms, undefined, nexrad, mrmsCache.snow);
}

app.get('/api/radar/frames', async (req, res) => {
    try {
        res.json(await getRadarFrames());
    } catch (err) {
        res.status(502).json({ error: 'Failed to fetch radar frames', details: err.message });
    }
});

// ============ Radar Tiles (proxy + cache + warming) ============
// MRMS tiles render in the extractor in ~10-30ms; LibreWXR (satellite, and
// radar when falling back) renders on demand and a cold tile can take 5-90s.
// Tiles are immutable per frame, so they are cached here, and the default
// views are pre-rendered for the newest frames.
const TILE_OPTS = '512';            // LibreWXR tile size (satellite is declared 256 client-side for 2x density)
// LibreWXR fallback style: the TWC rain table the extractor paints MRMS with
// (radar.html/css draw the legend from it); snow only exists in this fallback
const TILE_STYLE = '4/1_1';
const TILE_TTL_MS = 3 * HOUR;
const TILE_CACHE_MAX = 12000;       // 1-20KB each; ~800 warm tiles live at once plus browsing
const tileCache = new Map();        // key -> { body, type, at }
const tileInFlight = new Map();     // key -> Promise
// Radar tiles are 512px declared as 512, so source zoom = round(map zoom).
// The overview's embedded mini radar opens at 7.6 (z8, a wide box), the
// radar page at 8.2 (z8) and the overview's radar link at 8.5 (z9, the NYC
// viewport lon -75.5..-72.5, lat 39.8..41.8); 7 covers zooming out a step.
// ponytail: fixed box; derive from visitors' viewports if that matters.
const TILE_WARM = [
    { z: 7, bbox: { west: -78.5, east: -69.5, south: 38.3, north: 43.2 } },
    { z: 8, bbox: { west: -78.5, east: -69.5, south: 38.3, north: 43.2 } },
    { z: 9, bbox: { west: -75.5, east: -72.5, south: 39.8, north: 41.8 } },
];
// Newest frames warmed (~80 tiles each): the page opens on the newest and
// loads outward from it; older MRMS frames render on demand in milliseconds
const RADAR_WARM_FRAMES = 10;
const MRMS_MAXZOOM = 11;            // extractor MRMS_MAXZOOM, radar.js RADAR_MAXZOOM (tiles are drawn smooth)

// fc: 'mrms' an MRMS scan, 'sat' a satellite frame, '' a LibreWXR radar frame.
// MRMS and LibreWXR times collide (every 10-minute time is also a 2-minute one)
const tileKey = (time, z, x, y, fc, nx) => `${time}/${z}/${x}/${y}/${fc || ''}${nx ? `/${nx}` : ''}`;
const freshTile = key => {
    const hit = tileCache.get(key);
    return hit && Date.now() - hit.at < TILE_TTL_MS ? hit : null;
};

async function fetchTile(time, z, x, y, fc, nx) {
    const url = fc === 'mrms' ? `${EXTRACTOR_URL}/mrms/${time}/${z}/${x}/${y}.png${nx ? `?nx=${nx}` : ''}`
        : fc === 'sat' ? `${LIBRE_HOST}/v2/satellite/${time}/${TILE_OPTS}/${z}/${x}/${y}/0/0_0.png`
        : `${LIBRE_HOST}/v2/radar/${time}/${TILE_OPTS}/${z}/${x}/${y}/${TILE_STYLE}.png`;
    const res = await fetch(url, {
        headers: { 'User-Agent': USER_AGENT },
        signal: AbortSignal.timeout(120000)
    });
    return { status: res.status, type: res.headers.get('content-type'), body: Buffer.from(await res.arrayBuffer()) };
}

// Cached tile or one upstream fetch shared by everyone waiting for it.
// nx: the NEXRAD composite's rev at that time, drawn over MRMS (MRMS tiles only)
function getTile(time, z, x, y, fc, nx) {
    const key = tileKey(time, z, x, y, fc, nx);
    const hit = freshTile(key);
    if (hit) return Promise.resolve(hit);
    if (!tileInFlight.has(key)) {
        tileInFlight.set(key, fetchTile(time, z, x, y, fc, nx).then(t => {
            if (t.status === 200) {
                if (tileCache.size >= TILE_CACHE_MAX) tileCache.delete(tileCache.keys().next().value);
                tileCache.set(key, { ...t, at: Date.now() });
            }
            return t;
        }).finally(() => tileInFlight.delete(key)));
    }
    return tileInFlight.get(key);
}

app.get('/api/radar/tile/:time/:z/:x/:y.png', (req, res) => serveTile(req, res, false));
// Satellite (NOAA GMGSI via LibreWXR): hourly frames
app.get('/api/radar/sat/:time/:z/:x/:y.png', (req, res) => serveTile(req, res, true));

async function serveTile(req, res, sat) {
    const [time, z, x, y] = [req.params.time, req.params.z, req.params.x, req.params.y].map(Number);
    if (![time, z, x, y].every(Number.isInteger) || z < 3 || z > 12
        || x < 0 || y < 0 || x >= 2 ** z || y >= 2 ** z) {
        return res.status(400).end();
    }
    try {
        // The client names the radar source (?src=librewxr for fallback frames):
        // MRMS and LibreWXR share times, so one must never answer for the other
        const fc = sat ? 'sat' : req.query.src === 'librewxr' ? '' : 'mrms';
        // The page overzooms MRMS past its maxzoom (radar.js RADAR_MAXZOOM)
        if (fc === 'mrms' && z > MRMS_MAXZOOM) return res.status(404).end();
        if (req.query.nx !== undefined && (fc !== 'mrms' || typeof req.query.nx !== 'string' || !/^\d{1,12}$/.test(req.query.nx))) return res.status(400).end();
        // zoomed out the extractor draws MRMS alone (extractor NX_TILE_MINZOOM): one cache entry, not one per rev
        const nx = z >= 6 ? req.query.nx : undefined;
        const key = tileKey(time, z, x, y, fc, nx);
        // A cached tile was validated when fetched: serve it without touching
        // the index (a scan may just have left the ring the client still shows)
        if (!freshTile(key) && !tileInFlight.has(key)) {
            // Only frames in that source's index. The extractor answers 404 for
            // a scan not in its ring, which keeps a few scans past the listed
            // 60 for pages whose frame list is a minute old
            if (fc !== 'mrms' && !((await getLibreFrames())[sat ? 'satellite' : 'radar']?.[sat ? 'infrared' : 'past'] || [])
                .some(f => f.time === time)) return res.status(404).end();
            // One zoom action re-requests every visible tile for all 60 frames (~1000 misses)
            if (!takeToken(req.ip, tileBuckets, 1500, 60)) return res.status(429).end();
        }
        const t = await getTile(time, z, x, y, fc, nx);
        if (t.status !== 200) return res.status(t.status === 404 ? 404 : 502).end();
        res.set('Content-Type', t.type || 'image/png');
        res.set('Cache-Control', path.endsWith('palette.png') ? 'public, max-age=3600' : 'public, max-age=3600, immutable');
        res.send(t.body);
    } catch {
        res.status(502).end();
    }
}

// ============ MRMS for the WebGL radar (radar-gl.js): scan crops, motion, palette ============
// The page draws MRMS itself: per scan a gray crop of raw values over its view
// and the motion field over the same box; X-Crop gives the box the extractor
// snapped to. Crops are immutable per scan and small at the zooms people use,
// so the browser caches them and nothing is kept here.
const COORD = /^-?\d{1,3}(\.\d{1,6})?$/;
function mrmsCropQuery(q) {
    if (!['w', 's', 'e', 'n'].every(k => typeof q[k] === 'string' && COORD.test(q[k]))) return null;
    const [w, s, e, n] = ['w', 's', 'e', 'n'].map(k => Number(q[k]));
    if (!(-180 <= w && w < e && e <= 180 && -90 <= s && s < n && n <= 90)) return null;
    const step = q.step === undefined ? 1 : Number(q.step);
    if (!Number.isInteger(step) || step < 1 || step > 64) return null;
    if (q.mean !== undefined && q.mean !== '1') return null;
    return `w=${w}&s=${s}&e=${e}&n=${n}&step=${step}${q.mean ? '&mean=1' : ''}`;
}

async function proxyMrms(res, path) {
    try {
        const up = await fetch(`${EXTRACTOR_URL}${path}`, { signal: AbortSignal.timeout(30000) });
        // 404: the scan left the ring, or its motion is not computed yet (the page draws a plain cross-fade)
        if (!up.ok) return res.status(up.status === 404 || up.status === 400 ? up.status : 502).end();
        res.set('Content-Type', 'image/png');
        if (up.headers.get('x-crop')) res.set('X-Crop', up.headers.get('x-crop'));
        res.set('Cache-Control', 'public, max-age=3600');
        res.send(Buffer.from(await up.arrayBuffer()));
    } catch {
        res.status(502).end();
    }
}

app.get('/api/radar/mrms/palette.png', (req, res) => proxyMrms(res, '/mrms/palette.png'));
app.get('/api/radar/mrms/:time/:kind.png', (req, res) => {
    const { time, kind } = req.params;
    const query = mrmsCropQuery(req.query);
    if (!/^\d{10}$/.test(time) || !['crop', 'flow'].includes(kind) || !query || (kind === 'crop' && req.query.mean)) {
        return res.status(400).end();
    }
    // A view change asks for every scan's crop and motion (~120 requests): the tile bucket covers it
    // ponytail: shared with raster tiles; give crops their own bucket if quick pans start hitting 429
    if (!takeToken(req.ip, tileBuckets, 1500, 60)) return res.status(429).end();
    proxyMrms(res, `/mrms/${time}/${kind}.png?${query}`);
});

// NEXRAD composite crops (RGB: q, coverage, precip class) for the same view boxes;
// r is the frame's rev from the frame index, so a rebuilt frame is a new URL
app.get('/api/radar/nexrad/:time/crop.png', (req, res) => {
    const query = mrmsCropQuery(req.query);
    const rev = req.query.r;
    if (!/^\d{10}$/.test(req.params.time) || !query || req.query.mean || typeof rev !== 'string' || !/^\d{1,12}$/.test(rev)) {
        return res.status(400).end();
    }
    if (!takeToken(req.ip, tileBuckets, 1500, 60)) return res.status(429).end();
    proxyMrms(res, `/nexrad/${req.params.time}/crop.png?${query}&r=${rev}`);
});

// Cloud from space (GOES) and lightning strikes, for pages that draw them themselves
for (const [path, from] of [['/api/radar/cloud/frames', '/cloud'], ['/api/radar/strikes', '/strikes']]) {
    app.get(path, async (req, res) => {
        try {
            res.set('Cache-Control', 'public, max-age=60').json(await getJson(`${EXTRACTOR_URL}${from}`, 15000));
        } catch (err) {
            res.set('Cache-Control', 'no-store').status(502).json({ error: 'Not available', details: err.message });
        }
    });
}
app.get('/api/radar/cloud/:time/:kind.png', (req, res) => {
    const { time, kind } = req.params;
    const query = mrmsCropQuery(req.query);
    if (!/^\d{10}$/.test(time) || !['crop', 'flow'].includes(kind) || !query || req.query.mean) return res.status(400).end();
    if (!takeToken(req.ip, tileBuckets, 1500, 60)) return res.status(429).end();
    proxyMrms(res, `/cloud/${time}/${kind}.png?${query}`);
});

const lonToX = (lon, z) => Math.floor((lon + 180) / 360 * 2 ** z);
function latToY(lat, z) {
    const r = lat * Math.PI / 180;
    return Math.floor((1 - Math.log(Math.tan(r) + 1 / Math.cos(r)) / Math.PI) / 2 * 2 ** z);
}

let radarWarming = false;
async function warmRadarTiles() {
    // A stalled upstream must not stack passes (and sockets) every minute
    if (radarWarming) return;
    radarWarming = true;
    try {
        await warmRadarTilesOnce();
    } catch (err) {
        console.error('[RADAR WARM]', err.message);
    } finally {
        radarWarming = false;
    }
}

async function warmRadarTilesOnce() {
    const { radar } = await getRadarFrames();
    const fc = radar.source === 'mrms' ? 'mrms' : '';
    // Newest frame first: it is what the page opens on
    const frames = radar.past.slice(-RADAR_WARM_FRAMES).reverse();
    // Gate on cache state per tile so failures, eviction, expiry and
    // restarts all get re-warmed; in-flight dedup keeps overlapping passes cheap
    const jobs = [];
    for (const f of frames) {
        for (const { z, bbox } of TILE_WARM) {
            for (let x = lonToX(bbox.west, z); x <= lonToX(bbox.east, z); x++) {
                for (let y = latToY(bbox.north, z); y <= latToY(bbox.south, z); y++) {
                    if (!freshTile(tileKey(f.time, z, x, y, fc, f.nx))) jobs.push(() => getTile(f.time, z, x, y, fc, f.nx));
                }
            }
        }
    }
    if (!jobs.length) return;
    const t0 = Date.now();
    // Three at a time: gentle on the extractor's CPU and on a volunteer-run service
    let i = 0;
    await Promise.all([0, 1, 2].map(async () => {
        while (i < jobs.length) { try { await jobs[i++](); } catch { /* still a miss: next pass retries */ } }
    }));
    console.log(`[RADAR WARM] ${jobs.length} ${radar.source} tiles in ${Math.round((Date.now() - t0) / 1000)}s`);
}

// ============ Model fields (RRFS temp/dew point/wind/cloud, rendered by the extractor) ============
app.get('/api/radar/field', async (req, res) => {
    try {
        const mode = ['now', 'hourly', 'extended'].includes(req.query.mode) ? req.query.mode : 'hourly';
        // field: the extractor pre-fetches that field's hours in the background
        const field = /^[a-z]{1,10}$/.test(req.query.field || '') ? req.query.field : '';
        const index = await getJson(`${EXTRACTOR_URL}/fields?mode=${mode}&field=${field}`, 30000);
        res.set('Cache-Control', 'public, max-age=300');
        res.json(index);
    } catch (err) {
        res.status(502).json({ error: 'Model fields unavailable', details: err.message });
    }
});

// One loop is ~37 frames x ~12 visible tiles, re-requested on every zoom
const fieldBuckets = new Map();

// Tiles, the numbers/particles grid and tap-to-inspect values for one field
// and frame. src is rrfs (cycle HH, forecast hour fh) or rtma (analysis HHMM, fh 0).
const FIELD_FRAME = '/api/radar/field/:name/:src/:date/:cycle/:fh';
app.get(`${FIELD_FRAME}/:z/:x/:y.png`, (req, res) =>
    proxyField(req, res, 'png', `&z=${req.params.z}&x=${req.params.x}&y=${req.params.y}`, true));
// The whole map, or with w, s, e, n and step a part of it close up (X-Grid says which)
app.get(`${FIELD_FRAME}/grid.bin`, (req, res) => {
    const part = fieldPart(req.query);
    if (part === null) return res.status(400).end();
    proxyField(req, res, 'grid', part, true);
});
app.get(`${FIELD_FRAME}/point`, (req, res) => {
    const [lat, lon] = [Number(req.query.lat), Number(req.query.lon)];
    if (!(Math.abs(lat) <= 90 && Math.abs(lon) <= 180)) return res.status(400).end();
    proxyField(req, res, 'point', `&lat=${lat.toFixed(4)}&lon=${lon.toFixed(4)}`, false);
});

// '' for the whole map, null for a part that is not one (the extractor snaps and limits the rest)
function fieldPart(q) {
    const given = ['w', 's', 'e', 'n', 'step'].filter(k => q[k] !== undefined);
    if (!given.length) return '';
    if (given.length < 5 || !['0.025', '0.05'].includes(q.step)
        || !['w', 's', 'e', 'n'].every(k => typeof q[k] === 'string' && COORD.test(q[k]))) return null;
    const [w, s, e, n] = ['w', 's', 'e', 'n'].map(k => Number(q[k]));
    return w < e && s < n && e - w <= 10 && n - s <= 10 ? `&w=${w}&s=${s}&e=${e}&n=${n}&step=${q.step}` : null;
}

async function proxyField(req, res, kind, extra, immutable) {
    const { name, src, date, cycle, fh } = req.params;
    if (!/^[a-z]{1,10}$/.test(name) || !/^(rrfs|rtma)$/.test(src) || !/^\d{8}$/.test(date)
        || !/^\d{2}(\d{2})?$/.test(cycle) || !Object.values(req.params).slice(4).every(v => /^\d{1,4}$/.test(v))) {
        return res.status(400).end();
    }
    // ponytail: every miss renders in the extractor (~20ms warm); wrap in tileCache if extractor CPU bites
    if (!takeToken(req.ip, fieldBuckets, 1500, 60)) return res.status(429).end();
    try {
        const up = await fetch(`${EXTRACTOR_URL}/fields/${name}.${kind}?src=${src}&date=${date}&cycle=${cycle}&fh=${fh}${extra}`,
            { signal: AbortSignal.timeout(60000) });
        if (!up.ok) return res.status(up.status >= 500 ? 502 : up.status).end();
        res.set('Content-Type', up.headers.get('content-type'));
        if (up.headers.get('x-grid')) res.set('X-Grid', up.headers.get('x-grid'));
        // A frame's data never changes; a point's answer grows as more fields get cached, and a
        // tile still missing its Hawaii part (the extractor says no-store) fills in later
        const partial = /no-store/.test(up.headers.get('cache-control') || '');
        res.set('Cache-Control', immutable && !partial ? 'public, max-age=86400, immutable' : 'no-store');
        res.send(Buffer.from(await up.arrayBuffer()));
    } catch {
        res.status(502).end();
    }
}

// ============ Overview: point forecast and place search ============
// Observed now (RTMA), the hourly RRFS series and daily NBM rows for one
// place. A place in a region the extractor has not cut yet comes back with
// building: true and no hourly (daily_building: true and no daily for NBM);
// the page asks again a few seconds later.
app.get('/api/forecast', async (req, res) => {
    const [lat, lon] = [Number(req.query.lat), Number(req.query.lon)];
    if (!(Math.abs(lat) <= 90 && Math.abs(lon) <= 180)) return res.status(400).json({ error: 'Invalid lat/lon' });
    if (rateLimited(req, res)) return;
    try {
        // Daily rows are cut on the place's calendar, so the zone goes first
        const tz = await placeZone(lat, lon);
        const up = await fetch(`${EXTRACTOR_URL}/forecast?lat=${lat.toFixed(4)}&lon=${lon.toFixed(4)}&tz=${encodeURIComponent(tz)}`,
            { signal: AbortSignal.timeout(60000) });
        const body = await up.json();
        if (!up.ok) return res.status(up.status >= 500 ? 502 : up.status).json(body);
        body.tz = tz;
        // Observations turn over every 15 minutes; a building answer must not stick
        res.set('Cache-Control', body.building || body.daily_building ? 'no-store' : 'public, max-age=120');
        res.json(body);
    } catch (err) {
        res.status(502).json({ error: 'Forecast unavailable', details: err.message });
    }
});

// Rain in the next hour: a minute at a time from the newest radar scan. Apart from
// /api/forecast, whose answer the page keeps for its instant paint: minutes go stale in one.
app.get('/api/nowcast', async (req, res) => {
    const [lat, lon] = [Number(req.query.lat), Number(req.query.lon)];
    if (!(Math.abs(lat) <= 90 && Math.abs(lon) <= 180)) return res.status(400).json({ error: 'Invalid lat/lon' });
    if (rateLimited(req, res)) return;
    try {
        const up = await fetch(`${EXTRACTOR_URL}/nowcast?lat=${lat.toFixed(4)}&lon=${lon.toFixed(4)}`, { signal: AbortSignal.timeout(20000) });
        const body = await up.json();
        const fresh = up.ok && Date.now() / 1000 - body.time < MRMS_STALE_S;
        res.set('Cache-Control', fresh ? 'public, max-age=60' : 'no-store');
        if (!up.ok) return res.status(up.status >= 500 ? 502 : up.status).json(body);
        res.json(fresh ? body : { stale: true });
    } catch (err) {
        res.status(502).json({ error: 'Nowcast unavailable', details: err.message });
    }
});

// For the app's notifications: should it tell the user now? notify is true when rain or snow
// starts within `within` minutes (default 20, 5-60) and it is dry now; text is the page's own
// sentence ("Heavy snow starting in 12 min, for about 40 min, up to 1.2 in an hour"). raining says
// whether anything is falling now, so a caller can notify once per wet spell. start/end: epoch s,
// null = already started / past the lead; peak: light | moderate | heavy (snow on its own scale);
// kind: rain | snow | wet snow | sleet | freezing rain (the spell's worst); rate: peak liquid mm/h.
function shapeNotify(nc, now, within, nextHour, units = {}) {
    const depth = units.precip === 'mm' ? inches => `${(inches * 2.54).toFixed(1)} cm` : undefined;
    const r = nc?.rain;
    const soon = !!r && r.start != null && r.start * 1000 > now && r.start * 1000 - now <= within * 60000;
    const at = r ? Math.max(0, Math.round(((r.start ?? nc.time) - nc.time) / 60)) : 0;
    const kind = r ? r.kind ?? (nc.snow?.[at] ? 'snow' : 'rain') : null;
    return {
        notify: soon, raining: !!r && r.start == null, text: r ? nextHour(nc, now, depth) : '',
        start: r?.start ?? null, end: r?.end ?? null, peak: r?.peak ?? null, kind, rate: r?.rate ?? null,
        snow: kind === 'snow' || kind === 'wet snow', scan: nc?.time ?? null,
    };
}

// The newest nowcast. A stale ring says nothing about the next hour: nobody is ever told anything from it
async function fetchNowcast(p) {
    const nc = await getJson(`${EXTRACTOR_URL}/nowcast?lat=${p.lat.toFixed(4)}&lon=${p.lon.toFixed(4)}`, 20000);
    if (!(Date.now() / 1000 - nc.time < MRMS_STALE_S)) throw Object.assign(new Error('Radar is stale'), { status: 503 });
    return nc;
}

app.get('/api/nowcast/notify', async (req, res) => {
    const [lat, lon] = [Number(req.query.lat), Number(req.query.lon)];
    const within = req.query.within === undefined ? 20 : Number(req.query.within);
    if (!(Math.abs(lat) <= 90 && Math.abs(lon) <= 180) || !(within >= 5 && within <= 60)) return res.status(400).json({ error: 'Invalid lat/lon/within' });
    if (rateLimited(req, res)) return;
    try {
        const [nc, [, forecast]] = await Promise.all([fetchNowcast({ lat, lon }), sharedModules()]);
        res.set('Cache-Control', 'no-store').json(shapeNotify(nc, Date.now(), within, forecast.nextHour));
    } catch (err) {
        res.status([400, 503].includes(err.status) ? err.status : 502).json({ error: err.status ? err.message : 'Nowcast unavailable', details: err.message });
    }
});

// IANA zone for a place: NWS /points (cached with the station lookup), or
// the longitude guess when NWS has no answer within 1.5 s (the lookup keeps
// going and fills the cache for the next request) or none at all.
const TZ_NAME = /^[A-Za-z_]+\/[A-Za-z_\/+-]+$/;
const validZone = z => {
    if (typeof z !== 'string' || z.length > 48 || !TZ_NAME.test(z)) return false;
    try { new Intl.DateTimeFormat('en-US', { timeZone: z }); return true; } catch { return false; }
};
// ponytail: lower-48 longitude bands plus Hawaii, an approximation (Arizona, the
// Indiana and Dakota splits come out wrong); NWS answers cover those
const zoneByLongitude = lon => lon > -87.5 ? 'America/New_York' : lon > -101 ? 'America/Chicago'
    : lon > -114.5 ? 'America/Denver' : lon > -140 ? 'America/Los_Angeles' : 'Pacific/Honolulu';
async function findZone(lat, lon, waitMs = 1500) {
    let timer;
    const late = new Promise(r => { timer = setTimeout(r, waitMs, null); });
    const zone = await Promise.race([nwsPoint(lat, lon).then(p => p.timeZone, () => null), late]);
    clearTimeout(timer);
    return validZone(zone) ? { tz: zone, guess: false } : { tz: zoneByLongitude(lon), guess: true };
}
const placeZone = async (lat, lon) => (await findZone(lat, lon)).tz;

// OpenStreetMap Nominatim: identifying User-Agent, at most one request a
// second across all users (its usage policy), answers cached for a day.
const GEOCODE_TTL_MS = DAY;
const geocodeCache = new Map();
let geocodeChain = Promise.resolve();
function nominatim(path) {
    const hit = geocodeCache.get(path);
    if (hit && Date.now() - hit.at < GEOCODE_TTL_MS) return Promise.resolve(hit.data);
    const run = geocodeChain.then(async () => {
        const data = await getJson(`https://nominatim.openstreetmap.org/${path}`, 10000);
        if (geocodeCache.size >= 300) geocodeCache.delete(geocodeCache.keys().next().value);
        geocodeCache.set(path, { data, at: Date.now() });
        return data;
    });
    geocodeChain = run.catch(() => {}).then(() => new Promise(r => setTimeout(r, 1100)));
    return run;
}

const placeName = a => [a.city || a.town || a.village || a.hamlet || a.suburb || a.county, a.state]
    .filter(Boolean).join(', ');
// Street results read as "12 Main St, Hoboken"; places as "Hoboken, New Jersey"
const streetName = a => a.road && [[a.house_number, a.road].filter(Boolean).join(' '),
    a.city || a.town || a.village || a.hamlet || a.suburb].filter(Boolean).join(', ');

function nominatimResult(r) {
    const a = r.address || {};
    const street = (a.house_number || r.category === 'highway' || r.type === 'house') && streetName(a);
    return { name: street || placeName(a) || r.display_name, detail: r.display_name, address: !!street,
        lat: Number(r.lat), lon: Number(r.lon) };
}

/** One Photon GeoJSON feature as a search result, named the way nominatimResult names them. */
function photonResult(f) {
    const p = f.properties || {};
    const town = p.city || p.locality || p.district;
    const road = p.housenumber ? p.street : p.type === 'street' && p.name;
    const street = road && streetName({ house_number: p.housenumber, road, city: town });
    const place = p.osm_value === 'postcode' ? town || p.county : p.name || town || p.county;
    const uniq = xs => [...new Set(xs.filter(Boolean))].join(', ');
    return {
        name: street || (p.type === 'state' ? p.name : [place, p.state].filter(Boolean).join(', ')),
        detail: uniq([p.name, [p.housenumber, p.street].filter(Boolean).join(' '), p.city, p.county, p.state, p.postcode]),
        address: !!street,
        lat: f.geometry.coordinates[1], lon: f.geometry.coordinates[0]
    };
}

// Forward search goes to Photon (komoot): built for type-ahead, no one-a-second
// queue. A few requests at a time; Nominatim is the fallback when it fails.
// Both are boxed to the forecast area: the lower 48 and Hawaii (Alaska stays out).
const SEARCH_LIMIT = 6;
const PHOTON_MAX_ACTIVE = 4;
let photonActive = 0;
const photonWaiting = [];
async function photon(q) {
    if (photonActive >= PHOTON_MAX_ACTIVE) await new Promise(r => photonWaiting.push(r));   // slot handed over
    else photonActive++;
    try {
        // the box also takes in Mexico, whose results the US filter drops: ask for extra
        return await getJson(`https://photon.komoot.io/api/?limit=${SEARCH_LIMIT * 2}&lang=en&bbox=-161,18,-66,50`
            + `&osm_tag=!highway:bus_stop&q=${encodeURIComponent(q)}`, 2500);
    } finally {
        const next = photonWaiting.shift();
        if (next) next(); else photonActive--;
    }
}

async function forwardSearch(q) {
    let results;
    try {
        const data = await photon(q);
        results = (data.features || []).filter(f => f.properties?.countrycode === 'US' && f.geometry).map(photonResult);
    } catch (err) {
        console.warn(`Photon search failed (${err.message}); using Nominatim`);
        // Bounded to the forecast area (the lower 48 and Hawaii): the models cover nothing else
        const rows = await nominatim(`search?format=jsonv2&addressdetails=1&countrycodes=us&limit=${SEARCH_LIMIT}`
            + `&viewbox=-161,53,-61,18&bounded=1&q=${encodeURIComponent(q)}`);
        results = rows.map(nominatimResult);
    }
    const seen = new Set();
    return results.filter(r => !seen.has(r.name + '|' + r.detail) && seen.add(r.name + '|' + r.detail)).slice(0, SEARCH_LIMIT);
}

// Forward answers cached a day by normalized query; concurrent identical queries share one lookup
const searchKey = q => String(q || '').trim().toLowerCase().replace(/\s+/g, ' ').slice(0, 100);
const searchCache = new Map();
function searchPlaces(key) {
    const hit = searchCache.get(key);
    if (hit && Date.now() - hit.at < GEOCODE_TTL_MS) return hit.promise;
    const promise = forwardSearch(key);
    searchCache.delete(key);
    if (searchCache.size >= 500) searchCache.delete(searchCache.keys().next().value);
    searchCache.set(key, { at: Date.now(), promise });
    promise.catch(() => { if (searchCache.get(key)?.promise === promise) searchCache.delete(key); });
    return promise;
}

app.get('/api/geocode', async (req, res) => {
    if (rateLimited(req, res)) return;
    try {
        if (req.query.lat !== undefined) {
            const [lat, lon] = [Number(req.query.lat), Number(req.query.lon)];
            if (!(Math.abs(lat) <= 90 && Math.abs(lon) <= 180)) return res.status(400).json({ error: 'Invalid lat/lon' });
            // Rounded to 3 decimals, so the day-long nominatim() cache catches nearby fixes
            const r = await nominatim(`reverse?format=jsonv2&zoom=14&addressdetails=1&lat=${lat.toFixed(3)}&lon=${lon.toFixed(3)}`);
            return res.json({ name: r.address ? placeName(r.address) : '' });
        }
        const key = searchKey(req.query.q);
        if (key.length < 2) return res.json([]);
        res.json(await searchPlaces(key));
    } catch (err) {
        res.status(502).json({ error: 'Place search unavailable', details: err.message });
    }
});

// ============ Observed history (NWS station observations) ============
// The last 25 clock hours at the nearest NWS station, one observation per
// hour: the one nearest the routine :51 METAR that has a temperature, else
// the latest in the hour. Hours without reports stay in, all null.
const cToF = c => c == null ? null : Math.round((c * 9 / 5 + 32) * 10) / 10;
const kmhToMph = k => k == null ? null : Math.round(k / 1.609344 * 10) / 10;
// Sky cover (%) from the report's cloud layers: the most covered layer, at the middle of its oktas
const CLOUD_PCT = { SKC: 0, CLR: 0, FEW: 19, SCT: 44, BKN: 75, OVC: 100, VV: 100 };
const cloudCover = layers => {
    const v = (layers || []).map(l => CLOUD_PCT[l.amount]).filter(x => x != null);
    return v.length ? Math.max(...v) : null;
};

function bucketObservations(features, nowMs) {
    const byHour = new Map();
    for (const f of features || []) {
        const p = f.properties || {};
        const at = Date.parse(p.timestamp);
        if (!Number.isFinite(at)) continue;
        const t = Math.floor(at / HOUR) * HOUR;
        if (!byHour.has(t)) byHour.set(t, []);
        byHour.get(t).push({ p, at });
    }
    const end = Math.floor(nowMs / HOUR) * HOUR;
    const hours = [];
    for (let t = end - 24 * HOUR; t <= end; t += HOUR) {
        const obs = byHour.get(t) || [];
        // Nearest :51; ties go to a METAR/SPECI (non-empty rawMessage), then the later report
        const nearest51 = list => list.reduce((a, b) => {
            if (!a) return b;
            const da = Math.abs((a.at - t) / MINUTE - 51), db = Math.abs((b.at - t) / MINUTE - 51);
            if (db !== da) return db < da ? b : a;
            if (!!a.p.rawMessage !== !!b.p.rawMessage) return b.p.rawMessage ? b : a;
            return b.at > a.at ? b : a;
        }, null);
        const withTemp = obs.filter(o => o.p.temperature?.value != null);
        // No temperature anywhere in the hour: the latest report
        const pick = withTemp.length ? nearest51(withTemp) : obs.reduce((a, b) => (!a || b.at > a.at ? b : a), null);
        const p = pick?.p || {};
        // 5-minute reports carry no precipitation; take it from the hour's METAR
        const metar = nearest51(obs.filter(o => o.p.rawMessage && o.p.precipitationLastHour?.value != null));
        const mm = (metar?.p || p).precipitationLastHour?.value;
        // Clouds from the latest METAR (the hour's, else the last hour's while this one's :51 is not in):
        // 5-minute reports see only what the sensor does below 12,000 ft, so between METARs a sky of
        // observer-reported cirrus would drop to clear
        const sky = [...(byHour.get(t - HOUR) || []), ...obs].filter(o => o.p.rawMessage && o.p.cloudLayers?.length)
            .reduce((a, b) => (!a || b.at > a.at ? b : a), null);
        hours.push({
            t,
            tmp: cToF(p.temperature?.value),
            dpt: cToF(p.dewpoint?.value),
            wind: kmhToMph(p.windSpeed?.value),
            dir: p.windDirection?.value ?? null,
            gust: kmhToMph(p.windGust?.value),
            precip: mm == null ? null : Math.round(mm / 25.4 * 1000) / 1000,
            text: p.textDescription || null,
            cloud: cloudCover((sky?.p || p).cloudLayers)
        });
    }
    return hours;
}

const kmBetween = (lat1, lon1, lat2, lon2) => {
    const r = Math.PI / 180;
    const a = Math.sin((lat2 - lat1) * r / 2) ** 2
        + Math.cos(lat1 * r) * Math.cos(lat2 * r) * Math.sin((lon2 - lon1) * r / 2) ** 2;
    return 12742 * Math.asin(Math.sqrt(a));
};

// NWS /points for a place (its station list and time zone) and place ->
// station change only when NWS redraws its grid; observations every 10
// minutes per station. Concurrent askers share one request.
// ponytail: the last two are unbounded, fine at personal-tool scale; add an LRU cap if traffic grows
const pointsCache = new Map();
const stationCache = new Map();
const obsCache = new Map();
function nwsPoint(lat, lon) {
    const key = `${lat.toFixed(2)},${lon.toFixed(2)}`;
    const hit = pointsCache.get(key);
    if (hit && (hit.pending || Date.now() - hit.at < (hit.ok ? 7 * DAY : DAY))) return hit.promise;
    const promise = getJson(`https://api.weather.gov/points/${lat.toFixed(4)},${lon.toFixed(4)}`, 10000)
        .then(d => d.properties);
    const entry = { promise, pending: true };
    pointsCache.delete(key);
    if (pointsCache.size >= 2000) pointsCache.delete(pointsCache.keys().next().value);
    pointsCache.set(key, entry);
    promise.then(() => Object.assign(entry, { pending: false, ok: true, at: Date.now() }),
        err => {
            // Outside NWS coverage stays known for a day; other failures retry next time
            if (err.status !== 404) return pointsCache.delete(key);
            Object.assign(entry, { pending: false, ok: false, at: Date.now(),
                promise: Promise.reject(Object.assign(new Error('Outside NWS coverage'), { status: 404 })) });
            entry.promise.catch(() => {});
        });
    return promise;
}

async function nearestStation(lat, lon) {
    const key = `${lat.toFixed(2)},${lon.toFixed(2)}`;
    const hit = stationCache.get(key);
    if (hit && Date.now() - hit.at < 7 * DAY) return hit.station;
    const point = await nwsPoint(lat, lon);
    const list = await getJson(point.observationStations, 10000);
    const f = list.features?.[0];
    if (!f) throw Object.assign(new Error('No observation station near this place'), { status: 404 });
    const [slon, slat] = f.geometry.coordinates;
    const station = { id: f.properties.stationIdentifier, name: f.properties.name, lat: slat, lon: slon };
    stationCache.set(key, { station, at: Date.now() });
    return station;
}

// One Aviation Weather Center METAR as an NWS observation feature (NWS units: C, km/h, degrees, mm, m)
function metarFeature(m) {
    const kmh = kt => (typeof kt === 'number' ? kt * 1.852 : null);
    return { properties: {
        timestamp: new Date(m.obsTime * 1000).toISOString(), rawMessage: m.rawOb || '', textDescription: null,
        temperature: { value: m.temp ?? null }, dewpoint: { value: m.dewp ?? null },
        windSpeed: { value: kmh(m.wspd) }, windGust: { value: kmh(m.wgst) },
        windDirection: { value: typeof m.wdir === 'number' ? m.wdir : null },   // 'VRB' has none
        // a trace (P0000, 0.005 in) is not measurable rain
        precipitationLastHour: { value: typeof m.precip === 'number' ? (m.precip < 0.01 ? 0 : m.precip * 25.4) : null },
        // a clear sky (and CAVOK, or vertical visibility as OVX) has no layers, only the top-level cover
        cloudLayers: m.clouds?.length
            ? m.clouds.map(c => ({ amount: c.cover, base: { value: c.base == null ? null : c.base * 0.3048 } }))
            : m.cover ? [{ amount: { CAVOK: 'CLR', OVX: 'VV' }[m.cover] || m.cover, base: { value: null } }] : []
    } };
}

// The NWS feed drops reports (PHNL: 8 of 24 hours missing, others with a null temperature the METAR
// text has); the AWC's METARs fill each report time NWS has no temperature for. Where NWS has the
// report, its empty fields are filled in place, so its own text (Snow, Fog) stays
function mergeMetars(features, metars) {
    const byMinute = new Map(features.filter(f => Number.isFinite(Date.parse(f.properties?.timestamp)))
        .map(f => [Math.floor(Date.parse(f.properties.timestamp) / MINUTE), f]));
    const added = [];
    for (const m of metars || []) {
        if (!m.obsTime || m.temp == null) continue;
        const nws = byMinute.get(Math.floor(m.obsTime / 60));
        if (nws?.properties.temperature?.value != null) continue;
        const p = metarFeature(m).properties;
        if (!nws) { added.push({ properties: p }); continue; }
        for (const [k, v] of Object.entries(p)) {
            const cur = nws.properties[k];
            const empty = cur == null || cur === '' || (Array.isArray(cur) ? !cur.length : typeof cur === 'object' && cur.value == null);
            if (empty) nws.properties[k] = v;
        }
    }
    return features.concat(added);
}

function stationObservations(id) {
    const hit = obsCache.get(id);
    if (hit && (hit.pending || Date.now() - hit.at < 10 * MINUTE)) return hit.promise;
    const start = new Date(Date.now() - 26 * HOUR).toISOString().replace(/\.\d+Z$/, 'Z');
    const metars = getJson(`https://aviationweather.gov/api/data/metar?ids=${id}&hours=26&format=json`, 10000)
        .catch(err => { console.warn(`AWC METARs ${id}: ${err.message}`); return []; });
    const promise = Promise.all([getJson(`https://api.weather.gov/stations/${id}/observations?start=${start}&limit=500`, 15000), metars])
        .then(([d, m]) => mergeMetars(d.features || [], Array.isArray(m) ? m : []));
    const entry = { promise, pending: true };
    obsCache.set(id, entry);
    promise.then(() => Object.assign(entry, { pending: false, at: Date.now() }), () => obsCache.delete(id));
    return promise;
}

app.get('/api/history', async (req, res) => {
    const [lat, lon] = [Number(req.query.lat), Number(req.query.lon)];
    if (req.query.lat === '' || req.query.lon === '' || !(Math.abs(lat) <= 90 && Math.abs(lon) <= 180)) {
        return res.status(400).json({ error: 'Invalid lat/lon' });
    }
    if (rateLimited(req, res)) return;
    try {
        const s = await nearestStation(lat, lon);
        const features = await stationObservations(s.id);
        res.set('Cache-Control', 'public, max-age=300');
        res.json({
            station: { id: s.id, name: s.name, km: Math.round(kmBetween(lat, lon, s.lat, s.lon) * 10) / 10 },
            hours: bucketObservations(features, Date.now())
        });
    } catch (err) {
        if (err.status === 404) return res.status(404).json({ error: 'No NWS observations for this place' });
        res.status(502).json({ error: 'Observations unavailable', details: err.message });
    }
});

// ============ Air quality (AirNow monitors) and pollen (Google) ============
// AirNow's hourly file holds every monitor's latest AQI (~4,400 sites, ~1 MB),
// posted ~45 minutes after the hour; one fetch serves every place.
// ponytail: nearest monitor per pollutant; NOAA AQM 5 km forecasts (NOMADS only, no idx) if a monitor is too far
const AIRNOW_URL = 'https://files.airnowtech.org/airnow';
const AIR_KM = 40;   // farther than this a monitor says little about the place
let airnowCache = null;

function parseAirnow(text) {
    const [head, ...lines] = text.trim().split('\n').map(l => l.trim().slice(1, -1).split('","'));
    const col = Object.fromEntries(head.map((k, i) => [k, i]));
    const aqi = v => v === '' || v == null ? null : Number(v);
    return lines.map(r => ({
        name: r[col.SiteName], lat: Number(r[col.Latitude]), lon: Number(r[col.Longitude]),
        // ValidDate/ValidTime are GMT
        at: Date.parse(`${r[col.ValidDate].replace(/(\d+)\/(\d+)\/(\d+)/, '$3-$1-$2')}T${r[col.ValidTime]}Z`),
        pm25: aqi(r[col.PM25_AQI]), o3: aqi(r[col.OZONE_AQI])
    })).filter(s => Number.isFinite(s.lat) && Number.isFinite(s.lon) && (s.pm25 != null || s.o3 != null));
}

function airnowSites() {
    if (airnowCache && (airnowCache.pending || Date.now() - airnowCache.at < 15 * MINUTE)) return airnowCache.promise;
    const promise = (async () => {
        for (let back = 1; back <= 4; back++) {   // the newest hour's file may not be posted yet
            const ymdh = new Date(Date.now() - back * HOUR).toISOString().slice(0, 13).replace(/[-T]/g, '');
            try {
                const res = await httpGet(`${AIRNOW_URL}/${ymdh.slice(0, 4)}/${ymdh.slice(0, 8)}/HourlyAQObs_${ymdh}.dat`, 20000);
                return parseAirnow(await res.text());
            } catch (err) {
                if (err.status !== 404 && err.status !== 403) throw err;
            }
        }
        throw new Error('No recent AirNow file');
    })();
    const entry = { promise, pending: true };
    airnowCache = entry;
    promise.then(() => Object.assign(entry, { pending: false, at: Date.now() }),
        () => { if (airnowCache === entry) airnowCache = null; });
    return promise;
}

// The AQI at a place: the worse of its nearest PM2.5 and nearest ozone monitors
function airAt(sites, lat, lon) {
    const nearest = key => sites.reduce((best, s) => {
        if (s[key] == null) return best;
        const km = kmBetween(lat, lon, s.lat, s.lon);
        return km <= AIR_KM && (!best || km < best.km) ? { aqi: s[key], site: s.name, km: Math.round(km * 10) / 10, at: s.at } : best;
    }, null);
    const pm25 = nearest('pm25'), o3 = nearest('o3');
    if (!pm25 && !o3) return null;
    const main = !o3 || (pm25 && pm25.aqi >= o3.aqi) ? 'pm25' : 'o3';
    return { aqi: (main === 'pm25' ? pm25 : o3).aqi, main, pm25, o3 };
}

// Google Pollen: 1 km grid, 5 daily forecasts; tree, grass and weed indexes 0-5
const POLLEN_KEY = process.env.GOOGLE_POLLEN_KEY || '';
const pollenCache = new Map();   // ponytail: unbounded, fine for a handful of saved places

function shapePollen(d) {
    return (d.dailyInfo || []).map(day => {
        const type = Object.fromEntries((day.pollenTypeInfo || []).map(t => [t.code.toLowerCase(), t.indexInfo?.value ?? null]));
        const plants = (day.plantInfo || []).filter(p => p.indexInfo?.value > 0)
            .sort((a, b) => b.indexInfo.value - a.indexInfo.value).map(p => p.displayName);
        const { year, month, day: dd } = day.date;
        return { date: `${year}-${String(month).padStart(2, '0')}-${String(dd).padStart(2, '0')}`,
            tree: type.tree ?? null, grass: type.grass ?? null, weed: type.weed ?? null, plants: plants.slice(0, 3) };
    });
}

function pollenAt(lat, lon) {
    if (!POLLEN_KEY) return Promise.resolve(null);
    const key = `${lat.toFixed(2)},${lon.toFixed(2)}`;
    const hit = pollenCache.get(key);
    if (hit && (hit.pending || Date.now() - hit.at < 3 * HOUR)) return hit.promise;
    const promise = getJson(`https://pollen.googleapis.com/v1/forecast:lookup?key=${POLLEN_KEY}`
        + `&location.latitude=${lat.toFixed(4)}&location.longitude=${lon.toFixed(4)}&days=5&plantsDescription=false`, 15000)
        .then(shapePollen);
    const entry = { promise, pending: true };
    pollenCache.set(key, entry);
    promise.then(() => Object.assign(entry, { pending: false, at: Date.now() }), () => pollenCache.delete(key));
    return promise;
}

app.get('/api/air', async (req, res) => {
    const [lat, lon] = [Number(req.query.lat), Number(req.query.lon)];
    if (req.query.lat === '' || req.query.lon === '' || !(Math.abs(lat) <= 90 && Math.abs(lon) <= 180)) {
        return res.status(400).json({ error: 'Invalid lat/lon' });
    }
    if (rateLimited(req, res)) return;
    // each half stands alone: one source down leaves the other card filled
    const [air, pollen] = await Promise.all([
        airnowSites().then(s => airAt(s, lat, lon)).catch(err => { console.warn('[AIR]', err.message); return null; }),
        pollenAt(lat, lon).catch(err => { console.warn('[POLLEN]', err.message); return null; })
    ]);
    res.set('Cache-Control', 'public, max-age=600');
    res.json({ air, pollen });
});

// ============ Weather Alerts (LibreWXR / NWS-CAP) ============
// Cached per rounded location so all viewers of an area share one
// upstream request every 2 minutes.
const alertsCache = new Map();
const ALERTS_TTL_MS = 2 * MINUTE;

app.get('/api/radar/alerts', async (req, res) => {
    const lat = parseFloat(req.query.lat);
    const lon = parseFloat(req.query.lon);
    const radius = Math.min(1500, Math.max(50, parseInt(req.query.radius, 10) || 700));
    if (!Number.isFinite(lat) || !Number.isFinite(lon) || Math.abs(lat) > 85 || Math.abs(lon) > 180) {
        return res.status(400).json({ error: 'Invalid lat/lon' });
    }

    const key = `${lat.toFixed(1)},${lon.toFixed(1)},${radius}`;
    const hit = alertsCache.get(key);
    if (hit && Date.now() - hit.at < ALERTS_TTL_MS) {
        res.set('X-Cache', 'HIT');
        return res.json(hit.data);
    }
    if (rateLimited(req, res)) return;

    try {
        const data = await getJson(
            `${LIBRE_HOST}/v2/alerts?lat=${lat.toFixed(1)}&lon=${lon.toFixed(1)}&radius=${radius}`, 10000);
        alertsCache.delete(key);
        alertsCache.set(key, { data, at: Date.now() });
        // Bound growth from scattered map positions
        if (alertsCache.size > 50) alertsCache.delete(alertsCache.keys().next().value);
        res.set('X-Cache', 'MISS');
        res.json(data);
    } catch (err) {
        console.error('[ALERTS]', err.message);
        if (hit) {
            res.set('X-Cache', 'STALE');
            return res.json(hit.data);
        }
        res.status(502).json({ error: 'Failed to fetch alerts', details: err.message });
    }
});


// Fast single-shot probe for optional painted-map layers in/near the viewport (<1ms in extractor RAM)
app.get('/api/radar/offers', async (req, res) => {
    const query = mrmsCropQuery({ w: req.query.w, s: req.query.s, e: req.query.e, n: req.query.n });
    if (!query) return res.status(400).json({ error: 'Invalid bounds' });
    try {
        const data = await getJson(`${EXTRACTOR_URL}/offers?${query}`, 5000);
        res.set('Cache-Control', 'public, max-age=60').json(data);
    } catch (err) {
        res.set('Cache-Control', 'no-store').status(502).json({ error: 'Offers unavailable', details: err.message });
    }
});

// Single-roundtrip place bundle for mobile clients: forecast, history, alerts, nowcast & air in parallel
app.get('/api/place-bundle', async (req, res) => {
    const [lat, lon] = [Number(req.query.lat), Number(req.query.lon)];
    if (req.query.lat === '' || req.query.lon === '' || !(Math.abs(lat) <= 90 && Math.abs(lon) <= 180)) {
        return res.status(400).json({ error: 'Invalid lat/lon' });
    }
    if (rateLimited(req, res)) return;
    const radius = Math.min(1500, Math.max(50, parseInt(req.query.radius, 10) || 50));
    const lat4 = lat.toFixed(4);
    const lon4 = lon.toFixed(4);
    const alertsKey = `${lat.toFixed(1)},${lon.toFixed(1)},${radius}`;

    const fetchForecast = (async () => {
        const tz = await placeZone(lat, lon);
        const up = await fetch(`${EXTRACTOR_URL}/forecast?lat=${lat4}&lon=${lon4}&tz=${encodeURIComponent(tz)}`,
            { signal: AbortSignal.timeout(45000) });
        const body = await up.json();
        if (!up.ok) throw new Error(body.error || `HTTP ${up.status}`);
        body.tz = tz;
        return body;
    })();

    const fetchHistory = (async () => {
        const s = await nearestStation(lat, lon);
        const features = await stationObservations(s.id);
        return {
            station: { id: s.id, name: s.name, km: Math.round(kmBetween(lat, lon, s.lat, s.lon) * 10) / 10 },
            hours: bucketObservations(features, Date.now()),
        };
    })();

    const fetchAlerts = (async () => {
        const hit = alertsCache.get(alertsKey);
        if (hit && Date.now() - hit.at < ALERTS_TTL_MS) return hit.data;
        const data = await getJson(
            `${LIBRE_HOST}/v2/alerts?lat=${lat.toFixed(1)}&lon=${lon.toFixed(1)}&radius=${radius}`, 10000);
        alertsCache.delete(alertsKey);
        alertsCache.set(alertsKey, { data, at: Date.now() });
        if (alertsCache.size > 50) alertsCache.delete(alertsCache.keys().next().value);
        return data;
    })();

    const fetchNowcast = (async () => {
        const up = await fetch(`${EXTRACTOR_URL}/nowcast?lat=${lat4}&lon=${lon4}`, { signal: AbortSignal.timeout(15000) });
        const body = await up.json();
        if (!up.ok) throw new Error(body.error || `HTTP ${up.status}`);
        const fresh = Date.now() / 1000 - body.time < MRMS_STALE_S;
        return fresh ? body : { stale: true };
    })();

    const fetchAir = (async () => {
        const [air, pollen] = await Promise.all([
            airnowSites().then(s => airAt(s, lat, lon)).catch(() => null),
            pollenAt(lat, lon).catch(() => null),
        ]);
        return { air, pollen };
    })();

    const [fc, hi, al, nc, ar] = await Promise.allSettled([fetchForecast, fetchHistory, fetchAlerts, fetchNowcast, fetchAir]);
    const forecast = fc.status === 'fulfilled' ? fc.value : null;
    if (!forecast && hi.status !== 'fulfilled' && nc.status !== 'fulfilled') {
        return res.status(502).json({ error: 'Place bundle unavailable' });
    }
    const building = !forecast || forecast.building || forecast.daily_building;
    res.set('Cache-Control', building ? 'no-store' : 'public, max-age=60');
    res.json({
        forecast,
        history: hi.status === 'fulfilled' ? hi.value : null,
        alerts: al.status === 'fulfilled' ? al.value : null,
        alertsUnavailable: al.status !== 'fulfilled',
        nowcast: nc.status === 'fulfilled' ? nc.value : null,
        air: ar.status === 'fulfilled' ? ar.value : null,
    });
});

// ============ Push alerts ============
// Rain or snow about to start, lightning nearby, and the odds of an amount, sent to the devices that asked (Web Push).
// A device is known by its push endpoint, which works like a password: whoever holds it can read and
// change that device's alerts. So it comes in request bodies only, and is never logged or listed.
const VAPID_FILE = path.join(DATA_DIR, 'vapid.json');   // what every subscription is tied to: losing it loses them all
const PUSH_FILE = path.join(DATA_DIR, 'push.json');     // the devices: endpoint, keys, alerts and what each was last told
// Who push services can contact about these messages; unset, the address the person subscribed at
const PUSH_CONTACT = process.env.PUSH_CONTACT || '';
const PUSH_CONTACT_OK = /^(https:\/\/|mailto:)[^\s<>"]+$/.test(PUSH_CONTACT);
if (PUSH_CONTACT && !PUSH_CONTACT_OK) console.warn('[PUSH] PUSH_CONTACT ignored: give an https:// or mailto: address');
// The browsers' push services (Chrome, Firefox, Safari, Edge): the only hosts this server posts to
const PUSH_HOSTS = /^(fcm\.googleapis\.com|([a-z0-9-]+\.)+(push\.services\.mozilla\.com|push\.apple\.com|notify\.windows\.com))$/;
const PUSH_DEVICES_MAX = 500, PUSH_PLACES_MAX = 200;    // in all: 200 places cost the extractor under a minute of work every 4
const DEVICE_ALERTS_MAX = 20, DEVICE_PLACES_MAX = 5;
const PUSH_EVERY_MS = 2 * MINUTE;                       // a radar scan every 2
const ODDS_EVERY_MS = 30 * MINUTE;                      // new odds every 6 hours
const QUIET_FROM = 22, QUIET_TO = 7;                    // hours at the place
const pushBuckets = new Map(), pushNewBuckets = new Map(), pushTestBuckets = new Map();
let pushStore = null;   // { keys, devices: id -> device }; null while the files cannot be used, and alerts are off

function writePrivate(file, data) {
    fs.rmSync(`${file}.tmp`, { force: true });   // a leftover one would keep its own mode
    fs.writeFileSync(`${file}.tmp`, JSON.stringify(data), { mode: 0o600 });
    fs.renameSync(`${file}.tmp`, file);
}
const savePush = () => writePrivate(PUSH_FILE, { devices: [...pushStore.devices.values()] });
const readPrivate = file => { try { return JSON.parse(fs.readFileSync(file, 'utf8')); } catch (err) { if (err.code === 'ENOENT') return null; throw err; } };
// Percent-decoded: %61 and a are one endpoint, so they are one device
const pushId = endpoint => crypto.createHash('sha256')
    .update(endpoint.replace(/%([0-9a-f]{2})/gi, (_, hex) => String.fromCharCode(parseInt(hex, 16)))).digest('base64url');

async function loadPush() {
    try {
        // A damaged file turns alerts off rather than being replaced: new keys would orphan every device
        let keys = readPrivate(VAPID_FILE);
        if (!keys) writePrivate(VAPID_FILE, keys = (await import('web-push')).generateVAPIDKeys());
        const devices = readPrivate(PUSH_FILE)?.devices || [];
        pushStore = { keys, devices: new Map(devices.map(d => [pushId(d.endpoint), d])) };
        console.log(`[PUSH] ${devices.length} devices`);
    } catch (err) {
        console.error('[PUSH] Alerts are off:', err.code || err.name, 'reading or writing', DATA_DIR);
    }
}

/**
 * An endpoint this server may post to (https, a known push service, nothing odd), or null. No fragment, and
 * no query but Windows' own token: with those added, one subscription could pass for any number of devices.
 */
function pushEndpoint(v) {
    if (typeof v !== 'string' || v.length > 2048 || !/^https:\/\/[\x21-\x7e]+$/.test(v) || !URL.canParse(v)) return null;
    const u = new URL(v);
    const bare = u.hostname.endsWith('.notify.windows.com') ? v.replace(/\?token=[^?&#]+$/, '') : v;
    return PUSH_HOSTS.test(u.hostname) && !u.port && !u.username && !u.password && !/[?#]/.test(bare) ? u.href : null;
}

/** A browser's PushSubscription, checked and cut to what is needed, or null */
function pushSubscription(s) {
    const endpoint = pushEndpoint(s?.endpoint);
    const { p256dh, auth } = s?.keys || {};
    if (!endpoint || ![p256dh, auth].every(k => typeof k === 'string' && /^[\w-]{22,88}$/.test(k))) return null;
    if (Buffer.from(auth, 'base64url').length !== 16) return null;
    try {   // throws when the key is not a point on the curve: no message could be encrypted to it
        const own = crypto.createECDH('prime256v1');
        own.generateKeys();
        own.computeSecret(p256dh, 'base64url');
    } catch { return null; }
    return { endpoint, keys: { p256dh, auth } };
}

const refuse = (status, message) => Object.assign(new Error(message), { status });
const inForecastArea = (lat, lon) => (lat > 24 && lat < 50 && lon > -126 && lon < -66) || (lat > 18 && lat < 23.5 && lon > -161.5 && lon < -154);

/** One alert as it is stored: known fields only, the place to 2 decimals (about a kilometer) */
function cleanAlert(a) {
    const [lat, lon] = [a?.lat, a?.lon].map(v => (typeof v === 'number' ? round2(v) : NaN));
    if (!inForecastArea(lat, lon)) throw refuse(400, 'Alerts cover the lower 48 and Hawaii');
    const name = [...(typeof a.name === 'string' ? a.name : '').slice(0, 300).replace(/[\p{C}\p{Z}]+/gu, ' ').trim()].slice(0, 60).join('');
    const place = { name: name || `${lat.toFixed(2)}, ${lon.toFixed(2)}`, lat, lon };
    if (a.type === 'soon') {
        const { within = 20 } = a;
        if (!Number.isInteger(within) || within < 5 || within > 60) throw refuse(400, 'within is 5 to 60 (minutes)');
        return { type: 'soon', ...place, within };
    }
    if (a.type === 'lightning') {
        if (lat < 24) throw refuse(400, 'Lightning alerts cover the lower 48');
        return { type: 'lightning', ...place };
    }
    if (a.type !== 'odds') throw refuse(400, 'type is soon, lightning or odds');
    const { kind } = a, amount = typeof a.amount === 'number' ? round2(a.amount) : NaN;
    const chance = Number.isInteger(a.chance ?? 60) ? a.chance ?? 60 : NaN;
    const no = oddsAskError(kind, amount, chance);
    if (no) throw refuse(400, no);
    return { type: 'odds', ...place, kind, amount, chance };
}
/** The units a device's messages are written in */
function cleanUnits({ precip = 'in', clock = '12' }) {
    if (!['in', 'mm'].includes(precip) || !['12', '24'].includes(clock)) throw refuse(400, 'precip is in or mm, clock is 12 or 24');
    return { precip, clock };
}
const placeKey = a => `${a.lat},${a.lon}`;
const alertKey = a => [a.type, placeKey(a), a.kind, a.amount, a.chance].join('|');   // the same alert keeps what it was told

/**
 * Whether to tell of rain starting, and the alert's state after. One alert per wet spell: a spell is
 * over after 30 minutes with none falling or about to, or 2 hours when the rain told of never came.
 * st: {at: last falling or about to, wet: it did fall}
 */
function soonStep(st, n, now) {
    const over = !st.at || now - st.at >= (st.wet ? 30 * MINUTE : 2 * HOUR);
    if (n.raining) return { send: false, st: { at: now, wet: true } };
    if (!n.notify) return { send: false, st };
    return over ? { send: true, st: { at: now, wet: false } } : { send: false, st: { ...st, at: now } };
}

/**
 * The same for the odds of an amount. Told once a storm: again only when the chance had dropped well under the one
 * asked for (10 points) and is back 10 above what was told, or is of another storm, half a day past that one.
 * st: {by: when that one was due (epoch s), chance: what was told, fell: it dropped}, {} when nothing was told
 */
function oddsStep(st, o, chance, now) {
    const tell = { send: true, st: { by: o.by, chance: o.chance } };
    if (!st.by || now > st.by * 1000 + 12 * HOUR) return o.notify ? tell : { send: false, st: {} };
    const fell = st.fell || o.chance < Math.max(chance - 10, chance / 2);
    if (fell && o.notify && (o.chance >= (st.chance ?? 0) + 10 || o.by >= st.by + 12 * HOUR / 1000)) return tell;
    return { send: false, st: fell ? { ...st, fell: true } : st };
}

// One alert per storm: over after 30 minutes with no strike this near. The strikes it hears of are those that reach
// the ground, so it goes out from 15 miles off, to be ahead of more of the lightning within 10 (README.md)
const STRIKE_KM = 24;
function strikeStep(st, lightning, now) {
    const near = lightning?.recent && lightning.km <= STRIKE_KM && now - lightning.time * 1000 < 10 * MINUTE;
    if (!near) return { send: false, st };
    return { send: !st.at || now - st.at >= 30 * MINUTE, st: { at: now } };
}
function strikeText({ km }, precip) {
    const n = Math.round(precip === 'mm' ? km : km / 1.609344), unit = precip === 'mm' ? 'km' : 'mi';
    return n < 1 ? `Lightning within 1 ${unit}` : `Lightning ${n} ${unit} away`;
}

const localMinutes = (now, tz) => {
    const [h, m] = new Date(now).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit', timeZone: tz }).split(':');
    return h * 60 + Number(m);
};
const quietAt = (now, tz) => { const m = localMinutes(now, tz); return m >= QUIET_FROM * 60 || m < QUIET_TO * 60; };

/** Send one message: 'ok', 'gone' (the device is forgotten), or 'failed' (left alone for a while) */
async function sendPush(dev, msg, { ttl, urgency = 'normal' }) {
    const id = pushId(dev.endpoint), now = Date.now();
    const { host } = new URL(dev.endpoint);
    let status, wait = 0;
    try {
        if (!pushEndpoint(dev.endpoint)) throw new Error('Not a push service');   // the file was edited
        const { endpoint, headers, body } = (await import('web-push')).generateRequestDetails(dev, JSON.stringify({ ...msg, at: now }), {
            vapidDetails: { subject: PUSH_CONTACT_OK ? PUSH_CONTACT : dev.site, ...pushStore.keys },
            TTL: Math.round(ttl / 1000), urgency,
            // a newer message replaces an undelivered one. Keyed: the service must not read the place from it
            topic: crypto.createHmac('sha256', dev.keys.auth).update(msg.tag).digest('base64url').slice(0, 32),
        });
        delete headers['Content-Length'];   // fetch sets it
        const res = await fetch(endpoint, { method: 'POST', headers, body, redirect: 'manual', signal: AbortSignal.timeout(10000) });
        res.body?.cancel().catch(() => {});
        status = res.status;
        wait = Number(res.headers.get('retry-after')) * 1000 || 0;
    } catch (err) {
        status = err.cause?.code || err.name;   // not the message, which may quote the endpoint
    }
    if (status >= 200 && status < 300) {
        Object.assign(dev, { fails: 0, failing: 0, retryAt: 0 });
        return 'ok';
    }
    dev.fails += 1;
    dev.failing ||= now;
    const gone = status === 404 || status === 410 || (dev.fails >= 5 && now - dev.failing > 7 * DAY);
    dev.retryAt = now + Math.min(6 * HOUR, Math.max(wait, 2 * MINUTE * 2 ** Math.min(dev.fails - 1, 8)));
    console.log(`[PUSH] ${host} answered ${status} for device ${id.slice(0, 6)}${gone ? ': forgotten' : ''}`);
    if (gone) pushStore.devices.delete(id);
    return gone ? 'gone' : 'failed';
}

// ---- The checking loop: each place once, however many devices ask about it ----
const pushPlaces = new Map();   // place -> { soon, odds: when to look again, tz, tzUntil }
let pushChecking = false;
async function checkPush() {
    if (!pushStore || pushChecking) return;
    pushChecking = true;
    const pass = { down: 0, dirty: false };
    try {
        const places = new Map([...pushStore.devices.values()].flatMap(d => d.alerts).map(a => [placeKey(a), a]));
        for (const key of pushPlaces.keys()) if (!places.has(key)) pushPlaces.delete(key);
        const todo = [...places];
        // Two at a time, and not on to the rest while the extractor is down
        await Promise.all([0, 1].map(async () => {
            while (todo.length && pass.down < 3) await checkPushPlace(...todo.shift(), pass);
        }));
        if (pass.dirty) savePush();
    } catch (err) {
        console.error('[PUSH]', err.code || err.message);
    } finally {
        pushChecking = false;
    }
}

async function checkPushPlace(key, { lat, lon }, pass) {
    const seen = pushPlaces.get(key) || { soon: 0, odds: 0, tzUntil: 0 };
    pushPlaces.set(key, seen);
    if (Date.now() > seen.tzUntil) {
        const { tz, guess } = await findZone(lat, lon);
        Object.assign(seen, { tz, tzUntil: Date.now() + (guess ? 10 * MINUTE : 7 * DAY) });
    }
    const now = Date.now(), night = quietAt(now, seen.tz);
    // In quiet hours an alert is not looked at: what is still true at 7 AM is told then
    const awake = (...types) => [...pushStore.devices.values()].filter(d => d.retryAt <= now && !(d.quiet && night))
        .flatMap(d => d.alerts.filter(a => types.includes(a.type) && placeKey(a) === key).map(a => ({ d, a })));
    const ask = async (type, wanted, fetcher, every) => {
        if (seen[type] > now || !awake(...wanted).length) return null;
        try {
            const got = await fetcher({ lat, lon });
            seen[type] = now + every(got) - 30000;   // passes do not come at exact times
            return got;
        } catch (err) {
            if (!err.status) pass.down++;
            seen[type] = now + (err.status === 400 ? 6 * HOUR : type === 'odds' ? 10 * MINUTE : 0);
            return null;
        }
    };
    const [nc, odds, [, forecast]] = await Promise.all([
        // dry for 2 hours: every other pass, unless it is lightning that is waited for
        ask('soon', ['soon', 'lightning'], fetchNowcast, n => (n.rain || awake('lightning').length ? PUSH_EVERY_MS : 2 * PUSH_EVERY_MS)),
        ask('odds', ['odds'], fetchOdds, () => ODDS_EVERY_MS), sharedModules()]);

    // (every step from here to the save is synchronous: a device saved meanwhile is seen whole or not at all)
    const sends = [];
    const step = (a, { send, st }) => {
        const was = a.st;
        if (st !== was) { a.st = st; pass.dirty = true; }
        return send && (() => { a.st = was; });
    };
    if (nc && nc.rate?.[0] != null) for (const { d, a } of awake('soon')) {
        const n = shapeNotify(nc, now, a.within, forecast.nextHour, d);
        const undo = step(a, soonStep(a.st, n, now));
        // TTL: a phone that was off must not hear of rain that has already come
        if (undo) sends.push({ d, type: 'soon', undo: [undo], msg: pushMessage(a, n.text, `soon|${key}`),
            opts: { urgency: 'high', ttl: Math.min(10 * MINUTE, Math.max(MINUTE, n.start * 1000 - now)) } });
    }
    if (nc?.lightning) for (const { d, a } of awake('lightning')) {
        const undo = step(a, strikeStep(a.st, nc.lightning, now));
        if (undo) sends.push({ d, type: 'soon', undo: [undo], msg: pushMessage(a, strikeText(nc.lightning, d.precip), `lightning|${key}`),
            opts: { urgency: 'high', ttl: 5 * MINUTE } });
    }
    // Odds that end soon come from an old run: the extractor has stopped getting new ones
    if (odds && odds.times.at(-1) * 1000 - now > 30 * HOUR) {
        const told = new Map();   // device and kind -> its message: several amounts at once are one storm, the largest names it
        for (const { d, a } of awake('odds').sort((x, y) => y.a.amount - x.a.amount)) {
            const o = shapeOddsNotify(odds, a.kind, a.amount, a.chance, seen.tz, d);
            const undo = o && step(a, oddsStep(a.st, o, a.chance, now));
            if (!undo) continue;
            const id = `${pushId(d.endpoint)}|${a.kind}`, one = told.get(id);
            if (one) { one.undo.push(undo); continue; }
            const untilQuiet = d.quiet ? Math.max(30, QUIET_FROM * 60 - localMinutes(now, seen.tz)) * MINUTE : Infinity;
            told.set(id, { d, type: 'odds', undo: [undo], msg: pushMessage(a, o.text, `odds|${key}|${a.kind}`), opts: { ttl: Math.min(6 * HOUR, untilQuiet) } });
        }
        sends.push(...told.values());
    }
    if (!sends.length) return;
    // Before sending: a restart in between loses one alert rather than repeating it
    try { savePush(); } catch (err) { sends.forEach(s => s.undo.forEach(u => u())); throw err; }
    await Promise.all(sends.map(async s => {
        if (await sendPush(s.d, s.msg, s.opts) === 'failed') {
            s.undo.forEach(u => u());   // told again after the wait, if it is still true
            seen[s.type] = 0;
        }
    }));
    pass.dirty = true;
}

const pushMessage = (a, body, tag) => ({ title: a.name, body, tag, url: `/?${new URLSearchParams({ at: placeKey(a), name: a.name })}` });

// ---- Routes ----
app.get('/api/push/key', (req, res) => {
    res.set('Cache-Control', 'no-store');
    if (!pushStore) return res.status(503).json({ error: 'Alerts are not available on this server' });
    res.json({ key: pushStore.keys.publicKey });
});

function pushRoute(name, handler) {
    app.post(`/api/push/${name}`, (req, res, next) => { if (!rateLimited(req, res, pushBuckets, 60, 0.4)) next(); },
        express.json({ limit: '16kb', inflate: false }), async (req, res) => {
            res.set('Cache-Control', 'no-store');
            try {
                if (!pushStore) throw refuse(503, 'Alerts are not available on this server');
                res.json(await handler(req.body || {}, req));
            } catch (err) {
                if (!err.status) console.error(`[PUSH] ${name}:`, err.code || err.name);
                res.status(err.status || 500).json({ error: err.status ? err.message : 'Alerts are unavailable right now' });
            }
        });
}
const shapeDevice = d => ({ alerts: (d?.alerts || []).map(({ st, ...a }) => a), quiet: d?.quiet ?? true,
    precip: d?.precip ?? 'in', clock: d?.clock ?? '12' });
const pushSite = req => { const h = String(req.headers.host || '').replace(/:\d+$/, ''); return `https://${/^[a-z0-9.-]{1,253}$/i.test(h) ? h : 'localhost'}`; };
const newDevice = req => {
    if (pushStore.devices.size >= PUSH_DEVICES_MAX) throw refuse(503, 'This server has all the devices it can take');
    if (!takeToken(req.ip, pushNewBuckets, 10, 10 / 3600)) throw refuse(429, 'Too many new devices. Try again later.');
};
const SENT = { ok: { ok: true }, gone: refuse(410, 'The push service no longer knows this device'), failed: refuse(502, 'The push service did not take the message. Try again later.') };

// Save or replace a device's alerts. A new device first gets a message saying so: it shows the person
// that alerts reach them, and a made-up endpoint is refused by its push service and never stored.
pushRoute('save', async (body, req) => {
    const sub = pushSubscription(body.subscription);
    if (!sub) throw refuse(400, 'Not a push subscription this server can use');
    if (!Array.isArray(body.alerts) || body.alerts.length > DEVICE_ALERTS_MAX) throw refuse(400, `Give up to ${DEVICE_ALERTS_MAX} alerts`);
    const id = pushId(sub.endpoint), { devices } = pushStore, units = cleanUnits(body);
    const alerts = [...new Map(body.alerts.map(cleanAlert).map(a => [alertKey(a), a])).values()];
    if (!alerts.length) {   // nothing to tell this device: nothing to keep
        if (devices.delete(id)) savePush();
        return shapeDevice(null);
    }
    const mine = new Set(alerts.map(placeKey));
    if (mine.size > DEVICE_PLACES_MAX) throw refuse(400, `Give up to ${DEVICE_PLACES_MAX} places`);
    const all = new Set([...devices].flatMap(([k, d]) => (k === id ? [] : d.alerts.map(placeKey))).concat(...mine));
    if (all.size > PUSH_PLACES_MAX) throw refuse(503, 'This server watches all the places it can');
    if (!devices.has(id)) {
        newDevice(req);
        const names = [...new Set(alerts.map(a => a.name))].join('; ');
        const dev = { ...sub, site: pushSite(req), alerts: [], fails: 0, failing: 0, retryAt: 0 };
        const sent = await sendPush(dev, { ...pushMessage(alerts[0], `For ${names}`, 'wx-on'), title: 'Weather alerts are on' }, { ttl: 5 * MINUTE });
        if (sent !== 'ok') throw SENT[sent];
        if (!devices.has(id)) devices.set(id, dev);
    }
    const dev = devices.get(id), told = new Map(dev.alerts.map(a => [alertKey(a), a.st]));
    Object.assign(dev, sub, units, { quiet: body.quiet !== false, alerts: alerts.map(a => ({ ...a, st: told.get(alertKey(a)) || {} })) });
    savePush();
    for (const key of mine) Object.assign(pushPlaces.get(key) || {}, { soon: 0, odds: 0 });   // looked at in the next pass
    return shapeDevice(dev);
});

pushRoute('get', body => shapeDevice(pushStore.devices.get(pushId(pushEndpoint(body.endpoint) || ''))));

pushRoute('delete', body => {
    if (pushStore.devices.delete(pushId(pushEndpoint(body.endpoint) || ''))) savePush();
    return { ok: true };
});

// The browser gave the device a new endpoint: its alerts move over, for whoever knows the old one
pushRoute('move', (body, req) => {
    const sub = pushSubscription(body.subscription), from = pushEndpoint(body.from), { devices } = pushStore;
    if (!sub || !from) throw refuse(400, 'Not a push subscription this server can use');
    const old = devices.get(pushId(from)), id = pushId(sub.endpoint);
    if (!old || from === sub.endpoint) return shapeDevice(devices.get(id));
    if (!takeToken(req.ip, pushNewBuckets, 10, 10 / 3600)) throw refuse(429, 'Too many new devices. Try again later.');
    devices.delete(pushId(from));
    if (!devices.has(id)) devices.set(id, { ...old, ...sub, fails: 0, failing: 0, retryAt: 0 });
    savePush();
    return shapeDevice(devices.get(id));
});

pushRoute('test', async body => {
    const id = pushId(pushEndpoint(body.endpoint) || ''), dev = pushStore.devices.get(id);
    if (!dev) throw refuse(404, 'This device has no alerts. Save some first.');
    if (!takeToken(id, pushTestBuckets, 5, 1 / 60)) throw refuse(429, 'Too many tests. Try again in a minute.');
    const sent = await sendPush(dev, { ...pushMessage(dev.alerts[0], 'This is what a weather alert looks like.', 'wx-test'), title: 'Test alert' }, { ttl: 5 * MINUTE });
    savePush();
    if (sent !== 'ok') throw SENT[sent];
    return SENT.ok;
});

// The body parser's errors quote the body, and Express would log them: say only that it was wrong
app.use('/api/push', (err, req, res, next) => res.status(err.status || 400).json({ error: err.status === 413 ? 'Too large' : 'Invalid request' }));

// ============ Startup ============
// Drop idle rate-limit buckets, stale login failures and expired sessions
function sweep() {
    const now = Date.now();
    for (const buckets of [apiBuckets, tileBuckets, ogBuckets, pushBuckets, pushNewBuckets, pushTestBuckets]) {
        for (const [ip, b] of buckets) if (now - b.lastRefill > HOUR) buckets.delete(ip);
    }
    for (const ip of loginFailures.keys()) recentFailures(ip);
    for (const [token, created] of sessions) if (now - created > SESSION_TTL_MS) sessions.delete(token);
}

if (require.main === module) {
    app.listen(PORT, () => console.log(`WX-Plumes backend listening on :${PORT}`));
    setTimeout(warmRadarTiles, 5000);
    setInterval(warmRadarTiles, MINUTE);
    setInterval(sweep, 10 * MINUTE);
    loadPush().then(() => { setTimeout(checkPush, 20000); setInterval(checkPush, PUSH_EVERY_MS); });
}

// ============ Link-preview card (/api/og.png) ============
// A 1200x630 PNG of a place right now, as the overview's hero draws it: the name, the temperature,
// and the spiral (the last 24 hours observed, the next 24 forecast) on the color field. Drawn with
// the page's own pure modules (frontend/js: the spiral's geometry, the colors, the sun) and fonts
// cut from the page's variable font at the hero's settings, rasterized without a browser.
const { Resvg } = require('@resvg/resvg-js');
const { pathToFileURL } = require('url');
const SHARED = fs.existsSync(path.join(__dirname, 'shared')) ? path.join(__dirname, 'shared') : path.join(__dirname, '..', 'frontend', 'js');
let sharedMods = null;
const sharedModules = () => sharedMods ??= Promise.all(['signal.js', 'forecast.js', 'zone.js']
    .map(f => import(pathToFileURL(path.join(SHARED, f)).href)));
const OG_FONTS = ['AnybodyHero', 'AnybodyNum', 'AnybodyText', 'AnybodyBold'].map(f => path.join(__dirname, 'fonts', `${f}.ttf`));
const NYC = { lat: 40.7128, lon: -74.006, name: 'New York, NY' };
const OG_TTL_MS = 10 * MINUTE;
const ogCache = new Map();   // "lat,lon" (2 decimals) -> { at, png | promise }
const ogBuckets = new Map();

// oklch() -> #rrggbb (resvg reads sRGB colors only)
function oklchHex(css) {
    const m = /oklch\(\s*([\d.]+)\s+([\d.]+)\s+([\d.]+)/.exec(css);
    if (!m) return css;
    const [L, C, H] = m.slice(1).map(Number), h = H * Math.PI / 180;
    const a = C * Math.cos(h), b = C * Math.sin(h);
    const l = (L + 0.3963377774 * a + 0.2158037573 * b) ** 3, mm = (L - 0.1055613458 * a - 0.0638541728 * b) ** 3,
        s = (L - 0.0894841775 * a - 1.2914855480 * b) ** 3;
    const lin = [4.0767416621 * l - 3.3077115913 * mm + 0.2309699292 * s, -1.2684380046 * l + 2.6097574011 * mm - 0.3413193965 * s,
        -0.0041960863 * l - 0.7034186147 * mm + 1.7076147010 * s];
    return '#' + lin.map(v => {
        const c = Math.min(1, Math.max(0, v)), g = c <= 0.0031308 ? 12.92 * c : 1.055 * c ** (1 / 2.4) - 0.055;
        return Math.round(g * 255).toString(16).padStart(2, '0');
    }).join('');
}
const esc = t => String(t).replace(/[\x00-\x08\x0B\x0C\x0E-\x1F]/g, '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' })[c]);

// The overview's light theme (overview.css), as sRGB
const OG = { paper: '#f3f0e8', ink: '#141312', missing: '#dcd7cb', rain: oklchHex('oklch(0.58 0.14 248)'), wind: oklchHex('oklch(0.56 0.09 175)'),
    sky: oklchHex('oklch(0.93 0.035 232)'), night: oklchHex('oklch(0.5 0.09 262)'),
    cloud: oklchHex('oklch(0.965 0.016 234)'), cloudNight: oklchHex('oklch(0.57 0.07 262)') };

// The card's SVG for a place's forecast body (the extractor's /forecast) and observed hours
async function ogSvg(place, body, hist, tz, now) {
    const [sg, fc, Z] = await sharedModules();
    const rows = body.hourly ? fc.hourlyRows(body.hourly) : [];
    const upcoming = rows.filter(r => r.t + HOUR > now);
    const temp = body.now?.tmp ?? upcoming[0]?.tmp ?? null;
    const nights = [];
    for (let d = -1; d <= 1; d++) {
        const day = Z.noon(now, tz) + d * DAY;
        const set = fc.sunTimes(day, place.lat, place.lon, tz).set, rise = fc.sunTimes(day + DAY, place.lat, place.lon, tz).rise;
        if (set && rise) nights.push([set, rise]);
    }
    const past = (hist || []).map(h => ({ t: h.t, tmp: h.tmp, precip: h.precip, cloud: h.cloud, wind: h.wind, dir: h.dir }));
    const future = upcoming.slice(0, 26);
    const sp = sg.spiral({ past, future, now, nowTemp: temp, nights });
    const col = f => oklchHex(sg.rampColor(f));
    // the field: stops every two hours over the next day, each the three-hour mean's color
    const next = upcoming.slice(0, 25), stops = [];
    for (let i = 0; i < next.length; i += 2) {
        const win = next.slice(Math.max(0, i - 1), i + 2).map(r => r.tmp).filter(Number.isFinite);
        if (win.length) stops.push(`<stop offset="${(i / Math.max(1, next.length - 1)).toFixed(3)}" stop-color="${oklchHex(sg.fieldColor(win.reduce((a, b) => a + b, 0) / win.length, false))}"/>`);
    }
    const field = stops.length ? stops.join('') : `<stop offset="0" stop-color="${oklchHex(sg.fieldColor(temp ?? 65, false))}"/>`;
    // the spiral, in its own 600 x 612 box (viewBox -40 -40), scaled into the card's right side
    const g = [];
    g.push(`<circle cx="${sg.SPIRAL.C}" cy="${sg.SPIRAL.C}" r="272" fill="${OG.paper}"/>`);
    for (const k of sp.skies) g.push(`<path d="${k.d}" fill="${OG.sky}"/>`);
    for (const n of sp.nights) g.push(`<path d="${n.d}" fill="${OG.night}"/>`);
    for (const h of sp.hours) if (h.bar) g.push(`<path d="${h.bar}" fill="${h.night ? OG.cloudNight : OG.cloud}"/>`);
    g.push(`<mask id="band"><path d="${sp.track}" fill="none" stroke="#fff" stroke-width="44" stroke-linecap="round"/><circle cx="${sp.notch.x}" cy="${sp.notch.y}" r="${sp.notch.r}" fill="#000"/></mask><g mask="url(#band)">`);
    for (const seg of sp.segs) {
        const c = seg.tmp == null ? OG.missing : col(seg.tmp);
        g.push(`<path d="${seg.d}" fill="${c}" stroke="${c}" stroke-width="0.6"/>`);
    }
    const end = sp.caps[1];
    g.push(`<circle cx="${end.x}" cy="${end.y}" r="${end.r}" fill="${end.tmp == null ? OG.missing : col(end.tmp)}"/>`);
    for (const r of sp.rain) g.push(`<path d="${r.d}" fill="${OG.rain}"/>`);
    g.push('</g>');
    for (const h of sp.hours) if (h.arrow) g.push(`<line x1="${h.arrow.x}" y1="${h.arrow.y}" x2="${h.arrow.x2.toFixed(1)}" y2="${h.arrow.y2.toFixed(1)}" stroke="${OG.wind}" stroke-width="2" stroke-linecap="round"/><path d="${h.arrow.head}" fill="${OG.wind}"/>`);
    g.push(`<circle cx="${sp.now.x}" cy="${sp.now.y}" r="7" fill="${OG.paper}" stroke="${OG.ink}" stroke-width="3"/>`);
    g.push(`<text x="${sp.now.x}" y="${(sp.now.y - 17).toFixed(1)}" font-family="AnybodyBold" font-size="12" letter-spacing="1.5" text-anchor="middle" fill="${OG.ink}">NOW</text>`);
    // the center: the day behind against the day ahead
    const C = sg.SPIRAL.C, tb = sp.table, deg = v => (v == null ? '—' : `${Math.round(v)}°`);
    const inches = v => (v < 0.005 ? 'Dry' : v < 0.1 ? `${v.toFixed(2).replace(/^0/, '')}"` : `${v.toFixed(1)}"`);
    const cell = (x, y, font, size, text) => g.push(`<text x="${x}" y="${y}" font-family="${font}" font-size="${size}" text-anchor="middle" fill="${OG.ink}">${esc(text)}</text>`);
    cell(C - 46, C - 56, 'AnybodyBold', 12, 'Last 24 h');
    cell(C + 46, C - 56, 'AnybodyBold', 12, 'Next 24 h');
    [['rain', tb.pastRain == null ? '—' : inches(tb.pastRain), future.length ? inches(tb.nextRain) : '—'], ['low', deg(tb.pastLow), deg(tb.nextLow)], ['high', deg(tb.pastHigh), deg(tb.nextHigh)]]
        .forEach(([k, a, b], i) => {
            const y = C - 18 + i * 44;
            cell(C - 46, y, 'AnybodyNum', 28, a);
            cell(C + 46, y, 'AnybodyNum', 28, b);
            cell(C, y + 15, 'AnybodyBold', 12, k);
        });
    const k = 560 / 600;
    return `<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="630" viewBox="0 0 1200 630">
<defs><linearGradient id="field" x1="0" x2="1" y1="0" y2="0">${field}</linearGradient></defs>
<rect width="1200" height="630" fill="url(#field)"/>
<text x="64" y="96" font-family="AnybodyText" font-size="30" fill="${OG.ink}">${esc(place.name)}</text>
<text x="52" y="468" font-family="AnybodyHero" font-size="360" fill="${OG.ink}">${temp == null ? '--' : `${Math.round(temp)}°`}</text>
<g transform="translate(${(610 + 40 * k).toFixed(1)} ${(22 + 40 * k).toFixed(1)}) scale(${k.toFixed(4)})">${g.join('')}</g>
</svg>`;
}

// The place for a card request: ?at=lat,lon (named by reverse geocoding when drawn), ?station= (a
// REFS plume station), else New York. null when the query is malformed. No lookups here: a request
// that the cache or the rate limit answers must not queue a reverse geocode.
function ogPlace(q) {
    if (typeof q.at === 'string') {
        const at = parseLatLon(q.at);
        return at && { ...at, name: null };
    }
    if (typeof q.station === 'string') {
        const id = q.station.toUpperCase();
        if (!/^[A-Z]{3,4}$/.test(id)) return null;
        let st = null;
        try { st = JSON.parse(fs.readFileSync(path.join(DATA_DIR, 'refs-stations.json'), 'utf8')).stations; } catch { /* list not built yet */ }
        const hit = airportOf(st, id);
        return hit ? { lat: hit.lat, lon: hit.lon, name: id } : { ...NYC };
    }
    return { ...NYC };
}

async function ogPng(place) {
    const now = Date.now();
    if (place.name == null) {
        try {
            const r = await nominatim(`reverse?format=jsonv2&zoom=14&addressdetails=1&lat=${place.lat.toFixed(3)}&lon=${place.lon.toFixed(3)}`);
            place = { ...place, name: r.address ? placeName(r.address) : '' };
        } catch { /* unnamed */ }
        place.name ||= `${place.lat.toFixed(2)}, ${place.lon.toFixed(2)}`;
    }
    const tz = await placeZone(place.lat, place.lon);
    const [body, hist] = await Promise.all([
        fetch(`${EXTRACTOR_URL}/forecast?lat=${place.lat.toFixed(4)}&lon=${place.lon.toFixed(4)}&tz=${encodeURIComponent(tz)}`,
            { signal: AbortSignal.timeout(60000) }).then(r => (r.ok ? r.json() : {})).catch(() => ({})),
        nearestStation(place.lat, place.lon).then(s => stationObservations(s.id)).then(f => bucketObservations(f, now)).catch(() => []),
    ]);
    const svg = await ogSvg(place, body, hist, tz, now);
    const png = new Resvg(svg, { font: { fontFiles: OG_FONTS, loadSystemFonts: false, defaultFontFamily: 'AnybodyText' } }).render().asPng();
    return { png, building: !body.hourly || !!body.building };   // a new region's forecast is still being cut
}

app.get('/api/og.png', async (req, res) => {
    try {
        const place = ogPlace(req.query);
        if (!place) return res.status(400).json({ error: 'Invalid place' });
        const key = `${place.lat.toFixed(2)},${place.lon.toFixed(2)}`;
        let hit = ogCache.get(key);
        if (!hit || Date.now() - hit.at > (hit.building ? MINUTE : OG_TTL_MS)) {
            // a new card costs a geocode, a forecast and the station's observations: crawlers retry, so
            // rate-limit the misses (an old card, when there is one, rather than nothing)
            if (!takeToken(req.ip, ogBuckets, 20, 0.2)) {
                if (!hit) return res.status(429).end();
            } else {
                hit = { at: Date.now(), png: ogPng(place) };
                ogCache.delete(key);   // most recently drawn last: the eviction below takes the oldest
                ogCache.set(key, hit);
                if (ogCache.size > 200) ogCache.delete(ogCache.keys().next().value);
                const mine = hit;
                mine.png.then(r => { mine.building = r.building; }, () => { if (ogCache.get(key) === mine) ogCache.delete(key); });
            }
        }
        const { png, building } = await hit.png;
        res.set('Content-Type', 'image/png');
        res.set('Cache-Control', `public, max-age=${building ? 60 : 600}`);
        res.send(png);
    } catch (err) {
        console.error('[OG]', err.message);
        res.status(502).end();
    }
});

// ============ Diagnostic Logs (opt-in debug builds only) ============
const DIAG_TOKEN_FILE = path.join(DATA_DIR, '.diag-token');
const DIAG_LOG_FILE = path.join(DATA_DIR, 'diag-logs.jsonl');
const diagBuckets = new Map();

function readDiagToken() {
    if (process.env.DIAG_LOG_TOKEN) return process.env.DIAG_LOG_TOKEN.trim();
    try { return fs.readFileSync(DIAG_TOKEN_FILE, 'utf8').trim(); } catch { return ''; }
}

app.post('/api/diag-log', express.json({ limit: '512kb' }), (req, res) => {
    const expected = readDiagToken();
    if (!expected) return res.status(404).end();
    const got = req.get('X-Diag-Token') || '';
    const a = Buffer.from(got);
    const b = Buffer.from(expected);
    if (a.length !== b.length || !crypto.timingSafeEqual(a, b)) return res.status(404).end();
    if (rateLimited(req, res, diagBuckets, 40, 0.5)) return;
    try {
        const entry = {
            receivedAt: new Date().toISOString(),
            id: crypto.randomBytes(6).toString('hex'),
            ...(req.body && typeof req.body === 'object' ? req.body : { raw: String(req.body) }),
        };
        try {
            const st = fs.statSync(DIAG_LOG_FILE);
            if (st.size > 10 * 1024 * 1024) {
                fs.renameSync(DIAG_LOG_FILE, DIAG_LOG_FILE + '.prev');
            }
        } catch { /* file does not exist yet */ }
        fs.appendFileSync(DIAG_LOG_FILE, JSON.stringify(entry) + '\n', 'utf8');
        res.json({ ok: true, id: entry.id });
    } catch (err) {
        console.error('[DIAG]', err.message);
        res.status(500).json({ error: 'write failed' });
    }
});

module.exports = { app, loadPush, checkPush, sweep, pushEndpoint, pushSubscription, cleanAlert, soonStep, strikeStep, strikeText, oddsStep, quietAt, airportOf, parseLatLon, shapeNotify, oklchHex, ogSvg, shapeRadarFrames, mrmsCropQuery, shapePlume, shapePtype, shapeOddsNotify, chanceOf, pickSettings, takeToken, bucketObservations, mergeMetars, zoneByLongitude, validZone, photonResult, searchKey, parseAirnow, airAt, shapePollen };
