// Run: node frontend/forecast.test.cjs
process.env.TZ = 'America/New_York';   // the times below are Eastern, wherever this runs
const assert = require('node:assert/strict');

(async () => {
    const f = await import('./js/forecast.js');
    const H = 3600000;
    const start = Date.parse('2026-09-28T04:00:00Z');   // midnight EDT
    const row = (i, o = {}) => ({ t: start + i * H, tmp: 60, dpt: 50, wind: 5, dir: 180, gust: 10, cloud: 10,
        qpf: 0, snow: 0, snowy: false, dbz: -10, ...o });

    // Conditions
    assert.equal(f.condition(row(0), false).key, 'clear');
    assert.equal(f.condition(row(0), true).label, 'Clear');
    assert.equal(f.condition(row(0, { cloud: 95 }), false).label, 'Overcast');
    assert.equal(f.condition(row(0, { cloud: 75 }), true).label, 'Mostly cloudy');
    assert.equal(f.sky(95, false), f.condition(row(0, { cloud: 95 }), false).label, 'the Sky card and the headline agree');
    assert.equal(f.sky(10, true), 'Clear');
    assert.equal(f.sky(10, false), 'Sunny');
    assert.equal(f.condition(row(0, { qpf: 0.15 }), false).label, 'Rain');
    assert.equal(f.condition(row(0, { qpf: 0.05, snowy: true }), false).label, 'Snow');
    assert.equal(f.condition(row(0, { dbz: 55, qpf: 0.4 }), false).key, 'storm');
    const storm = more => f.condition(row(0, { dbz: 25, qpf: 0.1, ...more }), false).key;
    assert.deepEqual([storm({ thunder: 30 }), storm({ thunder: 29 }), storm({ thunder: 60, dbz: 10 }), storm({ thunder: 60, snowy: true }), storm({ thunder: 5, dbz: 55 })],
        ['storm', 'rain', 'rain', 'snow', 'rain'], 'the chance of thunder decides where there is one');

    // Next-precipitation sentence
    const dry = Array.from({ length: 24 }, (_, i) => row(i));
    assert.equal(f.nowcast(dry, start), 'Dry for the next 12 hours');
    const later = dry.map((r, i) => (i === 3 ? { ...r, qpf: 0.05 } : r));
    assert.match(f.nowcast(later, start), /^Rain starting around 3 AM$/);
    const now = dry.map((r, i) => (i < 2 ? { ...r, qpf: 0.05, snowy: true } : r));
    assert.equal(f.nowcast(now, start + 30 * 60000), '', 'falling: when it ends is not one hour');
    assert.equal(f.nowcast(later, start, () => '03:00'), 'Rain starting around 03:00', 'the clock comes from the caller');

    // Totals of two runs, each from its own cycle with the first point 3 hours in: compared from the newer
    // one's cycle, at the last hour both have
    const run = (cycle, ...ys) => ys.map((y, i) => ({ x: (cycle + 3 + i * 3) * H, y }));
    assert.equal(f.interp(run(0, 0, 3), 4 * H), 1);
    assert.equal(f.interp(run(0, 0, 3), 7 * H), null);
    assert.deepEqual(f.rebase(run(0, 1, 2, 3, 4), run(6, 0.5, 1)), run(6, 1, 2));
    assert.equal(f.rebase(run(0, 1), run(6, 0)), null, 'it ends before the newer one starts');
    assert.deepEqual(f.totalChange(run(6, 0.5, 1, 9), run(0, 1, 2, 3, 4), 0), { diff: -1, x: 12 * H });
    assert.deepEqual(f.totalChange(run(6, 2, 2.5), run(0, 0, 0, 1, 2), 0), { diff: 0.5, x: 12 * H }, 'the first 3 hours count');
    assert.equal(f.totalChange(run(6, 0.5, 1, 9), run(0, 1, 2, 3, 4), 13 * H), null, 'nothing ahead to compare');
    assert.equal(f.totalChange(run(6, 0), undefined, 0), null);

    // What changed since the last look, 3 hours ago or more
    const wed = (o = {}) => [{ key: '2026-12-22', hi: 40, lo: 30, qpf: 1, snow: 9 }, { key: '2026-12-23', hi: 28, lo: 20, qpf: 0.3, snow: 3.4, snowy: true, ...o }];
    let seen = f.rememberDays([], wed(), 0);
    assert.equal(f.whatChanged(seen, wed({ snow: 9 }), '2026-12-22', 2 * H), null, 'the same visit');
    assert.deepEqual(f.whatChanged(seen, wed({ snow: 5.6, lo: 13 }), '2026-12-22', 10 * H), { what: 'snow', key: '2026-12-23', from: 3.4, to: 5.6, since: 0 });
    assert.equal(f.whatChanged(seen, wed({ lo: 13 }), '2026-12-22', 10 * H).what, 'lo');
    assert.equal(f.whatChanged(seen, wed({ snow: 4, hi: 30, qpf: 0.6 }), '2026-12-22', 10 * H), null, 'small changes, and the water in the snow');
    assert.equal(f.whatChanged(seen, wed({ snow: 9 }), '2026-12-23', 10 * H), null, 'today is under way');
    assert.equal(f.whatChanged(seen, wed({ snow: 9 }), '2026-12-22', 50 * H), null, 'too long ago');
    assert.equal(f.rememberDays(seen, wed(), H).length, 1);
    seen = f.rememberDays(seen, wed({ snow: 5 }), 4 * H);
    assert.equal(f.whatChanged(seen, wed({ snow: 9 }), '2026-12-22', 5 * H).from, 3.4, 'a reload keeps what it said');
    assert.equal(f.whatChanged(seen, wed({ snow: 9 }), '2026-12-22', 8 * H).from, 5);
    assert.equal(f.rememberDays(seen, wed(), 50 * H).length, 2, 'old ones go');

    // Odds: the largest even-or-better amount, else the smallest with one in five; nothing small
    const od2 = (rain, snow) => ({ times: [1, 2, 3], rain: { chance: rain }, ...(snow ? { snow: { chance: snow } } : {}) });
    assert.deepEqual([0, 0.02, 0.03, 0.52, 0.53, 0.97, 0.98, 1].map(p => f.percent(p)), ['Under 5%', 'Under 5%', '5%', '50%', '55%', '95%', 'Over 95%', 'Over 95%']);
    assert.deepEqual([f.percent(0, true), f.percent(1, true)], ['<5%', '>95%']);
    assert.equal(f.settled([0.1, 0.55, 0.6]), 2, 'not before the chance is what it says');
    assert.equal(f.settled([0.1, 0.597, 0.6]), 1);
    assert.deepEqual(f.oddsPick(od2({ 0.1: [0.5, 0.9, 0.95], 0.5: [0.1, 0.6, 0.62], 1: [0, 0.2, 0.4] })), { kind: 'rain', amount: 0.5, chance: 0.62, by: 2000 });
    assert.deepEqual(f.oddsPick(od2({ 0.1: [0, 0.4, 0.4], 0.25: [0, 0, 0.21], 1: [0, 0, 0.02] })), { kind: 'rain', amount: 0.25, chance: 0.21, by: 3000 });
    assert.equal(f.oddsPick(od2({ 0.1: [0.9, 0.9, 0.9], 0.25: [0, 0.1, 0.1] })), null, 'a tenth of an inch is not news');
    assert.equal(f.oddsPick(od2({ 0.5: [0.9, 0.9, 0.9] }, { 1: [0, 0.7, 0.8], 3: [0, 0.3, 0.55], 6: [0, 0, 0.1] })).amount, 3, 'snow goes first');
    assert.equal(f.oddsPick(null), null);
    const wd = ms => new Date(ms).toLocaleDateString('en-US', { weekday: 'long' }), hr = ms => new Date(ms).getHours();
    assert.deepEqual([2, 8, 14, 18, 23].map(h => f.dayPart(start + h * H, wd, hr)),
        ['Sunday night', 'Monday morning', 'Monday afternoon', 'Monday evening', 'Monday night'], 'the small hours are the night before');

    // A rainy day with a trace of snow is a rainy day
    const mixed = f.nbmDays([{ date: '2026-12-18', hi: 49, lo: 43, pop_day: 90, qpf: 0.8, snow: 0.2, ptype: 'rain', wind: 5, gust: 9, cloud: 90, hi_range: [46, 52] },
        { date: '2026-12-19', hi: 33, lo: 25, pop_day: 90, qpf: 0.4, snow: 4, ptype: 'snow', wind: 5, gust: 9, cloud: 90 }]);
    assert.deepEqual(mixed.map(d => [d.snowy, d.cond.key, d.hiRange]), [[false, 'rain', [46, 52]], [true, 'snow', null]]);

    // An amount the forecast does not give yet is not a dry day: no change to or from it
    const last = o => f.nbmDays([{ date: '2027-01-01', hi: 47, lo: 39, pop_day: 8, cloud: 49, ptype: null, ...o }]);
    assert.deepEqual([last({ qpf: null, snow: null })[0].qpf, last({})[0].snow, last({ qpf: 0 })[0].qpf], [null, null, 0]);
    const amounts = [last({ qpf: null, snow: null }), last({ qpf: 0.6, snow: 3 })], change = (a, b) => f.whatChanged(f.rememberDays([], a, 0), b, '2026-12-22', 7 * H);
    assert.equal(change(...amounts), null);
    assert.equal(change(...amounts.reverse()), null);
    assert.equal(change(last({ qpf: 0 }), last({ qpf: 0.6 })).what, 'rain');

    // The next hour from the radar
    const T = 1790000000, nc = (rain, snow) => ({ time: T, rain, ...(snow ? { snow } : {}) });
    assert.equal(f.nextHour(nc(null), T * 1000), '');
    assert.equal(f.nextHour(nc({ start: T + 720, end: T + 1920, peak: 'heavy' }), T * 1000), 'Heavy rain starting in 12 min, for about 20 min');
    assert.equal(f.nextHour(nc({ start: T + 720, end: null, peak: 'moderate' }), (T + 120) * 1000), 'Rain starting in 10 min', 'counts from now, not the scan');
    assert.equal(f.nextHour(nc({ start: null, end: T + 1500, peak: 'light' }), T * 1000), 'Light rain ending in 25 min');
    assert.equal(f.nextHour(nc({ start: null, end: null, peak: 'moderate' }, [true]), T * 1000), 'Snow for the next hour');
    assert.equal(f.nextHour(nc({ start: T + 120, end: T + 600, peak: 'light' }), (T + 180) * 1000), 'Light rain ending in 7 min', 'a start already past is now');
    const two = { ...nc({ start: T + 4800, end: null, peak: 'moderate' }), dbz: Array(121).fill(-32) };
    assert.equal(f.nextHour(two, T * 1000), 'Rain starting in 1 h 20 min');
    assert.equal(f.nextHour({ ...two, rain: { start: null, end: null, peak: 'heavy' } }, T * 1000), 'Heavy rain for the next 2 hours');
    assert.equal(f.nextHour({ ...two, rain: { start: T + 600, end: T + 600 + 3900, peak: 'light' } }, T * 1000), 'Light rain starting in 10 min, for about 1 h 5 min');

    const winter = rain => ({ ...nc(rain), dbz: Array(121).fill(-32) });
    assert.equal(f.nextHour(winter({ start: T + 900, end: T + 4500, peak: 'heavy', kind: 'snow', rate: 3.05 }), T * 1000),
        'Heavy snow starting in 15 min, for about 1 h, up to 1.2 in an hour');
    assert.equal(f.nextHour(winter({ start: null, end: T + 1200, peak: 'light', kind: 'freezing rain', rate: 1 }), T * 1000),
        'Light freezing rain ending in 20 min', 'no snow depth for ice');
    for (const [at, want] of [[{ start: null, end: T + 1200 }, 'Light rain'], [{ start: T + 600, end: T + 1200 }, 'Light rain starting in 10 min'], [{ start: null, end: null }, 'Light rain for the next 2 hours']]) {
        assert.equal(f.nextHour({ ...two, rain: { ...at, peak: 'light' } }, T * 1000, undefined, true), want, 'a pause in a storm is not its end');
    }
    assert.equal(f.nextHour(winter({ start: null, end: null, peak: 'moderate', kind: 'snow', rate: 1.5 }), T * 1000, i => `${(i * 2.54).toFixed(1)} cm`),
        'Snow for the next 2 hours, up to 1.5 cm an hour', 'depth in the page\'s units');
    assert.equal(f.rateClass(1.5, 'snow'), 'moderate');
    assert.equal(f.rateClass(1.5, 'rain'), 'light');
    assert.equal(f.rateClass(0.2, 'rain'), null);

    // The days ahead in one sentence
    const od = (pops, snow = 0) => pops.map((pop, i) => ({ key: `d${i}`, t: i, pop, snow }));
    const nm = d => ['Today', 'Friday', 'Saturday', 'Sunday', 'Oct 8'][d.t];
    assert.equal(f.outlook(od([90, 10, 65, 30, 5]), 'd0', nm), 'Rain likely Saturday (65%)', 'today is left out');
    assert.equal(f.outlook(od([0, 10, 37, 5, 5]), 'd0', nm), 'Chance of rain Saturday, 37%');
    assert.equal(f.outlook(od([0, 22, 5, 5, 5]), 'd0', nm), 'Slight chance of rain Friday, 22%');
    assert.equal(f.outlook(od([0, 10, 5, 15, 5]), 'd0', nm), 'No rain expected through Oct 8');
    assert.equal(f.outlook(od([0, 10, 5, 15, 5]), 'd0', nm, true), 'Dry after that through Oct 8');
    assert.equal(f.outlook(od([0, 70, 5, 15, 5], 2), 'd0', nm), 'Snow likely Friday (70%)');
    assert.equal(f.outlook(od([0, 10]), 'd0', nm), '', 'too few days to call it dry');

    // Days: local days, most severe daytime condition, short trailing day dropped
    const rows = Array.from({ length: 30 }, (_, i) => row(i, { tmp: 50 + i, qpf: i === 14 ? 0.2 : 0 }));
    const days = f.dailyRows(rows);
    assert.equal(days.length, 1, 'a 6-hour second day is dropped');
    assert.deepEqual([days[0].lo, days[0].hi, days[0].hours], [50, 73, 24]);
    assert.equal(days[0].cond.key, 'rain');

    // Sun: NYC noon EDT is day, midnight is night
    assert.ok(f.sunAltitude(Date.parse('2026-09-28T16:00:00Z'), 40.7, -74) > 30);
    assert.ok(f.sunAltitude(Date.parse('2026-09-28T04:00:00Z'), 40.7, -74) < -30);

    // Monotone curve never overshoots a flat stretch
    const path = f.monotonePath([[0, 10], [1, 20], [2, 20], [3, 5]]);
    const ys = [...path.matchAll(/,(-?[\d.]+)/g)].map(m => Number(m[1]));
    assert.ok(Math.max(...ys) <= 20 && Math.min(...ys) >= 5, 'control points stay within the data');

    assert.equal(f.tempColor(-60), 'rgb(255,255,255)');
    assert.equal(f.tempColor(32), 'rgb(94,198,242)');
    assert.equal(f.compass(225), 'SW');
    // Sun times: NYC 2026-09-28, reference sunrise 6:48, sunset 6:43 PM EDT (within ~3 min)
    const st = f.sunTimes(Date.parse('2026-09-28T16:00:00Z'), 40.71, -74.0);
    assert.ok(Math.abs(st.rise - Date.parse('2026-09-28T10:48:00Z')) < 4 * 60000, `sunrise ${new Date(st.rise).toISOString()}`);
    assert.ok(Math.abs(st.set - Date.parse('2026-09-28T22:43:00Z')) < 4 * 60000, `sunset ${new Date(st.set).toISOString()}`);
    const noon = f.sunPosition(Date.parse('2026-09-28T16:53:00Z'), 40.71, -74.0);
    assert.ok(Math.abs(noon.az - 180) < 3, `solar noon azimuth ${noon.az}`);

    // Moon: full moon 2026-09-26 16:49 UTC; new moon 2026-10-10 15:50 UTC
    assert.ok(f.moonPhase(Date.parse('2026-09-26T16:49:00Z')).illum > 0.99);
    assert.ok(Math.abs(f.nextMoon(Date.parse('2026-09-28T00:00:00Z'), 0) - Date.parse('2026-10-10T15:50:00Z')) < 18 * 3600000);

    // Comfort
    assert.ok(Math.abs(f.feelsLike(20, 5, 20) - 4) < 1.5, 'wind chill 20°F at 20 mph ~4°F');
    assert.ok(Math.abs(f.feelsLike(95, 75, 5) - 108) < 2, 'heat index 95°F at ~52% humidity ~108°F (NWS table)');
    assert.ok(Math.abs(f.humidity(70, 70) - 100) < 0.1);

    // Holidays: Thanksgiving 2026 is Nov 26; a Halloween moment from covering hours
    assert.equal(new Date(f.holidays(2026).find(h => h.name === 'Thanksgiving').window[0]).getDate(), 26);
    const hw = Date.parse('2026-10-31T21:00:00Z');   // 5 PM EDT
    const hrows = Array.from({ length: 4 }, (_, i) => ({ t: hw + i * H, tmp: 55 + i, cloud: 10, qpf: 0, dbz: -10, snowy: false }));
    const m = f.moments(hrows, hw - 86400000);
    assert.equal(m.length, 1);
    assert.equal(m[0].text, '55–57°, clear');
    // NBM days: local noon, likely-and-measurable precipitation sets the condition
    assert.deepEqual([{ hi: 0 }, { hi: 32, ptype: 'ice' }, { hi: 40 }, { hi: null }].map(d => f.nbmDays([{ date: '2026-12-23', lo: -9, pop_day: 36, qpf: 0, snow: 0, ptype: null, ...d }])[0].snowy), [true, false, false, false], 'a chance on a day that never thaws is of snow');
    const nd = f.nbmDays([{ date: '2026-10-04', hi: 71, lo: 62, pop_day: 37, qpf: 0.65, ptype: 'rain', cloud: 77 },
        { date: '2026-10-05', hi: 69, lo: null, pop_day: 20, qpf: 0.25, ptype: 'rain', cloud: 54 }]);
    assert.equal(new Date(nd[0].t).getHours(), 12);
    assert.equal(nd[0].key, '2026-10-4');
    assert.equal(nd[0].cond.key, 'rain');
    assert.equal(nd[1].cond.key, 'partly', 'a 20% chance does not make a rain day');
    const td = f.nbmDays([[40, 'rain'], [39, null], [80, 'snow']].map(([thunder, ptype]) => ({ date: '2026-10-04', hi: 71, lo: 62, pop_day: 37, qpf: 0.65, ptype, cloud: 77, thunder })));
    assert.deepEqual(td.map(d => d.cond.key), ['storm', 'rain', 'snow']);
    assert.equal(f.nbmDays(Array(5).fill({ date: '2026-10-04', pop_day: 37, qpf: 0.65, ptype: 'rain', thunder: 60 })).map(d => d.cond.key).join(), 'storm,storm,storm,storm,rain', 'too far off for a picture');

    // Twilight: each crossing is where the sun's altitude equals the target, in order through the day
    const day0 = Date.parse('2026-09-28T16:00:00Z');
    const cross = [-18, -12, -6, -0.833, 6].map(h => [h, f.sunCross(day0, 40.71, -74.0, h)]);
    for (const [h, c] of cross) {
        for (const t of [c.up, c.down]) assert.ok(Math.abs(f.sunAltitude(t, 40.71, -74.0) - h) < 0.05, `altitude at ${h}`);
    }
    const ups = cross.map(([, c]) => c.up), downs = cross.map(([, c]) => c.down);
    assert.ok(ups.every((t, i) => !i || t > ups[i - 1]) && downs.every((t, i) => !i || t < downs[i - 1]), 'twilights in order');
    // Sunrise from sunCross matches sunTimes (checked above against the published 6:48 AM)
    assert.ok(Math.abs(cross[3][1].up - st.rise) < 60000);
    const noonT = f.solarNoon(day0, 40.71, -74.0);
    assert.ok(Math.abs(noonT.t - (st.rise + st.set) / 2) < 6 * 60000, 'solar noon midway between rise and set');

    // Moon: opposite the sun (within a degree or two) at the 2026-09-26 16:49 UTC full moon
    const mp = f.moonPosition(Date.parse('2026-09-26T16:49:00Z'));
    const elong = Math.abs((((mp.lon - mp.sunLon) % 360) + 360) % 360 - 180);   // 0 at exactly opposite
    assert.ok(elong < 2, `full moon elongation off by ${elong.toFixed(2)} degrees`);
    const mt = f.moonTimes(Date.parse('2026-09-28T16:00:00Z'), 40.71, -74.0);
    assert.ok(mt.rise && mt.set, 'moon rises and sets on an ordinary day');
    // DST days (run with TZ=America/New_York): the 23h day ends before the Mar 9 00:42 EDT moonrise,
    // the 25h day keeps its last hour for the 23:14 EST one
    if (new Date(2026, 2, 8, 12).getTimezoneOffset() === 240) {
        assert.equal(f.moonTimes(new Date(2026, 2, 8, 12).getTime(), 40.71, -74.0).rise, null);
        const nov = f.moonTimes(new Date(2026, 10, 1, 12).getTime(), 40.71, -74.0).rise;
        assert.ok(nov && new Date(nov).getDate() === 1 && new Date(nov).getHours() === 23, 'Nov 1 moonrise in its last hour');
    }
    assert.deepEqual(f.nextPhases(Date.parse('2026-09-28T00:00:00Z')).map(p => p.name), ['Last quarter', 'New moon', 'First quarter', 'Full moon']);

    // UV estimate: clear summer noon ~11, overcast cuts it, night is 0
    assert.ok(Math.abs(f.uvIndex(72, 0) - 11.1) < 0.3);
    assert.ok(f.uvIndex(72, 100) < f.uvIndex(72, 0) * 0.45);
    assert.equal(f.uvIndex(-5, 0), 0);
    assert.equal(f.uvCategory(6.4), 'High');

    // Units
    const u = await import('./js/units.js');
    const C = u.parseUnits('{"temp":"C","wind":"kmh","precip":"mm","clock":"24","bogus":1}');
    assert.deepEqual(C, { temp: 'C', wind: 'kmh', precip: 'mm', clock: '24' });
    assert.deepEqual(u.parseUnits('{"temp":"K"}'), u.DEFAULT_UNITS, 'unknown values fall back');
    assert.deepEqual(u.parseUnits('not json'), u.DEFAULT_UNITS);
    assert.equal(u.deg(212, C), '100°');
    assert.equal(u.deg(null, C), '--');
    assert.equal(u.wind(10, C), '16 km/h');
    assert.equal(u.wind(10, { ...C, wind: 'kts' }), '9 kt');
    assert.equal(u.precip(1, C), '25 mm');
    assert.equal(u.precip(2, C, true), '5.1 cm');
    assert.equal(u.precip(0.254, u.DEFAULT_UNITS), '0.25"');
    assert.equal(u.clock(Date.parse('2026-09-28T19:05:00Z'), C), '15:05');
    assert.equal(u.clock(Date.parse('2026-09-28T19:05:00Z'), u.DEFAULT_UNITS, false), '3PM');
    assert.equal(u.hourText(Date.parse('2026-09-28T19:05:00Z'), u.DEFAULT_UNITS), '3 PM');
    assert.equal(u.hourText(Date.parse('2026-09-28T19:05:00Z'), C), '15:00');
    assert.equal(u.hourText(Date.parse('2026-09-28T19:05:00Z'), u.DEFAULT_UNITS, 'America/Los_Angeles'), '12 PM');
    assert.equal(u.span('57°', '59°'), '57–59°');
    assert.equal(u.span('5 mph', '8 mph'), '5–8 mph');
    assert.equal(u.span('0.10"', '0.25"'), '0.10–0.25"');
    assert.equal(u.span('58°', '58°'), '58°');
    // Signal layout: ramp, quantiles, the spiral
    const sg = await import('./js/signal.js');
    assert.match(sg.rampColor(63), /^oklch\(/);
    assert.equal(sg.rampColor(-100), sg.rampColor(-10));
    assert.equal(sg.rampColor(200), sg.rampColor(110));
    assert.equal(sg.rampColor(NaN), sg.rampColor(-10));
    const qrow = { y: 60, p10: 56, p25: 58, p75: 62, p90: 64 };
    assert.equal(sg.quantile(qrow, 0.1), 56);
    assert.equal(sg.quantile(qrow, 0.5), 60);
    assert.equal(sg.quantile(qrow, 0.9), 64);
    assert.equal(sg.quantile(qrow, 0.2), 56 + 2 * (0.1 / 0.15));
    assert.equal(sg.valueAt([{ t: 0, v: 1 }, { t: 10, v: 3 }], 5), 2);
    assert.equal(sg.valueAt([{ t: 0, v: 1 }, { t: 10, v: 3 }], 11), null);
    assert.equal(sg.valueAt([{ t: 0, v: 1 }, { t: 4 * H, v: 3 }], H), null);   // across a gap
    {
        const now = Date.parse('2026-09-28T19:15:00Z');
        const h0 = Math.floor(now / H) * H;
        const past = Array.from({ length: 25 }, (_, i) => ({ t: h0 - 24 * H + i * H, tmp: 60 + (i % 3), precip: i === 2 ? 0.1 : i === 5 ? 0 : null }));
        const future = Array.from({ length: 26 }, (_, i) => ({ t: h0 + i * H, tmp: 55 + i / 2, qpf: i === 3 ? 0.02 : 0, wind: 10, dir: 270, cloud: i === 1 ? 50 : 0 }));
        const sp = sg.spiral({ past, future, now, nowTemp: 63, nights: [[now + 3 * H, now + 15 * H]] });
        assert.equal(sp.segs.length, 192);
        assert.ok(sp.segs[0].observed && !sp.segs[96].observed);
        assert.equal(sp.segs[96].tmp, 63);                       // the join shows the analysis value
        assert.equal(sp.segs[0].tmp, 60);                        // the lap's first minutes take the first observation
        assert.equal(sp.now.x, '260.0');                         // now sits at the top
        assert.equal(sp.rain.length, 2);                         // one drop per wet hour
        assert.ok(sp.rain[0].t < now && sp.rain[1].t > now);
        // an hour each (the lap cuts the first past hour and the last forecast one), dark by the nights
        assert.equal(sp.hours.filter(h => h.observed).length, 25);
        assert.equal(sp.hours.filter(h => !h.observed).length, 25);
        assert.equal(sp.hours.filter(h => h.night).length, 12);
        assert.deepEqual(sp.hours.filter(h => h.bar).map(h => h.t), [h0 + H]);   // a cloud bar where it is cloudy
        assert.equal(sp.nights.length, 1);                      // one piece per dark spell, whole hours
        // night from the clock: no history still shows it on the past lap, and it runs through the join at now
        const noHist = sg.spiral({ past: [], future, now: h0 + 0.95 * H, nowTemp: 63, nights: [[h0 - 3 * H, h0 + 5 * H]] });
        assert.deepEqual(noHist.nights.map(n => [+n.sa.toFixed(2), +n.sb.toFixed(2)]), [[20.05, 24], [24, 28.05]]);
        // the inner lap's shapes stay between the laps up to s = 24 (none reaches the disk's edge)
        const radii = d => d.replace(/[MZ]/g, '').split('L').map(q => { const [x, y] = q.split(',').map(Number); return Math.hypot(x - 260, y - 260); });
        const edgeTest = sg.spiral({ past: past.map(h => ({ ...h, cloud: 30 })), future, now, nowTemp: 63, nights: [[now - 2 * H, now + 30 * H]] });
        for (const d of [edgeTest.skies[0].d, edgeTest.hours.find(h => h.observed && h.t === h0).bar, edgeTest.hours.find(h => h.observed && h.t === h0).d]) {
            assert.ok(Math.max(...radii(d)) < 230, Math.max(...radii(d)));
        }
        assert.equal(sp.table.pastRain, 0.1);
        assert.equal(sp.table.pastLow, 60);
        assert.equal(sp.table.nextLow, 55);
        assert.ok(Math.abs(sp.table.nextRain - 0.02) < 1e-9);
        assert.equal(sp.table.nextHigh, 67);                     // the hour starting 24 h out still counts
        assert.equal(sp.table.nextLowAt, h0);
        assert.equal(sp.hours.filter(h => h.arrow).length, 25);   // wind on every forecast hour (none observed here)
        assert.equal(sp.caps.length, 2);
        assert.equal(sp.caps[0].x, '260.0');                     // both ends sit at the top
        // the current hour's report not in yet: the lap still reaches now, no gap
        const gap = past.map((h, i) => (i === past.length - 1 ? { ...h, tmp: null } : h));
        const sp2 = sg.spiral({ past: gap, future, now, nowTemp: 63 });
        assert.ok(sp2.segs.slice(88, 96).every(x => x.tmp != null));
        assert.ok(Math.abs(sp2.segs[95].tmp - 63) < 1);
        // a pointer on the outer lap just clockwise of the top reads as just after now
        const t = sg.spiralTimeAt(260 + 5, 260 - (120 + 25 / 48 * 100), now);
        assert.ok(t > now && t < now + 2 * H, 'outer lap is the future');
        const tp = sg.spiralTimeAt(260 + 5, 260 - (120 + 1 / 48 * 100), now);
        assert.ok(tp < now - 20 * H, 'inner lap is the past');
    }
    // The hero's color field: green through 65-75 °F on both themes, the cold end for no reading
    assert.ok(sg.fieldHue(65) > 140 && sg.fieldHue(75) > 130 && sg.fieldHue(85) < 70);
    assert.equal(sg.fieldHue(NaN), 290);
    assert.match(sg.fieldColor(70, false), /^oklch\(0\.84 /);
    assert.match(sg.fieldColor(70, true), /^oklch\(0\.45 /);
    // Place time zones
    const z = await import('./js/zone.js');
    const LA = 'America/Los_Angeles', NY = 'America/New_York';
    const t0 = Date.parse('2026-09-29T03:30:00Z');             // 11:30 PM EDT Sep 28, 8:30 PM PDT Sep 28
    assert.equal(z.day(t0, NY), '2026-09-28');
    assert.equal(z.day(Date.parse('2026-09-29T05:30:00Z'), NY), '2026-09-29');
    assert.equal(z.day(Date.parse('2026-09-29T05:30:00Z'), LA), '2026-09-28');
    assert.equal(z.hour(t0, LA), 20);
    assert.equal(z.midnight(t0, LA), Date.parse('2026-09-28T07:00:00Z'));
    assert.equal(z.noon(t0, LA), Date.parse('2026-09-28T19:00:00Z'));
    // across the November change the day is 25 hours and the midnights still land on 00:00
    const ms = z.midnights(Date.parse('2026-10-31T12:00:00Z'), Date.parse('2026-11-03T12:00:00Z'), LA);
    assert.deepEqual(ms.map(m => z.hour(m, LA)), [0, 0, 0]);
    assert.equal(ms[1] - ms[0], 25 * H);
    assert.equal(z.format(t0, { weekday: 'short' }, LA), 'Mon');
    assert.equal(u.clock(t0, u.DEFAULT_UNITS, true, LA), '8:30 PM');
    assert.equal(z.tag(t0, 'America/New_York'), '');         // the test runs in New York time
    assert.equal(z.tag(t0, LA), ' PDT');
    // sun searches run over the place's day whatever the device's zone (run this file under TZ=Asia/Tokyo too)
    const la = { lat: 34.05, lon: -118.24 };
    const sc = f.sunCross(z.noon(t0, LA), la.lat, la.lon, -0.833, LA);
    assert.ok(sc.up < sc.down, 'sunrise before sunset');
    assert.equal(z.day(sc.up, LA), '2026-09-28');
    assert.equal(z.hour(sc.down, LA), 18);                    // sunset 6:4x PM PDT
    assert.equal(z.day(f.sunTimes(z.noon(t0, LA), la.lat, la.lon, LA).set, LA), '2026-09-28');
    const MM = { ...u.DEFAULT_UNITS, precip: 'mm' };
    assert.equal(u.precip(0.01, MM), '<1 mm');
    assert.equal(u.precip(0.1, MM), '3 mm');
    assert.equal(u.span('-5°', '-3°'), '-5 to -3°');
    assert.equal(u.span('57°', '59°'), '57–59°');
    // Everyday odds: a freeze only where it thaws by day, nothing under 5%, NOAA's ice in joined windows
    const T0 = 1797900000, day = (key, hi, freeze, before) => ({ key, hi, freeze, before });
    const every = { gusts: [{ start: T0, chance: { 40: 0.02, 50: 0 } }, { start: T0 + 86400, chance: { 40: 0.6, 50: 0.1 } }],
        ice: [{ start: T0, end: T0 + 21600, pct: 8 }, { start: T0 + 21600, end: T0 + 43200, pct: 30 }, { start: T0 + 43200, end: T0 + 64800, pct: 22 }], to_snow: T0 + 7200 };
    assert.deepEqual(f.likely([day('a', 45, 35), day('b', 38, 98, 45), day('c', 30, 98, 38)], every, T0 * 1000), [
        { key: 'freeze', rows: [{ key: 'a', chance: 0.35 }, { key: 'b', chance: 0.98 }] },
        { key: 'gust', mph: 40, rows: [{ start: (T0 + 86400) * 1000, end: (T0 + 172800) * 1000, chance: 0.6 }] },
        { key: 'gust', mph: 50, rows: [{ start: (T0 + 86400) * 1000, end: (T0 + 172800) * 1000, chance: 0.1 }] },
        { key: 'ice', rows: [{ start: (T0 + 21600) * 1000, end: (T0 + 64800) * 1000, possible: true }] },
        { key: 'to_snow', rows: [{ at: (T0 + 7200) * 1000 }] }]);
    assert.deepEqual(f.likely([day('a', 30, 98, 33), day('b', 60, 2, 30), day('c', 60, null, 60)], null, T0 * 1000), []);
    assert.deepEqual(f.likely([], { ...every, gusts: [] }, (T0 + 90000) * 1000), [], 'over');
    // Thunderstorms: the three likeliest windows in order, to 5%; SPC's hail and wind as they come
    const win = (k, chance) => ({ start: T0 + k * 21600, end: T0 + (k + 1) * 21600, chance });
    const slot = (k, chance) => ({ start: win(k).start * 1000, end: win(k).end * 1000, chance });
    assert.deepEqual(f.likely([], { thunder: [win(-1, 90), win(0, 7), win(1, 42), win(2, 13), win(4, 29), win(5, 11), win(8, 70)],
        severe: [{ hazard: 'wind', level: 15, chance: 40, start: T0, end: T0 + 9000 }, { hazard: 'hail', level: 5, chance: 5, start: T0, end: T0 }] }, T0 * 1000), [
        { key: 'thunder', rows: [slot(1, 0.4), slot(2, 0.15), slot(4, 0.3)] },
        { key: 'wind', rows: [{ start: T0 * 1000, end: (T0 + 9000) * 1000, chance: 0.4, high: true }] }]);
    const M10 = { precip: 'mm' }, IN = { precip: 'in' };
    assert.deepEqual([u.near(10, IN), u.near(10, M10), u.near(25, M10), Math.round(u.distance(19.3, IN)), u.distanceUnit(M10)], ['10 mi', '15 km', '40 km', 12, 'km']);

    // The storm: noon UTC on a Tuesday, whole hours from it
    const N = Date.parse('2026-12-22T12:00:00Z'), hr0 = k => N / 1000 + 3600 * k;
    const words = un => ({
        rain: (v, low) => u.stormRain(v, un, low), snow: v => u.stormSnow(v, un), span: u.span, hour: t => u.hourText(t, un, 'UTC'),
        day: t => z.format(t, { weekday: 'short' }, 'UTC'),
        part: t => f.dayPart(t, x => z.format(x, { weekday: 'short' }, 'UTC'), x => z.hour(x, 'UTC')),
    });
    const US = u.DEFAULT_UNITS, EU = { ...US, precip: 'mm', clock: '24' };
    const cells = (s, un = US, now = N + 10 * 60000) => f.stormCells({ time: hr0(0), ...s }, now, words(un)).map(c => c.join(' | '));
    const on = { state: 'on', so: 0.62, come: [0.08, 0.31, 0.8], ends: [hr0(5), hr0(11)], heavy: hr0(4) };
    assert.deepEqual(cells(on), ['So far | 0.6" | to 12 PM', 'To come | 0.3" | 0.1\u20130.8"', 'Heaviest | 4\u20137 PM', 'Ends | 5\u201311 PM']);
    assert.deepEqual(cells(on, EU), ['So far | 16 mm | to 12:00', 'To come | 8 mm | 2\u201320 mm', 'Heaviest | 16:00\u201319:00', 'Ends | 17:00\u201323:00']);
    assert.deepEqual(cells({ ...on, state: 'soon', so: 0, starts: [hr0(3), hr0(6)], heavy: 'now' }), ['Starts | 3\u20136 PM', 'To come | 0.3" | 0.1\u20130.8"', 'Heaviest | Now', 'Ends | 5\u201311 PM']);
    assert.deepEqual(cells({ ...on, so: 0.04, come: [0, 0.02, 0.24], heavy: undefined, ends: [hr0(0), hr0(8)] }), ['So far | <0.1" | to 12 PM', 'To come | <0.1" | up to 0.25"', 'Ends | By 8 PM']);
    const ends = (a, b) => cells({ ...on, heavy: undefined, ends: [hr0(a), hr0(b)] }).at(-1).slice(7);
    assert.deepEqual([[10, 18], [20, 26], [26, 30], [9, 25], [30, 40], [33, 47], [30, 55], [0, 26]].map(w => ends(...w)),
        ['10 PM\u20136 AM', 'Wed 8 AM\u20132 PM', 'Wed 2\u20136 PM', 'Tue night\u2013Wed afternoon', 'Wed 6 PM\u2013Thu 4 AM', 'Wed night\u2013Thu morning', 'After Wed 6 PM', 'By Wed 2 PM']);
    assert.equal(ends(11, 24), 'Tue night\u2013Wed afternoon', '11 PM to noon is not 11\u201312');
    assert.deepEqual(cells({ ...on, state: 'soon', heavy: hr0(-1) }).filter(c => c.startsWith('Heav')), [], 'nothing has fallen yet');
    assert.equal(cells({ ...on, come: [0, 0.02, 0.05] })[1], 'To come | <0.1" | false');
    assert.equal(cells({ ...on, heavy: undefined, ends: [hr0(0), hr0(50)] }).length, 2, 'now or in two days says nothing');
    assert.equal(cells(on, US, N + 4 * H + 60000).length, 0, 'old news');
    assert.deepEqual(cells(on, US, N + 3 * H).at(-1), 'Ends | 5\u201311 PM');
    assert.deepEqual(cells({ state: 'over', so: 0.7, come: [0, 0, 0.1] }), ['Fell | 0.7"']);
    // mostly snow: no liquid beside it; some snow in it: the liquid is not all rain
    const white = { ...on, snow: { so: [2, 5], total: [4, 9], mostly: true } };
    assert.deepEqual(cells(white), ['Snow so far | 2\u20135" | to 12 PM', 'Snow total | 4\u20139"', 'Ends | 5\u201311 PM']);
    assert.deepEqual(cells(white, EU).slice(0, 2), ['Snow so far | 5\u201313 cm | to 12:00', 'Snow total | 10\u201323 cm']);
    assert.deepEqual(cells({ ...white, state: 'over' }), ['Snow fell | 2\u20135"']);
    assert.deepEqual(cells({ ...on, snow: { so: null, total: [0, 3], mostly: false } }),
        ['Rain and melted snow so far | 0.6" | to 12 PM', 'To come | 0.3" | 0.1\u20130.8"', 'Snow total | Up to 3"', 'Heaviest | 4\u20137 PM', 'Ends | 5\u201311 PM']);
    assert.deepEqual([f.stormCells(null, N), f.stormCells(undefined, N)], [[], []]);
    assert.deepEqual([0.04, 0.1, 0.33, 0.5, 0.54, 1.26].map(v => u.stormRain(v, US)), ['<0.1"', '0.1"', '0.35"', '0.5"', '0.5"', '1.3"']);
    console.log('Forecast checks passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
