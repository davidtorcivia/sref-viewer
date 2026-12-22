# Run: python3 test_rain.py (needs OpenCV and ecCodes, no network)
# Hours of rain and snow on disk and at a point, and the storm told from them on made-up ones.
import gzip
import io
import os
import struct
import tempfile
import time
import urllib.error

os.environ['CACHE_DIR'] = os.environ['MEMBERS_DIR'] = tempfile.mkdtemp()

import cv2
import numpy as np

import members as M
import rain as R

grid = {'gridType': 'lambert', 'Nx': 200, 'Ny': 150, 'LaDInDegrees': 38.5, 'latitudeOfFirstGridPointInDegrees': 38.0,
        'longitudeOfFirstGridPointInDegrees': 262.0, 'LoVInDegrees': 262.5, 'DxInMetres': 3000, 'DyInMetres': 3000, 'radius': 6371229}

# ---- Tiles: any cell and its neighbours from one of them, edges included
a = np.arange(3 * 75 * 100, dtype=np.int16).reshape(3, 75, 100)
f = os.path.join(R.DIR, 'x.bin')
R.write_tiles(f, a, grid=grid)
for j, i in ((0, 0), (31.5, 31.25), (32, 64), (73.9, 98.5), (74, 99), (63, 40.5)):
    t, (wy, wx) = R.read_tiles(f, lambda meta: (j, i))
    assert np.allclose(((t * np.outer([1 - wy, wy], [1 - wx, wx])).sum((1, 2))), a[:, 0, 0] + 100 * j + i), (j, i)
assert R.read_tiles(f, lambda meta: (74.1, 5)) is None and R.read_tiles(f, lambda meta: (3, -0.1)) is None
lat, lon = (float(x) for x in M.lat_lon(grid, 40, 60))
assert np.allclose(R.between(R.read_tiles(f, R.on_grid(lat, lon)))[0], 30 * 100 + 20, atol=0.02)
os.remove(f)


# ---- MRMS: PNG packing, scaled; no radar is not no rain
def mrms(img, ref=-3.0, e=0, d=1):
    sec = lambda n, body: struct.pack('>IB', 5 + len(body), n) + body
    return gzip.compress(b'GRIB' + b'\0' * 12 + sec(5, struct.pack('>IHfHHBB', img.size, 41, ref, e, d, 16, 0))
                         + sec(7, cv2.imencode('.png', img)[1].tobytes()) + b'7777')


img = np.full(R.QPE_GRID[:2], 30, np.uint16)                           # (-3 + 30) / 10 = 2.7 mm
img[:, :3500] = 0                                                      # -0.3: no coverage
img[1500:1503, 5000:5003] = [[280, 30, 30], [0, 30, 30], [30, 30, 30]]
mm = R.read_qpe(mrms(img))
assert np.isnan(mm[5, 5]) and np.isclose(mm[5, 5000], 2.7) and np.isclose(mm[1500, 5000], 27.7)
small = R.thin(mm)
assert small.shape == (1167, 2334) and np.isnan(small[1, 1]) and np.isclose(small[400, 1666], 2.7)
x = R.thin(np.array([[1, 1, np.nan], [1, np.nan, 1], [1, 1, 4], [np.nan] * 3], np.float32))[:, 0]
assert np.isclose(x[0], 10 / 7) and np.isnan(x[1])
for bad in (mrms(img[:10]), gzip.compress(b'GRIB' + b'\0' * 40)):
    try:
        R.read_qpe(bad)
        raise SystemExit('a changed file must not read as rain')
    except RuntimeError:
        pass

# the best product there is, a better one when it comes, nothing twice
now = int(time.time()) // 3600 * 3600 + 20 * 60
t = now - 20 * 60
up = {'RadarOnly_QPE_01H': 10, 'MultiSensor_QPE_01H_Pass1': 20}
asked = []


def get(url, **_):
    p = url.split('CONUS/')[1].split('_00.00')[0]
    asked.append(p)
    if p not in up:
        raise urllib.error.HTTPError(url, 404, 'no', {}, io.BytesIO())
    return mrms(np.full(R.QPE_GRID[:2], up[p] * 10 + 3, np.uint16))


R.http_get = get
where = (40.0, -90.0)
inch = lambda: R.hours_fell(*where, t, 3)[0]
assert R.fetch_fell(t, now - 15 * 60) and np.isclose(inch()[0], 10 / 25.4, atol=1e-3) and np.isnan(inch()[1:]).all()
assert R.fetch_fell(t, now) and np.isclose(inch()[0], 20 / 25.4, atol=1e-3) and len(R.held('fell')) == 1
n = len(asked)
assert not R.fetch_fell(t, now) and len(asked) == n, 'not yet time for better'
assert not R.fetch_fell(t, now + 2400) and len(asked) == n + 1
up['MultiSensor_QPE_01H_Pass2'] = 5
assert R.fetch_fell(t, now + 2400) and np.isclose(inch()[0], 5 / 25.4, atol=1e-3) and not R.fetch_fell(t, now + 2400)
assert R.fell(*where, t - 3600, t) and R.fell(*where, t - 7200, t) is None, 'an hour unknown is a total unknown'
assert R.fetch_fell(t - 3600, now + 6000) and np.isclose(R.fell(*where, t - 7200, t), 10 / 25.4, atol=2e-3)
assert R.hours_fell(60, -90, t, 1)[0].tolist() != [0.0], 'off the map is unknown, not dry'
R.prune(now + (R.KEEP_H + 8) * 3600)
assert not R.held('fell')

# ---- Hourly NBM and HRRR put on the members' grid and read back
run = t // 21600 * 21600 - 21600
R.member_grid = lambda: grid
flat = lambda v: np.full((150, 200), v, np.float32)
R.http_exists = lambda url: True


def messages(url, want):
    fh = int(url.split('.f')[1][:3]) if 'core' in url else int(url.split('sfcf')[1][:2])
    return {k: (k, fh, 'nbm' if 'core' in url else 'hrrr') for k in want}


M.fetch_messages = messages
M.decode = lambda m: (flat({'APCP': 2.54, 'ASNOW': 0.0254}[m[0]] * (m[1] if m[2] == 'hrrr' else m[1] / 10)), grid)
real_snowy, R.snowy = R.snowy, lambda t: True
assert R.fetch_nbm(run) and not R.fetch_nbm(run)
r, s = R.nbm_at(lat, lon, run)
assert np.allclose(r, np.arange(1, 37) / 100, atol=6e-4) and np.allclose(s, np.arange(1, 37) / 10, atol=6e-3)
assert R.nbm_at(lat, lon, run - 21600) is None and R.nbm_at(10, 10, run) is None
assert R.fetch_snow(t) and not R.fetch_snow(t) and np.isclose(R.hours_fell(lat, lon, t, 1)[1][0], 0.1, atol=6e-3)
assert R.hrrr_at(lat, lon, now) is None and R.fetch_hrrr(now) and not R.fetch_hrrr(now)
h = R.hrrr_at(lat, lon, now)
assert h['start'] == t - 3600 and h['hours'][:3] == [1, 2, 3] and h['hours'][-1] == 18 and np.allclose(h['total'], 0.1 * np.array(h['hours']), atol=6e-4)
assert all((h['start'] // 3600 + x) % 3 == 0 for x in h['hours'][3:-1]) and R.hrrr_at(lat, lon, now + 2 * 3600) and R.hrrr_at(lat, lon, now + 3 * 3600) is None
assert R.hrrr_at(10, 10, now) is None

# ---- How far a storm goes
assert R.until([1, 0, 0, 1, 0, 0, 0, 1], 3) == 4 and R.until([0, 0, 0, 1], 3) == 0 and R.until([], 6) == 0 and R.until([0, 1], 6) == 2
L = len(M.LEADS)


def member(by3, snow=None):
    """A run whose five members have by3 inches in each 3 h."""
    v = np.full((len(M.VALS), M.RUNS, L), np.nan)
    rows = [by3] * 5 if np.ndim(by3) == 1 else by3
    for n, x in (('qpf', rows), ('sno', [np.zeros(L) if snow is None else snow] * 5)):
        v[M.VALS.index(n), :5] = np.cumsum([np.pad(np.asarray(y, float), (0, L - len(y))) for y in x], 1)
    return {'vals': v, 'members': [0, 1, 2, 3, 4], 'start': 0}


hours = lambda **at: np.array([at.get(f'h{k}', 0.0) for k in range(1, 37)])
pt, nbm = member([0.3, 0.3, 0.6, 0, 0.03, 0, 0, 1]), hours(h5=0.1, h6=0.3, h7=0.2, h12=0.02, h19=1)
a = R.ahead(pt, (nbm, None), 5)
assert a['end'].tolist() == [9] * 5 + [7] and np.allclose(a['rest'], [0.1 + 0.6 + 0.03] * 5 + [0.52]) and a['start'] == [0] * 6, a
assert np.allclose(a['hours'][:5], [(0.1 + 0.3) / 2] + [(0.2 + x) / 2 for x in (0.2, 0, 0)] + [0]), 'the hour, not its 3-hour share'
come, ends = R.to_come(a, False)
c = (np.sqrt(0.73) + np.sqrt(0.52)) / 2
assert ends == [5, 10] and np.allclose(come, [(-0.14 + 0.87 * c - 0.045) ** 2, (0.02 + 0.9 * c) ** 2, (0.21 + 0.89 * c + 0.075) ** 2])
south = R.to_come(a, True)[0]
assert south[0] < come[0] and south[1] == come[1] and south[2] > come[2]
dry = R.ahead(member([0, 0, 1]), (hours(h8=1), None), 0)
assert dry['end'].tolist() == [0] * 6 and dry['start'] == [None] * 6 and R.to_come(dry, False)[0][0] == 0

# the heaviest three hours: named only when they stand out, now or soon enough
peak = lambda k: {'end': np.array([12] * 6), 'hours': np.where((np.arange(12) >= k) & (np.arange(12) < k + 3), 0.2, 0.02)}
assert R.heaviest(peak(4), True) == 4 and R.heaviest(peak(8), True) is None and R.heaviest(peak(8), False) == 8
assert R.heaviest({**peak(4), 'hours': np.full(12, 0.1)}, True) is None and R.heaviest({**peak(4), 'hours': peak(4)['hours'] / 20}, True) is None
assert R.heaviest({**peak(0), 'end': np.array([5] * 6)}, True) is None and R.heaviest({**peak(0), 'end': np.array([0] * 6)}, False) is None
lull = {**peak(0), 'end': np.array([12] * 5 + [30]), 'hours': np.r_[peak(0)['hours'], np.zeros(8), [0.5] * 3, np.zeros(7)]}
assert R.heaviest(lull, True) is None and R.heaviest({**lull, 'end': np.array([12] * 6)}, True) == 0, 'more of it falls after a pause'
assert [R.snow_range(z) for z in (1, 4, 9, 20)] == [[0, 3], [1, 7], [3, 12], [9, 23]]

# ---- The whole of it, hour by hour, from what fell and one run
T = t // 21600 * 21600
back = {}                                                              # epoch -> inches that hour
flakes = {}
R.hours_fell = lambda la, lo, last, n: tuple(np.array([d.get(last - k * 3600, z) for k in range(n)]) for d, z in ((back, 0.0), (flakes, 0.0)))
guide = {}
R.nbm_at = lambda la, lo, start: guide.get(start)


def run_of(start, by3, by1, snow3=None, snow1=None):
    guide[start] = (np.asarray(by1, float), None if snow1 is None else np.asarray(snow1, float))
    return {**member(by3, snow3), 'start': start}


tell = lambda now, *pts, la=40: R.storm(la, -90, now, list(pts))
# rain from hour 7 to 14 of a run
wet = run_of(T, [0, 0, 0.1, 0.3, 0.2], [0.0] * 7 + [0.1] * 7 + [0] * 22)
assert tell(T + 4 * 3600 - 60, wet) is None, 'no run old enough'
s = tell(T + 5 * 3600, wet)
assert s['state'] == 'soon' and s['so'] == 0 and s['starts'] == [T + 6 * 3600, T + 9 * 3600] and s['time'] == T + 5 * 3600, s
assert s['ends'] == [T + 12 * 3600, T + 15 * 3600] and 'snow' not in s and s['come'] == sorted(s['come'])
back.update({T + k * 3600: 0.1 for k in range(8, 15)})
s = tell(T + 10 * 3600 + 1800, wet)
assert s['state'] == 'on' and np.isclose(s['so'], 0.3) and 'starts' not in s
s = tell(T + 16 * 3600, wet)
assert s['state'] == 'over' and np.isclose(s['so'], 0.7) and 'ends' not in s and 'heavy' not in s
assert tell(T + 19 * 3600, wet) and tell(T + 20 * 3600, wet) is None, 'six dry hours and it is done'
back[T + 16 * 3600] = np.nan
assert tell(T + 16 * 3600, wet)['time'] == T + 15 * 3600, 'the last hour is not in yet'
back[T + 15 * 3600] = np.nan
assert tell(T + 16 * 3600, wet) is None and tell(T + 19 * 3600, wet) is None, 'an hour unknown'
back.clear()
drizzle = run_of(T, [0.02] * 3, [0.01] * 9 + [0] * 27)
back[T + 6 * 3600] = 0.02
assert tell(T + 6 * 3600, drizzle) is None, 'not worth it'
back.clear()
# on for one hour's sake it stays on until six are dry, though the next hour alone would not bring it on
back[T + 6 * 3600] = 0.3
assert tell(T + 6 * 3600, drizzle) and tell(T + 8 * 3600, drizzle)['state'] in ('on', 'over')
back.clear()
# one source out of six says no: not about to start
no = run_of(T, [[0, 0, 0.1, 0.3, 0.2]] * 4 + [[0] * 5], [0.0] * 7 + [0.1] * 7 + [0] * 22)
assert tell(T + 5 * 3600, no) is None
# the newest run takes over 4 hours in, unless NBM's hours are not here
new = run_of(T + 21600, [1, 1, 1], [0.3] * 9 + [0] * 27)
back.update({T + k * 3600: 0.1 for k in range(5, 12)})
assert tell(T + 9 * 3600, new, wet)['come'][1] < 0.6 < tell(T + 10 * 3600, new, wet)['come'][1]
del guide[T + 21600]
assert tell(T + 10 * 3600, new, wet)['come'][1] < 0.6
back.clear()

# ---- Snow the radar hardly sees: NBM's hours carry it, in whole inches
snow = run_of(T, [0.05] * 5, [0.02] * 15 + [0] * 21, [1.0] * 5, [0.4] * 15 + [0] * 21)
flakes.update({T + k * 3600: 0.4 for k in range(1, 8)})
s = tell(T + 7 * 3600, snow)
assert s['state'] == 'on' and s['so'] == 0 and s['snow'] == {'so': R.snow_range(2.8), 'total': R.snow_range(2.8 + (np.sqrt(8 / 3) + np.sqrt(3.2)) ** 2 / 4), 'mostly': True}, s
flakes[T + 7 * 3600] = np.nan
assert tell(T + 7 * 3600, snow) == s, "the last hour's not in yet: what the run made of it"
older = run_of(T - 21600, [0.05] * 7, [0.02] * 21 + [0] * 15, [1.0] * 7, [2.0] * 21 + [0] * 15)
assert tell(T + 7 * 3600, snow, older) == s, 'not what an older run made of it'
flakes[T - 2 * 3600] = np.nan
assert tell(T + 7 * 3600, snow) is None, 'not told as rain when the snow is not known'
flakes.clear()
s = tell(T + 5 * 3600, run_of(T, [0.5] * 5, [0.2] * 15 + [0] * 21, [0.4] * 5, [0.1] * 15 + [0] * 21))
assert s['snow']['so'] is None and s['snow']['mostly'] is False, 'rain with an inch of snow in it'
# what is to come goes with the last hour it may end: the sources that pause count what they have after it
pause = run_of(T, [[0, 0.2, 0, 0, 0, 0.8]] * 4 + [[0, 0.2, 0.1, 0.1, 0.1, 0.8]], [0.0] * 3 + [0.05] * 3 + [0] * 9 + [0.3] * 3 + [0] * 18)
back[T + 5 * 3600] = 0.3
s = tell(T + 5 * 3600, pause)
assert s['ends'][1] == T + 18 * 3600 and 0.6 < s['come'][1] < 0.95, s
back.clear()
# rain that turned to snow hours ago still fell in this storm, and one of four days is told whole
back.update({T + k * 3600: 0.5 for k in (1, 2, 3)})
flakes.update({T + k * 3600: 0.2 for k in range(1, 13)})
s = tell(T + 12 * 3600, run_of(T, [0.5, 0.05, 0.05, 0.05, 0.05], [0.5] * 3 + [0.02] * 12 + [0] * 21, [0.6] * 5, [0.2] * 15 + [0] * 21))
assert s['so'] == 1.5 and s['snow']['so'] == R.snow_range(2.4) and not s['snow']['mostly'], s
flakes.clear()
back.clear()
back.update({T + k * 3600: 0.02 for k in range(-90, 11)})
assert np.isclose(tell(T + 10 * 3600, wet)['so'], 2.02)
assert all(real_snowy(time.mktime((2026, m, 15, 0, 0, 0, 0, 0, 0))) for m in (10, 12, 5)) and not real_snowy(time.mktime((2026, 7, 15, 0, 0, 0, 0, 0, 0)))
print('Rain checks passed')
