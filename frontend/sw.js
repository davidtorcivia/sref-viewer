/**
 * Service worker: offline support for the app shell and forecast data
 */

const STATIC_CACHE = 'sref-static-__V__';
const API_CACHE = 'sref-api-v1';
const PUSH_CACHE = 'wx-push';               // push.js: the endpoint the server has this device's alerts under
const API_MAX_ENTRIES = 80;               // Bound Cache Storage growth
const API_MAX_AGE_MS = 24 * 60 * 60 * 1000; // Don't serve API data older than 24h offline

// Assets to precache on install
const PRECACHE_URLS = [
    '/',
    '/index.html',
    '/plumes',
    '/radar',
    '/radar.html',
    '/overview.html',
    '/css/shared.css?v=__V__',
    '/css/styles.css?v=__V__',
    '/css/radar.css?v=__V__',
    '/css/overview.css?v=__V__',
    '/icons/favicon.svg',
    '/js/app.js?v=__V__',
    '/js/api.js?v=__V__',
    '/js/charts.js?v=__V__',
    '/js/config.js?v=__V__',
    '/js/radar.js?v=__V__',
    '/js/radar-gl.js?v=__V__',
    '/js/overview.js?v=__V__',
    '/js/forecast.js?v=__V__',
    '/js/signal.js?v=__V__',
    '/js/zone.js?v=__V__',
    '/fonts/anybody-latin.woff2',
    '/js/units.js?v=__V__',
    '/js/site.js?v=__V__',
    '/js/push.js?v=__V__',
    '/js/nav.js?v=__V__',
    '/vendor/chart.umd.min.js',
    '/vendor/chartjs-adapter-date-fns.bundle.min.js',
    '/vendor/chartjs-plugin-annotation.min.js',
    '/vendor/maplibre-gl.js',
    '/vendor/maplibre-gl.css'
];

// Install event - precache static assets
self.addEventListener('install', (event) => {
    event.waitUntil(
        caches.open(STATIC_CACHE)
            .then((cache) => cache.addAll(PRECACHE_URLS))
            .then(() => self.skipWaiting())
    );
});

// Activate event - clean old caches
self.addEventListener('activate', (event) => {
    event.waitUntil(
        caches.keys().then((cacheNames) => {
            return Promise.all(
                cacheNames
                    .filter((name) => ![STATIC_CACHE, API_CACHE, PUSH_CACHE].includes(name))
                    .map((name) => caches.delete(name))
            );
        }).then(() => self.clients.claim())
    );
});

self.addEventListener('fetch', (event) => {
    const url = new URL(event.request.url);

    if (event.request.method !== 'GET') return;

    // External hosts: let the browser handle them
    if (url.origin !== location.origin) return;

    // Forecast data: network-first with a bounded offline fallback.
    // Other API calls (status polls, radar, admin) go straight to the network.
    if (url.pathname.startsWith('/api/')) {
        if (/^\/api\/(refs|place)\//.test(url.pathname) && !url.pathname.startsWith('/api/refs/status/')) {
            event.respondWith(networkFirstApi(event.request));
        }
        return;
    }

    // Vendored libraries are pinned versions - cache-first is safe and fast
    if (url.pathname.startsWith('/vendor/')) {
        event.respondWith(staleWhileRevalidate(event.request));
        return;
    }

    // Everything else (pages, app css/js, icons): network-first. App HTML,
    // CSS, and JS must always be the same version - serving stale CSS with
    // fresh HTML breaks styling after a deploy. nginx serves these with
    // etags, so revalidation is a cheap 304 and offline still works.
    event.respondWith(networkFirstPage(event.request));
});

/**
 * Network-first for API data. Successful responses are cached with a
 * timestamp header; the cache is trimmed to API_MAX_ENTRIES and entries
 * older than API_MAX_AGE_MS are not served.
 */
async function networkFirstApi(request) {
    const cache = await caches.open(API_CACHE);

    try {
        const networkResponse = await fetch(request);
        if (networkResponse.status === 200) {   // a 202 is a run still being built
            const headers = new Headers(networkResponse.headers);
            headers.set('sw-cached-at', String(Date.now()));
            const body = await networkResponse.clone().blob();
            cache.put(request, new Response(body, {
                status: networkResponse.status,
                statusText: networkResponse.statusText,
                headers
            }));
            trimApiCache(cache);
        }
        return networkResponse;
    } catch (error) {
        const cachedResponse = await cache.match(request);
        if (cachedResponse) {
            const cachedAt = Number(cachedResponse.headers.get('sw-cached-at') || 0);
            if (Date.now() - cachedAt < API_MAX_AGE_MS) {
                return cachedResponse;
            }
        }
        return new Response(
            JSON.stringify({ error: 'Offline', offline: true }),
            { status: 503, headers: { 'Content-Type': 'application/json' } }
        );
    }
}

async function trimApiCache(cache) {
    const keys = await cache.keys();
    if (keys.length <= API_MAX_ENTRIES) return;
    // Keys are in insertion order - drop the oldest
    const excess = keys.length - API_MAX_ENTRIES;
    for (let i = 0; i < excess; i++) {
        await cache.delete(keys[i]);
    }
}

/**
 * Network-first for pages and app assets, falling back to cache offline.
 * Only navigations fall back to the app shell.
 */
async function networkFirstPage(request) {
    const cache = await caches.open(STATIC_CACHE);
    try {
        const networkResponse = await fetch(request);
        if (networkResponse.ok) {
            cache.put(request, networkResponse.clone());
        }
        return networkResponse;
    } catch (error) {
        let cachedResponse = await cache.match(request);
        if (!cachedResponse && request.mode === 'navigate') {
            // the page's own shell: plumes and radar have theirs, everything else is the overview
            const path = new URL(request.url).pathname;
            cachedResponse = await cache.match(path.startsWith('/plumes') ? '/index.html' : path.startsWith('/radar') ? '/radar.html' : '/overview.html');
        }
        if (cachedResponse) return cachedResponse;
        return new Response('Offline', { status: 503 });
    }
}

/**
 * Stale-while-revalidate for static assets: serve cached immediately,
 * refresh in the background (nginx serves these with no-cache/etag so
 * the refresh picks up deploys).
 */
async function staleWhileRevalidate(request) {
    const cache = await caches.open(STATIC_CACHE);
    const cachedResponse = await cache.match(request);

    const networkFetch = fetch(request).then((networkResponse) => {
        if (networkResponse.ok) {
            cache.put(request, networkResponse.clone());
        }
        return networkResponse;
    }).catch(() => null);

    if (cachedResponse) return cachedResponse;

    const networkResponse = await networkFetch;
    if (networkResponse) return networkResponse;
    return new Response('Offline', { status: 503 });
}

// ============ Weather alerts (set up by push.js, sent by the backend) ============

// Always shows something: browsers take the permission away from sites that receive pushes silently
self.addEventListener('push', (event) => {
    let m = {};
    try { m = event.data.json() || {}; } catch { /* unreadable: the plain words below */ }
    event.waitUntil(self.registration.showNotification(m.title || 'Weather alert', {
        body: m.body || 'Open the forecast for details.',
        icon: '/icons/icon-192.png',
        // a newer message about the same thing takes the old one's place, and still makes a sound
        ...(m.tag ? { tag: m.tag, renotify: true } : {}),
        timestamp: m.at || Date.now(),
        data: { url: m.url || '/' }
    }));
});

self.addEventListener('notificationclick', (event) => {
    event.notification.close();
    const url = new URL(event.notification.data?.url || '/', location.origin);
    if (url.origin !== location.origin) return;
    event.waitUntil((async () => {
        // An open overview goes to the place; a plume or radar tab is left as it was
        const open = (await self.clients.matchAll({ type: 'window', includeUncontrolled: true }))
            .find((c) => c.frameType !== 'nested' && new URL(c.url).pathname === '/');
        try {
            if (open) return await (await open.focus()).navigate(url.href);
        } catch { /* not controlled by this worker: a new window */ }
        return self.clients.openWindow(url.href);
    })());
});

// The browser replaced this device's endpoint (some never say so: push.js checks too): move the alerts
self.addEventListener('pushsubscriptionchange', (event) => {
    event.waitUntil((async () => {
        const cache = await caches.open(PUSH_CACHE);
        const from = await (await cache.match('/endpoint'))?.text() || event.oldSubscription?.endpoint;
        if (!from) return;
        const subscription = event.newSubscription || await self.registration.pushManager.subscribe({
            userVisibleOnly: true,
            applicationServerKey: (await (await fetch('/api/push/key')).json()).key
        });
        const res = await fetch('/api/push/move', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ from, subscription })
        });
        if (res.ok) await cache.put('/endpoint', new Response(subscription.endpoint));
    })());
});
