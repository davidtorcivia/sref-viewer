"""
Every REFS member at every point: the ensemble behind the plumes, ranges and odds.

NOAA publishes the five RRFS ensemble members' surface fields (rrfsens.*) about 3.6
hours after each 00/06/12/18Z cycle. Once a cycle is out, the fields the app uses are
fetched by byte range for every member, the deterministic RRFS and the matching NBM
run, thinned to every other cell (~6 km; all of Hawaii's 2.5 km cells), and written as
one file of small compressed chunks: any address then reads its members in
milliseconds, without a station list.

A coarse copy (~30 km) stays for four days and is scored against what happened
(RTMA, gauge-corrected radar) as each hour comes in. calibrate.py turns those scores
into the ranges and odds served from here.

To make the starting state, seed.npz, again from the archive:

    python3 members.py train 20260910 20260926 warm.npz
    python3 members.py train 20261130 20261219 cold.npz
    python3 members.py mix cold.npz warm.npz seed.npz     # then train_snow.py
"""

import calendar
import gzip
import json
import math
import os
import re
import shutil
import struct
import sys
import threading
import time
import urllib.error
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed

import eccodes as ec
import numpy as np

import calibrate as C
from grib import grid_ij, grid_params, grid_values, http_exists, http_get, sample

S3 = 'https://noaa-rrfs-ops-pds.s3.amazonaws.com'
MEMBER_URL = os.environ.get('REFS_MEMBER_URL', S3 + '/rrfsens.{date}/{cycle}/m{m:03d}/rrfs.t{cycle}z.m{m:03d}.2dfldnomads.{res}.f{fh:03d}.{dom}.grib2')
DET_URL = os.environ.get('REFS_DET_URL', S3 + '/rrfs.{date}/{cycle}/rrfs.t{cycle}z.2dfld.{res}.f{fh:03d}.{dom}.grib2')
NBM_URL = os.environ.get('REFS_NBM_URL', 'https://noaa-nbm-grib2-pds.s3.amazonaws.com/blend.{date}/{cycle}/core/blend.t{cycle}z.core.f{fh:03d}.{nbm}.grib2')
RTMA_URL = os.environ.get('RTMA_RU_URL', 'https://noaa-rtma-pds.s3.amazonaws.com/rtma2p5_ru.{date}/rtma2p5_ru.t{cycle}z.2dvaranl_ndfd.grb2')
QPE_URL = os.environ.get('QPE_URL', 'https://noaa-mrms-pds.s3.amazonaws.com/CONUS/MultiSensor_QPE_03H_Pass2_00.00/{date}/'
                         'MRMS_MultiSensor_QPE_03H_Pass2_00.00_{date}-{cycle}0000.grib2.gz')
DIR = os.environ.get('MEMBERS_DIR', os.path.join(os.environ.get('CACHE_DIR', '/data/refs-cache'), 'members'))
STATE_FILE = os.environ.get('CALIBRATION_FILE', '/data/refs-calibration.npz')
SEED_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'seed.npz')
LAND_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'us_mask.npz')     # train_snow.py makes it

CYCLES = ('00', '06', '12', '18')
LEADS = [int(h) for h in C.LEADS]
MEMBERS = 5
NM, RRFS, NBM = MEMBERS, MEMBERS, MEMBERS + 1       # member axis: 5 members, RRFS, NBM
RUNS = MEMBERS + 2
DOMS = {'conus': {'res': '3km', 'nbm': 'co', 'step': 2}, 'hi': {'res': '2p5km', 'nbm': 'hi', 'step': 1}}
COARSE = 5                                          # stored cells per learning cell (30 km)
VALS = ('tmp', 'wnd', 'qpf', 'sno', 'gst')          # deg F, mph, inches since the run began (both), mph
SCALE = np.array([10, 10, 1000, 100, 10], np.float32)   # int16 steps per unit
GONE = -32768
CHUNK = 32
PTYPES = ('CSNOW', 'CRAIN', 'CFRZR', 'CICEP')       # one bit each, in this order
KEEP_H = 30                                         # run age: the newest and the ones Compare draws (27 h)
COARSE_KEEP_H = 96
ASKED_KEPT = 6                                      # older runs kept on disk (~150 MB each)
LATE_H = 8                                          # a file still missing this long after the run is not coming
MIN_MEMBERS = 3
TRUTH_LAG_S = 80 * 60                               # gauge-corrected radar posts ~60 min after its hour
VERSION = 1                                         # of the coarse and truth files
STORE_VERSION = 2

_locks_guard = threading.Lock()
_locks = {}
progress = {}                                       # '2026122200' -> {'done', 'of', 'since'}
_state = None                                       # the calibration in use; replaced whole, never edited in place


def _lock(key):
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def run_time(date, cycle):
    return calendar.timegm(time.strptime(f'{date}{cycle}', '%Y%m%d%H'))


def run_name(t):
    g = time.gmtime(t)
    return time.strftime('%Y%m%d', g), time.strftime('%H', g)


def store_path(date, cycle, dom):
    return os.path.join(DIR, f'{date}{cycle}.{dom}.v{STORE_VERSION}.bin')


def coarse_path(date, cycle, root=None):
    return os.path.join(root or DIR, f'{date}{cycle}.coarse.v{VERSION}.npz')


# ============ Fetching ============

def total_step(fh):
    """How .idx names a run total: whole days read in days."""
    return f'0-{fh // 24} day acc fcst' if fh % 24 == 0 else f'0-{fh} hour acc fcst'


def fetch_messages(url, wanted):
    """{name: GRIB message} for wanted {name: (level, step)}, or None when the file is not
    published. Neighbouring messages come in one request; a missing one is left out."""
    try:
        rows = [r.split(':') for r in http_get(url + '.idx').decode().splitlines()]
    except urllib.error.HTTPError as err:
        if err.code in (403, 404):
            return None
        raise
    spans = []
    for i, r in enumerate(rows):
        # the text after the step is the member's tag (ENS=+1) or, in NBM, what else the message is (ens std dev)
        if wanted.get(r[3]) == (r[4], r[5]) and (r[6] == '' or r[6].startswith('ENS=')):
            spans.append((r[3], int(r[1]), int(rows[i + 1][1]) if i + 1 < len(rows) else None))
    out, k = {}, 0
    while k < len(spans):
        n = k + 1
        while n < len(spans) and spans[n][1] == spans[n - 1][2]:
            n += 1
        a, b = spans[k][1], spans[n - 1][2]
        raw = http_get(url, headers={'Range': f'bytes={a}-{"" if b is None else b - 1}'}, timeout=120)
        for name, x, y in spans[k:n]:
            out[name] = raw[x - a:None if y is None else y - a]
        k = n
    return out


def decode(raw):
    """((ny, nx) values with NaN where missing, grid parameters)"""
    g = ec.codes_new_from_message(raw)
    try:
        p = grid_params(g)
        a = grid_values(g, p).astype(np.float32)
        a[np.abs(a) > 9000] = np.nan
        return a, p
    finally:
        ec.codes_release(g)


def lat_lon(p, i, j):
    """Latitude and longitude of grid columns i and rows j: grid_ij the other way."""
    lat1, lon1 = p['latitudeOfFirstGridPointInDegrees'], p['longitudeOfFirstGridPointInDegrees']
    if p['gridType'] == 'mercator':
        k = p['radius'] * math.cos(math.radians(p['LaDInDegrees']))
        y = k * math.log(math.tan(math.pi / 4 + math.radians(lat1) / 2)) + j * p['DyInMetres']
        return np.degrees(2 * np.arctan(np.exp(y / k)) - np.pi / 2), (lon1 + np.degrees(i * p['DxInMetres'] / k) + 180) % 360 - 180
    phi0, lam0, r = math.radians(p['LaDInDegrees']), math.radians(p['LoVInDegrees']), p['radius']
    n = math.sin(phi0)
    F = math.cos(phi0) * math.tan(math.pi / 4 + phi0 / 2) ** n / n
    rho1 = r * F / math.tan(math.pi / 4 + math.radians(lat1) / 2) ** n
    th = n * ((math.radians(lon1) - lam0 + math.pi) % (2 * math.pi) - math.pi)
    x, y = rho1 * math.sin(th) + i * p['DxInMetres'], -rho1 * math.cos(th) + j * p['DyInMetres']
    rho, theta = np.hypot(x, y), np.arctan2(x, -y)
    return np.degrees(2 * np.arctan((r * F / rho) ** (1 / n)) - np.pi / 2), (np.degrees(lam0 + theta / n) + 180) % 360 - 180


def fetch_hour(date, cycle, dom, run, fh):
    """One run's file at one hour: ({val: full-grid array}, ptype bits or None, grid), or None if not published."""
    d = DOMS[dom]
    inst = f'{fh} hour fcst'
    if run == NBM:
        url = NBM_URL.format(date=date, cycle=cycle, fh=fh, nbm=d['nbm'])
        want = {'TMP': ('2 m above ground', inst), 'WIND': ('10 m above ground', inst)}
        if dom == 'conus':
            want['GUST'] = ('10 m above ground', inst)
            if fh % 6 == 0:                         # by 6 hours: add_up() makes run totals of them
                want.update(dict.fromkeys(('APCP', 'ASNOW'), ('surface', f'{fh - 6}-{fh} hour acc fcst')))
    else:
        url = (DET_URL if run == RRFS else MEMBER_URL).format(date=date, cycle=cycle, m=run + 1, fh=fh, res=d['res'], dom=dom)
        want = {'TMP': ('2 m above ground', inst), 'UGRD': ('10 m above ground', inst), 'VGRD': ('10 m above ground', inst),
                'APCP': ('surface', total_step(fh)), 'ASNOW': ('surface', total_step(fh)),
                **{t: ('surface', inst) for t in PTYPES}}
        if dom == 'conus' and run != RRFS:
            want['GUST'] = ('surface', inst)
    raws = fetch_messages(url, want)
    if raws is None:
        return None
    if len(raws) < len(want):
        raise RuntimeError(f'{url.rsplit("/", 1)[1]} lacks {", ".join(want.keys() - raws.keys())}')
    a, p = {}, None
    for name, raw in raws.items():
        a[name], p = decode(raw)
    out = {}
    if 'TMP' in a:
        out['tmp'] = (a['TMP'] - 273.15) * 1.8 + 32
    if 'WIND' in a:
        out['wnd'] = a['WIND'] * 2.23694
    if 'UGRD' in a and 'VGRD' in a:
        out['wnd'] = np.hypot(a['UGRD'], a['VGRD']) * 2.23694
    if 'GUST' in a:
        out['gst'] = a['GUST'] * 2.23694
    if 'APCP' in a:
        out['qpf'] = a['APCP'] / 25.4
    if 'ASNOW' in a:
        out['sno'] = a['ASNOW'] * 39.3701
    bits = None
    if all(t in a for t in PTYPES):
        bits = sum((np.nan_to_num(a[t]) >= 0.5).astype(np.uint8) << k for k, t in enumerate(PTYPES))
    return out, bits, p


# ============ The store ============

def pack(a):
    """int16 (..., leads, y, x) -> bytes: hour-to-hour differences, high and low bytes apart."""
    d = np.diff(a.astype(np.int32), axis=-3, prepend=0).astype(np.uint16)
    return np.concatenate([(d >> 8).astype(np.uint8).ravel(), (d & 255).astype(np.uint8).ravel()]).tobytes()


def unpack(raw, shape):
    b = np.frombuffer(raw, np.uint8).reshape(2, -1).astype(np.uint16)
    return np.cumsum(((b[0] << 8) | b[1]).reshape(shape), axis=-3, dtype=np.uint16).astype(np.int16)


def on_disk(fp):
    """Before a rename: or a power cut can leave the new name on an empty file."""
    fp.flush()
    os.fsync(fp.fileno())


def save_npz(path, **arrays):
    with open(path + '.tmp', 'wb') as fp:
        np.savez_compressed(fp, **arrays)
        on_disk(fp)
    os.replace(path + '.tmp', path)


def write_store(path, vals, bits, meta):
    """vals (4, runs, leads, ny, nx) int16 and bits (runs, leads, ny, nx) uint8 as chunks of
    CHUNK cells plus one of overlap (so a point never needs two), then an index, then its length."""
    ny, nx = vals.shape[-2:]
    tmp = f'{path}.{threading.get_ident()}.tmp'
    offsets = []

    def one(cj):
        out = []
        for ci in range(0, nx, CHUNK):
            s = np.s_[..., cj:cj + CHUNK + 1, ci:ci + CHUNK + 1]
            out.append(zlib.compress(pack(np.asarray(vals[s])) + np.asarray(bits[s]).tobytes(), 5))
        return out
    try:
        with open(tmp, 'wb') as fp, ThreadPoolExecutor(max_workers=4) as pool:
            for row in pool.map(one, range(0, ny, CHUNK)):
                for body in row:
                    offsets.append((fp.tell(), len(body)))
                    fp.write(body)
            index = json.dumps({**meta, 'ny': ny, 'nx': nx, 'chunks': offsets}).encode()
            fp.write(index + struct.pack('<I', len(index)))
            on_disk(fp)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def read_index(path):
    with open(path, 'rb') as fp:
        fp.seek(-4, os.SEEK_END)
        n = struct.unpack('<I', fp.read(4))[0]
        fp.seek(-4 - n, os.SEEK_END)
        return json.loads(fp.read(n))


_index_cache = {}


def store_index(path):
    m = os.path.getmtime(path)
    hit = _index_cache.get(path)
    if not hit or hit[0] != m:
        hit = _index_cache[path] = (m, read_index(path))
        for k in [k for k in list(_index_cache) if not os.path.exists(k)]:
            _index_cache.pop(k, None)
    return hit[1]


def read_point(date, cycle, lat, lon, dom):
    """{'vals': (4, runs, leads) floats, 'bits': (runs, leads), 'members': [...]} between the four
    stored cells around a point; None off the grid."""
    path = store_path(date, cycle, dom)
    ix = store_index(path)
    fi, fj = (float(x) / ix['step'] for x in grid_ij(ix['grid'], lat, lon))
    ny, nx = ix['ny'], ix['nx']
    if not (0 <= fi <= nx - 1 and 0 <= fj <= ny - 1):
        return None
    i, j = min(int(fi), nx - 2), min(int(fj), ny - 2)
    ci, cj = i // CHUNK, j // CHUNK
    off, size = ix['chunks'][cj * math.ceil(nx / CHUNK) + ci]
    with open(path, 'rb') as fp:
        fp.seek(off)
        raw = zlib.decompress(fp.read(size))
    h, w = min(CHUNK + 1, ny - cj * CHUNK), min(CHUNK + 1, nx - ci * CHUNK)
    shape = (len(VALS), RUNS, len(LEADS), h, w)
    cut = 2 * int(np.prod(shape))
    a = unpack(raw[:cut], shape)
    bits = np.frombuffer(raw[cut:], np.uint8).reshape(shape[1:])
    y, x, wy, wx = j - cj * CHUNK, i - ci * CHUNK, fj - j, fi - i
    q = a[..., y:y + 2, x:x + 2].astype(np.float64)
    q[q == GONE] = np.nan
    v = (q * np.outer([1 - wy, wy], [1 - wx, wx])).sum((-2, -1)) / SCALE[:, None, None]
    # rain falls or it does not: the nearest cell's types, not a mix
    return {'vals': v, 'bits': bits[..., y + round(wy), x + round(wx)].astype(int), 'members': ix['members']}


def available(date, cycle, dom='conus'):
    """(members (0-4) whose last hour is up, whether NBM's is). Raises when S3 could not say."""
    d = DOMS[dom]
    urls = [MEMBER_URL.format(date=date, cycle=cycle, m=m + 1, fh=LEADS[-1], res=d['res'], dom=dom) + '.idx' for m in range(MEMBERS)]
    urls.append(NBM_URL.format(date=date, cycle=cycle, fh=LEADS[-1], nbm=d['nbm']) + '.idx')
    with ThreadPoolExecutor(max_workers=len(urls)) as pool:
        ok = list(pool.map(http_exists, urls))
    if None in ok:
        raise RuntimeError('NOAA could not be reached')
    return [m for m, x in enumerate(ok[:MEMBERS]) if x], ok[-1]


def ready(date, cycle, dom='conus'):
    """The members to build a run from, [] while it is worth waiting for more. Raises like available()."""
    have, nbm = available(date, cycle, dom)
    late = time.time() - run_time(date, cycle) > LATE_H * 3600
    return have if len(have) == MEMBERS and nbm or late and len(have) >= MIN_MEMBERS else []


class Holes(RuntimeError):
    """Too much of a run could not be read."""


RETRY_S = (10, 30, 60)                              # waits before going back for files that failed: outlasts a dropped line


def disk_array(path, dtype, shape):
    """A zeroed array on disk with its room taken at once: a full disk is an error here, not a
    bus error (which would end the whole service) at some later write."""
    a = np.lib.format.open_memmap(path, 'w+', dtype, shape)
    with open(path, 'r+b') as fp:
        os.posix_fallocate(fp.fileno(), 0, os.path.getsize(path))
    return a


def collect(date, cycle, dom, have, step, folder, tick=lambda: None):
    """Fetch and thin every (run, lead) into disk-backed arrays: (vals, bits, grid, the members that
    came whole). Raises Holes when fewer than MIN_MEMBERS did."""
    vals = bits = grid = None

    def job(run, k, stop):
        for attempt in range(3):
            if stop.is_set():
                return None
            try:
                return fetch_hour(date, cycle, dom, run, LEADS[k])
            except Exception as err:  # noqa: BLE001 - S3 hiccups: the later passes come back for it
                if attempt == 2:
                    print(f'[MEMBERS] {date}{cycle} {dom}: {err}', flush=True)
                    return None
                stop.wait(1 + attempt)
    # The members set the grid; NBM (its own grid) is sampled onto it, so it goes last
    for runs in ([*have, RRFS], [NBM]):
        left = [(r, k) for r in runs for k in range(len(LEADS))]
        for wait in (0, *RETRY_S):
            if not left:
                break
            time.sleep(wait)
            pool, stop, failed = ThreadPoolExecutor(max_workers=8), threading.Event(), 0
            asked = {pool.submit(job, *f, stop): f for f in left}
            try:
                for fut in as_completed(asked):
                    run, k = asked.pop(fut)      # a finished file is ~150 MB while anything points at it
                    got = fut.result()
                    if got is None:
                        failed += 1
                        if failed > 24:             # the line is down: wait, rather than ask for the rest
                            break
                        continue
                    left.remove((run, k))
                    tick()
                    out, b, p = got
                    if vals is None:
                        grid = p
                        shape = (RUNS, len(LEADS), math.ceil(p['Ny'] / step), math.ceil(p['Nx'] / step))
                        vals = disk_array(os.path.join(folder, 'v.npy'), np.int16, (len(VALS), *shape))
                        vals[:] = GONE
                        bits = disk_array(os.path.join(folder, 'b.npy'), np.uint8, shape)
                        jj, ii = np.mgrid[0:p['Ny']:step, 0:p['Nx']:step]
                        lat, lon = lat_lon(p, ii, jj)
                    for n, a in out.items():
                        if run == NBM:
                            (a,), inside = sample([a], p, lat, lon)
                            a = np.where(inside, a, np.nan)
                        else:
                            a = a[::step, ::step]
                        v = VALS.index(n)
                        vals[v, run, k] = np.where(np.isfinite(a), np.clip(np.nan_to_num(a) * SCALE[v], -32000, 32000), GONE).round().astype(np.int16)
                    if b is not None:
                        bits[run, k] = b[::step, ::step]
            finally:
                stop.set()
                pool.shutdown(wait=False, cancel_futures=True)
        # A member with an hour missing would leave every total and chance from there on blank: do without it
        for run in {r for r, _ in left if r < MEMBERS}:
            have = [m for m in have if m != run]
            if vals is not None:
                vals[:, run], bits[run] = GONE, 0
        if vals is None or len(have) < MIN_MEMBERS:
            raise Holes(f'{date}/{cycle}Z {dom}: only {len(have)} members could be read')
    add_up(vals)
    return vals, bits, grid, have


def add_up(vals):
    """NBM's 6-hourly rain and snow, as fetched, to totals since the run began, half of each piece at the hours between."""
    for n in ('qpf', 'sno'):
        v = vals[VALS.index(n), NBM]
        piece = v[1::2].astype(np.float32)
        piece[piece == GONE] = np.nan
        total = np.cumsum(piece, 0)
        for k, a in ((slice(1, None, 2), total), (slice(0, None, 2), total - piece / 2)):
            v[k] = np.where(np.isfinite(a), np.minimum(np.nan_to_num(a), 32000), GONE).round().astype(np.int16)


def center(ens, nbm):
    """The forecast line before its learned correction: halfway between the member mean and NBM, which
    beat either alone by 8-15% at every lead (Dec 2026); the members alone where NBM has no value."""
    m = ens.mean(0)
    return np.where(np.isfinite(nbm), (m + nbm) / 2, m)


def summarize(vals, every):
    """What learning needs from a run, on every `every`th cell: line and variance of temperature and
    wind, looks() of the rain since the start and of each 3 h."""
    v = vals[..., ::every, ::every].astype(np.float32)
    v[v == GONE] = np.nan
    v /= SCALE[:, None, None, None, None]
    got = np.isfinite(v[0, :MEMBERS]).any((1, 2, 3))
    ens = v[:, :MEMBERS][:, got]
    out = {}
    for n in C.VARS:
        k = VALS.index(n)
        out[n] = (ens[k].mean(0) + v[k, NBM]) / 2     # NaN without NBM: nothing to learn there
        out[n + '_var'] = ens[k].var(0)
    q = ens[VALS.index('qpf')]
    for kind, x in (('total', q), ('step', np.diff(q, axis=1, prepend=0))):
        out[kind + '_m'], out[kind + '_s'] = C.looks(x)
    return {k: a.astype(np.float16) for k, a in out.items()}


def whole(path):
    """Whether a run's store is there and reads; a damaged one is removed, to be fetched again."""
    if not os.path.exists(path):
        return False
    try:
        return bool(store_index(path))
    except Exception:  # noqa: BLE001 - cut short, or not ours
        os.remove(path)
        return False


def build(date, cycle, dom, have=None):
    """Write a run's store (and the coarse copy for learning). True once it exists, False while not published."""
    path = store_path(date, cycle, dom)
    with _lock(path):
        if whole(path):
            return True
        have = have or ready(date, cycle, dom)
        if not have:
            return False
        os.makedirs(DIR, exist_ok=True)
        folder = path + '.build'
        shutil.rmtree(folder, ignore_errors=True)
        os.makedirs(folder)
        key, t0 = f'{date}{cycle}', time.time()
        note = {'done': 0, 'of': (len(have) + 2) * len(LEADS), 'since': t0}
        if dom == 'conus':
            progress[key] = note

        def tick():
            note['done'] += 1
        try:
            vals, bits, grid, have = collect(date, cycle, dom, have, DOMS[dom]['step'], folder, tick)
            if dom == 'conus':
                save_npz(coarse_path(date, cycle), grid=json.dumps(grid), **summarize(vals, COARSE))
            write_store(path, vals, bits, {'grid': grid, 'step': DOMS[dom]['step'], 'members': have})
            print(f'[MEMBERS] {date}{cycle} {dom}: {len(have)} members, {os.path.getsize(path) / 1e6:.0f} MB, '
                  f'{time.time() - t0:.0f} s', flush=True)
            return True
        finally:
            vals = bits = None
            shutil.rmtree(folder, ignore_errors=True)
            if progress.get(key) is note:
                del progress[key]


_wanted = threading.Lock()


def request(date, cycle, dom):
    """Start fetching an older run someone asked for, one at a time. False when it is not published;
    raises when NOAA could not be asked."""
    if not 0 < time.time() - run_time(date, cycle) < 400 * 86400 or not ready(date, cycle, dom):
        return False

    def go():
        try:
            build(date, cycle, dom)
            trim_asked(time.time())
        except Exception as err:  # noqa: BLE001 - the next request tries again
            print(f'[MEMBERS] {date}{cycle} {dom}: {err}', flush=True)
        finally:
            _wanted.release()
    if _wanted.acquire(blocking=False):
        threading.Thread(target=go, daemon=True).start()
    return True


def trim_asked(now):
    """Runs too old for keep_current() are here because someone asked: only the last few of them stay."""
    old = [p for dom in DOMS for d, c in built(dom) if now - run_time(d, c) > KEEP_H * 3600 for p in [store_path(d, c, dom)]]
    for p in sorted(old, key=os.path.getmtime)[:-ASKED_KEPT]:
        os.remove(p)


def built(dom='conus'):
    """(date, cycle) of every run on disk, newest first."""
    try:
        names = os.listdir(DIR)
    except OSError:
        return []
    return [(n[:8], n[8:10]) for n in sorted(names, reverse=True) if re.fullmatch(rf'\d{{10}}\.{dom}\.v{STORE_VERSION}\.bin', n)]


def prune(now):
    for n in os.listdir(DIR):
        m = re.match(r'(\d{8})(\d\d)\.(\w+)\.v(\d+)\.', n)
        path = os.path.join(DIR, n)
        if not m or not os.path.isfile(path):
            continue
        age = (now - run_time(m[1], m[2])) / 3600
        learning = m[3] in ('coarse', 'truth')
        # an older run someone asked for stays half a day
        if int(m[4]) != (VERSION if learning else STORE_VERSION) or age > (COARSE_KEEP_H if learning else KEEP_H) and now - os.path.getmtime(path) > 12 * 3600:
            os.remove(path)


# ============ Learning ============

def state():
    """The calibration in use: what this server learned, else the one shipped with it."""
    global _state
    if _state is None:
        seed = C.load(SEED_FILE)
        s = C.load(STATE_FILE, seed)
        if s is None and seed is not None:
            s = {**seed, 't': np.array(0.0)}        # the shipped one does not fade until there is news
        _state = s if s is not None else C.new_state(1, 1)
    return _state


def coarse_points(grid, cell):
    jj, ii = np.mgrid[0:grid['Ny']:cell, 0:grid['Nx']:cell]
    return lat_lon(grid, ii, jj)


def on_land(lat, lon):
    """Whether points are within 20 km of a US weather station (GHCN), lower 48. Learned over the sea, Canada and
    Mexico as well, a 50% chance of rain came true 65% of the time at US gauges (Sep-Dec 2026)."""
    with np.load(LAND_FILE) as z:
        m = np.unpackbits(z['us'], axis=1)[:, :int(z['nx'])].astype(bool)
        j, i = (np.round((x - x0) / z['step']).astype(int) for x, x0 in ((lat, z['lat0']), (lon, z['lon0'])))
    ok = (j >= 0) & (i >= 0) & (j < m.shape[0]) & (i < m.shape[1])
    return ok & m[np.where(ok, j, 0), np.where(ok, i, 0)]


def truth(t, lat, lon):
    """What happened at a 3-hourly time: {'tmp', 'wnd', 'step'} on the learning grid, None while not all out."""
    date, cycle = run_name(t)
    wind = ('10 m above ground', 'anl')
    raws = fetch_messages(RTMA_URL.format(date=date, cycle=cycle + '00'), {'TMP': ('2 m above ground', 'anl'), 'UGRD': wind, 'VGRD': wind})
    try:
        q = http_get(QPE_URL.format(date=date, cycle=cycle))
    except urllib.error.HTTPError as err:
        if err.code not in (403, 404):
            raise
        return None
    if not raws or len(raws) < 3:
        return None
    a = {n: decode(r) for n, r in raws.items()}
    v, inside = sample([a[n][0] for n in ('TMP', 'UGRD', 'VGRD')], a['TMP'][1], lat, lon)
    # the lower 48 and its coast: gauges and radar see it, RTMA is anchored to stations there
    ok = inside & (lat > 25) & (lat < 49.2) & (lon > -124.5) & (lon < -67.5)
    g = ec.codes_new_from_message(gzip.decompress(q))
    try:
        ny, nx = ec.codes_get(g, 'Nj'), ec.codes_get(g, 'Ni')
        r = ec.codes_get_values(g).reshape(ny, nx)
        n0, w0 = ec.codes_get(g, 'latitudeOfFirstGridPointInDegrees'), ec.codes_get(g, 'longitudeOfFirstGridPointInDegrees')
        d = ec.codes_get(g, 'iDirectionIncrementInDegrees')
    finally:
        ec.codes_release(g)
    j = np.clip(np.round((n0 - lat) / d).astype(int), 0, ny - 1)
    i = np.clip(np.round(((lon - w0 + 180) % 360 - 180) / d).astype(int), 0, nx - 1)
    rain = r[j, i].astype(np.float32)
    rain[(rain < 0) | ~ok] = np.nan                 # negative: no coverage
    return {'tmp': np.where(ok, (v[0] - 273.15) * 1.8 + 32, np.nan).astype(np.float32),
            'wnd': np.where(ok, np.hypot(v[1], v[2]) * 2.23694, np.nan).astype(np.float32), 'step': rain / 25.4}


def truth_file(t, grid, cell, root):
    """truth(), kept on disk: run totals add up the last 60 hours of it."""
    path = os.path.join(root, f'{"".join(run_name(t))}.truth.v{VERSION}.npz')
    try:
        with np.load(path) as z:
            return {k: z[k] for k in z.files}
    except Exception:  # noqa: BLE001 - not there, or cut short: fetched again
        pass
    got = truth(t, *coarse_points(grid, cell))
    if got:
        save_npz(path, **got)
    return got


def learn_hour(s, t, runs, truths, a_day=len(CYCLES), land=True):
    """Score every run's forecast for time t, then learn from it. runs {start epoch: coarse arrays}, a_day of them;
    land: on_land() of their cells."""
    now = truths.get(t)
    if not now:
        return
    C.age(s, t)
    known = {n: C.bias(s, n, int(t // 3600 % 24)) for n in C.VARS}
    for t0, c in sorted(runs.items()):
        lead = (t - t0) // 3600
        if lead not in LEADS:
            continue
        k = LEADS.index(lead)
        for n in C.VARS:
            C.learn_smooth(s, n, t, lead, c[n][k].astype(np.float32), c[n + '_var'][k].astype(np.float32), now[n], weight=0.25 / a_day, known=known[n], where=land)
        C.learn_wet(s, 'step', lead, c['step_m'][k].astype(np.float32), c['step_s'][k].astype(np.float32), np.where(land, now['step'], np.nan))
        parts = [truths.get(t0 + h * 3600) for h in LEADS[:k + 1]]
        if all(parts):
            C.learn_wet(s, 'total', lead, c['total_m'][k].astype(np.float32), c['total_s'][k].astype(np.float32), np.where(land, sum(p['step'] for p in parts), np.nan))


def load_coarse(path):
    with np.load(path) as z:
        c = {k: z[k] for k in z.files if k != 'grid'}
        return c, json.loads(str(z['grid']))


def learn(now=None, root=None, cell=None, a_day=len(CYCLES)):
    """Learn every hour that has come in since the last time. Returns how many."""
    global _state
    now = now or time.time()
    root, cell = root or DIR, cell or COARSE * DOMS['conus']['step']
    paths = [os.path.join(root, n) for n in sorted(os.listdir(root)) if n.endswith(f'.coarse.v{VERSION}.npz')]
    start = lambda p: run_time(os.path.basename(p)[:8], os.path.basename(p)[8:10])
    if root == DIR:                                 # not an old run a visitor asked for, nor from before a long stop
        paths = [p for p in paths if now - start(p) < COARSE_KEEP_H * 3600]
    copies = {}
    for p in paths:
        try:
            copies[start(p)] = load_coarse(p)
        except Exception as err:  # noqa: BLE001 - one damaged file must not stop the learning
            print(f'[MEMBERS] {os.path.basename(p)} removed: {err}', flush=True)
            os.remove(p)
    if not copies:
        return 0
    s = {k: v.copy() for k, v in state().items()}
    grid = copies[max(copies)][1]
    ny, nx = math.ceil(grid['Ny'] / cell), math.ceil(grid['Nx'] / cell)
    if s['err'].shape[2:] != (ny, nx):
        blank = C.new_state(ny, nx)
        s.update({k: blank[k] for k in ('err', 'cnt')})
    first = max(int(float(s['t'])) + 3 * 3600, min(copies) + 3 * 3600)
    times = range(math.ceil(first / 10800) * 10800, int(now - TRUTH_LAG_S) + 1, 10800)
    if not times:
        return 0
    runs, truths, done = {t0: c for t0, (c, _) in copies.items()}, {}, 0
    land = on_land(*coarse_points(grid, cell))
    # rain totals reach back to the runs' starts
    for t in range(min(runs) + 10800, times[0], 10800):
        truths[t] = truth_file(t, grid, cell, root)
    for t in times:
        truths[t] = truth_file(t, grid, cell, root)
        if not truths[t] and now - t < 12 * 3600:
            break                                   # not posted yet: learned in order, so wait for it
        learn_hour(s, t, runs, truths, a_day, land)
        done += bool(truths[t])
    if done:
        if root == DIR:
            C.save(STATE_FILE, s)
        _state = s
    return done


# ============ Answers ============

def quantiles(kind, m, s, st):
    """(pct, lead) inches for looks() series, never falling along a running total."""
    q = [C.wet_quantiles(st, kind, h, m[k], s[k]) if np.isfinite(m[k]) else None for k, h in enumerate(LEADS)]
    if all(x is None for x in q):
        return None
    a = np.array([x or [np.nan] * len(C.PCTS) for x in q]).T
    return a if kind == 'step' else np.fmax.accumulate(a, axis=1)


def corners(st, grid, cell, lat, lon):
    """Learning cells around a point and their weights; None when the state has no map."""
    ny, nx = st['err'].shape[2:]
    if ny < 2:
        return None
    fi, fj = (float(x) / cell for x in grid_ij(grid, lat, lon))
    i, j = min(max(int(fi), 0), nx - 2), min(max(int(fj), 0), ny - 2)
    wi, wj = np.clip(fi - i, 0, 1), np.clip(fj - j, 0, 1)
    return (np.array([j, j, j + 1, j + 1]), np.array([i, i + 1, i, i + 1])), np.outer([1 - wj, wj], [1 - wi, wi]).ravel()


def newest(dom):
    return next(iter(built(dom)), None)


def point(date, cycle, lat, lon, dom):
    """Everything known about one place from one run: members, best line and ranges per lead. None off the grid."""
    pt = read_point(date, cycle, lat, lon, dom)
    if pt is None:
        return None
    st, t0 = state(), run_time(date, cycle)
    v, got = pt['vals'], pt['members']
    ens = v[:, got]
    near = corners(st, store_index(store_path(date, cycle, dom))['grid'], COARSE * DOMS[dom]['step'], lat, lon) if dom == 'conus' else None
    out = {'start': t0, 'lon': lon, 'members': got, 'vals': v, 'bits': pt['bits'], 'best': {}}
    for n in C.VARS:
        k = VALS.index(n)
        c, q = center(ens[k], v[k, NBM]), np.empty((len(C.PCTS), len(LEADS)))
        for h, lead in enumerate(LEADS):
            if near:
                c[h] -= float((C.bias(st, n, int((t0 // 3600 + lead) % 24), near[0]) * near[1]).sum())
            q[:, h] = C.smooth_quantiles(st, n, 0, lead, None, ens[k][:, h].var(), center=c[h])[1]
        out['best'][n] = {'mid': np.maximum(c, 0) if n == 'wnd' else c, 'q': q}
    for name, x in (('total', since(out, 'rain', t0)), ('snow', since(out, 'snow', t0)),
                    ('step', C.looks(np.diff(ens[VALS.index('qpf')], axis=1, prepend=0)))):
        q = quantiles(name, *x, st)
        if q is not None:
            out['best'][name] = {'mid': q[C.PCTS.index(0.5)], 'q': q}
    return out


def since(pt, name, begin, hrrr=None):
    """C.looks() per lead of the 'rain' (all of it, melted) or 'snow' from `begin` (epoch s) on, NaN up to then: the
    members half of it, NBM the other half, and half of that HRRR's newest rain where given ({'start', 'hours',
    'total'}: rain.hrrr_at()). At US gauges that took 11% off the error of the members alone, 24 h (Sep-Dec 2026)."""
    x = pt['vals'][VALS.index('qpf' if name == 'rain' else 'sno')][[*pt['members'], NBM]]
    a, n, leads = (begin - pt['start']) / 3600, len(pt['members']), np.array(LEADS)
    x = (x - np.array([[np.interp(a, [0, *LEADS], [0, *row])] for row in x])).clip(0)
    x[:, leads <= a] = np.nan
    new = np.full(len(LEADS), np.nan)
    if hrrr and begin in (t := hrrr['start'] + 3600 * np.array(hrrr['hours'])):
        knots = pt['start'] + 3600 * leads
        k = np.flatnonzero((knots > begin) & np.isin(knots, t))
        if len(k):
            total = np.asarray(hrrr['total'], float)
            new[k] = (total[np.searchsorted(t, knots[k])] - total[np.searchsorted(t, begin)]).clip(0)
            new[k[-1] + 1:] = new[k[-1]] + (x[:n, k[-1] + 1:] - x[:n, [k[-1]]]).clip(0).mean(0)      # on with the members past its end
    blend, all3 = np.isfinite(x[n]), np.isfinite(x[n]) & np.isfinite(new)
    w = np.vstack([np.tile(np.where(blend, 0.5, 1) / n, (n, 1)), np.where(all3, 0.25, 0.5 * blend), 0.25 * all3])
    m, s = C.looks(np.vstack([x, new]), w)
    gone = ~np.isfinite(x[:n]).all(0)
    m[gone] = s[gone] = np.nan
    return m, s


def amount(pt, name, begin, end, hrrr=None):
    """[p10, p50, p90] inches of 'rain' or 'snow' between two times (epoch s), or None where the run does not cover them."""
    a, b = (round((t - pt['start']) / 3600) for t in (begin, end))
    if b not in LEADS or not 0 <= a < b:
        return None
    m, s = since(pt, name, begin, hrrr)
    # rain's table goes by how long the amounts add up, snow's by how far ahead the day ends;
    # a total never falls, so it is at least what any hour before it had
    q = [C.wet_quantiles(state(), 'total' if name == 'rain' else 'snow', h - a if name == 'rain' else h, m[k], s[k], (0.1, 0.5, 0.9))
         for k, h in enumerate(LEADS) if a < h <= b and np.isfinite(m[k])]
    return None if not q or None in q or not np.isfinite(m[LEADS.index(b)]) else [round(float(v), 2) for v in np.max(q, 0)]


GUSTS_MPH = (40, 50)                                # 58 mph had no skill on the second day


def gust_chance(pt, begin):
    """{mph: chance of a gust that strong} in the 24 h from begin (epoch s); None where the run does not cover them.
    Learned from airports' peak winds, Oct-Dec 2026: 40 mph said 14% / happened 14%, 50 mph 12% / 10%."""
    t = pt['start'] + 3600 * np.array(LEADS)
    k = np.flatnonzero((t > begin) & (t <= begin + 86400))
    g = pt['vals'][VALS.index('gst')][:, k]
    if len(k) < 7 or not np.isfinite(g[[*pt['members'], NBM]]).all():
        return None
    x = (g[pt['members']].max(1).mean() + g[NBM].max()) / 2
    return {mph: float(min(0.95, 1 / (1 + math.exp(-(3.2 + 1.5 * C.west(pt['lon']) + 1.03 * x - mph) / (0.103 * max(x, 5)))))) for mph in GUSTS_MPH}


def snow_share(pt):
    """Per lead, the chance that what falls is snow, or NaN where fewer than 3 runs have anything falling.
    From the members' own types and the temperature line; checked against airport reports, Nov-Dec 2026."""
    bits = pt['bits'][[*pt['members'], RRFS]]
    wet, snow = (bits > 0).sum(0), bits & 1
    share = np.where(snow, np.where(bits == 1, 1.0, 0.5), 0).sum(0) / np.maximum(wet, 1)
    p = 1 / (1 + np.exp(1.22 - 3.11 * share + 0.332 * (pt['best']['tmp']['mid'] - 34)))
    p = np.where(share == 0, np.minimum(p, 0.3), p)
    return np.where(wet >= 3, p, np.nan), wet


def turns_to_snow(pt, now):
    """About when rain turns to snow (epoch s), or None. Good to a part of the day, and only for the first 24 h
    of a run: within 6 h of it two times in three."""
    p, wet = snow_share(pt)
    sure = [k for k, h in enumerate(LEADS) if h < 24 and wet[k] >= 5 and np.isfinite(p[k])]
    for a, b in zip(sure, sure[1:]):
        t = pt['start'] + (LEADS[a] + LEADS[b]) * 1800
        if LEADS[b] - LEADS[a] <= 6 and p[a] < 0.5 < p[b] and t > now:
            return t
    return None


def nudged(pt, fix):
    """point() with its temperature less today's error: fix = (epoch of the analysis, line minus analysis then), or None."""
    if not fix:
        return pt
    b = pt['best']['tmp']
    mid, q = C.nudge(pt['start'] + 3600 * np.array(LEADS), b['mid'], b['q'], *fix)
    return {**pt, 'best': {**pt['best'], 'tmp': {'mid': mid, 'q': q}}}


def bent(pt):
    """The best temperature line and its ranges through each day's high and low, as the overview's hours have them.
    Not in Hawaii, where nothing was tested."""
    b = pt['best']['tmp']
    if b['q'].shape[1] < 3 or not -130 < pt['lon'] < -60:
        return b
    t, side = pt['start'] + 3600 * np.array(LEADS), [0, 1, 3, 4]
    mid, q = C.bend(t, b['mid'], b['q'][side], t, pt['lon'])
    return {'mid': mid, 'q': np.array([q[0], q[1], mid, q[2], q[3]])}


def plume(pt):
    """point() as JSON: {'start', 'leads', 'runs': {'M01': {'tmp': [...]}, 'RRFS', 'NBM'}, 'best':
    {'tmp' | 'wnd' | 'total' | 'step' | 'snow': {'mid', 'p10', 'p25', 'p75', 'p90'}}, 'ptype':
    {'snow' | 'rain' | 'zr' | 'ip': share of the runs}}. deg F, mph, inches since the run began."""
    r = lambda a, n=2: [None if not np.isfinite(x) else round(float(x), n) for x in a]
    names = [*(f'M{m + 1:02d}' for m in range(MEMBERS)), 'RRFS', 'NBM']
    runs = {}
    for k in [*pt['members'], RRFS, NBM]:
        runs[names[k]] = {n: r(pt['vals'][v, k]) for v, n in enumerate(VALS)
                          if n not in (('gst', 'qpf', 'sno') if k == NBM else ('gst',)) and np.isfinite(pt['vals'][v, k]).any()}
    typed = pt['bits'][[*pt['members'], RRFS]]
    return {'start': pt['start'], 'leads': LEADS, 'runs': runs,
            'best': {n: {'mid': r(b['mid']), **{f'p{round(p * 100)}': r(q) for p, q in zip(C.PCTS, b['q']) if p != 0.5}}
                     for n, b in {**pt['best'], 'tmp': bent(pt)}.items()},
            'ptype': {n: r(((typed >> k) & 1).mean(0)) for k, n in enumerate(('snow', 'rain', 'zr', 'ip'))}}


RAIN_IN = (0.1, 0.25, 0.5, 1, 2, 3)
SNOW_IN = (1, 3, 6, 12)


def odds(pt, now, hrrr=None):
    """Chances of rain and snow amounts from the current whole hour on: for each amount, the chance reached by each
    hour ahead. hrrr: rain.hrrr_at()."""
    begin = max(pt['start'], int(now // 3600) * 3600)
    gone = (begin - pt['start']) // 3600
    st, ahead = state(), [k for k, h in enumerate(LEADS) if h > gone]
    if len(ahead) < 2:
        return None
    out = {'from': begin, 'times': [pt['start'] + LEADS[k] * 3600 for k in ahead]}
    for name, levels in (('rain', RAIN_IN), ('snow', SNOW_IN)):
        new = hrrr if name == 'rain' else None
        m, s = since(pt, name, begin, new)
        if not np.isfinite(m[ahead[0]:]).all():
            continue
        # Rain errors go by how long the amounts add up; snow's were learned on whole days
        table = lambda k: ('total', LEADS[k] - gone) if name == 'rain' else ('snow', LEADS[k])
        rows = {}
        for inches in levels:
            p = [C.wet_chance(st, *table(k), m[k], s[k], inches) for k in ahead]
            if None in p:
                break
            rows[f'{inches:g}'] = [round(float(y), 3) for y in np.maximum.accumulate(p)]
        q = amount(pt, name, begin, out['times'][-1], new)
        if len(rows) == len(levels) and q:
            # more rain is never likelier than less
            for a, b in zip(list(rows), list(rows)[1:]):
                rows[b] = [min(x, y) for x, y in zip(rows[a], rows[b])]
            out[name] = {'chance': rows, 'range': q}
    return out if 'rain' in out else None


def track_record():
    """How often the 80% ranges held, scored before each outcome was learned from: for watching the calibration."""
    s = state()
    return {'through': int(float(s['t'])) or None, 'ranges': C.track(s)}


# ============ Keeping current ============

def keep_current():
    """Build each run as it completes (the newest first, then the ones Compare draws) and learn from each hour."""
    os.makedirs(DIR, exist_ok=True)
    for n in os.listdir(DIR):                       # a build the last stop cut short
        if n.endswith('.build'):
            shutil.rmtree(os.path.join(DIR, n), ignore_errors=True)
        elif n.endswith('.tmp'):
            os.remove(os.path.join(DIR, n))
    while True:
        try:
            prune(time.time())                      # first: a full disk is why the rest may fail
        except OSError as err:
            print(f'[MEMBERS] prune: {err}', flush=True)
        try:
            now = time.time()
            latest = int(now // 21600) * 21600
            todo = [run_name(latest - k * 21600) for k in range(5) if now - (latest - k * 21600) > 3 * 3600][:4]
            for date, cycle in todo:
                for dom in DOMS:
                    try:
                        build(date, cycle, dom)
                    except Exception as err:  # noqa: BLE001 - the next pass tries again
                        print(f'[MEMBERS] {date}{cycle} {dom}: {err}', flush=True)
            n = learn()
            if n:
                r = track_record()['ranges']
                print(f'[MEMBERS] learned {n} hours; 80% ranges held: ' + ', '.join(f'{k} {v["inside"]:.0%}' for k, v in r.items()), flush=True)
        except Exception as err:  # noqa: BLE001 - keep the loop alive
            print(f'[MEMBERS] {err}', flush=True)
        time.sleep(300)


# ============ Training a starting state from the archive ============

def train(first, last, out, root):
    """Coarse copies of the 00Z and 12Z runs from first to last, learned in order. Only for making seed.npz."""
    global _state
    _state = C.new_state(1, 1)
    os.makedirs(root, exist_ok=True)
    cell = COARSE * DOMS['conus']['step']
    for t in range(run_time(first, '00'), run_time(last, '12') + 1, 43200):
        date, cycle = run_name(t)
        path = coarse_path(date, cycle, root)
        if os.path.exists(path):
            continue
        folder = path + '.build'
        shutil.rmtree(folder, ignore_errors=True)
        os.makedirs(folder)
        have, _ = available(date, cycle)
        if len(have) >= MIN_MEMBERS:
            vals, _, grid, _ = collect(date, cycle, 'conus', have, cell, folder)
            save_npz(path, grid=json.dumps(grid), **summarize(vals, 1))
            print(date, cycle, 'collected', flush=True)
        shutil.rmtree(folder, ignore_errors=True)
    print('learned', learn(run_time(last, '12') + 61 * 3600 + TRUTH_LAG_S, root, cell, 2), 'hours')
    s = state()
    print(json.dumps(C.track(s), indent=1))
    # Local errors are this month's weather, and the record is the archive's: neither ships
    blank = C.new_state(1, 1)
    s.update({k: blank[k] for k in ('err', 'cnt', 'track')})
    s['t'] = np.array(0.0)
    C.save(out, s)


def mix(cold, warm, out):
    """The cold season's state with its rain tables half from the warm one: a December table alone ran too wet
    in September. Temperature and wind do better on December's by themselves."""
    a, b = C.load(cold), C.load(warm)
    rain = [C.KINDS.index('step'), C.KINDS.index('total')]
    a['wet'][rain] = (a['wet'][rain] + a['z'].sum() / b['z'].sum() * b['wet'][rain]) / 2
    C.save(out, a)


if __name__ == '__main__':
    if len(sys.argv) != 5 or sys.argv[1] not in ('train', 'mix'):
        sys.exit(__doc__)
    if sys.argv[1] == 'mix':
        mix(*sys.argv[2:])
    else:
        train(*sys.argv[2:], os.path.join(DIR, 'train', sys.argv[2]))      # a folder a period: learn() takes all it finds
