"""
Teach the shipped calibration (seed.npz) how REFS snowfall forecasts turn out.

There is no live, gridded truth for new snow, so unlike rain it is learned once, here,
from the morning measurements of NWS cooperative and CoCoRaHS observers (GHCN-Daily)
against each member's snow over the same 24 hours (12Z to 12Z). Not part of the image.

    python3 train_snow.py 20261129 20261219 seed.npz        # after members.py made the rest
    python3 train_snow.py land us_mask.npz                  # where members.py learns: near the stations here
"""

import calendar
import csv
import gzip
import io
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np

import calibrate as C
import members as M
from grib import grid_ij, http_get

GHCN = 'https://noaa-ghcn-pds.s3.amazonaws.com'
MORNING = {'0600', '0630', '0700', '0730', '0800'}    # observed near 12Z: the same day as the forecast's
LEADS = (24, 48)
DAY = 86400


def stations():
    """{id: (lat, lon)} of every station."""
    return {r[:11]: (float(r[12:20]), float(r[21:30])) for r in http_get(f'{GHCN}/ghcnd-stations.txt', timeout=300).decode('latin-1').splitlines()}


def land(path):
    """The quarter degrees within 20 km of a US station, lower 48, as bits."""
    at = np.array([p for k, p in stations().items() if k[:3] in ('US1', 'USC', 'USR', 'USW') and 24 < p[0] < 50 and -126 < p[1] < -66])
    lat, lon = np.mgrid[24:50:0.25, -126:-66:0.25]
    near = np.zeros(lat.shape, bool)
    for j, i in np.ndindex(lat.shape):
        k = np.flatnonzero(abs(at[:, 0] - lat[j, i]) < 0.2)
        near[j, i] = (np.hypot(at[k, 0] - lat[j, i], (at[k, 1] - lon[j, i]) * np.cos(np.radians(lat[j, i]))) * 111 < 20).any()
    np.savez_compressed(path, lat0=24.0, lon0=-126.0, step=0.25, nx=near.shape[1], us=np.packbits(near, axis=1))


def observations(first, last):
    """{date: (lat, lon, inches)} arrays of 24 h snowfall measured in the morning, unflagged, lower 48. The last
    weeks come without the hour they were taken at: then it is the one the station keeps."""
    where, usual, days = stations(), {}, {}
    for year in range(int(first[:4]), int(last[:4]) + 1):
        raw = gzip.decompress(http_get(f'{GHCN}/csv.gz/by_year/{year}.csv.gz', timeout=600))
        for r in csv.reader(io.TextIOWrapper(io.BytesIO(raw), 'latin-1')):
            if r[2] != 'SNOW' or r[5] or r[1] > last:
                continue
            usual[r[0]] = r[7] or usual.get(r[0])      # a year's file goes by date
            if r[1] < first or usual[r[0]] not in MORNING:
                continue
            lat, lon = where.get(r[0], (0, 0))
            if 24 < lat < 50 and lon > -125:
                days.setdefault(r[1], []).append((lat, lon, int(r[3]) / 25.4))
    return {d: np.array(v).T for d, v in days.items()}


def snowfall(start, member, hours):
    """A member's snow depth fallen since the run began, m, and its grid."""
    date, cycle = M.run_name(start)
    url = M.MEMBER_URL.format(date=date, cycle=cycle, m=member + 1, fh=hours, res=M.DOMS['conus']['res'], dom='conus')
    raws = M.fetch_messages(url, {'ASNOW': ('surface', M.total_step(hours))})
    return M.decode(raws['ASNOW']) if raws and 'ASNOW' in raws else None


def learn_day(state, date, lead, obs, pool):
    """Score the run `lead` hours before `date` 12Z over its last day. Returns the stations used."""
    lat, lon, truth = obs
    start = calendar.timegm(time.strptime(date + '12', '%Y%m%d%H')) - lead * 3600
    asks = [(m, h) for m in range(M.MEMBERS) for h in (lead, lead - 24) if h]
    got = dict(zip(asks, pool.map(lambda a: snowfall(start, *a), asks)))
    if any(v is None for v in got.values()):
        return 0
    grid = got[0, lead][1]
    i, j = (np.round(x).astype(int) for x in grid_ij(grid, lat, lon))
    ok = (i >= 0) & (j >= 0) & (i < grid['Nx']) & (j < grid['Ny'])
    at = lambda m, h: got[m, h][0][j[ok], i[ok]] if h else 0
    q = np.stack([np.maximum(0, at(m, lead) - at(m, lead - 24)) for m in range(M.MEMBERS)]) * 39.3701
    C.learn_wet(state, 'snow', lead, *C.looks(q.astype(np.float32)), truth[ok])
    return int(ok.sum())


def main(first, last, path):
    state = C.load(path)
    if state is None:
        sys.exit(f'{path}: no calibration to add to')
    state['wet'][C.KINDS.index('snow')] = 0
    days = observations(first, last)
    with ThreadPoolExecutor(10) as pool:
        for date in sorted(days):
            for lead in LEADS:
                print(date, f'{lead} h', learn_day(state, date, lead, days[date], pool), 'stations', flush=True)
    state['track'][:] = 0
    C.save(path, state)


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == 'land':
        sys.exit(land(sys.argv[2]))
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    main(*sys.argv[1:])
