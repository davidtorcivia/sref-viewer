# Run: python3 test_members.py (needs ecCodes, no network)
# The learned ranges on made-up weather whose errors are known, and the member store's round trip.
import json
import os
import tempfile
import time

os.environ['MEMBERS_DIR'] = tempfile.mkdtemp()
os.environ['CALIBRATION_FILE'] = os.path.join(os.environ['MEMBERS_DIR'], 'c.npz')

import numpy as np

import calibrate as C
import members as M
from grib import grid_ij

rng = np.random.default_rng(1)

# ---- Temperature: a place's constant error is found, and 80% ranges hold 80% where members' own would not
ny, nx = 20, 30
s = C.new_state(ny, nx)
wrong = np.where(np.arange(nx) < 15, 3.0, -1.0) * np.ones((ny, 1))     # too warm in the west, too cold in the east


def day(t, lead=24):
    truth = 50 + rng.normal(0, 10, (ny, nx))
    var = rng.uniform(0.2, 1, (ny, nx))                                # members agree far more than they should
    return truth + wrong + rng.normal(0, 2.5, (ny, nx)), var, truth


t0 = 1_790_000_000 // 10800 * 10800
for k in range(60):
    C.age(s, t0 + k * 86400)
    C.learn_smooth(s, 'tmp', t0 + k * 86400, 24, *day(t0))
b = C.bias(s, 'tmp', t0 // 3600 % 24)
# two weeks' memory against four forecasts' worth of doubt: about 14/18 of the error is taken off
assert abs(b[:, :15].mean() - 3 * 14 / 18) < 0.2 and abs(b[:, 15:].mean() + 14 / 18) < 0.2, (b[:, :15].mean(), b[:, 15:].mean())
held, raw = [], []
for k in range(40):
    mean, var, truth = day(t0)
    c, q = C.smooth_quantiles(s, 'tmp', t0, 24, mean, var)
    assert all((q[i] <= q[i + 1]).all() for i in range(4))
    held.append(np.mean((truth >= q[0]) & (truth <= q[4])))
    raw.append(np.mean(abs(truth - mean) < 1.28 * np.sqrt(var)))
assert 0.77 < np.mean(held) < 0.83 and np.mean(raw) < 0.45, (np.mean(held), np.mean(raw))
assert abs(C.track(s)['tmp']['inside'] - 0.8) < 0.05
# A given center carries the same width
c, q = C.smooth_quantiles(s, 'tmp', t0, 24, None, 0.5, center=70.0)
assert c == 70 and 5 < q[4] - q[0] < 9, q
assert min(C.smooth_quantiles(s, 'wnd', t0, 24, None, 0.5, center=1.0)[1]) == 0, 'no wind below calm'

# ---- Rain: chances and ranges from one table, in order, and as often right as they say
w = C.new_state(1, 1)
g = np.random.default_rng(2)


def storm(n=4000):
    m = g.uniform(0, 1.2, n)                                           # square root of inches
    return m, m * g.uniform(0, 0.8, n), np.maximum(0, m * 0.8 + g.normal(0, 0.2, n)) ** 2    # forecasts run a fifth too wet


assert C.wet_quantiles(w, 'total', 24, 0.7, 0.1) is None, 'nothing learned, nothing claimed'
for _ in range(30):
    C.learn_wet(w, 'total', 24, *storm())
m, sd, o = storm(3000)
q = np.array([C.wet_quantiles(w, 'total', 24, *x) for x in zip(m, sd)])
assert (np.diff(q, axis=1) >= 0).all() and q.min() >= 0
inside = np.mean((o >= q[:, 0] - 0.01) & (o <= q[:, 4] + 0.01))
assert 0.77 < inside < 0.86, inside
p = np.array([C.wet_chance(w, 'total', 24, *x, 0.5) for x in zip(m, sd)])
for lo, hi in ((0.1, 0.4), (0.4, 0.7), (0.7, 1)):
    k = (p >= lo) & (p < hi)
    assert abs(p[k].mean() - np.mean(o[k] >= 0.5)) < 0.08, (lo, p[k].mean(), np.mean(o[k] >= 0.5))
levels = [C.wet_chance(w, 'total', 24, 0.8, 0.2, a) for a in M.RAIN_IN]
assert levels == sorted(levels, reverse=True)

# ---- Memory: local errors fade over a gap, the spreads two days' worth, snow (no live truth) never
w['wet'][C.KINDS.index('snow')] += 1
w['err'] += 1
w['t'] = np.array(float(t0))
before = {k: v.copy() for k, v in w.items()}
C.age(w, t0 + 28 * 86400)
assert np.allclose(w['err'], before['err'] * np.exp(-2))
i, j = C.KINDS.index('total'), C.KINDS.index('snow')
assert np.allclose(w['wet'][i], before['wet'][i] * np.exp(-2 / 14), rtol=1e-5) and (w['wet'][j] == before['wet'][j]).all()

# ---- Saved and loaded; a damaged or differently shaped file is no calibration
path = os.path.join(M.DIR, 'x.npz')
C.save(path, w)
assert all((C.load(path)[k] == w[k]).all() for k in w)
np.savez(path, **{k: v for k, v in w.items() if k != 'z'})
assert C.load(path) is None
open(path, 'wb').write(b'PK\x03\x04 not a zip')
assert C.load(path) is None and C.load(path + '.none') is None
os.remove(path)

# ---- Grid math both ways, on both projections
grid = {'gridType': 'lambert', 'Nx': 200, 'Ny': 150, 'latitudeOfFirstGridPointInDegrees': 35.0, 'longitudeOfFirstGridPointInDegrees': 262.0,
        'LoVInDegrees': 262.5, 'LaDInDegrees': 38.5, 'Latin1InDegrees': 38.5, 'Latin2InDegrees': 38.5,
        'DxInMetres': 3000, 'DyInMetres': 3000, 'radius': 6371229}
merc = {**grid, 'gridType': 'mercator', 'latitudeOfFirstGridPointInDegrees': 18.07, 'longitudeOfFirstGridPointInDegrees': 198.47,
        'LaDInDegrees': 20.0, 'DxInMetres': 2500, 'DyInMetres': 2500}
for p in (grid, merc):
    ii, jj = np.meshgrid([0, 7, 199], [0, 80, 149])
    fi, fj = grid_ij(p, *M.lat_lon(p, ii, jj))
    assert abs(fi - ii).max() < 0.01 and abs(fj - jj).max() < 0.01, p['gridType']

# ---- The store: chunks overlap, so a point between two of them reads like any other
R, L, sy, sx = M.RUNS, len(M.LEADS), 75, 100                           # every 2nd cell of the grid
x, y, k, r = np.arange(sx), np.arange(sy)[:, None], np.arange(L)[:, None, None], np.arange(R)[:, None, None, None]
vals = np.zeros((len(M.VALS), R, L, sy, sx), np.int16)
real = {'tmp': 20 + 0.3 * x + 0.2 * y + k + r, 'wnd': 5 + 0.1 * x + 0 * k * r * y, 'qpf': 0.05 * (k + 1) * (1 + 0.1 * r) + 0 * x * y, 'sno': 0 * k * r * x * y,
        'gst': 20 + k + 0 * r * x * y}
for n, v in enumerate(M.VALS):
    vals[n] = np.round(np.broadcast_to(real[v], vals[n].shape) * M.SCALE[n])
vals[M.VALS.index('qpf'), M.NBM] = vals[M.VALS.index('sno'), M.NBM] = M.GONE
vals[:, 3] = M.GONE                                                    # a member that never arrived
bits = np.full((R, L, sy, sx), 2, np.uint8)
start = int(time.time()) // 21600 * 21600 - 6 * 3600
run = M.run_name(start)
M.write_store(M.store_path(*run, 'conus'), vals, bits, {'grid': grid, 'step': 2, 'members': [0, 1, 2, 4]})
for gi, gj in ((20, 30), (63, 63), (64.7, 63.3), (141, 99), (197, 147)):
    pt = M.read_point(*run, *(float(v) for v in M.lat_lon(grid, gi, gj)), 'conus')
    want = 20 + 0.3 * gi / 2 + 0.2 * gj / 2 + 5 + 2
    assert abs(pt['vals'][0, 2, 5] - want) < 0.06, (gi, gj, pt['vals'][0, 2, 5], want)
    assert np.isnan(pt['vals'][:, 3]).all() and (pt['bits'][0] == 2).all()
assert M.read_point(*run, 48.0, -98.0, 'conus') is None, 'off the grid'

# ---- One place's answers, as JSON
wet = C.new_state(1, 1)
for lead in M.LEADS:
    for kind in ('total', 'step'):
        C.learn_wet(wet, kind, lead, *storm(1500))
wet['wet'][C.KINDS.index('snow')] = wet['wet'][C.KINDS.index('total')]
M._state = wet
lat, lon = (float(v) for v in M.lat_lon(grid, 64.7, 63.3))
pt = M.point(*run, lat, lon, 'conus')
out = json.loads(json.dumps(M.plume(pt), allow_nan=False))
assert sorted(out['runs']) == ['M01', 'M02', 'M03', 'M05', 'NBM', 'RRFS'] and 'qpf' not in out['runs']['NBM']
b = out['best']['tmp']
assert len(b['mid']) == L and all(b['p10'][h] < b['p25'][h] < b['mid'][h] < b['p75'][h] < b['p90'][h] for h in range(L))
tot = out['best']['total']
assert tot['p90'] == sorted(tot['p90']) and tot['mid'] == sorted(tot['mid']), 'a running total never falls'
assert out['ptype']['rain'] == [1.0] * L and out['ptype']['snow'] == [0.0] * L

odds = M.odds(pt, start + 7 * 3600)
assert odds['from'] == start + 7 * 3600 and odds['times'][0] == start + 9 * 3600 and len(odds['times']) == L - 2
ch = odds['rain']['chance']
assert list(ch) == ['0.1', '0.25', '0.5', '1', '2', '3']
for a in ch.values():
    assert a == sorted(a) and all(0 <= v <= 1 for v in a), 'a chance only grows as the hours add up'
assert all(x >= y for a, b in zip(list(ch.values()), list(ch.values())[1:]) for x, y in zip(a, b)), 'more is never likelier'
assert odds['rain']['range'] == sorted(odds['rain']['range'])
assert M.odds(pt, start + 58 * 3600) is None, 'nothing left to say at the end of the run'

# ---- The blend: members half, NBM half, HRRR a quarter where it reaches; counted from any hour
q, z = M.VALS.index('qpf'), start + 7 * 3600
mix = {**pt, 'vals': pt['vals'].copy()}
mix['vals'][q, :5] = np.linspace(0.1, 2.0, L)                          # every member 0.1 in each 3 h
m, s = M.since(mix, 'rain', z)
assert np.isnan(m[:2]).all() and np.allclose(m[2:4] ** 2, (0.2 / 3, 0.1 + 0.2 / 3)) and np.allclose(s[2:], 0), 'no NBM: the members'
mix['vals'][q, M.NBM] = 4 * np.linspace(0.1, 2.0, L)
m, s = M.since(mix, 'rain', z)
assert np.allclose(m[2:], 1.5 * np.sqrt(0.1 * np.arange(1, L - 1) - 0.1 / 3)) and np.allclose(s[2:], m[2:] / 3)
new = {'start': start + 6 * 3600, 'hours': [1, 2, 3, 6, 9, 18], 'total': [0.5, 0.5, 0.5 + 0.2 / 3, 0.7, 0.8, 1.5]}
m3, _ = M.since(mix, 'rain', z, new)
near = lambda k: np.sqrt(0.1 * (k - 1) - 0.1 / 3)
assert np.isclose(m3[2], near(2) * (0.5 + 0.5 + 0.25)) and np.isclose(m3[7], 1.0 * near(7) + 0.25 * 1.0), 'three sources'
assert np.isclose(m3[9], near(9) + 0.25 * np.sqrt(1.0 + 0.2)), "past HRRR's end it goes on with the members"
assert np.allclose(M.since(mix, 'rain', z + 1800, new)[0][2:], M.since(mix, 'rain', z + 1800)[0][2:]), 'HRRR does not know that hour'
mix['vals'][q, M.NBM, 5:] = np.nan
m, s = M.since(mix, 'rain', z)
assert np.allclose(m[5:], near(np.arange(5, L))) and np.allclose(s[5:], 0), 'NBM cut short'
assert M.odds(pt, z, new)['rain']['chance'] != odds['rain']['chance'] or np.isnan(pt['vals'][q, M.NBM]).all()
pieces = np.full((len(M.VALS), R, L, 1, 2), M.GONE, np.int16)
pieces[q, M.NBM, 1::2, 0, 0] = 60
pieces[q, M.NBM, 1::2, 0, 1] = [60] * 4 + [M.GONE] + [60] * 5
M.add_up(pieces)
assert pieces[q, M.NBM, :, 0, 0].tolist() == [30 * k for k in range(1, L + 1)]
assert pieces[q, M.NBM, :8, 0, 1].tolist() == [30 * k for k in range(1, 9)] and (pieces[q, M.NBM, 8:, 0, 1] == M.GONE).all()

# ---- This hour's error, taken off the line for the ten hours either side
at = start + 9 * 3600
fixed, b0 = M.nudged(pt, (at, 4.0))['best']['tmp'], pt['best']['tmp']
off, k = b0['mid'] - fixed['mid'], M.LEADS.index(9)
assert np.allclose(off[[k - 1, k, k + 1, k + 2, k + 3, k + 4]], 4 * 0.9 * np.array([0.7, 1, 0.7, 0.4, 0.1, 0]))
wide = lambda b: b['q'][4] - b['q'][0]
assert np.isclose(wide(fixed)[k] / wide(b0)[k], np.sqrt(1 - 0.81)) and np.allclose(wide(fixed)[k + 4:], wide(b0)[k + 4:]) and M.nudged(pt, None) is pt

# ---- Where it learns the spread and the rain: US land, not the sea, Canada or Mexico
assert M.on_land(np.array([40.7, 39.0, 40.0, 55.0, 46.8, 25.8, 28.0]), np.array([-74.0, -98.0, -70.0, -100.0, -76.0, -80.3, -105.5])).tolist() == [True, True, False, False, False, True, False]
half = np.arange(4000).reshape(40, 100) % 2 == 0
g2 = np.random.default_rng(3)
f2, e2 = g2.normal(50, 5, half.shape), np.where(half, 4.0, 1.0) * g2.normal(0, 1, half.shape)
a, b = C.new_state(40, 100), C.new_state(40, 100)
C.learn_smooth(a, 'tmp', 0, 24, f2, f2 * 0 + 1, f2 + e2, where=half)
C.learn_smooth(b, 'tmp', 0, 24, f2, f2 * 0 + 1, f2 + e2)
assert a['reg'][0, 7, 0] == half.sum() and a['reg'][0, 7, 3] / a['reg'][0, 7, 0] > 1.5 * b['reg'][0, 7, 3] / b['reg'][0, 7, 0]
assert np.array_equal(a['err'], b['err']) and np.array_equal(a['cnt'], b['cnt']), 'the local error is learned everywhere'
# what a server learned before that keeps its local errors only
seed = C.load(M.SEED_FILE)
past = {k: v for k, v in C.new_state(3, 4).items() if k != 'land'}
past['err'] += 2
past['wet'] += 7
past['t'] = np.array(5.0)
C.save(M.STATE_FILE, past)
M._state = None
got = M.state()
assert got['err'].shape[2:] == (3, 4) and (got['err'] == 2).all() and float(got['t']) == 5 and np.array_equal(got['wet'], seed['wet'])
C.save(M.STATE_FILE, {**got, 'wet': past['wet']})
M._state = None
assert np.array_equal(M.state()['wet'], past['wet']), 'once'
os.remove(M.STATE_FILE)
M._state = wet

# ---- Housekeeping: old runs go, the learning copies and the outcomes they are scored on stay longer
day_ago, two, five = (M.run_name(start - h * 3600) for h in (12, 48, 120))
files = {n: os.path.join(M.DIR, n) for n in (
    f'{"".join(day_ago)}.conus.v2.bin', f'{"".join(two)}.conus.v2.bin', f'{"".join(two)}.coarse.v1.npz',
    f'{"".join(two)}.truth.v1.npz', f'{"".join(five)}.truth.v1.npz', f'{"".join(day_ago)}.conus.v1.bin')}
for f in files.values():
    open(f, 'wb').close()
    os.utime(f, (time.time() - 86400,) * 2)
M.prune(time.time())
assert [os.path.exists(f) for f in files.values()] == [True, False, True, True, False, False]
# Runs visitors asked for: only the last few stay, however many they ask for
for n in range(M.ASKED_KEPT + 3):
    f = M.store_path(*M.run_name(start - (100 + 6 * n) // 6 * 6 * 3600), 'conus')
    open(f, 'wb').close()
    os.utime(f, (time.time() - n,) * 2)
M.trim_asked(time.time())
old = [r for r in M.built() if time.time() - M.run_time(*r) > M.KEEP_H * 3600]
assert len(old) == M.ASKED_KEPT and M.built()[0] == run, old

# ---- Amounts over part of a run, as the day rows show them
day = M.amount(pt, 'rain', start + 12 * 3600, start + 36 * 3600)
assert len(day) == 3 and day == sorted(day)
assert M.amount(pt, 'rain', start - 6 * 3600, start + 18 * 3600) is None, 'the run began during the day'
totals = [M.amount(pt, 'rain', start, start + h * 3600) for h in M.LEADS]
assert np.allclose(totals, np.array([pt['best']['total']['q'][k] for k in (0, 2, 4)]).T, atol=0.006), 'the same totals as the chart'

# ---- Gusts, and rain turning to snow
g = M.gust_chance(pt, start + 3 * 3600)
assert 0 < g[50] < g[40] < 1 and M.gust_chance({**pt, 'lon': -110}, start + 3 * 3600)[40] > g[40]
assert M.gust_chance(pt, start + 45 * 3600) is None, 'the run ends before the day does'
assert M.turns_to_snow(pt, start) is None and np.nanmax(M.snow_share(pt)[0]) <= 0.3, 'every run says rain'
cold = {**pt, 'bits': pt['bits'].copy(), 'best': {**pt['best'], 'tmp': {'mid': np.linspace(40, 21, L)}}}
cold['bits'][:, 5:] = 1                                                # snow from hour 18
assert M.turns_to_snow(cold, start) == start + 16.5 * 3600
assert M.turns_to_snow(cold, start + 17 * 3600) is None, 'already turned'
cold['bits'][:3, 4:6] = 0
assert M.turns_to_snow(cold, start) is None, 'too few runs have anything falling'
assert M.amount(pt, 'rain', start + 48 * 3600, start + 72 * 3600) is None, 'past the end of the run'

# ---- Fetching through failures: a dropped line is waited out, a member with a hole is done without
small = {**grid, 'Nx': 40, 'Ny': 30}
tries, down = {}, set()


def hour(date, cycle, dom, r, fh):
    tries[r, fh] = tries.get((r, fh), 0) + 1
    if (r, fh) in down or down == {'all'} and sum(tries.values()) < 60:
        raise OSError('down')
    a = np.full((30, 40), 50.0, np.float32)
    amounts = {'qpf': a * 0 + 0.06, 'sno': a * 0} if fh % 6 == 0 else {}
    return {'tmp': a, 'wnd': a / 10, **amounts} if r == M.NBM else {'tmp': a, 'wnd': a / 10, 'gst': a / 5, 'qpf': a * 0 + fh / 100, 'sno': a * 0}, None if r == M.NBM else (a * 0).astype(np.uint8), small


real_hour, M.fetch_hour, M.RETRY_S, sleep = M.fetch_hour, hour, (0, 0, 0), M.threading.Event.wait
M.threading.Event.wait = lambda self, t=None: sleep(self, 0 if t in (1, 2) else t)
older = M.run_name(start - 21600)
down = {'all'}
assert M.build(*older, 'conus', [0, 1, 2, 3, 4]) and M.store_index(M.store_path(*older, 'conus'))['members'] == [0, 1, 2, 3, 4]
os.remove(M.store_path(*older, 'conus'))
down = {(2, 30), (M.NBM, 9), (M.RRFS, 12)}
assert M.build(*older, 'conus', [0, 1, 2, 3, 4])
gap = M.point(*older, *(float(v) for v in M.lat_lon(small, 10, 10)), 'conus')
assert gap['members'] == [0, 1, 3, 4] and np.isfinite(gap['best']['tmp']['mid']).all() and M.odds(gap, start) is not None
with np.load(M.coarse_path(*older)) as z:
    assert np.isfinite(z['total_m']).all() and np.isnan(z['tmp'][M.LEADS.index(9)]).all()
os.remove(M.store_path(*older, 'conus'))
down = {(m, 30) for m in (0, 1, 2)}
try:
    M.build(*older, 'conus', [0, 1, 2, 3, 4])
    raise SystemExit('two members are not an ensemble')
except M.Holes:
    assert not os.path.exists(M.store_path(*older, 'conus')) and not any(n.endswith('.build') for n in os.listdir(M.DIR))
down = set()
open(M.store_path(*older, 'conus'), 'wb').close()                     # cut short by a power cut: fetched again
assert M.build(*older, 'conus', [0, 1, 2, 3, 4]) and M.store_index(M.store_path(*older, 'conus'))['ny'] == 15
full = M.point(*older, *(float(v) for v in M.lat_lon(small, 10, 10)), 'conus')
assert np.allclose(full['vals'][q, M.NBM], 0.01 * np.array(M.LEADS), atol=0.002), "NBM's 6 h amounts as totals"
assert 'qpf' not in M.plume(full)['runs']['NBM']
M.fetch_hour, M.threading.Event.wait = real_hour, sleep

# ---- Learning goes on past a damaged file
real_truth, M.truth = M.truth, lambda t, la, lo: {n: np.full(la.shape, v, np.float32) for n, v in (('tmp', 48), ('wnd', 5), ('step', 0.03))}
M._state = C.new_state(1, 1)
open(M.coarse_path(*M.run_name(start - 43200)), 'wb').close()
for n in os.listdir(M.DIR):
    if '.truth.' in n:
        open(os.path.join(M.DIR, n), 'wb').write(b'PK cut short')
assert M.learn(start + 86400) > 0 and not os.path.exists(M.coarse_path(*M.run_name(start - 43200)))
M.truth = real_truth

# ---- NOAA out of reach is an error, not "not published"
real_exists, M.http_exists = M.http_exists, lambda url: None
try:
    M.request(*M.run_name(start - 400 * 3600), 'conus')
    raise SystemExit('unreachable read as unpublished')
except RuntimeError:
    pass
M.http_exists = lambda url: False
assert M.request(*M.run_name(start - 400 * 3600), 'conus') is False
M.http_exists = real_exists

print('members: all checks passed')
