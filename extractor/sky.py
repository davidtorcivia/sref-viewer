"""
Cloud seen from space: how high and how cold its tops are, over the lower 48 and the sea around it.

GOES-19 (east) and GOES-18 (west) scan it every 5 minutes; every other scan is taken, from NOAA's public
buckets. Two products of 2 km each: the height of the tops (ACHA) and the clean infrared window's temperature
(band 13). Both satellites are laid on one grid of latitude and longitude and shade into each other over the
Rockies. About 17 MB a frame, 2.4 GB a day, so only while somebody has looked at it within the last day.

A cloud is where it is seen, not where it stands: a high one lies up to some 20 km farther from the satellite's
point on the equator than the ground under it (parallax), which is left as it is.
"""

import calendar
import functools
import io
import math
import os
import re
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor

import cv2
import h5py
import numpy as np

from grib import http_get

URL = os.environ.get('GOES_URL', 'https://noaa-goes{sat}.s3.amazonaws.com')
SATS = (19, 18)
SEAM = (-113.0, -107.0)                     # GOES-18 alone west of it, GOES-19 alone east of it
# what: (listing prefix under the hour, variable)
PRODUCTS = {'height': ('ABI-L2-ACHA2KMC', 'OR_ABI-L2-ACHA2KMC-M6_', 'HT'),
            'warmth': ('ABI-L2-CMIPC', 'OR_ABI-L2-CMIPC-M6C13_', 'CMI')}
KEY = re.compile(r'<Key>([^<]*_s(\d{4})(\d{3})(\d\d)(\d\d)(\d\d)\d_e(\d{4})(\d{3})(\d\d)(\d\d)(\d\d)\d_[^<]*\.nc)</Key>')
EVERY = 600                                 # seconds between frames
KEEP = 3 * 3600
ALONE = 1500                                # a scan this old does without the satellite that has not sent its own
POLL = 60
IDLE = 86400

WEST, NORTH, RES, NX, NY = -134.0, 53.0, 0.025, 2920, 1280
FLOW = 8                                    # cells per texel of motion, like the radar's
CROP_MAX = 2048                             # pixels a side
STRIP = 160                                 # rows compressed together

_lock = threading.Lock()
_frames = {}                                # time (the middle of the scan) -> strips of (3, rows, NX) uint8, zlib
_small = {}                                 # time -> the picture motion is found on, zlib
_flows = {}                                 # time -> int8 (NY / FLOW, NX / FLOW, 2), zlib
_asked = [time.time()]                      # when somebody last looked


class Gone(Exception):
    pass


# ============ From the satellite's eye to the map ============
@functools.lru_cache(maxsize=4)
def pixels(lon0, height, a, b, x0, dx, nx, y0, dy, ny):
    """For each cell of the grid the satellite's pixel over it (flat index), -1 where it does not look. GOES-R's
    fixed grid (Product Users' Guide, 5.1.2.8): x and y are the angles of its mirror, in radians."""
    lat = np.radians(NORTH - (np.arange(NY) + 0.5) * RES)[:, None]
    lon = np.radians(WEST + (np.arange(NX) + 0.5) * RES - lon0)[None, :]
    H, e2 = height + a, 1 - b * b / (a * a)
    phi = np.arctan(b * b / (a * a) * np.tan(lat))
    r = b / np.sqrt(1 - e2 * np.cos(phi) ** 2)
    sx, sy, sz = H - r * np.cos(phi) * np.cos(lon), -r * np.cos(phi) * np.sin(lon), r * np.sin(phi)
    seen = H * (H - sx) >= sy ** 2 + a * a / (b * b) * sz ** 2
    i = np.rint((np.arcsin(-sy / np.sqrt(sx * sx + sy * sy + sz * sz)) - x0) / dx).astype(np.int32)
    j = np.rint((np.arctan(sz / sx) - y0) / dy).astype(np.int32)
    return np.where(seen & (i >= 0) & (i < nx) & (j >= 0) & (j < ny), j * nx + i, -1).astype(np.int32)


def read(nc, var):
    """(values as stored but unsigned, DQF, scale, offset, the pixels() of its geometry) of one file."""
    with h5py.File(io.BytesIO(nc), 'r') as f:
        v, p, x, y = f[var], f['goes_imager_projection'].attrs, f['x'], f['y']
        one = lambda o, k: float(np.ravel(o.attrs[k])[0])
        at = lambda k: float(np.ravel(p[k])[0])
        geometry = (at('longitude_of_projection_origin'), at('perspective_point_height'), at('semi_major_axis'), at('semi_minor_axis'),
                    int(x[0]) * one(x, 'scale_factor') + one(x, 'add_offset'), one(x, 'scale_factor'), len(x),
                    int(y[0]) * one(y, 'scale_factor') + one(y, 'add_offset'), one(y, 'scale_factor'), len(y))
        return v[()].astype(np.uint16), f['DQF'][()].astype(np.uint8), one(v, 'scale_factor'), one(v, 'add_offset'), geometry


def seam_weight(sat):
    """How much of a cell a satellite has to say, by column. Never nothing: it stands in where the other is blind."""
    east = np.clip((WEST + (np.arange(NX) + 0.5) * RES - SEAM[0]) / (SEAM[1] - SEAM[0]), 0, 1)
    return np.maximum(east if sat == 19 else 1 - east, 1e-3).astype(np.float32)


def join(files):
    """(3, NY, NX) uint8 from {sat: {'height': bytes, 'warmth': bytes}}:
      height   0 clear, 1-254 the tops in 100 m, 255 not seen
      share    how much of it is cloud (0-255)
      warmth   (K - 180) / 0.6, 0-254; 255 not seen"""
    got = [(seam_weight(sat), read(f['height'], 'HT'), read(f['warmth'], 'CMI')) for sat, f in files.items()]
    out = np.zeros((3, NY, NX), np.uint8)
    for r in range(0, NY, STRIP):           # by strips: whole, the floats would take 200 MB
        seen, cloud, tall, felt, warm = np.zeros((5, STRIP, NX), np.float32)
        for w, (ht, quality, hs, ho, hg), (bt, bad, bs, bo, bg) in got:
            k = pixels(*hg)[r:r + STRIP]
            known = (k >= 0) & (quality.ravel()[k] != 255)
            h = ht.ravel()[k]
            there = np.where(known & (h != 65535), w, 0)      # known and without a height: clear
            seen += np.where(known, w, 0)
            cloud += there
            tall += there * (h * hs + ho)
            k = pixels(*bg)[r:r + STRIP]
            known = np.where((k >= 0) & (bad.ravel()[k] <= 1), w, 0)
            felt += known
            warm += known * (bt.ravel()[k] * bs + bo)
        some = cloud > 0
        height = np.where(some, np.clip(np.rint(tall / np.maximum(cloud, 1e-6) / 100), 1, 254), 0)
        out[0, r:r + STRIP] = np.where(seen > 0, height, 255)
        out[1, r:r + STRIP] = np.rint(cloud / np.maximum(seen, 1e-6) * 255)
        out[2, r:r + STRIP] = np.where(felt > 0, np.clip(np.rint((warm / np.maximum(felt, 1e-6) - 180) / 0.6), 0, 254), 255)
    return out


# ============ The last three hours, in memory ============
def small(a):
    """What moves: the cold of the clouds, 0 where it is clear, a quarter of the size."""
    cold = np.where((a[1] > 0) & (a[2] < 255), np.maximum(254 - a[2], 1), 0).astype(np.uint8)
    return cv2.resize(cold, (NX // 4, NY // 4), interpolation=cv2.INTER_AREA)


def store(t, a, motion):
    """Keep a frame, and the motion to it from the one before; and to the one after, if that came first.
    motion: the radar's (extractor.mrms_motion), on pictures of the same kind and in the same units."""
    strips = [zlib.compress(a[:, r:r + STRIP].tobytes(), 4) for r in range(0, NY, STRIP)]
    with _lock:
        _frames[t], _small[t] = strips, zlib.compress(small(a).tobytes(), 4)
        times = sorted(_frames)
    i = times.index(t)
    for before, after in zip(times[max(i - 1, 0):i + 1], times[max(i - 1, 0) + 1:i + 2]):
        if after - before > 1.5 * EVERY:
            continue
        p, q = (np.frombuffer(zlib.decompress(_small[k]), np.uint8).reshape(NY // 4, NX // 4) for k in (before, after))
        flow = motion(p, q, np.full((1, 1), after - before, np.float32), 0.01 / RES)
        with _lock:
            _flows[after] = zlib.compress(flow.tobytes(), 6)


def drop(now):
    with _lock:
        for t in [t for t in _frames if t < now - KEEP - EVERY]:
            for d in (_frames, _small, _flows):
                d.pop(t, None)


def scans(sat, what, hour):
    """{slot: (middle of the scan, key)} of the scans that began in an hour; slot: that beginning, down to 5 minutes."""
    folder, name, _ = PRODUCTS[what]
    xml = http_get(f'{URL.format(sat=sat)}/?list-type=2&prefix={folder}/{time.strftime("%Y/%j/%H", time.gmtime(hour))}/{name}', timeout=20).decode()
    out = {}
    for m in KEY.finditer(xml):
        t0, t1 = (calendar.timegm(time.strptime(' '.join(m.groups()[k:k + 5]), '%Y %j %H %M %S')) for k in (1, 6))
        out[t0 // 300 * 300] = ((t0 + t1) // 2, m.group(1))
    return out


def update(now, motion):
    """Take up what is new, newest first; how many frames that was."""
    drop(now)
    have = {t // EVERY for t in _frames}
    listed, taken = {}, 0
    slot = int(now) // EVERY * EVERY
    for s in range(slot, slot - KEEP, -EVERY):
        if s // EVERY in have:
            continue
        found = {}
        for sat in SATS:
            for what in PRODUCTS:
                key = (sat, what, s // 3600 * 3600)
                if key not in listed:
                    listed[key] = scans(*key)
                if s in listed[key]:
                    found.setdefault(sat, {})[what] = listed[key][s]
        found = {sat: f for sat, f in found.items() if len(f) == len(PRODUCTS)}
        if not found or len(found) < len(SATS) and now - s < ALONE:
            continue
        t0 = time.time()
        wanted = [(sat, what, key) for sat, f in found.items() for what, (_, key) in f.items()]
        with ThreadPoolExecutor(max_workers=len(wanted)) as pool:
            bodies = list(pool.map(lambda x: http_get(f'{URL.format(sat=x[0])}/{x[2]}', timeout=60), wanted))
        files = {}
        for (sat, what, _), body in zip(wanted, bodies):
            files.setdefault(sat, {})[what] = body
        store(next(iter(found.values()))['height'][0], join(files), motion)
        taken += 1
        print(f'[CLOUD] {time.strftime("%H:%MZ", time.gmtime(s))} GOES-{"+".join(map(str, found))} '
              f'{sum(map(len, bodies)) / 1e6:.0f}MB {time.time() - t0:.1f}s', flush=True)
    return taken


def poller(motion):
    while True:
        if time.time() - _asked[0] < IDLE:
            try:
                update(time.time(), motion)
            except Exception as err:  # noqa: BLE001 - the next pass tries again
                print(f'[CLOUD] {err!r}', flush=True)
        else:
            drop(time.time())
        time.sleep(POLL)


# ============ What a page asks for ============
def index():
    _asked[0] = time.time()
    return {'frames': [{'time': t} for t in sorted(_frames)], 'bounds': [WEST, NORTH - NY * RES, WEST + NX * RES, NORTH],
            'step': RES, 'source': 'NOAA GOES-18, GOES-19'}


def crop_box(w, s, e, n, step=1):
    """Cells (r0, r1, c0, c1) and step of a crop, out to whole texels of its motion, or None off the grid.
    The step grows until both sides fit CROP_MAX, as for the radar."""
    while True:
        u = FLOW * step
        texel = lambda v, up, size: min(max((math.ceil(v / u - 1e-6) if up else math.floor(v / u + 1e-6)), 0), math.ceil(size / u)) * u
        r0, r1 = texel((NORTH - n) / RES, False, NY), texel((NORTH - s) / RES, True, NY)
        c0, c1 = texel((w - WEST) / RES, False, NX), texel((e - WEST) / RES, True, NX)
        if r1 <= r0 or c1 <= c0:
            return None
        if max(r1 - r0, c1 - c0) <= CROP_MAX * step:
            return r0, r1, c0, c1, step
        step += 1


def crop_bounds(r0, r1, c0, c1, step):
    """The radar's X-Crop: west,south,east,north,step,cell."""
    return f'{WEST + c0 * RES:.3f},{NORTH - r1 * RES:.3f},{WEST + c1 * RES:.3f},{NORTH - r0 * RES:.3f},{step},{RES:g}'


def crop(t, r0, r1, c0, c1, step):
    """(rows, columns, 3) uint8: join()'s height, share and warmth, over step x step cells each. The height is that of
    the clouds alone; a pixel counts as seen if half of it is."""
    with _lock:
        strips = _frames.get(t)
    if strips is None:
        raise Gone
    a = np.full((3, r1 - r0, c1 - c0), 255, np.uint8)         # past the edge of the grid: not seen
    a[1] = 0
    for k in range(r0 // STRIP, math.ceil(min(r1, NY) / STRIP)):
        rows = np.frombuffer(zlib.decompress(strips[k]), np.uint8).reshape(3, STRIP, NX)
        lo, hi = max(r0, k * STRIP), min(r1, (k + 1) * STRIP)
        a[:, lo - r0:hi - r0, :min(c1, NX) - c0] = rows[:, lo - k * STRIP:hi - k * STRIP, c0:min(c1, NX)]
    if step == 1:
        return a.transpose(1, 2, 0)
    size = ((c1 - c0) // step, (r1 - r0) // step)
    mean = lambda v: cv2.resize(v.astype(np.float32), size, interpolation=cv2.INTER_AREA)
    seen, felt = (a[0] != 255), (a[2] != 255)
    s, f, share = mean(seen), mean(felt), mean(a[1])
    height = np.clip(np.rint(mean(np.where(seen, a[0], 0) * (a[1] / 255.0)) / np.maximum(share / 255, 1e-6)), 1, 254)
    warmth = mean(np.where(felt, a[2], 0)) / np.maximum(f, 1e-6)
    share = np.rint(share / np.maximum(s, 1e-6))
    return np.dstack([np.where(s < 0.5, 255, np.where(share > 0, height, 0)), np.where(s < 0.5, 0, np.minimum(share, 255)),
                      np.where(f < 0.5, 255, np.minimum(np.rint(warmth), 254))]).astype(np.uint8)


def flow(t, r0, r1, c0, c1, step):
    """(rows, columns, 3) uint8, a texel for FLOW x FLOW pixels of crop(): the motion to this frame from the one before,
    x and y as the radar's flow.png has them (cells per 2 minutes x 8, + 128); the third is 0."""
    with _lock:
        field = _flows.get(t)
    if field is None:
        raise Gone
    f = np.frombuffer(zlib.decompress(field), np.int8).reshape(NY // FLOW, NX // FLOW, 2)
    rows = np.minimum(np.arange(r0 // FLOW + step // 2, r1 // FLOW, step), NY // FLOW - 1)
    cols = np.minimum(np.arange(c0 // FLOW + step // 2, c1 // FLOW, step), NX // FLOW - 1)
    v = f[np.ix_(rows, cols)].astype(np.int16) + 128
    return np.dstack([v, np.zeros(v.shape[:2], np.int16)]).astype(np.uint8)
