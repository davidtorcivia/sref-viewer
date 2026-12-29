# Run: python3 test_sky.py (inside the extractor image)
# Cloud from two made-up satellites: where a pixel lands, what is joined and averaged, what is taken from the
# bucket and when, and that motion follows a cloud.
import calendar
import io
import os
import sys
import time
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import h5py
import numpy as np
import sky as S

A, B, H = 6378137.0, 6356752.31414, 35786023.0
cell = lambda lat, lon: (int((S.NORTH - lat) / S.RES), int((lon - S.WEST) / S.RES))

# ---- The example of the GOES-R Product Users' Guide: 33.846162 N, 84.690932 W is seen at x -0.024052, y 0.095340
d = 5.6e-5
k = S.pixels(-75.0, H, A, B, -0.024052, d, 1, 0.095340, -d, 1)        # one pixel, there
r, c = cell(33.846162, -84.690932)
assert k[r, c] == 0 and (k == 0).sum() <= 4, 'the pixel lies where the guide says'

X0 = {19: -0.101332, 18: -0.069972}                                    # the sectors as they are sent
LON = {19: -75.0, 18: -137.0}
SHAPE = (1500, 2500)


def nc(sat, var, values, dqf):
    out = io.BytesIO()
    with h5py.File(out, 'w') as f:
        v = f.create_dataset(var, data=values, compression='gzip')
        if var == 'HT':
            v.attrs.update({'scale_factor': np.float32([0.3052037]), 'add_offset': np.float32([0])})
        else:
            v.attrs.update({'scale_factor': np.float32([0.06145332]), 'add_offset': np.float32([89.62])})
        f.create_dataset('DQF', data=dqf, compression='gzip')
        for name, n, x0, step in (('x', SHAPE[1], X0[sat], d), ('y', SHAPE[0], 0.128212, -d)):
            a = f.create_dataset(name, data=np.arange(n, dtype=np.int16))
            a.attrs.update({'scale_factor': np.float32([step]), 'add_offset': np.float32([x0])})
        p = f.create_dataset('goes_imager_projection', data=np.int32(0))
        p.attrs.update({'longitude_of_projection_origin': [LON[sat]], 'perspective_point_height': [H],
                        'semi_major_axis': [A], 'semi_minor_axis': [B]})
    return out.getvalue()


def files(sat, km=None, kelvin=290.0, where=None):
    """A satellite's pair: cloud of a height where `where` says so (all of it by default), clear without a height."""
    ht = np.full(SHAPE, 65535, np.uint16)
    q = np.full(SHAPE, 3, np.uint8)
    if km:
        on = np.ones(SHAPE, bool) if where is None else where
        ht[on], q[on] = round(km * 1000 / 0.3052037), 0
    bt = np.full(SHAPE, round((kelvin - 89.62) / 0.06145332), np.int16)
    return {'height': nc(sat, 'HT', ht, q), 'warmth': nc(sat, 'CMI', bt, np.zeros(SHAPE, np.int8))}


# ---- Joined: each alone on its side, both in between, clear is not unseen
a = S.join({19: files(19, 10, 220), 18: files(18, 4, 260)})
at = lambda a, lat, lon: tuple(int(v) for v in a[(slice(None), *cell(lat, lon))])
assert at(a, 40, -80) == (100, 255, 67), at(a, 40, -80)                 # (220 - 180) / 0.6
assert at(a, 40, -120) == (40, 255, 133), at(a, 40, -120)
assert 60 <= at(a, 40, -110)[0] <= 80 and at(a, 40, -110)[1] == 255, 'half and half over the Rockies'
b = S.join({19: files(19), 18: files(18, 4)})
assert at(b, 40, -80)[:2] == (0, 0) and at(b, 40, -120)[:2] == (40, 255)
assert at(b, 40, -110)[0] == 40 and 100 < at(b, 40, -110)[1] < 155, 'one sees cloud, the other none: the height is not halved'
b = S.join({18: files(18, 4)})
assert at(b, 40, -120)[:2] == (40, 255) and at(b, 25, -65) == (255, 0, 255), 'without the eastern one its side is not seen'
missing = files(19, 10)
missing['height'] = nc(19, 'HT', np.full(SHAPE, 65535, np.uint16), np.full(SHAPE, 255, np.uint8))
assert at(S.join({19: missing}), 40, -80)[0] == 255, 'a lost block of a scan is not clear sky'

# ---- Crops: whole texels, the step grows, averages of the cloud alone, past the edge is not seen
assert S.crop_box(-81, 33, -73, 41) == (480, 800, 2120, 2440, 1)
assert S.crop_box(-134, 21, -61, 53)[4] == 2 and S.crop_box(0, 21, 5, 53) is None and S.crop_box(-81, 60, -73, 65) is None
assert S.crop_bounds(480, 800, 2120, 2440, 1) == '-81.000,33.000,-73.000,41.000,1,0.025'
still = lambda p, q, span, k: np.zeros((S.NY // 8, S.NX // 8, 2), np.int8)
g = np.zeros((3, S.NY, S.NX), np.uint8)
g[2] = 150
g[:, 480:488, 2120:2121] = np.array([80, 255, 50])[:, None, None]       # one column of cloud in clear sky
g[:, 480:488, 2124:2128] = np.array([255, 0, 255])[:, None, None]
S.store(1000, g, still)
one = S.crop(1000, *S.crop_box(-81, 33, -73, 41))
assert one.shape == (320, 320, 3) and (one == g[:, 480:800, 2120:2440].transpose(1, 2, 0)).all()
two = S.crop(1000, 480, 800, 2120, 2440, 2)
assert tuple(two[0, 0]) == (80, 128, 100), two[0, 0]                    # the cloud's own height, half the share
assert tuple(two[0, 1]) == (0, 0, 150) and tuple(two[0, 2]) == (255, 0, 255)
edge = S.crop(1000, *S.crop_box(-62, 30, -50, 32, 3))
assert (edge[:, -1] == (255, 0, 255)).all() and tuple(edge[0, 0]) == (0, 0, 150)
for f in (S.crop, S.flow):
    try:
        f(999, 0, 8, 0, 8, 1)
        raise SystemExit('a frame that is gone')
    except S.Gone:
        pass

# ---- Motion: a cloud that went 0.8 degrees east in ten minutes; found too when the older frame comes second
os.environ.setdefault('CACHE_DIR', '/tmp/sky-test')
for k in ('MEMBERS_DIR', 'CALIBRATION_FILE', 'NOWCAST_SCORE_FILE', 'NOWCAST_PENDING_FILE'):
    os.environ.setdefault(k, os.path.join(os.environ['CACHE_DIR'], k))
import extractor as X  # noqa: E402

rng = np.random.default_rng(1)
lumps = X.cv2.GaussianBlur(rng.random((400, 400), np.float32), (0, 0), 12)
lumps = np.uint8(60 + 120 * (lumps - lumps.min()) / np.ptp(lumps))


def cloud(col):
    a = np.zeros((3, S.NY, S.NX), np.uint8)
    a[2] = 200
    a[0, 400:800, col:col + 400], a[1, 400:800, col:col + 400] = 90, 255
    a[2, 400:800, col:col + 400] = 254 - lumps
    return a


for order in ((2000, 2600), (2600, 2000)):
    S._frames.clear(), S._small.clear(), S._flows.clear()
    for t in order:
        S.store(t, cloud(1000 + (32 if t == 2600 else 0)), X.mrms_motion)
    v = S.flow(2600, 400, 800, 1032, 1432, 1).astype(int) - 128
    mid = np.median(v[15:35, 15:35], (0, 1))
    assert abs(mid[0] - 32 / 5 * 8) < 6 and abs(mid[1]) < 4, mid       # 32 cells in 5 x 2 minutes, x 8
    assert 2000 not in S._flows, 'nothing before it'
assert X.cloud_png('flow', 2600, 400, 800, 1032, 1432, 1).startswith(b'\x89PNG')

# ---- From the bucket: every other scan, both satellites or, late, the one there is
bucket, asked = {}, []


def put(t, sats=(19, 18), what=('height', 'warmth')):
    for sat in sats:
        for w in what:
            folder, name, _ = S.PRODUCTS[w]
            stamp = lambda x: time.strftime('%Y%j%H%M%S', time.gmtime(x)) + '7'
            key = f'{folder}/{time.strftime("%Y/%j/%H", time.gmtime(t))}/{name}G{sat}_s{stamp(t + 77)}_e{stamp(t + 233)}_c{stamp(t + 260)}.nc'
            bucket[(f'https://noaa-goes{sat}.s3.amazonaws.com', key)] = PAIR[sat][w]


def get(url, timeout=None, headers=None):
    asked.append(url)
    host, _, rest = url.partition('.com/')
    if rest.startswith('?list'):
        prefix = rest.split('prefix=')[1]
        return ''.join(f'<Contents><Key>{k}</Key><Size>1</Size></Contents>' for h, k in sorted(bucket) if h == host + '.com' and k.startswith(prefix)).encode()
    if (host + '.com', rest) not in bucket:
        raise urllib.error.HTTPError(url, 404, 'Not Found', {}, None)
    return bucket[(host + '.com', rest)]


PAIR = {19: files(19, 10, 220), 18: files(18, 4, 260)}
S.http_get = get
S._frames.clear(), S._small.clear(), S._flows.clear()
now = calendar.timegm((2026, 1, 1, 0, 12, 0))                           # over midnight and New Year
for back in (2, 7, 12, 17):
    put(now - back * 60)
put(now - 7 * 60 - 1200, sats=(18,))
S.KEEP = 2400
times = lambda: [(t - now) // 60 for t in sorted(S._frames)]
assert S.update(now, still) == 2 and times() == [-10, 0], times()       # 0:10 and 0:00, not 0:05; 23:45 is not on the ten
assert S.update(now, still) == 0
put(now - 22 * 60, sats=(18,))                                          # 23:50, west only
assert S.update(now, still) == 0, 'the other may still come'
assert S.update(now + 240, still) == 1 and at(S.join({18: PAIR[18]}), 40, -120)[0] == 40, 'it did not'
n = len(asked)
put(now + 480, what=('height',))
assert S.update(now + 600, still) == 0 and not any('.nc' in u for u in asked[n:]), 'half a pair is not fetched'
S.drop(now + 9000)
assert not S._frames and not S._small and not S._flows
ix = S.index()
assert ix['bounds'] == [-134.0, 21.0, -61.0, 53.0] and ix['frames'] == []
print('Sky checks passed')
