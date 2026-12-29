"""
Thunderstorms: odds of one, the Storm Prediction Center's hail and wind outlooks, and lightning as it strikes.

Every number was scored on dates it was not fitted to, against lightning seen from space (GOES GLM) and
reports of hail and wind (NCEI Storm Events). README.md has the tables.
"""

import calendar
import gzip
import json
import math
import os
import re
import threading
import time

import cv2
import numpy as np

from grib import http_get

# ============ The chance of one ============
# NBM's TSTM says "within about 19 miles". Scored against flashes within 10 (14 days), a 6 h window's 10% came
# true 4% of the time, its 20% 15%, its 60% 65%, and hardly anything more than 70%. One curve for
# the whole country ran 8-13 points high in the Southeast and 10 low in the West: hence region().


def region(lat, lon):
    """What a place adds to the odds (logit): 0.3 west of 106 W, -0.5 south of 36 N and east of 90 W, less near those lines."""
    ramp = lambda x: min(max(x, 0), 1)
    return 0.3 * ramp((-102 - lon) / 4) - 0.5 * ramp((38 - lat) / 2) * ramp((lon + 92) / 2)


def _curve(p, a, b):
    p = min(max(p, 0.005), 0.995)
    return 1 / (1 + math.exp(-(a + b * math.log(p / (1 - p)))))


def window_chance(tstm, where=0):
    """% chance of lightning within 10 miles in a 6 h window, from NBM's TSTM (%). where: region()."""
    return 100 * min(0.70, _curve(tstm / 100, 0.25 + where, 1.4))


def day_chance(tstm, now, where=0):
    """The same for what is left of a day, from its 6 h windows [(end, TSTM %)], and no less than the likeliest of
    them; None when a day still ahead lacks one."""
    left = [(b, p) for b, p in tstm if b > now]
    if not left or len(left) < 4 and left[0][0] - now > 6 * 3600:   # a run that starts mid-day lacks the windows before it
        return None
    u = 1 - math.prod(1 - p / 100 for _, p in left)
    day = 100 * min(0.85 if left[-1][0] - now < 4.5 * 86400 else 0.75, _curve(u, -0.45 + where, 1.2))
    return max(day, *(window_chance(p, where) for _, p in left))


# ============ Hail and damaging wind: SPC's outlooks ============
# Contours of the chance within 25 miles of a point, for the day that ends at 12Z. What is shown is how often it
# came true at each level (reports, 2021-2026), which falls through the evening while the outlook stays up.
# A report of wind is of damage or 50 kt, and depends on who is there to make it: WIND_FACTOR is the odds ratio
# of a place, 1 degree apart, for the daytime outlooks.
SPC_URL = os.environ.get('SPC_URL', 'https://www.spc.noaa.gov/products/outlook/day{day}otlk_{hazard}.nolyr.geojson')
OUTLOOK_FILE = os.path.join(os.environ.get('CACHE_DIR', '/data/refs-cache'), 'outlooks.json')
OUTLOOK_POLL = 900
HAZARDS = ('hail', 'wind')
LEVELS = (5, 15, 30, 45)                    # 60 reads as 45: twice in two years
# hazard -> period -> what a level came to, %; None is not shown
CAME_TRUE = {
    'hail': {'day2': (5, 15, 35, 55), 'day1': (5, 15, 35, 55), '20z': (5, 15, 35, 55),
             '22z': (None, 13, 28, 40), '01z': (None, 8, 20, 25), '04z': (None,) * 4},
    'wind': {'day2': (10, 25, 48, 62), 'day1': (9, 25, 48, 72), '20z': (7, 23, 46, 72),
             '22z': (6, 18, 38, 62), '01z': (None, 15, 38, 62), '04z': (None, 8, 20, 20)},
}
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'storm_wind.json')) as _f:
    WIND_FACTOR = json.load(_f)
_outlooks = []                              # {hazard, day, issue, valid, expire, areas: [[level, polygons]]}, swapped whole
_outlook_lock = threading.Lock()


def read_outlook(hazard, day, geo):
    """One of SPC's GeoJSON files. Its CIG and SIGN areas say how bad, not how likely: they are not numbers."""
    props = [f['properties'] for f in geo['features']]
    at = lambda k: calendar.timegm(time.strptime(props[0][k], '%Y%m%d%H%M'))
    areas = []
    for f in geo['features']:
        try:
            level = round(100 * float(f['properties']['LABEL']))
        except ValueError:
            continue
        g = f['geometry'] or {}
        polys = {'Polygon': lambda: [g['coordinates']], 'MultiPolygon': lambda: g['coordinates']}.get(g.get('type'), list)()
        if polys:
            areas.append([level, polys])
    return {'hazard': hazard, 'day': day, 'issue': at('ISSUE'), 'valid': at('VALID'), 'expire': at('EXPIRE'), 'areas': areas}


def keep_outlooks(new, now):
    """SPC writes each outlook over the last one, the night's while it still applies: all are kept until they end."""
    global _outlooks
    with _outlook_lock:
        have = {(o['hazard'], o['day'], o['issue'], o['expire']): o for o in _outlooks + new if o['expire'] > now}
        _outlooks = list(have.values())
        tmp = OUTLOOK_FILE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(_outlooks, f)
        os.replace(tmp, OUTLOOK_FILE)


def outlook_poller():
    global _outlooks
    try:
        with open(OUTLOOK_FILE) as f:
            _outlooks = json.load(f)
    except (OSError, ValueError):
        pass
    while True:
        new = []
        for day in (1, 2):
            for hazard in HAZARDS:
                try:
                    new.append(read_outlook(hazard, day, json.loads(http_get(SPC_URL.format(day=day, hazard=hazard), timeout=20))))
                except Exception as err:  # noqa: BLE001 - the ones kept still stand
                    print(f'[SPC] day {day} {hazard}: {err}', flush=True)
        try:
            keep_outlooks(new, time.time())
        except OSError as err:
            print(f'[SPC] {err}', flush=True)
        time.sleep(OUTLOOK_POLL)


def inside(rings, lat, lon):
    """Even-odd over a polygon's rings: holes count as outside."""
    hit = False
    for ring in rings:
        for (x1, y1, *_), (x2, y2, *_) in zip(ring, ring[1:]):
            if (y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / (y2 - y1) + x1:
                hit = not hit
    return hit


def outlook_level(o, lat, lon):
    return max((level for level, polys in o['areas'] if any(inside(p, lat, lon) for p in polys)), default=0)


def wind_factor(lat, lon):
    g = WIND_FACTOR['factor']
    y = min(max(lat - WIND_FACTOR['lat0'], 0), len(g) - 1.001)
    x = min(max(lon - WIND_FACTOR['lon0'], 0), len(g[0]) - 1.001)
    i, j = int(y), int(x)
    fy, fx = y - i, x - j
    return (g[i][j] * (1 - fx) + g[i][j + 1] * fx) * (1 - fy) + (g[i + 1][j] * (1 - fx) + g[i + 1][j + 1] * fx) * fy


def outlook_period(o, now):
    """Which row of CAME_TRUE an outlook reads at `now`."""
    left = (o['expire'] - now) / 3600           # of the 24 h that end at 12Z
    if left > 16 or o['valid'] > now:
        return f'day{o["day"]}'
    if left > 14:
        return '20z'
    if left <= 8:
        return '04z'
    # the 01Z outlook covers what is left of the night only
    return '01z' if (o['expire'] - o['valid']) / 3600 <= 11.5 else '22z'


def severe(lat, lon, now):
    """[{hazard, level, chance (%), start, end, issue}] within 25 miles, for the day under way (to 12Z) and the next."""
    end = (int(now - 12 * 3600) // 86400 + 1) * 86400 + 12 * 3600
    out = []
    for hazard in HAZARDS:
        for stop in (end, end + 86400):
            o = max((o for o in _outlooks if o['hazard'] == hazard and o['expire'] == stop and (o['valid'] <= now or stop > end)),
                    key=lambda o: o['issue'], default=None)
            level = o and outlook_level(o, lat, lon)
            if not level:
                continue
            period = outlook_period(o, now)
            p = next((c for lv, c in reversed(list(zip(LEVELS, CAME_TRUE[hazard][period]))) if level >= lv), None)
            if p is None:
                continue
            if hazard == 'wind' and period in ('day1', 'day2', '20z'):
                z = p / (100 - p) * wind_factor(lat, lon)
                p = 100 * z / (1 + z)
            out.append({'hazard': hazard, 'level': level, 'chance': round(p) if p < 20 else 5 * round(p / 5),
                        'start': max(o['valid'], stop - 86400), 'end': stop, 'issue': o['issue']})
    return out


# ============ Lightning ============
# Cloud-to-ground strikes (NLDN) on the radar's grid, from the same bucket: those of the last 5 minutes and of
# the last 30, a file of each about every minute, 0.2-9 KB. Flashes within a cloud are not in them.
MRMS_URL = os.environ.get('MRMS_URL', 'https://noaa-mrms-pds.s3.amazonaws.com')
STRIKE_PRODUCT = 'CONUS/NLDN_CG_{m}min_AvgDensity_00.00/{day}/MRMS_NLDN_CG_{m}min_AvgDensity_00.00_{at}.grib2.gz'
STRIKE_KEY = re.compile(r'_005min_AvgDensity_00\.00_(\d{8}-\d{6})\.grib2\.gz')
STRIKE_GRID = (3500, 7000)
STRIKE_POLL = 60
STRIKE_OLD = 600                            # seconds: after that nothing is said
STRIKE_NEAR_KM = 48                         # 30 miles
_strikes = None                             # (stamp, the last 5 minutes' [(lat, lon)], the last 30's), swapped whole


def read_strikes(gz):
    """(n, 2) lat, lon of the cells struck. The grid is packed as a PNG, 20 times faster read as one than by ecCodes;
    with nothing in it there is no PNG."""
    raw = gzip.decompress(gz)
    k = raw.find(b'\x89PNG')
    if k < 0:
        if len(raw) > 1000:
            raise RuntimeError('MRMS lightning packing changed')
        return np.zeros((0, 2), np.float32)
    a = cv2.imdecode(np.frombuffer(raw, np.uint8, offset=k), cv2.IMREAD_UNCHANGED)
    if a is None or a.shape != STRIKE_GRID:
        raise RuntimeError('MRMS lightning grid changed')
    r, c = np.nonzero(a)
    return np.stack([54.995 - r * 0.01, -129.995 + c * 0.01], 1).astype(np.float32)


def fetch_strikes(now):
    """Take the newest pair of files up; False when there is none newer."""
    global _strikes
    key = lambda t, m='005': STRIKE_PRODUCT.format(m=m, day=time.strftime('%Y%m%d', time.gmtime(t)), at=time.strftime('%Y%m%d-%H%M%S', time.gmtime(t)))
    since, listed = max(_strikes[0] if _strikes else 0, now - STRIKE_OLD), []
    for t in dict.fromkeys(int(x) // 86400 * 86400 for x in (now, since)):   # the day before's only just after midnight
        xml = http_get(f'{MRMS_URL}/?list-type=2&prefix={os.path.dirname(key(t))}/&start-after={key(since)}', timeout=20).decode()
        listed += [calendar.timegm(time.strptime(s, '%Y%m%d-%H%M%S')) for s in STRIKE_KEY.findall(xml)]
        if listed:
            break
    if not listed or max(listed) <= since:
        return False
    # the 30-minute file lands up to half a minute after its twin: the pair before it, if it has not
    for t in sorted(set(listed), reverse=True)[:2]:
        try:
            _strikes = (t, *(read_strikes(http_get(f'{MRMS_URL}/{key(t, m)}', timeout=20)) for m in ('005', '030')))
            return True
        except OSError as err:                  # HTTPError is one
            if getattr(err, 'code', None) not in (403, 404):
                raise
    return False


# The strikes of each 5 minutes of the last 2 hours, for the map: slot (epoch, the end of its 5 minutes) -> cells
STRIKE_SLOT = 300
STRIKE_KEEP = 7200
_strike_slots = {}


def fetch_strike_slots(now):
    """Take up the slots not here yet, each from the file nearest to it. A file comes about every minute, at any second."""
    newest = int(now - 30) // STRIKE_SLOT * STRIKE_SLOT
    want = range(newest, newest - STRIKE_KEEP, -STRIKE_SLOT)
    for old in [t for t in _strike_slots if t not in want]:
        del _strike_slots[old]
    want = [t for t in want if t not in _strike_slots]
    if not want:
        return
    files = {}
    for day in dict.fromkeys(t // 86400 * 86400 for t in (want[-1] - 90, want[0])):
        key = lambda t: STRIKE_PRODUCT.format(m='005', day=time.strftime('%Y%m%d', time.gmtime(day)), at=time.strftime('%Y%m%d-%H%M%S', time.gmtime(t)))
        xml = http_get(f'{MRMS_URL}/?list-type=2&prefix={os.path.dirname(key(day))}/&start-after={key(max(want[-1] - 90, day))}', timeout=20).decode()
        files.update({calendar.timegm(time.strptime(s, '%Y%m%d-%H%M%S')): day for s in STRIKE_KEY.findall(xml)})
    for slot in want:
        t = min(files, key=lambda t: abs(t - slot), default=None)
        # the one after it may be nearer still and not be up yet
        if t is None or abs(t - slot) > 90 or t < slot and now - slot < 120 and max(files) == t:
            continue
        stamp = time.strftime('%Y%m%d-%H%M%S', time.gmtime(t))
        _strike_slots[slot] = read_strikes(http_get(f'{MRMS_URL}/{STRIKE_PRODUCT.format(m="005", day=time.strftime("%Y%m%d", time.gmtime(files[t])), at=stamp)}', timeout=20))


def strike_index():
    """Oldest first; a slot whose file never came is left out."""
    slots = dict(_strike_slots)
    return {'span': STRIKE_SLOT, 'frames': [{'time': t, 'cells': np.round(slots[t].astype(float), 3).tolist()} for t in sorted(slots)]}


def strike_poller():
    while True:
        try:
            fetch_strikes(time.time())
            fetch_strike_slots(time.time())
        except Exception as err:  # noqa: BLE001 - it says nothing meanwhile
            print(f'[LIGHTNING] {err}', flush=True)
        time.sleep(STRIKE_POLL)


def distances(cells, lat, lon):
    """km from a point to each cell (flat over the few hundred that matter)."""
    dy, dx = cells[:, 0] - lat, (cells[:, 1] - lon) * math.cos(math.radians(lat))
    return 111.2 * np.hypot(dy, dx), dy, dx


def _nearest(cells, path):
    return min((float(distances(cells, *p)[0].min()) for p in path), default=math.inf) if len(cells) else math.inf


def lightning(lat, lon, path, now):
    """What the strikes mean for a place, None while there is no fresh news of any:
      time      of the newest strikes
      km, bearing   the nearest within 30 miles of the last 5 minutes, else of the last 30 (`recent`: which); None without any
      coming    the storm is on its way here: nearer along the echo's motion than now
      p30, p60  chance (%) of a strike within 10 miles in the next 30 and 60 minutes
    path: where what will be here in 0, 1, 2... 60 minutes is now, [(lat, lon)]."""
    got = _strikes
    if got is None or now - got[0] > STRIKE_OLD:
        return None
    t, last5, last30 = got
    out = {'time': t, 'km': None, 'bearing': None, 'recent': False, 'coming': False, 'p30': 0, 'p60': 0}
    if not len(last30) and not len(last5):
        return out
    for cells, recent in ((last30, False), (last5, True)):   # an earlier strike counts where the latest are far off
        if len(cells):
            km, dy, dx = distances(cells, lat, lon)
            k = int(km.argmin())
            if km[k] <= STRIKE_NEAR_KM or out['km'] is None:
                out.update(km=round(float(km[k]), 1), bearing=round(math.degrees(math.atan2(dx[k], dy[k])) % 360), recent=recent)
    here = _nearest(last30, path[:1])
    half, hour = path[0:25:6], path[0:61:6]
    out['coming'] = here - _nearest(last30, half) >= 5
    odds = []
    for way, (c0, c1, c2, c3, c4) in ((half, (5.233, -3.669, 0.602, 0.295, -0.637)), (hour, (3.588, -2.255, 0.311, 0.435, -0.597))):
        x, y = (math.log(1 + min(_nearest(c, way), 150) / 5) for c in (last5, last30))
        odds.append(1 / (1 + math.exp(-(c0 + c1 * x + c2 * x * x + c3 * y + c4 * y * y))))
    out['p30'] = round(100 * min(0.95, odds[0]))
    out['p60'] = round(100 * min(0.95, max(odds)))
    return out
