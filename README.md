# WX-Plumes

Self-hosted weather for any address in the lower 48 and Hawaii, from NOAA's public model data: an overview page, ensemble
plumes, and a live radar map with a nowcast. It answers in odds that hold up ("93% chance of at least
3" of snow by Wednesday night"), because every range is learned from how past forecasts turned out.

NOAA retired SREF, which this app was first built on, on October 6, 2026. The ensemble here is its
successor, REFS: see [REFS-MIGRATION.md](REFS-MIGRATION.md).

## Features

- **Overview** (`/`): observed conditions, the next hours by the minute, 48 hours, 11 days with
  ranges, alerts, the odds of each rain and snow amount, and of thunderstorms, hail, damaging wind, a freeze,
  strong gusts, ice, and rain turning to snow; lightning nearby as it strikes; during a storm, how much fell, how much
  is to come, when it is heaviest and when it ends; what changed in the forecast since your last visit
- **Plumes** (`/plumes`) at any address in the lower 48 and Hawaii: every REFS member, the deterministic
  RRFS, a best estimate, and the range it lands in 8 times in 10; the three previous runs to compare;
  a precipitation-type timeline; share links and PNG export
- **Radar** (`/radar`): MRMS and NEXRAD, model fields, a 2-hour nowcast; MapLibre GL + OpenFreeMap, no API keys
- **Push alerts** on your phone or computer: rain or snow about to start, lightning nearby, or the odds of an amount you choose
- **Alerts for your own app** to poll: rain about to start, or the odds of an amount passing a threshold
- PWA with offline support, light and dark, self-hosted libraries and no CDNs

## How the ranges are made

The five REFS members agree with each other far more than with the weather: their own 10-90% range held
the outcome 27-42% of the time in our tests, not 80%. So the extractor scores every forecast once its hour
has been observed (RTMA for temperature and wind, gauge-corrected radar for rain) and builds the next
ranges from those errors, in the United States only: learned over the sea, Canada and Mexico as well, the 80%
range of temperature held 71% in the US. The best estimate is the ensemble mean and NBM averaged, less the local error lately.

A run comes every 6 hours. Between runs the forecast moves with the hour, where that made it better:

- **Temperature**: what the newest hourly analysis says the forecast is off by comes off the next 9 hours, less
  each hour. At 801 airports the error went from 2.24 to 1.65 F 1-3 h ahead and from 2.35 to 2.11 F at 4-6 h.
- **Rain amounts**: the members, NBM and the newest hourly HRRR in shares of 50, 25 and 25% (past HRRR's
  18 hours the members carry its share on).
- Not wind, which gained under 0.1 mph, or snow, which nothing hourly made better.

How often the 80% ranges held on forecasts from 2026 they had not learned from:

| | |
|---|---|
| Temperature, wind | 79-80%, 80-81% |
| Rain in the next 24 h and 48 h, at gauges (October, November) | 86%, 84% |
| Snow in 24 h (November) | 84-86% |

At those gauges the odds of 0.1 to 1 inch in 24 hours missed by 10-13% less than those of the members alone with the
ranges learned everywhere, and what was said to be 50% happened 54-60% of the time instead of 62-69%.
In December the best estimate missed by 1.4-2.0 F and 2.0-2.5 mph on average: 9-17% less than NBM up to 36 h,
21-22% less than RRFS after.

Daily rows and the other odds, against airport stations in the lower 48, October to mid-December 2026 unless noted:

| | |
|---|---|
| Lows, highs to 60 h | the range held 80-83%, 77-87% by region and season (lowest: lows in the plains, highs in the West) |
| Freeze | what happened was within about 2 points of the odds |
| Gusts over 40 and 50 mph, two days | from the members' and NBM's strongest gust; the same odds fit both |
| Rain to snow, next 24 h | the part of the day was right 2 times in 3 |
| Ice, to 54 h | NOAA's own chance. It came in 18% of windows marked "Slight chance", 37% marked "Possible" |
| Rain, days 3-7 (May to December) | the range held 89%, but 33% on days with an inch or more |
| Snow, days 3-7 (four seasons) | none to twice NBM's amount: held 85-91% |

Storm mode, in the lower 48, from when a quarter inch or two inches of snow is on the way until six dry hours, against
gauge-corrected radar, September to December 2026 (snow against observers, some of it January to March):

| | |
|---|---|
| Fallen so far | hourly radar with gauges, good to about 30% from an inch up, 50% at a quarter to half an inch |
| Still to come | the range held 90% by the last hour given, 83% until six dry hours |
| Ends | between the hours given 85-87% of the time, 81% at gauges. When it is wrong it is mostly later |
| Starts | between the hours given 81% of the time |
| Heaviest 3 hours | the hours named had at least half the rain of the heaviest three 74% of the time when that is now, 66% when it is later |
| Snow so far, snow total | the range held 83-90%, 86%: the total on 23 days only |

Thunderstorms, in the lower 48, against flashes seen from space (GOES GLM) and reports of hail and wind (NCEI
Storm Events), on days not used to set them:

| | |
|---|---|
| Thunderstorm, 6 h and day | NOAA's own probability, brought from "within about 19 miles" to lightning within 10. On 14 days, 20-30% came true 26% of the time and 50-60% 55%; less is given in the Southeast and more in the West for the same NOAA number |
| "Thunderstorms possible" on an hour | 30% or more and rain in that hour: right 34% of the time and catches 18% of the hours, against 45% and 1% for the simulated echo it replaces |
| Hail 1 in or more, within 25 miles | the Storm Prediction Center's day 1 and 2 outlooks. Their 5, 15, 30 and 45% came true 5, 16, 35 and 57% of the time, 2021 to May 2025 |
| Damaging wind, within 25 miles | the same: 9, 25, 47 and 70%, and 2.5 times as often in the Northeast as in the West, so a place gets its own |
| Lightning in the next 30 min, within 10 miles | the chance held within 5 points at every level |

- REFS members are archived from September 10, 2026 on: spring and summer are untested. The ranges keep learning.
- Chances are shown to 5 points, and never as 0 or 100%. With HRRR in them the odds of rain move by 3-4 points from
  an hour to the next, one time in ten by more than 10.
- Storm mode says nothing of ice or sleet, and in the mountains the radar misses rain and snow.
- The range is for the hour as RTMA has it. Single thermometers land in the hourly one about 76% of the time;
  the daily low and high are fitted to thermometers.
- Hail and wind odds count reports, which are fewer at night and where few people live. The wind ones are
  mostly of damage. "Within 25 miles" is 7 to 15 times likelier than within 5.
- Past day 5 the odds of a thunderstorm are barely better than the season's average. The West Coast's run low.
- Live lightning is strikes that reach the ground. In 38% of storms none did within 10 miles in the first half hour.
- Gusts over 40 and 50 mph are the wind of the pattern, not of thunderstorms. Western mountains are the weakest spot for gusts and
  temperature.
- No ice shown does not mean no ice: 38-64% of the 6-hour windows that had some had no chance shown.
- Snow has no live observations to learn from. Its table is trained once (`extractor/train_snow.py`), and the
  odds of rain turning to snow were not tested in midwinter or spring.
- Hawaii uses the mainland's spreads with no local correction, untested there, is not updated between runs, and has
  none of the odds in the second table, nor storm mode.
- No Alaska or Puerto Rico: the forecast models used here do not cover them.

`curl extractor:3002/track` inside the network shows how often the ranges are holding now.

## Quick Start

```bash
cp .env.example .env   # set ADMIN_PASSWORD to enable /admin
docker compose up -d
```

The app will be available at http://localhost:8091

## Architecture

```
frontend (nginx:alpine)
    - Serves static HTML/CSS/JS, proxies /api/* to backend
    - Resolves the real client IP from X-Forwarded-For (Cloudflare/tunnel/caddy)

backend (node:alpine)
    - Express API: forecasts, plumes and odds from the extractor, station history,
      air quality, place search, alerts, radar tiles, link-preview cards

extractor (debian + ecCodes, internal)
    - Cuts places out of NOAA's GRIB2 files, keeps the REFS members, learns the ranges,
      renders radar and fields, runs the nowcast
```

## Configuration

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| ADMIN_USERNAME | admin | Admin panel login |
| ADMIN_PASSWORD | (unset) | Admin panel password; `/admin` is disabled until set |
| PORT | 3001 | Backend server port, when run without Docker |
| GOOGLE_POLLEN_KEY | (unset) | Google Pollen API key; the pollen card stays empty without it |
| PUSH_CONTACT | the site's address | Whom push services can contact about your alerts: an `https://` or `mailto:` address |

### Disk and bandwidth

The extractor keeps every REFS member of the last 30 hours in `data/`: about 220 MB a run, 1.3 GB in all,
plus up to 6 older runs visitors ask for (another 1.3 GB) and about 2 GB of map fields and daily forecasts. There are four runs a
day, each fetched once: 0.9 GB and a minute or two each, so about 3.5 GB a day before the map fields. The odds of
thunderstorms add about 50 MB a day, lightning and the Storm Prediction Center's outlooks under 10, the hourly updates
340 (temperature 145, NBM's rain and snow 75, HRRR's rain 120) and storm mode 180, or 270 from October to May. Leave
1 GB free for the fetching. Cloud from the satellites is another 2.4 GB a day, but only while something has asked for it
within the last day; its three hours stay in memory, about 60 MB. What it has learned is `data/refs-calibration.npz`; without it, it starts from the shipped
`extractor/seed.npz`. One from before the ranges were learned in the US only keeps its local errors and takes the
rest from the seed. A `data/cache.json` left from the SREF days can be deleted.

To rebuild the seed: `members.py train` on a cold and on a warm month, `members.py mix` the two, then
`train_snow.py`, which also makes `us_mask.npz`. Each file's first lines say how.

### Alerts

A device can ask to be told, per place, when rain or snow is about to start (5 to 60 minutes ahead), and
when the chance of at least some amount reaches a percent, or when lightning has struck within 15 miles
(lower 48). The backend checks each place every 2 to 4 minutes for rain, 2 for lightning, 30 for odds, and
sends one alert per wet spell or storm (of odds, another only when they fell and came back 10 points higher); one of lightning is over after half an hour without a strike that near. From 10 PM to 7 AM at the
place it sends nothing: odds that still hold at 7 are told then. Quiet hours can be turned off.

- **It needs HTTPS** (a tunnel or a reverse proxy; `localhost` works for trying it out).
- **On iPhone and iPad** the app must be added to the Home Screen and opened from there (iOS 16.4 or later).
- **Lightning alerts are not a safety system.** In ten summer days they came before the first flash within
  10 miles 35% of the time and by ten minutes after it 63%; with 27% of them, none came within 10 miles.
- **What is stored**: `data/push.json` has each device's push address and keys, the site address it signed up
  at, its alerts (the place's name and its position to 2 decimals, about a kilometer) and what it was last
  told. No accounts, no IP addresses. `data/vapid.json` has the server's keys: keep it, since without it every
  device has to turn alerts on again. Both are readable by the backend's user only.
- **Who sees what**: messages go through the browser maker's push service (Google, Mozilla, Apple or
  Microsoft), encrypted so that only the device can read them.
- **To turn it off** on a device, remove its alerts in the app's settings: the server forgets it. Blocking
  notifications or uninstalling works too: the server forgets the device the next time it has something to send.
  To turn it off for everyone, stop the backend and delete `data/push.json`.

### Admin panel

`/admin` edits the site name/description, favicon, analytics snippet, custom CSS
and the plume page's airport buttons. Any other place can be typed in the header.

### Cloudflare Tunnel Deployment

```bash
# Start the app
docker compose up -d

# Create tunnel pointing to port 8091
cloudflared tunnel --url http://localhost:8091
```

## Development

### Local Development (without Docker)

Backend:
```bash
cd backend
npm install
npm test
node server.js
```

Frontend:
```bash
cd frontend
# Serve with any static server, e.g.:
npx serve .
```

Tests (GitHub Actions runs them on every push):
```bash
(cd backend && npm test)
for t in forecast charts radar-gl; do node frontend/$t.test.cjs; done
docker build -t extractor extractor
for t in test_members test_rain test_storms test_sky test_fields test_forecast_crops; do
  docker run --rm -v "$PWD/extractor:/src:ro" extractor python3 /src/$t.py
done
```

### Project Structure

```
sref-viewer/
  docker-compose.yml
  README.md
  LICENSE
  backend/
    server.js          # Express API
    test.js            # Pure logic and what routes refuse
    push.test.js       # Alerts end to end, against a local push service
  extractor/
    extractor.py       # HTTP service: forecasts, fields, radar, nowcast
    members.py         # The REFS members: fetch, store, read at a point, odds
    calibrate.py       # Learned ranges (pure numpy)
    rain.py            # Rain and snow by the hour, and the storm under way
    storms.py          # Thunderstorm odds, hail and wind outlooks, lightning
    sky.py             # Cloud from the GOES satellites
    storm_wind.json    # How much likelier a report of damaging wind is, by place
    grib.py            # Fetching and grid math
    seed.npz           # The calibration it ships with
    us_mask.npz        # Where it is learned
    train_snow.py      # Rebuilds the snow part of it
    stations.json      # Airport codes
  frontend/
    overview.html, index.html (plumes), radar.html, admin.html
    nginx.conf
    sw.js              # Service worker (offline shell + forecast data, alerts)
    css/
    js/
      overview.js      # Overview page
      forecast.js      # Conditions, sentences, sun and moon (pure)
      app.js           # Plume page
      charts.js        # Chart.js rendering and PNG export
      radar.js         # Radar page
      push.js          # This device's alerts: subscribe, save, test (no UI)
      config.js, api.js, units.js, zone.js, signal.js, site.js
  tools/
    gen-icons.js       # Regenerates the PWA icons
```

## API Endpoints

### Frontend (port 8091)

- `GET /?at=lat,lon` - Overview
- `GET /plumes?at=lat,lon&name=` or `?station=JFK` - Plumes
- `GET /radar` - Live radar map
- `GET /admin` - Admin panel
- `GET /api/*` - Proxied to backend

### Backend (port 3001)

- `GET /health` - Health check
- `GET /api/settings` - Public site settings
- `GET /api/refs/:place/:run/:param?date=YYYY-MM-DD` - REFS plume at an airport code or `lat,lon`; runs
  00/06/12/18. `param` is one of `3hrly-TMP`, `3h-10mWND`, `Total-QPF`, `3hrly-QPF`, `Total-SNO`,
  `3hrly-SNO`, `ptype`, or `all`. A param is `{line: [{x, y}]}` (x epoch ms), a line per member (`M01`...)
  and `RRFS`; the points of `Mean`, the best estimate, also have p10/p25/p75/p90, except in `3hrly-SNO`,
  where it is the plain mean of the members. `ptype` is `[{x, snow, rain, zr, ip}]`, the share of the runs
  with each type. `all` is `{param: ...}` with every one of them. 202 `{building: true}` while the run is
  being fetched: ask again. 404 when it is not published.
- `GET /api/odds?lat=&lon=` - `{from, times, rain: {chance: {"0.5": [...]}, range: [p10, p50, p90]}, snow}`:
  the chance (0-1) of at least each amount, in inches, by each time (epoch s), counting from `from`, the current hour.
  `rain` includes melted snow.
- `GET /api/odds/notify?lat=&lon=&rain=0.5&chance=60` - For app notifications: `{notify, chance, kind,
  amount, by, text}`. `rain` 0.1-3 or `snow` 1-12 (inches); `notify` is true when the chance is at least
  `chance` percent (5-95, 60 by default); `text` reads "70% chance of at least 0.5 in of rain by Thursday
  9 AM" ("of rain and melted snow" when snow may be part of it), the first hour with that chance. Chances are to 5
  points. They change every hour: poll every 30 minutes or so, and after notifying wait for `chance` to drop 10 points
  below yours before notifying again. 503 when there are no odds.
- `GET /api/place/:place` - `{lat, lon, tz}` of an airport code or `lat,lon`
- `GET /api/refs/status/:run?date=YYYY-MM-DD` - what the extractor is doing for a
  cycle being built (drives the status-bar progress while a cold cycle loads)
- `GET /api/radar/cloud/frames` - `{frames: [{time}], bounds, step, source}`: cloud from GOES-18 and 19, a frame every 10
  minutes for 3 hours. Empty for a minute or two if nobody has asked for a day
- `GET /api/radar/cloud/:time/crop.png?w=&s=&e=&n=&step=` - its tops, RGB: height in 100 m (0 clear, 255 not seen), share of
  cloud (0-255), temperature as (K - 180) / 0.6 (255 not seen). `flow.png` is the motion to that frame from the one
  before, in cells per 2 minutes x 8, + 128, a texel for 8 x 8 pixels. `X-Crop: west,south,east,north,step,cell`
- `GET /api/radar/strikes` - `{span: 300, frames: [{time, cells: [[lat, lon]]}]}`: lightning to the ground in the 5
  minutes up to each time, for 2 hours, on the radar's 0.01° grid (lower 48). Not flashes within a cloud
- `GET /api/radar/frames` - LibreWXR frame index (60s shared cache)
- `GET /api/radar/tile/:time/:z/:x/:y.png?fc=` - Radar tile proxy: cached 3h, and the
  NYC viewport (z7-8) is pre-rendered for every new frame within a couple of minutes of it appearing
- `GET /api/radar/field?mode=now|hourly|extended&field=` - frames of a map field, its legend and grid. Fields:
  tmp, dpt, wind, gust, cloud, qpf, snowtot, and from the model only `snowdep` (snow on the ground, in) and
  `smoke` (fine smoke near the ground, µg/m³)
- `GET /api/radar/field/:name/:src/:date/:cycle/:fh/grid.bin` - a frame's numbers: int8 by rows from the north,
  -128 off the grid, times the field's `scale`; `wind` and `gust` u then v in 0.5 m/s; gzip of successive differences.
  The whole map every 0.1°, or with `w,s,e,n` (at most 10° a side) and `step=0.025|0.05` a part of it close up,
  out to whole degrees: `X-Grid: west,north,step,nx,ny`
- `GET /api/radar/alerts?lat=&lon=&radius=` - Weather warning polygons (GeoJSON, 2min shared cache)
- `GET /api/nowcast?lat=&lon=` - Rain and snow in the next 2 hours, a minute at a time from the
  newest radar scan (`time`, epoch s): the radar moved along its motion, handing over to HRRR's
  15-minute forecast between 60 and 120 min. `rate[121]` (liquid-equivalent mm/h, the median of a
  patch that widens with the lead; wet at 0.45+), `dbz[121]` (its rain-equivalent reflectivity),
  `p[121]` (share of the patch wet), `kind[121]` (only when any is not rain: rain | snow | wet snow |
  sleet | freezing rain; the radar's type from NEXRAD or MRMS PrecipFlag, sleet and freezing rain
  from HRRR only), `snow[121]` (only when any is snow or wet snow), and
  `rain: {start, end, kind, rate, peak} | null` (epoch s; start null = falling now, end null = past
  2 hours; kind the spell's worst; rate its peak mm/h; peak light | moderate | heavy, snow on its own
  scale). `hrrr: {run, step: 900, times, rate, dbz, p, kind?, snow?} | null` is HRRR alone every 15
  minutes to 6 hours ahead. `lightning: {time, km, bearing, recent, coming, p30, p60} | null` (lower 48): the
  nearest strike of the last 5 minutes (`recent`), else of the last 30, whether the storm is on its way, and the
  chance (%) of one within 10 miles in the next 30 and 60 minutes; `km` null with none anywhere, null as a whole
  when there is no fresh news of any. Cached 60 s; `{stale: true}` when the radar feed is behind.
- `GET /api/nowcast/notify?lat=&lon=&within=20` - For app notifications: `{notify, raining, text,
  start, end, peak, kind, rate, snow, scan}`. `notify` is true when rain, snow or ice starts within
  `within` minutes (5-60) and it is dry now; `text` is the page's sentence ("Heavy snow starting in
  12 min, for about 40 min, up to 1.2 in an hour"). Notify once per wet spell: after notifying, wait
  until `raining` has been true and `raining` and `notify` have gone false before notifying again.
  503 when the radar is stale (never notify then).
  Poll no more than every 2 minutes (a scan every 2).
- `/api/push/*` - Push alerts (`frontend/js/push.js` is the client). A device's push endpoint works like a
  password, so it goes in the body of a POST, never in a URL. Errors are `{error}`; 429 when asked too often.
  - `GET key` - `{key}`, the VAPID public key to subscribe with; 503 when alerts are off
  - `POST save` `{subscription, alerts, quiet: true, precip: "in" | "mm", clock: "12" | "24"}` - Replaces the
    device's alerts and answers `{alerts, quiet, precip, clock}` as stored; the last two are the units its
    messages are written in. `subscription` is the browser's `PushSubscription`; an alert is
    `{type: "soon", lat, lon, name, within: 20}`, `{type: "lightning", lat, lon, name}` or `{type: "odds", lat, lon, name, kind: "rain" | "snow",
    amount, chance: 60}`, with the limits of the two endpoints above. Up to 20 alerts at 5 places. A new
    device is first sent "Weather alerts are on", and is not stored if that fails (410, 502). An empty list
    deletes the device.
  - `POST get` `{endpoint}` - `{alerts, quiet, precip, clock}`; no alerts for a device it does not know
  - `POST delete` `{endpoint}`, `POST test` `{endpoint}` - `{ok: true}`
  - `POST move` `{from, subscription}` - The alerts of the old endpoint `from` move to a new one

### Extractor (internal, port 3002)

- `GET /plume?lat=&lon=&date=YYYYMMDD&cycle=00` - Every member at a point, the best estimate and its ranges
- `GET /odds?lat=&lon=`
- `GET /track` - How often the 80% ranges have held lately, by variable and lead
- `GET /status?date=YYYYMMDD&cycle=00` - Build progress for a cycle
- `GET /stations` - Airport codes and where they are
- `GET /nowcast/score` - How the nowcasts verified (`data/nowcast-score.json`), for `radar` alone,
  `hrrr` alone, the served `blend`, and `radar@<growth>` for each patch growth run side by side:
  per lead `{hit, miss, false, dry}` out to 2 hours, onset error (`abs_err / n` = mean minutes
  off), `type` per lead `{same, diff}` (snow or not, where both were wet), and the same per
  training place under `places` (New York, Atlanta, Athens GA, Augusta GA/SC, Los Angeles).
  Training runs itself: counts fade with a 30-day half-life, and once a lead has 20+ wet cases
  (correct-dry does not count) the scores set the radar/HRRR weight there and pick the growth
  that verifies best; `learned` shows what is being served. All-dry forecasts wait for scoring
  as a single number, and waiting forecasts are saved across restarts.

### Operational niceties

- Asset URLs are stamped with a per-build version at Docker build time -
  deploys are immediately visible through CDNs/browser caches with no manual
  cache busting.

## Data Sources

- REFS members, RRFS: [NOAA RRFS on AWS Open Data](https://registry.opendata.aws/noaa-rrfs/)
- NBM, RTMA, HRRR, MRMS: NOAA on AWS Open Data; NEXRAD Level 3: Unidata on AWS
- Hail and wind outlooks: [Storm Prediction Center](https://www.spc.noaa.gov/); lightning strikes: MRMS (NLDN)
- Cloud: [NOAA GOES-18 and GOES-19 on AWS Open Data](https://registry.opendata.aws/noaa-goes/)
- Snow measurements for training: [GHCN-Daily](https://www.ncei.noaa.gov/products/land-based-station/global-historical-climatology-network-daily)
- Radar tiles: [LibreWXR](https://librewxr.net/) (CC-BY-4.0, self-hostable)
- Basemap: [OpenFreeMap](https://openfreemap.org/) (OpenMapTiles / OpenStreetMap)

## Browser Support

- Chrome, Firefox, Safari, Edge (latest versions)
- iOS Safari, Chrome for Android
- Requires JavaScript enabled

## License

MIT License. See LICENSE file for details.
