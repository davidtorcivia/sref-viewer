# Run: python3 test_storms.py (needs OpenCV, no network)
# Thunderstorm odds, SPC's outlooks through a night, and lightning around a place.
import calendar
import gzip
import os
import tempfile
import time

os.environ['CACHE_DIR'] = tempfile.mkdtemp()

import cv2
import numpy as np

import storms as S

# ---- The odds: NBM's own come down below about 30%, up above, and stop where they stopped being right
assert [round(S.window_chance(p)) for p in (0, 5, 10, 20, 30, 40, 60, 100)] == [0, 2, 6, 16, 28, 42, 69, 70]
assert [S.region(*p) for p in ((40, -95), (33, -84), (40, -110), (37, -91), (33, -106))] == [0, -0.5, 0.3, -0.125, 0.3]
assert S.window_chance(30, -0.5) < 20 < 34 < S.window_chance(30, 0.3) < 36, 'fewer come true in the Southeast, more in the West'
T = calendar.timegm((2026, 7, 1, 7, 0, 0))
ends = [T - 3600 + 6 * 3600 * k for k in (1, 2, 3, 4)]
day = lambda ps, now=T: S.day_chance(list(zip(ends, ps)), now)
assert 45 < day((20, 20, 40, 20)) < 65 and day((90,) * 4) == 85, (day((20, 20, 40, 20)), day((90,) * 4))
assert day((0, 10, 40, 5)) == S.window_chance(40), 'no less than its likeliest part'
assert S.day_chance([(b + 5 * 86400, 90) for b in ends], T) == 75, 'further out, less sure'
assert S.window_chance(20) < day((80, 10, 20, 5), T + 6 * 3600) < 25, 'the morning is over: what is left of the day'
assert S.day_chance(list(zip(ends, (20, 20, 40, 20))), T, -0.5) < day((20, 20, 40, 20)) - 5
assert day((80, 10, 20, 5), T + 25 * 3600) is None
assert S.day_chance([(ends[3] + 86400, 50)], T) is None, 'a day the run only reaches in part'

# ---- SPC's files: numbers are chances, letters are not; holes, several polygons, and a quiet day
box = lambda w, s, e, n: [[w, s], [e, s], [e, n], [w, n], [w, s]]


def spc(issue, valid, expire, *areas):
    f = [{'geometry': g, 'properties': {'DN': 9, 'LABEL': label, 'ISSUE': issue, 'VALID': valid, 'EXPIRE': expire}} for label, g in areas]
    return {'features': f or [{'geometry': {'type': 'GeometryCollection', 'geometries': []},
                               'properties': {'DN': 0, 'LABEL': 'Less Than 5% All Areas', 'ISSUE': issue, 'VALID': valid, 'EXPIRE': expire}}]}


wide = {'type': 'Polygon', 'coordinates': [box(-100, 30, -80, 40)]}
two = {'type': 'MultiPolygon', 'coordinates': [[box(-98, 32, -94, 36), box(-97, 33, -96, 34)], [box(-85, 32, -82, 36)]]}
at = lambda s: calendar.timegm(time.strptime(s, '%Y%m%d%H%M'))
o = S.read_outlook('hail', 1, spc('202607010600', '202607011200', '202607021200', ('0.05', wide), ('0.15', two), ('CIG2', wide)))
assert [S.outlook_level(o, *p) for p in ((35, -95), (33.5, -96.5), (34, -83), (31, -90), (45, -90))] == [15, 5, 15, 5, 0]
assert S.outlook_level(S.read_outlook('hail', 1, spc('202607010600', '202607011200', '202607021200')), 35, -95) == 0

# ---- A day of them: what applies now, SPC's file for tonight outliving its replacement, and tomorrow's
P = (35.0, -95.0)                                                       # wind_factor there is not 1
f = S.wind_factor(*P)
assert 0.4 <= f <= 2.2 and S.wind_factor(42.36, -71.06) > 1.9 and S.wind_factor(24, -125) == S.wind_factor(10, -170)
S.keep_outlooks([o, S.read_outlook('wind', 1, spc('202607010600', '202607011200', '202607021200', ('0.30', wide)))], at('202607010700'))
said = lambda t: [(r['hazard'], r['level'], r['chance'], r['start'], r['end']) for r in S.severe(*P, at(t))]
one, two_, three = at('202607011200'), at('202607021200'), at('202607031200')
wind = lambda p: 5 * round(20 * (p / (100 - p) * f) / (1 + p / (100 - p) * f))
assert said('202607010700') == [('hail', 15, 15, one, two_), ('wind', 30, wind(48), one, two_)], 'before the day starts it is the next one'
assert said('202607011300') == said('202607010700')
assert [r[2] for r in said('202607012100')] == [15, wind(46)]
assert [r[2] for r in said('202607012230')] == [13, 40], 'part of the evening is over, and the place no longer matters'
S.keep_outlooks([S.read_outlook(h, 1, spc('202607020050', '202607020100', '202607021200', ('0.15', wide))) for h in S.HAZARDS], at('202607020055'))
assert [r[1:3] for r in said('202607020130')] == [(15, 8), (15, 15)]
S.keep_outlooks([S.read_outlook(h, 1, spc('202607020600', '202607021200', '202607031200', ('0.05', wide))) for h in S.HAZARDS]
                + [S.read_outlook(h, 2, spc('202607020600', '202607031200', '202607041200', ('0.45', wide))) for h in S.HAZARDS], at('202607020605'))
night = said('202607020700')
assert [(r[0], r[1], r[3], r[4]) for r in night] == [('hail', 5, two_, three), ('wind', 15, at('202607020100'), two_), ('wind', 5, two_, three)], night
assert [r[2] for r in said('202607021300') if r[4] == three] == [5, round(100 * (9 / 91 * f) / (1 + 9 / 91 * f))]
assert len([r for r in said('202607021300') if r[1] == 45]) == 2, "tomorrow's"
S.keep_outlooks([], at('202607041200'))
assert S._outlooks == [] and said('202607041300') == []

# ---- Lightning: cells off the PNG in the file, none in a file without one
img = np.zeros(S.STRIKE_GRID, np.uint16)
img[1000, 3000] = 1500                                                  # 44.995N 99.995W
pack = lambda a: gzip.compress(b'GRIB' + b'\0' * 180 + cv2.imencode('.png', a)[1].tobytes() + b'7777')
np.testing.assert_allclose(S.read_strikes(pack(img)), [[44.995, -99.995]], atol=1e-4)
assert S.read_strikes(gzip.compress(b'GRIB' + b'\0' * 180)).shape == (0, 2)
for bad in (gzip.compress(b'GRIB' + b'\1' * 5000), pack(img[:10])):
    try:
        S.read_strikes(bad)
        raise SystemExit('a changed file must not read as no lightning')
    except RuntimeError:
        pass
# newest first, and the pair before while the 30-minute file is not up; nothing new, nothing fetched twice
files, asked = {}, []


def get(url, timeout=None):
    asked.append(url)
    if '?list' in url:
        prefix, after = url.split('prefix=')[1].split('&start-after=')
        return ''.join(f'<Key>{k}</Key>' for k in sorted(files) if k.startswith(prefix) and k > after).encode()
    k = url.split('amazonaws.com/')[1]
    if k not in files:
        raise S.http_error(url)
    return files[k]


import urllib.error
S.http_error = lambda url: urllib.error.HTTPError(url, 404, 'Not Found', {}, None)
S.http_get = get
now = calendar.timegm((2026, 7, 2, 0, 3, 0))                            # just after midnight
name = lambda t, m: S.STRIKE_PRODUCT.format(m=m, day=time.strftime('%Y%m%d', time.gmtime(t)), at=time.strftime('%Y%m%d-%H%M%S', time.gmtime(t)))
files.update({name(now - 300, '005'): pack(img), name(now - 300, '030'): pack(img)})
assert S.fetch_strikes(now) and S._strikes[0] == now - 300, "the day before's"
files.update({name(now - 60, m): pack(img) for m in ('005', '030')})
files[name(now, '005')] = pack(img)
assert S.fetch_strikes(now) and S._strikes[0] == now - 60
n = len(asked)
del files[name(now, '005')]
assert not S.fetch_strikes(now + 60) and len(asked) == n + 1

# ---- The map's: 5 minutes a slot over two hours, each from the file nearest to it, whichever day it is under
img2 = np.zeros(S.STRIKE_GRID, np.uint16)
img2[[10, 1000], [20, 3000]] = 7
files.clear()
now = calendar.timegm((2026, 7, 2, 1, 1, 0))
for s, a in ((-3600 - 90, img), (-3600 - 50, img2), (-3600 - 10, img), (-60 + 5, img)):   # 23:59:30, 0:00:10, 0:00:50, 1:00:05
    files[name(now + s, '005')] = pack(a)
S.fetch_strike_slots(now)
got = S.strike_index()
assert got['span'] == 300 and [f['time'] - now for f in got['frames']] == [-3660, -60], got
assert got['frames'][0]['cells'] == [[54.895, -129.795], [44.995, -99.995]], got
assert len(got['frames'][1]['cells']) == 1
n = len(asked)
S.fetch_strike_slots(now + 60)
assert not any('grib2.gz' in u.split('start-after')[0] for u in asked[n:]), 'nothing fetched twice'
S.fetch_strike_slots(now + 7300)
assert S.strike_index()['frames'] == []
now = calendar.timegm((2026, 7, 2, 0, 3, 0))

# ---- What it means for a place: how far, which way, whether it comes
cells = lambda *p: np.array(p, np.float32).reshape(-1, 2)
still = [(40.0, -90.0)] * 61
near, far = (40.0, -90.2), (40.0, -92.0)                                # 17 and 170 km west
tell = lambda five, thirty, path=still: (setattr(S, '_strikes', (now, cells(*five), cells(*thirty))), S.lightning(40.0, -90.0, path, now + 60))[1]
r = tell([near], [near, far])
assert (r['km'], r['bearing'], r['recent'], r['coming']) == (17.0, 270, True, False), r
assert 45 < r['p30'] <= r['p60'], r
r = tell([far], [near, far])
assert (r['km'], r['recent']) == (17.0, False), 'an earlier strike near by over a new one far off'
toward = [(40.0, -90.0 - 0.02 * m) for m in range(61)]                  # what is 50 km west now is here in half an hour
away = [(40.0, -90.0 + 0.02 * m) for m in range(61)]
mid = (40.0, -90.5)
a, b, c = (tell([mid], [mid], p) for p in (toward, still, away))
assert (a['coming'], b['coming'], c['coming']) == (True, False, False) and a['p30'] > b['p30'] >= c['p30'] and a['p60'] >= a['p30'], (a, b, c)
assert tell([], []) == {'time': now, 'km': None, 'bearing': None, 'recent': False, 'coming': False, 'p30': 0, 'p60': 0}
assert S.lightning(40.0, -90.0, still, now + 700) is None, 'old news is no news'
print('Storm checks passed')
