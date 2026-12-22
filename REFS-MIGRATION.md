# From SREF to REFS

NCEP retired SREF on October 6, 2026 at 12Z, together with NAM, HREF, HiresW and NAM MOS. The app now
runs on its successor, **REFS**, the ensemble of the Rapid Refresh Forecast System (RRFS).

- SCN 26-47 (retirements): https://www.weather.gov/media/notification/pdf_2026/scn26-47_Retirement_of_NAM_SREF_HREF_HiresW_NAM_MOS.pdf
- SCN 26-48 (RRFS/REFS): https://www.weather.gov/media/notification/pdf_2026/scn26-048_RRFS_and_REFS_Implementation.aab.pdf

| | SREF | REFS |
|---|---|---|
| Cycles | 03Z / 09Z / 15Z / 21Z, ready ~5h20m later | 00Z / 06Z / 12Z / 18Z, ready ~4h later |
| Range | 87 h | 60 h |
| Members | 26 (ARW + NMB cores), 16 km | 5, plus the deterministic RRFS, 3 km |
| Where | SPC's list of airports | any point in the lower 48 and Hawaii |

## What the app reads

From the `noaa-rrfs-ops-pds` bucket, by byte range through the `.idx` files, every 3 hours to 60:

- `rrfsens.YYYYMMDD/CC/mNNN/...2dfldnomads...grib2`: the members (001-005)
- `rrfs.YYYYMMDD/CC/...2dfld...grib2`: the deterministic run

and NBM's hourly core files, which the best estimate is half made of. `REFS_MEMBER_URL`, `REFS_DET_URL`
and `REFS_NBM_URL` (see `extractor/members.py`) move them if NOAA does.

## Upgrading from a version with SREF

- Old links (`/plumes?model=sref&station=JFK&run=03`) open the latest REFS run at that airport.
- `/api/sref/...` is gone, and so is the station sounding tarball: no Fortran in the image any more.
- `data/cache.json` is no longer used and can be deleted.
- Airports in Alaska and Puerto Rico no longer have plumes: the member grids stop short of them.
- The first run is ready a minute or two after the start.

## History

- July 2026: first REFS support, on the experimental `noaa-rrfs-pds/rrfs_a/rrfsens.*` feed.
- ~Aug 12 2026: that feed was withdrawn; the new one had ensemble products only.
- Sep 3 2026: a deterministic RRFS line from station soundings, with a band of mean +/- spread.
- Dec 2026: the members are published again, so the plumes are the members, and the band is learned
  from verification.
