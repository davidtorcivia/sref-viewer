# Run: python3 test_fields.py (inside the extractor image, needs ecCodes)
# Offline check of the Lambert grid math and tile rendering on a synthetic
# grid shaped like RRFS CONUS: every grid point's lat/lon must map back to
# its own (i, j), and bilinear tiles must sample a linear field exactly.
import calendar
import math
import os
import sys
import struct
import tempfile

# Always a scratch dir: the purge test below deletes cycle directories
os.environ['CACHE_DIR'] = tempfile.mkdtemp()
os.environ['MEMBERS_DIR'] = os.path.join(os.environ['CACHE_DIR'], 'members')
os.environ['CALIBRATION_FILE'] = os.path.join(os.environ['CACHE_DIR'], 'c.npz')
os.environ.setdefault('NOWCAST_SCORE_FILE', os.path.join(os.environ['CACHE_DIR'], 'n.json'))
os.environ.setdefault('NOWCAST_PENDING_FILE', os.path.join(os.environ['CACHE_DIR'], 'p.json'))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import eccodes as ec
import numpy as np
import extractor as X
import grib

g = ec.codes_grib_new_from_samples('GRIB2')
ec.codes_set(g, 'gridDefinitionTemplateNumber', 30)   # Lambert conformal
for k, v in (('Nx', 450), ('Ny', 265), ('LoVInDegrees', 262.5), ('LaDInDegrees', 38.5),
             ('Latin1InDegrees', 38.5), ('Latin2InDegrees', 38.5), ('shapeOfTheEarth', 6),
             ('latitudeOfFirstGridPointInDegrees', 21.138123), ('longitudeOfFirstGridPointInDegrees', 237.280472),
             ('DxInMetres', 12000), ('DyInMetres', 12000), ('iScansNegatively', 0), ('jScansPositively', 1)):
    ec.codes_set(g, k, v)
ec.codes_set_values(g, np.full(450 * 265, 273.15))
g_msg = ec.codes_clone(g)
p = X.grid_params(g)
LAMBERT_P = dict(p)                       # the nowcast test's HRRR stand-in grid
lats = ec.codes_get_array(g, 'latitudes')
lons = ec.codes_get_array(g, 'longitudes')
fi, fj = X.grid_ij(p, lats, lons)
k = np.arange(450 * 265)
err = max(np.abs(fi - k % 450).max(), np.abs(fj - k // 450).max())
assert err < 0.01, f'grid math off by {err:.3f} cells'
# Mercator, shaped like the RRFS Hawaii grid (first longitude in 0-360, places in -180-180)
m = ec.codes_grib_new_from_samples('GRIB2')
ec.codes_set(m, 'gridDefinitionTemplateNumber', 10)
for k, v in (('Ni', 321), ('Nj', 225), ('LaDInDegrees', 20.0), ('shapeOfTheEarth', 6),
             ('latitudeOfFirstGridPointInDegrees', 18.072699), ('longitudeOfFirstGridPointInDegrees', 198.474999),
             ('latitudeOfLastGridPointInDegrees', 23.087799), ('longitudeOfLastGridPointInDegrees', 206.13099),
             ('DiInMetres', 2500), ('DjInMetres', 2500), ('iScansNegatively', 0), ('jScansPositively', 1)):
    ec.codes_set(m, k, v)
ec.codes_set_values(m, np.full(321 * 225, 273.15))
mp = X.grid_params(m)
MERCATOR_MSG = ec.codes_get_message(m)       # the Hawaii model test's grid
assert mp['gridType'] == 'mercator'
mlats, mlons = ec.codes_get_array(m, 'latitudes'), ec.codes_get_array(m, 'longitudes')
fi, fj = X.grid_ij(mp, mlats, np.where(mlons > 180, mlons - 360, mlons))
k = np.arange(321 * 225)
err = max(np.abs(fi - k % 321).max(), np.abs(fj - k // 321).max())
assert err < 0.01, f'Mercator grid math off by {err:.3f} cells'
assert X.earth_winds(mp, 1.0, 2.0, -157.9) == (1.0, 2.0), 'Mercator winds are already earth-relative'
# A crop box for Honolulu's tile on the Hawaii grid, none on the CONUS grid (and the reverse for New York)
assert X.crop_box(mp, (21, -158)) and not X.crop_box(p, (21, -158)), 'Honolulu belongs to the Hawaii grid'
assert X.crop_box(p, (40, -74)) and not X.crop_box(mp, (40, -74)), 'New York belongs to the CONUS grid'
assert [X.place_domain(*ll) for ll in ((40.71, -74.0), (21.31, -157.86), (19.72, -155.08), (61.2, -149.9))] \
    == ['conus', 'hi', 'hi', None]
assert 'ASNOW' not in X.CROPS['nbmhi'][0] and 'TMAX' in X.CROPS['nbmhi'][0], 'NBM Hawaii has no snow messages'

# NBM scans every other row east to west: grid_values must agree with
# ecCodes' own nearest-point lookup (which honours the scan) on odd and even rows
ec.codes_set(g, 'alternativeRowScanning', 1)
ec.codes_set_values(g, np.arange(450 * 265, dtype=float))
for k in (460, 1550, 905):
    assert ec.codes_grib_find_nearest(g, lats[k], lons[k])[0].value == X.grid_values(g, p)[k // 450, k % 450], k
ec.codes_set(g, 'alternativeRowScanning', 0)
assert X.grid_values(g, p)[1, 10] == 460

# Values equal to the column index: a bilinear sample must equal its fractional column
col = np.tile(np.arange(450, dtype=np.float32), (265, 1))
spec = {'band': 1, 'value': lambda c: c, 'stops': [(0, (0, 0, 0, 255)), (254, (0, 0, 0, 255))]}
lat = np.linspace(48, 41, 64)[:, None]    # Dakotas to Iowa: inside the grid
lon = np.linspace(-101, -90, 64)[None, :]
px, _ = X.paint(spec, [col], p, lat, lon)
want = np.floor(X.grid_ij(p, lat, lon)[0])
assert (px != 255).all(), 'area over the grid has holes'
assert np.abs(px.astype(int) - np.minimum(want, 253)).max() <= 1, 'bilinear sample off'
assert (X.paint(spec, [col], p, np.array([[50.0]]), np.array([[10.0]]))[0] == 255).all(), 'Europe should be empty'

# Grid-relative winds: identity at LoV; a grid-east wind east of LoV points slightly south of east
ue, ve = X.earth_winds(p, 1.0, 0.0, 262.5)
assert abs(ue - 1) < 1e-9 and abs(ve) < 1e-9, 'rotation should vanish at LoV'
ue, ve = X.earth_winds(p, 1.0, 0.0, -74.0)
assert ue > 0.9 and -0.4 < ve < -0.1, f'rotation sign wrong: {ue:.2f}, {ve:.2f}'

# Radar bands paint the legend's exact colors, snow as negative dBZ
refc = X.FIELDS['refc']
pal = X.field_palette(refc)
band = lambda dbz, snow: int((refc['value'](np.float32(dbz), np.float32(snow)) - refc['stops'][0][0]) // refc['band'])
assert pal[band(12, 0)][:3].tolist() == [0x01, 0xb7, 0x14], 'rain 10-15 dBZ'
assert pal[band(7, 1)][:3].tolist() == [0x9f, 0xff, 0xff], 'snow 5-10 dBZ'
assert pal[band(7, 0)][3] == 0 and pal[band(-20, 0)][3] == 0, 'light rain / no echo should be clear'

for name, spec in X.FIELDS.items():
    layers = spec.get('layers', [name])
    assert sum(len(X.field_palette(X.FIELDS[n])) for n in layers) <= 255, f'{name}: palette collides with the transparent index'
    parts = [X.paint(X.FIELDS[n], [np.full((265, 450), 250, np.float32)] * len(X.FIELDS[n]['grib']), p, lat, lon)
             for n in layers]
    png = X.indexed_png(*(X.composite(*parts) if len(parts) > 1 else parts[0]))
    assert png.startswith(b'\x89PNG') and len(png) > 100, name

# Composite: radar where it has echo, satellite elsewhere, offset into the joint palette
top = (np.array([[band(0, 0), band(40, 0)]], np.uint8), pal)
base = (np.array([[3, 3]], np.uint8), X.field_palette(X.FIELDS['sat']))
px, joint = X.composite(top, base)
assert px.tolist() == [[len(pal) + 3, band(40, 0)]] and len(joint) == len(pal) + len(base[1])
# Totals band on sqrt(inches): a trace stays clear, a hundredth shows, heavy amounts stay distinct
qpf = X.FIELDS['qpf']
qpal = X.field_palette(qpf)
qband = lambda inches: int((X.band_axis(qpf, inches) - X.band_axis(qpf, 0)) // qpf['band'])
assert qpal[qband(0.005)][3] == 0 and qpal[qband(0.012)][3] > 0, 'trace vs hundredth'
assert qband(2) != qband(2.5) and qband(5) < len(qpal), 'heavy totals need their own bands'

# RTMA analyses are 'HHMM' at fh 0; RRFS cycles 'HH' plus forecast hours
assert X.frame_time('rtma', '20260928', '1615', 0) == X.frame_time('rrfs', '20260928', '16', 0) + 900
assert X.frame_time('rrfs', '20260928', '12', 30) == X.frame_time('rrfs', '20260929', '18', 0)
# .idx step text, as published: whole-day totals switch to days
assert [X.rrfs_step('APCP', h) for h in (23, 24, 48, 84)] == \
    ['0-23 hour acc fcst', '0-1 day acc fcst', '0-2 day acc fcst', '0-84 hour acc fcst']
assert X.rrfs_step('TMP', 0) == 'anl' and X.rrfs_step('TMP', 24) == '24 hour fcst'

# pack_grid round trip, including the -128 sentinel and wrapping differences
flat = np.array([-128, -128, 127, -127, 0, 5, 6, -128], np.int8)
d = np.frombuffer(X.gzip.decompress(X.pack_grid(flat)), np.int8)
assert np.array_equal(np.cumsum(d, dtype=np.int8), flat), 'pack_grid round trip'

# Forecast crops: a point read from a tile crop matches sampling the full grid
full = np.random.default_rng(1).normal(280, 5, (265, 450)).astype(np.float32)
lat0, lon0 = 41.3, -95.6
box = X.crop_box(p, X.forecast_tile(lat0, lon0))
j0, j1, i0, i1 = box
crop = (full[None, None, j0:j1, i0:i1], i0, j0, p)
want = X.sample([full], p, np.array([lat0]), np.array([lon0]))[0][0][0]
assert abs(X.crop_series(crop, lat0, lon0)[0, 0] - want) < 1e-3, 'crop sample differs from full grid'
assert X.crop_series(crop, lat0 + 3, lon0) is None, 'point outside the crop'
assert X.crop_box(p, X.forecast_tile(10.5, 40.5)) is None, 'a tile off the grid has no crop'

# Purge: stale cycles and old formats go, live ones stay, and a source whose
# newest cycle is unknown (S3 not answering yet) keeps its cache
def purge_with(cycles, rtma, nbm=('20260928', '00'), hi=(None, None)):
    X.field_cycle = lambda m, src='rrfs': cycles[m] if src == 'rrfs' else hi
    X.daily_cycle = lambda src='nbm': nbm if src == 'nbm' else (None, None)
    X.blend_cycle = lambda src='nbmh': (None, None)
    X.rtma_frames, X.rtma_hi_frame = (lambda: rtma), (lambda: (None, None))
    for d in ('rrfs2026092806', 'rrfs2026092812', 'rtma202609281600', 'rtma202609281615', '2026092812',
              'nbm2026092712', 'nbm2026092800'):
        os.makedirs(os.path.join(X.FIELD_DIR, d), exist_ok=True)
    open(os.path.join(X.FIELD_DIR, 'rrfs2026092812', 'old.npy'), 'w').close()
    open(os.path.join(X.FIELD_DIR, 'rrfs2026092812', 'fc_40_-74.npz'), 'w').close()
    X.purge_fields()
    return sorted(os.listdir(X.FIELD_DIR))
live = {'hourly': ('20260928', '12'), 'extended': ('20260928', '12')}
assert purge_with(live, [('20260928', '1615')]) == ['nbm2026092800', 'rrfs2026092812', 'rtma202609281615']
assert os.listdir(os.path.join(X.FIELD_DIR, 'rrfs2026092812')) == ['fc_40_-74.npz'], 'crops kept, other files swept'
# Run switch: the previous run stays (its forecast crops serve) until preload releases it
switched = {'hourly': ('20260928', '18'), 'extended': ('20260928', '18')}
assert 'rrfs2026092812' in purge_with(switched, [('20260928', '1615')]), 'previous run kept through the switch'
X._forecast_run['rrfs']['prev'] = None
assert 'rrfs2026092812' not in purge_with(switched, [('20260928', '1615')]), 'released run purged'
# The NBM run switches the same way
assert 'nbm2026092800' in purge_with(switched, [('20260928', '1615')], ('20260928', '12')), 'previous NBM run kept'
X._forecast_run['nbm']['prev'] = None
assert 'nbm2026092800' not in purge_with(switched, [('20260928', '1615')], ('20260928', '12')), 'released NBM run purged'
cold = {'hourly': (None, None), 'extended': ('20260928', '12')}
X._forecast_run['nbm'] = {'cur': None, 'prev': None}
assert purge_with(cold, [], (None, None)) == ['nbm2026092712', 'nbm2026092800', 'rrfs2026092806',
                                              'rrfs2026092812', 'rtma202609281600', 'rtma202609281615']
# Hawaii runs purge on their own source's state: kept while unknown, gone once a newer run is known
os.makedirs(os.path.join(X.FIELD_DIR, 'rrfshi2026092700'))
assert 'rrfshi2026092700' in purge_with(live, [('20260928', '1615')]), 'unknown Hawaii run kept'
assert 'rrfshi2026092700' not in purge_with(live, [('20260928', '1615')], hi=('20260928', '12')), 'stale Hawaii run purged'
# The map's Hawaii run (its CONUS cycle) stays even once the Hawaii forecast crops move to a newer run
os.makedirs(os.path.join(X.FIELD_DIR, 'rrfshi2026092812'))
assert 'rrfshi2026092812' in purge_with(live, [('20260928', '1615')], hi=('20260928', '18')), 'map Hawaii run kept'

# Map over Hawaii: past the CONUS grid, an RRFS frame paints the same run's Hawaii
# grid, an RTMA-RU frame the hourly Hawaii analysis out when it came out
X.rtma_hi_frame = lambda: ('20260928', '16')
assert X.hi_frame(('rrfs', '20260928', '12', 5)) == ('rrfshi', '20260928', '12', 5)
assert [X.hi_frame(('rtma', '20260928', c, 0)) for c in ('1600', '1615', '1630', '1645', '1745')] == \
    [('rtmahi', '20260928', h, 0) for h in ('15', '15', '16', '16', '17')], 'hourly step at :30, fixed per frame'
assert X.hi_frame(('rtma', '20260929', '0015', 0)) == ('rtmahi', '20260928', '23', 0)
hi_up = True
temps = {'rrfs': 280, 'rrfshi': 290, 'rtma': 280, ('rtmahi', '15'): 285, ('rtmahi', '16'): 295}


def fake_arrays(name, frame, cached_only=False):
    if frame[0].endswith('hi') and not hi_up:
        raise X.NotPublished
    k = temps.get(frame[0], temps.get(frame[::2]))
    shape, grid = ((225, 321), mp) if frame[0].endswith('hi') else ((265, 450), p)
    # wind: 1 m/s along the grid's x axis
    vals = [np.full(shape, (1.0 if i == 0 else 0.0) if name == 'wind' else k, np.float32)
            for i in range(len(X.FIELDS[name]['grib']))]
    return vals, grid


def png_px(png):
    i = png.index(b'IDAT')
    return np.frombuffer(X.zlib.decompress(png[i + 4:i + 4 + struct.unpack('>I', png[i - 4:i])[0]]), np.uint8) \
        .reshape(X.FIELD_TILE, X.FIELD_TILE + 1)[:, 1:]


real_arrays, X.field_arrays = X.field_arrays, fake_arrays
tband = lambda k: int((X.K_TO_F(k) - X.FIELDS['tmp']['stops'][0][0]) // X.FIELDS['tmp']['band'])
rrfs = ('rrfs', '20260928', '12', 5)
hon, nyc = (7, 56), (37, 48)            # z7 tiles holding Honolulu and New York
px = png_px(X.tile_png('tmp', rrfs, 7, *hon))
assert (px != 255).sum() > 10000 and set(np.unique(px)) <= {tband(290), 255}, 'Honolulu paints from the Hawaii grid'
assert set(np.unique(png_px(X.tile_png('tmp', ('rtma', '20260928', '1615', 0), 7, *hon)))) == {tband(285)}
assert set(np.unique(png_px(X.tile_png('tmp', ('rtma', '20260928', '1645', 0), 7, *hon)))) == {tband(295)}
with_hi_nyc = X.tile_png('tmp', rrfs, 7, *nyc)
hi_up = False
try:
    X.tile_png('tmp', rrfs, 7, *hon)
    raise AssertionError('a tile missing its Hawaii part must come back Partial')
except X.Partial as part:
    assert (png_px(part.body) == 255).all(), 'no Hawaii run: CONUS only, served uncached'
assert X.tile_png('tmp', rrfs, 7, *nyc) == with_hi_nyc and (png_px(with_hi_nyc) == tband(280)).all(), 'CONUS tile unchanged'
X.field_grid.cache_clear()
try:
    X.field_grid('tmp', rrfs)
    raise AssertionError('a grid missing its Hawaii part must come back Partial')
except X.Partial:
    pass
assert X.field_grid.cache_info().currsize == 0, 'a partial grid is not cached'
assert X.point_values(rrfs, 21.31, -157.86, 'tmp') == {}
hi_up = True
assert X.point_values(rrfs, 21.31, -157.86, 'tmp')['tmp'] == round(X.K_TO_F(290), 2), 'Honolulu taps read the Hawaii grid'
assert X.point_values(rrfs, 40.71, -74.0, 'tmp')['tmp'] == round(X.K_TO_F(280), 2)
assert X.point_values(('rtmahi', '20260928', '15', 0), 21.31, -157.86, None)['tmp'] == round(X.K_TO_F(285), 2), \
    "the overview's Hawaii now reads its own frame"
glat, glon = X.grid_axes()
cell = lambda lat, lon: (int(round((X.MAP_BBOX[3] - lat) / X.FIELD_GRID_STEP)), int(round((lon - X.MAP_BBOX[0]) / X.FIELD_GRID_STEP)))
unpack = lambda b: np.cumsum(np.frombuffer(X.gzip.decompress(b), np.int8), dtype=np.int8).reshape(-1, len(glat), len(glon))
X.field_grid.cache_clear()
g = unpack(X.field_grid('tmp', rrfs))[0]
assert g[cell(21.31, -157.86)] == round(X.K_TO_F(290)) and g[cell(40.71, -74.0)] == round(X.K_TO_F(280)), 'numbers over both'
assert g[cell(30.0, -145.0)] == -128, 'open Pacific between the grids is empty'
# Grid-relative winds turn per grid: Hawaii's Mercator winds stay due east
u, v = unpack(X.field_grid('wind', rrfs))
assert (u[cell(21.31, -157.86)], v[cell(21.31, -157.86)]) == (2, 0), 'Hawaii winds unrotated'
# Close up: a part of the same map, finer, out to whole degrees and never past the map
assert X.field_box(-122.6, 37.2, -121.9, 38.1) == (-123, 37, -121, 39)
assert X.field_box(-64, 40, -60.5, 41) == (-64, 40, -61, 41), 'cut at the edge of the map'
assert X.field_box(-80, 35, -69.9, 36) is None and X.field_box(-75, 41, -74, 41) is None and X.field_box(10, 40, 11, 41) is None
assert X.field_box(float('nan'), 40, -74, 41) is None and X.field_box(-75, 40, float('inf'), 41) is None
box = X.field_box(-74.5, 40.2, -73.5, 41.1)
clat, clon = X.field_box_axes(box, 0.025)
assert (clat[0], clon[0], len(clat), len(clon)) == (42, -75, 81, 81) and abs(clat[-1] - 40) + abs(clon[-1] + 73) < 1e-9
X.field_grid.cache_clear()
real_layers = X.grid_layers       # a slope tells every cell from its neighbor
X.grid_layers = lambda name, frame, lat, lon: [np.rint((lat[:, None] - 40) * 40 - (lon[None, :] + 73) * 20).astype(np.int8)]
crop = np.cumsum(np.frombuffer(X.gzip.decompress(X.field_crop('tmp', rrfs, box, 0.025)), np.int8), dtype=np.int8).reshape(81, 81)
whole = unpack(X.field_grid('tmp', rrfs))[0]
r, c = cell(42.0, -75.0)
for i, j in ((0, 0), (5, 3), (20, 20)):           # every 4th cell of the crop is one of the whole map's
    assert abs(int(crop[4 * i, 4 * j]) - int(whole[r + i, c + j])) <= 1, (i, j)
assert crop[0, 0] - crop[0, 2] == 1, 'finer than the whole map'
X.grid_layers = real_layers
X.field_grid.cache_clear()
X.field_crop.cache_clear()
X.field_arrays = real_arrays
# Smoke goes by the name of all aerosols in the .idx; snow on the ground is masked over water, which is none
assert [X.rrfs_step('SMOKE', fh) for fh in (0, 6)] == [
    'anl:aerosol=Particulate organic matter dry', '6 hour fcst:aerosol=Particulate organic matter dry']
assert X.rrfs_step('SNOD', 24) == '24 hour fcst'
masked = ec.codes_clone(g_msg)
ec.codes_set(masked, 'missingValue', 9999)
ec.codes_set(masked, 'bitmapPresent', 1)
depth = np.full(450 * 265, 0.5)
depth[:450] = 9999
ec.codes_set_values(masked, depth)
for msg, sea in (('SNOD', 0), ('TMP', 9999)):
    path = os.path.join(os.environ['CACHE_DIR'], f'{msg}_f006.grib2')
    with open(path, 'wb') as fp:
        fp.write(ec.codes_get_message(masked))
    a, _ = X.decoded(path)
    assert (a[0] == sea).all() and abs(a[1:] - 0.5).max() < 1e-3, msg
    os.remove(path)

# NBM .idx step text, as published: hours throughout, the probability descriptor after the step
assert [X.nbm_step(m, 24) for m in X.DAILY_MSGS] == \
    ['24 hour fcst', '24 hour fcst', '24 hour fcst', '18-24 hour acc fcst', '18-24 hour acc fcst',
     '18-24 hour acc fcst', '12-24 hour max fcst', '12-24 hour min fcst', '12-24 hour acc fcst:prob >0.254',
     '12-24 hour max fcst:ens std dev', '12-24 hour min fcst:ens std dev', '18-24 hour acc fcst:prob >0.254',
     '18-24 hour acc fcst:probability forecast']
assert X.nbm_step('APCP', 6) == '0-6 hour acc fcst' and X.nbm_step('TMAX', 264) == '252-264 hour max fcst'
# 12 h windows end at 00z (TMAX, day PoP) and 12z (TMIN, night PoP), never before the run
has = lambda c, m: [fh for fh in range(6, 49, 6) if X.nbm_has(c, m, fh)]
assert has('00', 'TMAX') == [24, 48] and has('00', 'TMIN') == [12, 36] and has('00', 'POP12') == [12, 24, 36, 48]
assert has('12', 'TMAX') == [12, 36] and has('12', 'TMIN') == [24, 48] and has('06', 'TMAX') == [18, 42]
assert has('00', 'APCP') == list(range(6, 49, 6))
assert X.nbm_has('00', 'TSTM', 192) and not X.nbm_has('00', 'TSTM', 198) and X.nbm_has('00', 'APCP', 264)
assert X.nbm_has('00', 'ICE', 54) and not X.nbm_has('00', 'ICE', 60)

# .idx matching: a probability row listed before the plain one, percentile
# and std dev rows beside them; each wanted message gets its own byte range
idx = '\n'.join(f'{n}:{n * 100}:d=2026092800:{t}' for n, t in enumerate([
    'APCP:surface:18-24 hour acc fcst:prob >0.254:prob fcst 255/255',
    'APCP:surface:12-24 hour acc fcst:prob >0.254:prob fcst 255/255',
    'APCP:surface:18-24 hour acc@(fcst,dt=6 hour),missing=0:50% level',
    'APCP:surface:18-24 hour acc fcst:',
    'TMP:2 m above ground:24 hour fcst:ens std dev',
    'TMP:2 m above ground:24 hour fcst:',
    'WIND:10 m above ground:24 hour fcst:'], 1))
ranges = []


def fake_get(url, headers=None, timeout=None):
    if url.endswith('.idx'):
        return idx.encode()
    ranges.append(headers['Range'])
    return b''


real_get, grib.http_get = grib.http_get, fake_get
X.fetch_idx_fields('u', [('APCP', 'surface')], X.nbm_step('APCP', 24))
X.fetch_idx_fields('u', [('APCP', 'surface')], X.nbm_step('POP12', 24))
X.fetch_idx_fields('u', [('TMP', '2 m above ground'), ('WIND', '10 m above ground')], '24 hour fcst')
grib.http_get = real_get
assert ranges == ['bytes=400-499', 'bytes=200-299', 'bytes=600-699', 'bytes=700-'], ranges

# Daily rows from a 00z run on 2026-09-28 (EDT, UTC-4), every message every 6 h where published
hours = list(X.CROPS['nbm'][1])
value = {'TMAX': lambda fh: 300 + fh / 12, 'TMIN': lambda fh: 280 + fh / 12, 'POP12': lambda fh: fh,
         'APCP': lambda fh: 2.54, 'ASNOW': lambda fh: 0.3 if fh == 42 else 0, 'FICEAC': lambda fh: 0,
         'TMAXSD': lambda fh: 2, 'TMINSD': lambda fh: 1.5, 'TCDC': lambda fh: fh % 24 * 4, 'ICE': lambda fh: 50, 'TSTM': lambda fh: 50, 'WIND': lambda fh: fh / 6, 'GUST': lambda fh: fh / 3}
series = lambda cycle, msgs: {m: np.array([value[m](fh) if X.nbm_has(cycle, m, fh) else np.nan for fh in hours])
                              for m in msgs}
rows = X.daily_rows(X.frame_time('nbm', '20260928', '00', 0), hours, series('00', X.DAILY_MSGS))
by = {r['date']: r for r in rows}
# The chance of a thunderstorm beside the hours and days it is given for: windows end at 00, 06, 12 and 18z
_run = X.frame_time('nbm', '20260928', '00', 0)
_tstm = [(_run + fh * 3600, 40.0 if fh == 24 else 5.0) for fh in range(6, 193, 6)]
_h, _d = X.with_thunder({'start': _run, 'step': 3600, 'tmp': [60] * 200}, rows, _tstm, X.DAILY_TZ, _run)
assert _h['thunder'][:1] + _h['thunder'][18:26] == [None, 2, 42, 42, 42, 42, 42, 42, 2] and _h['thunder'][193:] == [None] * 7, _h['thunder']
_t = {d['date']: d.get('thunder') for d in _d}
assert _t['2026-09-28'] > 35 > 20 > _t['2026-09-29'] and _t['2026-10-04'] and not any(v for k, v in _t.items() if k > '2026-10-04'), _t
assert X.with_thunder(None, None, _tstm, X.DAILY_TZ, _run) == (None, None) and X.with_thunder(None, rows, [], X.DAILY_TZ, _run) == (None, rows)
assert [r['date'] for r in rows] == [f'2026-09-{d}' for d in (28, 29, 30)] + [f'2026-10-{d:02d}' for d in range(1, 9)]
d = by['2026-09-28']
# TMAX 12z-00z ends at f024, TMIN 00z-12z at f012; day PoP ends at f024, night PoP at f012
assert (d['hi'], d['lo'], d['pop_day'], d['pop_night']) == (round(X.K_TO_F(302)), round(X.K_TO_F(281)), 24, 12), d
# 8 in 10 around the high: 1.28 of the NBM's own 2 K spread each way
assert d['hi_range'] == [round(X.K_TO_F(302 + s * 1.2816 * 2)) for s in (-1, 1)], d['hi_range']
assert d['lo_range'] == [round(X.K_TO_F(281 + s * 1.2816 * 1.5 * 1.3)) for s in (-1, 1)], d['lo_range']
# 6 h amounts 06z-06z: f012..f030. The 00z-06z bucket (f006, middle 11pm on the 27th)
# makes a 27th with no hi or lo, which is left out
assert d['qpf'] == 0.4 and d['snow'] == 0 and d['ptype'] == 'rain', d
# Instantaneous values at valid time: 06z, 12z, 18z and 00z (8pm): f006..f024
assert (d['wind'], d['gust'], d['cloud']) == (round(4 * 2.23694), round(8 * 2.23694), 36), d
# 30 cm of snow (12z-18z on the 29th) outweighs 4 x 2.54 mm of rain as liquid
assert by['2026-09-29']['snow'] == 11.8 and by['2026-09-29']['ptype'] == 'snow', by['2026-09-29']
# A 00z run's last day ends at 8pm, before its 2am-2am total: no partial total
assert by['2026-10-08']['qpf'] is None and by['2026-10-08']['ptype'] is None and by['2026-10-08']['hi'] is not None
# The last day with a hi ends the list (f264 = 8pm Oct 8)
assert by['2026-10-08']['hi'] == round(X.K_TO_F(322))
# A 12z run has no TMIN for its own morning: today is listed with lo None; the last TMAX is f252
rows12 = X.daily_rows(X.frame_time('nbm', '20260928', '12', 0), hours, series('12', ('TMAX', 'TMIN')))
assert rows12[0]['date'] == '2026-09-28' and rows12[0]['lo'] is None and rows12[0]['hi'] == round(X.K_TO_F(301))
assert rows12[-1]['date'] == '2026-10-08', rows12[-1]
# Winter (EST, UTC-5): the same windows land on the same dates
w = X.daily_rows(X.frame_time('nbm', '20260115', '00', 0), hours, series('00', ('TMAX', 'TMIN')))
assert w[0]['date'] == '2026-01-15' and w[0]['lo'] == round(X.K_TO_F(281)) and w[0]['hi'] == round(X.K_TO_F(302))
# The New York zone passed explicitly gives the same rows as the default
ny = X.daily_rows(X.frame_time('nbm', '20260928', '00', 0), hours, series('00', X.DAILY_MSGS), X.place_zone('America/New_York'))
assert ny == rows
# Los Angeles (PDT, UTC-7): the overnight low (00z-12z, ending 5am) lands on that
# morning's date, not the evening before as its 06z midpoint would put it
la = X.daily_rows(X.frame_time('nbm', '20260928', '00', 0), hours, series('00', X.DAILY_MSGS),
                  X.place_zone('America/Los_Angeles'))
lb = {r['date']: r for r in la}
assert [r['date'] for r in la] == [r['date'] for r in rows], [r['date'] for r in la]
d = lb['2026-09-28']
assert (d['hi'], d['lo'], d['pop_day'], d['pop_night']) == (round(X.K_TO_F(302)), round(X.K_TO_F(281)), 24, 12), d
assert lb['2026-09-29']['lo'] == round(X.K_TO_F(283)) and lb['2026-10-08']['lo'] == round(X.K_TO_F(301))
# Pacific day: instantaneous values 12z, 18z, 00z, 06z (5am-11pm PDT) = f012..f030;
# 6 h amounts 06z-06z (11pm-11pm PDT) = f012..f030 too
assert (d['wind'], d['gust'], d['cloud'], d['qpf']) == (round(5 * 2.23694), round(10 * 2.23694), 36, 0.4), d
# Snow at f042 (12z-18z on the 29th) is the 29th in Los Angeles as well
assert lb['2026-09-29']['snow'] == 11.8
# Hawaii (HST, UTC-10): TMIN 00z-12z is 2pm-2am, so the 5am low (15z) only shows in the
# 3-hourly temperatures; day PoP is the 6 h windows whose middle is 6am-6pm HST
hh = list(X.CROPS['nbmhi'][1])
hv = {'TMAX': lambda fh: 302, 'TMIN': lambda fh: 293, 'TMP': lambda fh: 290 if fh % 24 == 15 else 300,
      'POP06': lambda fh: fh, 'TMAXSD': lambda fh: 2, 'TMINSD': lambda fh: 1.5, 'APCP': lambda fh: 0, 'TCDC': lambda fh: 50, 'WIND': lambda fh: 3, 'GUST': lambda fh: 6}
hs = {m: np.array([hv[m](fh) if X.nbm_hi_has('00', m, fh) else np.nan for fh in hh]) for m in X.CROPS['nbmhi'][0]}
assert not X.nbm_hi_has('00', 'APCP', 3) and X.nbm_hi_has('00', 'TMP', 3) and not X.nbm_hi_has('00', 'TMP', 195)
hb = {r['date']: r for r in X.daily_rows(X.frame_time('nbmhi', '20260928', '00', 0), hh, hs, X.place_zone('Pacific/Honolulu'))}
d = hb['2026-09-29']
assert (d['lo'], d['hi']) == (round(X.K_TO_F(290)), round(X.K_TO_F(302))), d
# Sep 28 HST: day windows end f024 (8am-2pm) and f030 (2pm-8pm); night ones f012 and f018
assert (hb['2026-09-28']['pop_day'], hb['2026-09-28']['pop_night']) == (30, 18), hb['2026-09-28']
assert hb['2026-09-28']['snow'] is None and hb['2026-09-28']['ptype'] is None
# The run starts 2pm on the 27th HST: its 5pm sample alone makes no row for the 27th
assert min(hb) == '2026-09-28', sorted(hb)[:2]
# Days the ensemble covers read from the hourly line and the members; the rest stay NBM's
C, L3 = X.members.C, np.array(X.members.LEADS)
warmth = lambda t: 50 + 15 * np.sin((np.asarray(t, float) / 3600 - 15) / 24 * 2 * np.pi)      # warmest 21z, coldest 09z


def ensemble(start, lon=-74.0, plus=0.0):
    mid = warmth(start + 3600 * L3) + plus
    q = np.array([mid + z for z in (-4, -2, 0, 2, 4)])
    return {'start': start, 'lon': lon, 'best': {n: {'mid': mid, 'q': q} for n in ('tmp', 'wnd')}}


def hours_of(start, pt, plus=0.0):
    t = start + 3600 * np.arange(85)
    flat = [50.0] * 85
    return X.with_ranges({'start': start, 'tmp': [round(float(x), 1) for x in warmth(t) + plus], 'wind': flat, 'gust': flat, 'dpt': [10.0] * 85}, pt)


t0 = X.frame_time('nbm', '20260928', '00', 0)
pt = ensemble(t0)
ln = hours_of(t0, pt)
at = lambda h: ln['tmp'][h]
assert at(21) == 67 and at(9) == 33 and at(15) == 50 and at(5) == round(float(warmth(5 * 3600)), 1), 'a thermometer goes 2 F past the line at the extremes, and only there'
assert ln['tmp'][70] == round(float(warmth(t0 + 70 * 3600)), 1), 'past the ensemble the line is left alone'
p10, p90 = (ln['range']['tmp'][k] for k in ('p10', 'p90'))
assert p10[21] == 63 and p90[9] == round(33 + 4 * 1.2, 1) and p90[15] == 54
real_amount, X.members.amount = X.members.amount, lambda pt, name, a, b: [0.1, 0.32, 0.9] if name == 'rain' else [0, 0, 0.04]
got = {r['date']: r for r in X.with_line(rows, ln, [pt], now=t0)}
d = got['2026-09-29']
assert (d['hi'], d['hi_range'], d['lo'], d['lo_range']) == (67, [63, 71], 33, [28, 38]), d
assert d['hi'] == max(ln['tmp'][36:49]) and d['lo'] == min(ln['tmp'][24:40]), 'the printed ones are the line\'s own'
assert 40 < d['freeze'] < 50 and 'freeze' not in got['2026-10-02'], d
# rain adds up 06z-06z: the 28th and 29th lie inside a 00z run's 60 hours, the 30th does not
assert (d['qpf'], d['qpf_range'], d['snow_range']) == (0.32, [0.1, 0.9], [0, 0]) and 'qpf_range' not in got['2026-09-30']
assert got['2026-10-02'] == by['2026-10-02'] and by['2026-09-29']['hi'] != 67, 'other days, and the rows given, are not changed'
# A run that starts at the day's end knows neither this morning's low nor the rain so far: the run before it does, or NBM's stay
late = t0 + 24 * 3600
new = ensemble(late)
ln2 = hours_of(late, new)
got = {r['date']: r for r in X.with_line(rows, ln2, [new, pt], now=late)}
assert (got['2026-09-28']['lo'], got['2026-09-28']['hi'], got['2026-09-28']['qpf']) == (33, 67, 0.32) and 'freeze' not in got['2026-09-28'], got['2026-09-28']
alone = {r['date']: r for r in X.with_line(rows, ln2, [new], now=late)}
assert all(alone['2026-09-28'][k] == by['2026-09-28'][k] for k in ('hi', 'lo', 'qpf')) and alone['2026-09-29']['hi'] == 67
X.members.amount = real_amount
# What the hour's analysis says of the line's error comes off it for ten hours; one too big or off the line is left
assert X.error_now(ln, pt, None) is None and X.error_now(ln, pt, (t0 - 3600, 50.0)) is None and X.error_now(ln, pt, (t0 + 15 * 3600, 10.0)) is None
seen = X.error_now(hours_of(t0, ensemble(t0, plus=3)), pt, (t0 + 15 * 3600, 47.0))
assert seen[0] == t0 + 15 * 3600 and abs(seen[1] - 3) < 0.11, seen       # through this run: whatever the line it is given
raw = {'start': t0, 'tmp': [round(float(x), 1) for x in warmth(t0 + 3600 * np.arange(85))], 'wind': [50.0] * 85, 'gust': [50.0] * 85, 'dpt': [10.0] * 85}
moved = X.with_ranges(raw, pt, (t0 + 15 * 3600, 3.0))
# the plume's best line has the same correction, and stays as it was when the hour cannot be had
real = X.serving_run, X.line_series, X.hour_analysis, X.note_tile, X.PLUME_WAIT_S
X.note_tile, X.PLUME_WAIT_S = lambda tile: None, 0
X.serving_run, X.line_series, X.hour_analysis = lambda *a: (('20260928', '00'), False), lambda *a: raw, lambda *a: (t0 + 15 * 3600, 47.0)
near, whole = X.this_hour(pt, 40.7, -74.0)
near = near['best']['tmp']['mid']
assert whole is True
assert abs(near[X.members.LEADS.index(15)] - (pt['best']['tmp']['mid'][X.members.LEADS.index(15)] - 2.7)) < 0.11 and near[-1] == pt['best']['tmp']['mid'][-1]
X.hour_analysis = lambda *a: 1 / 0
assert X.this_hour(pt, 40.7, -74.0) == (pt, False)
X.serving_run = lambda *a: (None, True)
assert X.this_hour(pt, 40.7, -74.0) == (pt, False), 'its crops are still being cut'
X.serving_run, X.line_series, X.hour_analysis, X.note_tile, X.PLUME_WAIT_S = real
assert abs(moved['tmp'][15] - (at(15) - 2.7)) < 0.11 and moved['tmp'][27] == ln['tmp'][27] and moved['wind'] == ln['wind'], (moved['tmp'][15], at(15), moved['tmp'][27], ln['tmp'][27])
assert moved['range']['tmp']['p90'][15] - moved['tmp'][15] < 0.5 * (p90[15] - at(15))
# Today's rain: what fell since 06z and what is to come, unless one of them is unknown
real_fell, X.rain.fell = X.rain.fell, lambda la, lo, a, b: 0.5 if (a, b) == (t0 + 6 * 3600, t0 + 13 * 3600) else None
X.members.amount = lambda pt, name, a, b, hrrr=None: [0.1, 0.3, 0.8] if (name, a, b) == ('rain', t0 + 13 * 3600, t0 + 30 * 3600) else None
today = lambda now: X.rain_today([{'date': '2026-09-28', 'qpf': 9}, {'date': '2026-09-29', 'qpf': 8}], pt, 40.7, -74.0, X.DAILY_TZ, now, None)
for minutes in (13 * 60 + 5, 14 * 60 + 1):                             # the last hour's radar is not in yet
    assert today(t0 + minutes * 60) == [{'date': '2026-09-28', 'qpf': 0.8, 'qpf_range': [0.45, 1.45]}, {'date': '2026-09-29', 'qpf': 8}]
assert today(t0 + 16 * 3600)[0]['qpf'] == 9 and today(t0 + 5 * 3600)[0]['qpf'] == 9
X.rain.fell, X.members.amount = real_fell, real_amount
# The newest whole hour, without waiting: the one before it until it is here, none older than two hours
real = X.rtma_frames, X.msg_path, X.decoded, X.warm_one, X._now_pool
X.rtma_frames = lambda: [('20260928', c) for c in ('1000', '1100', '1115', '1200', '1215')]
X._now_pool = type('P', (), {'submit': lambda self, fn, key: asked.append(key[2])})()
asked, have = [], '1100'
X.msg_path = lambda src, d, c, fh, m: __file__ if c == have else '/none'
X.decoded = lambda path: (np.full((3, 3), 283.15), None)
real_sample, X.sample = X.sample, lambda a, p, la, lo: ([a[0][:1, 0]], np.array([True]))
assert X.hour_analysis(40, -90, t0 + 12.4 * 3600) == (t0 + 11 * 3600, 50.0) and asked == ['1200']
assert X.hour_analysis(40, -90, t0 + 12.5 * 3600) and asked == ['1200'], 'asked for once'
have = '1000'
assert X.hour_analysis(40, -90, t0 + 12.4 * 3600) is None
X.rtma_frames, X.msg_path, X.decoded, X.warm_one, X._now_pool = real
X.sample = real_sample
X._warming.clear()
# A day that only cools: no invented turn at the window's edge
fall = 60 - np.arange(85) / 2
flat = C.bend(t0 + 3600.0 * np.arange(85), fall, np.array([fall - 4, fall - 2, fall + 2, fall + 4]), t0 + 3600 * L3, -74)
assert np.allclose(flat[0], fall)
# The hourly line and the 3-hourly one bend the same extremes: here only the hours between turn
t1, wob = t0 + 3600.0 * np.arange(61), 60 - np.arange(61) / 2
wob[13:15] = 40, 39
sides = lambda x: np.array([x - 4, x - 2, x + 2, x + 4])
assert np.allclose(C.bend(t1, wob, sides(wob), t1[::3], -74)[0], wob) and np.allclose(C.bend(t1[::3], wob[::3], sides(wob[::3]), t1[::3], -74)[0], wob[::3])
# The ensemble ends at 12z on the 30th with the line still falling: the low goes on down with it to 15z, and a
# high left from NBM that ends up under the low takes NBM's low back
cold = {'start': t0, 'tmp': [round(x, 1) for x in fall], 'range': {'tmp': {k: [round(x + z, 1) if n <= 60 else None for n, x in enumerate(fall)] for k, z in (('p10', -4), ('p90', 4))}}}
lo = X.day_extremes(cold, [pt], '2026-09-30', X.DAILY_TZ)
assert list(lo) == ['lo'] and np.allclose(lo['lo'], (28.5, 24.5, 32.5)), lo
X.members.amount = lambda *a: None
one = lambda hi, lo_: X.with_line([{'date': '2026-09-30', 'hi': hi, 'lo': lo_, 'lo_range': [1, 2]}], cold, [pt], now=t0)[0]
assert one(40, 20) == {'date': '2026-09-30', 'hi': 40, 'lo': 29, 'lo_range': [25, 33], 'freeze': one(40, 20)['freeze']}
back = one(27, 20)
assert (back['hi'], back['lo'], back['lo_range'], back['hi_range']) == (27, 20, [1, 2], None) and back['freeze'] > 85, back
X.members.amount = real_amount
# An hour whose amount fell as snow is one of snow, though it has stopped by the end of it
real = X.load_crop, X.crop_series, X.earth_winds
want = {'APCP': [0, .254, .508, .762, .762], 'ASNOW': [0, .00254, .00508, .00508, .00508], 'CSNOW': [0, 1, 0, 0, 0]}
X.load_crop, X.earth_winds = (lambda path: (0, 0, 0, None)), (lambda p, u, v, lon: (u, v))
X.crop_series = lambda *a: np.array([want.get(m, [280.0] * 5) for m in X.FORECAST_MSGS], float)
got = X.hourly_series('20260928', '00', 40.7, -74.0)
X.load_crop, X.crop_series, X.earth_winds = real
assert got['qpf'] == [0, .01, .01, .01, 0] and got['snow'] == [0, .1, .1, 0, 0] and got['snowflag'] == [False, True, True, False, False], got
# Days start where their 6-hourly windows do: 06z in the lower 48 all year, 12z in Hawaii
z = lambda day, name: [X.time.strftime('%d%H', X.time.gmtime(x)) for x in X.day_amounts(day, X.place_zone(name))]
for day in ('2026-07-10', '2026-12-10', '2026-11-01'):
    nxt = f'{int(day[-2:]) + 1:02d}'
    assert all(z(day, n) == [day[-2:] + '06', nxt + '06'] for n in ('America/New_York', 'America/Denver', 'America/Los_Angeles')), day
    assert z(day, 'Pacific/Honolulu') == [day[-2:] + '12', nxt + '12']
assert [X.nearest(v) for v in (44.5, 44.449, -0.5, -1.6)] == [45, 44, 0, -2]
# Rain of days 3 to 7: NBM's percentiles for days ending 12z, moved to ones ending 06z by where its amounts fall
assert 'qmd/blend.t{cycle}z.qmd.f{fh}' in X.NBM_QMD_URL
assert [X.quantile_step(m, fh) for m, fh in (('P10', 78), ('P90', 96), ('APCP', 84))] == \
    ['54-78 hour acc fcst:10% level', '3-4 day acc fcst:90% level', '78-84 hour acc fcst']
qh = X.CROPS['nbmq'][1]
rain = np.full((4, len(qh)), np.nan)
rain[0] = [25.4 if 90 < fh <= 102 else 0 for fh in qh]                  # 2 in, all of it from 18z on day 3 to 06z
for k, v in ((1, 0.4), (2, 1.6), (3, 4.0)):
    rain[k] = [25.4 * v if fh in (78, 108) else 0 if fh in X.QUANTILE_ENDS['00'] else np.nan for fh in qh]
real = X.load_crop, X.crop_path, X.crop_series
X.load_crop, X.crop_path, X.crop_series = (lambda p: p), (lambda *a: a), (lambda crop, la, lo: rain)
q = X.rain_quantiles('20260928', '00', 40.7, -74.0)
X.load_crop, X.crop_path, X.crop_series = real
ends = {fh: t0 + fh * 3600 for fh in (78, 102, 126, 150, 174)}
assert sorted(q) == sorted(ends.values())
assert np.allclose(q[ends[78]], (0.2, 1.6, 3.0)), 'a day NBM has itself is taken as it is'
share = 2.3 / 2.4                                                      # of the window ending 108
assert np.allclose(q[ends[102]], (0.3 * 0.4 * share, 1.6 * share, 0.75 * 4 * share)), q[ends[102]]
later = {r['date']: r for r in X.later_amounts([{'date': f'2026-10-0{k}', 'qpf': a, 'snow': b, **c} for k, a, b, c in (
    (1, 2.0, 0, {}), (3, 0.0, 3.0, {}), (2, None, None, {}), (4, 0.1, 0, {'qpf_range': [0, 1]}), (9, 0.5, 3.0, {}))], q, t0, X.DAILY_TZ)}
assert later['2026-10-01']['qpf'] == round((1.6 * share + 2) / 2, 2) and later['2026-10-01']['qpf_range'][0] < later['2026-10-01']['qpf'] < later['2026-10-01']['qpf_range'][1]
assert later['2026-10-03']['snow_range'] == [0, 6.0] and 'qpf_range' not in later['2026-10-03'], 'no range for a dry day'
assert later['2026-10-02'] == {'date': '2026-10-02', 'qpf': None, 'snow': None} and later['2026-10-04']['qpf_range'] == [0, 1]
for pop, has in ((4, False), (10, True)):
    assert ('qpf_range' in X.later_amounts([{'date': '2026-10-01', 'qpf': 0.0, 'snow': 0, 'pop_day': pop, 'pop_night': None}], q, t0, X.DAILY_TZ)[0]) is has
assert not {'qpf_range', 'snow_range'} & later['2026-10-09'].keys(), 'past day 7 nothing was tested'
# Zone names: anything unusable falls back to New York
assert str(X.place_zone('America/Denver')) == 'America/Denver'
assert all(X.place_zone(n) is X.DAILY_TZ for n in ('', None, 'Nowhere/Land', '../etc/passwd', 'UTC', 'America/' + 'x' * 60))

# MRMS: sentinels map before the clip, dBZ in 0.5 steps
q = X.mrms_quantize(np.array([-99, -999, -9999, 12, 12.2, -40, 200], np.float64))
assert q.tolist() == [0, 255, 255, 88, 88, 1, 254], q.tolist()
# Nearest cell: first/last centers, both edges of a cell, off the grid
r, c = X.mrms_cells(np.array([54.995, 20.005, 54.9951, 54.9899, 56.0]), np.array([-129.995, -60.005, -129.9999, -129.9849, -131.0]))
assert r.tolist() == [0, 3499, 0, 1, -100] and c.tolist() == [0, 6999, 0, 1, -100], (r, c)
# Colors: the legend's rain table, clear below 10 dBZ and for no echo / no coverage
color = lambda dbz: X.MRMS_PALETTE[X.MRMS_LUT[X.mrms_quantize(np.array([dbz], np.float64))[0]]] \
    if X.MRMS_LUT[X.mrms_quantize(np.array([dbz], np.float64))[0]] != 255 else None
assert color(12)[:3].tolist() == [0x01, 0xb7, 0x14] and color(72)[:3].tolist() == [0xb8, 0x0c, 0x08]
assert color(7) is None and color(-99) is None and color(-999) is None
# S3 key for a scan time
assert X.mrms_key(X.calendar.timegm((2026, 9, 28, 16, 4, 0))) == \
    'CONUS/SeamlessHSR_00.00/20260928/MRMS_SeamlessHSR_00.00_20260928-160400.grib2.gz'
# Ring: newest MRMS_FRAMES (+ grace) kept, a backfilled older scan never displaces a newer one
grid = np.zeros((X.MRMS_NY, X.MRMS_NX), np.uint8)
for t in range(X.MRMS_FRAMES + 5):
    X.mrms_store(1000 + 120 * t, grid)
X.mrms_store(1000 - 120, grid)
times = X.mrms_times()
keep = X.MRMS_FRAMES + X.MRMS_GRACE
assert len(times) == keep and times[0] == 1000 + 120 * (X.MRMS_FRAMES + 5 - keep) and times[-1] == 1000 + 120 * (X.MRMS_FRAMES + 4)
# Poller: a 404 is "not yet" until the scan is overdue, then a gap to step past,
# jumping to whatever a backfill found newer
assert not X.mrms_gap(1200, 1200 + X.MRMS_LAG + 60) and X.mrms_gap(1200, 1200 + X.MRMS_LAG + X.MRMS_STEP + 1)
assert X.mrms_next(1200, None) == 1320 and X.mrms_next(1200, 1000) == 1320 and X.mrms_next(1200, 1560) == 1680
assert isinstance(X.mrms_next(1200.0, None), int)
# Tile: a 40 dBZ cell over Manhattan paints at the pixel over its lat/lon, the rest clear
g = np.zeros((X.MRMS_NY, X.MRMS_NX), np.uint8)
ro, co = X.mrms_cells(np.array([40.755]), np.array([-73.985]))
g[ro[0], co[0]] = X.mrms_quantize(np.array([40.0]))[0]
X.mrms_store(times[-1] + 120, g)
z, tx, ty = 9, 150, 192                       # the z9 tile holding 40.755N 73.985W (a cell center)
fx = (-73.985 + 180) / 360 * 2 ** z - tx
fy = (1 - np.log(np.tan(np.radians(40.755)) + 1 / np.cos(np.radians(40.755))) / np.pi) / 2 * 2 ** z - ty
assert 0 <= fx < 1 and 0 <= fy < 1
import zlib as _z
png = X.mrms_tile(times[-1] + 120, z, tx, ty)
idat = png[png.index(b'IDAT') + 4:]
px = np.frombuffer(_z.decompress(idat[:X.struct.unpack('>I', png[png.index(b'IDAT') - 4:png.index(b'IDAT')])[0]]),
                   np.uint8).reshape(X.FIELD_TILE, X.FIELD_TILE + 1)[:, 1:]
# Smooth now: the pixel over the point is at the 40 dBZ core (a pixel off center tapers a band), and the echo fades out inside its own cell
assert px[int(fy * X.FIELD_TILE), int(fx * X.FIELD_TILE)] in (7, 8), px[int(fy * X.FIELD_TILE), int(fx * X.FIELD_TILE)]
hit = np.argwhere(px != 255)
assert 10 <= len(hit) <= 110 and np.ptp(hit[:, 0]) <= 11 and np.ptp(hit[:, 1]) <= 8, (len(hit), np.ptp(hit, 0))
assert set(px[px != 255].tolist()) <= set(range(2, 9)), 'bands from 10 dBZ up to the 40 dBZ core'
# Bilinear in dBZ: a ramp across two cell centers samples exactly between them;
# no echo tapers as -32 dBZ, no coverage is left out of the weights
blk = np.array([[X.mrms_quantize(np.array([20.0]))[0], X.mrms_quantize(np.array([30.0]))[0], 255, 0]], np.uint8)
blk = np.hstack([blk, np.zeros((1, X.MRMS_NX - 4), np.uint8)])
band = lambda c: int(X.mrms_bilinear(blk, np.array([0.0]), np.array([c]))[0, 0])
assert band(0.0) == 4 and band(0.49) == 4 and band(0.51) == 5 and band(1.0) == 6, [band(c) for c in (0, .49, .51, 1)]
assert band(1.4) == 6 and band(2.0) == 255 and band(2.9) == 255, 'no coverage never paints; 30 dBZ stays 30 beside it'
assert band(3.0) == 255
try:
    X.mrms_tile(1, z, tx, ty)
    raise AssertionError('a scan outside the ring should not render')
except X.NotPublished:
    pass

# Crop box: snapped outward to whole flow texels, clamped to the grid, the step
# raised until both sides fit 2048; the header bounds are the pixel grid's edges
r0, r1, c0, c1, st = X.mrms_crop_box(-74.5, 40.3, -73.5, 41.1)
assert st == 1 and (r0, r1, c0, c1) == (1384, 1472, 5544, 5656), (r0, r1, c0, c1)
assert X.mrms_crop_bounds(r0, r1, c0, c1, st) == '-74.56,40.28,-73.44,41.16,1,0.01'
assert X.mrms_crop_box(-140, 10, -50, 60) == (0, 3520, 0, 7008, 4)        # all of CONUS: step 4, 1752 x 880
r0, r1, c0, c1, st = X.mrms_crop_box(-100, 30, -90, 40, 3)
assert st == 3 and all(v % 24 == 0 for v in (r0, r1, c0, c1)) and max(r1 - r0, c1 - c0) // st <= X.MRMS_CROP_MAX
assert X.mrms_crop_box(-20, 10, -10, 20) is None and X.mrms_crop_box(-74, 41, -73, 41) is None
assert X.mrms_crop_query({'w': ['-75'], 's': ['40'], 'e': ['-73'], 'n': ['41']}) == (-75, 40, -73, 41, 1)
assert all(X.mrms_crop_query(q) is None for q in ({'w': ['-73'], 's': ['40'], 'e': ['-75'], 'n': ['41']},
           {'w': ['x'], 's': ['40'], 'e': ['-73'], 'n': ['41']}, {'w': ['-75'], 's': ['40'], 'e': ['-73']},
           {'w': ['-75'], 's': ['40'], 'e': ['-73'], 'n': ['41'], 'step': ['0']}))
# Crop pixels: the Manhattan cell at its row/column, a cell every step
t = times[-1] + 120
cells = X.mrms_crop_box(-74.5, 40.3, -73.5, 41.1)
cp = X.mrms_crop(t, *cells)
cpx = np.frombuffer(_z.decompress(cp[cp.index(b'IDAT') + 4:-12]), np.uint8).reshape(cells[1] - cells[0], -1)[:, 1:].reshape(88, -1, 3)
assert cp[25] == 2 and cpx.shape == (88, 112, 3) and np.argwhere(cpx[..., 0]).tolist() == [[ro[0] - cells[0], co[0] - cells[2]]]
assert not cpx[..., 1:].any(), 'no PrecipFlag: no snow'
# PrecipFlag snow rides in G where the scan has it (or the newest type within MRMS_TYPE_AGE before)
X._mrms_snow['conus'][t] = X.mrms_strips(np.ones((X.MRMS_NY, X.MRMS_NX), np.uint8))
X.mrms_crop.cache_clear()
cp = X.mrms_crop(t, *cells)
cpx = np.frombuffer(_z.decompress(cp[cp.index(b'IDAT') + 4:-12]), np.uint8).reshape(cells[1] - cells[0], -1)[:, 1:].reshape(88, -1, 3)
assert (cpx[..., 1] == 255).all() and X.mrms_snow_src(t + 240) == t and X.mrms_snow_src(t + 480) is None and X.mrms_has_snow(t)
del X._mrms_snow['conus'][t]; X.mrms_crop.cache_clear()
# Motion: a blob shifted 5 quarter-res px east and 3 south over the 10-minute span is
# (5, 3) * 4 cells / 5 two-minute steps = (4, 2.4) cells per 2 minutes -> flow units x8
yy, xx = np.mgrid[:X.MRMS_FLOW_NY * 2, :X.MRMS_NX // 4]
blob = lambda cy, cx: (200 * np.exp(-((yy - cy) ** 2 + (xx - cx) ** 2) / (2 * 12.0 ** 2))).astype(np.uint8)
mot = X.mrms_motion(blob(400, 800), blob(403, 805))
assert mot.shape == (X.MRMS_FLOW_NY, X.MRMS_FLOW_NX, 2) and mot.dtype == np.int8
vx, vy = mot[201, 401].astype(float) / X.MRMS_FLOW_SCALE
assert abs(vx - 4) < 0.6 and abs(vy - 2.4) < 0.6, (vx, vy)
assert abs(mot[20, 20]).max() == 0, 'no motion far from any echo'
# Stored per scan, served as bytes + 128 over the same box at 1/8 of the crop's pixels
X.mrms_store(t - X.MRMS_FLOW_SPAN, g, blob(400, 800))
X.mrms_store(t, g, blob(403, 805))
assert X.mrms_flow_field(t) is not None and X.mrms_flow_field(t - X.MRMS_FLOW_SPAN) is None
assert X.mrms_flow_crop(t - X.MRMS_FLOW_SPAN, *X.mrms_crop_box(-75, 40, -73, 41), False) == X.mrms_flow_crop(t, *X.mrms_crop_box(-75, 40, -73, 41), False), 'a scan without a partner borrows the nearest motion'
cells = X.mrms_crop_box(-130, 20, -60, 55, 1)
fp = X.mrms_flow_crop(t, *cells, False)
assert fp[25] == 2
frgb = np.frombuffer(_z.decompress(fp[fp.index(b'IDAT') + 4:-12]), np.uint8).reshape(cells[1] // 8 // cells[4], -1)[:, 1:].reshape(cells[1] // 8 // cells[4], -1, 3)
assert frgb.shape[1] * 8 * cells[4] == cells[3] - cells[2]
fy_, fx_ = 201 // cells[4], 401 // cells[4]
assert abs((int(frgb[fy_, fx_, 0]) - 128) / 8 - 4) < 0.7 and abs((int(frgb[fy_, fx_, 1]) - 128) / 8 - 2.4) < 0.7, frgb[fy_, fx_]
assert (X.mrms_flow_array(X.mrms_mean_flow(t)) == X.mrms_flow_array(X.mrms_flow_field(t))).all()
# Data age: a repeated scan is a step older where nothing changed; new data resets it
for d in (X._mrms, X._mrms_small, X._mrms_flow, X._mrms_age):
    d['conus'].clear()
u = 5000 * X.MRMS_STEP
X.mrms_store(u, g, blob(400, 800))
X.mrms_store(u + 120, g, blob(400, 800))
X.mrms_store(u + 240, g, blob(403, 805))
assert (X.mrms_age(u) == 0).all() and (X.mrms_age(u + 120) == 12).all()
age = X.mrms_age(u + 240)
assert age[201, 401] == 0 and age[20, 20] == 24, (age[201, 401], age[20, 20])
# ...capped: unchanged past 6 minutes is steady data, not stale
X.mrms_store(u + 360, g, blob(403, 805))
X.mrms_store(u + 480, g, blob(403, 805))
assert X.mrms_age(u + 480)[20, 20] == X.MRMS_AGE_MAX and X.mrms_age(u + 480)[201, 401] == 24
# ...served in the flow texture's blue channel, where there is echo to see change in
# (and around it); none far from any echo
X.mrms_store(u + 480 - X.MRMS_FLOW_SPAN, g, blob(400, 800))
cells = X.mrms_crop_box(-130, 20, -60, 55, 1)
fp = X.mrms_flow_crop(u + 480, *cells, False)
frgb = np.frombuffer(_z.decompress(fp[fp.index(b'IDAT') + 4:-12]), np.uint8).reshape(cells[1] // 8 // cells[4], -1)[:, 1:].reshape(cells[1] // 8 // cells[4], -1, 3)
assert frgb[201 // cells[4], 401 // cells[4], 2] == 24 and frgb[5, 5, 2] == 0
# A skipped scan (long overdue) restarts ages at zero after it instead of leaving
# every later scan unknown: 12 scans, the data changes at 3 and 7, scan 5 missing
for d in (X._mrms, X._mrms_small, X._mrms_flow, X._mrms_age):
    d['conus'].clear()
T0 = 1790640000                             # far in the past: the poller has given up on the gap
q0 = np.zeros((X.MRMS_NY, X.MRMS_NX), np.uint8)
q0[1000:1400, 3000:3400] = 150
q1, q2 = q0.copy(), q0.copy()
q1[1000:1400, 3000:3400] = 170
q2[1000:1400, 3000:3400] = 190
seq = [q0, q0, q0, q1, q1, None, q1, q2, q2, q2, q2, q2]
for i, q in enumerate(seq):
    if q is not None:
        X.mrms_store(T0 + 120 * i, q, X.mrms_small(q))
ages = [None if q is None else int(X.mrms_age(T0 + 120 * i)[1200 // 8, 3200 // 8]) * X.MRMS_AGE_UNIT for i, q in enumerate(seq)]
assert ages == [0, 120, 240, 0, 120, None, 0, 0, 120, 240, 360, 360], ages
assert T0 + 120 * 11 in X._mrms_age['conus'], 'ages past the gap are kept'
# Palette texture: q -> the tile colors, clear for no echo / no coverage / under 10 dBZ
assert X.MRMS_PALETTE_PNG[25] == 6

print(f'fields: ok (grid round trip within {err:.4f} cells)')

# NEXRAD: 4/3-earth beam, gate geometry, overlap weights, QC thresholds, time alignment, activation cap
h, ground = X.nx_beam(np.array([0.0, 100e3, 230e3]), 0.5)
assert abs(h[0]) < 1e-6 and 1.4e3 < h[1] < 1.5e3 and 5.0e3 < h[2] < 5.2e3, h   # 0.5° beam: ~1.46 km at 100 km, ~5.1 km at 230 km
assert (ground <= np.array([0.0, 100e3, 230e3]) + 1e-6).all() and ground[2] > 229e3
la, lo, _ = X.NX_SITES['OKX']
s_, az = X.nx_polar_coords('OKX', np.array([la + 100e3 / 111195.0]), np.array([lo]))
assert abs(s_[0] - 100e3) < 200 and min(az[0], 360 - az[0]) < 0.01, (s_, az)
r0, r1, c0, c1 = X.nx_box('OKX')
assert r0 < (X.MRMS_NORTH - la) / X.NX_RES < r1 and c0 < (lo - X.MRMS_WEST) / X.NX_RES < c1 and r0 % X.NX_SUB == 0
# a block next to OKX: OKX's (lower) beam outweighs DIX's there
br, bc = int((X.MRMS_NORTH - la) / X.NX_RES) // X.NX_BLOCK, int((lo - X.MRMS_WEST) / X.NX_RES) // X.NX_BLOCK
assert X.nx_weight('OKX', 0.5, br, bc)[0].mean() > 100 * X.nx_weight('DIX', 0.5, br, bc)[0].mean()
# decoder on a real product (KOKX N0H, bird migration night): header, radials, class codes
h = X.nx_decode(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'testdata', 'OKX_N0H_2026_09_29_02_25_52'), 'rb').read())
assert (h['code'], h['elev'], h['lat'], h['lon'], h['t']) == (165, 0.5, 40.865, -72.864, calendar.timegm((2026, 9, 29, 2, 25, 52))), h['t']
assert h['data'].shape == (360, 1200) and set(np.unique(h['data'])) <= {0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 140}
assert (h['data'] == X.NX_BI).sum() > 1e5 and np.unique(X.nx_radials(h)).size == 360, 'birds everywhere, every radial reachable'
# QC on a synthetic scan: weak low-CC echo goes, strong low-CC echo (hail) and weak high-CC echo stay
lev = lambda dbz: int(round((dbz + 32) * 2)) + 2
thr = struct.pack('>hhh', -320, 5, 254) + bytes(26)
data = np.zeros((720, 920), np.uint8)
data[:, 100:200] = lev(20)          # a band of 20 dBZ, low CC in radials 0-359: removed
data[:, 300:400] = lev(50)          # 50 dBZ, low CC everywhere: kept
b = {'az': np.arange(720, dtype=np.float32) / 2, 'width': np.full(720, 0.5, np.float32), 'data': data, 'thr': thr, 'elev': 0.5}
ccn = np.full((360, 920), int(0.99 * 300 - 60.5), np.uint8)
ccn[:180, 100:200] = int(0.5 * 300 - 60.5)
ccn[:, 300:400] = int(0.6 * 300 - 60.5)
c = {'az': np.arange(360, dtype=np.float32), 'width': np.ones(360, np.float32), 'data': ccn, 'thr': struct.pack('>ff', 300, -60.5) + bytes(24)}
q, cls, keep = X.nx_clean(b, c)
# removed: not echo (unknown here, since it rains around it, so other radars or MRMS fill it); high-CC kept
assert np.isin(q[:300, 120:180], (0, 255)).all() and (q[420:700, 120:180] == lev(20) - 2).all()
assert (q[20:340, 320:380] == lev(50) - 2).all() and (q[420:700, 320:380] == lev(50) - 2).all(), 'strong echo stays whatever its CC'
assert (q[:, :X.NX_NEAR] == 255).all()
# blockage: a 3° run of weak radials is dropped and nx_grid bridges it from either side; a 6° gap is not bridged
data = np.full((720, 920), lev(30), np.uint8)
data[612:618] = lev(15)                       # 306-309°, 15 dB short
b = {'az': np.arange(720, dtype=np.float32) / 2, 'width': np.full(720, 0.5, np.float32), 'data': data, 'thr': thr, 'elev': 0.5}
q, cls, keep = X.nx_clean(b)
assert (~keep).sum() == 6 and not keep[612:618].any(), np.flatnonzero(~keep)
cen = (b['az'] + 0.25)[keep]
r0, r1, c0, c1 = X.nx_box('OKX')
at = lambda g, bearing: g[int((X.MRMS_NORTH - la - 60e3 * math.cos(math.radians(bearing)) / 111195.0) / X.NX_RES) - r0,
                          int((lo + 60e3 * math.sin(math.radians(bearing)) / 111195.0 / math.cos(math.radians(la)) - X.MRMS_WEST) / X.NX_RES) - c0]
g = X.nx_grid('OKX', cen, 0.5, q[keep].astype(np.uint16))
assert at(g, 307.5) == lev(30) - 2, at(g, 307.5)
wide = np.ones(720, bool)
wide[606:618] = False
assert at(X.nx_grid('OKX', (b['az'] + 0.25)[wide], 0.5, q[wide].astype(np.uint16)), 306) == 255
# time alignment: frames on MRMS times, nearest scan within NX_MAX_AGE, flow units (8 = one MRMS cell per 2 min)
ft = X.nx_frame_times(10000)
assert ft[-1] == (10000 - X.NX_LAG) // 120 * 120 and len(ft) == X.MRMS_FRAMES and all(t % 120 == 0 for t in ft)
assert X.nx_nearest([1000, 1300], 1200) == 1300 and X.nx_nearest([1000, 1300], 1150) == 1300 and X.nx_nearest([1000], 1700) is None
f = np.zeros((X.MRMS_FLOW_NY, X.MRMS_FLOW_NX, 2), np.int8)
f[..., 0] = 8
v = X.nx_block_flow(f, 30, 50)
assert np.allclose(v[..., 0], X.NX_SUB / 120) and np.allclose(v[..., 1], 0)   # NX cells per second
# activation: a view far from NYC brings its radars, the cap holds, the NYC radars stay
X.nx_touch(-88.5, 41.5, -87.5, 42.2, 1000)
assert 'LOT' in X._nx_active and all(s in X._nx_active for s in X.NX_DEFAULT)
for k, (w_, s2, e_, n_) in enumerate([(-105, 39, -104, 40), (-97.5, 32.5, -96.5, 33.2), (-81, 25.5, -80, 26.2)]):
    X.nx_touch(w_, s2, e_, n_, 2000 + k)
assert len(X._nx_active) <= X.NX_CAP and all(s in X._nx_active for s in X.NX_DEFAULT) and 'LOT' not in X._nx_active
assert not X.nx_touch(-130, 20, -60, 55, 3000), 'zoomed-out views activate nothing'
# a second far view within NX_HOLD of the first does not evict its radars; later it may
held = set(X._nx_active)
assert not X.nx_touch(-122.5, 37.3, -121.8, 37.9, 2003) and set(X._nx_active) == held
assert X.nx_touch(-122.5, 37.3, -121.8, 37.9, 2002 + X.NX_HOLD + 1) and 'MUX' in X._nx_active
# a scan that fails to decode is skipped once old, retried while young; the radar keeps moving
real = X.nx_list, X.nx_ingest, X.nx_update
now = calendar.timegm((2026, 9, 29, 3, 0, 0))
sufs = [X.nx_suffix(now - 600), X.nx_suffix(now - 300), X.nx_suffix(now - 60), X.nx_suffix(now - 30)]
def bad_ingest(site, suf, now_):
    if suf in (sufs[0], sufs[2]):
        raise ValueError('truncated')
    return True
X.nx_list, X.nx_ingest, X.nx_update = (lambda site, since, now_: [x for x in sufs if x > since]), bad_ingest, (lambda now_: None)
X._nx_active.clear(); X._nx_active['OKX'] = math.inf; X._nx_last.clear()
X.nx_poll(now)
X.nx_list, X.nx_ingest, X.nx_update = real
assert X._nx_last['OKX'] == sufs[1], X._nx_last
# crops and tiles only for the rev a frame is at (a future rev must not cache today's build)
X._nx_frames[5000] = {'blocks': {(0, 0): b''}, 'sig': {}, 'snow': {}, 'rev': 42}
assert X.nx_rev_is(5000, 42) and X.nx_rev_is(5000, 41) and not X.nx_rev_is(5000, 43) and not X.nx_rev_is(5120, 42)
del X._nx_frames[5000]
print('nexrad: ok')

# ---- point nowcast: a band of 40 dBZ 30-45 cells west of the place, moving east a cell a minute
import zlib
X._mrms['conus'].clear(); X._nx_frames.clear(); X.nowcast_at.cache_clear()
lat, lon = 40.705, -74.005
pr, pc = int((X.MRMS_NORTH - lat) / X.MRMS_RES), int((lon - X.MRMS_WEST) / X.MRMS_RES)
def scan(shift):
    q = np.zeros((X.MRMS_NY, X.MRMS_NX), np.uint8)
    q[pr - 25:pr + 26, pc - 45 + shift:pc - 30 + shift] = (40 + 32) * 2
    return q
field = np.zeros((X.MRMS_FLOW_NY, X.MRMS_FLOW_NX, 2), np.int8)
field[..., 0] = 2 * X.MRMS_FLOW_SCALE      # 2 cells east per 2 minutes
real_mean = X.mrms_mean_flow
X.mrms_mean_flow = lambda t, d='conus': zlib.compress(field.tobytes())
t0 = 1790000040
X.mrms_store(t0, scan(0))
nc = X.nowcast_at(t0, 0, lat, lon)
X.mrms_mean_flow = real_mean
wet = [m for m, v in enumerate(nc['rate']) if X.nc_wet(v)]
assert abs(wet[0] - 30) <= 1 and abs(wet[-1] - 45) <= 2 and wet == list(range(wet[0], wet[-1] + 1)), wet
assert nc['rain']['start'] == t0 + wet[0] * 60 and nc['rain']['end'] == t0 + (wet[-1] + 1) * 60 and nc['rain']['peak'] == 'heavy' and nc['rain']['kind'] == 'rain', nc['rain']
assert len(nc['dbz']) == X.NC_LEAD + 1 and len(X._nc_log[(t0, lat, lon)]['radar']) == X.NC_LEAD + 1 and nc['hrrr'] is None
assert nc['p'][0] == 0 and nc['p'][38] > 0.5 and nc['p'][20] == 0 and 'snow' not in nc, nc['p']
# the scorer: the radar that then arrives moved as forecast
for m in range(2, X.NC_LEAD + 1, 2):
    X.mrms_store(t0 + m * 60, scan(m))
X.nc_score()
s = X.read_json(X.NC_SCORE_FILE)
r = s['radar']
assert r['leads']['10'] == {'hit': 0, 'miss': 0, 'false': 0, 'dry': 1} and r['leads']['60']['dry'] == r['leads']['120']['dry'] == 1, s
assert r['onset']['n'] == 1 and r['onset']['abs_err'] <= 2 and not X._nc_log and s['blend'] == r and not s['hrrr']['leads'], s
# HRRR takes over past an hour: dry radar, the model raining (40 dBZ of rate) from +90 min
X._mrms['conus'].clear(); X.nowcast_at.cache_clear()
t1 = t0 + 7200
X.mrms_store(t1, np.zeros((X.MRMS_NY, X.MRMS_NX), np.uint8))
hp = LAMBERT_P
run = t1 - 3600
wet_q = np.full((hp['Ny'], hp['Nx']), (40 + 32) * 2, np.uint8)
no_snow = zlib.compress(np.zeros((hp['Ny'], hp['Nx']), np.uint8).tobytes())
X._hrrr = (run, hp, {run + 60 * k: (zlib.compress((wet_q if run + 60 * k >= t1 + 5400 else wet_q * 0).tobytes()), no_snow)
                     for k in range(15, 8 * 60 + 1, 15)})
X.mrms_mean_flow = lambda t, d='conus': zlib.compress(field.tobytes())
nc = X.nowcast_at(t1, 0, lat, lon)
X.mrms_mean_flow = real_mean
assert nc['p'][30] == 0 and nc['p'][90] == 0.5 and nc['p'][120] == 1 and abs(nc['dbz'][120] - 40) < 0.5, (nc['p'][85:95], nc['dbz'][120])
assert nc['hrrr']['run'] == run and nc['hrrr']['times'][0] >= t1 and nc['hrrr']['times'][-1] <= t1 + X.HRRR_AHEAD
assert nc['hrrr']['p'][nc['hrrr']['times'].index(t1 + 5400)] == 1
assert abs(X.rate_dbz(X.dbz_rate(33.0)) - 33) < 1e-3 and X.rate_dbz(0) == -32
# freezing rain from HRRR's flag past 90 minutes: the spell's worst kind names it
X.nowcast_at.cache_clear(); X.hrrr_point_run.cache_clear()
fzra = zlib.compress(np.full((hp['Ny'], hp['Nx']), 4, np.uint8).tobytes())
X._hrrr = (run, hp, {v: (zq, fzra if v >= t1 + 5400 else zk) for v, (zq, zk) in X._hrrr[2].items()})
X.mrms_mean_flow = lambda t, d='conus': zlib.compress(field.tobytes())
nc = X.nowcast_at(t1, 0, lat, lon)
assert nc['kind'][120] == 'freezing rain' and nc['rain']['kind'] == 'freezing rain' and 'snow' not in nc, nc['rain']
assert nc['hrrr']['kind'][nc['hrrr']['times'].index(t1 + 5400)] == 'freezing rain'
# Hawaii's model: the RRFS 15-minute files on the Mercator grid, whole hours read 'N hour fcst'
asked = []
hm = ec.codes_new_from_message(MERCATOR_MSG)
ec.codes_set_values(hm, np.full(321 * 225, 2 / 3600))      # 2 mm/h of PRATE (mm/s); the flags read it too, > 0.5 is off
hmsg = ec.codes_get_message(hm)
ec.codes_release(hm)
real_fetch = X.fetch_idx_fields
X.fetch_idx_fields = lambda url, wanted, step: asked.append((url, step)) or [hmsg] * len(wanted)
hi = dict(X.HRRR_MODELS)
X.HRRR_MODELS['hi'] = hi['hi'][:2] + (2,) + hi['hi'][3:]
hrun = calendar.timegm((2026, 10, 20, 5, 0, 0))
hip, hsteps = X.hrrr_fetch('20261020', '05', 'hi')
X.fetch_idx_fields, X.HRRR_MODELS = real_fetch, hi
assert [s for _, s in asked] == ['15 min fcst', '30 min fcst', '45 min fcst', '1 hour fcst',
                                 '75 min fcst', '90 min fcst', '105 min fcst', '2 hour fcst'], asked
assert asked[0][0].endswith('rrfs.20261020/05/rrfs.t05z.2dfld.2p5km.subh.f001.hi.grib2') and asked[4][0].endswith('subh.f002.hi.grib2')
assert sorted(hsteps) == [hrun + 900 * k for k in range(1, 9)] and hip['gridType'] == 'mercator'
X.hrrr_point_run.cache_clear()
X._hrrr, X._hrrr_hi = (None, None, {}), (hrun, hip, hsteps)
hrun_, hpts = X.hrrr_point(21.3069, -157.8583, hrun)
assert hrun_ == hrun and [v for v, *_ in hpts] == [hrun + 900 * k for k in range(1, 9)], hpts
assert all(abs(r - 2) < 0.1 and pw == 1 and kd == 0 for _, r, pw, kd in hpts), hpts
assert X.hrrr_point(40.7, -74.0, hrun) == (None, []), 'New York reads HRRR, not the Hawaii run'
X._hrrr, X._hrrr_hi = X._hrrr_hi, (None, None, {}); X.hrrr_point_run.cache_clear()
assert X.hrrr_point(21.3069, -157.8583, hrun) == (None, []), 'Honolulu reads the Hawaii run, not HRRR'
# radar snow from PrecipFlag: the same 40 dBZ band as snow is heavy snow by the snow relation
X._hrrr = (None, None, {}); X._mrms['conus'].clear(); X.nowcast_at.cache_clear()
band = scan(0)
X.mrms_store(t0, band, snow=(band > 0).astype(np.uint8))
nc = X.nowcast_at(t0, 0, lat, lon)
X.mrms_mean_flow = real_mean
wet = [m for m, v in enumerate(nc['rate']) if X.nc_wet(v)]
assert abs(wet[0] - 30) <= 1 and nc['rain']['kind'] == 'snow' and nc['rain']['peak'] == 'heavy', nc['rain']
assert abs(nc['rain']['rate'] - (10 ** 4 / X.NC_SNOW_ZS) ** 0.5) < 0.1 and nc['snow'][wet[0] + 3] and not nc['snow'][0]
assert X.nc_class(0.8, 1) == 'light' and X.nc_class(1.5, 1) == 'moderate' and X.nc_class(1.5, 0) == 'light'
# the type score: snowy or not where both are wet
tot = X.nc_totals()
X.nc_tally(tot, [(1.0, 1)] * 121, {30: (1.0, 0), 60: (1.0, 2), 90: (0.0, 0)})
assert tot['type'] == {'30': {'same': 0, 'diff': 1}, '60': {'same': 1, 'diff': 0}}, tot['type']
# forecasts awaiting scoring outlive a restart; ones the refilled ring cannot score are dropped
X._nc_log.clear()
X._nc_log[(5000, 40.7, -74.0)] = {'radar': [(1.0, 1), (None, 0)]}
X._nc_log[(100, 40.7, -74.0)] = {'radar': [(1.0, 0)]}
assert X.nc_save() == 2
X._nc_log.clear()
assert X.nc_load(100 + X.MRMS_FRAMES * X.MRMS_STEP + 60) == 1 and X._nc_log == {(5000, 40.7, -74.0): {'radar': [(1.0, 1), (None, 0)]}}, X._nc_log
X._nc_log.clear()
# training runs itself: dry forecasts log as one number, counts fade, the scores steer
assert X.nc_pack([(0.1, 0, 0)] * 121) == 0 and X.nc_pack([(None, None, 0)] + [(0.0, 0, 0)] * 120) != 0
assert X.nc_unpack(0) == [(0.0, 0)] * 121
tot = X.nc_totals(); X.nc_tally(tot, 0, {10: (0.0, 0), 30: (2.0, 0)})
assert tot['leads']['10']['dry'] == 1 and tot['leads']['30']['miss'] == 1, tot
old = {'decayed_at': 0, 'since': 0, 'radar': {'leads': {'10': {'hit': 10, 'miss': 4, 'false': 0, 'dry': 8}}}}
X.nc_decay(old, 30 * 86400)
assert old['radar']['leads']['10'] == {'hit': 5, 'miss': 2, 'false': 0, 'dry': 4} and old['since'] == 0, old
cell = lambda hit, miss, false: {'hit': hit, 'miss': miss, 'false': false, 'dry': 500}
sc = {'radar': {'leads': {'10': cell(40, 5, 5), '120': cell(5, 20, 20)}}, 'hrrr': {'leads': {'10': cell(10, 20, 20), '120': cell(20, 10, 10)}},
      **{f'radar@{g}': {'leads': {str(m): cell(20 + (10 if g == 0.35 else 0), 10, 10) for m in X.NC_SCORE_LEADS}} for g in X.NC_RGROWS}}
got = X.nc_learn(sc)
w = X._nc_learn['weights']
assert w[0] == 1 and w[10] == round(0.8 / (0.8 + 0.2), 3) and w[120] == round((5 / 45) / (5 / 45 + 0.5), 3), (w[10], w[120])
assert w[60] == X.nc_default_w(60) and got['rgrow'] == 0.35 and X.nc_radius(10) == X.NC_R0 + 3.5, got
assert X.nc_learn({})['rgrow'] == X.NC_RGROW and X._nc_learn['weights'] == [round(X.nc_default_w(m), 3) for m in range(121)], 'thin scores: the defaults'
X._mrms['conus'].clear()
print('nowcast: ok')

# ---- Hawaii: its own native 0.005° grid beside CONUS's, picked by box or point
HI = X.MRMS_GRIDS['hi']
# the page's radar-gl.js GRIDS clamps its crops to these same edges
assert [round(v, 9) for v in (HI.west, HI.north - HI.ny * HI.res, HI.west + HI.nx * HI.res, HI.north, HI.res)] == [-164, 15, -151, 26, 0.005]
assert X.mrms_domain(-160.5, 18.5, -154.5, 22.5) == 'hi' and X.mrms_domain(-75, 40, -73, 41) == 'conus'
assert X.mrms_domain(-20, 10, -10, 20) is None and X.mrms_domain_at(21.3069, -157.8583) == 'hi' and X.mrms_domain_at(0, 0) is None
assert X.mrms_key(X.calendar.timegm((2026, 9, 28, 16, 4, 0)), 'hi') == \
    'HAWAII/SeamlessHSR_00.00/20260928/MRMS_SeamlessHSR_00.00_20260928-160400.grib2.gz'
# a 40 dBZ cell over Honolulu at its own native cell, in the Hawaii ring only
hr, hc = (int(v[0]) for v in X.mrms_cells(np.array([21.3069]), np.array([-157.8583]), 'hi'))
assert (hr, hc) == (938, 1228), (hr, hc)
qh = np.zeros((HI.ny, HI.nx), np.uint8)
qh[hr, hc] = X.mrms_quantize(np.array([40.0]))[0]
yh, xh = np.mgrid[:HI.flow_ny * 2, :HI.nx // 4]
hblob = lambda cy, cx: (200 * np.exp(-((yh - cy) ** 2 + (xh - cx) ** 2) / (2 * 12.0 ** 2))).astype(np.uint8)
th = 1790100000
assert X.mrms_small(qh).shape == (HI.flow_ny * 2, HI.nx // 4)
X.mrms_store(th - X.MRMS_FLOW_SPAN, qh, hblob(200, 300), None, 'hi')
X.mrms_store(th, qh, hblob(203, 305), None, 'hi')
assert X.mrms_times('hi') == [th - X.MRMS_FLOW_SPAN, th] and th not in X.mrms_times()
# crop: the cell at its row/column, X-Crop names the grid's cell size (flow units are its cells)
cells = X.mrms_crop_box(-158.5, 20.5, -157, 22, 1, 'hi')
assert cells[4] == 1 and all(v % 8 == 0 for v in cells[:4])
assert X.mrms_crop_bounds(*cells, 'hi') == '-158.52,20.48,-157.00,22.00,1,0.005', X.mrms_crop_bounds(*cells, 'hi')
cp = X.mrms_crop(th, *cells, 'hi')
hh = cells[1] - cells[0]
cpx = np.frombuffer(_z.decompress(cp[cp.index(b'IDAT') + 4:-12]), np.uint8).reshape(hh, -1)[:, 1:].reshape(hh, -1, 3)
assert cpx.shape[:2] == (hh, cells[3] - cells[2]) and np.argwhere(cpx[..., 0]).tolist() == [[hr - cells[0], hc - cells[2]]]
# motion in Hawaii cells: (5, 3) quarter-res px per 10 minutes = (4, 2.4) cells per 2 minutes
fh = X.mrms_flow_array(X.mrms_flow_field(th, 'hi'), 'hi')
assert fh.shape == (HI.flow_ny, HI.flow_nx, 2)
assert abs(fh[101, 151, 0] / 8 - 4) < 1 and abs(fh[101, 151, 1] / 8 - 2.4) < 0.7, fh[101, 151]   # km-sized smoothing reads a little low on a small blob
fp = X.mrms_flow_crop(th, *cells, False, 'hi')
frgb = np.frombuffer(_z.decompress(fp[fp.index(b'IDAT') + 4:-12]), np.uint8).reshape(hh // 8, -1)[:, 1:].reshape(hh // 8, -1, 3)
assert frgb.shape[1] * 8 == cells[3] - cells[2]
# tile: the pixel over the cell's center paints (Honolulu at z9); CONUS rings play no part
clat, clon = 26 - (hr + 0.5) * 0.005, -164 + (hc + 0.5) * 0.005
fx = (clon + 180) / 360 * 2 ** 9
fy = (1 - np.log(np.tan(np.radians(clat)) + 1 / np.cos(np.radians(clat))) / np.pi) / 2 * 2 ** 9
png = X.mrms_tile(th, 9, int(fx), int(fy))
idat = png[png.index(b'IDAT') + 4:]
px = np.frombuffer(_z.decompress(idat[:X.struct.unpack('>I', png[png.index(b'IDAT') - 4:png.index(b'IDAT')])[0]]),
                   np.uint8).reshape(X.FIELD_TILE, X.FIELD_TILE + 1)[:, 1:]
assert px[int((fy % 1) * X.FIELD_TILE), int((fx % 1) * X.FIELD_TILE)] in (6, 7, 8) and 0 < (px != 255).sum() < 30   # a 0.005° cell is ~4 px here
# a scan CONUS has but Hawaii lacks: long overdue, Hawaii stays uncovered; recent, not published yet
X.mrms_store(th + 120, np.zeros((X.MRMS_NY, X.MRMS_NX), np.uint8))
assert X.mrms_tile(th + 120, 9, int(fx), int(fy)) != png
recent = int(X.time.time()) // 120 * 120
X.mrms_store(recent, np.zeros((X.MRMS_NY, X.MRMS_NX), np.uint8))
try:
    X.mrms_tile(recent, 9, int(fx), int(fy))
    raise AssertionError('Hawaii may still come')
except X.NotPublished:
    pass
X.mrms_tile(recent, 9, 150, 192)            # a CONUS tile is fine
# NEXRAD: the Hawaii radars, on the lattice 2:1 over Hawaii's cells, blending over its MRMS
assert X.nx_touch(-158.5, 20.5, -157, 22, 10 ** 7) and 'HMO' in X._nx_active and 'HKI' in X._nx_active
r0, r1, c0, c1 = X.nx_box('HMO')
ro_, co_, sub = X.nx_origin('hi')
assert sub == 2 and ro_ <= r0 < r1 <= ro_ + HI.ny * sub and co_ <= c0 < c1 <= co_ + HI.nx * sub and co_ < 0
blk = ((r0 + r1) // 2 // X.NX_BLOCK, (c0 + c1) // 2 // X.NX_BLOCK)
assert X.nx_domain(*blk) == 'hi' and blk in X.nx_blocks('HMO')
grid = np.full((r1 - r0, c1 - c0), (30 + 32) * 2, np.uint16)
fill = X.nx_mrms_block(th, *blk, X.NX_SUB, 'hi')
assert fill.shape == (X.NX_BLOCK + 2 * X.NX_SUB,) * 2
zb, _ = X.nx_block(*blk, [('HMO', 60, grid, 0.5)], fh, fill, 'hi')
bq, _, bcov = X.nx_block_arrays(zb)
assert (bq == (30 + 32) * 2).mean() > 0.5 and bcov.max() == 255
X._nx_frames[th] = {'blocks': {blk: zb}, 'sig': {}, 'snow': {blk: False}, 'rev': 7}
ncells = X.nx_crop_box(-158.5, 20.5, -157, 22, 1, 'hi')
assert ncells[2] < 0 and X.nx_crop_bounds(*ncells) == '-158.5000,20.5000,-157.0000,22.0000,1', X.nx_crop_bounds(*ncells)
assert X.nx_crop_box(-150, 20.5, -149, 22, 1, 'hi') is None, 'off the Hawaii grid'
# nowcast at Honolulu from Hawaii's radar alone (the composite over it is 30 dBZ)
X._hrrr = (None, None, {}); X.nowcast_at.cache_clear()
nc = X.nowcast_at(th, 7, 21.3069, -157.8583)
assert len(nc['rate']) == X.NC_LEAD + 1 and nc['rate'][0] is not None and X.nc_wet(nc['rate'][0]), nc['rate'][:3]
assert X.nc_observed(th, 21.3069, -157.8583)[0] == nc['rate'][0]
del X._nx_frames[th]
for d in (X._mrms, X._mrms_small, X._mrms_flow, X._mrms_age):
    d['hi'].clear(); d['conus'].clear()
print('hawaii: ok')
