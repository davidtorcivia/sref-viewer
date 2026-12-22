"""
Rain and snow by the hour, lower 48: what has fallen, what the newest hourly runs add, and the storm under way.

Kept here, as small tiled files any address reads in milliseconds:
    fell    gauge-corrected radar (MRMS) of each of the last KEEP_H hours; radar alone until that is out
    snow    October to May, NBM's first hour of every hourly run: the snow of each of those hours
    nbm     NBM's hourly rain and snow, 36 hours, of the runs members.py has
and in memory HRRR's newest rain, for the odds from now on (members.since()).

Every constant was set and checked against Sep-Dec 2026 (snow also Jan-Mar), gauges and observers, by whole days left out.
"""

import gzip
import json
import math
import os
import re
import struct
import threading
import time
import urllib.error
import zlib
from concurrent.futures import ThreadPoolExecutor

import cv2
import numpy as np

import members as M
from grib import grid_ij, http_exists, http_get, sample

DIR = os.path.join(os.environ.get('CACHE_DIR', '/data/refs-cache'), 'rain')
MRMS_URL = os.environ.get('MRMS_URL', 'https://noaa-mrms-pds.s3.amazonaws.com')
QPE_KEY = 'CONUS/{p}_00.00/{day}/MRMS_{p}_00.00_{day}-{hour}0000.grib2.gz'
# best last: radar alone, then with the gauges in by a quarter past, then with all of them; minutes after the hour each is out
QPE = (('RadarOnly_QPE_01H', 2), ('MultiSensor_QPE_01H_Pass1', 14), ('MultiSensor_QPE_01H_Pass2', 50))
QPE_GRID = (3500, 7000, 55.0, -130.0, 0.01)         # rows, columns, north and west edge, degrees
THIN = 3                                            # of its cells to one kept: 0.03 degrees
HRRR_URL = os.environ.get('HRRR_RAIN_URL', 'https://noaa-hrrr-bdp-pds.s3.amazonaws.com/hrrr.{date}/conus/hrrr.t{cycle}z.wrfsfcf{fh:02d}.grib2')
HRRR_LAST = 18
HRRR_MAX_AGE_H = 3                                  # an older run says less than it costs
KEEP_H = 144                                        # storms run into each other for days on the West Coast
NBM_KEEP_H = 36
NBM_LAST = 36
STEP = 2                                            # NBM and HRRR on every other 3 km cell, as the members are
TILE = 32
GONE = np.iinfo(np.int16).max                       # in every file
RAIN_SCALE, SNOW_SCALE, MM_SCALE = 1000, 100, 100   # steps per inch, inch, mm

_hrrr = None                                        # {'start', 'hours', 'total': (hours, y, x) int16, 'grid'}, replaced whole


# ============ Tiled files ============

def write_tiles(path, a, **meta):
    """(n, ny, nx) int16 in tiles of TILE cells and one of overlap, so a point needs only one: a line of JSON,
    where each tile starts, the tiles."""
    n, ny, nx = a.shape
    body, starts = [], [0]
    for j in range(0, ny, TILE):
        for i in range(0, nx, TILE):
            body.append(zlib.compress(a[:, j:j + TILE + 1, i:i + TILE + 1].tobytes(), 4))
            starts.append(starts[-1] + len(body[-1]))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f'{path}.{threading.get_ident()}.tmp'
    with open(tmp, 'wb') as fp:
        fp.write(json.dumps({'shape': a.shape, **meta}).encode() + b'\n' + np.array(starts, '<u4').tobytes())
        fp.writelines(body)
        M.on_disk(fp)
    os.replace(tmp, path)


def read_tiles(path, where):
    """((n, 2, 2) cells, (wy, wx)) around where(meta) -> fractional (row, column); None off the grid."""
    with open(path, 'rb') as fp:
        meta = json.loads(fp.readline())
        n, ny, nx = meta['shape']
        fj, fi = where(meta)
        if not (0 <= fj <= ny - 1 and 0 <= fi <= nx - 1):
            return None
        j, i = min(int(fj), ny - 2), min(int(fi), nx - 2)
        across, head = math.ceil(nx / TILE), fp.tell()
        fp.seek(4 * (j // TILE * across + i // TILE), os.SEEK_CUR)
        a, b = struct.unpack('<2I', fp.read(8))
        fp.seek(head + 4 * (math.ceil(ny / TILE) * across + 1) + a)
        raw = zlib.decompress(fp.read(b - a))
    y, x = j % TILE, i % TILE
    t = np.frombuffer(raw, np.int16).reshape(n, min(TILE + 1, ny - j + y), min(TILE + 1, nx - i + x))
    return t[:, y:y + 2, x:x + 2], (fj - j, fi - i)


def on_grid(lat, lon):
    return lambda meta: tuple(float(x) / STEP for x in grid_ij(meta['grid'], lat, lon)[::-1])


def between(got):
    """(n,) values between the four cells of read_tiles(), NaN where one is missing."""
    if got is None:
        return None
    t, (wy, wx) = got
    a = np.where(t == GONE, np.nan, t.astype(float))
    return (a * np.outer([1 - wy, wy], [1 - wx, wx])).sum((1, 2))


def whole(a, scale):
    return np.where(np.isfinite(a), np.minimum(np.nan_to_num(a) * scale, GONE - 1), GONE).round().astype(np.int16)


def stamp(t):
    return ''.join(M.run_name(t))


def held(kind):
    """{epoch: file name} of a kind on disk."""
    try:
        names = os.listdir(DIR)
    except OSError:
        return {}
    return {M.run_time(m[1][:8], m[1][8:]): m[0] for m in (re.fullmatch(kind + r'\.(\d{10})(\.\d)?\.bin', n) for n in sorted(names)) if m}


# ============ Fetching ============

def read_qpe(raw):
    """mm of an MRMS file, NaN where the radars do not reach. PNG packing (template 5.41), without ecCodes' 200 MB of doubles."""
    raw = gzip.decompress(raw)
    p, part = 16, {}
    while raw[p:p + 4] != b'7777':
        n = struct.unpack('>I', raw[p:p + 4])[0]
        if n < 5:
            raise RuntimeError('MRMS precipitation cut short')
        part[raw[p + 4]] = raw[p:p + n]
        p += n
    d = part[5]
    img = cv2.imdecode(np.frombuffer(part[7][5:], np.uint8), cv2.IMREAD_UNCHANGED) if struct.unpack('>H', d[9:11])[0] == 41 else None
    if img is None or img.shape != QPE_GRID[:2]:
        raise RuntimeError('MRMS precipitation changed its packing or grid')
    ref, (e, dec) = struct.unpack('>f', d[11:15])[0], (-(x & 0x7fff) if x & 0x8000 else x for x in struct.unpack('>2H', d[15:19]))
    a = (ref + img.astype(np.float32) * 2.0 ** e) * 10.0 ** -dec
    a[a < 0] = np.nan
    return a


def thin(a):
    """Means of THIN x THIN cells, of those that have a value."""
    ny, nx = (math.ceil(n / THIN) for n in a.shape)
    b = np.full((ny * THIN, nx * THIN), np.nan, np.float32)
    b[:a.shape[0], :a.shape[1]] = a
    b = b.reshape(ny, THIN, nx, THIN)
    ok = np.isfinite(b)
    n = ok.sum((1, 3))
    return np.where(n > 0, np.where(ok, b, 0).sum((1, 3)) / np.maximum(n, 1), np.nan)


def fetch_fell(t, now):
    """Get the best there is of the hour ending t, unless it is here. True when something new came."""
    have = held('fell').get(t)
    rank = int(have.split('.')[2]) if have else -1
    day, hour = M.run_name(t)
    for k in range(len(QPE) - 1, rank, -1):
        product, after = QPE[k]
        if now - t < after * 60:
            continue
        try:
            raw = http_get(f'{MRMS_URL}/{QPE_KEY.format(p=product, day=day, hour=hour)}')
        except urllib.error.HTTPError as err:
            if err.code not in (403, 404):
                raise
            continue
        write_tiles(os.path.join(DIR, f'fell.{stamp(t)}.{k}.bin'), whole(thin(read_qpe(raw)), MM_SCALE)[None])
        if have:
            os.remove(os.path.join(DIR, have))
        return True
    return False


def nbm_hour(date, cycle, fh, names):
    """{name: NBM's (y, x) inches in the hour ending fh, on the members' thinned grid}, None when not published."""
    raws = M.fetch_messages(M.NBM_URL.format(date=date, cycle=cycle, fh=fh, nbm='co'), dict.fromkeys(names, ('surface', f'{fh - 1}-{fh} hour acc fcst')))
    if raws is None:
        return None
    if len(raws) < len(names):
        raise RuntimeError(f'NBM {date}{cycle} f{fh:03d} lacks {", ".join(set(names) - raws.keys())}')
    out = {}
    for name, raw in raws.items():
        a, p = M.decode(raw)
        (a,), inside = sample([a], p, *member_cells())
        out[name] = np.where(inside, a * (39.3701 if name == 'ASNOW' else 1 / 25.4), np.nan)
    return out


_cells = None


def member_grid():
    """Grid of the newest members on disk, which NBM is put on; None before there are any."""
    run = M.newest('conus')
    return run and M.store_index(M.store_path(*run, 'conus'))['grid']


def member_cells():
    global _cells
    if _cells is None:
        _cells = M.coarse_points(member_grid(), STEP)
    return _cells


def snowy(t):
    """Whether it is the season snow is followed in."""
    return time.gmtime(t).tm_mon in (10, 11, 12, 1, 2, 3, 4, 5)


def fetch_snow(t):
    """The snow of the hour ending t, from the hourly NBM run an hour before it."""
    if not snowy(t) or t in held('snow'):
        return False
    got = nbm_hour(*M.run_name(t - 3600), 1, ('ASNOW',))
    if got:
        write_tiles(os.path.join(DIR, f'snow.{stamp(t)}.bin'), whole(got['ASNOW'], SNOW_SCALE)[None], grid=member_grid())
    return bool(got)


def fetch_nbm(t0):
    """NBM's 36 hours from the run at t0: rain, and in the season then snow, on one axis."""
    run = M.run_name(t0)
    if t0 in held('nbm') or not http_exists(M.NBM_URL.format(date=run[0], cycle=run[1], fh=NBM_LAST, nbm='co') + '.idx'):
        return False
    names = ('APCP', 'ASNOW') if snowy(t0) else ('APCP',)
    lat, _ = member_cells()
    out = np.empty((len(names) * NBM_LAST, *lat.shape), np.int16)

    def one(fh):
        got = nbm_hour(*run, fh, names)
        if got is None:
            raise RuntimeError(f'NBM {stamp(t0)} f{fh:03d} is not published')
        for k, n in enumerate(names):
            out[k * NBM_LAST + fh - 1] = whole(got[n], SNOW_SCALE if n == 'ASNOW' else RAIN_SCALE)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(one, range(1, NBM_LAST + 1)))
    write_tiles(os.path.join(DIR, f'nbm.{stamp(t0)}.bin'), out, grid=member_grid())
    return True


def fetch_hrrr(now):
    """HRRR's newest run totals, once its last hour is out: at the first hours (one of them is now) and the members'."""
    global _hrrr
    newest = int((now - 80 * 60) // 3600) * 3600
    for t0 in range(newest, newest - 2 * 3600, -3600):
        if _hrrr and _hrrr['start'] >= t0:
            return False
        date, cycle = M.run_name(t0)
        if not http_exists(HRRR_URL.format(date=date, cycle=cycle, fh=HRRR_LAST) + '.idx'):
            continue
        hours = [h for h in range(1, HRRR_LAST + 1) if h <= HRRR_MAX_AGE_H or h == HRRR_LAST or (t0 // 3600 + h) % 3 == 0]

        def one(h):
            raws = M.fetch_messages(HRRR_URL.format(date=date, cycle=cycle, fh=h), {'APCP': ('surface', M.total_step(h))})
            if not raws:
                raise RuntimeError(f'HRRR {date}{cycle} f{h:02d} has no run total')
            a, p = M.decode(raws['APCP'])
            return whole(a[::STEP, ::STEP] / 25.4, RAIN_SCALE), p
        with ThreadPoolExecutor(4) as pool:
            got = list(pool.map(one, hours))
        _hrrr = {'start': t0, 'hours': hours, 'total': np.stack([a for a, _ in got]), 'grid': got[0][1]}
        return True
    return False


def prune(now):
    for kind, hours in (('fell', KEEP_H), ('snow', KEEP_H), ('nbm', NBM_KEEP_H)):
        for t, name in held(kind).items():
            if now - t > (hours + 2) * 3600:
                os.remove(os.path.join(DIR, name))


def keep_current():
    """Every minute: the last hours as they come out, better ones as those do, and the runs."""
    while True:
        now = time.time()
        last = int(now // 3600) * 3600
        jobs = [(fetch_hrrr, now)]
        fell, snow, grid = held('fell'), held('snow'), member_grid()
        if grid:
            jobs += [(fetch_nbm, t0) for t0 in (last // 21600 * 21600 - k * 21600 for k in range(NBM_KEEP_H // 6)) if now - t0 > 3600]
        for k in range(KEEP_H):
            t = last - k * 3600
            # all the gauges are in within the hour as a rule: past six, what is here is what there is
            if t not in fell or fell[t].split('.')[2] != str(len(QPE) - 1) and k < 6:
                jobs.append((fetch_fell, t, now))
            if grid and t not in snow:
                jobs.append((fetch_snow, t))
        for fn, *args in jobs:
            try:
                fn(*args)
            except Exception as err:  # noqa: BLE001 - the next pass tries again
                print(f'[RAIN] {fn.__name__} {M.run_name(args[0])}: {err}', flush=True)
        try:
            prune(now)
        except OSError as err:
            print(f'[RAIN] prune: {err}', flush=True)
        time.sleep(max(5, 60 - (time.time() - now)))


# ============ At a point ============

def hrrr_at(lat, lon, now):
    """{'start', 'hours', 'total' (inches)} of HRRR's newest run, None without one fresh enough to know this hour."""
    h = _hrrr
    if not h or now // 3600 * 3600 - h['start'] > HRRR_MAX_AGE_H * 3600:
        return None
    fi, fj = (float(x) / STEP for x in grid_ij(h['grid'], lat, lon))
    n, ny, nx = h['total'].shape
    if not (0 <= fi <= nx - 1 and 0 <= fj <= ny - 1):
        return None
    j, i = min(int(fj), ny - 2), min(int(fi), nx - 2)
    v = between((h['total'][:, j:j + 2, i:i + 2], (fj - j, fi - i)))
    return {'start': h['start'], 'hours': h['hours'], 'total': v / RAIN_SCALE} if np.isfinite(v).all() else None


def hours_fell(lat, lon, last, n):
    """(inches in each of the n hours back from the one ending `last`, newest first; the same of snow), NaN unknown."""
    rain, snow = np.full(n, np.nan), np.full(n, np.nan)
    rows, cols, north, west, res = QPE_GRID
    cell = lambda meta: ((north - lat) / (res * THIN) - 0.5, (lon - west) / (res * THIN) - 0.5)
    for kind, out in (('fell', rain), ('snow', snow)):
        for t, name in held(kind).items():
            k = (last - t) // 3600
            if not 0 <= k < n:
                continue
            try:
                got = read_tiles(os.path.join(DIR, name), cell if kind == 'fell' else on_grid(lat, lon))
            except FileNotFoundError:               # a better one just took its place
                continue
            if got and kind == 'fell':
                c, (wy, wx) = got
                x = c[0, round(wy), round(wx)]
                out[k] = np.nan if x == GONE else x / MM_SCALE / 25.4
            elif got:
                out[k] = between(got)[0] / SNOW_SCALE
    return rain, snow


def fell(lat, lon, begin, end):
    """Inches fallen between two whole hours, None when one of them is unknown."""
    n = (end - begin) // 3600
    rain = hours_fell(lat, lon, end, n)[0] if 0 < n <= KEEP_H else np.array([np.nan])
    return float(rain.sum()) if np.isfinite(rain).all() else None


def nbm_at(lat, lon, t0):
    """(rain, snow) inches in each of NBM's 36 hours from t0, snow None out of season; None without them."""
    name = held('nbm').get(t0)
    try:
        v = name and between(read_tiles(os.path.join(DIR, name), on_grid(lat, lon)))
    except FileNotFoundError:
        v = None
    if v is None or not np.isfinite(v).all():
        return None
    return v[:NBM_LAST] / RAIN_SCALE, v[NBM_LAST:] / SNOW_SCALE if len(v) > NBM_LAST else None


# ============ The storm ============

DRY_H = 6                                           # hours without rain that end one
WET, WET_BLOCK, WET_NBM = 0.01, 0.02, 0.01          # inches: an hour of radar, 3 h of a member, an hour of NBM
SNOW_HOUR, SNOW_BLOCK = 0.05, 0.1
root = lambda x: np.sqrt(np.maximum(x, 0))
square = lambda x: float(max(0, x) ** 2)


def until(wet, gap):
    """How many steps to the last wet one before `gap` dry in a row."""
    n = dry = 0
    for k, w in enumerate(wet):
        n, dry = (k + 1, 0) if w else (n, dry + 1)
        if dry == gap:
            break
    return n


def ahead(pt, nbm, h):
    """What each source, the members then NBM, makes of the storm from h hours into its run on, hours counted from then:
    {'end', 'rest' (up to its own end), 'till' (up to the last of the ends), 'start' (None: dry), 'snow': rest of it, 'hours': inches an hour, the members' mean and NBM's as one}."""
    k, off = int(h // 3), int(h % 3)
    part = np.ones(len(M.LEADS) - k)
    part[0] = (3 - off) / 3                         # of the 3 hours it is in the middle of
    by3 = lambda name: np.diff(pt['vals'][M.VALS.index(name)][pt['members']], axis=1, prepend=0).clip(0)[:, k:]
    rain, snow = by3('qpf'), by3('sno') if nbm[1] is not None else None
    end, rest, start, white = [], [], [], []
    for m, whole3 in enumerate(rain):
        x = whole3 * part
        wet = x >= WET_BLOCK
        n = until(wet, 2)
        end.append(max(0, 3 * n - off - 1) if n else 0)
        rest.append(x[:n].sum())
        start.append(max(0, 3 * int(np.argmax(wet)) - off) if n else None)
        if snow is not None:
            s = snow[m] * part
            white.append(s[:until((s >= SNOW_BLOCK) | wet, 2)].sum())
    x = nbm[0][h:]
    wet = x >= WET_NBM
    n = until(wet, DRY_H)
    end.append(n)
    rest.append(x[:n].sum())
    start.append(int(np.argmax(wet)) if n else None)
    last = max(end)
    till = [*(rain * part)[:, :math.ceil((last + off) / 3)].sum(1), x[:last].sum()]
    if snow is not None:
        s = nbm[1][h:]
        white.append(s[:until((s >= SNOW_HOUR) | wet, DRY_H)].sum())
    mean = np.repeat(rain.mean(0) / 3, 3)[off:]
    both = np.where(np.arange(len(mean)) < len(x), (mean + np.pad(x, (0, max(0, len(mean) - len(x))))[:len(mean)]) / 2, mean)
    return {'end': np.array(end), 'rest': np.array(rest), 'till': np.array(till), 'start': start, 'snow': np.array(white), 'hours': both}


def halves(x):
    """The members' mean and NBM at half each, in square roots."""
    return (root(x[:-1]).mean() + root(x[-1])) / 2


def to_come(a, south, rest='rest'):
    """[low, middle, high] inches still to fall and [first, last] hour it may end. With rest 'till' the range held
    90% of the time by the last of those hours, 83% until 6 dry ones; the end 85-87% (gauges 81%)."""
    first, last = math.floor(0.8 * a['end'].min()), int(a['end'].max()) + 1
    c, w = halves(a[rest]), min(last - first, 36)
    mid = square(0.02 + 0.90 * c)
    return [min(mid, square(-0.14 + 0.87 * c - 0.009 * w - 0.20 * south * c)), mid,
            max(mid, square(0.21 + 0.89 * c + 0.015 * w + 0.30 * south * c))], [first, last]


def heaviest(a, raining):
    """First of the 3 hours in a row with the most rain, None when no 3 stand out or they are too far off to name."""
    e = a['end'].astype(float)
    order, w = np.argsort(e, kind='stable'), np.array([1.0] * (len(e) - 1) + [2.0])
    c = np.cumsum(w[order]) - w[order] / 2
    mid = np.interp(0.5, c / w.sum(), e[order])
    p = a['hours'][:max(0, math.ceil(mid))]
    if len(p) < 3 or p.sum() < 0.10 or raining and mid < 6:
        return None
    three = np.convolve(p, np.ones(3), 'valid')
    k = int(np.argmax(three))
    later = np.convolve(a['hours'][:int(e.max())], np.ones(3), 'valid').max()       # by the last of the ends
    return k if three[k] >= max(0.4 * p.sum(), later - 1e-9) and k <= (6 if raining else 9) else None


def snow_range(z):
    """Whole inches 8 in 10 snowfalls of about z land in; the measurements themselves differ by 0.7 a few miles apart."""
    low, high = round(square(-0.55 + 0.78 * root(z))), round(square(0.75 + 0.90 * root(z)))
    return [low, max(high, low + 1)]


def at_hour(run, nbm, rain, snow, h, south):
    """The storm h hours into a run, from the hours of rain and snow fallen up to then (newest first), or None when
    the ones that matter are unknown. 'enter' and 'leave' say whether it is one worth following."""
    def back(wet, known):
        n = until(wet, DRY_H)
        return n if known[:n + DRY_H].all() and len(known) >= DRY_H else None
    n = back(rain >= WET, np.isfinite(rain))
    if n is None:
        return None
    a = ahead(run, nbm, h)
    so, (come, ends) = float(rain[:n].sum()), to_come(a, south)
    white, m = None, n
    if nbm[1] is not None:
        m = back((rain >= WET) | (snow >= SNOW_HOUR), np.isfinite(rain) & np.isfinite(snow))
        if m is not None:
            x, rest = float(snow[:m].sum()), float(halves(a['snow']) ** 2)
            white = {'so': x, 'total': x + rest, 'rest': rest}
        elif halves(a['snow']) ** 2 + np.nansum(snow[:DRY_H]) >= 1:
            return None                             # a snowstorm told as rain
        else:
            m = n
    wet = bool(rain[0] >= WET)
    enter = so + come[1] >= 0.25 and (wet or bool((a['rest'] >= 0.10).all()))
    so = float(rain[:m].sum())                      # over the hours the snow is told of
    if white:
        falling = wet or bool(snow[0] >= SNOW_HOUR)
        enter = enter or white['total'] >= 2 and (falling or bool((a['snow'] >= 1).all()))
        wet = falling
    leave = not m and come[1] < 0.10 and (not white or white['rest'] < 1) and not enter
    come = to_come(a, south, 'till')[0]             # told beside the last hour it may end
    return {'so': so, 'come': come, 'ends': ends, 'snow': white, 'wet': wet, 'began': m > 0, 'enter': enter, 'leave': leave, 'ahead': a}


def storm(lat, lon, now, pts):
    """The storm on now or about to be, None without one: in inches, whole hours as epochs.
      time       the hour it is told as of
      state      'soon' (nothing yet), 'on', 'over' (dry since, nothing more to speak of)
      so         fallen since it began, good to about 30% from an inch up, 50% under half an inch
      come       still to fall [low, middle, high]
      starts, ends   [first, last]; heavy: the start of its heaviest 3 hours, 'now' within 2 h
      snow       {'so', 'total'}: [low, high] whole inches, None under an inch; mostly: more of it than rain
    Followed from 12 hours back, so it neither comes nor goes with a single hour. pts: members.point() of the runs, newest first."""
    t = int(now // 3600) * 3600
    rain, snow = hours_fell(lat, lon, t, KEEP_H)
    if not np.isfinite(rain[0]):                    # that hour is not in yet
        t, rain, snow = t - 3600, rain[1:], snow[1:]
    if not np.isfinite(rain[:DRY_H]).all():
        return None
    runs = [(p, nbm) for p in pts for nbm in [nbm_at(lat, lon, p['start'])] if nbm]
    for run, nbm in runs:                           # an hour of snow comes later than the radar's: the newest run's own till then
        h = (t - run['start']) // 3600 - np.arange(len(snow))
        gap = np.isnan(snow) & (h > 0) & (h <= NBM_LAST) if nbm[1] is not None else []
        if np.any(gap):
            snow = np.where(gap, nbm[1][h.clip(1, NBM_LAST) - 1], snow)
    on, s = False, None
    for k in range(12, -1, -1):
        u = t - k * 3600
        run = next((r for r in runs if u - r[0]['start'] >= 4 * 3600), None)
        s = run and at_hour(*run, rain[k:], snow[k:], (u - run[0]['start']) // 3600, lat < 33) \
            if run and u - run[0]['start'] < 24 * 3600 else None
        on = bool(s) and (s['enter'] or on and not s['leave'])
    if not on:
        return None
    a = s['ahead']
    white = s['snow'] if s['snow'] and s['snow']['total'] >= 1 else None
    over = s['began'] and not s['wet'] and s['come'][1] < 0.05 and not (white and white['rest'] >= 1)
    if over and not white and s['so'] < 0.1:         # it came to nothing
        return None
    out = {'time': t, 'state': 'over' if over else 'on' if s['began'] else 'soon', 'so': round(s['so'], 2),
           'come': [round(float(x), 2) for x in s['come']]}
    if not over:
        out['ends'] = [t + 3600 * x for x in s['ends']]
        k = heaviest(a, s['began'])
        if k is not None:
            out['heavy'] = 'now' if s['began'] and k <= 2 else t + 3600 * k
    if not s['began'] and None not in a['start']:
        out['starts'] = [t + 3600 * min(a['start']), t + 3600 * (max(a['start']) + 2)]
    if white:
        out['snow'] = {'so': snow_range(white['so']) if white['so'] >= 1 else None, 'total': snow_range(white['total']),
                       'mostly': white['total'] / 10 >= (s['so'] + s['come'][1]) / 2}
    return out

