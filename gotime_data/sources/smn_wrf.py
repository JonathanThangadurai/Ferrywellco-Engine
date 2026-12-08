"""SMN WRF: the Argentine weather service's 4 km forecast over southern South America (no key).

Public bucket smn-ar-wrf (AWS us-west-2). Runs 00/06/12/18 UTC (we use 00 and 12), one NetCDF file per
forecast hour, 0-72 h, on a Lambert conformal grid of 1249 x 999 points with 2-D lat/lon arrays. T2 and
magViento10 are debiased by SMN against surface stations. Licence: CC BY 2.5 Argentina.
Layout, variables and live findings: docs/data-sources.md section 11.

Why a prepared store: SMN keeps every variable as ONE compressed chunk covering the whole grid, so even
a single grid point needs the whole field (measured 5 Dec 2026: a 72 h lookup by range reads read
1.8 GB). So we download each run once and rewrite it in small tiles:

prepare()      download the 73 hourly files one at a time (each raw file deleted right after it is
               cropped), keep our seven variables, crop to mainland Argentina and write one NetCDF per
               run with 64 x 64 point tiles holding all 73 hours. Published only when complete (quality
               gate, see prepare). Keeps the newest run plus one spare.
read_point()   rows for one location from the newest prepared run: reads one tile per variable.
               No prepared run, or one older than MAX_AGE, raises NotPrepared / Stale so the caller
               can fall back to ECMWF.

Stored values are SMN's raw values. On read: T2, HR2, magViento10, dirViento10 (direction the wind
blows from, degrees; not calibrated, unlike the speed) and PSFC (hPa) are instant values at the file
time; HR2 above 100 % is capped and the row's method says so. PP is the sum over the hour ending at the
file time (its long_name says "Accumulated", but the values are per hour), and ACSWDNB is
accumulated since the run start; both are stored at the START of their hour, as for KNMI and ERA5.
"""

import json
import logging
import os
import shutil
from pathlib import Path

import h5py
import httpx
import numpy as np
import pandas as pd

from .. import convert, grid, prepared, showcase
from ..config import raw_dir
from ..prepared import NotPrepared, OutsideDomain, Stale  # noqa: F401 (re-exported)
from ..schema import SITE_COLUMNS, Batch
from ._common import cycle_rows, now_utc, rows, utc
from .ecmwf import get_with_retry

log = logging.getLogger(__name__)

NAME = "smn_wrf"
BASE_URL = "https://smn-ar-wrf.s3.us-west-2.amazonaws.com"
MAX_LEAD = 72
RUN_HOURS = (0, 12)
VARIABLES = ["T2", "HR2", "magViento10", "PP", "ACSWDNB", "dirViento10", "PSFC"]
# Kept since 9 Dec 2026 (WBGT, route headwind). Stores written before lack them: they are still served (the
# values are null; WBGT then uses the standard pressure) and the re-check at scheduler start passes them.
ADDED_LATER = {"dirViento10", "PSFC"}
CROP = (-55.1, -21.7, -73.6, -53.6)  # mainland Argentina: lat_min, lat_max, lon_min, lon_max
TILE = 64  # points per tile side; one tile holds all 73 hours
MAX_AGE = pd.Timedelta(hours=24)  # from the run (issue) time
# Grid spacing is 4 km, so the nearest point of a location inside the crop is at most ~3 km away.
MAX_CELL_DISTANCE_KM = 5.0
ATTRIBUTION = "Servicio Meteorologico Nacional (SMN-Arg), WRF deterministic forecast, CC BY 2.5 AR"


def file_path(run: pd.Timestamp, lead: int) -> str:
    """Path of one hourly file below the bucket root."""
    return f"/DATA/WRF/DET/{run:%Y/%m/%d/%H}/WRFDETAR_01H_{run:%Y%m%d}_{run:%H}_{lead:03d}.nc"


def store_path(run: pd.Timestamp) -> Path:
    """<root>/prepared/smn_wrf/YYYYMMDDHH.nc"""
    return prepared.store_dir(NAME) / f"{run:%Y%m%d%H}.nc"


def run_complete(run: pd.Timestamp) -> bool:
    """The run's last hourly file (lead MAX_LEAD) is in the bucket: SMN uploads the hours in order."""
    with httpx.Client(timeout=30, follow_redirects=True) as http:
        return http.head(BASE_URL + file_path(utc(run), MAX_LEAD)).status_code == 200


def latest_run(http: httpx.Client, now=None) -> pd.Timestamp:
    """Newest 00z or 12z run whose last hourly file is in the bucket (look back 48 h)."""
    base = pd.Timestamp(now or now_utc()).floor("12h")
    for k in range(5):
        run = base - pd.Timedelta(hours=12 * k)
        if http.head(BASE_URL + file_path(run, MAX_LEAD)).status_code == 200:
            return run
    raise RuntimeError("no complete 00z or 12z SMN WRF run found in the last 48 h")


def crop_slices(lat2d: np.ndarray, lon2d: np.ndarray) -> tuple[slice, slice]:
    """Index box (y, x) around every grid point inside CROP (the grid is not aligned with lat/lon)."""
    lat_min, lat_max, lon_min, lon_max = CROP
    inside = (lat2d >= lat_min) & (lat2d <= lat_max) & (lon2d >= lon_min) & (lon2d <= lon_max)
    if not inside.any():
        raise RuntimeError("no SMN WRF grid point inside the Argentina crop")
    ys, xs = np.where(inside.any(axis=1))[0], np.where(inside.any(axis=0))[0]
    return slice(int(ys[0]), int(ys[-1]) + 1), slice(int(xs[0]), int(xs[-1]) + 1)


def download(http: httpx.Client, run: pd.Timestamp, lead: int, target: Path) -> int:
    """Download one hourly file to target. Returns its size in bytes."""
    r = get_with_retry(http, BASE_URL + file_path(run, lead))
    target.write_bytes(r.content)
    return len(r.content)


def prepare(
    run: pd.Timestamp | None = None, now=None, max_lead: int = MAX_LEAD, replace: bool = False
) -> Path:
    """Download one run once and write the tiled Argentina store. Returns the store file.

    A run that is already published is returned as it is, unless replace=True (after VARIABLES changed,
    `gotime-data prepare smn_wrf --replace`): the new file then takes the old one's place in one atomic
    rename; a request that already opened the old file keeps reading the old file to the end.

    Memory: one raw file is open at a time; the final file is assembled one variable at a time
    (about 150 MB for 73 hours of the crop).

    Quality gate: the run is published only when all hourly files arrived with all VARIABLES and every
    variable has a value in every hour at the grid point of each showcase city (city_problems). Otherwise
    nothing is published (the previous run stays in use), the rejection is recorded in status.json (which
    city, variable and hours) and prepared.QualityFailed is raised, so the scheduler retries.
    """
    work = raw_dir() / NAME
    with httpx.Client(timeout=300, follow_redirects=True) as http:
        run = utc(run) if run is not None else latest_run(http, now)
        done = prepared.published(NAME, run)
        if done and not replace:  # never rewrite a run a request may be reading
            log.info("SMN WRF %s already prepared", run)
            return done
        work = work / f"{run:%Y%m%d%H}"
        work.mkdir(parents=True, exist_ok=True)
        leads, missing, problems, downloaded = list(range(max_lead + 1)), [], [], 0
        ys = xs = lat = lon = None
        try:
            for lead in leads:
                raw = work / f"{lead:03d}.nc"
                try:
                    downloaded += download(http, run, lead, raw)
                except (httpx.HTTPError, OSError) as exc:
                    log.error("SMN WRF %s lead %d missing: %s", run, lead, type(exc).__name__)
                    missing.append(lead)
                    continue
                try:
                    with h5py.File(raw, "r") as f:
                        absent = [v for v in VARIABLES if v not in f]
                        if absent:
                            problems.append(f"lead {lead}: variables missing: {', '.join(absent)}")
                            continue
                        if ys is None:  # lat/lon are the same in every file: read them once per run
                            ys, xs = crop_slices(f["lat"][:], f["lon"][:])
                            lat, lon = f["lat"][ys, xs], f["lon"][ys, xs]
                        np.savez(work / f"{lead:03d}.npz", **{v: f[v][0, ys, xs] for v in VARIABLES})
                finally:
                    raw.unlink()  # never keep the 30+ MB raw file
                log.info("SMN WRF %s lead %d prepared", run, lead)
            if missing:
                problems.insert(0, f"{len(missing)} of {len(leads)} hourly files missing")
            target = None
            if not problems:
                target, problems = write_store(work, run, leads, ys, xs, lat, lon, downloaded)
        finally:
            shutil.rmtree(work, ignore_errors=True)
    prepared.gate(NAME, run, problems)
    store_mb = target.stat().st_size / 1e6
    log.info("SMN WRF %s: %.1f MB downloaded, store %.1f MB", run, downloaded / 1e6, store_mb)
    prepared.remove_old(NAME)
    return target


def city_points(lat2d, lon2d) -> tuple[dict[str, tuple[int, int]], list[str]]:
    """Grid indexes (y, x) of the point the API reads for each showcase city, and cities with no point."""
    points, problems = {}, []
    for cid in showcase.city_ids():
        i, j, dist = nearest_point(lat2d, lon2d, *showcase.point(cid))
        if dist > MAX_CELL_DISTANCE_KM:
            problems.append(f"{cid}: no SMN WRF point within {MAX_CELL_DISTANCE_KM:.0f} km")
        else:
            points[cid] = (i, j)
    return points, problems


def city_problems(var: str, leads, points: dict, series) -> list[str]:
    """One problem per showcase city whose point has no value in some hours; series(i, j) -> values."""
    out = []
    for cid, (i, j) in points.items():
        bad = [int(leads[k]) for k in np.where(~np.isfinite(series(i, j)))[0]]
        if bad:
            out.append(f"{cid}: {var} missing in {len(bad)} hour(s), leads {prepared.hours_text(bad)}")
    return out


def check_store(path: Path) -> list[str]:
    """The quality gate on a written store (re-check at scheduler start): all leads, every variable,
    a value in every hour at each showcase city's point."""
    with h5py.File(path, "r") as f:
        leads = f["lead"][:]
        problems = []
        if leads.tolist() != list(range(MAX_LEAD + 1)):
            problems.append(f"{len(leads)} of {MAX_LEAD + 1} hours")
        points, outside = city_points(f["lat"][:], f["lon"][:])
        problems += outside
        for var in VARIABLES:
            if var not in f:
                if var not in ADDED_LATER:  # a store from before 9 Dec 2026 is still valid without them
                    problems.append(f"{var} missing")
                continue
            problems += city_problems(var, leads, points, lambda i, j, v=f[var]: v[:, i, j])
    return problems


def mark_passed(path: Path) -> None:
    """Write the quality record into a store that passed the re-check."""
    with h5py.File(path, "r+") as f:
        stored = [v for v in VARIABLES if v in f]
        f.attrs["quality"] = json.dumps(prepared.passed(len(f["lead"]), stored, showcase.city_ids()))


def write_store(work, run, leads, ys, xs, lat, lon, downloaded) -> tuple[Path | None, list[str]]:
    """Assemble the per-hour crops into one tiled NetCDF, one variable at a time.

    Returns (store file, []) when every variable has a value in every hour at each showcase city's grid
    point; otherwise (None, problems) and nothing is published.
    """
    target = store_path(run)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(".nc.partial")
    ny, nx = lat.shape
    tile = (len(leads), min(TILE, ny), min(TILE, nx))
    points, problems = city_points(lat, lon)
    try:
        with h5py.File(partial, "w") as out:
            out.attrs.update(
                {
                    "source": NAME,
                    "run": run.isoformat(),
                    "prepared_utc": pd.Timestamp(now_utc()).isoformat(),
                    "y0": ys.start,
                    "x0": xs.start,
                    "missing_leads": np.asarray([], dtype="int32"),
                    "bytes_downloaded": downloaded,
                    "attribution": ATTRIBUTION,
                }
            )
            out["lead"] = np.asarray(leads, dtype="int32")
            for name, values in (("lat", lat), ("lon", lon)):
                out.create_dataset(name, data=values, chunks=tile[1:], compression="gzip", compression_opts=4)
            for var in VARIABLES:
                data = np.empty((len(leads), ny, nx), dtype="float32")
                for k, lead in enumerate(leads):
                    with np.load(work / f"{lead:03d}.npz") as z:
                        data[k] = z[var]
                problems += city_problems(var, leads, points, lambda i, j, d=data: d[:, i, j])
                if problems:
                    continue  # this run is not published; keep checking to record every problem
                out.create_dataset(var, data=data, chunks=tile, compression="gzip", compression_opts=4)
                del data
            out.attrs["quality"] = json.dumps(prepared.passed(len(leads), VARIABLES, showcase.city_ids()))
        if problems:
            return None, problems
        os.replace(partial, target)  # a half-written or rejected run is never visible
        return target, []
    finally:
        partial.unlink(missing_ok=True)


def nearest_point(lat2d, lon2d, lat: float, lon: float) -> tuple[int, int, float]:
    """(y index, x index, distance in km) of the grid point nearest to lat/lon."""
    dist = grid.distance_km(lat, lon, np.asarray(lat2d), np.asarray(lon2d))
    i, j = np.unravel_index(int(np.nanargmin(dist)), dist.shape)
    return int(i), int(j), float(dist[i, j])


def read_point(loc_id: str, loc: dict, now=None, store: tuple | None = None) -> Batch:
    """Canonical rows at the grid point nearest to the location, from one prepared run: `store`
    (path, run time) as resolved by the caller, else the newest. The file is opened once."""
    path, run = store or prepared.newest(NAME, MAX_AGE, now)
    with h5py.File(path, "r") as f:
        i, j, dist = nearest_point(f["lat"][:], f["lon"][:], loc["lat"], loc["lon"])
        if dist > MAX_CELL_DISTANCE_KM:
            raise OutsideDomain(f"outside the domain (nearest SMN WRF point {dist:.0f} km away)")
        leads = f["lead"][:]
        values = {
            v: f[v][:, i, j].astype("float64") if v in f else np.full(len(leads), np.nan) for v in VARIABLES
        }
        plat, plon = float(f["lat"][i, j]), float(f["lon"][i, j])
        missing = [int(x) for x in f.attrs["missing_leads"]]
    index = pd.DatetimeIndex([run + pd.Timedelta(hours=int(h)) for h in leads])
    series = {v: pd.Series(values[v], index=index) for v in VARIABLES}
    site_id = f"grid:{NAME}:{loc_id}"
    note = f"nearest grid point to {loc['lat']}, {loc['lon']} ({dist:.2f} km)"
    sites = [[site_id, note, plat, plon, "grid", NAME]]
    hourly = pd.concat(point_frames(loc_id, series, run, site_id), ignore_index=True)
    manifest = {"publish_time_utc": None, "fetched_time_utc": None, "missing_steps": missing}
    return Batch(hourly, pd.DataFrame(sites, columns=SITE_COLUMNS), cycle_rows(hourly, manifest))


def point_frames(loc_id: str, series: dict[str, pd.Series], run, site_id: str) -> list[pd.DataFrame]:
    """Canonical rows from the raw SMN series at one point (index = file valid time)."""
    frames = [
        rows(loc_id, "t2m_c", series["T2"], "ok", NAME, "forecast", run, site_id),
        rows(loc_id, "wind10m_ms", series["magViento10"], "ok", NAME, "forecast", run, site_id),
    ]
    for var, name in (("dirViento10", "wind10m_dir_deg"), ("PSFC", "psfc_hpa")):
        if series[var].notna().any():  # absent in stores written before 9 Dec 2026: no rows
            frames.append(rows(loc_id, name, series[var], "ok", NAME, "forecast", run, site_id))
    hr = series["HR2"]
    capped = np.where(hr > 100, "capped at 100 % (SMN value above 100 %)", None)
    rh = rows(loc_id, "rh2m_pct", hr.clip(upper=100), "ok", NAME, "forecast", run, site_id)
    rh["method"] = capped
    frames.append(rh)
    hour = pd.Timedelta(hours=1)
    pp = series["PP"].iloc[1:]  # lead 0 has no hour behind it
    pp.index = pp.index - hour
    frames.append(rows(loc_id, "precip_mm", pp, "ok", NAME, "forecast", run, site_id))
    sw = convert.deaccumulate(series["ACSWDNB"]).iloc[1:]
    sw.index = sw.index - hour
    method = "hourly mean of ACSWDNB"
    frames.append(rows(loc_id, "ssrd_wm2", sw, "ok", NAME, "forecast", run, site_id, method))
    return frames
