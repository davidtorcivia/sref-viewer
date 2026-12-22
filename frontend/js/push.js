/**
 * This device's weather alerts, sent by the backend as push notifications. No UI: the settings
 * screen is built on it. Every call that can fail throws an Error whose message can be shown and
 * whose `code` says why: 'unsupported' | 'insecure' | 'install' | 'denied' | 'gone' | 'server' | 'offline'.
 *
 * An alert is { type: 'soon', lat, lon, name, within: 5-60 min }
 * or { type: 'lightning', lat, lon, name } (within 15 miles)
 * or { type: 'odds', lat, lon, name, kind: 'rain' | 'snow', amount: inches, chance: 5-95 percent }.
 * With them go { quiet, precip: 'in' | 'mm', clock: '12' | '24' }: when to stay silent, and the units of the messages.
 */

const CACHE = 'wx-push';   // shared with sw.js: the endpoint the server has this device's alerts under
const KEPT = '/endpoint';

const fail = (code, message) => Object.assign(new Error(message), { code });

const isIos = () => /iP(hone|ad|od)/.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
const isInstalled = () => navigator.standalone === true || matchMedia('(display-mode: standalone)').matches;

const WHY = {
    insecure: 'Alerts need the site to be opened over HTTPS.',
    install: 'On iPhone and iPad, add this app to the Home Screen first, then open it from there.',
    unsupported: 'This browser cannot receive alerts.',
};

/** Whether this device can get alerts: { ok, reason: null | 'insecure' | 'install' | 'unsupported', message } */
export function pushSupport() {
    const has = 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;
    const reason = !window.isSecureContext ? 'insecure' : has ? null : isIos() && !isInstalled() ? 'install' : 'unsupported';
    return { ok: !reason, reason, message: reason ? WHY[reason] : '' };
}

/** 'granted', 'denied', 'default' (not asked yet), or 'unsupported' */
export const pushPermission = () => (pushSupport().ok ? Notification.permission : 'unsupported');

async function api(name, body) {
    let res;
    try {
        res = await fetch(`/api/push/${name}`, body && {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
        });
    } catch {
        throw fail('offline', 'Could not reach the server. Try again when you are online.');
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw fail(res.status === 410 ? 'gone' : 'server', data.error || 'Alerts are unavailable right now.');
    return data;
}

const kept = {
    async get() { return (await (await caches.open(CACHE)).match(KEPT))?.text(); },
    async set(endpoint) { await (await caches.open(CACHE)).put(KEPT, new Response(endpoint)); },
    async clear() { await (await caches.open(CACHE)).delete(KEPT); },
};

// `ready` never settles when the worker failed to register
async function manager() {
    const support = pushSupport();
    if (!support.ok) throw fail(support.reason, support.message);
    const reg = await Promise.race([navigator.serviceWorker.ready, new Promise(r => setTimeout(r, 10000))]);
    if (!reg) throw fail('unsupported', 'The app is not fully loaded. Reload the page and try again.');
    return reg.pushManager;
}

async function drop(sub) {
    await sub?.unsubscribe();
    await kept.clear();
}

// Places and names as the server keeps them: to about a kilometer, and tidied (server.js cleanAlert())
export const near2 = v => Math.round(v * 100) / 100;
export const isAt = p => a => a.lat === near2(p.lat) && a.lon === near2(p.lon);
const nameOf = p => [...String(p.name ?? '').slice(0, 300).replace(/[\p{C}\p{Z}]+/gu, ' ').trim()].slice(0, 60).join('')
    || `${near2(p.lat).toFixed(2)}, ${near2(p.lon).toFixed(2)}`;

/**
 * What the server has, made to fit the saved places and the units picked: alerts of a removed place go,
 * those of a renamed one take its name. `saved` itself when there is nothing to change.
 */
export function fitAlerts(saved, places, { precip, clock }) {
    const alerts = saved.alerts.flatMap(a => {
        const names = places.filter(p => isAt(p)(a)).map(nameOf);
        return !names.length ? [] : names.includes(a.name) ? [a] : [{ ...a, name: names[0] }];
    });
    const same = alerts.length === saved.alerts.length && alerts.every((a, i) => a === saved.alerts[i])
        && (!alerts.length || (saved.precip === precip && saved.clock === clock));
    return same ? saved : { ...saved, alerts, precip, clock };
}

const base64url = buffer => btoa(String.fromCharCode(...new Uint8Array(buffer))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');

/**
 * This device's subscription, or null. When the browser has given it a new endpoint the alerts move
 * over first, so it is worth calling refreshAlerts() at page load: it costs no request otherwise.
 */
async function current() {
    const sub = await (await manager()).getSubscription();
    const from = await kept.get();
    if (sub && from && from !== sub.endpoint) {
        await api('move', { from, subscription: sub });
        await kept.set(sub.endpoint);
    }
    return sub;
}

export async function refreshAlerts() {
    try { if (pushPermission() === 'granted') await current(); } catch { /* next time */ }
}

/** This device's alerts: { alerts: [...], quiet: true, precip, clock }. Empty when there are none, or no permission. */
export async function getAlerts() {
    const sub = pushPermission() === 'granted' && await current();
    return sub ? api('get', { endpoint: sub.endpoint }) : { alerts: [], quiet: true };
}

/**
 * Save the whole list (it replaces the one before) and return it as stored. Call it straight from a
 * click: the first time, the browser asks for permission, and a "Weather alerts are on" message arrives.
 * quiet: hold alerts from 10 PM to 7 AM at the place.
 */
export async function saveAlerts({ alerts, quiet = true, precip, clock }) {
    const support = pushSupport();
    if (!support.ok) throw fail(support.reason, support.message);
    if (!alerts.length) { await removeAlerts(); return { alerts: [], quiet }; }
    // (asked only when needed: a save that follows a removed place may come long after the click)
    if (Notification.permission !== 'granted' && await Notification.requestPermission() !== 'granted') {
        throw fail('denied', 'Notifications are blocked for this site. Allow them in the browser\'s settings.');
    }
    const [pm, { key }] = await Promise.all([manager(), api('key')]);
    let sub = await current();
    // The server has new keys (its data was reset): the old subscription cannot be sent to any more
    const old = sub?.options?.applicationServerKey;
    if (old && base64url(old) !== key) { await drop(sub); sub = null; }
    for (let again = !!sub; ; again = false) {
        try {
            sub ||= await pm.subscribe({ userVisibleOnly: true, applicationServerKey: key });
        } catch {
            throw fail('server', 'The browser could not turn alerts on. Try again later.');
        }
        try {
            const saved = await api('save', { subscription: sub, alerts, quiet, precip, clock });
            await kept.set(sub.endpoint);
            return saved;
        } catch (err) {
            if (err.code !== 'gone') throw err;
            await drop(sub);   // a subscription that had died: once more with a new one
            sub = null;
            if (!again) throw err;
        }
    }
}

/** Turn alerts off here: the server forgets this device, and the browser drops the subscription. */
export async function removeAlerts() {
    const sub = await (await manager()).getSubscription();
    const endpoints = new Set([sub?.endpoint, await kept.get()].filter(Boolean));
    for (const endpoint of endpoints) await api('delete', { endpoint });
    await drop(sub);
}

/** Send this device a test notification. It needs saved alerts. */
export async function sendTest() {
    const sub = pushPermission() === 'granted' && await current();
    if (!sub) throw fail('server', 'This device has no alerts. Save some first.');
    try { await api('test', { endpoint: sub.endpoint }); } catch (err) { if (err.code === 'gone') await drop(sub); throw err; }
}
