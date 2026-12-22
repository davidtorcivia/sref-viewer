"""S3 over HTTP, GRIB2 messages by .idx byte range, and the model grids' geometry:
what the extractor's services share."""

import math
import urllib.error
import urllib.request

import eccodes as ec
import numpy as np

FETCH_TIMEOUT = 60
USER_AGENT = 'WX-Plumes/3.0 (Personal Weather Tool)'


def http_get(url, headers=None, timeout=FETCH_TIMEOUT):
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def http_exists(url, timeout=15):
    """True/False from the server; None when it could not say (timeout, 5xx, network)."""
    req = urllib.request.Request(url, method='HEAD', headers={'User-Agent': USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            return True
    except urllib.error.HTTPError as err:
        return False if err.code in (403, 404) else None
    except (urllib.error.URLError, OSError):
        return None


def fetch_idx_fields(url, wanted, step):
    """GRIB messages for [(name, level)] by .idx byte range; None if the file
    is not published. The step matches the .idx step plus any descriptor after
    it ('prob >0.254', 'ens std dev'), so '6 hour fcst' is the plain value."""
    try:
        rows = [l.split(':') for l in http_get(url + '.idx').decode().splitlines()]
    except urllib.error.HTTPError as err:
        if err.code in (403, 404):
            return None
        raise
    out = []
    for name, level in wanted:
        i = next((i for i, r in enumerate(rows) if r[3] == name and r[4] == level
                  and ':'.join(r[5:7]).rstrip(':') == step), None)
        if i is None:
            raise RuntimeError(f'{name}:{level}:{step} not in {url}.idx')
        end = str(int(rows[i + 1][1]) - 1) if i + 1 < len(rows) else ''
        out.append(http_get(url, headers={'Range': f'bytes={rows[i][1]}-{end}'}, timeout=120))
    return out


_GRID_COMMON = ('Nx', 'Ny', 'LaDInDegrees', 'latitudeOfFirstGridPointInDegrees',
                'longitudeOfFirstGridPointInDegrees', 'DxInMetres', 'DyInMetres', 'radius')
GRID_KEYS = {'lambert': _GRID_COMMON + ('LoVInDegrees',), 'mercator': _GRID_COMMON}


def grid_params(g):
    """Projection keys of a tangent Lambert conformal grid (RRFS and NBM CONUS) or a
    Mercator grid (their Hawaii grids) on a sphere."""
    kind = ec.codes_get(g, 'gridType')
    if kind not in GRID_KEYS or ec.codes_get(g, 'iScansNegatively') or not ec.codes_get(g, 'jScansPositively') \
            or kind == 'lambert' and ec.codes_get(g, 'Latin1InDegrees') != ec.codes_get(g, 'Latin2InDegrees'):
        raise RuntimeError('Unsupported grid for map rendering')
    return {'gridType': kind, **{k: ec.codes_get(g, k) for k in GRID_KEYS[kind]}}


def grid_ij(p, lat, lon):
    """Fractional grid column/row of each lat/lon. Grids cached before Mercator
    support carry no gridType: they are all Lambert."""
    if p.get('gridType', 'lambert') == 'mercator':
        k = p['radius'] * math.cos(math.radians(p['LaDInDegrees']))
        y = lambda lat: k * np.log(np.tan(np.pi / 4 + np.radians(lat) / 2))
        # the first point's longitude is 0-360 (198.5 for Hawaii), the caller's -180-180
        dlon = (np.asarray(lon) - p['longitudeOfFirstGridPointInDegrees'] + 180) % 360 - 180
        return (k * np.radians(dlon) / p['DxInMetres'],
                (y(lat) - y(p['latitudeOfFirstGridPointInDegrees'])) / p['DyInMetres'])
    phi0, lam0, r = math.radians(p['LaDInDegrees']), math.radians(p['LoVInDegrees']), p['radius']
    n = math.sin(phi0)
    F = math.cos(phi0) * math.tan(math.pi / 4 + phi0 / 2) ** n / n

    def project(lat, lon):
        rho = r * F / np.tan(np.pi / 4 + np.radians(lat) / 2) ** n
        theta = n * (((np.radians(lon) - lam0 + np.pi) % (2 * np.pi)) - np.pi)
        return rho * np.sin(theta), -rho * np.cos(theta)

    x, y = project(lat, lon)
    x1, y1 = project(p['latitudeOfFirstGridPointInDegrees'], p['longitudeOfFirstGridPointInDegrees'])
    return (x - x1) / p['DxInMetres'], (y - y1) / p['DyInMetres']


def earth_winds(p, u, v, lon):
    """Grid-relative Lambert winds (uvRelativeToGrid=1 in RRFS) turned earth-relative.
    A Mercator grid's axes already point east and north."""
    if p.get('gridType', 'lambert') == 'mercator':
        return u, v
    t = math.sin(math.radians(p['LaDInDegrees'])) * np.radians((lon - p['LoVInDegrees'] + 180) % 360 - 180)
    return u * np.cos(t) + v * np.sin(t), -u * np.sin(t) + v * np.cos(t)


def sample(arrays, p, lat, lon):
    """Bilinear samples of each (ny, nx) array at lat/lon, and the on-grid mask."""
    fi, fj = grid_ij(p, lat, lon)
    ny, nx = arrays[0].shape
    inside = (fi >= 0) & (fi <= nx - 1) & (fj >= 0) & (fj <= ny - 1)
    i0 = np.clip(np.floor(fi).astype(np.int64), 0, nx - 2)
    j0 = np.clip(np.floor(fj).astype(np.int64), 0, ny - 2)
    wi, wj = np.clip(fi - i0, 0, 1), np.clip(fj - j0, 0, 1)
    return [(a[j0, i0] * (1 - wi) + a[j0, i0 + 1] * wi) * (1 - wj)
            + (a[j0 + 1, i0] * (1 - wi) + a[j0 + 1, i0 + 1] * wi) * wj for a in arrays], inside


def grid_values(g, p):
    """(ny, nx) values, each row west to east. NBM scans every other row
    east to west (alternativeRowScanning), and ecCodes returns them as stored."""
    a = ec.codes_get_values(g).reshape(p['Ny'], p['Nx'])
    if ec.codes_get(g, 'alternativeRowScanning'):
        a[1::2] = a[1::2, ::-1]
    return a
