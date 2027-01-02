// Run: node test.js
const assert = require('assert');
const { app, soonStep, strikeStep, strikeText, oddsStep, quietAt, pushEndpoint, cleanAlert, airportOf, parseLatLon, shapeNotify, oklchHex, shapeRadarFrames, mrmsCropQuery, shapePlume, shapePtype, chanceOf, shapeOddsNotify, pickSettings, takeToken, bucketObservations, zoneByLongitude, validZone } = require('./server');

const at = iso => Date.parse(iso);

// Plumes: members and RRFS as lines, NBM left out, the best line carries its range, 3-hour amounts
// from the running total, mph -> kts
{
    const plume = {
        start: 0, leads: [3, 6, 9],
        runs: {
            M01: { tmp: [30, 31, 32], qpf: [0.1, 0.1, 0.4], wnd: [10, 10, 10], sno: [0, 1, 3] },
            M02: { tmp: [32, null, 34], qpf: [0, 0.2, 0.2], wnd: [20, 20, 20], sno: [0, 3, 3] },
            RRFS: { tmp: [31, 31, 31], qpf: [0, 0, 0], wnd: [0, 0, 0], sno: [0, 0, 0] }, NBM: { tmp: [40, 40, 40] },
        },
        best: {
            tmp: { mid: [31, 32, null], p10: [28, 29, null], p25: [30, 31, null], p75: [32, 33, null], p90: [34, 35, null] },
            wnd: { mid: [10, 10, 10], p10: [5, 5, 5], p25: [8, 8, 8], p75: [12, 12, 12], p90: [15, 15, 15] },
        },
        ptype: { snow: [0, 0.5, 1], rain: [1, 0.5, 0], zr: [0, 0, 0], ip: [0, 0, 0] },
    };
    const tmp = shapePlume(plume, '3hrly-TMP');
    assert.deepStrictEqual(Object.keys(tmp), ['M01', 'M02', 'RRFS', 'Mean']);
    assert.deepStrictEqual(tmp.M02, [{ x: 3 * 3600e3, y: 32 }, { x: 9 * 3600e3, y: 34 }], 'a missing hour is a gap, not a zero');
    assert.deepStrictEqual(tmp.Mean[0], { x: 3 * 3600e3, y: 31, p10: 28, p25: 30, p75: 32, p90: 34 });
    assert.strictEqual(tmp.Mean.length, 2);
    assert.deepStrictEqual(shapePlume(plume, '3hrly-QPF').M01.map(p => p.y), [0.1, 0, 0.3]);
    assert.strictEqual(shapePlume(plume, '3h-10mWND').Mean[0].p90, 13.03);
    const sno = shapePlume(plume, '3hrly-SNO');
    assert.deepStrictEqual(sno.Mean.map(p => p.y), [0, 2, 1], 'no learned range: the plain member mean');
    assert.strictEqual(sno.Mean[0].p10, undefined);
    assert.deepStrictEqual(shapePtype(plume)[1], { x: 6 * 3600e3, snow: 0.5, rain: 0.5, zr: 0, ip: 0 });
}

// Odds: any amount between the ones carried, the hour it reaches the percent named, and a yes or no
{
    const odds = { from: 0, times: [3, 6, 9, 12].map(h => h * 3600),
        rain: { chance: { 0.1: [0.2, 0.8, 0.9, 0.9], 0.5: [0, 0.4, 0.67, 0.7], 1: [0, 0.1, 0.2, 0.3] }, range: [0.1, 0.6, 1.4] } };
    assert.deepStrictEqual(chanceOf(odds, 'rain', 0.5), [0, 0.4, 0.67, 0.7]);
    const mid = chanceOf(odds, 'rain', 0.75);
    assert.ok(mid[3] < 0.7 && mid[3] > 0.3, 'between its neighbours');
    assert.strictEqual(chanceOf(odds, 'rain', 0.05), null, 'less than the smallest amount');
    assert.strictEqual(chanceOf(odds, 'rain', 2), null, 'more than the largest');
    assert.strictEqual(chanceOf(odds, 'snow', 1), null);
    const n = shapeOddsNotify(odds, 'rain', 0.5, 60, 'UTC');
    assert.deepStrictEqual([n.notify, n.chance, n.by], [true, 70, 12 * 3600], '67% at 9 AM is not yet 70%');
    assert.strictEqual(n.text, '70% chance of at least 0.5 in of rain by Thursday 12 PM');
    assert.strictEqual(shapeOddsNotify(odds, 'rain', 0.1, 60, 'UTC').by, 9 * 3600, 'the first hour with the final percent');
    // melted snow counts as rain, so the text says it when snow is in the odds too
    const wintry = c => ({ ...odds, snow: { chance: { 1: [0, 0, 0, c] } } });
    assert.match(shapeOddsNotify(wintry(0.1), 'rain', 0.5, 60, 'UTC').text, /0\.5 in of rain and melted snow by/);
    assert.match(shapeOddsNotify(wintry(0.09), 'rain', 0.5, 60, 'UTC').text, /0\.5 in of rain by/);
    assert.match(shapeOddsNotify(wintry(0.8), 'snow', 1, 60, 'UTC').text, /1 in of snow by/);
    const sure = { ...odds, rain: { chance: { 0.5: odds.times.map(() => 1) } } };
    // In the units picked, as the overview words them
    const text = (kind, amount, units) => shapeOddsNotify(wintry(0.8), kind, amount, 60, 'UTC', units).text;
    const mm = { precip: 'mm', clock: '24' };
    assert.match(text('rain', 0.5, mm), /at least 13 mm of rain and melted snow by \w+ \d\d:00$/);
    assert.match(text('snow', 1, mm), /at least 3 cm of snow by \w+ \d\d:00$/);
    assert.match(text('rain', 0.5, { precip: 'in', clock: '12' }), /at least 0\.5 in of .* by \w+ \d+ [AP]M$/);
    assert.strictEqual(text('rain', 0.5), text('rain', 0.5, { precip: 'in', clock: '12' }), 'the defaults');
    assert.strictEqual(shapeOddsNotify(sure, 'rain', 0.5, 60, 'UTC').chance, 95);        // never certain
    assert.match(shapeOddsNotify(sure, 'rain', 0.5, 60, 'UTC').text, /^Over 95% chance/);
    assert.strictEqual(shapeOddsNotify(odds, 'rain', 0.5, 75, 'UTC').notify, false);
}

// Places: K codes win for the lower 48, Hawaii's three letters are mapped, coordinates stay on the globe
{
    const list = { KJFK: 1, JFK: 2, PHKO: 3, ABL: 4, KORD: 5 };
    assert.deepStrictEqual(['JFK', 'KJFK', 'KOA', 'PHKO', 'ABL', 'ZZZ'].map(id => airportOf(list, id)), [1, 1, 3, 3, 4, null]);
    assert.strictEqual(airportOf(null, 'JFK'), null);
    assert.deepStrictEqual(parseLatLon('40.71,-74.01'), { lat: 40.71, lon: -74.01 });
    for (const bad of ['91,0', '-90.1,0', '40,181', '40', '40;-74', '1e1,0']) assert.strictEqual(parseLatLon(bad), null, bad);
}

// Alerts of rain starting: one per wet spell, and a longer wait when the rain told of never came
{
    const M = 60000, day = [];
    let st = {};
    const at = (min, notify, raining = false) => { const r = soonStep(st, { notify, raining }, 1e12 + min * M); st = r.st; if (r.send) day.push(min); };
    at(0, true); at(2, true); at(10, false, true); at(20, false); at(30, true);   // dry for 20 minutes: the same spell
    at(32, false, true); at(34, false); at(62, true);                            // 30 minutes after it ended: the next
    at(64, false); at(100, true); at(219, true); at(338, true);                  // it never came, and keeps being promised
    assert.deepStrictEqual(day, [0, 62]);
    at(458, true);                                                               // two hours without: another
    assert.deepStrictEqual(day, [0, 62, 458]);
    assert.strictEqual(soonStep({}, { notify: false, raining: true }, 1e12).send, false, 'rain already falling');
}

// Lightning alerts: one per storm, over when none has struck near for half an hour, and none from old or far strikes
{
    const M = 60000, T = 1.8e12, told = [];
    let st = {};
    const at = (min, km, recent = true, age = 2) => { const now = T + min * M, r = strikeStep(st, km && { km, recent, time: now / 1000 - age * 60 }, now); st = r.st; if (r.send) told.push(min); };
    at(0, 40); at(2, 24); at(4, 3); at(20, 90); at(33, 10); at(50, 5, false); at(62, 12); at(80, null); at(92, 8);
    assert.deepStrictEqual(told, [2, 92]);
    at(200, 5, true, 11);
    assert.deepStrictEqual(told, [2, 92], 'ten minutes old');
    assert.deepStrictEqual([[19.3, 'in'], [19.3, 'mm'], [0.5, 'in'], [0, 'mm']].map(([km, u]) => strikeText({ km }, u)),
        ['Lightning 12 mi away', 'Lightning 19 km away', 'Lightning within 1 mi', 'Lightning within 1 km']);
}

// Odds alerts: hovering is quiet, well under the chance asked for resets, and so does a storm long past
{
    const T = 1.8e12, by = T / 1000 + 86400, o = chance => ({ chance, notify: chance >= 60, by });
    const told = oddsStep({}, o(60), 60, T);
    assert.deepStrictEqual(told, { send: true, st: { by, chance: 60 } });
    for (const c of [59, 50, 99]) assert.deepStrictEqual(oddsStep(told.st, o(c), 60, T), { send: false, st: told.st }, `${c}%`);
    const { st } = oddsStep(told.st, o(45), 60, T);
    assert.deepStrictEqual(st, { by, chance: 60, fell: true });
    for (const c of [45, 60, 65]) assert.deepStrictEqual(oddsStep(st, o(c), 60, T), { send: false, st }, `the same storm back at ${c}%`);
    assert.deepStrictEqual(oddsStep(st, o(70), 60, T), { send: true, st: { by, chance: 70 } }, 'likelier than was told');
    assert.strictEqual(oddsStep(st, { ...o(60), by: by + 12 * 3600 }, 60, T).send, true, 'another storm');
    assert.deepStrictEqual([60, 95].map(c => oddsStep({ by, fell: true }, o(c), 60, T).send), [true, true], 'told before chances were kept');
    assert.strictEqual(oddsStep(told.st, o(70), 60, T + 37 * 3600e3).send, true, 'half a day past the time told');
    assert.deepStrictEqual(oddsStep(told.st, o(50), 60, T + 37 * 3600e3), { send: false, st: {} });
    assert.strictEqual(oddsStep({ by, chance: 5 }, { chance: 5, notify: true, by }, 5, T).st.fell, undefined, 'a low chance has to halve');
}

// Quiet hours are the place's own, on summer time or not
{
    const t = iso => Date.parse(iso);
    assert.deepStrictEqual(['2026-10-06T01:59Z', '2026-10-06T02:00Z', '2026-10-06T10:59Z', '2026-10-06T11:00Z', '2026-12-06T11:00Z', '2026-12-06T04:30Z']
        .map(x => quietAt(t(x), 'America/New_York')), [false, true, true, false, true, true]);
    assert.strictEqual(quietAt(t('2026-10-06T02:00Z'), 'Pacific/Honolulu'), false);
}

// Push endpoints: browsers' push services over https, and nothing that only looks like one
for (const ok of ['https://fcm.googleapis.com/fcm/send/a:b', 'https://updates.push.services.mozilla.com/wpush/v2/x', 'https://web.push.apple.com/Q', 'https://wns2-par02p.notify.windows.com/w/?token=x']) {
    assert.strictEqual(pushEndpoint(ok), ok);
}
for (const bad of ['http://fcm.googleapis.com/x', 'https://notify.windows.com/x', 'https://fcm.googleapis.com.evil.com/x', 'https://evil.com/fcm.googleapis.com', 'https://evil.com#.notify.windows.com',
    'https://evil.com\\.push.apple.com/', 'https://localhost/x', 'https://169.254.169.254/', 'https://fcm.googleapis.com:444/', 'https://u:p@fcm.googleapis.com/',
    'https://fcm.googleapis.com/fcm/send/a#1', 'https://fcm.googleapis.com/fcm/send/a#', 'https://fcm.googleapis.com/fcm/send/a?x=1', 'https://fcm.googleapis.com/fcm/send/a?', 'https://web.push.apple.com/Q?token=x',
    'https://wns2-par02p.notify.windows.com/w/?token=x#1', 'https://wns2-par02p.notify.windows.com/w/?token=x&y=1', 'https://wns2-par02p.notify.windows.com/w/?y=1&token=x', ' https://fcm.googleapis.com/x', '', null, {}]) {
    assert.strictEqual(pushEndpoint(bad), null, String(bad));
}
assert.deepStrictEqual(cleanAlert({ type: 'odds', lat: 21.30694, lon: -157.85834, kind: 'snow', amount: 3, x: 1 }),
    { type: 'odds', name: '21.31, -157.86', lat: 21.31, lon: -157.86, kind: 'snow', amount: 3, chance: 60 });

// Settings: unknown keys and wrong types dropped, stations validated
assert.deepStrictEqual(pickSettings({ siteName: 'X', evil: 1, analyticsEnabled: 'yes', defaultStations: ['JFK'] }),
    { siteName: 'X', defaultStations: ['JFK'] });
assert.deepStrictEqual(pickSettings({ defaultStations: ['<b>'] }), {});
assert.deepStrictEqual(pickSettings({ defaultStations: [] }), {});

// Token bucket: burst then refuse
const buckets = new Map();
for (let i = 0; i < 3; i++) assert.ok(takeToken('ip', buckets, 3, 1));
assert.ok(!takeToken('ip', buckets, 3, 1));

// Observed history: nearest-:51 report with a temperature wins, km/h -> mph,
// precip null vs 0 kept apart, empty hours present, oldest first
const ob = (iso, c, extra = {}) => ({ properties: { timestamp: iso, temperature: { value: c },
    dewpoint: { value: 0 }, windSpeed: { value: 16.09344 }, windGust: { value: null },
    windDirection: { value: 270 }, precipitationLastHour: { value: null }, textDescription: iso, ...extra } });
const hist = bucketObservations([
    ob('2026-09-28T19:51:00Z', 20, { precipitationLastHour: { value: 25.4 }, cloudLayers: [{ amount: 'SCT' }, { amount: 'BKN' }] }),
    ob('2026-09-28T19:20:00Z', 10),
    ob('2026-09-28T19:55:00Z', null),
    ob('2026-09-28T18:10:00Z', 0),
    ob('2026-09-28T18:40:00Z', 5, { precipitationLastHour: { value: 0 } }),
    ob('2026-09-28T17:30:00Z', null, { textDescription: 'no temp' }),
    ob('2026-09-27T12:00:00Z', 30)
], at('2026-09-28T20:05Z'));
assert.strictEqual(hist.length, 25);
assert.ok(hist.every((h, i) => i === 0 || h.t - hist[i - 1].t === 3600e3));
assert.strictEqual(hist[0].t, at('2026-09-27T20:00Z'));
const hr = iso => hist.find(h => h.t === at(iso));
assert.deepStrictEqual(hr('2026-09-28T19:00Z'), { t: at('2026-09-28T19:00Z'), tmp: 68, dpt: 32, wind: 10, dir: 270,
    gust: null, precip: 1, text: '2026-09-28T19:51:00Z', cloud: 75 });   // the most covered layer
assert.strictEqual(hr('2026-09-28T18:00Z').tmp, 41);
assert.strictEqual(hr('2026-09-28T18:00Z').precip, 0);
assert.strictEqual(hr('2026-09-28T17:00Z').tmp, null);
assert.strictEqual(hr('2026-09-28T17:00Z').text, 'no temp');
assert.deepStrictEqual(hr('2026-09-28T20:00Z'), { t: at('2026-09-28T20:00Z'), tmp: null, dpt: null, wind: null,
    dir: null, gust: null, precip: null, text: null, cloud: null });

// A 5-minute report (no rawMessage) wins temperature; the hour's METAR supplies precip;
// at equal distance from :51 the METAR wins temperature too
const five = bucketObservations([
    ob('2026-09-28T19:50:00Z', 18, { rawMessage: '', textDescription: 'five' }),
    ob('2026-09-28T19:05:00Z', 17, { rawMessage: 'KEWR 281905Z', precipitationLastHour: { value: 2.54 } }),
    ob('2026-09-28T18:50:00Z', 10, { rawMessage: '' }),
    ob('2026-09-28T18:52:00Z', 12, { rawMessage: 'KEWR 281852Z' })
], at('2026-09-28T20:05Z'));
const f19 = five.find(h => h.t === at('2026-09-28T19:00Z'));
assert.strictEqual(f19.text, 'five');
assert.strictEqual(f19.precip, 0.1);
assert.strictEqual(five.find(h => h.t === at('2026-09-28T18:00Z')).tmp, 53.6);

// Clouds come from METARs: a 5-minute report (sensor below 12,000 ft) saying clear under an
// observer's cirrus does not empty the sky; the hour in progress keeps the last METAR's
{
    const sky = bucketObservations([
        ob('2026-09-30T18:52:00Z', 29, { rawMessage: 'KATL 301852Z', cloudLayers: [{ amount: 'FEW' }, { amount: 'SCT' }] }),
        ob('2026-09-30T19:10:00Z', 30, { rawMessage: '', cloudLayers: [{ amount: 'CLR' }] })
    ], at('2026-09-30T19:15Z'));
    assert.strictEqual(sky.find(h => h.t === at('2026-09-30T18:00Z')).cloud, 44);
    assert.strictEqual(sky.find(h => h.t === at('2026-09-30T19:00Z')).cloud, 44, 'the 19:10 sensor report does not clear it');
    assert.strictEqual(sky.find(h => h.t === at('2026-09-30T19:00Z')).tmp, 86, 'temperature still from the nearest report');
}
// AWC METARs fill the report times NWS dropped or left without a temperature, never doubling one it has
{
    const { mergeMetars } = require('./server');
    const awc = (iso, c, extra = {}) => ({ obsTime: at(iso) / 1000, temp: c, dewp: 20, wdir: 60, wspd: 13, wgst: 24,
        precip: 0.005, rawOb: `METAR PHNL ${iso}`, clouds: [{ cover: 'BKN', base: 7500 }], ...extra });
    const merged = mergeMetars([
        ob('2026-10-20T06:53:00Z', null, { rawMessage: 'PHNL 200653Z', textDescription: 'Snow' }),
        ob('2026-10-20T05:53:00Z', 24.4, { rawMessage: 'PHNL 200553Z' })
    ], [awc('2026-10-20T06:53Z', 24.4), awc('2026-10-20T05:53Z', 99), awc('2026-10-20T03:53Z', 26.7, { wdir: 'VRB', precip: 0.12 }),
        awc('2026-10-20T02:53Z', 27.8, { clouds: [], cover: 'CLR' })]);
    assert.strictEqual(merged.length, 4, 'METARs at NWS report times fill those reports instead of adding');
    const h = bucketObservations(merged, at('2026-10-20T07:05Z'));
    const hh = iso => h.find(x => x.t === at(iso));
    assert.deepStrictEqual([hh('2026-10-20T06:00Z').tmp, hh('2026-10-20T05:00Z').tmp, hh('2026-10-20T03:00Z').tmp], [75.9, 75.9, 80.1]);
    // the NWS report's own wind (10 mph) stays; its empty gust and clouds come from the METAR
    assert.deepStrictEqual([hh('2026-10-20T06:00Z').wind, hh('2026-10-20T06:00Z').gust, hh('2026-10-20T06:00Z').cloud], [10, 27.6, 75]);
    assert.strictEqual(hh('2026-10-20T03:00Z').wind, 15);
    assert.deepStrictEqual([hh('2026-10-20T06:00Z').precip, hh('2026-10-20T03:00Z').precip, hh('2026-10-20T03:00Z').dir], [0, 0.12, null]);
    assert.strictEqual(hh('2026-10-20T06:00Z').text, 'Snow', 'the NWS report keeps its own text');
    assert.strictEqual(hh('2026-10-20T02:00Z').cloud, 0, 'a clear METAR (cover CLR, no layers) is a clear sky, not unknown');
    assert.deepStrictEqual(mergeMetars([ob('2026-10-20T05:53:00Z', 24.4)], undefined).length, 1);
}

// Place zones: NWS names pass, anything else is refused; longitude fallback bands
assert.ok(validZone('America/Los_Angeles') && validZone('America/Indiana/Indianapolis'));
assert.ok(!validZone('Nowhere/Land') && !validZone('UTC') && !validZone('../x') && !validZone(null));
assert.deepStrictEqual([-74, -90, -105, -118, -157.86].map(zoneByLongitude),
    ['America/New_York', 'America/Chicago', 'America/Denver', 'America/Los_Angeles', 'Pacific/Honolulu']);
// Photon features become results named like the Nominatim ones
{
    const { photonResult, searchKey } = require('./server');
    const feat = (props, lon = -74, lat = 40.7) => ({ geometry: { coordinates: [lon, lat] }, properties: { countrycode: 'US', ...props } });
    assert.deepStrictEqual(photonResult(feat({ type: 'city', osm_key: 'place', osm_value: 'town', name: 'Hoboken',
        county: 'Hudson', state: 'New Jersey', postcode: '07030' }, -74.03, 40.74)),
        { name: 'Hoboken, New Jersey', detail: 'Hoboken, Hudson, New Jersey, 07030', address: false, lat: 40.74, lon: -74.03 });
    const house = photonResult(feat({ type: 'house', housenumber: '123', street: 'Washington Street', city: 'Hoboken',
        county: 'Hudson', state: 'New Jersey', postcode: '07030' }));
    assert.strictEqual(house.name, '123 Washington Street, Hoboken');
    assert.strictEqual(house.address, true);
    assert.strictEqual(house.detail, '123 Washington Street, Hoboken, Hudson, New Jersey, 07030');
    const poi = photonResult(feat({ type: 'house', housenumber: '1600', name: 'White House',
        street: 'Pennsylvania Avenue Northwest', city: 'Washington', state: 'District of Columbia' }));
    assert.strictEqual(poi.name, '1600 Pennsylvania Avenue Northwest, Washington');
    assert.strictEqual(poi.detail, 'White House, 1600 Pennsylvania Avenue Northwest, Washington, District of Columbia');
    const road = photonResult(feat({ type: 'street', osm_key: 'highway', name: 'Main Street', city: 'Hobart', state: 'Indiana' }));
    assert.deepStrictEqual([road.name, road.address], ['Main Street, Hobart', true]);
    assert.strictEqual(photonResult(feat({ type: 'other', osm_value: 'postcode', name: '10001', district: 'Manhattan',
        city: 'New York', state: 'New York' })).name, 'New York, New York');
    assert.strictEqual(photonResult(feat({ type: 'district', name: 'Brooklyn', state: 'New York' })).name, 'Brooklyn, New York');
    assert.strictEqual(photonResult(feat({ type: 'state', name: 'New Jersey', state: 'New Jersey' })).name, 'New Jersey');

    assert.strictEqual(searchKey('  Hoboken \t NJ  '), 'hoboken nj');
    assert.strictEqual(searchKey(undefined), '');
    assert.strictEqual(searchKey('x'.repeat(150)).length, 100);
}

// Radar frames: MRMS scans as past frames, never a nowcast, satellite passed through
{
    const libre = { host: 'h', radar: { past: [{ time: 600, path: '/v2/radar/600' }], nowcast: [{ time: 1200, path: '/v2/radar/1200' }] },
        satellite: { infrared: [{ time: 0, path: '/v2/satellite/0' }] } };
    const live = shapeRadarFrames(libre, [3000, 3120], 3200);
    assert.deepStrictEqual(live.radar, { source: 'mrms', nowcast: [],
        past: [{ time: 3000, path: '/mrms/3000' }, { time: 3120, path: '/mrms/3120' }] });
    assert.deepStrictEqual(live.satellite, libre.satellite);
    assert.strictEqual(libre.radar.nowcast.length, 1, 'the cached LibreWXR index is not mutated');
    // Ring empty, or its newest scan 20+ minutes old: LibreWXR's past frames, still no nowcast
    for (const mrms of [[], [3000]]) {
        const fb = shapeRadarFrames(libre, mrms, 3000 + 20 * 60);
        assert.deepStrictEqual(fb.radar, { source: 'librewxr', past: libre.radar.past, nowcast: [] });
    }
    // LibreWXR down: MRMS alone, no satellite
    const solo = shapeRadarFrames(null, [3000], 3100);
    assert.strictEqual(solo.radar.source, 'mrms');
    assert.strictEqual(solo.satellite, undefined);
    // NEXRAD composite: its frames' revs ride on the MRMS frames at the same times, snow flag with them
    assert.strictEqual(shapeRadarFrames(libre, [3000], 3100, null, true).radar.snow, true, 'PrecipFlag snow alone keeps the Snow row');
    const nx = shapeRadarFrames(libre, [3000, 3120], 3200, { frames: [3120, 3240], revs: [7, 8], snow: true });
    assert.deepStrictEqual(nx.radar.past, [{ time: 3000, path: '/mrms/3000' }, { time: 3120, path: '/mrms/3120', nx: 7 }]);
    assert.strictEqual(nx.radar.snow, true);
    assert.strictEqual(shapeRadarFrames(libre, [3000], 3100, { frames: [], revs: [], snow: false }).radar.snow, undefined);
}

// MRMS crop/motion queries: finite box west<east, south<north, step 1-64, mean only '1'
assert.strictEqual(mrmsCropQuery({ w: '-75.5', s: '40', e: '-73', n: '41.25' }), 'w=-75.5&s=40&e=-73&n=41.25&step=1');
assert.strictEqual(mrmsCropQuery({ w: '-75', s: '40', e: '-73', n: '41', step: '4', mean: '1' }), 'w=-75&s=40&e=-73&n=41&step=4&mean=1');
for (const bad of [{ w: '-73', s: '40', e: '-75', n: '41' }, { w: '-75', s: '41', e: '-73', n: '40' },
    { w: '', s: '40', e: '-73', n: '41' }, { w: '-75', s: '40', e: '-73' }, { w: '1e2', s: '40', e: '-73', n: '41' },
    { w: '-75', s: '40', e: '-73', n: '41', step: '0' }, { w: '-75', s: '40', e: '-73', n: '41', step: '1.5' },
    { w: '-75', s: '40', e: '-73', n: '41', step: '65' }, { w: '-75', s: '40', e: '-73', n: '41', mean: 'x' },
    { w: ['-75', '-74'], s: '40', e: '-73', n: '41' }, { w: '-190', s: '40', e: '-73', n: '41' }]) {
    assert.strictEqual(mrmsCropQuery(bad), null, JSON.stringify(bad));
}

// Link-preview colors: oklch to sRGB hex (white, black, and a mid blue in gamut)
assert.strictEqual(oklchHex('oklch(1 0 0)'), '#ffffff');
assert.strictEqual(oklchHex('oklch(0 0 0)'), '#000000');
assert.match(oklchHex('oklch(0.58 0.14 248)'), /^#[0-9a-f]{6}$/);
// the card escapes the place name (it comes from a geocoder) and says nothing about rain it has no forecast for
(async () => {
    const { ogSvg } = require('./server');
    const svg = await ogSvg({ lat: 40.7, lon: -74, name: '<x>&"y"\u0000' }, {}, [], 'America/New_York', Date.now());
    assert.ok(svg.includes('&lt;x&gt;&amp;&quot;y&quot;<') && !svg.includes('\u0000'), 'name escaped');
    assert.ok(!/>Dry</.test(svg.split('Next 24 h')[1].split('low')[0]), 'no Dry without a forecast');
})().catch(err => { console.error(err); process.exit(1); });

// The routes reject before touching the extractor
(async () => {
    const server = app.listen(0);
    const base = `http://127.0.0.1:${server.address().port}/api/radar/mrms`;
    const box = 'w=-75&s=40&e=-73&n=41';
    for (const path of [`/12345/crop.png?${box}`, `/1759100000/tile.png?${box}`, `/1759100000/crop.png?w=-75`,
        `/1759100000/crop.png?${box}&mean=1`, `/1759100000/flow.png?${box}&step=99`]) {
        assert.strictEqual((await fetch(base + path)).status, 400, path);
    }
    const root = `http://127.0.0.1:${server.address().port}/api/radar`;
    for (const path of [`/nexrad/1759100000/crop.png?${box}`, `/nexrad/1759100000/crop.png?${box}&r=x`,
        `/nexrad/12345/crop.png?${box}&r=1`, `/nexrad/1759100000/crop.png?${box}&r=1&mean=1`,
        `/cloud/12345/crop.png?${box}`, `/cloud/1759100000/tile.png?${box}`, `/cloud/1759100000/crop.png?w=-75`, `/cloud/1759100000/flow.png?${box}&mean=1`,
        `/tile/1759100000/9/150/192.png?nx=abc`, `/tile/1759100000/9/150/192.png?src=librewxr&nx=1`]) {
        assert.strictEqual((await fetch(root + path)).status, 400, path);
    }
    // a part of a field's grid is whole or refused, never silently the whole map
    for (const q of ['w=-75', box, `${box}&step=1`, `${box}&step=0.025&step=0.05`, 'w=-90&s=40&e=-73&n=41&step=0.025', 'w=-73&s=40&e=-75&n=41&step=0.05']) {
        assert.strictEqual((await fetch(`${root}/field/tmp/rrfs/20261228/06/3/grid.bin?${q}`)).status, 400, q);
    }
    // the preview card refuses a malformed place before any lookup
    for (const q of ['?at=abc', '?at=91,0', '?at=40.7,-74.0,1', '?at=40.7;-74', '?station=J1', '?station=TOOLONG']) {
        assert.strictEqual((await fetch(`${root.replace('/api/radar', '/api')}/og.png${q}`)).status, 400, q);
    }
    // a tile the extractor has drawn reaches the page as it is
    const real = globalThis.fetch, png = Buffer.from('a drawn tile');
    globalThis.fetch = (url, ...rest) => String(url).includes('/mrms/1759100000/9/150/192.png')
        ? Promise.resolve(new Response(png, { headers: { 'Content-Type': 'image/png' } })) : real(url, ...rest);
    try {
        const tile = await real(`${root}/tile/1759100000/9/150/192.png?v=mrms&nx=7`);
        assert.strictEqual(tile.status, 200, 'a drawn tile is served');
        assert.strictEqual(tile.headers.get('content-type'), 'image/png');
        assert.strictEqual(tile.headers.get('cache-control'), 'public, max-age=3600, immutable');
        assert.deepStrictEqual(Buffer.from(await tile.arrayBuffer()), png);
    } finally {
        globalThis.fetch = real;
    }
    server.close();
    console.log('backend: all checks passed');
})();

// Notifications: rain within the window and dry now; never while it already rains
(async () => {
    const { nextHour } = await import('../frontend/js/forecast.js');
    const T = 1790000000, nc = rain => ({ time: T, dbz: [], rain });
    const soon = shapeNotify(nc({ start: T + 720, end: T + 1920, peak: 'heavy' }), T * 1000, 20, nextHour);
    assert.strictEqual(soon.notify, true);
    assert.strictEqual(soon.text, 'Heavy rain starting in 12 min, for about 20 min');
    assert.strictEqual(shapeNotify(nc({ start: T + 1800, end: null, peak: 'light' }), T * 1000, 20, nextHour).notify, false, 'past the window');
    const now = shapeNotify(nc({ start: null, end: T + 600, peak: 'light' }), T * 1000, 20, nextHour);
    assert.strictEqual(now.notify, false);
    assert.strictEqual(now.raining, true);
    assert.deepStrictEqual(shapeNotify(nc(null), T * 1000, 20, nextHour), { notify: false, raining: false, text: '', start: null, end: null, peak: null, kind: null, rate: null, snow: false, scan: T });
    const ice = shapeNotify({ ...nc({ start: T + 600, end: null, peak: 'light', kind: 'freezing rain', rate: 1 }), dbz: Array(121).fill(-32) }, T * 1000, 20, nextHour);
    assert.strictEqual(ice.kind, 'freezing rain');
    assert.strictEqual(ice.text, 'Light freezing rain starting in 10 min');
    assert.strictEqual(ice.snow, false);
    console.log('notify: ok');
})();

// AirNow: the worse of the nearest PM2.5 and ozone monitors, none past AIR_KM
{
    const { parseAirnow, airAt, shapePollen } = require('./server');
    const sites = parseAirnow(`"AQSID","SiteName","Latitude","Longitude","ValidDate","ValidTime","OZONE_AQI","PM25_AQI"
"1","Near, NY","40.72","-74.00","10/01/2026","18:00","21","56"
"2","Nearer","40.713","-74.006","10/01/2026","18:00","30",""
"3","Far","42.0","-74.0","10/01/2026","18:00","90","150"
"4","Empty","40.71","-74.00","10/01/2026","18:00","",""`);
    assert.strictEqual(sites.length, 3);
    assert.strictEqual(sites[0].at, Date.parse('2026-10-01T18:00Z'));
    const a = airAt(sites, 40.7128, -74.006);
    assert.deepStrictEqual([a.aqi, a.main, a.pm25.site, a.o3.site], [56, 'pm25', 'Near, NY', 'Nearer']);
    assert.strictEqual(airAt(sites, 30, -90), null);
    const p = shapePollen({ dailyInfo: [{ date: { year: 2026, month: 10, day: 1 },
        pollenTypeInfo: [{ code: 'WEED', indexInfo: { value: 3 } }, { code: 'GRASS', indexInfo: { value: 1 } }, { code: 'TREE' }],
        plantInfo: [{ displayName: 'Grasses', indexInfo: { value: 1 } }, { displayName: 'Ragweed', indexInfo: { value: 3 } }, { displayName: 'Oak' }] }] });
    assert.deepStrictEqual(p, [{ date: '2026-10-01', tree: null, grass: 1, weed: 3, plants: ['Ragweed', 'Grasses'] }]);
    console.log('air: ok');
}
