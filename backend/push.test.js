// Run: node push.test.js
// Alerts end to end: a made-up extractor and a made-up push service, whose messages are decrypted as a
// browser would. Only fetch and the clock are replaced, so the server's own checks all run as they ship.
const assert = require('assert');
const crypto = require('crypto');
const fs = require('fs');
const http = require('http');
const os = require('os');
const path = require('path');

const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'push-test-'));
process.env.DATA_DIR = dir;
process.on('exit', () => fs.rmSync(dir, { recursive: true, force: true }));
const logs = [];
for (const k of ['log', 'warn', 'error']) { const say = console[k]; console[k] = (...a) => { logs.push(a.join(' ')); if (process.env.VERBOSE) say(...a); }; }
const say = t => process.stdout.write(`${t}\n`);

const MINUTE = 60000, HOUR = 60 * MINUTE;
let clock = Date.parse('2026-10-06T19:00:00Z');   // 3 PM in New York
Date.now = () => clock;

// ---- The extractor: what each place gets, and what was asked ----
const world = { nowcast: () => null, odds: () => null, asked: [] };
const dry = () => ({ time: clock / 1000 - 60, rate: Array(121).fill(0), dbz: Array(121).fill(-32), rain: null });
const rainIn = min => ({ ...dry(), rain: { start: clock / 1000 + min * 60, end: clock / 1000 + (min + 20) * 60, peak: 'heavy', rate: 9 } });
const raining = () => ({ ...dry(), rain: { start: null, end: null, peak: 'moderate', rate: 3 } });
const oddsOf = (half, one = half / 2) => ({ from: clock / 1000, times: [6, 24, 48].map(h => clock / 1000 + h * 3600),
    rain: { chance: { 0.1: [0, half, half], 0.5: [0, half / 2, half], 1: [0, 0, one] } } });
const extractor = http.createServer((req, res) => {
    world.asked.push(req.url);
    const what = new URL(req.url, 'http://x').pathname.slice(1);
    const body = world[what](new URL(req.url, 'http://x').searchParams);
    res.writeHead(body ? 200 : 503, { 'Content-Type': 'application/json' }).end(JSON.stringify(body || { error: 'not ready' }));
});

// ---- The push service: devices by path, each with the status it answers ----
const inbox = [], answers = new Map();
const service = http.createServer((req, res) => {
    const chunks = [];
    req.on('data', c => chunks.push(c)).on('end', () => {
        const status = answers.get(req.url) ?? 201;
        if (status === 201) inbox.push({ url: req.url, headers: req.headers, body: Buffer.concat(chunks) });
        res.writeHead(status, status === 302 ? { Location: `http://127.0.0.1:${extractor.address().port}/stolen` } : {}).end();
    });
});

let guessZone = false;
const realFetch = fetch;
globalThis.fetch = (url, opts) => {
    const u = new URL(url);
    if (u.hostname === 'api.weather.gov') return guessZone ? Promise.reject(new Error('down')) : Promise.resolve(Response.json({ properties: { timeZone: 'America/New_York' } }));
    if (u.hostname !== '127.0.0.1') return realFetch(`http://127.0.0.1:${service.address().port}/${u.hostname}${u.pathname}`, opts);
    return realFetch(url, opts);
};

// ---- A browser's side: its keys, and reading a message (RFC 8291 and 8188) ----
function browser(name, host = 'fcm.googleapis.com') {
    const ecdh = crypto.createECDH('prime256v1'), pub = ecdh.generateKeys(), auth = crypto.randomBytes(16);
    const endpoint = `https://${host}/fcm/send/${name}-SECRET`, at = `/${host}/fcm/send/${name}-SECRET`;
    const hkdf = (salt, ikm, info, n) => Buffer.from(crypto.hkdfSync('sha256', ikm, salt, info, n));
    const read = ({ body }) => {
        const salt = body.subarray(0, 16), n = body[20], from = body.subarray(21, 21 + n), text = body.subarray(21 + n);
        const ikm = hkdf(auth, ecdh.computeSecret(from), Buffer.concat([Buffer.from('WebPush: info\0'), pub, from]), 32);
        const d = crypto.createDecipheriv('aes-128-gcm', hkdf(salt, ikm, 'Content-Encoding: aes128gcm\0', 16), hkdf(salt, ikm, 'Content-Encoding: nonce\0', 12));
        d.setAuthTag(text.subarray(-16));
        const plain = Buffer.concat([d.update(text.subarray(0, -16)), d.final()]);
        return JSON.parse(plain.subarray(0, plain.lastIndexOf(2)));
    };
    return { endpoint, at, sub: { endpoint, expirationTime: null, keys: { p256dh: pub.toString('base64url'), auth: auth.toString('base64url') } },
        got: () => inbox.splice(0, inbox.length).filter(m => m.url === at).map(m => ({ ...read(m), headers: m.headers })) };
}

let server, api;
async function start() {   // also a restart: nothing but the files is kept
    server?.close();
    delete require.cache[require.resolve('./server')];
    api = require('./server');
    await api.loadPush();
    server = api.app.listen(0, '127.0.0.1');
    await new Promise(r => server.on('listening', r));
}
let ip = 0;   // a new visitor each time, unless the limits are what is tested
const call = async (route, body, from = `10.0.${ip >> 8}.${ip++ & 255}`) => {
    const res = await realFetch(`http://127.0.0.1:${server.address().port}/api/push/${route}`, body === undefined ? {} : {
        method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Forwarded-For': from }, body: typeof body === 'string' ? body : JSON.stringify(body) });
    return { status: res.status, ...await res.json() };
};
const later = async ms => { clock += ms; await api.checkPush(); };
const stored = () => JSON.parse(fs.readFileSync(path.join(dir, 'push.json'), 'utf8')).devices;

const HOBOKEN = { lat: 40.74383, lon: -74.03241, name: 'Hoboken, New Jersey' };
const soon = { type: 'soon', ...HOBOKEN }, half = { type: 'odds', ...HOBOKEN, kind: 'rain', amount: 0.5, chance: 60 };

(async () => {
    await new Promise(r => extractor.listen(0, '127.0.0.1', r));
    await new Promise(r => service.listen(0, '127.0.0.1', r));
    process.env.EXTRACTOR_URL = `http://127.0.0.1:${extractor.address().port}`;
    await start();

    // ---- Keys and files ----
    const { key } = await call('key');
    assert.strictEqual(Buffer.from(key, 'base64url').length, 65);
    assert.strictEqual(fs.statSync(path.join(dir, 'vapid.json')).mode & 0o777, 0o600);

    // ---- What is refused, before anything is asked or stored ----
    const a = browser('a');
    for (const [i, bad] of [null, {}, { ...a.sub, endpoint: 'https://example.com/x' }, { ...a.sub, endpoint: a.endpoint.replace('https', 'http') },
        { ...a.sub, endpoint: 'https://127.0.0.1/' }, { ...a.sub, endpoint: 'https://fcm.googleapis.com.evil.com/' }, { ...a.sub, endpoint: 'https://fcm.googleapis.com@evil.com/' },
        { ...a.sub, endpoint: 'https://x@fcm.googleapis.com/' }, { ...a.sub, endpoint: 'https://fcm.googleapis.com:8443/' }, { ...a.sub, endpoint: 'https://evilpush.apple.com/' },
        { ...a.sub, endpoint: `${a.endpoint}#1` }, { ...a.sub, endpoint: `${a.endpoint}#` }, { ...a.sub, endpoint: `${a.endpoint}?x=1` }, { ...a.sub, endpoint: `${a.endpoint}?` },
        { ...a.sub, endpoint: `${a.endpoint}${'x'.repeat(2048)}` }, { ...a.sub, endpoint: [a.endpoint] }, { ...a.sub, keys: { ...a.sub.keys, auth: 'short' } },
        { ...a.sub, keys: { ...a.sub.keys, p256dh: Buffer.alloc(65, 4).toString('base64url') } }].entries()) {
        assert.strictEqual((await call('save', { subscription: bad, alerts: [soon] })).status, 400, `subscription ${i}`);
    }
    for (const bad of [null, 'x', { ...soon, lat: '40' }, { ...soon, lat: 61, lon: -150 }, { ...soon, lat: 1e999 }, { ...soon, type: 'x' }, { ...soon, within: 90 }, { ...soon, within: '20' },
        { ...soon, type: 'lightning', lat: 21.3, lon: -157.8 }, { ...half, kind: 'hail' }, { ...half, amount: 9 }, { ...half, amount: '0.5' }, { ...half, chance: 99 }, { ...half, chance: [60] }]) {
        assert.strictEqual((await call('save', { subscription: a.sub, alerts: [bad] })).status, 400, JSON.stringify(bad));
    }
    for (const bad of [{ precip: 'cm' }, { precip: ['mm'] }, { precip: null }, { clock: 24 }, { clock: '<b>' }]) {
        assert.strictEqual((await call('save', { subscription: a.sub, alerts: [soon], ...bad })).status, 400, JSON.stringify(bad));
    }
    assert.strictEqual((await call('save', { subscription: a.sub, alerts: Array(21).fill(soon) })).status, 400);
    assert.strictEqual((await call('save', { subscription: a.sub, alerts: [0, 1, 2, 3, 4, 5].map(i => ({ ...soon, lat: 40 + i })) })).status, 400, 'too many places');
    assert.strictEqual((await call('save', `{"subscription": "${a.endpoint}`)).status, 400, 'cut off');
    assert.strictEqual((await call('save', { x: 'x'.repeat(20000) })).status, 413);
    assert.ok(!fs.existsSync(path.join(dir, 'push.json')) && !inbox.length && !world.asked.length);

    // ---- A new device: told so, and stored with no more than it needs ----
    const made = browser('made-up');
    answers.set(made.at, 410);
    assert.strictEqual((await call('save', { subscription: made.sub, alerts: [soon] })).status, 410, 'an endpoint its service does not know');
    answers.set(made.at, 302);
    assert.strictEqual((await call('save', { subscription: made.sub, alerts: [soon] })).status, 502, 'a redirect is not followed');
    assert.ok(!world.asked.includes('/stolen'));
    const saved = await call('save', { subscription: a.sub, alerts: [{ ...soon, evil: 1, name: ' Hoboken,\u202e\n New Jersey ' }, soon], extra: 'x' });
    assert.deepStrictEqual(saved, { status: 200, quiet: true, precip: 'in', clock: '12', alerts: [{ type: 'soon', name: 'Hoboken, New Jersey', lat: 40.74, lon: -74.03, within: 20 }] });
    const [hello] = a.got();
    assert.deepStrictEqual([hello.title, hello.body], ['Weather alerts are on', 'For Hoboken, New Jersey']);
    assert.strictEqual(fs.statSync(path.join(dir, 'push.json')).mode & 0o777, 0o600);
    assert.deepStrictEqual(Object.keys(stored()[0]).sort(), ['alerts', 'clock', 'endpoint', 'failing', 'fails', 'keys', 'precip', 'quiet', 'retryAt', 'site']);
    for (const same of [a.endpoint, a.endpoint.replace('S', '%53'), a.endpoint.replace(/-/, '%2d')]) assert.deepStrictEqual((await call('get', { endpoint: same })).alerts, saved.alerts, 'one device, however it is written');
    for (const other of [{}, { endpoint: made.endpoint }, { endpoint: 'a' }]) assert.deepStrictEqual((await call('get', other)).alerts, [], 'only for its holder');

    // Signed for the push service with the server's keys (RFC 8292)
    const jwt = /^vapid t=([^,]+), k=(.+)$/.exec(hello.headers.authorization), [h, claims, sig] = jwt[1].split('.');
    const [x, y] = [1, 33].map(i => Buffer.from(key, 'base64url').subarray(i, i + 32).toString('base64url'));
    assert.strictEqual(jwt[2], key);
    assert.ok(crypto.verify('sha256', Buffer.from(`${h}.${claims}`), { key: crypto.createPublicKey({ format: 'jwk', key: { kty: 'EC', crv: 'P-256', x, y } }), dsaEncoding: 'ieee-p1363' }, Buffer.from(sig, 'base64url')));
    const says = JSON.parse(Buffer.from(claims, 'base64url'));
    assert.deepStrictEqual([says.aud, says.sub], ['https://fcm.googleapis.com', 'https://127.0.0.1']);
    const real = new Date() / 1000;   // (the library does not use the replaced clock)
    assert.ok(says.exp > real && says.exp <= real + 86400);

    // ---- Rain about to start: once a wet spell, across a restart ----
    world.nowcast = () => rainIn(12);
    await later(2 * MINUTE);
    const [rain, ...more] = a.got();
    assert.deepStrictEqual([rain.title, rain.body, rain.url, more.length],
        ['Hoboken, New Jersey', 'Heavy rain starting in 12 min, for about 20 min', '/?at=40.74%2C-74.03&name=Hoboken%2C+New+Jersey', 0]);
    assert.deepStrictEqual([rain.headers.ttl, rain.headers.urgency], ['600', 'high']);
    assert.match(rain.headers.topic, /^[\w-]{32}$/);
    await later(2 * MINUTE);
    await start();
    await later(2 * MINUTE);
    assert.strictEqual(a.got().length, 0, 'told once, and a restart does not forget');
    world.nowcast = raining;
    await later(6 * MINUTE);
    world.nowcast = dry;
    await later(4 * MINUTE);
    world.nowcast = () => rainIn(8);
    await later(4 * MINUTE);
    assert.strictEqual(a.got().length, 0, 'a pause in the same spell');
    world.nowcast = raining;
    await later(4 * MINUTE);
    world.nowcast = dry;
    await later(35 * MINUTE);
    world.nowcast = () => rainIn(15);
    await later(5 * MINUTE);
    assert.strictEqual(a.got().length, 1, 'the next spell');

    // ---- Nothing from a stale, uncovered or unreachable radar ----
    world.nowcast = dry;
    await later(3 * HOUR);
    clock = Date.parse('2026-10-07T18:00:00Z');
    for (const nc of [() => ({ ...rainIn(12), time: clock / 1000 - 21 * 60 }), () => ({ ...rainIn(12), rate: Array(121).fill(null) }), () => null, () => ({})]) {
        world.nowcast = nc;
        await later(5 * MINUTE);
    }
    assert.strictEqual(a.got().length, 0);

    // ---- One place is asked about once, however many devices watch it ----
    const b = browser('b', 'updates.push.services.mozilla.com');
    await call('save', { subscription: b.sub, alerts: [{ ...soon, name: 'Work', lat: 40.7441 }], quiet: false });
    inbox.length = world.asked.length = 0;
    world.nowcast = () => rainIn(12);
    await later(2 * MINUTE);
    assert.deepStrictEqual(world.asked, ['/nowcast?lat=40.7400&lon=-74.0300']);
    assert.deepStrictEqual(inbox.map(m => m.url).sort(), [a.at, b.at].sort());
    assert.strictEqual(b.got()[0].title, 'Work');

    // ---- Odds: once, however they hover; again after they have really dropped ----
    world.nowcast = dry;
    world.odds = () => oddsOf(0.65);
    assert.strictEqual((await call('save', { subscription: a.sub, alerts: [half, { ...half, amount: 1, chance: 30 }, { ...half, amount: 0.75, chance: 95 }] })).alerts.length, 3);
    assert.strictEqual(inbox.length, 0, 'only a new device gets the first message');
    await later(2 * MINUTE);
    const odds = a.got();
    assert.deepStrictEqual(odds.map(m => [m.title, m.body]), [['Hoboken, New Jersey', '35% chance of at least 1 in of rain by Friday 2 PM']], 'one storm, one message: the largest amount');
    assert.strictEqual(odds[0].headers.ttl, String(6 * 3600));
    for (const p of [0.58, 0.62, 0.55, 0.7, 0.51, 0.6]) { world.odds = () => oddsOf(p, 0); await later(31 * MINUTE); }
    assert.strictEqual(a.got().length, 0, 'hovering');
    world.odds = () => null;
    await later(31 * MINUTE);
    world.odds = () => ({ ...oddsOf(0), times: [1, 2, 3] });   // the end of an old run: neither an alert nor an all-clear
    await later(31 * MINUTE);
    world.odds = () => oddsOf(0.7, 0);
    await later(31 * MINUTE);
    assert.strictEqual(a.got().length, 0, 'missing odds do not reset it');
    world.odds = () => oddsOf(0.4, 0);
    await later(31 * MINUTE);
    world.odds = () => oddsOf(0.7, 0);
    await later(31 * MINUTE);
    assert.strictEqual(a.got().length, 0, 'the same storm, no likelier than was told');
    world.odds = () => oddsOf(0.8, 0);
    await later(31 * MINUTE);
    assert.deepStrictEqual(a.got().map(m => m.body), ['80% chance of at least 0.5 in of rain by Friday 8 PM']);

    // ---- Quiet hours: held until 7 AM and dropped if no longer true; rain about to start is not told ----
    clock = Date.parse('2026-10-10T02:30:00Z');   // 10:30 PM
    const c = browser('c', 'web.push.apple.com');
    world.nowcast = () => rainIn(12);
    world.odds = () => oddsOf(0.8, 0);
    await call('save', { subscription: c.sub, alerts: [soon, half] });
    await call('save', { subscription: a.sub, alerts: [{ ...soon, lat: 41 }, { ...half, lat: 41 }] });
    await call('delete', { endpoint: b.endpoint });
    inbox.length = world.asked.length = 0;
    await later(2 * MINUTE);
    await later(8 * HOUR);   // 6:32 AM
    assert.deepStrictEqual([inbox.length, world.asked.length], [0, 0], 'nobody is awake to ask for');
    world.nowcast = dry;
    world.odds = q => (q.get('lat').startsWith('41') ? oddsOf(0.2) : oddsOf(0.8, 0));
    await later(30 * MINUTE);   // 7:02
    assert.deepStrictEqual(inbox.map(m => m.url), [c.at], 'still true for one, over for the other');
    assert.deepStrictEqual(c.got().map(m => m.body), ['80% chance of at least 0.5 in of rain by Monday 7 AM']);
    clock = Date.parse('2026-10-14T03:00:00Z');
    world.nowcast = () => rainIn(12);
    await call('save', { subscription: a.sub, alerts: [soon], quiet: false });
    await later(2 * MINUTE);
    assert.deepStrictEqual([a.got().length, (await call('get', { endpoint: a.endpoint })).quiet], [1, false], 'quiet hours off');

    // ---- Each device in its own units ----
    clock = Date.parse('2026-10-14T18:00:00Z');
    const metric = browser('metric'), mm = { precip: 'mm', clock: '24' };
    assert.deepStrictEqual((({ precip, clock }) => ({ precip, clock }))(await call('save', { subscription: metric.sub, alerts: [half, soon], ...mm })), mm);
    await call('save', { subscription: a.sub, alerts: [half, soon] });
    inbox.length = 0;
    world.nowcast = () => ({ ...dry(), rain: { start: clock / 1000 + 720, end: null, peak: 'heavy', kind: 'snow', rate: 5.08 } });
    world.odds = () => oddsOf(0.8, 0);
    await start();   // the units are kept in the file
    await later(2 * MINUTE);
    const both = [...inbox];
    const bodies = who => { inbox.push(...both.filter(m => m.url === who.at)); return who.got().map(m => m.body).sort(); };
    inbox.length = 0;
    assert.deepStrictEqual(bodies(a), ['80% chance of at least 0.5 in of rain by Friday 2 PM', 'Heavy snow starting in 12 min, up to 2.0 in an hour']);
    assert.deepStrictEqual(bodies(metric), ['80% chance of at least 13 mm of rain by Friday 14:00', 'Heavy snow starting in 12 min, up to 5.1 cm an hour']);

    // ---- Lightning within 15 miles: looked for every pass even when no rain is near, told once a storm ----
    const strike = { type: 'lightning', ...HOBOKEN }, bolt = (km, recent = true) => () => ({ ...dry(), lightning: { time: clock / 1000 - 120, km, recent } });
    assert.deepStrictEqual((await call('save', { subscription: a.sub, alerts: [strike] })).alerts, [{ type: 'lightning', name: HOBOKEN.name, lat: 40.74, lon: -74.03 }]);
    await call('save', { subscription: metric.sub, alerts: [strike], ...mm });
    world.nowcast = bolt(60);
    await later(2 * MINUTE);
    world.asked.length = 0;
    await later(2 * MINUTE);
    assert.strictEqual(world.asked.length, 1);
    world.nowcast = bolt(19.3);
    await later(2 * MINUTE);
    await later(2 * MINUTE);
    const flashes = [...inbox];
    inbox.length = 0;
    for (const [who, text] of [[a, 'Lightning 12 mi away'], [metric, 'Lightning 19 km away']]) {
        inbox.push(...flashes.filter(m => m.url === who.at));
        assert.deepStrictEqual(who.got().map(m => [m.title, m.body, m.headers.urgency]), [[HOBOKEN.name, text, 'high']]);
    }

    // ---- What the app saves after its places or units change (push.js) ----
    const { fitAlerts } = await import('../frontend/js/push.js');
    const HOME = { id: '1', lat: 40.74383, lon: -74.03241, name: 'Home' }, NEXT = { ...HOME, id: '2', lat: 40.7441, name: 'Next door' };
    const FAR = { id: '3', lat: 41.5, lon: -90.25, name: '  Far\u202e  away ' }, BARE = { id: '4', lat: 42, lon: -95, name: ' ' };
    const at = (p, more) => ({ type: 'soon', lat: p.lat, lon: p.lon, name: p.name, within: 20, ...more });
    const save = async list => { const { status, ...r } = await call('save', { subscription: metric.sub, ...list }); assert.strictEqual(status, 200); return r; };
    const has = await save({ alerts: [at(HOME), at(HOME, { type: 'odds', kind: 'rain', amount: 0.5, chance: 60, within: undefined }), at(FAR), at(BARE)], quiet: false, ...mm });
    const all = [HOME, NEXT, FAR, BARE], names = r => r.alerts.map(x => x.name);
    assert.strictEqual(fitAlerts(has, all, mm), has, 'nothing to save, whatever the server made of the names');
    assert.strictEqual(fitAlerts(has, all.toReversed(), { ...mm, temp: 'C' }), has);
    const without = fitAlerts(has, [HOME, NEXT, BARE], mm);
    assert.deepStrictEqual([names(without), without.quiet], [['Home', 'Home', '42.00, -95.00'], false]);
    assert.deepStrictEqual(names(fitAlerts(has, [NEXT, FAR, BARE], mm)), ['Next door', 'Next door', 'Far away', '42.00, -95.00'], 'another place at the same spot keeps them');
    assert.deepStrictEqual(fitAlerts(has, [], mm).alerts, [], 'the last place');
    for (const [list, units] of [[[{ ...HOME, name: `Work\n ${'\u{1f3e0}'.repeat(70)}` }, FAR], mm], [all, { precip: 'in', clock: '24' }]]) {
        const next = fitAlerts(has, list, units), stored = await save(next);
        assert.notStrictEqual(next, has);
        assert.deepStrictEqual(stored, next);
        assert.strictEqual(fitAlerts(stored, list, units), stored, 'one save settles it');
    }
    const none = await call('get', { endpoint: made.endpoint });
    assert.strictEqual(fitAlerts(none, all, mm), none, 'no alerts: units alone are not saved');
    await call('delete', { endpoint: metric.endpoint });
    world.odds = () => null;
    world.nowcast = dry;
    await call('save', { subscription: a.sub, alerts: [soon], quiet: false });

    // ---- The push service's answers: a pause and another try on errors, forgotten on 410 ----
    clock = Date.parse('2026-10-15T18:00:00Z');
    world.nowcast = () => rainIn(18);
    await call('delete', { endpoint: c.endpoint });
    answers.set(a.at, 500);
    await later(2 * MINUTE);
    assert.strictEqual(stored()[0].fails, 1);
    answers.delete(a.at);
    await later(1 * MINUTE);
    assert.strictEqual(inbox.length, 0, 'left alone for two minutes');
    await later(2 * MINUTE);
    assert.deepStrictEqual([a.got().length, stored()[0].fails], [1, 0], 'then told');
    world.nowcast = dry;
    clock = Date.parse('2026-10-16T18:00:00Z');
    world.nowcast = () => rainIn(18);
    // nothing goes out that could not be written down first: a restart would repeat it
    fs.mkdirSync(path.join(dir, 'push.json.tmp'));
    await later(2 * MINUTE);
    assert.strictEqual(inbox.length, 0);
    fs.rmdirSync(path.join(dir, 'push.json.tmp'));
    await later(2 * MINUTE);
    assert.strictEqual(a.got().length, 1);
    clock = Date.parse('2026-10-17T18:00:00Z');
    answers.set(a.at, 410);
    await later(2 * MINUTE);
    assert.deepStrictEqual(stored(), []);

    // ---- A new endpoint takes the alerts along; tests go to oneself; deleting leaves nothing ----
    answers.clear();
    const d = browser('d', 'wns2-par02p.notify.windows.com'), d2 = browser('d2', 'wns2-par02p.notify.windows.com');
    await call('save', { subscription: d.sub, alerts: [soon] });
    assert.strictEqual((await call('move', { from: made.endpoint, subscription: d2.sub })).alerts.length, 0, 'not without the old endpoint');
    assert.strictEqual((await call('move', { from: d.endpoint, subscription: d2.sub })).alerts.length, 1);
    assert.deepStrictEqual([(await call('get', { endpoint: d.endpoint })).alerts.length, stored().length], [0, 1]);
    d2.got();
    assert.strictEqual((await call('test', { endpoint: d.endpoint })).status, 404);
    for (let i = 0; i < 5; i++) assert.strictEqual((await call('test', { endpoint: d2.endpoint })).status, 200);
    assert.strictEqual((await call('test', { endpoint: d2.endpoint })).status, 429);
    assert.strictEqual(d2.got()[0].title, 'Test alert');
    assert.strictEqual((await call('delete', { endpoint: d2.endpoint })).status, 200);
    assert.ok(!/SECRET|Hoboken/.test(fs.readFileSync(path.join(dir, 'push.json'), 'utf8')));
    let n = 0;
    while ((await call('save', { subscription: browser(`flood${n}`).sub, alerts: [soon] }, '9.9.9.9')).status === 200) n++;
    assert.strictEqual(n, 10, 'new devices from one address');

    // ---- A damaged file turns alerts off; it is not replaced ----
    fs.writeFileSync(path.join(dir, 'vapid.json'), '{');
    await start();
    assert.strictEqual((await call('key')).status, 503);
    assert.strictEqual((await call('get', { endpoint: a.endpoint })).status, 503);
    await api.checkPush();
    assert.strictEqual(fs.readFileSync(path.join(dir, 'vapid.json'), 'utf8'), '{');

    assert.ok(!logs.some(l => /SECRET|Hoboken|40\.7/.test(l)), 'neither endpoints nor places in the logs');
    for (const s of [server, extractor, service]) { s.close(); s.closeAllConnections(); }
    say('push: all checks passed');
})().catch(err => { say(err.stack); process.exit(1); });
