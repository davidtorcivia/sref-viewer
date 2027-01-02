#!/usr/bin/env python3
"""
Weather data service: ensemble plumes, forecasts, map fields and radar from NOAA's public buckets.

The ensemble (every REFS member at any address, its ranges and odds) is members.py; what turns
members into ranges that hold as often as they say is calibrate.py.

    GET /plume?lat=&lon=&date=20260903&cycle=00   -> members, best line and ranges at a point
        202 {"building": true} while that run is being fetched
    GET /odds?lat=&lon=              -> chances of rain and snow amounts from now on
    GET /track                       -> how often the 80% ranges held
    GET /status?date=20260903&cycle=00   -> what a build in progress is doing
    GET /stations                    -> airport list ({id: {lat, lon}})
    GET /forecast?lat=&lon=&tz=      -> observed now, hourly with ranges, daily, odds
    GET /health
    GET /mrms                        -> {"frames": [scan epochs]}, MRMS radar in RAM
    GET /mrms/<epoch>/<z>/<x>/<y>.png
    GET /mrms/<epoch>/crop.png?w=&s=&e=&n=[&step=]   -> raw scan crop (gray), X-Crop: bounds,step
    GET /mrms/<epoch>/flow.png?w=&s=&e=&n=[&step=][&mean=1]   -> motion (RGB), same bounds
    GET /mrms/palette.png
    GET /cloud                       -> {"frames": [{"time"}], ...}, the satellites' cloud (sky.py)
    GET /cloud/<epoch>/crop.png|flow.png?w=&s=&e=&n=[&step=]   -> its tops (RGB) and motion, X-Crop as above
    GET /strikes                     -> lightning strikes, 5 minutes a frame

Environment:
  CACHE_DIR             everything that can be fetched again
  CALIBRATION_FILE      what the ranges have learned (keep it)
"""

import bz2
import calendar
import functools
import gzip
import json
import math
import os
import re
import shutil
import signal
import struct
import sys
import threading
import time
import urllib.request
import urllib.error
import warnings
import zlib
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import cv2
import eccodes as ec
import numpy as np

import members
import rain
import sky
import storms
from grib import (earth_winds, fetch_idx_fields, grid_ij, grid_params, grid_values, http_exists,
                  http_get, sample)

cv2.setNumThreads(1)                        # radar motion runs beside request threads; one core is ~0.3s a scan

PORT = int(os.environ.get('PORT', '3002'))
CACHE_DIR = os.environ.get('CACHE_DIR', '/data/refs-cache')
os.makedirs(CACHE_DIR, exist_ok=True)
# What earlier versions kept here: tarballs, GRIB files, per-station JSON. Nothing reads them now
for _old in os.listdir(CACHE_DIR):
    if _old in ('tar', 'grib'):
        shutil.rmtree(os.path.join(CACHE_DIR, _old), ignore_errors=True)
    elif re.fullmatch(r'\d{8}_\d\d_(\d{6}|ens)_v\d+(_partial)?\.json', _old):
        os.remove(os.path.join(CACHE_DIR, _old))

# One writer at a time per cache file; concurrent requests for the same
# cycle wait for the first instead of downloading twice
_locks_guard = threading.Lock()
_locks = {}


def file_lock(path):
    with _locks_guard:
        return _locks.setdefault(path, threading.Lock())


def write_json(path, obj):
    tmp = f'{path}.{threading.get_ident()}.tmp'
    with open(tmp, 'w') as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def read_json(path, max_age=None):
    try:
        if max_age is not None and time.time() - os.path.getmtime(path) > max_age:
            return None
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


# ============ Airports ============
# Names for places: the plume page's station codes and link previews. stations.json ships with the
# service (the RRFS station list of Dec 2026, those the grids reach); the copy in the data volume is
# for the backend, which shares it.
STATIONS_FILE = os.environ.get('STATIONS_FILE', '/data/refs-stations.json')
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'stations.json')) as _f:
    STATIONS = json.load(_f)


def publish_stations():
    if (read_json(STATIONS_FILE) or {}).get('stations') != STATIONS:
        write_json(STATIONS_FILE, {'count': len(STATIONS), 'stations': STATIONS})


# ============ Map fields (RRFS / RTMA 2D grids -> Web Mercator tiles) ============
# Deterministic RRFS forecasts (2dfld files) and RTMA rapid-update analyses
# (observations, every 15 minutes) fetched by .idx byte range and cached as
# the original GRIB messages (already compressed, ~1-6MB each), decoded on
# demand through a small in-memory LRU. A frame is (source, date, cycle, fh):
# RRFS cycles are 'HH', RTMA-RU analyses 'HHMM' with fh 0. Tiles are
# rendered per request: every pixel bilinearly samples the raw messages on
# the Lambert conformal grid (Hawaii's Mercator grid past its edge, see
# hi_frame), then the field's value() is applied and banded into an
# indexed PNG (palette alpha included). A coarse lat/lon grid of the same
# values feeds the page's map numbers and wind particles.
# The page draws its legends from the same FIELDS stops.

FIELD_URL = os.environ.get(
    'RRFS_FIELD_URL',
    'https://noaa-rrfs-ops-pds.s3.amazonaws.com/rrfs.{date}/{cycle}/rrfs.t{cycle}z.2dfld.3km.f{fh}.conus.grib2')
RTMA_URL = os.environ.get(
    'RTMA_RU_URL',
    'https://noaa-rtma-pds.s3.amazonaws.com/rtma2p5_ru.{date}/rtma2p5_ru.t{cycle}z.2dvaranl_ndfd.grb2')
# National Blend of Models, CONUS 2.5km (the RTMA grid): hourly to 36h, 3-hourly to 192h, 6-hourly to 264h
NBM_URL = os.environ.get(
    'NBM_URL',
    'https://noaa-nbm-grib2-pds.s3.amazonaws.com/blend.{date}/{cycle}/core/blend.t{cycle}z.core.f{fh}.co.grib2')
NBM_QMD_URL = os.environ.get('NBM_QMD_URL', NBM_URL.replace('core', 'qmd'))
# Hawaii: the same RRFS and NBM runs on their own 2.5 km Mercator grids, and the
# hourly RTMA (no rapid update there). The map paints them where the CONUS grids end (hi_frame).
FIELD_URL_HI = os.environ.get(
    'RRFS_FIELD_URL_HI',
    'https://noaa-rrfs-ops-pds.s3.amazonaws.com/rrfs.{date}/{cycle}/rrfs.t{cycle}z.2dfld.2p5km.f{fh}.hi.grib2')
NBM_URL_HI = os.environ.get(
    'NBM_URL_HI',
    'https://noaa-nbm-grib2-pds.s3.amazonaws.com/blend.{date}/{cycle}/core/blend.t{cycle}z.core.f{fh}.hi.grib2')
RTMA_URL_HI = os.environ.get(
    'RTMA_URL_HI', 'https://noaa-rtma-pds.s3.amazonaws.com/hirtma.{date}/hirtma.t{cycle}z.2dvaranl_ndfd.grb2')
HI_BBOX = (-161.6, 18.0, -153.8, 23.2)     # west, south, east, north: covers the RRFS Hawaii grid
# 2dfld exists for 3-hourly cycles only: 00/06/12/18Z reach 84h, 03/09/15/21Z 18h.
# RRFS mode -> forecast hour whose publication makes a cycle usable ('now' is RTMA)
FIELD_MODES = {'hourly': 36, 'extended': 84}
RTMA_FRAMES = 9                             # 15-minute analyses: the last two hours
RTMA_TTL_S = 120
# Download every RRFS field's hours for the live cycles in the background, so
# any overlay opens without waiting on S3 (~1GB per 6-hourly cycle); 0 = on demand
FIELD_PRELOAD = os.environ.get('FIELD_PRELOAD', '1') == '1'
FIELD_BBOX = (-134.0, 21.0, -61.0, 53.0)   # west, south, east, north: covers the CONUS grid
MAP_BBOX = (HI_BBOX[0], HI_BBOX[1], *FIELD_BBOX[2:])   # the map's bounds and numbers grid: CONUS and Hawaii
RTMA_HI_LAG_S = 1800                        # hourly Hawaii RTMA posts ~36 min after its hour, RTMA-RU ~17
FIELD_TILE = 512
FIELD_MAXZOOM = 9                           # ~0.25km/px at 40N; MapLibre overzooms past this
FIELD_GRID_STEP = 0.1                       # degrees, numbers/particles grid
FIELD_CROP_STEPS = (0.025, 0.05)            # degrees, the same grid close up over a part of the map
FIELD_CROP_MAX = 10                         # degrees a side
FIELD_CYCLE_TTL_S = 600
FIELD_DIR = os.path.join(CACHE_DIR, 'fields')
CLOUD_LEVEL = 'entire atmosphere (considered as a single layer)'
ACCUMULATED = ('APCP', 'ASNOW')             # run totals from the cycle start
SMOKE = 'aerosol=Particulate organic matter dry'   # RRFS lists dust and all aerosols under the same name
ZERO_WHERE_MISSING = ('SNOD',)              # masked over water, where 9999 m would bleed into the shore


def rrfs_step(msg, fh):
    """The .idx step text: run totals read '0-N hour acc fcst', except whole
    days, which read '0-1 day acc fcst' (instantaneous fields stay in hours)."""
    if msg in ACCUMULATED:
        return f'0-{fh // 24} day acc fcst' if fh % 24 == 0 else f'0-{fh} hour acc fcst'
    return ('anl' if fh == 0 else f'{fh} hour fcst') + (f':{SMOKE}' if msg == 'SMOKE' else '')


def nbm_step(msg, fh):
    """The NBM .idx step text, in hours throughout (no whole-day form): 12 h
    max/min temperature and PoP (probability of more than 0.254 mm, the
    descriptor that follows the step), 6 h amounts, the rest instantaneous."""
    if msg in ('TMAX', 'TMIN'):
        return f'{fh - 12}-{fh} hour {msg[1:].lower()} fcst'
    if msg in ('TMAXSD', 'TMINSD'):
        return f'{fh - 12}-{fh} hour {msg[1:4].lower()} fcst:ens std dev'
    if msg == 'POP12':
        return f'{fh - 12}-{fh} hour acc fcst:prob >0.254'
    if msg in ('POP06', 'ICE'):
        return f'{fh - 6}-{fh} hour acc fcst:prob >0.254'
    if msg == 'TSTM':
        return f'{fh - 6}-{fh} hour acc fcst:probability forecast'
    if msg in ('APCP', 'ASNOW', 'FICEAC'):
        return f'{fh - 6}-{fh} hour acc fcst'
    return f'{fh} hour fcst'


def quantile_step(msg, fh):
    """The .idx step of NBM's 24 h rain percentiles, P10 to P90: whole days are written in days."""
    if msg == 'APCP':
        return nbm_step(msg, fh)
    return (f'{fh // 24 - 1}-{fh // 24} day' if fh % 24 == 0 else f'{fh - 24}-{fh} hour') + f' acc fcst:{msg[1:]}% level'


# source -> URL template, GRIB level per message name, idx step for a message
# and hour, and the .idx name where a message is not named after it
SOURCES = {
    'rrfs': {'url': FIELD_URL,
             'levels': {'TMP': '2 m above ground', 'DPT': '2 m above ground', 'UGRD': '10 m above ground',
                        'VGRD': '10 m above ground', 'TCDC': CLOUD_LEVEL, 'REFC': CLOUD_LEVEL,
                        'CSNOW': 'surface', 'SBTA1613': 'top of atmosphere', 'GUST': 'surface',
                        'APCP': 'surface', 'ASNOW': 'surface', 'SNOD': 'surface', 'SMOKE': '8 m above ground'},
             'names': {'SMOKE': 'MASSDEN'},
             'step': rrfs_step},
    'rtma': {'url': RTMA_URL,
             'levels': {'TMP': '2 m above ground', 'DPT': '2 m above ground', 'UGRD': '10 m above ground',
                        'VGRD': '10 m above ground', 'GUST': '10 m above ground', 'TCDC': CLOUD_LEVEL},
             'step': lambda m, fh: 'anl'},
    'nbm': {'url': NBM_URL,
            'levels': {'TMAX': '2 m above ground', 'TMIN': '2 m above ground', 'POP12': 'surface',
                       'APCP': 'surface', 'ASNOW': 'surface', 'FICEAC': 'surface', 'TCDC': 'surface',
                       'WIND': '10 m above ground', 'GUST': '10 m above ground',
                       'TMAXSD': '2 m above ground', 'TMINSD': '2 m above ground', 'ICE': 'surface', 'TSTM': 'surface'},
            'names': {'POP12': 'APCP', 'TMAXSD': 'TMAX', 'TMINSD': 'TMIN', 'ICE': 'FICEAC'},
            'step': nbm_step},
    # NBM's rain percentiles, out 6 h after the rest of a run, with that run's own 6-hourly amounts
    'nbmq': {'url': NBM_URL, 'urls': dict.fromkeys(('P10', 'P50', 'P90'), NBM_QMD_URL),
             'levels': dict.fromkeys(('APCP', 'P10', 'P50', 'P90'), 'surface'),
             'names': dict.fromkeys(('P10', 'P50', 'P90'), 'APCP'), 'step': quantile_step},
    # The same NBM runs' hourly guidance for the first hours of the hourly forecast
    'nbmh': {'url': NBM_URL,
             'levels': {'TMP': '2 m above ground', 'DPT': '2 m above ground', 'TCDC': 'surface',
                        'WIND': '10 m above ground', 'GUST': '10 m above ground'},
             'step': lambda m, fh: f'{fh} hour fcst'},
}
# Hawaii sources: no underscore in the name, since purge_fields reads a cache dir's source as its leading letters
SOURCES.update({'rrfshi': {**SOURCES['rrfs'], 'url': FIELD_URL_HI},
                'nbmhi': {**SOURCES['nbm'], 'url': NBM_URL_HI, 'names': {**SOURCES['nbm']['names'], 'POP06': 'APCP'},
                          'levels': {**SOURCES['nbm']['levels'], 'TMP': '2 m above ground', 'POP06': 'surface'}},
                'nbmhhi': {**SOURCES['nbmh'], 'url': NBM_URL_HI}, 'rtmahi': {**SOURCES['rtma'], 'url': RTMA_URL_HI}})
K_TO_F = lambda k: (k - 273.15) * 9 / 5 + 32

# TWC radar colors per 5 dBZ from 0 dBZ; radar.css draws the legend bars from the same hexes
RAIN_HEX = [None, None, '01b714', '088915', '11651a', '064307', 'ffee07', 'f8bb08', 'f38b08', 'f07108',
            'ea5e09', 'df370a', 'd3100c', 'c00d09', 'b80c08', 'b80c08']
SNOW_HEX = [None, '9fffff', '8fffff', '7fefff', '6fdfff', '5fcfff', '4fafff', '3f9fff', '2f8fff', '1f7fff',
            '0f6fff', '005fff', '004fff', '003fff', '002fff', '001fff']


def radar_stops():
    """Stops at 5 dBZ band centers, snow as negative dBZ, so each band paints its exact legend color."""
    rgba = lambda h: (0, 0, 0, 0) if h is None else (int(h[:2], 16), int(h[2:4], 16), int(h[4:], 16), 255)
    stops = [(-(2.5 + 5 * k), rgba(h)) for k, h in reversed(list(enumerate(SNOW_HEX)))]
    stops += [(2.5 + 5 * k, rgba(h)) for k, h in enumerate(RAIN_HEX)]
    return [(-80, stops[0][1])] + stops + [(80, stops[-1][1])]


# name -> GRIB messages, value(*sampled arrays), palette stops (value, RGBA)
# interpolated into `band`-wide steps; legend unit/label/ticks; `grid` feeds
# map numbers. `layers` composites the first field over the second.
FIELDS = {
    'tmp': {'grib': ['TMP'], 'value': K_TO_F, 'band': 2, 'grid': {'scale': 1, 'suffix': '°'},
            'unit': '°F', 'label': '2 m temperature', 'ticks': [0, 32, 50, 70, 90],
            'stops': [(-40, (255, 255, 255, 255)), (-20, (227, 198, 247, 255)), (0, (123, 91, 214, 255)),
                      (10, (62, 70, 201, 255)), (20, (47, 127, 224, 255)), (32, (94, 198, 242, 255)),
                      (40, (111, 211, 168, 255)), (50, (127, 211, 90, 255)), (60, (216, 224, 74, 255)),
                      (70, (245, 197, 66, 255)), (80, (242, 139, 48, 255)), (90, (226, 74, 42, 255)),
                      (100, (179, 31, 54, 255)), (120, (122, 16, 48, 255))]},
    'dpt': {'grib': ['DPT'], 'value': K_TO_F, 'band': 2, 'grid': {'scale': 1, 'suffix': '°'},
            'unit': '°F', 'label': '2 m dew point', 'ticks': [10, 30, 50, 60, 70],
            'stops': [(-10, (120, 85, 55, 255)), (20, (160, 125, 85, 255)), (35, (195, 170, 120, 255)),
                      (45, (170, 200, 120, 255)), (55, (90, 190, 90, 255)), (60, (40, 160, 80, 255)),
                      (65, (30, 150, 150, 255)), (70, (40, 110, 200, 255)), (75, (100, 60, 190, 255)),
                      (80, (170, 50, 170, 255))]},
    'wind': {'grib': ['UGRD', 'VGRD'], 'value': lambda u, v: np.hypot(u, v) * 2.23694, 'band': 2,
             'grid': {'scale': 1, 'suffix': '', 'peak': True, 'uv': True},
             'unit': 'mph', 'label': '10 m wind speed', 'ticks': [10, 20, 30, 40, 50],
             'stops': [(0, (70, 110, 170, 0)), (5, (70, 110, 170, 70)), (10, (40, 150, 160, 150)),
                       (20, (80, 190, 90, 220)), (30, (230, 210, 50, 235)), (40, (240, 140, 40, 245)),
                       (50, (220, 50, 50, 255)), (70, (170, 30, 160, 255))]},
    'cloud': {'grib': ['TCDC'], 'value': lambda c: c, 'band': 5,
              'unit': '%', 'label': 'Total cloud cover', 'ticks': [25, 50, 75, 100],
              'stops': [(0, (255, 255, 255, 0)), (10, (255, 255, 255, 0)), (20, (236, 240, 247, 60)),
                        (50, (242, 245, 250, 150)), (100, (255, 255, 255, 235))]},
    # Simulated composite reflectivity, snow (categorical, interpolated then thresholded) as negative dBZ
    'refc': {'grib': ['REFC', 'CSNOW'], 'band': 5, 'stops': radar_stops(),
             'value': lambda r, s: np.where(s >= 0.5, -1, 1) * np.clip(r, 0, 79.9)},
    # Simulated GOES band 13 (clean IR) brightness temperature, K: cold tops white, warm ground clear
    'sat': {'grib': ['SBTA1613'], 'value': lambda t: t, 'band': 2,
            'stops': [(180, (255, 255, 255, 250)), (210, (245, 247, 250, 240)), (240, (215, 220, 228, 210)),
                      (260, (180, 186, 196, 160)), (275, (140, 146, 156, 90)), (285, (120, 125, 135, 0)),
                      (330, (120, 125, 135, 0))]},
    'both': {'layers': ['refc', 'sat']},
    'gust': {'grib': ['GUST'], 'value': lambda g: g * 2.23694, 'band': 2,
             'grid': {'scale': 1, 'suffix': '', 'peak': True, 'uv': True},
             'unit': 'mph', 'label': 'Wind gusts', 'ticks': [10, 20, 30, 40, 50],
             'stops': [(0, (70, 110, 170, 0)), (10, (70, 110, 170, 70)), (20, (40, 150, 160, 150)),
                       (30, (80, 190, 90, 220)), (40, (230, 210, 50, 235)), (50, (240, 140, 40, 245)),
                       (60, (220, 50, 50, 255)), (80, (170, 30, 160, 255))]},
    # Run totals since the cycle started, banded on sqrt(inches) so light amounts get resolution
    'qpf': {'grib': ['APCP'], 'value': lambda a: a / 25.4, 'band': 0.02, 'sqrt': True, 'acc': True,
            'grid': {'scale': 10, 'suffix': '"', 'peak': True},
            'unit': 'in', 'label': 'Total precipitation since run start', 'ticks': [0.1, 1, 2, 4, 8],
            'stops': [(0, (0, 0, 0, 0)), (0.0099, (164, 220, 160, 0)), (0.01, (164, 220, 160, 170)),
                      (0.1, (100, 200, 110, 200)), (0.25, (40, 160, 80, 215)), (0.5, (20, 120, 70, 225)),
                      (1, (245, 225, 60, 235)), (1.5, (245, 165, 40, 240)), (2, (230, 90, 40, 245)),
                      (3, (195, 35, 60, 250)), (4, (150, 40, 160, 250)), (6, (110, 70, 205, 255)),
                      (10, (225, 200, 255, 255))]},
    'snowtot': {'grib': ['ASNOW'], 'value': lambda m: m * 39.37, 'band': 0.05, 'sqrt': True, 'acc': True,
                'grid': {'scale': 1, 'suffix': '"', 'peak': True},
                'unit': 'in', 'label': 'Total snowfall since run start', 'ticks': [1, 3, 6, 12, 24],
                'stops': [(0, (0, 0, 0, 0)), (0.099, (200, 225, 255, 0)), (0.1, (200, 225, 255, 190)),
                          (1, (130, 180, 240, 215)), (3, (70, 120, 220, 235)), (6, (90, 60, 200, 245)),
                          (12, (170, 60, 190, 250)), (24, (230, 120, 200, 255)), (48, (255, 220, 245, 255))]},
    # Snow lying on the ground, not the run's snowfall
    'snowdep': {'grib': ['SNOD'], 'value': lambda m: m * 39.37, 'band': 0.05, 'sqrt': True,
                'grid': {'scale': 2, 'suffix': '"', 'peak': True},
                'unit': 'in', 'label': 'Snow on the ground', 'ticks': [1, 3, 6, 12, 24],
                'stops': [(0, (0, 0, 0, 0)), (0.49, (225, 236, 250, 0)), (0.5, (225, 236, 250, 150)),
                          (3, (180, 208, 244, 205)), (6, (130, 172, 232, 230)), (12, (84, 126, 208, 245)),
                          (24, (70, 80, 170, 250)), (60, (52, 44, 110, 255))]},
    # Fine smoke near the ground; the ticks are about the EPA's PM2.5 breakpoints
    'smoke': {'grib': ['SMOKE'], 'value': lambda d: d * 1e9, 'band': 0.25, 'sqrt': True,
              'grid': {'scale': 0.5, 'suffix': '', 'peak': True},
              'unit': 'µg/m³', 'label': 'Smoke near the ground', 'ticks': [10, 35, 55, 125, 225],
              'stops': [(0, (0, 0, 0, 0)), (3.9, (190, 180, 165, 0)), (4, (190, 180, 165, 60)),
                        (10, (186, 170, 146, 110)), (35, (176, 142, 100, 170)), (55, (160, 112, 70, 205)),
                        (125, (128, 72, 48, 235)), (225, (88, 42, 40, 250)), (500, (48, 22, 30, 255))]},
}

_newest = {}        # probe key -> (checked at, (date, cycle))
_newest_lock = threading.Lock()
_warm_pool = ThreadPoolExecutor(max_workers=4)
_warming = set()    # (src, date, cycle, fh, msg) already queued


def band_axis(spec, v):
    """Where a value sits on the field's banding axis: sqrt for totals, else the value."""
    return np.sqrt(np.maximum(v, 0)) if spec.get('sqrt') else v


def field_palette(spec):
    """RGBA per band from the first stop up."""
    vs = band_axis(spec, np.array([v for v, _ in spec['stops']], float))
    bands = np.arange(vs[0], vs[-1], spec['band']) + spec['band'] / 2
    return np.stack([np.interp(bands, vs, [c[k] for _, c in spec['stops']]) for k in range(4)], 1).astype(np.uint8)


def paint(spec, arrays, p, lat, lon):
    """(palette indices, palette) of a field at lat/lon; index 255 off the grid."""
    vals, inside = sample(arrays, p, lat, lon)
    palette = field_palette(spec)
    lo = band_axis(spec, spec['stops'][0][0])
    band = np.clip((band_axis(spec, spec['value'](*vals)) - lo) // spec['band'], 0, len(palette) - 1)
    return np.where(inside, band, 255).astype(np.uint8), palette


def composite(top, base):
    """Top field's opaque pixels over the base field, palettes concatenated."""
    (tpx, tpal), (bpx, bpal) = top, base
    opaque = np.zeros(256, bool)
    opaque[:len(tpal)] = tpal[:, 3] > 0
    return np.where(opaque[tpx], tpx, np.where(bpx == 255, 255, bpx + len(tpal))).astype(np.uint8), np.vstack([tpal, bpal])


def png_chunk(kind, data):
    return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))


def indexed_png(pixels, palette):
    """8-bit palette PNG from RGBA palette rows; index 255 is transparent."""
    h, w = pixels.shape
    raw = np.hstack([np.zeros((h, 1), np.uint8), pixels]).tobytes()   # filter byte 0 per row
    plte = np.zeros((256, 4), np.uint8)
    plte[:len(palette)] = palette
    return (b'\x89PNG\r\n\x1a\n' + png_chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 3, 0, 0, 0))
            + png_chunk(b'PLTE', plte[:, :3].tobytes()) + png_chunk(b'tRNS', plte[:, 3].tobytes())
            + png_chunk(b'IDAT', zlib.compress(raw, 9)) + png_chunk(b'IEND', b''))


def raw_png(pixels, level=2):
    """Gray (h, w), RGB (h, w, 3) or RGBA (h, w, 4) uint8 PNG with no color
    chunks, so a page can upload the bytes as texture data unchanged."""
    h, w = pixels.shape[:2]
    kind = {1: 0, 3: 2, 4: 6}[pixels.shape[2] if pixels.ndim == 3 else 1]
    raw = np.hstack([np.zeros((h, 1), np.uint8), pixels.reshape(h, -1)]).tobytes()
    return (b'\x89PNG\r\n\x1a\n' + png_chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, kind, 0, 0, 0))
            + png_chunk(b'IDAT', zlib.compress(raw, level)) + png_chunk(b'IEND', b''))


def newest_published(key, candidates, ttl):
    """First (date, cycle) of candidates [(date, cycle, url)] whose URL exists,
    cached for ttl. One thread refreshes while the others keep the cached
    answer; a probe S3 could not answer keeps it too, since falling back a
    cycle would purge the newer one."""
    at, value = _newest.get(key, (0, (None, None)))
    if time.time() - at < ttl or not _newest_lock.acquire(blocking=value[0] is None):
        return value
    try:
        # Another thread may have refreshed while this one waited for the lock
        at, value = _newest.get(key, (0, (None, None)))
        if time.time() - at < ttl:
            return value
        found = (None, None)
        for date, cycle, url in candidates:
            ok = http_exists(url)
            if ok is None:
                _newest[key] = (time.time() - ttl + 60, value)   # retry in a minute
                return value
            if ok:
                found = (date, cycle)
                break
        _newest[key] = (time.time(), found)
        return found
    finally:
        _newest_lock.release()


def field_cycle(mode, src='rrfs'):
    """Newest RRFS cycle (of src's domain) with the mode's marker hour published."""
    now = time.time()
    cands = []
    for back in range(1, 13):
        t = time.gmtime(now - back * 3600)
        if t.tm_hour % 3 == 0:
            date, cycle = time.strftime('%Y%m%d', t), f'{t.tm_hour:02d}'
            cands.append((date, cycle, SOURCES[src]['url'].format(date=date, cycle=cycle, fh=f'{FIELD_MODES[mode]:03d}') + '.idx'))
    return newest_published(mode if src == 'rrfs' else src + mode, cands, FIELD_CYCLE_TTL_S)


def rtma_frames():
    """(date, 'HHMM') of the last RTMA_FRAMES rapid-update analyses, oldest first."""
    now = int(time.time()) // 900 * 900
    cands = []
    for back in range(0, 5):   # published ~17 minutes after valid time
        t = time.gmtime(now - back * 900)
        date, cycle = time.strftime('%Y%m%d', t), time.strftime('%H%M', t)
        cands.append((date, cycle, RTMA_URL.format(date=date, cycle=cycle) + '.idx'))
    date, cycle = newest_published('rtma', cands, RTMA_TTL_S)
    if not date:
        return []
    t0 = calendar.timegm(time.strptime(date + cycle, '%Y%m%d%H%M'))
    return [(time.strftime('%Y%m%d', time.gmtime(t)), time.strftime('%H%M', time.gmtime(t)))
            for t in range(t0 - (RTMA_FRAMES - 1) * 900, t0 + 1, 900)]


def rtma_hi_frame():
    """(date, 'HH') of the newest hourly Hawaii RTMA analysis, (None, None) if none is up."""
    now = int(time.time()) // 3600 * 3600
    cands = []
    for back in range(0, 4):   # published within ~1.5 hours of valid time
        t = time.gmtime(now - back * 3600)
        date, cycle = time.strftime('%Y%m%d', t), time.strftime('%H', t)
        cands.append((date, cycle, RTMA_URL_HI.format(date=date, cycle=cycle) + '.idx'))
    return newest_published('rtmahi', cands, RTMA_TTL_S)


def hi_frame(frame):
    """The Hawaii frame painted where a CONUS frame is off its grid: the same RRFS
    run on the Hawaii grid, or for an RTMA-RU analysis the hourly Hawaii analysis
    usually out when that one came out. Fixed per frame (tiles are cached for a day),
    so one that is not out yet makes a Partial answer, not an older hour. None for others."""
    src, date, cycle, fh = frame
    if src == 'rrfs':
        return ('rrfshi', date, cycle, fh)
    if src != 'rtma':
        return None
    t = time.gmtime((frame_time(*frame) - RTMA_HI_LAG_S) // 3600 * 3600)
    return ('rtmahi', time.strftime('%Y%m%d', t), time.strftime('%H', t), 0)


def frame_time(src, date, cycle, fh):
    fmt = '%Y%m%d%H%M' if src == 'rtma' else '%Y%m%d%H'
    return calendar.timegm(time.strptime(date + cycle, fmt)) + fh * 3600


def field_msgs(name):
    return [m for n in FIELDS[name].get('layers', [name]) for m in FIELDS[n]['grib']]


def has_obs(name):
    return all(m in SOURCES['rtma']['levels'] for m in field_msgs(name))


def mode_frames(mode, name):
    """[(src, date, cycle, fh)] a mode shows for a field, oldest first."""
    if mode == 'now':
        return [('rtma', d, c, 0) for d, c in rtma_frames()] if has_obs(name) else []
    date, cycle = field_cycle(mode)
    if not date:
        return []
    last = FIELD_MODES[mode]
    return [('rrfs', date, cycle, fh) for fh in range(1 if FIELDS[name].get('acc') else 0, last + 1)]


def live_frames():
    """Every (src, date, cycle) some mode currently serves."""
    live = {('rrfs', d, c) for d, c in map(field_cycle, FIELD_MODES) if d}
    return live | {('rtma', d, c) for d, c in rtma_frames()}


def frame_dir(src, date, cycle):
    return os.path.join(FIELD_DIR, f'{src}{date}{cycle}')


def purge_fields():
    """Drop every cycle/analysis no mode serves, and anything but GRIB
    messages (older cache formats, abandoned writes) inside the live ones."""
    # One read of the cycle caches for both sets, so a refresh landing in
    # between cannot mark a new cycle known without keeping it
    cycles, rtma, rtmahi = [field_cycle(m) for m in FIELD_MODES], rtma_frames(), rtma_hi_frame()
    live = {('rrfs', d, c) for d, c in cycles if d} | {('rtma', d, c) for d, c in rtma}
    # The last run's forecast crops serve until the new run's are cut
    runs = {src: forecast_runs(src) for src in CROPS}
    live |= {(src, *run) for src, (cur, prev) in runs.items() for run in (cur, prev) if run and run[0]}
    if rtmahi[0]:
        live |= {('rtmahi', *rtmahi)} | {hi_frame(('rtma', d, c, 0))[:3] for d, c in rtma}
    live |= {('rrfshi', d, c) for d, c in cycles if d}   # the map's Hawaii runs (hi_frame)
    keep = {os.path.basename(frame_dir(*f)) for f in live}
    known = ({'rtma'} if rtma else set()) | ({'rrfs'} if all(d for d, _ in cycles) else set()) \
        | ({'rtmahi'} if rtmahi[0] else set()) | {src for src, (cur, _) in runs.items() if src != 'rrfs' and cur[0]}
    for old in os.listdir(FIELD_DIR) if os.path.isdir(FIELD_DIR) else []:
        src = re.match('[a-z]*', old).group()   # dirs are <src><date><cycle>; anything else is an older cache format
        if old not in keep and (src not in SOURCES or src in known):
            shutil.rmtree(os.path.join(FIELD_DIR, old), ignore_errors=True)
            continue
        # Kept dirs hold only GRIB messages and forecast crops, plus writes still in progress
        for f in os.scandir(os.path.join(FIELD_DIR, old)):
            try:
                if not f.name.endswith(('.grib2', '.npz', '.tmp')) or f.name.endswith('.tmp') and time.time() - f.stat().st_mtime > 600:
                    os.remove(f.path)
            except FileNotFoundError:
                pass   # renamed into place or removed by a concurrent purge
    # In place: warm_one may be discarding a failed key right now
    _warming.difference_update([k for k in list(_warming) if k[:3] not in live])


def msg_path(src, date, cycle, fh, msg):
    return os.path.join(frame_dir(src, date, cycle), f'{msg}_f{fh:03d}.grib2')


def fetch_msg(src, date, cycle, fh, msg):
    """Path of one cached GRIB message; None if that frame is not published."""
    path = msg_path(src, date, cycle, fh, msg)
    with file_lock(path):
        if not os.path.exists(path):
            s = SOURCES[src]
            raws = fetch_idx_fields(s.get('urls', {}).get(msg, s['url']).format(date=date, cycle=cycle, fh=f'{fh:03d}'),
                                    [(s.get('names', {}).get(msg, msg), s['levels'][msg])], s['step'](msg, fh))
            if raws is None:
                return None
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + '.tmp', 'wb') as fp:
                fp.write(ccsds(raws[0]) if src == 'rtma' else raws[0])
            os.replace(path + '.tmp', path)
    return path


def ccsds(msg):
    """RTMA ships simple-packed (~6MB a message); CCSDS repacking is lossless
    and about half the size. Kept only if it decodes to identical values."""
    g = ec.codes_new_from_message(msg)
    try:
        h = ec.codes_clone(g)
        try:
            ec.codes_set(h, 'packingType', 'grid_ccsds')
            out = ec.codes_get_message(h)
        finally:
            ec.codes_release(h)
        back = ec.codes_new_from_message(out)
        try:
            same = np.array_equal(ec.codes_get_values(back), ec.codes_get_values(g))
        finally:
            ec.codes_release(back)
        return out if same and len(out) < len(msg) else msg
    except ec.GribInternalError:
        return msg
    finally:
        ec.codes_release(g)


@functools.lru_cache(maxsize=24)   # 7.6MB (RRFS) to 15MB (RTMA, NBM) each
def decoded(path):
    with open(path, 'rb') as fp:
        g = ec.codes_new_from_message(fp.read())
    try:
        p = grid_params(g)
        if os.path.basename(path).startswith(ZERO_WHERE_MISSING):
            ec.codes_set(g, 'missingValue', 0)
        return grid_values(g, p).astype(np.float32), p
    finally:
        ec.codes_release(g)


class NotPublished(Exception):
    pass


class Partial(Exception):
    """An answer missing its Hawaii part (not out yet, or S3 failed): served, never cached."""
    def __init__(self, body):
        super().__init__('partial')
        self.body = body


def field_arrays(name, frame, cached_only=False):
    """Decoded messages of one field for a frame, fetching unless cached_only."""
    if cached_only:
        paths = [msg_path(*frame, m) for m in FIELDS[name]['grib']]
        if not all(map(os.path.exists, paths)):
            raise NotPublished
    else:
        paths = [fetch_msg(*frame, m) for m in FIELDS[name]['grib']]
    if None in paths:
        raise NotPublished
    got = [decoded(path) for path in paths]
    return [a for a, _ in got], got[0][1]


def with_hi(fn, frame, off, lat, lon):
    """fn(frame) with the Hawaii frame's fn() filled in where off() of it is true,
    if lat/lon reach Hawaii. A Hawaii frame that fails raises Partial with the CONUS one."""
    out = fn(frame)
    w, s, e, n = HI_BBOX
    hi = hi_frame(frame) if np.min(lon) <= e and np.max(lon) >= w and np.min(lat) <= n and np.max(lat) >= s else None
    if hi:
        try:
            return [np.where(off(a), b, a) for a, b in zip(out, fn(hi))]
        except NotPublished:
            pass
        except Exception as err:  # noqa: BLE001 - CONUS alone still serves, uncached
            print(f'[FIELD] {hi}: {err!r}', flush=True)
        raise Partial(out)
    return out


def tile_png(name, frame, z, x, y):
    t = (np.arange(FIELD_TILE) + 0.5) / FIELD_TILE
    lon = ((x + t) / 2 ** z * 360 - 180)[None, :]
    lat = np.degrees(np.arctan(np.sinh(np.pi * (1 - 2 * (y + t) / 2 ** z))))[:, None]
    parts, partial = [], False
    for n in FIELDS[name].get('layers', [name]):
        try:
            px = with_hi(lambda f: [paint(FIELDS[n], *field_arrays(n, f), lat, lon)[0]], frame, lambda a: a == 255, lat, lon)
        except Partial as p:
            px, partial = p.body, True
        parts.append((px[0], field_palette(FIELDS[n])))
    png = indexed_png(*(composite(*parts) if len(parts) > 1 else parts[0]))
    if partial:
        raise Partial(png)
    return png


def grid_axes():
    w, s, e, n = MAP_BBOX
    return np.arange(n, s - 1e-9, -FIELD_GRID_STEP), np.arange(w, e + 1e-9, FIELD_GRID_STEP)


@functools.lru_cache(maxsize=24)   # a Partial raises through, so it is not kept
def field_grid(name, frame):
    """int8 lat/lon grid (rows north to south), -128 off the grids: the field
    value times its grid scale, or for 'uv' fields earth-relative u then v in
    0.5 m/s. Gusts have no direction of their own: their vectors take the 10 m
    wind's direction at the gust's speed. Sent as pack_grid bytes."""
    return grid_over(name, frame, *grid_axes())


@functools.lru_cache(maxsize=128)   # ~5-20KB each
def field_crop(name, frame, box, step):
    """field_grid over a field_box() alone, step degrees apart."""
    return grid_over(name, frame, *field_box_axes(box, step))


def field_box(w, s, e, n):
    """(west, south, east, north) of a crop, out to whole degrees so that views near each other share
    one, and within the map; None if it is off the map or more than FIELD_CROP_MAX a side."""
    if not (w < e and s < n and e - w <= FIELD_CROP_MAX and n - s <= FIELD_CROP_MAX):
        return None
    mw, ms, me, mn = (round(v) for v in MAP_BBOX)
    box = max(math.floor(w), mw), max(math.floor(s), ms), min(math.ceil(e), me), min(math.ceil(n), mn)
    return box if box[0] < box[2] and box[1] < box[3] else None


def field_box_axes(box, step):
    w, s, e, n = box
    return n - step * np.arange(round((n - s) / step) + 1), w + step * np.arange(round((e - w) / step) + 1)


def grid_over(name, frame, lat, lon):
    pack = lambda q: pack_grid(np.concatenate([a.ravel() for a in q]))
    try:
        q = with_hi(lambda f: grid_layers(name, f, lat, lon), frame, lambda a: a == -128, lat, lon)
    except Partial as p:
        raise Partial(pack(p.body))
    return pack(q)


def grid_layers(name, frame, lat, lon):
    """field_grid's int8 layers from one frame's grid."""
    if FIELDS[name]['grid'].get('uv'):
        wind, p = field_arrays('wind', frame)
        (u, v), inside = sample(wind, p, lat[:, None], lon[None, :])
        u, v = earth_winds(p, u, v, lon[None, :])
        if name != 'wind':
            arrays, p = field_arrays(name, frame)
            (g,), _ = sample(arrays, p, lat[:, None], lon[None, :])
            k = FIELDS[name]['value'](g) / 2.23694 / np.maximum(np.hypot(u, v), 0.1)
            u, v = u * k, v * k
        out, scale = [u, v], 2
    else:
        arrays, p = field_arrays(name, frame)
        vals, inside = sample(arrays, p, lat[:, None], lon[None, :])
        out, scale = [FIELDS[name]['value'](*vals)], FIELDS[name]['grid']['scale']
    return [np.where(inside, np.clip(np.rint(a * scale), -127, 127), -128).astype(np.int8) for a in out]


def pack_grid(flat):
    """gzip of successive int8 differences (wrapping): smooth fields become
    runs of small numbers, ~10% smaller than gzip alone. radar.js loadGrid undoes it."""
    return gzip.compress(np.diff(flat, prepend=np.int8(0)).astype(np.int8).tobytes(), 9)


# Tap-to-inspect: these always (fetched if needed), the rest only when cached
POINT_BASE = ('tmp', 'dpt', 'wind')
POINT_FIELDS = ('tmp', 'dpt', 'wind', 'gust', 'cloud', 'refc', 'qpf', 'snowtot', 'snowdep', 'smoke')


def point_values(frame, lat, lon, overlay, always=POINT_BASE):
    """Every inspectable field's value at one point, for the popup. A map
    frame (CONUS) reads its Hawaii frame at points in Hawaii."""
    if place_domain(lat, lon) == 'hi' and not frame[0].endswith('hi'):
        frame = hi_frame(frame)
        if not frame:
            return {}
    out = {}
    for name in POINT_FIELDS:
        if not all(m in SOURCES[frame[0]]['levels'] for m in FIELDS[name]['grib']) \
                or FIELDS[name].get('acc') and frame[3] == 0:
            continue
        try:
            arrays, p = field_arrays(name, frame, cached_only=name not in always and name != overlay)
        except NotPublished:
            continue
        vals, inside = sample(arrays, p, np.array([lat]), np.array([lon]))
        if not inside[0]:
            return {}
        if name == 'wind':
            u, v = earth_winds(p, *vals, lon)
            out['wind'] = {'mph': round(float(np.hypot(u, v)[0]) * 2.23694, 1),
                           'from': round(float(np.degrees(np.arctan2(-u, -v))[0]) % 360)}
        elif name == 'refc':
            out['refc'] = {'dbz': round(float(vals[0][0]), 1), 'snow': bool(vals[1][0] >= 0.5)}
        else:
            out[name] = round(float(FIELDS[name]['value'](*vals)[0]), 2)
    return out


def warm_field(name, frames):
    """Queue every frame's messages in the background, nearest to now first,
    so tiles for the rest of the loop render without waiting on S3."""
    now = time.time()
    # Vector grids also need the 10 m wind (gust direction)
    msgs = field_msgs(name) + (field_msgs('wind') if FIELDS[name].get('grid', {}).get('uv') else [])
    frames = [*frames, *filter(None, map(hi_frame, frames))]   # Hawaii's messages are small
    for frame in sorted(frames, key=lambda f: abs(frame_time(*f) - now)):
        for m in dict.fromkeys(msgs):
            if frame + (m,) not in _warming:
                _warming.add(frame + (m,))
                _warm_pool.submit(warm_one, frame + (m,))


def warm_one(key):
    """Background fetch; a failure leaves the key out of _warming so the
    next preload pass or index request retries it."""
    try:
        ok = fetch_msg(*key) is not None
    except Exception as err:  # noqa: BLE001 - logged, retried later
        print(f'[WARM] {key}: {err}', flush=True)
        ok = False
    if not ok:
        _warming.discard(key)


def preload_fields():
    """Keep every RRFS field of the live cycles downloaded (FIELD_PRELOAD)."""
    while True:
        try:
            purge_fields()
            for name in FIELDS:
                if 'layers' not in FIELDS[name]:
                    warm_field(name, sorted({f for mode in FIELD_MODES for f in mode_frames(mode, name)}))
            hour_analysis(39.0, -98.0, time.time())     # its download, for every place
            # Only the tiles places asked for: an NBM run is ~400MB, fetched once any place needs it
            tiles = recent_tiles()
            for src in CROPS:
                (date, cycle), prev = forecast_runs(src)
                if not date:
                    continue
                ensure_crops(src, date, cycle, tiles)
                # Release the old run only once every place's new crop exists
                # (a request may still be cutting some of them)
                if prev and crops_ready(src, date, cycle, tiles):
                    with _forecast_run_lock:
                        if _forecast_run[src]['prev'] == prev:
                            _forecast_run[src]['prev'] = None
        except Exception as err:  # noqa: BLE001 - keep the loop alive
            print(f'[PRELOAD] {err}', flush=True)
        time.sleep(FIELD_CYCLE_TTL_S)


# ============ Point forecasts (overview page) ============
# A place's hourly RRFS series means one value from every message of every
# hour: ~850 full-grid decodes. So each run is cut once into small regional
# crops (1 degree tiles, all hours, all FORECAST_MSGS) stored next to the
# GRIB messages; a place then reads its series in milliseconds. Tiles that
# were asked for recently are re-cut after every preload pass, so saved
# places never wait; a new tile builds in the background (~7 s) while the
# page shows the observed conditions. The 10-day daily forecast comes the
# same way from NBM runs (6-hourly messages, see daily_rows).

FORECAST_MSGS = ('TMP', 'DPT', 'UGRD', 'VGRD', 'GUST', 'TCDC', 'APCP', 'ASNOW', 'CSNOW', 'REFC')
FORECAST_MODE = 'extended'                  # one run for all 85 hours
FORECAST_TILES_FILE = os.path.join(CACHE_DIR, 'forecast-tiles.json')   # tile -> last requested (epoch)
FORECAST_TILE_KEEP_S = 14 * 86400
FORECAST_TILES_MAX = 64                     # most recently requested tiles kept current
FORECAST_BATCH = 16                         # tiles cut per pass: bounds memory at ~100 MB
NOW_FIELDS = ('tmp', 'dpt', 'wind', 'gust', 'cloud')
_crop_pool = ThreadPoolExecutor(max_workers=4)   # decodes run ~2.4x faster on 4 threads
_crop_building = set()                           # (src, date, cycle, tile) being cut
_forecast_run_lock = threading.Lock()
_crop_lock = threading.Lock()
_tiles_lock = threading.Lock()


# NBM messages for the daily forecast, every 6 hours to the last. 12 h
# windows (TMAX, TMIN and their spreads, POP12) end at 00z and 12z only; amounts are 6 h.
# New messages go last: crops cut before them still read right.
DAILY_MSGS = ('TCDC', 'WIND', 'GUST', 'APCP', 'ASNOW', 'FICEAC', 'TMAX', 'TMIN', 'POP12', 'TMAXSD', 'TMINSD', 'ICE', 'TSTM')
DAILY_LAST = 264
# NBM hourly guidance (calibrated to observations) leads the hourly forecast; RRFS carries on past it
# and keeps precipitation, snow and radar throughout.
# ponytail: 00/06/12/18z runs only (~270 MB each); every hourly NBM run if fresher first hours matter
BLEND_MSGS = ('TMP', 'DPT', 'TCDC', 'WIND', 'GUST')   # direction stays RRFS's: interpolated degrees break at north
BLEND_LAST = 36
BLEND_TAPER = 6                             # hours over which RRFS takes over after the last NBM hour


def nbm_has(cycle, msg, fh):
    """Whether an NBM run publishes this message at this hour."""
    end = (int(cycle) + fh) % 24
    ends = {'TMAX': (0,), 'TMAXSD': (0,), 'TMIN': (12,), 'TMINSD': (12,), 'POP12': (0, 12)}.get(msg)
    if ends:
        return fh >= 12 and end in ends
    return fh <= {'ICE': 54, 'TSTM': 192}.get(msg, DAILY_LAST)


# Where the 24 h rain percentiles used here end, per cycle: at 06z, as the days do, while NBM has those, then at 12z
QUANTILE_ENDS = {'00': (78, 84, 108, 132, 156, 180), '12': (66, 90, 96, 120, 144, 168)}
QUANTILE_LAST = 180
# source -> messages, forecast hours, whether (cycle, msg, fh) exists; the first message at the first hour gives the grid
CROPS = {'rrfs': (FORECAST_MSGS, range(FIELD_MODES[FORECAST_MODE] + 1), lambda c, m, fh: fh > 0 or m not in ACCUMULATED),
         'nbm': (DAILY_MSGS, range(6, DAILY_LAST + 1, 6), nbm_has),
         'nbmh': (BLEND_MSGS, range(1, BLEND_LAST + 1), lambda c, m, fh: True),
         'nbmq': (('APCP', 'P10', 'P50', 'P90'), range(48, QUANTILE_LAST + 1, 6),
                  lambda c, m, fh: m == 'APCP' or fh in QUANTILE_ENDS[c])}


def nbm_hi_has(cycle, msg, fh):
    """Hawaii daily crop: 2 m temperature every 3 hours (6 past 192), the rest every 6."""
    if fh % 6:
        return msg == 'TMP' and fh <= 192
    return msg in ('TMP', 'POP06') or nbm_has(cycle, msg, fh)


# NBM's Hawaii grid carries no snow or ice accumulation. Its 12 h max/min and PoP
# windows end at 00z and 12z, 2pm and 2am there: lows and daytime PoP come from
# 3-hourly temperatures and 6 h PoPs instead (see daily_rows)
CROPS.update({'rrfshi': CROPS['rrfs'], 'nbmhhi': CROPS['nbmh'],
              'nbmhi': (('TCDC', 'WIND', 'GUST', 'APCP', 'TMAX', 'TMIN', 'TMP', 'POP06', 'TMAXSD', 'TMINSD'),
                        range(3, DAILY_LAST + 1, 3), nbm_hi_has)})
# domain -> (bounding box, crop source per role); a place takes the first domain whose box holds it
DOMAINS = {'conus': (FIELD_BBOX, {'rrfs': 'rrfs', 'nbm': 'nbm', 'nbmh': 'nbmh', 'nbmq': 'nbmq'}),
           'hi': (HI_BBOX, {'rrfs': 'rrfshi', 'nbm': 'nbmhi', 'nbmh': 'nbmhhi'})}
CROP_ROLE = {src: role for _, srcs in DOMAINS.values() for role, src in srcs.items()}
_forecast_run = {src: {'cur': None, 'prev': None} for src in CROPS}


def place_domain(lat, lon):
    """Name of the first domain whose box holds the point, None outside all of them."""
    return next((d for d, ((w, s, e, n), _) in DOMAINS.items() if s <= lat <= n and w <= lon <= e), None)


def daily_cycle(src='nbm'):
    """Newest NBM 00z/12z run (of src's domain) with its last hour published."""
    url, last = (NBM_QMD_URL, QUANTILE_LAST) if src == 'nbmq' else (SOURCES[src]['url'], DAILY_LAST)
    now = time.time()
    cands = []
    for back in range(0, 48):
        t = time.gmtime(now - back * 3600)
        if t.tm_hour % 12 == 0:
            date, cycle = time.strftime('%Y%m%d', t), f'{t.tm_hour:02d}'
            cands.append((date, cycle, url.format(date=date, cycle=cycle, fh=f'{last:03d}') + '.idx'))
    return newest_published(src, cands, FIELD_CYCLE_TTL_S)


def blend_cycle(src='nbmh'):
    """Newest NBM 00/06/12/18z run (of src's domain) with its last blended hour published."""
    now = time.time()
    cands = []
    for back in range(1, 25):
        t = time.gmtime(now - back * 3600)
        if t.tm_hour % 6 == 0:
            date, cycle = time.strftime('%Y%m%d', t), f'{t.tm_hour:02d}'
            cands.append((date, cycle, SOURCES[src]['url'].format(date=date, cycle=cycle, fh=f'{BLEND_LAST:03d}') + '.idx'))
    return newest_published(src, cands, FIELD_CYCLE_TTL_S)


def forecast_runs(src):
    """(current, previous or None) runs of a crop source. When the run
    changes, the previous one stays until preload has cut the new run's
    crops, so saved places keep a forecast through the switch."""
    role = CROP_ROLE[src]
    cur = field_cycle(FORECAST_MODE, src) if role == 'rrfs' else daily_cycle(src) if role in ('nbm', 'nbmq') else blend_cycle(src)
    with _forecast_run_lock:
        run = _forecast_run[src]
        if cur[0] and cur != run['cur']:
            run['prev'], run['cur'] = run['cur'], cur
        return (run['cur'] or (None, None)), run['prev']


def run_grid(src, date, cycle):
    """Grid parameters of a run, None if it is not published."""
    msgs, hours, _ = CROPS[src]
    path = fetch_msg(src, date, cycle, hours[0], msgs[0])
    return path and decoded(path)[1]


def crops_ready(src, date, cycle, tiles):
    """Whether every tile the grid reaches has its crop cut for this run."""
    p = run_grid(src, date, cycle)
    return bool(p) and all(os.path.exists(crop_path(src, date, cycle, t)) for t in tiles if crop_box(p, t))


def forecast_tile(lat, lon):
    return math.floor(lat), math.floor(lon)


def crop_box(p, tile):
    """Grid index window (j0, j1, i0, i1) covering a 1-degree tile plus a cell of margin."""
    t = np.linspace(0, 1, 9)
    lat = np.concatenate([tile[0] + t, tile[0] + t, np.full(9, tile[0]), np.full(9, tile[0] + 1)])
    lon = np.concatenate([np.full(9, tile[1]), np.full(9, tile[1] + 1), tile[1] + t, tile[1] + t])
    fi, fj = grid_ij(p, lat, lon)
    i0, i1 = max(0, int(np.floor(fi.min())) - 1), min(p['Nx'], int(np.ceil(fi.max())) + 2)
    j0, j1 = max(0, int(np.floor(fj.min())) - 1), min(p['Ny'], int(np.ceil(fj.max())) + 2)
    return (j0, j1, i0, i1) if i1 - i0 > 1 and j1 - j0 > 1 else None


def crop_path(src, date, cycle, tile):
    return os.path.join(frame_dir(src, date, cycle), f'fc_{tile[0]}_{tile[1]}.npz')


def build_crops(src, date, cycle, tiles):
    """Cut every tile's crop from one pass over the run's messages:
    (messages, hours, rows, columns), NaN where the source schedule has no message.
    Never publish a crop until every expected message was downloaded and decoded."""
    p = run_grid(src, date, cycle)
    if not p:
        raise RuntimeError(f'Forecast grid unavailable: {src}{date}{cycle}')
    boxes = {t: b for t in tiles if (b := crop_box(p, t))}
    if not boxes:   # tiles off the grid: nothing to cut
        return
    msgs, hours, has = CROPS[src]
    out = {t: np.full((len(msgs), len(hours), j1 - j0, i1 - i0), np.nan, np.float32)
           for t, (j0, j1, i0, i1) in boxes.items()}

    def cut(job):
        k, n = job
        msg, fh = msgs[k], hours[n]
        if not has(cycle, msg, fh):
            return
        path = fetch_msg(src, date, cycle, fh, msg)
        if path is None:
            return msg, fh
        with open(path, 'rb') as fp:   # plain decode: bulk work stays out of the tile LRU
            g = ec.codes_new_from_message(fp.read())
        try:
            arr = grid_values(g, p)
        finally:
            ec.codes_release(g)
        for t, (j0, j1, i0, i1) in boxes.items():
            out[t][k, n] = arr[j0:j1, i0:i1]

    missing = [result for result in _crop_pool.map(
        cut, [(k, n) for n in range(len(hours)) for k in range(len(msgs))]) if result is not None]
    if missing:
        # A 403/404 while an upstream run publishes is retryable, not proof that an
        # expected field is intentionally absent. ensure_crops catches this, leaves
        # the old complete run serving, and permits a later request/preload to retry.
        fields = ', '.join(f'{msg}@{fh:03d}' for msg, fh in missing)
        raise RuntimeError(f'Incomplete forecast crop {src}{date}{cycle}: {fields}')
    for t, (j0, j1, i0, i1) in boxes.items():
        path = crop_path(src, date, cycle, t)
        with open(path + '.tmp', 'wb') as fp:
            np.savez_compressed(fp, data=out[t], i0=i0, j0=j0, grid=json.dumps(p))
        os.replace(path + '.tmp', path)


def ensure_crops(src, date, cycle, tiles):
    """Cut the tiles that have no crop yet for this run, unless already under
    way. True when nothing failed."""
    with _crop_lock:
        todo = [t for t in tiles if (src, date, cycle, t) not in _crop_building
                and not os.path.exists(crop_path(src, date, cycle, t))]
        _crop_building.update((src, date, cycle, t) for t in todo)
    if not todo:
        return True
    try:
        for k in range(0, len(todo), FORECAST_BATCH):
            build_crops(src, date, cycle, todo[k:k + FORECAST_BATCH])
        return True
    except Exception as err:  # noqa: BLE001 - a later request or preload pass retries
        print(f'[FORECAST] crops {src}{date}{cycle} {todo}: {err}', flush=True)
        return False
    finally:
        with _crop_lock:
            _crop_building.difference_update((src, date, cycle, t) for t in todo)


@functools.lru_cache(maxsize=16)
def load_crop(path):
    with np.load(path) as z:
        return z['data'], int(z['i0']), int(z['j0']), json.loads(str(z['grid']))


def crop_series(crop, lat, lon):
    """Bilinear value of every message at every hour at one point: (msgs, hours)."""
    data, i0, j0, p = crop
    fi, fj = grid_ij(p, lat, lon)
    fi, fj = fi - i0, fj - j0
    ny, nx = data.shape[2:]
    if not (0 <= fi <= nx - 1 and 0 <= fj <= ny - 1):
        return None
    i, j = min(int(fi), nx - 2), min(int(fj), ny - 2)
    wi, wj = fi - i, fj - j
    d = data[:, :, j:j + 2, i:i + 2]
    return (d[..., 0, 0] * (1 - wi) + d[..., 0, 1] * wi) * (1 - wj) + (d[..., 1, 0] * (1 - wi) + d[..., 1, 1] * wi) * wj


def hourly_series(date, cycle, lat, lon, src='rrfs'):
    """Columnar hourly forecast for the overview, or None outside the grid."""
    crop = load_crop(crop_path(src, date, cycle, forecast_tile(lat, lon)))
    s = crop_series(crop, lat, lon)
    if s is None:
        return None
    v = dict(zip(FORECAST_MSGS, s))
    p = crop[3]
    u, w = earth_winds(p, v['UGRD'], v['VGRD'], lon)
    # Run totals -> per-hour amounts (hour 0 has no total)
    per_hour = lambda acc: np.diff(np.nan_to_num(acc, nan=0.0), prepend=0.0).clip(0)
    r = lambda a, n=1: [None if np.isnan(x) else round(float(x), n) for x in a]
    qpf, snow = per_hour(v['APCP'] / 25.4), per_hour(v['ASNOW'] * 39.37)
    # snowing on the hour, or the hour's amount was mostly snow
    flag = (np.nan_to_num(v['CSNOW']) >= 0.5) | (qpf > 0) & (snow / 10 >= qpf / 2)
    return {
        'run': f'{date}{cycle}', 'start': frame_time('rrfs', date, cycle, 0), 'step': 3600,
        'tmp': r(K_TO_F(v['TMP'])), 'dpt': r(K_TO_F(v['DPT'])),
        'wind': r(np.hypot(u, w) * 2.23694), 'dir': r(np.degrees(np.arctan2(-u, -w)) % 360, 0),
        'gust': r(v['GUST'] * 2.23694), 'cloud': r(v['TCDC'], 0),
        'qpf': r(qpf, 2), 'snow': r(snow, 2), 'snowflag': [bool(x) for x in flag], 'dbz': r(v['REFC'], 0),
    }


DAILY_TZ = ZoneInfo('America/New_York')   # when the caller gives no usable zone
TZ_NAME = re.compile(r'[A-Za-z_]+/[A-Za-z_/+-]+')


def place_zone(name):
    """ZoneInfo for an IANA name like America/Denver, New York for anything else."""
    if name and len(name) <= 48 and TZ_NAME.fullmatch(name):
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return DAILY_TZ
DAILY_SPAN = {'TMAX': 12, 'TMAXSD': 12, 'TMIN': 12, 'TMINSD': 12, 'POP12': 12, 'APCP': 6, 'ASNOW': 6, 'FICEAC': 6}   # hours before fh a value covers


def daily_rows(start, hours, v, tz=DAILY_TZ):
    """Daily summary per local calendar date in zone tz (a US zone) from NBM
    point series v {msg: value per forecast hour, NaN where absent}, start =
    run time (epoch). A value goes to the local date at the middle of the
    window it covers (instantaneous ones at their valid time), except the
    overnight TMIN and night PoP, which go to the date their window ends on:
    the morning the low happens (a midpoint of 06z is still the evening
    before west of Eastern time). So a date gets:
      hi        TMAX 12z-00z (8am-8pm EDT, 5am-5pm PDT), deg F
      hi_range, lo_range   where 8 in 10 land: 1.28 of NBM's own standard deviation either side,
                1.3 times that for lows (as it is, 69-73% of lows held)
      lo        TMIN 00z-12z, ending that morning (8am EDT, 5am PDT), deg F
      pop_day   12 h PoP (>0.254 mm) 12z-00z, %
      pop_night 12 h PoP 00z-12z, the same night as lo, %
      qpf/snow  6 h amounts summed 06z-06z (2am-2am EDT, 11pm-11pm PDT), in
      wind/gust max of the 6-hourly 10 m speeds, mph; cloud their mean cover, %
      ptype     on days with 0.01 in or more: 'rain', 'snow' or 'ice' (freezing
                rain), whichever has the largest liquid share, snow at 10:1
    Where 2 m temperature (TMP) and 6 h PoP (POP06) samples are given (Hawaii,
    whose 12 h windows end at 2pm and 2am), lo also takes the samples before
    local noon and hi those from 10am to 3pm, and the PoPs are 6 h windows
    whose middle is 6am-6pm local (day) or not (night, filed under the next morning).
    Days run from the first with a hi or lo to the last with a hi."""
    days = {}
    for msg, vals in v.items():
        for fh, x in zip(hours, vals):
            if np.isnan(x) or msg in ('ICE', 'TSTM'):
                continue
            if msg in ('TMP', 'POP06'):
                at = datetime.fromtimestamp(start + (fh - (3 if msg == 'POP06' else 0)) * 3600, tz)
                if msg == 'TMP':
                    # not past 3pm: a 00z run's lone 5pm sample would make a partial first day
                    keys = ['TMIN'] * (at.hour < 12) + ['TMAX'] * (10 <= at.hour <= 15)
                else:
                    keys = ['pop_day' if 6 <= at.hour < 18 else 'pop_night']
                    at += timedelta(hours=0 if keys[0] == 'pop_day' else 6)
                for key in keys:
                    days.setdefault(at.strftime('%Y-%m-%d'), {}).setdefault(key, []).append(float(x))
                continue
            key = msg if msg != 'POP12' else 'pop_day' if time.gmtime(start + fh * 3600).tm_hour == 0 else 'pop_night'
            back = 0 if key in ('TMIN', 'TMINSD', 'pop_night') else DAILY_SPAN.get(msg, 0) / 2
            days.setdefault(datetime.fromtimestamp(start + (fh - back) * 3600, tz).strftime('%Y-%m-%d'), {}).setdefault(key, []).append(float(x))
    rows = []
    for date, d in sorted(days.items()):
        pick = lambda k, f, n=0: None if k not in d else round(f(d[k]), n) if n else round(f(d[k]))
        qpf, snow, ice = pick('APCP', sum, 2), pick('ASNOW', sum, 4), pick('FICEAC', sum, 2)   # mm, m, mm
        ptype = None
        if qpf is not None and qpf >= 0.254:
            shares = {'snow': (snow or 0) * 100, 'ice': ice or 0}   # 1 m of snow ~ 100 mm of water
            shares['rain'] = qpf - sum(shares.values())
            ptype = max(shares, key=shares.get)
        hi, lo = pick('TMAX', lambda a: K_TO_F(max(a)), 1), pick('TMIN', lambda a: K_TO_F(min(a)), 1)
        around = lambda x, sd, wide=1: None if x is None or sd not in d else [round(x + z * wide * max(d[sd]) * 1.8) for z in (-1.2816, 1.2816)]
        rows.append({'date': date, 'hi': pick('TMAX', lambda a: K_TO_F(max(a))), 'lo': pick('TMIN', lambda a: K_TO_F(min(a))),
                     'hi_range': around(hi, 'TMAXSD'), 'lo_range': around(lo, 'TMINSD', 1.3),
                     'pop_day': pick('pop_day', max), 'pop_night': pick('pop_night', max),
                     'qpf': None if qpf is None else round(qpf / 25.4, 2), 'snow': None if snow is None else round(snow * 39.37, 1),
                     'wind': pick('WIND', lambda a: max(a) * 2.23694), 'gust': pick('GUST', lambda a: max(a) * 2.23694),
                     'cloud': pick('TCDC', lambda a: sum(a) / len(a)), 'ptype': ptype})
    first = next((i for i, r in enumerate(rows) if r['hi'] is not None or r['lo'] is not None), len(rows))
    last = max((i for i, r in enumerate(rows) if r['hi'] is not None), default=-1)
    # The last day can end before its 2am-2am total does (a 00z run's final
    # hour is 8pm): a partial total would read as the whole day's, so drop it
    if last >= 0 and len(days[rows[last]['date']].get('APCP', [])) < 4:
        rows[last].update(qpf=None, snow=None, ptype=None)
    return rows[first:last + 1]


def daily_series(date, cycle, lat, lon, tz=DAILY_TZ, src='nbm'):
    """NBM daily rows at a point on tz's calendar, or None outside the grid."""
    s = crop_series(load_crop(crop_path(src, date, cycle, forecast_tile(lat, lon))), lat, lon)
    msgs, hours, _ = CROPS[src]
    return None if s is None else daily_rows(frame_time(src, date, cycle, 0), hours, dict(zip(msgs, s)), tz)


def ice_windows(date, cycle, lat, lon, now):
    """NBM's own chance (%) of 0.01 in of ice in each 6 h window not over yet, where it is 5 or more. Not ours to
    vouch for: ice came in 18% of the windows it gave 5-20 and 37% of those it gave more."""
    s = crop_series(load_crop(crop_path('nbm', date, cycle, forecast_tile(lat, lon))), lat, lon)
    ice = {} if s is None else dict(zip(DAILY_MSGS, s)).get('ICE', [])
    ends = [frame_time('nbm', date, cycle, fh) for fh in CROPS['nbm'][1]]
    return [{'start': b - 6 * 3600, 'end': b, 'pct': round(float(x))} for b, x in zip(ends, ice) if b > now and x >= 5]


def thunder_windows(date, cycle, lat, lon):
    """[(end of a 6 h window, NBM's chance (%) of a thunderstorm in it)] of a run."""
    s = crop_series(load_crop(crop_path('nbm', date, cycle, forecast_tile(lat, lon))), lat, lon)
    tstm = {} if s is None else dict(zip(DAILY_MSGS, s)).get('TSTM', [])
    return [(frame_time('nbm', date, cycle, fh), float(x)) for fh, x in zip(CROPS['nbm'][1], tstm) if not np.isnan(x)]


def with_thunder(hourly, daily, tstm, tz, now, where=0):
    """The chance (%) of lightning within 10 miles beside each hour (of the 6 h window it is in) and each day."""
    if not tstm:
        return hourly, daily
    chance = [(b, round(storms.window_chance(p, where))) for b, p in tstm]
    if hourly:
        at = lambda t: next((c for b, c in chance if b - 6 * 3600 < t <= b), None)
        hourly = {**hourly, 'thunder': [at(hourly['start'] + i * hourly['step']) for i in range(len(hourly['tmp']))]}
    out = []
    for d in daily or []:
        a, b = day_amounts(d['date'], tz)
        p = storms.day_chance([w for w in tstm if a < w[0] <= b], now, where)
        out.append(d if p is None else {**d, 'thunder': round(p)})
    return hourly, out or daily


def rain_quantiles(date, cycle, lat, lon):
    """{end of a 06z-06z day (epoch): (low, middle, high)} inches from NBM's percentiles, for days 3 to 7.
    They come for days ending 12z only, except the first: each day takes the share of the two it overlaps that
    their 6-hourly amounts put in it (the 0.4 in pulls that toward plain hours when hardly any is forecast).
    Held 89% of 164 days, May-Dec 2026: 0.3 of P10 to 0.75 of P90."""
    s = crop_series(load_crop(crop_path('nbmq', date, cycle, forecast_tile(lat, lon))), lat, lon)
    if s is None:
        return {}
    hours, (c, *pct) = CROPS['nbmq'][1], np.asarray(s) / 25.4
    at = lambda fh: hours.index(fh)
    end, out = lambda fh: frame_time('nbmq', date, cycle, fh), {}
    for fh in QUANTILE_ENDS[cycle]:
        if end(fh) % 86400 == 6 * 3600:
            out[end(fh)] = (0.5, *(p[at(fh)] for p in pct))
    for w1, w2 in zip(QUANTILE_ENDS[cycle], QUANTILE_ENDS[cycle][1:]):
        if w2 - w1 != 24 or end(w1) % 86400 != 12 * 3600:
            continue
        a, b = c[at(w1 - 18):at(w1) + 1], c[at(w2 - 18):at(w2) + 1]
        g1, g2 = (a[3] + 0.1) / (a.sum() + 0.4), (b[:3].sum() + 0.3) / (b.sum() + 0.4)
        out[end(w2 - 6)] = (0.3, *(g1 * p[at(w1)] + g2 * p[at(w2)] for p in pct))
    return {t: (float(k * p10), float(p50), float(0.75 * p90)) for t, (k, p10, p50, p90) in out.items() if np.isfinite([p10, p50, p90]).all()}


def later_amounts(daily, rain, now, tz):
    """Ranges for the rain and snow of days 3 to 7, which the ensemble does not reach. rain: rain_quantiles().
    Snow is 'up to' twice NBM's amount: that held 86-91% of days in four seasons, and nothing fell on one
    in five of those with 4 in forecast. No range means no more than a trace."""
    out = []
    for d in daily:
        d, end = dict(d), day_amounts(d['date'], tz)[1]
        if 'qpf_range' not in d and d['qpf'] is not None and end in rain:
            low, p50, high = rain[end]
            # the percentiles are up to 12 h older: not beside a chance under 10%, which has no such P90
            pops = [d[k] for k in ('pop_day', 'pop_night') if d.get(k) is not None]
            if high >= 0.1 and max(pops, default=100) >= 10:
                mid = (p50 + d['qpf']) / 2          # the newest run's amount, the latest percentiles
                d['qpf'], d['qpf_range'] = round(mid, 2), [round(min(low, mid), 2), round(max(high, mid), 2)]
        if 'snow_range' not in d and (d['snow'] or 0) >= 0.1 and end - now < 8 * 86400:
            d['snow_range'] = [0, round(2 * d['snow'], 1)]
        out.append(d)
    return out


def blend_hourly(hourly, date, cycle, lat, lon, src='nbmh'):
    """The hourly series with NBM's temperature, dew point, sky and wind
    over the hours its run covers; RRFS where NBM has no value."""
    s = crop_series(load_crop(crop_path(src, date, cycle, forecast_tile(lat, lon))), lat, lon)
    if s is None:
        return hourly
    v = dict(zip(BLEND_MSGS, s))
    t0 = frame_time(src, date, cycle, 0)
    put = {'tmp': K_TO_F(v['TMP']), 'dpt': K_TO_F(v['DPT']), 'cloud': v['TCDC'],
           'wind': v['WIND'] * 2.23694, 'gust': v['GUST'] * 2.23694}
    out = {k: list(x) if isinstance(x, list) else x for k, x in hourly.items()}
    last = None
    for n, fh in enumerate(CROPS[src][1]):
        i = (t0 + fh * 3600 - hourly['start']) // 3600
        if not 0 <= i < len(hourly['tmp']):
            continue
        for k, a in put.items():
            if not np.isnan(a[n]):
                out[k][i] = round(float(a[n]), 0 if k == 'cloud' else 1)
                last = max(last or 0, int(i))
    if last is not None:
        # RRFS takes over gradually: the two models' difference at the seam fades over BLEND_TAPER hours
        for k in put:
            if out[k][last] is None or hourly[k][last] is None:
                continue
            gap = out[k][last] - hourly[k][last]
            for j in range(1, BLEND_TAPER):
                if last + j < len(out[k]) and out[k][last + j] is not None:
                    v = out[k][last + j] + gap * (1 - j / BLEND_TAPER)
                    out[k][last + j] = round(min(100, max(0, v)), 0) if k == 'cloud' else round(max(0, v), 1) if k in ('wind', 'gust') else round(v, 1)
        out['blend_until'] = hourly['start'] + last * 3600
        out['blend_run'] = date + cycle
    return out


RANGE_TAPER = 12                            # hours past the ensemble over which the line returns to RRFS


def hour_analysis(lat, lon, now):
    """(epoch, deg F) of the newest RTMA analysis of a whole hour, up to two old, without waiting for S3; None
    before there is one. Those between the hours lose up to half of what this one gains."""
    for date, cycle in reversed([f for f in rtma_frames() if f[1].endswith('00')]):
        t = frame_time('rtma', date, cycle, 0)
        if now - t > 2 * 3600:
            return None
        if not os.path.exists(msg_path('rtma', date, cycle, 0, 'TMP')):
            key = ('rtma', date, cycle, 0, 'TMP')
            if key not in _warming:
                _warming.add(key)
                _now_pool.submit(warm_one, key)
            continue
        a, p = decoded(msg_path('rtma', date, cycle, 0, 'TMP'))
        (v,), inside = sample([a], p, np.array([lat]), np.array([lon]))
        return (t, float(K_TO_F(v[0]))) if inside[0] and np.isfinite(v[0]) else None
    return None


def error_now(hourly, pt, seen):
    """(epoch, how far the line through this run was off then, deg F) from hour_analysis(), None without one.
    An error past 30 F is not one of the forecast."""
    knots, mid = pt['start'] + 3600.0 * np.array(members.LEADS), pt['best']['tmp']['mid']
    t = hourly['start'] + 3600 * np.arange(len(hourly['tmp']))
    if not seen or not (max(knots[0], t[0]) <= seen[0] <= min(knots[-1], t[-1])):
        return None
    base = np.array([np.nan if x is None else x for x in hourly['tmp']], float)
    off = mid - np.interp(knots, t, base, left=np.nan, right=np.nan)
    err = np.interp(seen[0], t, base) + np.interp(seen[0], knots, off) - seen[1]
    return (seen[0], float(err)) if abs(err) <= 30 else None        # NaN is not


def with_ranges(hourly, pt, fix=None):
    """The hourly series moved onto the ensemble's best line (temperature, wind), with where 8 in 10
    and the middle half land around it. pt: members.point(), 3-hourly; what the hourly models do
    between those hours stays, only their distance from the best line is interpolated. fix: error_now()."""
    t = hourly['start'] + 3600 * np.arange(len(hourly['tmp']), dtype=float)
    knots = pt['start'] + 3600.0 * np.array(members.LEADS)
    out = {**hourly, 'range': {}}
    for key, name in (('tmp', 'tmp'), ('wind', 'wnd')):
        base = np.array([np.nan if x is None else x for x in hourly[key]], float)
        mid, q = pt['best'][name]['mid'], pt['best'][name]['q']
        off = mid - np.interp(knots, t, base, left=np.nan, right=np.nan)
        ok = np.isfinite(off) & np.isfinite(q).all(0)
        if ok.sum() < 2:
            continue
        end = knots[ok][-1]
        line = base + np.interp(t, knots[ok], off[ok]) * np.clip(1 - (t - end) / 3600 / RANGE_TAPER, 0, 1)
        inside = (t <= end) & np.isfinite(line)
        sides = [(p, np.where(inside, line + np.interp(t, knots[ok], (row - mid)[ok]), np.nan)) for p, row in zip(members.C.PCTS, q) if p != 0.5]
        if key == 'tmp' and pt['lon'] > -130:      # not Hawaii
            bands = np.array([b for _, b in sides])
            if fix:
                line, bands = members.C.nudge(t, line, bands, *fix)
            line, bands = members.C.bend(t, line, bands, knots, pt['lon'])
            sides = [(p, b) for (p, _), b in zip(sides, bands)]
        r = lambda a: [None if np.isnan(x) else round(float(x), 1) for x in (np.maximum(a, 0) if key == 'wind' else a)]
        out[key], out['range'][key] = r(line), {f'p{round(p * 100)}': r(b) for p, b in sides}
    least = lambda a, b: [x if y is None or x is None else min(x, y) for x, y in zip(a, b)]
    out['dpt'] = least(out['dpt'], out['tmp'])      # air holds no more than its temperature allows
    out['gust'] = [x if y is None or x is None else max(x, y) for x, y in zip(out['gust'], out['wind'])]
    out['range_run'] = ''.join(members.run_name(pt['start']))
    return out


def nearest(x):
    """Whole degrees as the page rounds them: halves go up."""
    return math.floor(round(float(x), 1) + 0.5)


def day_extremes(hourly, pts, date, tz):
    """{'hi' | 'lo': (value, p10, p90)} of a date from the ensemble, deg F unrounded, for those it can tell.
    The hourly line has them while they are still ahead; one the line begins after comes from the newest run
    that saw all of it."""
    num = lambda a: np.array([np.nan if x is None else x for x in a], float)
    t = hourly['start'] + 3600 * np.arange(len(hourly['tmp']))
    line, rng, lon = num(hourly['tmp']), hourly['range'].get('tmp'), pts[0]['lon']
    out = {}
    if not rng:
        return out
    ends = num(rng['p10']), num(rng['p90'])
    ok = np.isfinite(line) & np.isfinite(ends).all(0)
    noon = datetime.strptime(date, '%Y-%m-%d')
    if lon < -130:                                  # Hawaii's calendar, and no more than the line says
        at = lambda h: int(noon.replace(hour=h, tzinfo=tz).timestamp())
        spans = ((-1, at(0), at(9), 0), (1, at(8), at(18), 0))
    else:
        spans = [w[:4] for w in members.C.windows(calendar.timegm(noon.timetuple()), lon)]
    for s, a, b, early in spans:
        k = np.flatnonzero((t >= a) & (t <= b) & ok)
        got, past = None, t[0] > a                  # past: only the rest of it is on the line
        if len(k) > 1 and t[k[-1]] >= b - early:
            if s > 0:                               # warmest after dark: still that day's high
                k = np.flatnonzero((t >= a) & (t <= b + 3 * 3600) & ok)
            i = k[np.argmax(s * line[k])]
            got, past = (line[i], ends[0][i], ends[1][i]), past and i == k[0]
            if s < 0:                               # still falling where the ensemble ends: on with the line
                more = max(0, line[i] - np.nanmin(line[(t >= a) & (t <= b)]))
                got = tuple(x - more for x in got)
        if past:
            seen = next((p for p in pts if p['start'] <= a and p['start'] + members.LEADS[-1] * 3600 >= b), None)
            if not seen:
                continue
            bt, kt = members.bent(seen), seen['start'] + 3600 * np.array(members.LEADS)
            w = np.flatnonzero((kt >= a) & (kt <= b))
            m = w[np.argmax(s * bt['mid'][w])]
            if not got or s * bt['mid'][m] > s * got[0]:
                got = (bt['mid'][m], bt['q'][0, m], bt['q'][-1, m])
        if got:
            out['hi' if s > 0 else 'lo'] = tuple(float(x) for x in got)
    return out


def with_line(daily, hourly, pts, tz=DAILY_TZ, now=None):
    """NBM's daily rows with the days the ensemble covers read from the same forecast as the hourly line, so the
    page agrees with itself. pts: ensemble_points().
      hi, lo, hi_range, lo_range   day_extremes()
      freeze   chance (%) of 32 F or lower that night, up to 3 h before its window ends
      qpf, snow, qpf_range, snow_range   the middle and the 8 in 10 of what the members add up to, in
    What the ensemble cannot tell stays NBM's."""
    now, out = now or time.time(), []
    for nbm in daily:
        d = dict(nbm)
        for key, (v, p10, p90) in day_extremes(hourly, pts, d['date'], tz).items():
            d[key], d[key + '_range'] = nearest(v), [nearest(p10), nearest(p90)]
            if key == 'lo' and pts[0]['lon'] > -130 and now < calendar.timegm(time.strptime(d['date'], '%Y-%m-%d')) + 12 * 3600:
                # 32.5: thermometers report whole degrees
                z = (32.5 - v) / max((p90 - p10) / 2.563, 0.1)
                d['freeze'] = round(100 * min(0.98, max(0.02, 0.5 * (1 + math.erf(z / 2 ** 0.5)))))
        if None not in (d['hi'], d['lo']) and d['lo'] > d['hi']:      # one from each: NBM's pair is at least in order
            d.update({k: nbm.get(k) for k in ('hi', 'lo', 'hi_range', 'lo_range')})
        a, b = day_amounts(d['date'], tz)
        run = next((p for p in pts if p['start'] <= a and p['start'] + members.LEADS[-1] * 3600 >= b), None)
        for key, name, n in (('qpf', 'rain', 2), ('snow', 'snow', 1)):
            q = run and members.amount(run, name, a, b)
            if q:
                d[key], d[key + '_range'] = round(q[1], n), [round(q[0], n), round(q[2], n)]
        out.append(d)
    return out


def rain_today(daily, pt, lat, lon, tz, now, hrrr):
    """Today's rain as what has fallen of it and what is still to come: 0.27 in off at gauges instead of 0.30."""
    d, t = daily[0], int(now // 3600) * 3600
    a, b = day_amounts(d['date'], tz)
    if not a < t < b:
        return daily
    got = next(((u, x) for u in (t, t - 3600) if u > a for x in [rain.fell(lat, lon, a, u)] if x is not None), None)
    more = got and members.amount(pt, 'rain', got[0], b, hrrr)
    if not more:
        return daily
    so = got[1]
    return [{**d, 'qpf': round(so + more[1], 2), 'qpf_range': [round(0.7 * so + more[0], 2), round(1.3 * so + more[2], 2)]}, *daily[1:]]


def everyday(pts, drun, lat, lon, now):
    """The rest of what a day may bring, lower 48 only: gusts over the next two days, NBM's ice, rain turning to snow."""
    gusts = [{'start': int(now) + k * 86400, 'chance': g} for k in (0, 1) for g in [members.gust_chance(pts[0], now + k * 86400)] if g]
    return {'gusts': gusts, 'ice': ice_windows(*drun, lat, lon, now) if drun else [], 'to_snow': members.turns_to_snow(pts[0], now)}


def ensemble_points(lat, lon, dom):
    """members.point() of the runs on disk that still have something to say, newest first: the older ones know
    the whole of a day that has already begun."""
    for run in members.built(dom):
        if time.time() - members.run_time(*run) > members.KEEP_H * 3600:
            return
        try:
            pt = members.point(*run, lat, lon, dom)
        except Exception as err:  # noqa: BLE001 - a forecast without its ranges is still a forecast
            print(f'[MEMBERS] {lat},{lon} {run}: {err}', flush=True)
            continue
        if pt is None:                              # off the grid, in every run
            return
        yield pt


def day_amounts(date, tz):
    """Epochs between which a local date's rain and snow add up: the 6-hourly windows whose middle is that day,
    as in daily_rows(). 06z-06z in the lower 48."""
    noon = datetime.strptime(date, '%Y-%m-%d').replace(tzinfo=tz)
    return [-(-(int(x.timestamp()) - 3 * 3600) // 21600) * 21600 for x in (noon, noon + timedelta(days=1))]


def nearest_station(lat, lon):
    """The airport nearest a point."""
    best, key = None, None
    for k, st in STATIONS.items():
        d = (st['lat'] - lat) ** 2 + ((st['lon'] - lon) * math.cos(math.radians(lat))) ** 2
        if best is None or d < best:
            best, key = d, k
    return None if key is None else {'id': key, 'km': round(math.sqrt(best) * 111.2)}


def note_tile(tile):
    """Remember a requested tile so preload keeps its crop current."""
    with _tiles_lock:
        tiles = read_json(FORECAST_TILES_FILE) or {}
        key, now = f'{tile[0]},{tile[1]}', int(time.time())
        if now - tiles.get(key, 0) > 3600:   # write at most hourly per tile
            tiles[key] = now
            # Only the most recent tiles: anyone's request adds one
            write_json(FORECAST_TILES_FILE, dict(sorted(tiles.items(), key=lambda kv: -kv[1])[:FORECAST_TILES_MAX]))


def recent_tiles():
    now = time.time()
    return [tuple(map(int, k.split(','))) for k, t in (read_json(FORECAST_TILES_FILE) or {}).items()
            if now - t < FORECAST_TILE_KEEP_S]


def serving_run(src, tile):
    """(run, building) for a tile: the current run when its crop is cut,
    else the previous run's while this one's is cut in the background
    (building when there is none). (None, False) where the grid does not reach."""
    (date, cycle), prev = forecast_runs(src)
    p = date and run_grid(src, date, cycle)
    if not p or not crop_box(p, tile):
        return None, False
    if os.path.exists(crop_path(src, date, cycle, tile)):
        return (date, cycle), False
    # Own thread: the warm pool may hold a whole run's preload queue
    threading.Thread(target=ensure_crops, args=(src, date, cycle, [tile]), daemon=True).start()
    if prev and os.path.exists(crop_path(src, *prev, tile)):
        return prev, False
    return None, True


_now_pool = ThreadPoolExecutor(max_workers=6)   # RTMA downloads, apart from the preload queue


def now_frame():
    """The RTMA analysis to read "now" from without waiting on S3: the newest
    one once its messages are on disk; until then the latest one that is,
    while the newest downloads in the background (all messages at once). With
    nothing cached at all, the newest is fetched in parallel and waited for."""
    rtma = rtma_frames()
    if not rtma:
        return None
    msgs = [m for n in NOW_FIELDS for m in FIELDS[n]['grib']]
    ready = lambda d, c: all(os.path.exists(msg_path('rtma', d, c, 0, m)) for m in msgs)
    newest = rtma[-1]
    if ready(*newest):
        return ('rtma', *newest, 0)
    fetches = []
    for m in msgs:
        key = ('rtma', *newest, 0, m)
        if key not in _warming:
            _warming.add(key)
            fetches.append(_now_pool.submit(warm_one, key))
    cached = next((f for f in reversed(rtma[:-1]) if ready(*f)), None)
    if cached:
        return ('rtma', *cached, 0)
    for fut in fetches:
        fut.result()
    return ('rtma', *newest, 0)


def line_series(hrun, lat, lon, src, tile):
    """hourly_series() of a run with NBM's hours in it: what the best line's hours are drawn from."""
    hourly = hourly_series(*hrun, lat, lon, src['rrfs'])
    brun = hourly and serving_run(src['nbmh'], tile)[0]
    return blend_hourly(hourly, *brun, lat, lon, src['nbmh']) if brun else hourly


PLUME_WAIT_S = 15                           # crops take 5-15 s to cut; the backend waits 30


def this_hour(pt, lat, lon):
    """(a lower 48 point() with its temperature corrected by the hour, as forecast() has it; whether it had all
    that takes). A place not asked for lately is waited for while its crops are cut."""
    src, tile = DOMAINS['conus'][1], forecast_tile(lat, lon)
    try:
        note_tile(tile)
        until = time.time() + PLUME_WAIT_S
        while cutting := any([serving_run(src[k], tile)[1] for k in ('rrfs', 'nbmh')]):
            if time.time() > until:
                break
            time.sleep(1)
        hrun = serving_run(src['rrfs'], tile)[0]
        hourly = hrun and line_series(hrun, lat, lon, src, tile)
        return members.nudged(pt, error_now(hourly, pt, hour_analysis(lat, lon, time.time()))) if hourly else pt, not cutting
    except Exception as err:  # noqa: BLE001 - the run's own line stands without it
        print(f'[PLUME] this hour {lat},{lon}: {err}', flush=True)
        return pt, False


def forecast(lat, lon, tz=DAILY_TZ):
    """Overview payload: observed now (RTMA), hourly RRFS series, daily NBM
    rows from today on the place's calendar (zone tz), nearest plume station.
    Each from the grids of the place's domain (lower 48 or Hawaii)."""
    dom = place_domain(lat, lon)
    src = DOMAINS[dom][1]
    if dom == 'conus':
        frame = now_frame()
    else:
        hi = rtma_hi_frame()
        frame = hi[0] and ('rtmahi', *hi, 0)
    now = None
    if frame:
        try:
            vals = point_values(frame, lat, lon, None, always=NOW_FIELDS)
        except Exception as err:  # noqa: BLE001 - an analysis S3 could not serve leaves the forecast without a now
            print(f'[FORECAST] now {frame}: {err}', flush=True)
            vals = None
        now = {**vals, 'time': frame_time(*frame)} if vals else None
    tile = forecast_tile(lat, lon)
    (hrun, building), (drun, daily_building) = serving_run(src['rrfs'], tile), serving_run(src['nbm'], tile)
    # Tiles the model grids do not reach get observations only, and are not kept
    if hrun or building or drun or daily_building:
        note_tile(tile)
    hourly = hrun and line_series(hrun, lat, lon, src, tile)
    pts, t = list(ensemble_points(lat, lon, dom)) if hourly else [], time.time()
    lines, hrrr, storm = pts, None, None            # pts, with their temperature corrected by the hour
    if pts:
        fixes = [None] * len(pts)
        if dom == 'conus':
            try:
                seen = hour_analysis(lat, lon, t)
                fixes = [error_now(hourly, p, seen) for p in pts]
                hrrr, storm = rain.hrrr_at(lat, lon, t), rain.storm(lat, lon, t, pts)
            except Exception as err:  # noqa: BLE001 - the run's own forecast stands without its updates
                print(f'[FORECAST] this hour {lat},{lon}: {err}', flush=True)
        lines = [members.nudged(p, f) for p, f in zip(pts, fixes)]
        hourly = with_ranges(hourly, pts[0], fixes[0])
    daily = drun and daily_series(*drun, lat, lon, tz, src['nbm'])
    if daily:
        today = datetime.now(tz).strftime('%Y-%m-%d')
        daily = [d for d in daily if d['date'] >= today]
        if pts:
            daily = with_line(daily, hourly, lines, tz)
        if dom == 'conus':
            amounts = {}
            try:
                if pts and daily:
                    daily = rain_today(daily, pts[0], lat, lon, tz, t, hrrr)
                qrun = serving_run('nbmq', tile)[0]
                amounts = rain_quantiles(*qrun, lat, lon) if qrun else {}
            except Exception as err:  # noqa: BLE001 - nor one without these
                print(f'[FORECAST] rain ranges {lat},{lon}: {err}', flush=True)
            daily = later_amounts(daily, amounts, t, tz)
    more = everyday(pts, drun, lat, lon, t) if pts and dom == 'conus' else None
    if more and daily:                              # the high before the first row's night: does a freeze follow a thaw?
        before = datetime.strptime(daily[0]['date'], '%Y-%m-%d') - timedelta(days=1)
        hi = day_extremes(hourly, lines, before.strftime('%Y-%m-%d'), tz).get('hi')
        more['hi_before'] = hi and nearest(hi[0])
    if dom == 'conus':
        tstm = thunder_windows(*drun, lat, lon) if drun else []
        where = storms.region(lat, lon)
        hourly, daily = with_thunder(hourly, daily, tstm, tz, t, where)
        more = {**(more or {}), 'severe': storms.severe(lat, lon, t), 'thunder': [
            {'start': b - 6 * 3600, 'end': b, 'chance': round(storms.window_chance(p, where))} for b, p in tstm if t < b < t + 54 * 3600]}
    return {'lat': lat, 'lon': lon, 'now': now, 'hourly': hourly, 'building': building,
            'daily': daily or None, 'daily_run': ''.join(drun) if daily else None, 'daily_building': daily_building,
            'odds': members.odds(pts[0], t, hrrr) if pts else None,
            'everyday': more, 'storm': storm, 'station': nearest_station(lat, lon)}


# ============ MRMS radar (observed reflectivity, 2-minute scans) ============
# SeamlessHSR (hybrid scan reflectivity mosaicked over CONUS, and over Hawaii) from the public
# noaa-mrms-pds bucket: a ~1.2MB (Hawaii ~45KB) gzipped GRIB2 every 2 minutes, published
# ~60s after the scan. The last MRMS_FRAMES scans live in RAM only, never on
# disk: uint8 in 0.5 dBZ steps (0 no echo, 255 no coverage), zlib-compressed
# in row strips so a tile inflates only the rows it spans. MRMS carries no
# precipitation type here: every echo paints the rain colors.
MRMS_URL = os.environ.get('MRMS_URL', 'https://noaa-mrms-pds.s3.amazonaws.com')
MRMS_PRODUCT = 'SeamlessHSR_00.00'
MRMS_STEP = 120
MRMS_LAG = 60                               # seconds after the scan S3 usually has it
MRMS_FRAMES = 60                            # 2 hours listed
MRMS_GRACE = 2                              # older scans kept for pages whose list predates the newest
MRMS_NY, MRMS_NX = 3500, 7000               # 0.01° cells, centers 54.995N..20.005N, 129.995W..60.005W
MRMS_NORTH, MRMS_WEST, MRMS_RES = 55.0, -130.0, 0.01   # outer cell edges
MRMS_STRIP = 50                             # rows per compressed strip
MRMS_MAXZOOM = 11                           # ~29 px per cell at 512px tiles, drawn smooth; the page overzooms past it
MRMS_CROP_MAX = 2048                        # crop texture side cap (pixels)
# Motion: Farneback between each scan and the one MRMS_FLOW_SPAN before it (2-minute
# pairs move under a pixel), on quarter-res images, kept at 1/MRMS_FLOW_RES res.
# Flow units (radar-gl.js reads the same): int8 v, v / MRMS_FLOW_SCALE
# = grid cells (of the scan's grid: X-Crop's cell) moved per 2 minutes, x toward east, y toward south; served
# as bytes v + 128 (R = x, G = y). Forward motion: a scan's echo at p came from p - v.
# B = data age in MRMS_AGE_UNIT seconds: each radar updates every 4-10 minutes, so
# the mosaic repeats unchanged data for some 2-minute scans; the page moves each
# scan's echo from its data's time (scan time - age), not the scan time, so a
# repeated scan lines up with the one before it instead of ghosting.
MRMS_FLOW_SPAN = 600
MRMS_FLOW_RES = 8
MRMS_FLOW_SCALE = 8
MRMS_FLOW_MEAN = 1800                       # nowcast motion: mean of the fields over the last 30 minutes
MRMS_FLOW_NY, MRMS_FLOW_NX = 438, 875       # rows padded 3500 -> 3504 so 1/8 cells line up exactly
# One grid per domain, each at its own native resolution: CONUS (the MRMS_* constants above)
# and Hawaii (0.005°, 2600 x 2200, same scan times). Hawaii's file says its first center is
# 25.998N 163.998W: its edges are taken as 26N 164W, 0.0005° (~50 m) off, so its cells nest
# 2:1 in the NEXRAD lattice (NX_RES, anchored at CONUS's corner) as CONUS's nest 4:1.
# Flow and age fields are 1/MRMS_FLOW_RES of each grid, flow units cells of that grid.
MrmsGrid = namedtuple('MrmsGrid', 'north west res ny nx flow_ny flow_nx prefix lat0')
MRMS_GRIDS = {'conus': MrmsGrid(MRMS_NORTH, MRMS_WEST, MRMS_RES, MRMS_NY, MRMS_NX, MRMS_FLOW_NY, MRMS_FLOW_NX, 'CONUS', 54.995),
              'hi': MrmsGrid(26.0, -164.0, 0.005, 2200, 2600, 275, 325, 'HAWAII', 25.998)}
MRMS_AGE_UNIT = 10
MRMS_AGE_MAX = 36                           # 6 minutes: a radar in precipitation mode updates at least this often,
                                            # so data unchanged for longer is steady, not stale
MRMS_CHANGED = 2                            # mean |flow image change| per 1/8 cell (0.5 dBZ) that is new data
MRMS_KEY_RE = re.compile(r'MRMS_SeamlessHSR_00\.00_(\d{8}-\d{6})\.grib2\.gz')
# The TWC rain table the model radar and the legend use, per 5 dBZ from 0 (clear below 10)
MRMS_PALETTE = np.array([(0, 0, 0, 0) if h is None else (int(h[:2], 16), int(h[2:4], 16), int(h[4:], 16), 255)
                         for h in RAIN_HEX], np.uint8)
MRMS_LUT = np.clip(np.floor((np.arange(256) / 2 - 32) / 5), 0, len(RAIN_HEX) - 1).astype(np.uint8)
MRMS_LUT[MRMS_PALETTE[MRMS_LUT, 3] == 0] = 255   # clear bands use the transparent index
MRMS_LUT[[0, 255]] = 255
MRMS_BAND = np.where(MRMS_PALETTE[:, 3] > 0, np.arange(len(RAIN_HEX)), 255).astype(np.uint8)   # 5 dBZ band -> index
# Snow (NEXRAD's precip type) in the model radar's snow colors, same 5 dBZ bands, indexed after the rain ones
SNOW_PALETTE = np.array([(0, 0, 0, 0) if h is None else (int(h[:2], 16), int(h[2:4], 16), int(h[4:], 16), 255)
                         for h in SNOW_HEX], np.uint8)
SNOW_BAND = np.where(SNOW_PALETTE[:, 3] > 0, np.arange(len(SNOW_HEX)) + len(RAIN_HEX), 255).astype(np.uint8)
TILE_PALETTE = np.vstack([MRMS_PALETTE, SNOW_PALETTE])
_q_band = np.clip(np.floor((np.arange(256) / 2 - 32) / 5), 0, len(RAIN_HEX) - 1).astype(np.int64)
# Texture palette for the page's WebGL radar, indexed by q (0.5 dBZ steps): row 0 rain, row 1 snow
MRMS_PALETTE_PNG = raw_png(np.stack([np.where((MRMS_LUT == 255)[:, None], 0, MRMS_PALETTE[np.minimum(MRMS_LUT, len(RAIN_HEX) - 1)]),
                                     np.where(((np.arange(256) == 0) | (np.arange(256) == 255))[:, None], 0, SNOW_PALETTE[_q_band])])
                           .astype(np.uint8))
# Flow image: dBZ 5..64 as 20..256, weak echo and no coverage as nothing to track
_d = np.arange(256) / 2 - 32
MRMS_FLOW_LUT = np.where((_d >= 5) & (np.arange(256) < 255), np.clip(_d, 0, 63.75) * 4, 0).astype(np.uint8)
# Rings per domain (MRMS_GRIDS key), each {scan epoch: ...}:
_mrms = {d: {} for d in MRMS_GRIDS}         # [zlib strip]
_mrms_small = {d: {} for d in MRMS_GRIDS}   # zlib quarter-res flow image
_mrms_flow = {d: {} for d in MRMS_GRIDS}    # zlib int8 motion field (flow_ny, flow_nx, 2)
_mrms_age = {d: {} for d in MRMS_GRIDS}     # zlib uint8 (flow_ny, flow_nx) data age
_mrms_snow = {d: {} for d in MRMS_GRIDS}    # [zlib strip] uint8 1 where PrecipFlag says snow
MRMS_TYPE_PRODUCT = 'PrecipFlag_00.00'      # surface precip type, same grid and scans: 3 = snow
MRMS_TYPE_AGE = 360                         # a scan without its type reads the newest one this recent
_mrms_flow_lock = threading.RLock()         # one Farneback at a time (ages are computed under it too)
_mrms_lock = threading.Lock()
_mrms_decode_lock = threading.Lock()        # one ~200MB float64 decode at a time


def mrms_key(t, d='conus'):
    s = time.strftime('%Y%m%d-%H%M%S', time.gmtime(t))
    return f'{MRMS_GRIDS[d].prefix}/{MRMS_PRODUCT}/{s[:8]}/MRMS_{MRMS_PRODUCT}_{s}.grib2.gz'


def mrms_quantize(v):
    """uint8 in 0.5 dBZ steps, -31.5 (1) to 95 (254); 0 no echo (-99), 255 no coverage (-999 or missing)."""
    f = v.astype(np.float32)                # in place from here: a scan is 24.5M cells
    f *= 2
    f += 64.5                               # (dBZ + 32) * 2, +0.5 so the cast rounds
    echo, covered = f >= -132.5, f >= -935.5   # dBZ -99 is 2*-99+64.5 = -133.5; -999 -> -1933.5
    np.clip(f, 1, 254.5, out=f)
    q = f.astype(np.uint8)
    q[~echo] = 0
    q[~covered] = 255
    return q


def mrms_cells(lat, lon, d='conus'):
    """Nearest grid row/column of each lat/lon (may fall off the grid)."""
    g = MRMS_GRIDS[d]
    return (np.floor((g.north - lat) / g.res).astype(np.int64),
            np.floor((lon - g.west) / g.res).astype(np.int64))


def mrms_domain(w, s, e, n):
    """The grid (MRMS_GRIDS key) a lat/lon box overlaps most, or None off every grid."""
    area = {d: max(0, min(e, g.west + g.nx * g.res) - max(w, g.west)) * max(0, min(n, g.north) - max(s, g.north - g.ny * g.res))
            for d, g in MRMS_GRIDS.items()}
    d = max(area, key=area.get)
    return d if area[d] > 0 else None


def mrms_domain_at(lat, lon):
    """The grid a point is on, or None."""
    return next((d for d, g in MRMS_GRIDS.items()
                 if g.north - g.ny * g.res < lat < g.north and g.west < lon < g.west + g.nx * g.res), None)


def mrms_times(d='conus'):
    with _mrms_lock:
        return sorted(_mrms[d])


def mrms_small(q):
    """Quarter-res uint8 image of a scan for motion tracking (rows padded to whole flow texels)."""
    ny = -(-q.shape[0] // MRMS_FLOW_RES) * MRMS_FLOW_RES
    img = np.zeros((ny, q.shape[1]), np.uint8)
    img[:q.shape[0]] = MRMS_FLOW_LUT[q]
    return cv2.resize(img, (q.shape[1] // 4, ny // 4), interpolation=cv2.INTER_AREA)


def mrms_strips(a):
    return [zlib.compress(a[r:r + MRMS_STRIP].tobytes(), 6) for r in range(0, len(a), MRMS_STRIP)]


def mrms_store(t, q, small=None, snow=None, d='conus'):
    strips = mrms_strips(q)
    with _mrms_lock:
        ring = _mrms[d]
        ring[t] = strips
        if snow is not None:
            _mrms_snow[d][t] = mrms_strips(snow)
        if small is not None:
            _mrms_small[d][t] = zlib.compress(small.tobytes(), 6)
        for old in sorted(ring)[:-(MRMS_FRAMES + MRMS_GRACE)]:
            del ring[old]
        for rd in (_mrms_small[d], _mrms_flow[d], _mrms_age[d], _mrms_snow[d]):
            for old in [k for k in rd if k not in ring]:
                del rd[old]


def mrms_small_image(z, d='conus'):
    g = MRMS_GRIDS[d]
    return np.frombuffer(zlib.decompress(z), np.uint8).reshape(g.flow_ny * 2, g.nx // 4)


def mrms_age_step(prev_age, a, b):
    """Data age after scan b (a: the scan before): zero where the 1/8 cell changed, else one step older."""
    diff = cv2.resize(cv2.absdiff(a, b), prev_age.shape[::-1], interpolation=cv2.INTER_AREA)
    older = np.minimum(prev_age.astype(np.int16) + MRMS_STEP // MRMS_AGE_UNIT, MRMS_AGE_MAX).astype(np.uint8)
    return np.where(diff >= MRMS_CHANGED, 0, older).astype(np.uint8)


def mrms_age(t, d='conus'):
    """uint8 (flow_ny, flow_nx) age of scan t's data in MRMS_AGE_UNIT s. Walks
    forward from the last scan with a known age; unknown (the ring start, or past a
    scan the poller has given up on) is 0."""
    shape = (MRMS_GRIDS[d].flow_ny, MRMS_GRIDS[d].flow_nx)
    ring, ages, smalls = _mrms[d], _mrms_age[d], _mrms_small[d]
    with _mrms_lock:
        done = ages.get(t)
    if done is not None:                    # no waiting on a Farneback in progress
        return np.frombuffer(zlib.decompress(done), np.uint8).reshape(shape)
    with _mrms_flow_lock:
        with _mrms_lock:
            chain = [t]
            while chain[-1] not in ages and chain[-1] - MRMS_STEP in smalls:
                chain.append(chain[-1] - MRMS_STEP)
            base, oldest = ages.get(chain[-1]), min(ring) if ring else t
        age = None
        if base is not None:
            age = np.frombuffer(zlib.decompress(base), np.uint8).reshape(shape)
            if chain.pop() == t:
                return age
        for s in reversed(chain):
            with _mrms_lock:
                a, b = smalls.get(s - MRMS_STEP), smalls.get(s)
            if age is not None and a is not None and b is not None:
                age = mrms_age_step(age, mrms_small_image(a, d), mrms_small_image(b, d))
            elif s - MRMS_STEP >= oldest and not mrms_gap(s - MRMS_STEP, time.time()):
                age = None                  # a gap mid-ring may still fill (backfill lands newest first)
                continue
            else:
                age = np.zeros(shape, np.uint8)
            with _mrms_lock:
                if s in ring:
                    ages[s] = zlib.compress(age.tobytes(), 6)
        return age if age is not None else np.zeros(shape, np.uint8)


def mrms_age_view(age, b):
    """Age as served: change is only seen where there is echo, so blocks
    without echo take the age of the echo around them (radar update timing is
    regional), and none far from any echo."""
    echo = cv2.resize((b > 0).astype(np.float32), age.shape[::-1], interpolation=cv2.INTER_AREA) > 0
    w = echo.astype(np.float32)
    k = cv2.GaussianBlur(w, (0, 0), 4)
    near = cv2.GaussianBlur(age * w, (0, 0), 4) / np.maximum(k, 1e-6)
    return np.where(echo, age, np.where(k > 0.02, np.rint(near), 0)).astype(np.uint8)


def mrms_motion(a, b, span=None, k=1):
    """Motion from quarter-res image a to b (MRMS_FLOW_SPAN later): int8
    (h/2, w/2, 2) in flow units. span: seconds between the two images' data
    per 1/8 cell, when not MRMS_FLOW_SPAN. k: the grid's cells per 0.01° (the
    smoothing is sized in km). Farneback is noise where there is no echo, so
    the field is a normalized convolution weighted by echo: smooth inside
    storms and carried into the gaps around them, so an echo can move into
    empty cells; zero far from any echo."""
    fl = cv2.calcOpticalFlowFarneback(a, b, None, 0.5, 4, 15, 3, 5, 1.2, 0)   # quarter px per span
    size = (a.shape[1] // 2, a.shape[0] // 2)
    fl = cv2.resize(fl, size, interpolation=cv2.INTER_AREA)
    wt = cv2.resize(((a > 0) | (b > 0)).astype(np.float32), size, interpolation=cv2.INTER_AREA)
    if span is not None:
        fl *= (MRMS_FLOW_SPAN / span)[..., None]

    def smooth(sigma):
        k = cv2.GaussianBlur(wt, (0, 0), sigma)
        return cv2.GaussianBlur(fl * wt[..., None], (0, 0), sigma) / np.maximum(k, 1e-6)[..., None], k
    fine, kf = smooth(3 * k)                # ~25 km
    coarse, kc = smooth(20 * k)             # ~160 km: the flow a storm carries into clear air
    near = np.clip(kf / 0.1, 0, 1)[..., None]
    v = fine * near + coarse * np.clip(kc / 0.02, 0, 1)[..., None] * (1 - near)
    # quarter px per span -> cells per 2 minutes -> flow units
    return np.clip(np.rint(v * 4 * MRMS_STEP / MRMS_FLOW_SPAN * MRMS_FLOW_SCALE), -127, 127).astype(np.int8)


def mrms_flow_field(t, d='conus'):
    """Motion field of scan t (zlib int8); None while the scan MRMS_FLOW_SPAN before it is missing."""
    flows = _mrms_flow[d]
    with _mrms_lock:
        done, a, b = flows.get(t), _mrms_small[d].get(t - MRMS_FLOW_SPAN), _mrms_small[d].get(t)
    if done is not None or a is None or b is None:
        return done
    with _mrms_flow_lock:
        if t in flows:
            return flows[t]
        t0 = time.time()
        # the images' data are MRMS_FLOW_SPAN apart less what each had aged
        span = MRMS_FLOW_SPAN + MRMS_AGE_UNIT * (mrms_age(t - MRMS_FLOW_SPAN, d).astype(np.float32) - mrms_age(t, d))
        field = zlib.compress(mrms_motion(mrms_small_image(a, d), mrms_small_image(b, d), np.maximum(span, 240),
                                          MRMS_RES / MRMS_GRIDS[d].res).tobytes(), 6)
        with _mrms_lock:
            if t in _mrms[d]:
                flows[t] = field
        print(f'{mrms_tag(d)} {time.strftime("%H:%MZ", time.gmtime(t))} flow {time.time() - t0:.2f}s {len(field) // 1024}KB', flush=True)
        return field


def mrms_tag(d):
    return '[MRMS]' if d == 'conus' else f'[MRMS {d}]'


def mrms_flow_array(field, d='conus'):
    return np.frombuffer(zlib.decompress(field), np.int8).reshape(MRMS_GRIDS[d].flow_ny, MRMS_GRIDS[d].flow_nx, 2)


@functools.lru_cache(maxsize=8)   # 4 per grid
def mrms_mean_flow(t, d='conus'):
    """Nowcast motion at scan t: the mean field over the last MRMS_FLOW_MEAN seconds."""
    fields = [f for s in mrms_times(d) if t - MRMS_FLOW_MEAN < s <= t and (f := mrms_flow_field(s, d)) is not None]
    if not fields:
        raise NotPublished
    return zlib.compress(np.rint(np.mean([mrms_flow_array(f, d) for f in fields], 0, dtype=np.float32)).astype(np.int8).tobytes(), 6)


def mrms_fetch(t, d='conus'):
    """Scan t into domain d's ring; False while S3 does not have it."""
    if t in _mrms[d]:
        return True
    g = MRMS_GRIDS[d]
    t0 = time.time()
    try:
        gz = http_get(f'{MRMS_URL}/{mrms_key(t, d)}')
    except urllib.error.HTTPError as err:
        if err.code in (403, 404):
            return False
        raise
    with _mrms_decode_lock:
        t1 = time.time()
        m = ec.codes_new_from_message(gzip.decompress(gz))
        try:
            if (ec.codes_get(m, 'Ni'), ec.codes_get(m, 'Nj')) != (g.nx, g.ny) \
                    or abs(ec.codes_get(m, 'latitudeOfFirstGridPointInDegrees') - g.lat0) > 1e-3:
                raise RuntimeError(f'MRMS grid changed: {mrms_key(t, d)}')
            ec.codes_set(m, 'missingValue', -9999.0)
            q = mrms_quantize(ec.codes_get_values(m).reshape(g.ny, g.nx))
        finally:
            ec.codes_release(m)
    try:
        snow = mrms_snow_fetch(t, d)
    except Exception as err:  # noqa: BLE001 - the scan's echo still counts, as rain
        print(f'{mrms_tag(d)} {time.strftime("%H:%MZ", time.gmtime(t))} type: {err}', flush=True)
        snow = None
    t2 = time.time()
    mrms_store(t, q, mrms_small(q), snow, d)
    print(f'{mrms_tag(d)} {time.strftime("%H:%MZ", time.gmtime(t))} +{t2 - t:.0f}s: fetch {t1 - t0:.2f}s '
          f'decode {t2 - t1:.2f}s pack {time.time() - t2:.2f}s', flush=True)
    return True


def mrms_snow_fetch(t, d='conus'):
    """uint8 (ny, nx) snow mask of scan t from PrecipFlag; None when it is not up
    (that scan's echo then reads as rain where NEXRAD does not say otherwise)."""
    g = MRMS_GRIDS[d]
    key = mrms_key(t, d).replace(MRMS_PRODUCT, MRMS_TYPE_PRODUCT)
    try:
        gz = http_get(f'{MRMS_URL}/{key}')
    except urllib.error.HTTPError as err:
        if err.code in (403, 404):
            return None
        raise
    with _mrms_decode_lock:
        m = ec.codes_new_from_message(gzip.decompress(gz))
        try:
            if (ec.codes_get(m, 'Ni'), ec.codes_get(m, 'Nj')) != (g.nx, g.ny):
                raise RuntimeError(f'MRMS grid changed: {key}')
            return (ec.codes_get_values(m).reshape(g.ny, g.nx) == 3).astype(np.uint8)
        finally:
            ec.codes_release(m)


def mrms_snow_src(T, d='conus'):
    """The scan whose PrecipFlag stands for scan T: its own, else the newest within
    MRMS_TYPE_AGE before it (the type changes slowly and lands after the reflectivity)."""
    with _mrms_lock:
        return max((s for s in _mrms_snow[d] if T - MRMS_TYPE_AGE <= s <= T), default=None)


def mrms_snow_near(T, d='conus'):
    """Snow mask strips for scan T (mrms_snow_src), or None."""
    src = mrms_snow_src(T, d)
    with _mrms_lock:
        return _mrms_snow[d].get(src)


@functools.lru_cache(maxsize=8)
def mrms_has_snow(src, d='conus'):
    """Whether scan src's snow mask has any snow: the legend's Snow row."""
    with _mrms_lock:
        strips = _mrms_snow[d].get(src)
    return bool(strips) and any(1 in zlib.decompress(z) for z in strips)


def mrms_snow_fill(now, d='conus'):
    """PrecipFlag lands 5-30 s after the reflectivity: fetch it for the recent scans still without."""
    with _mrms_lock:
        missing = [t for t in sorted(_mrms[d])[-5:] if t not in _mrms_snow[d]]
    for t in missing:
        snow = mrms_snow_fetch(t, d)
        if snow is not None:
            strips = mrms_strips(snow)
            with _mrms_lock:
                if t in _mrms[d]:
                    _mrms_snow[d][t] = strips


def mrms_backfill(d='conus'):
    """Fetch every scan S3 lists newer than the ring's newest, up to MRMS_FRAMES back."""
    times = mrms_times(d)
    since = max(times[-1] if times else 0, time.time() - MRMS_FRAMES * MRMS_STEP)
    listed = []
    for day in sorted({time.strftime('%Y%m%d', time.gmtime(x)) for x in (since, time.time())}):
        xml = http_get(f'{MRMS_URL}/?list-type=2&prefix={MRMS_GRIDS[d].prefix}/{MRMS_PRODUCT}/{day}/'
                       f'&start-after={mrms_key(since, d)}').decode()
        listed += [calendar.timegm(time.strptime(s, '%Y%m%d-%H%M%S')) for s in MRMS_KEY_RE.findall(xml)]
    # Newest first: after a restart the ring's newest frame is current within seconds
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda t: mrms_fetch(t, d), sorted((t for t in set(listed) if t > since), reverse=True)[:MRMS_FRAMES]))


def mrms_gap(want, now):
    """True once scan want is overdue past any normal delay (p95 ~92s): S3
    skipped it, or an outage. A 403/404 before then is just not published yet."""
    return now - want > MRMS_LAG + MRMS_STEP


def mrms_next(want, newest):
    """Scan to poll after giving up on want: past it, and past anything a backfill found."""
    return int(max(want, newest or 0)) + MRMS_STEP


def mrms_backfill_safe(d='conus'):
    try:
        mrms_backfill(d)
    except Exception as err:  # noqa: BLE001 - keep polling through S3 trouble
        print(f'{mrms_tag(d)} backfill: {err}', flush=True)
    times = mrms_times(d)
    try:
        for t in times:                     # backfill lands newest first: pairs complete at the end
            mrms_flow_field(t, d)
    except Exception as err:  # noqa: BLE001
        print(f'{mrms_tag(d)} flow: {err}', flush=True)
    return times[-1] if times else None


def mrms_poller(d='conus'):
    """Each scan MRMS_LAG after its time, retrying every 10s. A scan still
    missing once overdue (mrms_gap) is a gap: catch up from the listing and
    move past it, so one skipped scan never holds back the newer ones.
    One poller per domain: Hawaii's trouble never holds back CONUS."""
    newest = mrms_backfill_safe(d)
    want = mrms_next(newest or time.time() // MRMS_STEP * MRMS_STEP - MRMS_STEP, None)
    while True:
        # a stall (host suspend, clock jump) older than the ring: jump to the present in one catch-up
        if time.time() - want > MRMS_FRAMES * MRMS_STEP:
            want = mrms_next(time.time() // MRMS_STEP * MRMS_STEP - MRMS_FRAMES * MRMS_STEP, mrms_backfill_safe(d))
        wait = want + MRMS_LAG - time.time()
        if wait > 0:
            time.sleep(wait)
        try:
            ok = mrms_fetch(want, d)
        except Exception as err:  # noqa: BLE001
            print(f'{mrms_tag(d)} {mrms_key(want, d)}: {err}', flush=True)
            ok = False
        if ok:
            try:
                mrms_flow_field(want, d)
            except Exception as err:  # noqa: BLE001 - the page falls back to a plain cross-fade
                print(f'{mrms_tag(d)} flow {want}: {err}', flush=True)
            try:
                mrms_snow_fill(time.time(), d)
            except Exception as err:  # noqa: BLE001
                print(f'{mrms_tag(d)} type fill: {err}', flush=True)
            if d != 'conus':                # the scorer's places (NC_PLACES) are all on CONUS
                want += MRMS_STEP
                continue
            try:
                nc_train(want)
            except NotPublished:
                pass                        # no motion yet (a young ring)
            except Exception as err:  # noqa: BLE001 - scoring must not stop the radar
                print(f'[NOWCAST] train: {err}', flush=True)
            try:
                nc_score()
            except Exception as err:  # noqa: BLE001
                print(f'[NOWCAST] score: {err}', flush=True)
            want += MRMS_STEP
        elif mrms_gap(want, time.time()):
            print(f'{mrms_tag(d)} {mrms_key(want, d)}: missing, skipping', flush=True)
            want = mrms_next(want, mrms_backfill_safe(d))
        else:
            time.sleep(10)


def mrms_rows(strips, r0, r1, nx=MRMS_NX):
    """Grid rows r0..r1 (inclusive) inflated from their strips; also the first row's offset."""
    s0, s1 = r0 // MRMS_STRIP, r1 // MRMS_STRIP
    return np.frombuffer(b''.join(zlib.decompress(strips[k]) for k in range(s0, s1 + 1)),
                         np.uint8).reshape(-1, nx), s0 * MRMS_STRIP


def mrms_dbz(block, fr, fc):
    """Reflectivity per pixel at fractional cell-center coordinates (fr rows, fc
    columns of block, 1-D each, in range): bilinear in dBZ, with no echo as -32 dBZ
    so edges taper and no coverage left out of the weights; also the covered weight
    (clear once no coverage outweighs coverage)."""
    r = np.clip(np.floor(fr).astype(np.int64), 0, block.shape[0] - 1)
    c = np.clip(np.floor(fc).astype(np.int64), 0, block.shape[1] - 1)
    wr, wc = np.clip(fr - r, 0, 1).astype(np.float32), np.clip(fc - c, 0, 1).astype(np.float32)
    r1, c1 = np.minimum(r + 1, block.shape[0] - 1), np.minimum(c + 1, block.shape[1] - 1)
    num = np.zeros((len(fr), len(fc)), np.float32)
    den = np.zeros_like(num)
    for rr, fy in ((r, 1 - wr), (r1, wr)):
        for cc, fx in ((c, 1 - wc), (c1, wc)):
            q = block[np.ix_(rr, cc)]
            w = np.outer(fy, fx) * (q != 255)
            num += w * (q * np.float32(0.5) - 32)
            den += w
    return num / np.maximum(den, 1e-6), den


def mrms_bands(dbz, den, snow=None):
    """Palette index (TILE_PALETTE) of each pixel's 5 dBZ band; 255 clear or uncovered."""
    # +1e-4: an exact band edge (30 dBZ) must not land a hair under it in float32
    band = np.clip(np.floor(dbz / 5 + 1e-4), 0, len(RAIN_HEX) - 1).astype(np.int64)
    idx = MRMS_BAND[band] if snow is None else np.where(snow, SNOW_BAND[band], MRMS_BAND[band])
    return np.where(den >= 0.5, idx, 255).astype(np.uint8)


def mrms_bilinear(block, fr, fc):
    """Palette index of the bilinear reflectivity (mrms_dbz) per pixel."""
    return mrms_bands(*mrms_dbz(block, fr, fc))


@functools.lru_cache(maxsize=2048)          # 1-20KB each
def mrms_tile(t, z, x, y, nx=None):
    """Web-mercator tile of scan t, smooth: bilinear in dBZ between cell centers.
    nx: the NEXRAD frame's rev, drawn over MRMS where it has coverage (the rev only
    keys the cache). A scan that left the ring still serves its cached tiles until they age out of the LRU.
    Paints every grid the tile overlaps; one whose ring lacks the scan while it may still
    come (Hawaii lands apart from CONUS) makes the tile not published yet."""
    with _mrms_lock:
        rings = {d: _mrms[d].get(t) for d in MRMS_GRIDS}
    if all(v is None for v in rings.values()):
        raise NotPublished
    s = (np.arange(FIELD_TILE) + 0.5) / FIELD_TILE
    lat = np.degrees(np.arctan(np.sinh(np.pi * (1 - 2 * (y + s) / 2 ** z))))
    lon = (x + s) / 2 ** z * 360 - 180
    px = np.full((FIELD_TILE, FIELD_TILE), 255, np.uint8)
    for d, g in MRMS_GRIDS.items():
        fr, fc = (g.north - lat) / g.res, (lon - g.west) / g.res
        ri, ci = np.flatnonzero((fr >= 0) & (fr < g.ny)), np.flatnonzero((fc >= 0) & (fc < g.nx))
        if not (len(ri) and len(ci)):
            continue
        strips = rings[d]
        if strips is None:
            if not mrms_gap(t, time.time()):
                raise NotPublished
            continue                        # skipped there: that grid stays uncovered
        rc = fr[ri] - 0.5                   # cell centers sit at +0.5
        block, base = mrms_rows(strips, max(int(np.floor(rc.min())), 0), min(int(np.floor(rc.max())) + 1, g.ny - 1), g.nx)
        dbz, den = mrms_dbz(block, rc - base, fc[ci] - 0.5)
        snow = None
        snow_strips = mrms_snow_near(t, d)
        if snow_strips is not None:         # PrecipFlag at the nearest cell; NEXRAD's class wins where it covers
            sblock, sbase = mrms_rows(snow_strips, max(int(np.floor(rc.min())), 0), min(int(np.floor(rc.max())) + 1, g.ny - 1), g.nx)
            snow = sblock[np.ix_(np.clip(np.rint(rc).astype(np.int64) - sbase, 0, len(sblock) - 1),
                                 np.clip(np.floor(fc[ci]).astype(np.int64), 0, g.nx - 1))] > 0
        if nx is not None and z >= NX_TILE_MINZOOM:   # zoomed out, a tile spans too many NX cells
            got = nx_tile_sample(t, (MRMS_NORTH - lat[ri]) / NX_RES - 0.5, (lon[ci] - MRMS_WEST) / NX_RES - 0.5)
            if got is not None:
                ndbz, nden, cov, nsnow = got
                snow = np.where(nden >= 0.5, nsnow, snow if snow is not None else False)
                both, only = (den >= 0.5) & (nden >= 0.5), (den < 0.5) & (nden >= 0.5)
                dbz = np.where(both, dbz + (ndbz - dbz) * cov, np.where(only, ndbz, dbz))
                den = np.maximum(den, nden)
        if snow is not None:
            snow = snow & (den >= 0.5)
        px[np.ix_(ri, ci)] = mrms_bands(dbz, den, snow)
    return indexed_png(px, TILE_PALETTE)


def mrms_crop_box(w, s, e, n, step=1, d='conus'):
    """Grid cell ranges (r0, r1, c0, c1) and step of a lat/lon box crop, or None
    off the grid. Snapped outward to whole flow texels (MRMS_FLOW_RES * step
    cells) so the flow crop of the same box lines up exactly, clamped to the
    grid rounded out the same way (the page masks the no-coverage padding),
    and the step raised until both sides fit MRMS_CROP_MAX pixels."""
    g = MRMS_GRIDS[d]
    step = max(1, int(step))
    while True:
        u = MRMS_FLOW_RES * step
        out = lambda v, lo, hi: min(max(v, lo), hi) * u
        r0 = out(math.floor((g.north - n) / g.res / u + 1e-6), 0, math.ceil(g.ny / u))
        r1 = out(math.ceil((g.north - s) / g.res / u - 1e-6), 0, math.ceil(g.ny / u))
        c0 = out(math.floor((w - g.west) / g.res / u + 1e-6), 0, math.ceil(g.nx / u))
        c1 = out(math.ceil((e - g.west) / g.res / u - 1e-6), 0, math.ceil(g.nx / u))
        if r1 <= r0 or c1 <= c0:
            return None
        if max(r1 - r0, c1 - c0) <= MRMS_CROP_MAX * step:
            return r0, r1, c0, c1, step
        step += 1


def mrms_crop_bounds(r0, r1, c0, c1, step, d='conus'):
    """X-Crop header: west,south,east,north (outer cell edges, degrees),step,cell (the
    grid's degrees: flow units are its cells; edges are whole flow texels, 0.04° or more)."""
    g = MRMS_GRIDS[d]
    return (f'{g.west + c0 * g.res:.2f},{g.north - r1 * g.res:.2f},'
            f'{g.west + c1 * g.res:.2f},{g.north - r0 * g.res:.2f},{step},{g.res:g}')


def mrms_crop_query(q):
    """(w, s, e, n, step) from a crop query, or None if invalid."""
    try:
        w, s, e, n = (float(q[k][0]) for k in ('w', 's', 'e', 'n'))
        step = int(q.get('step', ['1'])[0])
    except (KeyError, ValueError):
        return None
    if not (-180 <= w < e <= 180 and -90 <= s < n <= 90 and 1 <= step <= 64):
        return None
    return w, s, e, n, step


@functools.lru_cache(maxsize=180)           # a view's loop; ~2-400KB each
def mrms_crop(t, r0, r1, c0, c1, step, d='conus'):
    """RGB PNG, a cell every step, rows north to south: R raw scan values (q: 0 no echo,
    255 no coverage; padding past the grid is no coverage), G 255 where PrecipFlag says
    snow (mrms_snow_near), B 0. ponytail: cached with the type it had; a scan cached before
    its own type landed keeps the one before (at most MRMS_TYPE_AGE old)."""
    g = MRMS_GRIDS[d]
    with _mrms_lock:
        strips = _mrms[d].get(t)
    if strips is None:
        raise NotPublished
    snow_strips = mrms_snow_near(t, d)
    rows, cols = np.arange(r0 + step // 2, r1, step), np.arange(c0 + step // 2, c1, step)
    ri, ci = np.flatnonzero(rows < g.ny), np.flatnonzero(cols < g.nx)
    px = np.full((len(rows), len(cols)), 255, np.uint8)
    snow = np.zeros_like(px)
    if len(ri) and len(ci):
        block, base = mrms_rows(strips, rows[ri[0]], rows[ri[-1]], g.nx)
        px[np.ix_(ri, ci)] = block[np.ix_(rows[ri] - base, cols[ci])]
        if snow_strips is not None:
            block, base = mrms_rows(snow_strips, rows[ri[0]], rows[ri[-1]], g.nx)
            snow[np.ix_(ri, ci)] = block[np.ix_(rows[ri] - base, cols[ci])] * np.uint8(255)
    return raw_png(np.dstack([px, snow, np.zeros_like(px)]))


@functools.lru_cache(maxsize=180)
def mrms_flow_crop(t, r0, r1, c0, c1, step, mean, d='conus'):
    """RGB PNG of scan t's motion (mean: the nowcast's) over the crop box, one
    texel per MRMS_FLOW_RES x MRMS_FLOW_RES crop pixels: R x, G y as flow units + 128,
    B scan t's data age."""
    g = MRMS_GRIDS[d]
    if mean:
        field = mrms_mean_flow(t, d)
    else:
        # The oldest scans have no partner 10 minutes back: the nearest scan's motion stands in
        near = sorted((abs(s - t), s) for s in mrms_times(d) if abs(s - t) <= MRMS_FLOW_SPAN)
        field = next((f for _, s in near if (f := mrms_flow_field(s, d)) is not None), None)
    if field is None:
        raise NotPublished
    f = mrms_flow_array(field, d)
    u = MRMS_FLOW_RES
    rows = np.minimum(np.arange(r0 // u + step // 2, r1 // u, step), g.flow_ny - 1)
    cols = np.minimum(np.arange(c0 // u + step // 2, c1 // u, step), g.flow_nx - 1)
    v = f[np.ix_(rows, cols)].astype(np.int16) + 128
    with _mrms_lock:
        small = _mrms_small[d].get(t)
    age = mrms_age_view(mrms_age(t, d), mrms_small_image(small, d)) if small else np.zeros((g.flow_ny, g.flow_nx), np.uint8)
    return raw_png(np.dstack([v, age[np.ix_(rows, cols)]]).astype(np.uint8))


# ============ NEXRAD composite (WSR-88D Level III, 250 m) ============
# Each radar's lowest scan (0.5°) from the public unidata-nexrad-level3 bucket:
# N0B reflectivity (0.5° x 250 m), N0C correlation coefficient and N0H
# hydrometeor class (1° x 250 m) under the same key suffix, ~80 s after the
# scan, a scan every 4-6 minutes. RAM only, like MRMS. Each scan is cleaned on
# its polar grid (low CC or classed biological/clutter is not precipitation),
# then mapped onto a 0.0025° lat/lon lattice nested 4:1 in MRMS CONUS's (same
# origin; Hawaii's 0.005° grid nests 2:1, at negative columns), where overlapping
# radars blend by beam height. A frame every
# MRMS_STEP (the MRMS scan times) moves each radar's nearest scan to the frame
# time along the MRMS motion, so a frame is one moment rather than radars
# caught 0-5 minutes apart. The NYC radars are always on; others follow the
# views pages ask crops for, up to NX_CAP, and drop after NX_IDLE.
NX_URL = os.environ.get('NEXRAD_URL', 'https://unidata-nexrad-level3.s3.amazonaws.com')
# CONUS and Hawaii WSR-88Ds: id:lat:lon:height (feet above sea level), from the products' own headers
NX_SITES = {s: (float(la), float(lo), float(h) * 0.3048) for s, la, lo, h in (e.split(':') for e in '''
    ABR:45.456:-98.413:1383 ABX:35.150:-106.824:5951 AKQ:36.984:-77.008:254 AMA:35.233:-101.709:3703 AMX:25.611:-80.413:111 APX:44.906:-84.720:1561
    ARX:43.823:-91.191:1357 ATX:48.195:-122.496:642 BBX:39.496:-121.632:221 BGM:42.200:-75.985:1703 BHX:40.499:-124.292:2516 BIS:46.771:-100.760:1755
    BLX:45.854:-108.607:3703 BMX:33.172:-86.770:759 BOX:41.956:-71.137:231 BRO:25.916:-97.419:87 BUF:42.949:-78.737:790 BYX:24.597:-81.703:89
    CAE:33.949:-81.119:344 CBW:46.039:-67.806:859 CBX:43.490:-116.236:3171 CCX:40.923:-78.004:2486 CLE:41.413:-81.860:860 CLX:32.655:-81.042:228
    CRP:27.784:-97.511:142 CXX:44.511:-73.166:431 CYS:41.152:-104.806:6192 DAX:38.501:-121.678:144 DDC:37.761:-99.969:2671 DFX:29.273:-100.280:1196
    DGX:32.280:-89.984:609 DIX:39.947:-74.411:230 DLH:46.837:-92.210:1542 DMX:41.731:-93.723:1094 DOX:38.826:-75.440:163 DTX:42.700:-83.472:1216
    DVN:41.612:-90.581:851 DYX:32.538:-99.254:1581 EAX:38.810:-94.264:1092 EMX:31.894:-110.630:5319 ENX:42.586:-74.064:1934 EOX:31.460:-85.459:537
    EPZ:31.873:-106.698:4218 ESX:35.701:-114.891:4948 EVX:30.565:-85.922:222 EWX:29.704:-98.029:766 EYX:35.098:-117.561:2873 FCX:37.024:-80.274:2965
    FDR:34.362:-98.977:1315 FDX:34.634:-103.619:4698 FFC:33.363:-84.566:972 FSD:43.588:-96.729:1495 FSX:34.574:-111.198:7514 FTG:39.786:-104.546:5610
    FWS:32.573:-97.303:776 GGW:48.206:-106.625:2384 GJX:39.062:-108.214:10100 GLD:39.367:-101.700:3717 GRB:44.499:-88.111:822 GRK:30.722:-97.383:602
    GRR:42.894:-85.545:875 GSP:34.883:-82.220:1068 GWX:33.897:-88.329:589 GYX:43.891:-70.256:473 HDC:30.519:-90.407:157 HDX:33.077:-106.120:4270
    HGX:29.472:-95.079:115 HNX:36.314:-119.632:340 HPX:36.737:-87.285:613 HTX:34.931:-86.084:1859 ICT:37.654:-97.443:1400 ICX:37.591:-112.862:10756
    ILN:39.420:-83.822:1170 ILX:40.150:-89.337:730 IND:39.708:-86.280:887 INX:36.175:-95.564:749 IWA:33.289:-111.670:1426 IWX:41.359:-85.700:1055
    JAX:30.485:-81.702:159 JGX:32.675:-83.351:618 JKL:37.591:-83.313:1461 LBB:33.654:-101.814:3378 LCH:30.125:-93.216:136 LGX:47.116:-124.107:366
    LNX:41.958:-100.576:3112 LOT:41.604:-88.085:760 LRX:40.740:-116.803:6895 LSX:38.699:-90.683:721 LTX:33.989:-78.429:145 LVX:37.975:-85.944:833
    LWX:38.976:-77.487:404 LZK:34.836:-92.262:649 MAF:31.943:-102.189:2961 MAX:42.081:-122.717:7561 MBX:48.393:-100.864:1590 MHX:34.776:-76.876:144
    MKX:42.968:-88.551:1022 MLB:28.113:-80.654:149 MOB:30.679:-88.240:289 MPX:44.849:-93.565:1101 MQT:46.531:-87.548:1525 MRX:36.168:-83.402:1434
    MSX:47.041:-113.986:7978 MTX:41.263:-112.448:6593 MUX:37.155:-121.898:3550 MVX:47.528:-97.325:1083 MXX:32.537:-85.790:560 NKX:32.919:-117.041:1052
    NQA:35.345:-89.873:435 OAX:41.320:-96.367:1262 OHX:36.247:-86.563:676 OKX:40.865:-72.864:198 OTX:47.681:-117.626:2449 PAH:37.068:-88.772:505
    PBZ:40.532:-80.218:1266 PDT:45.691:-118.853:1580 POE:31.155:-92.976:472 PUX:38.460:-104.181:5363 RAX:35.665:-78.490:461 RGX:39.754:-119.462:8396
    RIW:43.066:-108.477:5633 RLX:38.311:-81.723:1212 RTX:45.715:-122.965:1728 SFX:43.106:-112.686:4539 SGF:37.235:-93.400:1375 SHV:32.451:-93.841:386
    SJT:31.371:-100.492:2004 SOX:33.818:-117.636:3105 SRX:35.290:-94.362:737 TBW:27.705:-82.402:122 TFX:47.460:-111.385:3804 TLH:30.398:-84.329:176
    TLX:35.333:-97.278:1277 TWX:38.997:-96.232:1415 TYX:43.756:-75.680:1960 UDX:44.125:-102.830:3194 UEX:40.321:-98.442:2057 VAX:30.890:-83.002:330
    VBX:34.839:-120.398:1354 VNX:36.741:-98.128:1258 VTX:34.412:-119.179:2807 VWX:38.260:-87.724:625 YUX:32.495:-114.656:239
    HKI:21.894:-159.552:340 HKM:20.125:-155.778:3965 HMO:21.133:-157.180:1444 HWA:19.095:-155.569:1461
'''.split())}
NX_DEFAULT = ('OKX', 'DIX', 'ENX', 'BGM', 'BOX', 'DOX')   # within ~275 km of NYC: never idle out
NX_CAP = 12                                 # active radars at most (CPU/RAM bound)
NX_VIEW = 6                                 # radars one view activates, nearest its center first
NX_IDLE = 1800                              # an on-demand radar nobody has viewed this long drops
NX_POLL = 30                                # seconds between bucket listings
NX_RES = 0.0025                             # degrees per cell; MRMS cell = NX_SUB x NX_SUB cells
NX_SUB = 4
NX_BLOCK = 400                              # frames are stored in 1° blocks (NX_BLOCK cells square)
NX_GATE = 250.0                             # m, Level III gate spacing
NX_RANGE = 230e3                            # m: past this the 0.5° beam is ~5 km up
NX_FADE = 30e3                              # coverage ramps in over the outer 30 km (MRMS shows through)
NX_SMOOTH = 1.0                             # cells: Gaussian sigma on the composite (gate noise), 0 for raw gates
NX_FILL_W = 1e-30                           # MRMS's weight in the blend: only where no radar here has data
NX_BEAM_H = 400.0                           # m: overlap weight exp(-beam height / this) - the lowest beam wins, seams blend
NX_CLASS_H = 2000.0                         # m above the radar: higher beams are above the melting layer in warm air, no type
NX_MAX_AGE = 600                            # a radar's scan further than this from a frame is not used in it
NX_KEEP = MRMS_FRAMES * MRMS_STEP + 1200    # scans kept (frames rebuild when a nearer scan or a new radar arrives)
NX_LAG = 60                                 # frame T exists from T + NX_LAG, like the MRMS scan
NX_ASIDE = 180                              # N0C/N0H not up this long after N0B: clean without them
NX_CROP_MAX = 2048
NX_TILE_MINZOOM = 6                         # raster tiles carry NEXRAD from here (radar-gl NX_MINZOOM)
NX_HOLD = 5 * NX_POLL                       # a radar viewed this recently is never evicted for another view
NX_MAXZOOM = 11                             # raster fallback tiles (the GPU layer samples crops to ~z13)
# QC: echo under NX_QC_DBZ with (smoothed) CC under NX_QC_CC, or classed biological
# or clutter, is removed; stronger echo always stays (hail and melting snow have low CC).
# Weak echo with no CC at all (below the CC SNR threshold) must be NX_QC_BARE dBZ to stay.
NX_QC_DBZ = 40.0
NX_QC_CC = 0.85
NX_QC_BARE = 15.0
NX_SPECKLE = 7                              # echo gates in the 5x5 around a gate for it to stay
NX_RAINING, NX_RAINING_BOX = 0.3, (31, 31)  # precipitation around a removed gate (gates x radials): it is unknown, not clear
NX_NEAR = 12                                # gates (3 km) around the radar with no usable data: the neighbors fill them
NX_BLOCKED_DB = 5.0                         # a radial this much weaker than its neighbors is blocked
NX_GAP = 4.0                                # degrees: nx_grid bridges a gap in the radials up to this (OKX blockage: 5-6 radials, a 3-3.5° gap)
NX_BI, NX_GC = 10, 20                       # N0H class codes: biological, ground clutter/AP
NX_SNOW, NX_MIX = (30, 40), (50,)           # ice crystals, dry snow; wet snow
NX_KEY_RE = re.compile(r'<Key>([A-Z]{3})_N0B_(\d{4}_\d\d_\d\d_\d\d_\d\d_\d\d)</Key>')
EARTH_R, EARTH_K = 6371e3, 4 / 3            # effective earth radius model for the beam
_nx_active = {s: math.inf for s in NX_DEFAULT}   # site -> last viewed (epoch); defaults never idle out
_nx_scans = {}                              # site -> {scan epoch: zlib uint16 site grid (q | class << 8)}
_nx_last = {}                               # site -> newest key suffix ingested
_nx_frames = {}                             # frame epoch -> {'blocks': {(br, bc): zlib}, 'sig': {...}, 'rev': int, 'snow': bool}
_nx_rev = [int(time.time())]                # revs never repeat across restarts (crop URLs are cached by rev)
_nx_lock = threading.Lock()
_nx_build_lock = threading.Lock()           # one ingest/build pass at a time
_nx_wake = threading.Event()                # a new radar was activated: poll now


def nx_decode(raw):
    """A Level III radial product (packet 16, bzip2 symbology): code, radar lat/lon,
    height (m), scan epoch, elevation, the threshold halfwords' bytes, radial start
    azimuths and widths (degrees) and data levels (radials, bins) uint8."""
    i = raw.index(b'\r\r\n', raw.index(b'\r\r\n') + 3) + 3   # past the WMO and AWIPS header lines
    hw = lambda k, f='>h': struct.unpack_from(f, raw, i + 18 + 2 * (k - 10))[0]   # description block halfword (ICD numbering)
    sym = raw[i + 120:]
    if hw(51) == 1:
        sym = bz2.decompress(sym)
    packet, _, nbins, _, _, _, nrad = struct.unpack_from('>7h', sym, 16)
    if packet != 16:
        raise ValueError(f'packet {packet}, not digital radial data')
    az, width = np.empty(nrad, np.float32), np.empty(nrad, np.float32)
    data = np.zeros((nrad, nbins), np.uint8)
    o = 30
    for r in range(nrad):
        nb, a, d = struct.unpack_from('>hhh', sym, o)
        az[r], width[r] = a / 10, d / 10
        n = min(nb, nbins)
        data[r, :n] = np.frombuffer(sym, np.uint8, n, o + 6)
        o += 6 + nb + (nb & 1)
    return {'code': hw(16), 'lat': hw(11, '>i') / 1000, 'lon': hw(13, '>i') / 1000, 'height': hw(15) * 0.3048,
            't': (hw(21) - 1) * 86400 + hw(22, '>i'), 'elev': hw(30) / 10,
            'thr': raw[i + 60:i + 92], 'az': az, 'width': width, 'data': data}


def nx_radials(p):
    """Radial index of each 0.1° of azimuth (3600) in product p: its radials start
    anywhere and are not all the same width (1° products run 0.9-1.1)."""
    lut = np.zeros(3600, np.int32)
    for r in np.argsort(p['width'])[::-1]:  # narrow radials last, so none is swallowed by a wide neighbor
        a0 = int(round(p['az'][r] * 10))
        lut[np.arange(a0, a0 + max(int(round(p['width'][r] * 10)), 1)) % 3600] = r
    return lut


def nx_q_levels(b):
    """N0B data level -> q (MRMS quantization: (dBZ + 32) * 2, 0 no echo); levels 0-1 are below threshold / range folded."""
    lo, inc = struct.unpack('>hh', b['thr'][:4])
    n = np.arange(256)
    q = np.clip(np.rint((lo / 10 + (n - 2) * inc / 10 + 32) * 2), 1, 254)
    return np.where(n >= 2, q, 0).astype(np.uint8)


def nx_cc_levels(c):
    """N0C data level -> correlation coefficient, NaN below threshold / range folded."""
    scale, offset = struct.unpack('>ff', c['thr'][:8])
    n = np.arange(256, dtype=np.float32)
    return np.where(n >= 2, (n - offset) / scale, np.nan).astype(np.float32)


def nx_beam(r, elev):
    """Beam center height above the radar (m) and ground distance (m) at slant range r, 4/3 earth."""
    re, th = EARTH_R * EARTH_K, np.radians(elev)
    h = np.sqrt(r * r + re * re + 2 * r * re * np.sin(th)) - re
    return h, re * np.arcsin(r * np.cos(th) / (re + h))


def nx_clean(b, c=None, h=None):
    """Cleaned reflectivity q and precip class (0 rain, 1 snow, 2 mix) on N0B's polar
    grid out to NX_RANGE, and the radials to keep (blocked ones dropped: nx_grid bridges
    a narrow gap from the radials either side, a wide one is left to other radars; left
    as unknown, it filled from far radars' higher beams, a bright stripe in stratiform).
    c, h: N0C and N0H of the same scan, when there are any."""
    gates = int(NX_RANGE // NX_GATE)
    q = nx_q_levels(b)[b['data'][:, :gates]]
    q = np.pad(q, ((0, 0), (0, gates - q.shape[1])))
    at = np.floor((b['az'] + b['width'] / 2) * 10).astype(np.int64) % 3600   # N0B radial centers, 0.1°

    def on_b(p, fill):                      # a 1° product's radials under N0B's
        d = p['data'][nx_radials(p)[at], :gates]
        return np.pad(d, ((0, 0), (0, gates - d.shape[1])), constant_values=fill)
    echo = q > 0
    dbz = q * np.float32(0.5) - 32
    weak = echo & (dbz < NX_QC_DBZ)
    bad = np.zeros_like(echo)
    if c is not None:
        cc = nx_cc_levels(c)[on_b(c, 0)]
        known = ~np.isnan(cc)
        # 3x3 mean of the known CC: single noisy gates at storm edges must not punch holes
        n = cv2.blur(known.astype(np.float32), (3, 3))
        cc_s = cv2.blur(np.where(known, cc, 0).astype(np.float32), (3, 3)) / np.maximum(n, 1e-6)
        bad |= weak & (n > 0) & (cc_s < NX_QC_CC)
        bad |= echo & (n == 0) & (dbz < NX_QC_BARE)
    cls = np.zeros(q.shape, np.uint8)
    if h is not None:
        hc = on_b(h, 0)
        bad |= weak & ((hc == NX_BI) | (hc == NX_GC))
        cls[np.isin(hc, NX_SNOW)] = 1
        cls[np.isin(hc, NX_MIX)] = 2
        # beyond this height the class is aloft, not what reaches the ground
        cls[:, nx_beam((np.arange(gates) + 0.5) * NX_GATE, b['elev'])[0] > NX_CLASS_H] = 0
    # Removed echo where it is raining around (clutter, birds in rain: a hole the filter
    # punched) is unknown, not clear: other radars, or MRMS, fill it. Removed echo out in
    # clear air (birds, insects) is clear.
    q[:, :NX_NEAR] = 0                      # the radar's own first gates: clutter-filtered, never data
    ok = ~bad
    ok[:, :NX_NEAR] = False
    met = (echo & ok).astype(np.float32)
    # precipitation makes up NX_RAINING of the usable gates around, and a third of that of all of them
    around = cv2.boxFilter(met, -1, NX_RAINING_BOX)
    raining = (around >= NX_RAINING * cv2.boxFilter(ok.astype(np.float32), -1, NX_RAINING_BOX)) & (around >= NX_RAINING / 3)
    q[bad] = np.where(raining, 255, 0)[bad]
    q[:, :NX_NEAR] = 255
    # speckle: lone gates and thin sprays in clear air are noise, not precipitation
    some = (q > 0).astype(np.float32)       # echo or unknown
    q[(q < 255) & (cv2.boxFilter(some, -1, (5, 5), normalize=False) < NX_SPECKLE)] = 0
    cls[(q == 0) | (q == 255)] = 0
    return q, cls, ~nx_blocked(q, b['az'] + b['width'] / 2)


def nx_blocked(q, az):
    """Radials a beam blockage (a tower, a ridge) leaves NX_BLOCKED_DB weaker than the
    radials around them, judged on their echo from 5-100 km: other radars fill them."""
    # ponytail: judged per scan, so a scan with no echo in 5-100 km flags nothing and a lone shower
    # there reads weak until the next one; a sticky per-site set of blocked azimuths if that shows
    echo = (q > 0) & (q < 255)
    band = slice(20, 400)
    d = np.where(echo[:, band], q[:, band] * np.float32(0.5) - 32, 0)
    n = echo[:, band].sum(1)
    mean = np.where(n >= 40, d.sum(1) / np.maximum(n, 1), np.nan)
    order = np.argsort(az)
    m = mean[order]
    k = len(m)
    w = max(1, round(k / 120))              # neighbors 2-6° each side: a blockage is 1-2° wide
    offs = np.array([j for j in range(-2 * w, 2 * w + 1) if abs(j) > w // 2])
    near = m[(np.arange(k)[:, None] + offs) % k]
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', RuntimeWarning)   # radials with no echo around them: NaN, not blocked
        ref = np.nanmedian(near, 1)
    blocked = np.zeros(len(q), bool)
    blocked[order] = (ref - m) > NX_BLOCKED_DB
    return blocked


def nx_box(site):
    """(r0, r1, c0, c1) NX lattice cells covering a radar's range, snapped to MRMS cells."""
    lat, lon, _ = NX_SITES[site]
    dlat = NX_RANGE / (EARTH_R * math.pi / 180) + 0.01
    dlon = dlat / math.cos(math.radians(abs(lat) + dlat))
    snap = lambda v, up: (math.ceil(v / NX_SUB) if up else math.floor(v / NX_SUB)) * NX_SUB
    return (snap((MRMS_NORTH - lat - dlat) / NX_RES, False), snap((MRMS_NORTH - lat + dlat) / NX_RES, True),
            snap((lon - dlon - MRMS_WEST) / NX_RES, False), snap((lon + dlon - MRMS_WEST) / NX_RES, True))


def nx_polar_coords(site, lat, lon):
    """Ground distance (m) and azimuth (degrees) from a radar to lat/lon (float32,
    broadcast: a column of latitudes and a row of longitudes make the full grid)."""
    la0, lo0, _ = NX_SITES[site]
    p0, p1 = math.radians(la0), np.radians(lat).astype(np.float32)
    dl = np.radians(lon - lo0).astype(np.float32)
    sp, cp, cd = np.sin(p1), np.cos(p1), np.cos(dl)
    cosc = np.clip(math.sin(p0) * sp + math.cos(p0) * cp * cd, -1, 1)
    az = np.degrees(np.arctan2(np.sin(dl) * cp, math.cos(p0) * sp - math.sin(p0) * cp * cd))
    return np.float32(EARTH_R) * np.arccos(cosc), az % 360


def nx_grid(site, centers, elev, v):
    """A cleaned polar scan v (radials, gates; uint16 q | class << 8) on the radar's box
    of the NX lattice, 255 past range: bilinear in dBZ between the nearest two radials
    and gates (no echo as -32, unknown left out, as the tiles do), so gate edges (800 m
    across at 100 km) do not show as steps; class from the nearest gate.
    centers: the radials' center azimuths (degrees)."""
    r0, r1, c0, c1 = nx_box(site)
    lat = (MRMS_NORTH - (np.arange(r0, r1) + 0.5) * NX_RES)[:, None]
    lon = (MRMS_WEST + (np.arange(c0, c1) + 0.5) * NX_RES)[None, :]
    s, az = nx_polar_coords(site, lat, lon)
    gates = v.shape[1]
    ground = nx_beam((np.arange(gates) + 0.5) * NX_GATE, elev)[1].astype(np.float32)
    g = np.interp(s, ground, np.arange(gates, dtype=np.float32)).astype(np.float32)   # fractional gate
    inside = s < ground[-1] + NX_GATE / 2
    order = np.argsort(centers)
    j = np.searchsorted(centers[order], az)
    i0, i1 = order[(j - 1) % len(order)], order[j % len(order)]
    span = (centers[i1] - centers[i0]) % 360
    fa = (((az - centers[i0]) % 360) / np.maximum(span, 1e-6)).astype(np.float32)
    g0 = np.clip(np.floor(g).astype(np.int32), 0, gates - 1)
    g1 = np.minimum(g0 + 1, gates - 1)
    fg = np.clip(g - g0, 0, 1)
    q = (v & 255).astype(np.uint8)
    dbz = np.where(q == 0, -32, q * np.float32(0.5) - 32).astype(np.float32)
    ok = (q != 255).astype(np.float32)
    num = np.zeros(s.shape, np.float32)
    den = np.zeros(s.shape, np.float32)
    for rad, wa in ((i0, 1 - fa), (i1, fa)):
        for gate, wg in ((g0, 1 - fg), (g1, fg)):
            w = wa * wg * ok[rad, gate]
            num += w * dbz[rad, gate]
            den += w
    out = np.clip(np.rint((num / np.maximum(den, 1e-6) + 32) * 2), 0, 254).astype(np.uint16)
    out |= v[np.where(fa < 0.5, i0, i1), np.where(fg < 0.5, g0, g1)] & 0xFF00   # class of the nearest gate
    # a gap in the radials (a sector the scan lacks) is not bridged
    return np.where(inside & (den >= 0.5) & (span < NX_GAP), out, 255).astype(np.uint16)


def nx_suffix(t):
    return time.strftime('%Y_%m_%d_%H_%M_%S', time.gmtime(t))


def nx_get(key):
    """Object bytes, None if the bucket has no such key (yet)."""
    try:
        return http_get(f'{NX_URL}/{key}')
    except urllib.error.HTTPError as err:
        if err.code in (403, 404):
            return None
        raise


def nx_ingest(site, suffix, now):
    """One scan: fetch N0B/N0C/N0H, clean, keep the polar result. False while the
    CC/class products are not up yet (and the scan is young enough to wait for them)."""
    t = calendar.timegm(time.strptime(suffix, '%Y_%m_%d_%H_%M_%S'))
    t0 = time.time()
    raw = {p: nx_get(f'{site}_{p}_{suffix}') for p in ('N0B', 'N0C', 'N0H')}
    if raw['N0B'] is None:
        return True                         # listed, then gone: nothing to wait for
    if None in raw.values() and now - t < NX_ASIDE:
        return False
    t1 = time.time()
    b, c, h = (nx_decode(raw[p]) if raw[p] else None for p in ('N0B', 'N0C', 'N0H'))
    q, cls, keep = nx_clean(b, c, h)
    q, cls = np.ascontiguousarray(q[keep]), np.ascontiguousarray(cls[keep])
    scan = (b['elev'], ((b['az'] + b['width'] / 2) % 360)[keep], zlib.compress(q.tobytes(), 1),
            zlib.compress(cls.tobytes(), 1) if cls.any() else None, q.shape)
    with _nx_lock:
        if site in _nx_active:
            _nx_scans.setdefault(site, {})[t] = scan
    print(f'[NEXRAD] {site} {time.strftime("%H:%M:%SZ", time.gmtime(t))} +{now - t:.0f}s: fetch {t1 - t0:.2f}s '
          f'clean {time.time() - t1:.2f}s {sum(len(v) for v in raw.values() if v) // 1024}KB'
          + ('' if c and h else ' (no CC/class)'), flush=True)
    return True


def nx_site_grid(site, t):
    """A stored scan on the site's box: uint16 q | class << 8 (see nx_grid)."""
    with _nx_lock:
        elev, centers, zq, zc, shape = _nx_scans[site][t]
    v = np.frombuffer(zlib.decompress(zq), np.uint8).reshape(shape).astype(np.uint16)
    if zc is not None:
        v |= np.frombuffer(zlib.decompress(zc), np.uint8).reshape(shape).astype(np.uint16) << 8
    return nx_grid(site, centers, elev, v), elev


def nx_blocks(site):
    r0, r1, c0, c1 = nx_box(site)
    return {(br, bc) for br in range(r0 // NX_BLOCK, (r1 - 1) // NX_BLOCK + 1)
            for bc in range(c0 // NX_BLOCK, (c1 - 1) // NX_BLOCK + 1)}


def nx_nearest(times, T):
    """The scan time nearest T within NX_MAX_AGE (a later one wins a tie), or None."""
    best = min(times, key=lambda s: (abs(s - T), -s), default=None)
    return best if best is not None and abs(best - T) <= NX_MAX_AGE else None


def nx_flow_at(T, d='conus'):
    """(scan time, int8 field) of the MRMS motion nearest T within MRMS_FLOW_SPAN, or (None, None)."""
    for _, s in sorted((abs(s - T), s) for s in mrms_times(d) if abs(s - T) <= MRMS_FLOW_SPAN):
        with _mrms_lock:
            f = _mrms_flow[d].get(s)
        if f is not None:
            return s, mrms_flow_array(f, d)
    return None, None


def nx_origin(d):
    """Grid d on the NX lattice: the NX row and column of its corner, and NX cells per grid cell."""
    g = MRMS_GRIDS[d]
    return round((MRMS_NORTH - g.north) / NX_RES), round((g.west - MRMS_WEST) / NX_RES), round(g.res / NX_RES)


def nx_domain(br, bc):
    """The MRMS grid under a block (its center), or None."""
    return mrms_domain_at(MRMS_NORTH - (br + 0.5) * NX_BLOCK * NX_RES, MRMS_WEST + (bc + 0.5) * NX_BLOCK * NX_RES)


def nx_block_flow(f, br, bc, pad=0, d='conus'):
    """Motion at each cell of a block (and pad cells around it) in NX cells per second
    (x east, y south), bilinear in grid d's MRMS field."""
    r_off, c_off, sub = nx_origin(d)
    u = sub * MRMS_FLOW_RES                 # NX cells per flow texel
    y = ((br * NX_BLOCK - r_off + np.arange(-pad, NX_BLOCK + pad) + 0.5) / u - 0.5).astype(np.float32)
    x = ((bc * NX_BLOCK - c_off + np.arange(-pad, NX_BLOCK + pad) + 0.5) / u - 0.5).astype(np.float32)
    mx, my = np.meshgrid(x, y)
    v = cv2.remap(f.astype(np.float32), mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    return v * np.float32(sub / MRMS_FLOW_SCALE / MRMS_STEP)


_nx_beam_table = np.arange(0, NX_RANGE + 20e3, 500.0)


def nx_weight(site, elev, br, bc, pad=0):
    """Blend weight exp(-beam height / NX_BEAM_H) x range ramp, and the ramp, per MRMS
    cell (1/NX_SUB res) of a block and pad MRMS cells around it."""
    n = NX_BLOCK // NX_SUB
    lat = MRMS_NORTH - (br * n + np.arange(-pad, n + pad) + 0.5) * MRMS_RES
    lon = MRMS_WEST + (bc * n + np.arange(-pad, n + pad) + 0.5) * MRMS_RES
    s, _ = nx_polar_coords(site, lat[:, None], lon[None, :])
    h, ground = nx_beam(_nx_beam_table, elev)
    height = np.interp(s, ground, h) + NX_SITES[site][2]   # above sea level: radars on hills see the same air higher
    ramp = np.clip((NX_RANGE - s) / NX_FADE, 0, 1).astype(np.float32)
    return (np.exp(-height / NX_BEAM_H) * ramp).astype(np.float32), ramp


def nx_mrms_block(T, br, bc, pad, d='conus'):
    """Grid d's MRMS scan T under a block (and pad NX cells around it) in dBZ, bilinear, no echo
    and no coverage as -32; None if the ring does not have it."""
    g = MRMS_GRIDS[d]
    with _mrms_lock:
        strips = _mrms[d].get(T)
    if strips is None:
        return None
    r_off, c_off, sub = nx_origin(d)
    n, m = NX_BLOCK // sub, pad // sub + 1
    r0, c0 = (br * NX_BLOCK - r_off) // sub - m, (bc * NX_BLOCK - c_off) // sub - m
    cells = np.full((n + 2 * m, n + 2 * m), 0, np.uint8)
    rr, cc = np.arange(r0, r0 + n + 2 * m), np.arange(c0, c0 + n + 2 * m)
    ri, ci = np.flatnonzero((rr >= 0) & (rr < g.ny)), np.flatnonzero((cc >= 0) & (cc < g.nx))
    if len(ri) and len(ci):
        rows, base = mrms_rows(strips, rr[ri[0]], rr[ri[-1]], g.nx)
        cells[np.ix_(ri, ci)] = rows[np.ix_(rr[ri] - base, cc[ci])]
    dbz = np.where((cells == 0) | (cells == 255), -32, cells * np.float32(0.5) - 32).astype(np.float32)
    # NX cell centers in grid cell units, relative to the first fetched cell's center
    at = ((np.arange(-pad, NX_BLOCK + pad) + 0.5) / sub - 0.5 + m).astype(np.float32)
    mx, my = np.meshgrid(at, at)
    return cv2.remap(dbz, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)


def nx_block(br, bc, parts, f, fill=None, d='conus'):
    """One composite block: parts [(site, seconds from scan to frame, site grid, elevation)],
    f the MRMS motion (or None), fill the MRMS scan of the frame's time (nx_mrms_block) for
    cells in range no radar here has (a blocked beam, clutter in rain). zlib of q
    (NX_BLOCK^2), class (NX_BLOCK^2) and coverage (0-255 per MRMS cell: how far inside
    the present radars' range), and whether it has snow. Built NX_SUB cells wider on
    each side so the smoothing reads across block edges."""
    n, p = NX_BLOCK // NX_SUB, NX_SUB
    size = NX_BLOCK + 2 * p
    num = np.zeros((size, size), np.float32)
    den, best = np.zeros_like(num), np.zeros_like(num)
    cls = np.zeros((size, size), np.uint8)
    cov = np.zeros((n, n), np.float32)
    motion = nx_block_flow(f, br, bc, p, d) if f is not None else None
    reach = ()                              # max range ramp: > 0 in some present radar's range
    for site, dt, grid, elev in parts:
        r0, _, c0, _ = nx_box(site)
        mx, my = np.meshgrid(np.arange(-p, NX_BLOCK + p, dtype=np.float32) + (bc * NX_BLOCK - c0),
                             np.arange(-p, NX_BLOCK + p, dtype=np.float32) + (br * NX_BLOCK - r0))
        if motion is not None and dt:       # the echo at p at the frame time was at p - v dt at the scan
            mx -= motion[..., 0] * dt
            my -= motion[..., 1] * dt
        v = cv2.remap(grid, mx, my, cv2.INTER_NEAREST, borderMode=cv2.BORDER_CONSTANT, borderValue=255)
        w1, ramp = nx_weight(site, elev, br, bc, 1)
        has = v != 255
        w = np.where(has, cv2.resize(w1, (size, size), interpolation=cv2.INTER_LINEAR), 0)
        q = (v & 255).astype(np.float32)
        num += w * np.where(q > 0, q * np.float32(0.5) - 32, -32)   # no echo blends as -32 dBZ, like the tiles
        den += w
        top = w > best
        best[top] = w[top]
        cls[top] = (v >> 8)[top]
        cov = np.maximum(cov, ramp[1:-1, 1:-1])
        reach = np.maximum(reach, cv2.resize(ramp, (size, size), interpolation=cv2.INTER_LINEAR)) if len(reach) else \
            cv2.resize(ramp, (size, size), interpolation=cv2.INTER_LINEAR)
    if fill is not None and len(reach):     # MRMS where in range but nothing here: a vanishing weight, so it only fills
        gap = (reach > 0).astype(np.float32) * np.float32(NX_FILL_W)
        num += gap * fill
        den += gap
    # Gate noise (~1 dB a gate) mottles 5 dBZ bands at street zoom: a light blur, normalized
    # by the weights so uncovered cells and the radars' blend stay out of it
    if NX_SMOOTH:
        dbz = cv2.GaussianBlur(num, (0, 0), NX_SMOOTH) / np.maximum(cv2.GaussianBlur(den, (0, 0), NX_SMOOTH), 1e-30)
    else:
        dbz = num / np.maximum(den, 1e-30)
    q = np.where(den > 0, np.clip(np.rint((dbz + 32) * 2), 0, 254), 255).astype(np.uint8)[p:-p, p:-p]
    cls = cls[p:-p, p:-p]
    cls[(q == 0) | (q == 255)] = 0
    return zlib.compress(q.tobytes() + cls.tobytes() + np.rint(cov * 255).astype(np.uint8).tobytes(), 6), bool((cls == 1).any())


def nx_block_arrays(z):
    """q, class (NX_BLOCK square) and coverage (MRMS cells) of a stored block."""
    b, n = NX_BLOCK * NX_BLOCK, NX_BLOCK // NX_SUB
    a = np.frombuffer(zlib.decompress(z), np.uint8)
    return a[:b].reshape(NX_BLOCK, NX_BLOCK), a[b:2 * b].reshape(NX_BLOCK, NX_BLOCK), a[2 * b:].reshape(n, n)


def nx_frame_times(now):
    newest = int(now - NX_LAG) // MRMS_STEP * MRMS_STEP
    return list(range(newest - (MRMS_FRAMES - 1) * MRMS_STEP, newest + 1, MRMS_STEP))


def nx_update(now):
    """(Re)build every frame block whose inputs changed: which radars, which of their
    scans, which motion. Returns how many blocks were built."""
    times = nx_frame_times(now)
    with _nx_lock:
        for T in [T for T in _nx_frames if T < times[0]]:
            del _nx_frames[T]
        scans = {s: sorted(v) for s, v in _nx_scans.items() if v}
    cover = {}
    for s in scans:
        for blk in nx_blocks(s):
            cover.setdefault(blk, []).append(s)
    grids, built, t0 = {}, 0, time.time()
    doms = {blk: nx_domain(*blk) for blk in cover}   # the MRMS grid each block blends over (motion, fill)
    for T in times:
        flows = {d: nx_flow_at(T, d) for d in MRMS_GRIDS}
        use = {s: nx_nearest(v, T) for s, v in scans.items()}
        with _nx_lock:
            frame = _nx_frames.get(T) or {'blocks': {}, 'sig': {}, 'snow': {}, 'rev': 0}
        with _mrms_lock:
            has_mrms = {d: T in _mrms[d] for d in MRMS_GRIDS}
        sigs = {blk: (tuple((s, use[s]) for s in sorted(sites) if use[s] is not None),
                      flows[doms[blk]][0] if doms[blk] else None, bool(doms[blk]) and has_mrms[doms[blk]])
                for blk, sites in cover.items()}
        sigs = {blk: sig for blk, sig in sigs.items() if sig[0]}
        if sigs == frame['sig']:
            continue
        blocks, snow = dict(frame['blocks']), dict(frame['snow'])
        for blk in [b for b in blocks if b not in sigs]:
            del blocks[blk], snow[blk]
        for blk, sig in sigs.items():
            if frame['sig'].get(blk) == sig:
                continue
            parts = []
            for s, st in sig[0]:
                if (s, st) not in grids:
                    if len(grids) > len(scans) + 2:   # frames go in time order: the oldest scan is done with
                        del grids[next(iter(grids))]
                    grids[(s, st)] = nx_site_grid(s, st)
                g, elev = grids[(s, st)]
                parts.append((s, T - st, g, elev))
            d = doms[blk]
            blocks[blk], snow[blk] = nx_block(*blk, parts, flows[d][1] if d else None,
                                              nx_mrms_block(T, *blk, NX_SUB, d) if sig[2] else None, d or 'conus')
            built += 1
        with _nx_lock:
            _nx_rev[0] += 1
            _nx_frames[T] = {'blocks': blocks, 'sig': sigs, 'snow': snow, 'rev': _nx_rev[0]}
    if built:
        print(f'[NEXRAD] built {built} blocks in {time.time() - t0:.1f}s', flush=True)
    return built


def nx_list(site, since, now):
    """N0B key suffixes for a radar after key suffix `since`, oldest first."""
    days = sorted({time.strftime('%Y_%m_%d', time.gmtime(d)) for d in (calendar.timegm(time.strptime(since[:10], '%Y_%m_%d')), now)})
    found = []
    for day in days:
        xml = http_get(f'{NX_URL}/?list-type=2&prefix={site}_N0B_{day}&start-after={site}_N0B_{since}').decode()
        found += [suf for s, suf in NX_KEY_RE.findall(xml) if s == site]
    return sorted(suf for suf in set(found) if suf <= nx_suffix(now))


def nx_poll(now):
    """Drop idle radars; fetch every active radar's new scans; rebuild what changed."""
    with _nx_lock:
        for s in [s for s, seen in _nx_active.items() if now - seen > NX_IDLE]:
            del _nx_active[s]
        for s in [s for s in _nx_scans if s not in _nx_active]:
            del _nx_scans[s]
            _nx_last.pop(s, None)
        for v in _nx_scans.values():
            for t in [t for t in v if t < now - NX_KEEP]:
                del v[t]
        active = list(_nx_active)
        since = {s: max(_nx_last.get(s) or '', nx_suffix(now - NX_KEEP)) for s in active}

    def site_pass(s):
        try:
            for suf in nx_list(s, since[s], now):
                try:
                    if not nx_ingest(s, suf, now):
                        break               # CC/class not up: this scan (and the ones after) next poll
                except Exception as err:  # noqa: BLE001 - a bad object must not stall the radar
                    print(f'[NEXRAD] {s} {suf}: {err}', flush=True)
                    if now - calendar.timegm(time.strptime(suf, '%Y_%m_%d_%H_%M_%S')) < NX_ASIDE:
                        break               # young: maybe still uploading, try again next poll
                with _nx_lock:
                    if s in _nx_active:
                        _nx_last[s] = suf
        except Exception as err:  # noqa: BLE001 - one radar's trouble must not stop the others
            print(f'[NEXRAD] {s}: {err}', flush=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(site_pass, active))
    nx_update(now)


def nx_poller():
    while True:
        _nx_wake.clear()
        with _nx_build_lock:
            try:
                nx_poll(time.time())
            except Exception as err:  # noqa: BLE001 - keep polling
                print(f'[NEXRAD] poll: {err}', flush=True)
        _nx_wake.wait(NX_POLL)


def nx_touch(w, s, e, n, now):
    """A page is viewing this box: the radars whose range reaches it (nearest its
    center first, NX_VIEW at most) become active; past NX_CAP the radar viewed
    longest ago goes, unless that was within NX_HOLD (two views far apart must not
    evict each other's radars on every request: the newer one shows MRMS alone).
    True when a radar was added."""
    if e - w > 12 or n - s > 8:             # zoomed out: MRMS is as sharp as the screen
        return False
    dlat = NX_RANGE / (EARTH_R * math.pi / 180)
    cx, cy = (w + e) / 2, (s + n) / 2
    near = sorted((math.hypot((lo - cx) * math.cos(math.radians(cy)), la - cy), site)
                  for site, (la, lo, _) in NX_SITES.items()
                  if s - dlat < la < n + dlat and w - dlat / math.cos(math.radians(la)) < lo < e + dlat / math.cos(math.radians(la)))
    added = False
    with _nx_lock:
        for _, site in near[:NX_VIEW]:
            if site in _nx_active:
                _nx_active[site] = max(_nx_active[site], now)
                continue
            if len(_nx_active) >= NX_CAP:
                seen, old = min((t, s) for s, t in _nx_active.items())
                if now - seen < NX_HOLD:
                    continue
                del _nx_active[old]
            _nx_active[site] = now
            added = True
    if added:
        _nx_wake.set()
    return added


def nx_crop_box(w, s, e, n, step=1, d='conus'):
    """NX cell ranges (r0, r1, c0, c1) and step of a lat/lon box, snapped outward to
    the step, the step raised until both sides fit NX_CROP_MAX; None off grid d."""
    g = MRMS_GRIDS[d]
    r_off, c_off, sub = nx_origin(d)
    step = max(1, int(step))
    while True:
        out = lambda v, lo, hi: min(max(v, lo // step), -(-hi // step)) * step
        r0 = out(math.floor((MRMS_NORTH - n) / NX_RES / step + 1e-6), r_off, r_off + g.ny * sub)
        r1 = out(math.ceil((MRMS_NORTH - s) / NX_RES / step - 1e-6), r_off, r_off + g.ny * sub)
        c0 = out(math.floor((w - MRMS_WEST) / NX_RES / step + 1e-6), c_off, c_off + g.nx * sub)
        c1 = out(math.ceil((e - MRMS_WEST) / NX_RES / step - 1e-6), c_off, c_off + g.nx * sub)
        if r1 <= r0 or c1 <= c0:
            return None
        if max(r1 - r0, c1 - c0) <= NX_CROP_MAX * step:
            return r0, r1, c0, c1, step
        step += 1


def nx_crop_bounds(r0, r1, c0, c1, step):
    """X-Crop header: west,south,east,north (outer cell edges, degrees),step."""
    return (f'{MRMS_WEST + c0 * NX_RES:.4f},{MRMS_NORTH - r1 * NX_RES:.4f},'
            f'{MRMS_WEST + c1 * NX_RES:.4f},{MRMS_NORTH - r0 * NX_RES:.4f},{step}')


def nx_sample(T, rows, cols):
    """q, class and coverage (0-255) of frame T at NX cells rows x cols (1-D, ascending);
    no coverage past the composite. None when the frame has no block there."""
    with _nx_lock:
        frame = _nx_frames.get(T)
    if frame is None:
        return None
    q = np.full((len(rows), len(cols)), 255, np.uint8)
    cls, cov = np.zeros_like(q), np.zeros_like(q)
    hit = False
    for br in np.unique(rows // NX_BLOCK):
        ri = np.flatnonzero(rows // NX_BLOCK == br)
        for bc in np.unique(cols // NX_BLOCK):
            z = frame['blocks'].get((int(br), int(bc)))
            if z is None:
                continue
            hit = True
            ci = np.flatnonzero(cols // NX_BLOCK == bc)
            bq, bcl, bcov = nx_block_arrays(z)
            lr, lc = rows[ri] - br * NX_BLOCK, cols[ci] - bc * NX_BLOCK
            q[np.ix_(ri, ci)] = bq[np.ix_(lr, lc)]
            cls[np.ix_(ri, ci)] = bcl[np.ix_(lr, lc)]
            cov[np.ix_(ri, ci)] = bcov[np.ix_(lr // NX_SUB, lc // NX_SUB)]
    return (q, cls, cov) if hit else None


def nx_tile_sample(T, fr, fc):
    """NEXRAD frame T at fractional NX cell-center coordinates (1-D rows, cols):
    bilinear dBZ and covered weight (as mrms_dbz), bilinear coverage (0-1) and snow
    (the nearest cell's class); None where the frame has nothing."""
    r0, c0 = int(np.floor(fr.min())), int(np.floor(fc.min()))
    rows, cols = np.arange(r0, int(np.floor(fr.max())) + 2), np.arange(c0, int(np.floor(fc.max())) + 2)
    got = nx_sample(T, rows, cols)          # NX cells past a grid's corner are negative: no block there
    if got is None:
        return None
    q, cls, cov = got
    dbz, den = mrms_dbz(q, fr - r0, fc - c0)
    cv, _ = mrms_dbz(np.minimum(cov, 254), fr - r0, fc - c0)   # coverage bilinear the same way (255 would read as uncovered)
    near = cls[np.ix_(np.clip(np.rint(fr - r0).astype(np.int64), 0, len(rows) - 1),
                      np.clip(np.rint(fc - c0).astype(np.int64), 0, len(cols) - 1))]
    return dbz, den, np.clip((cv + 32) * 2 / 255, 0, 1), near == 1


@functools.lru_cache(maxsize=180)
def nx_crop(T, rev, r0, r1, c0, c1, step):
    """RGB PNG of frame T over a crop box, a cell every step, rows north to south:
    R q (MRMS quantization, 255 no coverage), G coverage (0-255: MRMS shows through
    where low), B class (0 rain, 1 snow, 2 mix). rev keys the cache: frames are
    rebuilt when a nearer scan arrives."""
    got = nx_sample(T, np.arange(r0 + step // 2, r1, step), np.arange(c0 + step // 2, c1, step))
    if got is None:
        raise NotPublished
    q, cls, cov = got
    return raw_png(np.dstack([q, cov, cls]))


def nx_rev_is(T, rev):
    """Frame T has reached this rev: crops and tiles are cached by rev, so a rev the frame
    has not reached yet must not cache today's build under it (an older one is fine: revs
    only grow, and a page's frame list can be a minute behind the rebuilds)."""
    with _nx_lock:
        f = _nx_frames.get(T)
        return f is not None and f['rev'] >= rev and bool(f['blocks'])


def nx_index():
    with _nx_lock:
        frames = sorted(T for T, f in _nx_frames.items() if f['blocks'])
        return {'frames': frames, 'revs': [_nx_frames[T]['rev'] for T in frames],
                'snow': any(any(_nx_frames[T]['snow'].values()) for T in frames),
                'sites': sorted(s for s in _nx_active if _nx_scans.get(s))}


# ============ Rain and snow in the next hours at a place (point nowcast) ============
# The map's hatched nowcast, read at one point: the echo over a place m minutes
# from the newest scan is the one upstream along the mean motion (the field the
# page's shader moves the nowcast along). Each minute reads the newest scan (NEXRAD
# over MRMS, as the tiles draw it) in a neighborhood of the upstream point that
# widens with the lead, as a liquid-equivalent rate: its median, and p the share of
# it wet. Past an hour the minutes hand over to HRRR's 15-minute rate, read the same way.
# Each minute has a kind (NC_KINDS): the radar's from NEXRAD's class where a radar is
# on, else MRMS's PrecipFlag (snow or not); HRRR's from its categorical flags. The
# radar cannot see sleet or freezing rain: those come from HRRR alone.
NC_LEAD = 120                               # minutes traced, served and scored
# The starting handoff, until the scores have enough wet cases to set it (nc_learn):
# radar alone to NC_BLEND[0] minutes, then linearly HRRR's by NC_BLEND[1]
NC_BLEND = (60, 120)
NC_KINDS = ('rain', 'snow', 'wet snow', 'sleet', 'freezing rain')   # codes 0-4, higher = the worse to be out in
NC_SNOWY = (1, 2)
NC_WET_MMH = 0.45                           # ponytail: liquid mm/h that counts (rain ~19 dBZ, snow ~15 dBZ); the scorer says if it is right
# liquid mm/h: rain (AMS 2.5 / 7.6) and snow (about 0.4 / 1 in/h of snow at 10:1)
NC_CLASSES = {'rain': ((7.6, 'heavy'), (2.5, 'moderate'), (NC_WET_MMH, 'light')),
              'snow': ((2.5, 'heavy'), (1.0, 'moderate'), (NC_WET_MMH, 'light'))}
NC_SNOW_ZS = 150.0                          # ponytail: Z = 150 S^2 (S liquid mm/h), a Great Lakes relation; snow's varies 75-2000
# ponytail: the widening neighborhood stands in for motion uncertainty and growth/decay;
# upgrade to the spread of the 30-minute flows and the RRFS reflectivity trend when the scores ask
NC_R0, NC_RGROW = 1.0, 0.2                  # radius in MRMS cells: ~1 km now, ~13 km at an hour
NC_RGROWS = (0.1, 0.2, 0.35)                # growths run side by side for the scorer; the best-scoring one serves
# Training runs itself: every scored forecast adds to totals that fade (half-life below, so
# a season's storms steer the next season less), and once a lead has NC_MIN_EVENTS wet cases
# (hit + miss + false: correct-dry says nothing about skill) its scores set the handoff
# weight there and pick the growth (nc_learn). Applied on the next scan; no restart.
NC_HALF_LIFE_DAYS = 30
NC_MIN_EVENTS = 20
NC_SCORE_FILE = os.environ.get('NOWCAST_SCORE_FILE', '/data/nowcast-score.json')   # outside CACHE_DIR: that can be thrown away
NC_SCORE_LEADS = (10, 30, 60, 90, 120)
# Forecast and scored every scan whether or not anyone looks (saved places live in browsers)
NC_PLACES = {'New York': (40.713, -74.006), 'Atlanta': (33.749, -84.388), 'Athens': (33.951, -83.357),
             'Augusta': (33.471, -81.975), 'Los Angeles': (34.052, -118.244)}
NC_LOG_MAX = 4000                           # forecasts awaiting their hours of radar
# The forecasts awaiting scoring outlive a restart (a deploy): saved on SIGTERM, loaded at
# start. The radar itself needs nothing: the rings refill from S3 in about a minute.
# ponytail: a crash (no SIGTERM) still loses them; save on a timer if that starts to matter
NC_PENDING_FILE = os.environ.get('NOWCAST_PENDING_FILE', '/data/nowcast-pending.json')
_nc_log = {}                                # (scan, lat, lon) -> {'radar'|'hrrr'|'blend': [(rate, kind) per minute]}
_nc_lock = threading.Lock()
NONE = (None, None, 0)                      # a minute nothing covers: (rate, p, kind)


def nc_default_w(m):
    """The radar's weight at minute m before the scores say otherwise (NC_BLEND)."""
    return min(1.0, max(0.0, (NC_BLEND[1] - m) / (NC_BLEND[1] - NC_BLEND[0])))


_nc_learn = {'rgrow': NC_RGROW, 'weights': [nc_default_w(m) for m in range(NC_LEAD + 1)]}   # swapped whole by nc_learn


def nc_radius(m, grow=None):
    return NC_R0 + (_nc_learn['rgrow'] if grow is None else grow) * m


def rate_dbz(mmh):
    """Marshall-Palmer Z = 200 R^1.6 in dBZ (rain-equivalent); -32 for none."""
    r = np.asarray(mmh, np.float32)
    return np.where(r >= HRRR_MIN_MMH, 10 * np.log10(200 * np.maximum(r, HRRR_MIN_MMH) ** 1.6), -32).astype(np.float32)


def dbz_rate(dbz, kind=0):
    """Liquid mm/h of reflectivity: Marshall-Palmer, or Z = NC_SNOW_ZS S^2 for snow kinds."""
    d = np.asarray(dbz, np.float32)
    z = 10 ** (d / 10)
    r = np.where(np.isin(kind, NC_SNOWY), np.sqrt(z / NC_SNOW_ZS), (z / 200) ** (1 / 1.6))
    return np.where(d > -32, r, 0).astype(np.float32)


def nc_bilinear(a, y, x):
    """a (h, w, ...) bilinear at fractional texel coordinates (texel centers at integers), clamped."""
    h, w = a.shape[:2]
    y, x = min(max(y, 0), h - 1), min(max(x, 0), w - 1)
    i, j = min(int(y), h - 2), min(int(x), w - 2)
    fy, fx = y - i, x - j
    return (a[i, j] * (1 - fy) * (1 - fx) + a[i, j + 1] * (1 - fy) * fx
            + a[i + 1, j] * fy * (1 - fx) + a[i + 1, j + 1] * fy * fx)


def nc_path(f, lat, lon, minutes=NC_LEAD, d='conus'):
    """Grid d's cell coordinates (row, col; cell edges at integers) the echo over lat/lon m
    minutes on is at now, m = 0..minutes: backward along the flow f a minute at a time."""
    g = MRMS_GRIDS[d]
    r, c = (g.north - lat) / g.res, (lon - g.west) / g.res
    path = [(r, c)]
    for _ in range(minutes):
        vx, vy = nc_bilinear(f, r / MRMS_FLOW_RES - 0.5, c / MRMS_FLOW_RES - 0.5) / MRMS_FLOW_SCALE   # cells per 2 min
        r, c = r - vy * 60 / MRMS_STEP, c - vx * 60 / MRMS_STEP
        path.append((r, c))
    return path


def nc_field(T, r0, r1, c0, c1, dom='conus'):
    """dBZ of scan T over grid dom's cells [r0, r1) x [c0, c1): no echo -32, no coverage nan,
    NEXRAD blended over MRMS by its coverage (as mrms_tile); and each cell's kind code
    (NEXRAD's class where it covers, else PrecipFlag's snow)."""
    g = MRMS_GRIDS[dom]
    with _mrms_lock:
        strips = _mrms[dom].get(T)
    snow_strips = mrms_snow_near(T, dom)
    if strips is None:
        raise NotPublished
    q = np.full((r1 - r0, c1 - c0), 255, np.uint8)
    kind = np.zeros(q.shape, np.uint8)
    rr, cc = np.arange(r0, r1), np.arange(c0, c1)
    ri, ci = np.flatnonzero((rr >= 0) & (rr < g.ny)), np.flatnonzero((cc >= 0) & (cc < g.nx))
    if len(ri) and len(ci):
        block, base = mrms_rows(strips, rr[ri[0]], rr[ri[-1]], g.nx)
        q[np.ix_(ri, ci)] = block[np.ix_(rr[ri] - base, cc[ci])]
        if snow_strips is not None:
            block, base = mrms_rows(snow_strips, rr[ri[0]], rr[ri[-1]], g.nx)
            kind[np.ix_(ri, ci)] = block[np.ix_(rr[ri] - base, cc[ci])]   # 1 = snow
    d = np.where(q == 0, -32, q * np.float32(0.5) - 32).astype(np.float32)
    covered = q != 255
    r_off, c_off, sub = nx_origin(dom)
    got = len(ri) and len(ci) and nx_sample(T, np.arange(r_off + rr[ri[0]] * sub, r_off + (rr[ri[-1]] + 1) * sub),
                                            np.arange(c_off + cc[ci[0]] * sub, c_off + (cc[ci[-1]] + 1) * sub))
    if got:
        nq, ncls, ncov = (a.reshape(len(ri), sub, len(ci), sub) for a in got)
        has = nq != 255
        n = has.sum((1, 3))
        nd = np.where(has, np.where(nq == 0, -32, nq * np.float32(0.5) - 32), 0).sum((1, 3)) / np.maximum(n, 1)
        nden, cov = n / sub ** 2, ncov[:, 0, :, 0] / np.float32(255)
        sub = np.ix_(ri, ci)
        md, mc = d[sub], covered[sub]
        both, only = mc & (nden >= 0.5), ~mc & (nden >= 0.5)
        d[sub] = np.where(both, md + (nd - md) * cov, np.where(only, nd, md))
        covered[sub] = mc | (nden >= 0.5)
        # NEXRAD's class 1 snow, 2 wet snow are kind codes 1, 2; the majority of a cell's gates
        cls = np.where((ncls == 1).sum((1, 3)) * 2 > n, 1, np.where((ncls == 2).sum((1, 3)) * 2 > n, 2, 0))
        kind[sub] = np.where(nden >= 0.5, cls, kind[sub])
    d[~covered] = np.nan
    return d, kind


def nc_read(d, kind, box, path, grow=None, k=1):
    """Per minute along path: (median liquid mm/h, share wet, kind) over the neighborhood
    widening by grow cells a minute (the learned one by default), read as the center's kind;
    NONE where none of it is covered. k: the grid's cells per 0.01° cell (radii are in those)."""
    r0, c0 = box
    R = int(math.ceil(nc_radius(len(path) - 1, grow) * k))
    oy, ox = np.mgrid[-R:R + 1, -R:R + 1]
    dist = np.hypot(oy, ox)
    out = []
    for m, (r, c) in enumerate(path):
        i, j = int(math.floor(r)) - r0, int(math.floor(c)) - c0
        near = dist <= nc_radius(m, grow) * k
        v = d[i + oy[near], j + ox[near]]
        v = v[~np.isnan(v)]
        if not len(v):
            out.append(NONE)
            continue
        kd = int(kind[i, j])
        rate = dbz_rate(v, kd)
        out.append((round(float(np.median(rate)), 2), round(float((rate >= NC_WET_MMH).mean()), 2), kd))
    return out


def nc_box(path, k=1):
    R = int(math.ceil(nc_radius(len(path) - 1, max(*NC_RGROWS, _nc_learn['rgrow'])) * k)) + 1
    rs, cs = [int(math.floor(r)) for r, _ in path], [int(math.floor(c)) for _, c in path]
    return min(rs) - R, max(rs) + R + 1, min(cs) - R, max(cs) + R + 1


def nc_rev(T):
    with _nx_lock:
        f = _nx_frames.get(T)
        return f['rev'] if f and f['blocks'] else 0


def nc_wet(rate):
    return rate is not None and rate >= NC_WET_MMH


def nc_class(rate, kind):
    table = NC_CLASSES['snow' if kind in NC_SNOWY else 'rain']
    return next((name for lo, name in table if nc_wet(rate) and rate >= lo), None)


def nc_summary(t, rows):
    """Server-side words for the minutes (the app's notifications need them without the page):
    start/end epochs of the first wet spell (None: wet now / past the lead), its worst kind,
    its peak liquid mm/h and that peak's class in the kind's scale."""
    wet = [nc_wet(r) for r, _, _ in rows]
    if not any(wet):
        return None
    a = wet.index(True)
    b = next((m for m in range(a, len(wet)) if not wet[m]), None)
    spell = rows[a:b]
    kind = max(k for r, _, k in spell if nc_wet(r))
    peak = max(r for r, _, k in spell if nc_wet(r))
    return {'start': None if a == 0 else t + a * 60, 'end': None if b is None else t + b * 60,
            'kind': NC_KINDS[kind], 'rate': peak, 'peak': nc_class(peak, kind)}


# HRRR's sub-hourly files: surface precipitation rate (mm/s, liquid equivalent) and the
# snow / sleet / freezing rain flags every 15 minutes, ~68 KB a step by .idx byte range.
# Each hourly run's first HRRR_HOURS hours live in RAM as rate dBZ (Marshall-Palmer)
# quantized like MRMS plus a kind code per cell, zlib per step, a few MB a run.
# Column-max REFC would exaggerate the surface rate.
HRRR_URL = os.environ.get('HRRR_URL', 'https://noaa-hrrr-bdp-pds.s3.amazonaws.com/hrrr.{date}/conus/hrrr.t{cycle}z.wrfsubhf{fh:02d}.grib2')
# HRRR has no Hawaii domain: there the RRFS's 15-minute output on its Mercator grid stands in.
# Hourly cycles f001-f018, out ~2h20m after the cycle; whole hours read '1 hour fcst', not '60 min fcst'.
HRRR_URL_HI = os.environ.get(
    'RRFS_SUBH_URL_HI',
    'https://noaa-rrfs-ops-pds.s3.amazonaws.com/rrfs.{date}/{cycle}/rrfs.t{cycle}z.2dfld.2p5km.subh.f{fh:03d}.hi.grib2')
HRRR_STEP = 900
HRRR_HOURS = 8                              # a run up to 2 hours old still reaches 6 hours ahead
HRRR_AHEAD = 6 * 3600                       # served past the scan
HRRR_POLL = 300
HRRR_MIN_MMH = 0.05                         # below this nothing (~-4 dBZ)
HRRR_FLAGS = (('CSNOW', 1), ('CICEP', 3), ('CFRZR', 4))   # flag -> kind; the higher code wins where several are set
_hrrr = (None, None, {})                    # (run epoch, grid params, {valid epoch: (zlib q, zlib kind)}), swapped whole
_hrrr_hi = (None, None, {})                 # the same of the Hawaii RRFS run
# domain -> (label, URL, hours kept, .idx step text of a minute); Hawaii's run is older when out, so keeps 10 hours
HRRR_MODELS = {'conus': ('HRRR', HRRR_URL, HRRR_HOURS, lambda m: f'{m} min fcst'),
               'hi': ('RRFS HI', HRRR_URL_HI, 10, lambda m: f'{m // 60} hour fcst' if m % 60 == 0 else f'{m} min fcst')}


def hrrr_fetch(date, cycle, dom='conus'):
    """(params, {valid: (zlib q, zlib kind)}) of a run's first hours kept."""
    _, url_t, hours, step = HRRR_MODELS[dom]
    run = calendar.timegm(time.strptime(date + cycle, '%Y%m%d%H'))
    steps, p = {}, None
    for fh in range(1, hours + 1):
        url = url_t.format(date=date, cycle=cycle, fh=fh)
        for k in range(1, 5):
            minute = (fh - 1) * 60 + 15 * k
            msgs = fetch_idx_fields(url, [('PRATE', 'surface')] + [(f, 'surface') for f, _ in HRRR_FLAGS], step(minute))
            if msgs is None:
                raise NotPublished
            vals = []
            for m in msgs:
                g = ec.codes_new_from_message(m)
                try:
                    p = p or grid_params(g)
                    vals.append(grid_values(g, p))
                finally:
                    ec.codes_release(g)
            mmh = vals[0] * 3600
            q = np.where(mmh >= HRRR_MIN_MMH, np.clip(np.rint((rate_dbz(mmh) + 32) * 2), 1, 254), 0).astype(np.uint8)
            kind = np.zeros(q.shape, np.uint8)
            for flag, (_, code) in zip(vals[1:], HRRR_FLAGS):
                kind[flag > 0.5] = code
            steps[run + minute * 60] = (zlib.compress(q.tobytes(), 6), zlib.compress(kind.tobytes(), 6))
    return p, steps


def hrrr_poller(dom='conus'):
    """Keep the domain's newest run whose last needed hour is out."""
    global _hrrr, _hrrr_hi
    label, url_t, hours, _ = HRRR_MODELS[dom]
    while True:
        try:
            now = time.time()
            cands = []
            for back in range(1, 6):
                t = time.gmtime(now - back * 3600)
                date, cycle = time.strftime('%Y%m%d', t), f'{t.tm_hour:02d}'
                cands.append((date, cycle, url_t.format(date=date, cycle=cycle, fh=hours) + '.idx'))
            date, cycle = newest_published(f'hrrr-{dom}', cands, HRRR_POLL - 30)
            run = date and calendar.timegm(time.strptime(date + cycle, '%Y%m%d%H'))
            if run and run != hrrr_ring(dom)[0]:
                t0 = time.time()
                p, steps = hrrr_fetch(date, cycle, dom)
                if dom == 'hi':
                    _hrrr_hi = (run, p, steps)
                else:
                    _hrrr = (run, p, steps)
                print(f'[{label}] {date} {cycle}Z: {len(steps)} steps in {time.time() - t0:.0f}s, '
                      f'{sum(len(a) + len(b) for a, b in steps.values()) // 1024}KB', flush=True)
        except Exception as err:  # noqa: BLE001 - radar-only minutes meanwhile
            print(f'[{label}] {err}', flush=True)
        time.sleep(HRRR_POLL)


def hrrr_ring(dom):
    return _hrrr_hi if dom == 'hi' else _hrrr


def hrrr_read(q, kind, p, lat, lon, radius_km):
    """(median liquid mm/h, share wet, kind at the center) of a step (q, kind: (ny, nx))
    in radius_km of lat/lon; NONE off the grid."""
    fi, fj = grid_ij(p, np.array([lat]), np.array([lon]))
    i, j = int(round(float(fi[0]))), int(round(float(fj[0])))
    R = max(1.0, radius_km * 1000 / p['DxInMetres'])
    n = int(math.ceil(R))
    ny, nx = q.shape
    if not (n <= i < nx - n and n <= j < ny - n):
        return NONE
    oy, ox = np.mgrid[-n:n + 1, -n:n + 1]
    k = np.hypot(oy, ox) <= R
    v = q[j + oy[k], i + ox[k]]
    rate = dbz_rate(np.where(v > 0, v * np.float32(0.5) - 32, -32))   # stored as Marshall-Palmer of the rate
    return round(float(np.median(rate)), 2), round(float((rate >= NC_WET_MMH).mean()), 2), int(kind[j, i])


NC_CELL_KM = 1.0                            # ponytail: an MRMS cell as ~1 km (1.1 N-S, 0.85 E-W at 40N)


def hrrr_point(lat, lon, t):
    """(run, [(valid, rate, p, kind)]) of the kept HRRR run at lat/lon from the step before
    scan t to HRRR_AHEAD past it, the neighborhood widening with the lead from t like the radar's.
    Hawaii reads the RRFS run instead."""
    dom = 'hi' if place_domain(lat, lon) == 'hi' else 'conus'
    return hrrr_point_run(lat, lon, t, dom, hrrr_ring(dom)[0])


@functools.lru_cache(maxsize=256)
def hrrr_point_run(lat, lon, t, dom, key):
    run, p, steps = hrrr_ring(dom)          # key: the run, so a new one is not answered from the cache
    if run is None:
        return None, []
    out = []
    for v in sorted(v for v in steps if t - HRRR_STEP < v <= t + HRRR_AHEAD):
        zq, zk = steps[v]
        q = np.frombuffer(zlib.decompress(zq), np.uint8).reshape(p['Ny'], p['Nx'])
        kind = np.frombuffer(zlib.decompress(zk), np.uint8).reshape(p['Ny'], p['Nx'])
        out.append((v, *hrrr_read(q, kind, p, lat, lon, nc_radius(max(0, (v - t) / 60)) * NC_CELL_KM)))
    return run, out


def hrrr_minutes(steps, t):
    """Per minute 0..NC_LEAD from scan t: HRRR steps interpolated in rate and share, the
    nearer step's kind; NONE outside the steps."""
    good = [x for x in steps if x[1] is not None]
    out = []
    for m in range(NC_LEAD + 1):
        T = t + m * 60
        a = next((x for x in reversed(good) if x[0] <= T), None)
        b = next((x for x in good if x[0] >= T), None)
        if a is None or b is None:
            out.append(NONE)
            continue
        f = 0 if b[0] == a[0] else (T - a[0]) / (b[0] - a[0])
        out.append((round(a[1] * (1 - f) + b[1] * f, 2), round(a[2] * (1 - f) + b[2] * f, 2), a[3] if f < 0.5 else b[3]))
    return out


def nc_blend(radar, model):
    """Per minute: the radar and HRRR weighted by the learned weights (NC_BLEND's until the
    scores set them), in rate and share, the heavier side's kind; either alone where the other
    has nothing."""
    weights = _nc_learn['weights']
    out = []
    for m, (r, h) in enumerate(zip(radar, model)):
        w = weights[m]
        if h[0] is None or w == 1:
            out.append(r if r[0] is not None or h[0] is None else h)
        elif r[0] is None or w == 0:
            out.append(h)
        else:
            out.append((round(r[0] * w + h[0] * (1 - w), 2), round(r[1] * w + h[1] * (1 - w), 2),
                        r[2] if r[0] * w >= h[0] * (1 - w) else h[2]))
    return out


def nc_series(rows):
    """API arrays of minutes or steps: rate (liquid mm/h), dbz (its rain-equivalent),
    p, and kind (only when any is not rain) with snow (only when any is snowy)."""
    out = {'rate': [r for r, _, _ in rows],
           'dbz': [None if r is None else round(float(rate_dbz(r)), 1) for r, _, _ in rows],
           'p': [p for _, p, _ in rows]}
    if any(k for _, _, k in rows):
        out['kind'] = [NC_KINDS[k] for _, _, k in rows]
    if any(k in NC_SNOWY for _, _, k in rows):
        out['snow'] = [k in NC_SNOWY for _, _, k in rows]
    return out


@functools.lru_cache(maxsize=512)
def nowcast_at(t, rev, lat, lon):
    """The next NC_LEAD minutes at lat/lon from scan t (rev: its NEXRAD frame's, keys the cache).
    ponytail: a new HRRR run reaches cached answers only with the next scan (two minutes)."""
    dom = mrms_domain_at(lat, lon) or 'conus'
    k = MRMS_RES / MRMS_GRIDS[dom].res
    f = mrms_flow_array(mrms_mean_flow(t, dom), dom).astype(np.float32)
    path = nc_path(f, lat, lon, NC_LEAD, dom)
    r0, r1, c0, c1 = nc_box(path, k)
    field = nc_field(t, r0, r1, c0, c1, dom)
    served = _nc_learn['rgrow']
    variants = {g: nc_read(*field, (r0, c0), path, g, k) for g in sorted({*NC_RGROWS, served})}
    radar = variants[served]
    run, steps = hrrr_point(lat, lon, t)
    model = hrrr_minutes(steps, t)
    rows = nc_blend(radar, model)
    log = {'radar': radar, 'hrrr': model, 'blend': rows, **{f'radar@{g}': v for g, v in variants.items()}}
    with _nc_lock:
        _nc_log[(t, lat, lon)] = {k: nc_pack(v) for k, v in log.items()}
        for k in sorted(_nc_log)[:-NC_LOG_MAX]:
            del _nc_log[k]
    ahead = [x for x in steps if x[0] >= t]
    return {'time': t, 'step': 60, **nc_series(rows), 'rain': nc_summary(t, rows),
            'hrrr': run and {'run': run, 'step': HRRR_STEP, 'times': [v for v, *_ in ahead], **nc_series([x[1:] for x in ahead])}}


def nowcast(lat, lon):
    nx_touch(lon - 1, lat - 1, lon + 1, lat + 1, time.time())   # the radars near the place come on
    times = mrms_times(mrms_domain_at(lat, lon) or 'conus')
    if not times:
        raise NotPublished
    t = times[-1]
    out = nowcast_at(t, nc_rev(t), lat, lon)
    if place_domain(lat, lon) != 'conus':
        return out
    f = mrms_flow_array(mrms_mean_flow(t), 'conus').astype(np.float32)
    path = [(MRMS_NORTH - r * MRMS_RES, MRMS_WEST + c * MRMS_RES) for r, c in nc_path(f, lat, lon, 60)]
    return {**out, 'lightning': storms.lightning(lat, lon, path, time.time())}


def nc_train(t):
    """Forecast NC_PLACES from scan t, for the scorer. ponytail: no nx_touch, so outside
    the always-on NYC radars these read MRMS unless a viewer has NEXRAD on there."""
    for lat, lon in NC_PLACES.values():
        nowcast_at(t, nc_rev(t), lat, lon)


def nc_observed(T, lat, lon):
    """(liquid mm/h, kind) at the place in scan T, as a lead-0 forecast reads it; rate None uncovered."""
    dom = mrms_domain_at(lat, lon) or 'conus'
    g, k = MRMS_GRIDS[dom], MRMS_RES / MRMS_GRIDS[dom].res
    path = [((g.north - lat) / g.res, (lon - g.west) / g.res)]
    r0, r1, c0, c1 = nc_box(path, k)
    rate, _, kind = nc_read(*nc_field(T, r0, r1, c0, c1, dom), (r0, c0), path, None, k)[0]
    return rate, kind


def nc_pack(rows):
    """A logged series: [(rate, kind)] per minute, or 0 when every minute is covered and dry
    (most forecasts: one number instead of NC_LEAD + 1 pairs)."""
    if all(r is not None and not nc_wet(r) for r, *_ in rows):
        return 0
    return [(r, kd) for r, _, kd in rows]


def nc_unpack(series):
    return [(0.0, 0)] * (NC_LEAD + 1) if series == 0 else series


def nc_tally(s, fc, obs):
    """Add one forecast ([(rate, kind)] per minute) against the radar that came (obs: minute ->
    (rate, kind)) to totals s: wet or dry per lead, snow or not where both are wet (the radar
    cannot see sleet or freezing rain, so the kinds compare as snowy or not), and the onset."""
    fc = nc_unpack(fc)
    wet = lambda x: nc_wet(x[0])
    for m in NC_SCORE_LEADS:
        if m not in obs or m >= len(fc) or fc[m][0] is None or obs[m][0] is None:
            continue
        cell = s['leads'].setdefault(str(m), {'hit': 0, 'miss': 0, 'false': 0, 'dry': 0})
        cell[{(True, True): 'hit', (False, True): 'miss', (True, False): 'false', (False, False): 'dry'}[(wet(fc[m]), wet(obs[m]))]] += 1
        if wet(fc[m]) and wet(obs[m]):
            kind = s.setdefault('type', {}).setdefault(str(m), {'same': 0, 'diff': 0})
            kind['same' if (fc[m][1] in NC_SNOWY) == (obs[m][1] in NC_SNOWY) else 'diff'] += 1
    if obs.get(0, NONE)[0] is not None and not wet(obs[0]) and not wet(fc[0]):   # dry at the start: when did it begin?
        f = next((m for m in range(1, NC_LEAD + 1) if wet(fc[m])), None)
        o_ = next((m for m in sorted(obs) if 0 < m <= NC_LEAD and wet(obs[m])), None)
        o = s['onset']
        if f is not None and o_ is not None:
            o['n'] += 1
            o['abs_err'] += abs(f - o_)
            o['bias'] += f - o_
        elif o_ is not None:
            o['missed'] += 1
        elif f is not None:
            o['false'] += 1


def nc_save():
    """Write the forecasts awaiting scoring to NC_PENDING_FILE."""
    with _nc_lock:
        rows = [[t, lat, lon, fc] for (t, lat, lon), fc in _nc_log.items()]
    write_json(NC_PENDING_FILE, rows)
    return len(rows)


def nc_load(now):
    """Take back saved forecasts whose scans the refilled ring can still score."""
    rows = read_json(NC_PENDING_FILE) or []
    keep = {(t, lat, lon): {k: v if v == 0 else [tuple(x) for x in v] for k, v in fc.items()}
            for t, lat, lon, fc in rows if t > now - MRMS_FRAMES * MRMS_STEP}
    with _nc_lock:
        _nc_log.update(keep)
    return len(keep)


def nc_decay(s, now):
    """Fade every count in s by the time since it was last faded (NC_HALF_LIFE_DAYS)."""
    f = 0.5 ** ((now - s.get('decayed_at', now)) / (NC_HALF_LIFE_DAYS * 86400))
    s['decayed_at'] = now

    def scale(o):
        for k, v in o.items():
            if isinstance(v, dict):
                scale(v)
            elif isinstance(v, (int, float)):
                o[k] = round(v * f, 4)
    if f < 1:
        scale({k: v for k, v in s.items() if k not in ('since', 'decayed_at', 'learned')})


def nc_csi(cell):
    """Critical success index hit / (hit + miss + false) of a lead's counts, or None short of
    NC_MIN_EVENTS wet cases."""
    ev = cell.get('hit', 0) + cell.get('miss', 0) + cell.get('false', 0)
    return cell['hit'] / ev if ev >= NC_MIN_EVENTS else None


def nc_learn(s):
    """Set the served weights and growth from score totals s: at each scored lead with enough
    wet cases for both, the radar's weight is its share of the two CSIs (anchored at 1 at minute
    0, linear between leads, NC_BLEND's where the scores are thin); the growth is the variant
    with the best mean CSI over the leads all variants can score (at least three). Returns what it set."""
    global _nc_learn
    lead = lambda kind, m: s.get(kind, {}).get('leads', {}).get(str(m), {})
    xs, ws = [0], [1.0]
    for m in NC_SCORE_LEADS:
        cr, ch = nc_csi(lead('radar', m)), nc_csi(lead('hrrr', m))
        xs.append(m)
        ws.append(cr / (cr + ch) if cr is not None and ch is not None and cr + ch > 0 else nc_default_w(m))
    weights = [round(float(w), 3) for w in np.interp(np.arange(NC_LEAD + 1), xs, ws)]
    rgrow = NC_RGROW
    scored = {g: [nc_csi(lead(f'radar@{g}', m)) for m in NC_SCORE_LEADS] for g in NC_RGROWS}
    both = [i for i in range(len(NC_SCORE_LEADS)) if all(v[i] is not None for v in scored.values())]
    if len(both) >= 3:
        rgrow = max(NC_RGROWS, key=lambda g: sum(scored[g][i] for i in both))
    _nc_learn = {'rgrow': rgrow, 'weights': weights}
    return {'rgrow': rgrow, 'weights': dict(zip(map(str, xs), [round(float(w), 3) for w in ws]))}


def nc_totals():
    return {'leads': {}, 'type': {}, 'onset': {'n': 0, 'abs_err': 0, 'bias': 0, 'missed': 0, 'false': 0}}


def nc_score():
    """Score each logged forecast once NC_LEAD minutes of radar have arrived (nc_tally), for
    the radar alone, HRRR alone and the blend served. Totals, and per NC_PLACES place,
    accumulate in NC_SCORE_FILE."""
    times = set(mrms_times())
    if not times:
        return
    newest = max(times)
    with _nc_lock:
        due = [(k, _nc_log.pop(k)) for k in [k for k in _nc_log if k[0] + NC_LEAD * 60 <= newest]]
    if not due:
        return
    s = read_json(NC_SCORE_FILE)
    if not s or 'blend' not in s:           # an earlier layout: start over
        s = {'since': int(time.time()), 'places': {}}
    nc_decay(s, int(time.time()))
    names = {ll: name for name, ll in NC_PLACES.items()}
    ring = {d: set(mrms_times(d)) for d in MRMS_GRIDS}
    for (t, lat, lon), fc in due:
        have = ring[mrms_domain_at(lat, lon) or 'conus']
        obs = {m: nc_observed(t + m * 60, lat, lon) for m in range(0, NC_LEAD + 1) if t + m * 60 in have}
        for kind, series in fc.items():
            nc_tally(s.setdefault(kind, nc_totals()), series, obs)
            if (lat, lon) in names and '@' not in kind:   # per place: what was served and its parts
                nc_tally(s['places'].setdefault(names[(lat, lon)], {}).setdefault(kind, nc_totals()), series, obs)
    s['learned'] = nc_learn(s)
    write_json(NC_SCORE_FILE, s)



def radar_offers(w, s, e, n):
    """Fast in-RAM check for which optional painted-map layers have signal inside [w, s, e, n]."""
    now = time.time()
    # Cloud: GOES frame within last 90 min overlapping box
    ci = sky.index()
    cb = ci.get('bounds') or [0, 0, 0, 0]
    has_cloud = (bool(ci.get('frames'))
                 and now - ci['frames'][-1]['time'] <= 5400
                 and not (e < cb[0] or w > cb[2] or n < cb[1] or s > cb[3]))
    # Lightning: any strike cell inside box within last 2 hours
    si = storms.strike_index()
    has_lightning = False
    for fr in si.get('frames') or ():
        if now - fr.get('time', 0) > 7200:
            continue
        for cell in fr.get('cells') or ():
            if len(cell) >= 2 and s <= cell[0] <= n and w <= cell[1] <= e:
                has_lightning = True
                break
        if has_lightning:
            break
    # Snow depth (>= 0.5 in) and smoke (>= 4 ug/m3) from cached RRFS grids (never blocks on S3)
    def check_field(name, threshold):
        try:
            frames = field_frames(name, 'hourly')
            if not frames:
                return None
            f = frames[0]
            try:
                arrs, grid = field_arrays(name, f, cached_only=True)
            except NotPublished:
                threading.Thread(target=lambda: field_arrays(name, f), daemon=True).start()
                return None
            mw, ms, me, mn = MAP_BBOX
            bw, bs, be, bn = max(w, mw), max(s, ms), min(e, me), min(n, mn)
            if bw >= be or bs >= bn:
                return False
            lats = np.linspace(bs, bn, max(2, min(40, int((bn - bs) / 0.25) + 1)))
            lons = np.linspace(bw, be, max(2, min(40, int((be - bw) / 0.25) + 1)))
            vals = FIELDS[name]['value'](sample(arrs[0], grid, lats[:, None], lons[None, :]))
            return bool(np.nanmax(vals) >= threshold) if np.any(np.isfinite(vals)) else False
        except Exception:
            return None
    return {
        'cloud': has_cloud,
        'lightning': has_lightning,
        'snow': check_field('snowdep', 0.5),
        'smoke': check_field('smoke', 4.0),
    }

@functools.lru_cache(maxsize=80)            # a view's loop, crop and motion; up to ~1 MB each
def cloud_png(kind, *at):
    return raw_png(sky.crop(*at) if kind == 'crop' else sky.flow(*at))


class Handler(BaseHTTPRequestHandler):
    # keep-alive: the backend's fetch (and Cloudflare's container proxy) reuse connections, and an
    # HTTP/1.0 server closing each one after its response races the next request on it
    # ('Network connection lost'). Every response sets Content-Length, which 1.1 needs.
    protocol_version = 'HTTP/1.1'
    def log_message(self, fmt, *args):
        if not self.path.startswith(('/health', '/status', '/mrms', '/nexrad', '/cloud', '/strikes')):  # polled constantly
            print('[HTTP]', fmt % args, flush=True)

    def send_json(self, code, obj, cached=False):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('X-Cache', 'HIT' if cached else 'MISS')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_png(self, body, headers={}):
        self.send_response(200)
        self.send_header('Content-Type', 'image/png')
        self.send_header('Content-Length', str(len(body)))
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == '/health':
            return self.send_json(200, {'status': 'ok', 'ensemble': [''.join(r) for r in members.built()]})
        if url.path == '/status':
            q = parse_qs(url.query)
            entry = members.progress.get(q.get('date', [''])[0] + q.get('cycle', [''])[0])
            if not entry:
                return self.send_json(200, {'busy': False})
            return self.send_json(200, {'busy': True, 'elapsed': round(time.time() - entry['since']),
                                        'done': entry['done'], 'of': entry['of']})
        if url.path == '/stations':
            return self.send_json(200, {'count': len(STATIONS), 'stations': STATIONS})
        if url.path == '/track':
            return self.send_json(200, members.track_record())
        if url.path in ('/plume', '/odds'):
            return self.ensemble(url.path[1:], parse_qs(url.query))
        if url.path == '/forecast':
            q = parse_qs(url.query)
            try:
                lat, lon = float(q.get('lat', ['nan'])[0]), float(q.get('lon', ['nan'])[0])
            except ValueError:
                lat = lon = math.nan
            if place_domain(lat, lon) is None:
                return self.send_json(400, {'error': 'lat/lon outside the forecast area'})
            try:
                return self.send_json(200, forecast(round(lat, 4), round(lon, 4), place_zone(q.get('tz', [''])[0])))
            except Exception as err:  # noqa: BLE001 - report any failure upstream
                print(f'[FORECAST] {lat},{lon}: {err}', flush=True)
                return self.send_json(502, {'error': str(err)})
        if url.path == '/fields':
            q = parse_qs(url.query)
            mode, field = q.get('mode', ['hourly'])[0], q.get('field', [''])[0]
            if mode not in ('now', *FIELD_MODES) or field not in FIELDS:
                return self.send_json(400, {'error': 'Invalid mode/field'})
            frames = mode_frames(mode, field)
            if not frames:
                return self.send_json(503, {'error': 'No frames available'})
            purge_fields()
            warm_field(field, frames)
            legends = {k: {'stops': v['stops'], 'unit': v['unit'], 'label': v['label'], 'ticks': v['ticks'],
                           'sqrt': bool(v.get('sqrt'))} for k, v in FIELDS.items() if 'ticks' in v}
            lat, lon = grid_axes()
            return self.send_json(200, {
                'frames': [{'src': f[0], 'date': f[1], 'cycle': f[2], 'fh': f[3], 'time': frame_time(*f)} for f in frames],
                'bounds': MAP_BBOX, 'tile': FIELD_TILE, 'maxzoom': FIELD_MAXZOOM,
                'grid': {'west': MAP_BBOX[0], 'north': MAP_BBOX[3], 'step': FIELD_GRID_STEP,
                         'nx': len(lon), 'ny': len(lat),
                         'fields': {k: v['grid'] for k, v in FIELDS.items() if v.get('grid')}},
                'fields': legends})
        m = re.fullmatch(r'/fields/([a-z]+)\.(png|grid|point)', url.path)
        if m and m.group(1) in FIELDS:
            name, kind = m.groups()
            q = parse_qs(url.query)
            src, date, cycle, fh, z, x, y = (q.get(k, ['0'])[0] for k in ('src', 'date', 'cycle', 'fh', 'z', 'x', 'y'))
            if src not in SOURCES or not re.fullmatch(r'\d{8}', date) or not re.fullmatch(r'\d{2}|\d{4}', cycle) \
                    or not all(v.isdigit() for v in (fh, z, x, y)) or int(fh) > 84 or int(z) > FIELD_MAXZOOM \
                    or int(x) >= 2 ** int(z) or int(y) >= 2 ** int(z) or (kind == 'grid' and not FIELDS[name].get('grid')):
                return self.send_json(400, {'error': 'Invalid request'})
            frame = (src, date, cycle, int(fh))
            if src == 'rtma' and frame[3]:   # analyses have no forecast hours; each fh would cache a copy
                return self.send_json(400, {'error': 'RTMA frames are fh 0'})
            # Live frames only: purge_fields drops the rest
            if frame[:3] not in live_frames():
                return self.send_json(404, {'error': 'Not a live frame'})
            if kind == 'point':
                try:
                    lat, lon = float(q.get('lat', ['nan'])[0]), float(q.get('lon', ['nan'])[0])
                except ValueError:
                    lat = lon = math.nan
                if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    return self.send_json(400, {'error': 'Invalid lat/lon'})
            headers = {}
            if kind == 'grid' and 'w' in q:
                try:
                    box, step = field_box(*(float(q[k][0]) for k in 'wsen')), float(q['step'][0])
                except (KeyError, ValueError):
                    box = step = None
                if box is None or step not in FIELD_CROP_STEPS:
                    return self.send_json(400, {'error': 'Invalid crop'})
                lat, lon = field_box_axes(box, step)
                headers['X-Grid'] = f'{box[0]},{box[3]},{step:g},{len(lon)},{len(lat)}'
            try:
                if kind == 'point':
                    return self.send_json(200, point_values(frame, lat, lon, name))
                if kind == 'png':
                    body, ctype = tile_png(name, frame, int(z), int(x), int(y)), 'image/png'
                else:
                    body = field_crop(name, frame, box, step) if headers else field_grid(name, frame)
                    ctype = 'application/octet-stream'
            except Partial as p:
                body, ctype, partial = p.body, 'image/png' if kind == 'png' else 'application/octet-stream', True
            except NotPublished:
                return self.send_json(404, {'error': 'Not published'})
            except Exception as err:  # noqa: BLE001 - report any failure upstream
                print(f'[FIELD] {name} {frame}: {err}', flush=True)
                return self.send_json(502, {'error': str(err)})
            else:
                partial = False
            self.send_response(200)
            if partial:
                self.send_header('Cache-Control', 'no-store')   # the backend's day-long cache skips it
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(body)))
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            return self.wfile.write(body)
        if url.path == '/mrms':
            frames = mrms_times()[-MRMS_FRAMES:]
            # the legend's Snow row: snow in any grid's newest type (Mauna Kea's summit too)
            snow = bool(frames) and any((s := mrms_snow_src(frames[-1], d)) and mrms_has_snow(s, d) for d in MRMS_GRIDS)
            return self.send_json(200, {'frames': frames, 'snow': snow})
        if url.path == '/mrms/palette.png':
            return self.send_png(MRMS_PALETTE_PNG)
        m = re.fullmatch(r'/mrms/(\d{10})/(crop|flow)\.png', url.path)
        if m:
            q = parse_qs(url.query)
            box = mrms_crop_query(q)
            dom = box and mrms_domain(*box[:4])
            cells = dom and mrms_crop_box(*box, d=dom)
            if not cells:
                return self.send_json(400, {'error': 'Invalid crop'})
            t = int(m.group(1))
            try:
                body = mrms_crop(t, *cells, dom) if m.group(2) == 'crop' \
                    else mrms_flow_crop(t, *cells, q.get('mean', [''])[0] == '1', dom)
            except NotPublished:
                return self.send_json(404, {'error': 'Not in the radar ring'})
            return self.send_png(body, {'X-Crop': mrms_crop_bounds(*cells, dom)})
        if url.path == '/offers':
            q = parse_qs(url.query)
            try:
                w, s, e, n = (float(q[k][0]) for k in ('w', 's', 'e', 'n'))
            except (KeyError, ValueError):
                return self.send_json(400, {'error': 'Invalid bounds'})
            if not (-180 <= w < e <= 180 and -90 <= s < n <= 90):
                return self.send_json(400, {'error': 'Invalid bounds'})
            return self.send_json(200, radar_offers(w, s, e, n))
        if url.path == '/cloud':
            return self.send_json(200, sky.index())
        if url.path == '/strikes':
            return self.send_json(200, storms.strike_index())
        m = re.fullmatch(r'/cloud/(\d{10})/(crop|flow)\.png', url.path)
        if m:
            box = mrms_crop_query(parse_qs(url.query))
            cells = box and sky.crop_box(*box)
            if not cells:
                return self.send_json(400, {'error': 'Invalid crop'})
            try:
                body = cloud_png(m.group(2), int(m.group(1)), *cells)
            except sky.Gone:
                return self.send_json(404, {'error': 'No cloud frame there'})
            return self.send_png(body, {'X-Crop': sky.crop_bounds(*cells)})
        if url.path == '/nowcast':
            q = parse_qs(url.query)
            try:
                lat, lon = float(q.get('lat', ['nan'])[0]), float(q.get('lon', ['nan'])[0])
            except ValueError:
                lat = lon = math.nan
            if mrms_domain_at(lat, lon) is None:
                return self.send_json(400, {'error': 'lat/lon outside the radar mosaic'})
            try:
                return self.send_json(200, nowcast(round(lat, 3), round(lon, 3)))
            except NotPublished:
                return self.send_json(503, {'error': 'Radar motion not ready'})
        if url.path == '/nowcast/score':
            return self.send_json(200, read_json(NC_SCORE_FILE) or {})
        if url.path == '/nexrad':
            return self.send_json(200, nx_index())
        m = re.fullmatch(r'/nexrad/(\d{10})/crop\.png', url.path)
        if m:
            q = parse_qs(url.query)
            box = mrms_crop_query(q)
            dom = box and mrms_domain(*box[:4])
            cells = dom and nx_crop_box(*box, d=dom)
            rev = q.get('r', ['0'])[0]
            if not cells or not re.fullmatch(r'\d{1,12}', rev):
                return self.send_json(400, {'error': 'Invalid crop'})
            nx_touch(*box[:4], time.time())   # a view here: its radars come on (in the background)
            if not nx_rev_is(int(m.group(1)), int(rev)):
                return self.send_json(404, {'error': 'No NEXRAD frame there'})
            try:
                body = nx_crop(int(m.group(1)), int(rev), *cells)
            except NotPublished:
                return self.send_json(404, {'error': 'No NEXRAD frame there'})
            return self.send_png(body, {'X-Crop': nx_crop_bounds(*cells)})
        m = re.fullmatch(r'/mrms/(\d{10})/(\d{1,2})/(\d{1,4})/(\d{1,4})\.png', url.path)
        if m:
            t, z, x, y = map(int, m.groups())
            nx = parse_qs(url.query).get('nx', [None])[0]
            if z > MRMS_MAXZOOM or x >= 2 ** z or y >= 2 ** z or not (nx is None or re.fullmatch(r'\d{1,12}', nx)):
                return self.send_json(400, {'error': 'Invalid tile'})
            if nx is not None and z >= NX_TILE_MINZOOM and not nx_rev_is(t, int(nx)):
                return self.send_json(404, {'error': 'No NEXRAD frame there'})
            try:
                body = mrms_tile(t, z, x, y, None if nx is None else int(nx))
            except NotPublished:
                return self.send_json(404, {'error': 'Not in the radar ring'})
            return self.send_png(body)
        return self.send_json(404, {'error': 'Not found'})

    def ensemble(self, what, q):
        try:
            lat, lon = float(q.get('lat', ['nan'])[0]), float(q.get('lon', ['nan'])[0])
        except ValueError:
            lat = lon = math.nan
        dom = place_domain(lat, lon)
        if dom is None:
            return self.send_json(400, {'error': 'lat/lon outside the forecast area'})
        try:
            if what == 'odds':
                pt = next(ensemble_points(lat, lon, dom), None)
                now = time.time()
                got = pt and members.odds(pt, now, rain.hrrr_at(lat, lon, now) if dom == 'conus' else None)
                return self.send_json(200, got) if got else self.send_json(503, {'error': 'The ensemble is not ready here'})
            date, cycle = q.get('date', [''])[0], q.get('cycle', [''])[0]
            if not re.fullmatch(r'20\d{6}', date) or cycle not in members.CYCLES:
                return self.send_json(400, {'error': 'Invalid date/cycle'})
            if not os.path.exists(members.store_path(date, cycle, dom)):
                if q.get('disk'):                   # an extra line to compare with is not worth fetching a run for
                    return self.send_json(404, {'error': f'Run {date}/{cycle}Z is not on disk'})
                if not members.request(date, cycle, dom):
                    return self.send_json(404, {'error': f'Run {date}/{cycle}Z is not published'})
                return self.send_json(202, {'building': True})
            pt = members.point(date, cycle, lat, lon, dom)
            if pt is None:
                return self.send_json(404, {'error': 'Outside the ensemble grid'})
            pt, whole = this_hour(pt, lat, lon) if dom == 'conus' else (pt, True)
            return self.send_json(200, {**members.plume(pt), **({} if whole else {'partial': True})})
        except ValueError:
            return self.send_json(400, {'error': 'Invalid date/cycle'})
        except Exception as err:  # noqa: BLE001 - report any failure upstream
            print(f'[ERROR] {what} {lat},{lon}: {err}', flush=True)
            return self.send_json(502, {'error': str(err)})


if __name__ == '__main__':
    print(f'RRFS/REFS extractor on :{PORT}', flush=True)
    publish_stations()
    threading.Thread(target=members.keep_current, daemon=True).start()
    threading.Thread(target=rain.keep_current, daemon=True).start()
    threading.Thread(target=preload_fields if FIELD_PRELOAD else purge_fields, daemon=True).start()
    for d in MRMS_GRIDS:
        threading.Thread(target=mrms_poller, args=(d,), daemon=True).start()
    for poller in (storms.strike_poller, storms.outlook_poller):
        threading.Thread(target=poller, daemon=True).start()
    threading.Thread(target=sky.poller, args=(mrms_motion,), daemon=True).start()
    threading.Thread(target=nx_poller, daemon=True).start()
    threading.Thread(target=hrrr_poller, daemon=True).start()
    threading.Thread(target=hrrr_poller, args=('hi',), daemon=True).start()
    print(f'[NOWCAST] {nc_load(time.time())} forecasts awaiting scoring taken back; '
          f'learned {nc_learn(read_json(NC_SCORE_FILE) or {})}', flush=True)

    def stop(*_):
        print(f'[NOWCAST] {nc_save()} forecasts awaiting scoring saved', flush=True)
        sys.exit(0)
    signal.signal(signal.SIGTERM, stop)
    ThreadingHTTPServer.request_queue_size = 128   # the default backlog of 5 resets connections past a handful at once
    ThreadingHTTPServer(('0.0.0.0', PORT), Handler).serve_forever()
