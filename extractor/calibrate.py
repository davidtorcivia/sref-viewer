"""
Ensemble ranges that are right as often as they say, learned from what happened.

The raw REFS members agree with each other far more than with the weather: their
10th-90th percentile range holds the outcome 30-50% of the time, not 80%. So every
forecast is scored once its hour has been observed (RTMA for temperature and wind,
gauge-corrected radar for precipitation), and the next forecast's range is built
from those errors. Pure numpy: no I/O but load() and save().

Temperature, wind: the member mean less the recent error at this place and hour of
    the day; its spread from squared error against member variance, per lead.
Precipitation, snow: "dressed": the error of past forecasts that looked like this
    one (same lead, about the same amount, about the same disagreement), in the
    square root of inches, laid around this one. That gives every percentile and
    the chance of any amount from one table.
"""

import os

import numpy as np

LEADS = np.arange(3, 61, 3)                # forecast hours, the member files' useful step
VARS = ('tmp', 'wnd')                      # deg F, mph
TAU_DAYS = 14.0                            # e-folding memory
BIAS_PRIOR = 4.0                           # forecasts' worth of "no bias" every place starts with
SMOOTH_MIN = {'tmp': 0.7, 'wnd': 0.7}      # smallest sd ever claimed

# Precipitation: square root of inches
RESID = np.linspace(-3, 3, 301)            # residual bin edges
AMOUNT = np.array([-1, 0.01, 0.1, 0.2, 0.32, 0.45, 0.6, 0.8, 1.05, 1.4, 99])   # member-mean bins
SPREAD = np.array([-1, 0.25, 0.6, 99])     # member sd / mean bins
KINDS = ('step', 'total', 'snow')          # 3 h amount, amount since the run began, snow depth over a day
MIN_COUNT = 150.0                          # below this a table cell leans on its neighbours
ZBINS = np.linspace(-6, 6, 241)            # standardized error bins (temperature, wind)
PCTS = (0.1, 0.25, 0.5, 0.75, 0.9)


def new_state(ny, nx):
    nl = len(LEADS)
    return {
        't': np.array(0.0),                                                   # newest outcome learned (epoch s)
        'land': np.array(1),                                                  # spreads and tables from US land alone
        'err': np.zeros((len(VARS), 8, ny, nx), np.float32),                  # by hour of day (UTC / 3)
        'cnt': np.zeros((len(VARS), 8, ny, nx), np.float32),
        'reg': np.zeros((len(VARS), nl, 5)),                                  # sums of 1, s2, s2^2, r2, s2*r2
        'z': np.zeros((len(VARS), nl, len(ZBINS) - 1), np.float32),
        'wet': np.zeros((len(KINDS), nl, len(AMOUNT) - 1, len(SPREAD) - 1, len(RESID) - 1), np.float32),
        'track': np.zeros((len(VARS) + len(KINDS), nl, 4)),                   # n, inside 80%, below, above
    }


def save(path, state):
    tmp = path + '.tmp'
    with open(tmp, 'wb') as fp:
        np.savez_compressed(fp, **state)
    os.replace(tmp, path)


def load(path, seed=None):
    """The saved state, or None when there is none, it is damaged, or it was made for another layout."""
    try:
        with np.load(path) as z:
            s = {k: z[k] for k in z.files}
        if seed is not None and 'land' not in s:
            s = renew(s, seed)
        want = new_state(*s['err'].shape[2:])
    except Exception:  # noqa: BLE001 - a truncated zip raises its own kinds
        return None
    return s if s.keys() == want.keys() and all(s[k].shape == want[k].shape for k in want) else None


def renew(old, seed):
    """What a server learned before 'land' was kept: its spreads and tables were part sea, Canada and Mexico, which
    made the odds of rain too low and the temperature ranges too narrow in the US. Its local errors stay."""
    return {**seed, **{k: old[k] for k in ('err', 'cnt', 't')}}


def lead_index(h):
    return int(np.clip(round(h / 3) - 1, 0, len(LEADS) - 1))


def age(state, t):
    """Fade what was learned to time t (epoch s). After a long gap only the local errors fade for all
    of it (they are weather); the spreads and tables fade two days' worth, or a pause would empty them.
    Snow has no live truth to renew it, so its table keeps."""
    last = float(state['t'])
    if last and t > last:
        days = (t - last) / 86400
        for k in ('err', 'cnt', 'reg', 'z', 'wet', 'track'):
            f = np.exp(-(days if k in ('err', 'cnt') else min(days, 2)) / TAU_DAYS)
            if k == 'wet':
                state[k][:KINDS.index('snow')] *= f
            else:
                state[k] *= f
    state['t'] = np.array(max(last, float(t)))


# ============ Temperature and wind ============

def bias(state, var, vh, at=None):
    """Expected error (forecast minus truth) by place for a UTC valid hour; `at` = (j, i) picks points.
    Neighbouring hours of the day count for half: one missed analysis must not leave a hole."""
    v = VARS.index(var)
    pick = (slice(None), slice(None)) if at is None else at
    e = c = 0
    for dh, w in ((0, 1.0), (-1, 0.5), (1, 0.5)):
        k = (vh // 3 + dh) % 8
        e = e + w * state['err'][v, k][pick]
        c = c + w * state['cnt'][v, k][pick]
    return e / (c + BIAS_PRIOR)


def spread(state, var, lead, s2):
    """Learned sd for member variance s2 at a lead: sqrt(a + b s2) by least squares."""
    n, sx, sxx, sy, sxy = state['reg'][VARS.index(var), lead_index(lead)]
    if n < 100:
        # nothing learned yet: what the first weeks of verification showed at 36 h, grown with lead
        a, b = {'tmp': (2.2, 1.8), 'wnd': (3.0, 1.6)}[var]
        a *= 0.6 + lead / 60
    else:
        d = n * sxx - sx * sx
        b = float(np.clip((n * sxy - sx * sy) / d, 0, 10)) if d > 1e-9 else 0.0
        a = max((sy - b * sx) / n, 0.0)
    return np.maximum(np.sqrt(a + b * np.asarray(s2)), SMOOTH_MIN[var])


def z_quantiles(state, var, lead, pcts=PCTS):
    """Quantiles of (truth - center) / sd; a normal's until enough has been seen."""
    h = state['z'][VARS.index(var), lead_index(lead)]
    normal = np.interp(pcts, (0.1, 0.25, 0.5, 0.75, 0.9), (-1.2816, -0.6745, 0, 0.6745, 1.2816))
    n = float(h.sum())
    if n < 500:
        return normal
    return np.interp(pcts, np.concatenate([[0], np.cumsum(h) / n]) + np.arange(len(ZBINS)) * 1e-12, ZBINS)


def learn_smooth(state, var, valid, lead, mean, s2, truth, weight=1.0, known=None, where=True):
    """Score, then learn from, one forecast field against its analysis (same shape; NaN is skipped).
    weight: what it adds to the local error, as runs verifying at the same hour share one outcome.
    known: bias() from before that hour's first run was learned, or the later runs would be scored
    with their own answer in hand. where: the cells the spread is learned from; the local error is learned in all."""
    v, L, vh = VARS.index(var), lead_index(lead), int(valid // 3600 % 24)
    seen = np.isfinite(mean) & np.isfinite(truth) & np.isfinite(s2)
    ok = seen & where
    if not ok.any():
        return
    c = mean - (bias(state, var, vh) if known is None else known)
    sd = spread(state, var, lead, s2)
    z = ((truth - c) / sd)[ok]
    lo, hi = z_quantiles(state, var, lead, (0.1, 0.9))
    state['track'][v, L] += [z.size, np.sum((z >= lo) & (z <= hi)), np.sum(z < lo), np.sum(z > hi)]
    state['z'][v, L] += np.histogram(np.clip(z, -5.99, 5.99), ZBINS)[0]
    r2, x = ((truth - c)[ok].astype(float)) ** 2, s2[ok].astype(float)
    state['reg'][v, L] += [x.size, x.sum(), (x * x).sum(), r2.sum(), (x * r2).sum()]
    k = vh // 3
    state['err'][v, k][seen] += weight * (mean - truth)[seen]
    state['cnt'][v, k][seen] += weight


def smooth_quantiles(state, var, valid, lead, mean, s2, at=None, center=None, pcts=PCTS):
    """(center, [quantile per pct]). A center given (the forecast on the page) carries the same errors."""
    c = mean - bias(state, var, int(valid // 3600 % 24), at) if center is None else center
    sd = spread(state, var, lead, s2)
    q = [c + z * sd for z in z_quantiles(state, var, lead, pcts)]
    if var == 'wnd':
        q = [np.maximum(0, x) for x in q]
    return c, q


NUDGE_H = 10                                # hours ahead at which the current error has nothing left to say


def nudge(t, line, q, at, err):
    """The temperature line and its ranges (last axis: epochs t) less the error `err` they have at the hour `at`,
    fading over NUDGE_H either side. At 801 airports: 2.24 F off without, 1.65 F with it 1-3 h ahead, 2.35 and 2.11
    at 4-6 h. Wind gained under 0.1 mph from the like."""
    c = 0.9 * np.clip(1 - np.abs(np.asarray(t) - at) / 3600 / NUDGE_H, 0, 1)
    return line - c * err, line - c * err + np.sqrt(1 - c * c) * (q - line)


def west(lon):
    """0 east of 102 W to 1 west of 106 W, where cold nights and gusts go further past the forecast."""
    return float(np.clip((-102 - lon) / 4, 0, 1))


def windows(day, lon):
    """(sign, from, to, how far it may end early, offset, widening) of the low and the high of the UTC day at epoch
    `day`. A thermometer's extremes go past the line, which is learned from analyses on the hour: by 2 F, and
    further on western nights (METAR and GHCN, 800 airports, Oct-Dec 2026)."""
    w = west(lon)
    return ((-1, day, day + 15 * 3600, 3 * 3600 if lon > -104 else 0, 2 + w, 1.2 + 0.35 * w),
            (1, day + 12 * 3600, day + 86400, 0, 2, 1))


def bend(t, line, q, knots, lon):
    """The temperature line and its ranges taken through each day's high and low, fading out 3 h either side.
    t: epochs an hour or three apart; line; q: (4, n) its p10 p25 p75 p90, NaN past the ensemble; knots: the
    ensemble's own hours. Where they only pass a window's edge, still rising or falling, it stays: asked of those hours
    alone, so the hourly page and the 3-hourly one bend the same extremes."""
    n, off, k, g = len(t), np.zeros(len(t)), np.ones(len(t)), round(10800 / (t[1] - t[0]))
    ok, on = np.isfinite(line) & np.isfinite(q).all(0), np.isin(t, knots)
    for day in range(int(t[0] // 86400) * 86400, int(t[-1]), 86400):
        for s, a, b, early, o, wide in windows(day, lon):
            j = np.flatnonzero((t >= a) & (t <= b) & ok)
            if len(j) < 2 or t[j[-1]] < b - early:
                continue
            i, h = j[np.argmax(s * line[j])], j[on[j]]
            m = h[np.argmax(s * line[h])] if len(h) else 0
            if not (g <= m < n - g and s * line[m - g] <= s * line[m] >= s * line[m + g]):
                continue
            near = np.clip(1 - abs(t - t[i]) / 10800, 0, 1)
            off += s * max(0, s * line[m] + o - s * line[i]) * near
            k = np.maximum(k, 1 + (wide - 1) * near)
    return line + off, line + off + k * (q - line)


# ============ Precipitation and snow ============

def looks(members, weights=None):
    """(mean, sd) across members (first axis) of the square root of inches. weights: like members, 0 for one to leave out."""
    g = np.sqrt(np.maximum(members, 0))
    if weights is None:
        return g.mean(0), g.std(0)
    g = np.where(weights > 0, g, 0)
    m = (weights * g).sum(0)
    return m, np.sqrt((weights * (g - m) ** 2).sum(0))


def cell(m, s):
    return (np.clip(np.searchsorted(AMOUNT, m, side='left') - 1, 0, len(AMOUNT) - 2),
            np.clip(np.searchsorted(SPREAD, s / np.maximum(m, 1e-3), side='left') - 1, 0, len(SPREAD) - 2))


def residuals(state, kind, lead, a, b):
    """Error histogram for one table cell, thin cells filled from the same amount at any disagreement,
    then from nearby leads, then from the next amounts; None when nothing was ever learned."""
    w, L = state['wet'][KINDS.index(kind)], lead_index(lead)
    h = w[L, a, b].astype(float)
    for more in (lambda: w[L, a].sum(0), lambda: w[max(0, L - 2):L + 3, a].sum((0, 1)), lambda: w[:, a].sum((0, 1)),
                 lambda: w[:, max(0, a - 1):a + 2].sum((0, 1, 2)), lambda: w[:, max(0, a - 3):a + 4].sum((0, 1, 2))):
        n = h.sum()
        if n >= MIN_COUNT:
            break
        x = more().astype(float)
        if x.sum() > n:
            h += x * min(1.0, (MIN_COUNT - n) / x.sum())
    return h if h.sum() > 0 else None


def _curve(h):
    """(cumulative share, residual) of a histogram, to interpolate either way."""
    return np.concatenate([[0], np.cumsum(h) / h.sum()]), RESID


def wet_quantiles(state, kind, lead, m, s, pcts=PCTS):
    """Inches at each pct for one place's (m, s) from looks(), or None untrained."""
    h = residuals(state, kind, lead, *(int(x) for x in cell(m, s)))
    if h is None:
        return None
    cum, r = _curve(h)
    q = np.interp(pcts, cum + np.arange(len(cum)) * 1e-12, r)
    return [float(max(0, m + x) ** 2) for x in q]


def wet_chance(state, kind, lead, m, s, inches):
    """Chance (0-1) of at least `inches`, or None untrained."""
    h = residuals(state, kind, lead, *(int(x) for x in cell(m, s)))
    if h is None:
        return None
    cum, r = _curve(h)
    return float(1 - np.interp(np.sqrt(inches) - m, r, cum))


def learn_wet(state, kind, lead, m, s, truth):
    """Score, then learn from, precipitation: looks() of the members against truth (inches)."""
    ok = np.isfinite(truth) & np.isfinite(m) & np.isfinite(s)
    if not ok.any():
        return
    m, s = m[ok], s[ok]
    a, b = cell(m, s)
    o = np.asarray(truth)[ok]
    r = np.clip(np.sqrt(np.maximum(o, 0)) - m, -2.99, 2.99)
    k, L = KINDS.index(kind), lead_index(lead)
    # The track record counts places where rain was forecast: dry days nobody doubted would
    # flatter it, and picking places by what fell would count only the surprises
    for i in range(len(AMOUNT) - 1):
        for j in range(len(SPREAD) - 1):
            c = (a == i) & (b == j)
            if not c.any():
                continue
            h = residuals(state, kind, lead, i, j)
            if h is not None:
                cum, e = _curve(h)
                lo, hi = np.interp((0.1, 0.9), cum + np.arange(len(cum)) * 1e-12, e)
                lo2, hi2 = np.maximum(0, m[c] + lo), np.maximum(0, m[c] + hi)
                g = np.sqrt(np.maximum(o[c], 0))
                wet = m[c] ** 2 > 0.05
                under, over = g < lo2 - 0.03, g > hi2 + 0.03
                state['track'][len(VARS) + k, L] += [wet.sum(), (wet & ~under & ~over).sum(), (wet & under).sum(), (wet & over).sum()]
    np.add.at(state['wet'][k, L], (a, b, np.digitize(r, RESID) - 1), 1)


def track(state):
    """{name: {n, inside, below, above, by_lead: [[lead, share inside]]}}: how often the 80% ranges held."""
    out = {}
    for i, name in enumerate(VARS + KINDS):
        t = state['track'][i]
        n = t[:, 0].sum()
        if n < 1:
            continue
        inside, below, above = (float(t[:, k].sum() / n) for k in (1, 2, 3))
        out[name] = {'n': int(n), 'inside': round(inside, 3), 'below': round(below, 3), 'above': round(above, 3),
                     'by_lead': [[int(h), round(float(r[1] / r[0]), 3)] for h, r in zip(LEADS, t) if r[0] >= 1]}
    return out
