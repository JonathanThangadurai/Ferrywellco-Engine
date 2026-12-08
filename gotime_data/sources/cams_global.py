"""CAMS global composition forecast, runs 00/12 UTC, 0-120 h hourly, Chennai and point lookups (ADS).

Two requests per run: PM2.5/PM10 with surface pressure and 2 m temperature at the surface, and NO2/O3
at model level 137 (the lowest level; they are silently dropped if asked together with surface fields).
PM comes in kg/m3 (x 1e9 -> ug/m3); NO2/O3 in kg/kg, converted with the air density from sp and t2m.

Point: nearest land cell. CAMS global has no land-sea mask in our files, so the land share of each
0.4 deg cell is the mean of the ECMWF 0.1 deg land-sea mask inside it (saved by the ECMWF fetch).
The plain nearest (coastal) cell is stored too, as an alternative site (see cells_to_store).

Prepared store for point lookups in Argentina (`gotime-data prepare cams_global`): prepare() fetches the
newest run once for the mainland Argentina box and CAMS's own land-sea mask (once; it is static), and
read_point() takes the nearest land cell (CAMS lsm >= 0.5) from it. Not prepared, stale (> MAX_AGE) or
outside the box raises, and the point lookup falls back to a live request (fetch for the point).
"""

import json
import logging
import os
import shutil
from pathlib import Path

import numpy as np
import pandas as pd
import xarray as xr

from .. import convert, grid, prepared, showcase
from ..config import locations, raw_dir
from ..schema import ALTERNATIVE_SITE_SUFFIX, SITE_COLUMNS, Batch
from ._common import (
    ads_area,
    ads_retrieve,
    batch_dir,
    cycle_rows,
    now_utc,
    read_manifest,
    rows,
    utc,
    write_manifest,
)

log = logging.getLogger(__name__)

NAME = "cams_global"
DATASET = "cams-global-atmospheric-composition-forecasts"
LOCATIONS = ["chennai"]
MAX_LEAD = 120
CELL_SIZE = 0.4
READY_AFTER = pd.Timedelta(hours=12)  # conservative; same-day timing still to be measured
SURFACE_VARS = ["particulate_matter_2.5um", "particulate_matter_10um", "surface_pressure", "2m_temperature"]
LEVEL_VARS = ["nitrogen_dioxide", "ozone"]


def latest_run(now=None) -> pd.Timestamp:
    now = pd.Timestamp(now or now_utc())
    run = now.floor("12h")
    return run if now >= run + READY_AFTER else run - pd.Timedelta(hours=12)


def fetch(now=None, location_ids: list[str] | None = None) -> Path:
    """Download the newest run for location_ids (default LOCATIONS). The manifest records which."""
    run = latest_run(now)
    out = batch_dir(NAME, f"{run:%Y%m%d%H}")
    location_ids = location_ids or LOCATIONS
    for loc_id in location_ids:
        base = {
            "date": [f"{run:%Y-%m-%d}/{run:%Y-%m-%d}"],
            "time": [f"{run:%H}:00"],
            "leadtime_hour": [str(h) for h in range(MAX_LEAD + 1)],
            "type": ["forecast"],
            "data_format": "netcdf",
            "area": ads_area(locations()[loc_id]["bbox"]),
        }
        parts = {
            "surface": {"variable": SURFACE_VARS},
            "level137": {"variable": LEVEL_VARS, "model_level": ["137"]},
        }
        for part, extra in parts.items():  # one request at a time
            target = out / f"{loc_id}_{part}.nc"
            if not target.exists():
                ads_retrieve("ADS_URL", DATASET, base | extra, target)
    write_manifest(
        out,
        {
            "source": NAME,
            "issue_time_utc": run,
            "publish_time_utc": None,
            "fetched_time_utc": now_utc(),
            "missing_steps": [],
            "locations": location_ids,
        },
    )
    return out


def lsm_file(loc_id: str) -> Path:
    """Where the ECMWF fetch keeps the cropped 0.1 deg land-sea mask per location (static field)."""
    return raw_dir().parent / "static" / f"ecmwf_lsm_{loc_id}.nc"


def choose_cell(lats, lons, loc: dict, lsm: xr.DataArray | None, cams_lsm=None) -> grid.Cell:
    """Nearest land cell; plain nearest cell without a mask.

    cams_lsm: CAMS's own land-sea mask on the same 0.4 deg grid (prepared store, Argentina). Otherwise the
    land share per cell comes from the ECMWF 0.1 deg lsm (Chennai).
    """
    if cams_lsm is not None:
        cell = grid.nearest_land_cell(lats, lons, cams_lsm, loc["lat"], loc["lon"])
        cell.method += ", CAMS global land-sea mask"
        return cell
    if lsm is None:
        cell = grid.nearest_cell(lats, lons, loc["lat"], loc["lon"])
        cell.method = "nearest cell (no land-sea mask available)"
        return cell
    share = grid.land_fraction_on_grid(lsm, lats, lons, CELL_SIZE)
    cell = grid.nearest_land_cell(lats, lons, share, loc["lat"], loc["lon"])
    cell.method += ", land share from ECMWF 0.1 deg lsm"
    return cell


def _at(ds: xr.Dataset, var: str, cell: grid.Cell) -> pd.Series:
    """Hourly series at the cell, indexed by valid time."""
    p = ds[var].sel(latitude=cell.lat, longitude=cell.lon, method="nearest").squeeze(drop=True)
    valid = pd.to_datetime(ds["valid_time"].values.ravel(), utc=True)
    return pd.Series(np.asarray(p.values, dtype="float64").ravel(), index=valid)


def cells_to_store(
    lats, lons, loc: dict, lsm: xr.DataArray | None, loc_id: str, cams_lsm=None
) -> list[tuple[str, grid.Cell]]:
    """The default cell (nearest land cell) and, if different, the coastal cell (plain nearest cell).

    Decided after stage C review: the land cell is the default; the coastal cell is stored too under
    site_id grid:cams_global:<location>:coastal so the algorithm side can compare and choose.
    """
    land = choose_cell(lats, lons, loc, lsm, cams_lsm)
    out = [(f"grid:{NAME}:{loc_id}", land)]
    coastal = grid.nearest_cell(lats, lons, loc["lat"], loc["lon"])
    if (coastal.lat, coastal.lon) != (land.lat, land.lon):
        coastal.method = "alternative: nearest cell incl. sea (coastal)"
        out.append((f"grid:{NAME}:{loc_id}{ALTERNATIVE_SITE_SUFFIX}", coastal))
    return out


def _cell_rows(sfc, lev, cell: grid.Cell, loc_id: str, site_id: str, run, full) -> list[pd.DataFrame]:
    """Canonical rows for one cell: PM from kg/m3, NO2/O3 from kg/kg with the air density from sp and t2m."""
    sp, t2m = _at(sfc, "sp", cell).reindex(full), _at(sfc, "t2m", cell).reindex(full)
    level = "kg/kg x air density (sp, t2m), model level 137"
    series = {
        "pm25_ugm3": (convert.kgm3_to_ugm3(_at(sfc, "pm2p5", cell)).reindex(full), None),
        "pm10_ugm3": (convert.kgm3_to_ugm3(_at(sfc, "pm10", cell)).reindex(full), None),
        "no2_ugm3": (convert.mmr_to_ugm3(_at(lev, "no2", cell).reindex(full), sp, t2m), level),
        "o3_ugm3": (convert.mmr_to_ugm3(_at(lev, "go3", cell).reindex(full), sp, t2m), level),
    }
    return [
        rows(loc_id, var, values, "ok", NAME, "forecast", run, site_id, method)
        for var, (values, method) in series.items()
    ]


def cell_rows_and_sites(sfc, lev, loc_id: str, loc: dict, run, lsm=None, cams_lsm=None):
    """Rows and site records for the chosen cell(s) of one location. The site name gives the distance."""
    full = pd.date_range(run, run + pd.Timedelta(hours=MAX_LEAD), freq="h")
    sfc, lev = grid.lon_180(sfc), grid.lon_180(lev)
    frames, sites = [], []
    lats, lons = sfc.latitude.values, sfc.longitude.values
    for site_id, cell in cells_to_store(lats, lons, loc, lsm, loc_id, cams_lsm):
        share = f", land {cell.land_fraction}" if cell.land_fraction is not None else ""
        km = float(grid.distance_km(loc["lat"], loc["lon"], cell.lat, cell.lon))
        note = f"{cell.method} to {loc['lat']}, {loc['lon']} ({km:.1f} km{share})"
        sites.append([site_id, note, cell.lat, cell.lon, "grid", NAME])
        frames += _cell_rows(sfc, lev, cell, loc_id, site_id, run, full)
    return frames, sites


def to_points(raw: Path) -> Batch:
    manifest = read_manifest(raw)
    run = utc(manifest["issue_time_utc"])
    frames, sites = [], []
    for loc_id in manifest.get("locations", LOCATIONS):
        loc = locations()[loc_id]
        lsm = None
        if lsm_file(loc_id).exists():
            with xr.open_dataset(lsm_file(loc_id)) as m:
                lsm = m["lsm"].load()
        with (
            xr.open_dataset(raw / f"{loc_id}_surface.nc") as sfc,
            xr.open_dataset(raw / f"{loc_id}_level137.nc") as lev,
        ):
            f, st = cell_rows_and_sites(sfc, lev, loc_id, loc, run, lsm)
            frames += f
            sites += st
    hourly = pd.concat(frames, ignore_index=True)
    return Batch(hourly, pd.DataFrame(sites, columns=SITE_COLUMNS), cycle_rows(hourly, manifest))


# ---- prepared store (Argentina point lookups) ----

# Mainland Argentina, the same box as smn_wrf.CROP and point.ARGENTINA_BOX: lat_min, lat_max, lon_min, lon_max
BOX = (-55.1, -21.7, -73.6, -53.6)
MAX_AGE = pd.Timedelta(hours=36)  # from the run time
POINT_HALF_DEG = 0.6  # cells around the point considered for the land cell (3 cells each way)


def static_lsm_file() -> Path:
    """CAMS global land-sea mask for the Argentina box (static field, fetched once and kept)."""
    return raw_dir().parent / "static" / "cams_global_lsm_argentina.nc"


def fetch_lsm(run: pd.Timestamp) -> Path:
    """Fetch the CAMS land-sea mask once (any run gives the same field). Returns the file."""
    target = static_lsm_file()
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_suffix(".partial")
        request = {
            "date": [f"{run:%Y-%m-%d}/{run:%Y-%m-%d}"],
            "time": [f"{run:%H}:00"],
            "leadtime_hour": ["0"],
            "type": ["forecast"],
            "data_format": "netcdf",
            "variable": ["land_sea_mask"],
            "area": ads_area(list(BOX)),
        }
        ads_retrieve("ADS_URL", DATASET, request, partial)
        os.replace(partial, target)
    return target


def prepare(run: pd.Timestamp | None = None, now=None) -> Path:
    """Fetch one run for the Argentina box (surface + level 137) into the store. Returns its folder.

    Written to <run>.partial first and renamed only when both files pass the quality gate (check_run:
    all MAX_LEAD + 1 hours, every required variable with a value in every hour at each showcase city's
    cell), so a half-done or incomplete run is never read. A rejected run is deleted and recorded
    (prepared.QualityFailed); the previous run stays in use. Keeps the newest run plus one spare.
    """
    run = utc(run) if run is not None else latest_run(now)
    if done := prepared.published(NAME, run):  # never rewrite a run a request may be reading
        log.info("CAMS global %s already prepared", run)
        return done
    fetch_lsm(run)
    folder = prepared.store_dir(NAME) / f"{run:%Y%m%d%H}"
    partial = folder.with_name(folder.name + ".partial")
    partial.mkdir(parents=True, exist_ok=True)
    base = {
        "date": [f"{run:%Y-%m-%d}/{run:%Y-%m-%d}"],
        "time": [f"{run:%H}:00"],
        "leadtime_hour": [str(h) for h in range(MAX_LEAD + 1)],
        "type": ["forecast"],
        "data_format": "netcdf",
        "area": ads_area(list(BOX)),
    }
    parts = {
        "surface": {"variable": SURFACE_VARS},
        "level137": {"variable": LEVEL_VARS, "model_level": ["137"]},
    }
    for part, extra in parts.items():  # one request at a time
        target = partial / f"{part}.nc"
        if not target.exists():
            ads_retrieve("ADS_URL", DATASET, base | extra, target)
    try:
        problems = check_run(partial)
    except (OSError, ValueError, KeyError) as exc:
        problems = [f"unreadable ({type(exc).__name__})"]
    if problems:
        shutil.rmtree(partial)  # the next try downloads the run again
    prepared.gate(NAME, run, problems)
    mark_passed(partial)
    os.replace(partial, folder)  # the folder does not exist yet (checked above)
    size = sum(f.stat().st_size for f in folder.iterdir()) / 1e6
    log.info("CAMS global %s prepared for Argentina: %.1f MB", run, size)
    prepared.remove_old(NAME)
    return folder


# Variable names in the ADS NetCDF files (requested as SURFACE_VARS and LEVEL_VARS).
STORE_VARS = ["pm2p5", "pm10", "sp", "t2m", "no2", "go3"]
PARTS = {"surface": STORE_VARS[:4], "level137": STORE_VARS[4:]}


def check_run(folder: Path) -> list[str]:
    """Quality gate for a run folder: all hours and variables in both files, and a value in every hour
    of every variable at the cell the API reads for each showcase city (CAMS land cell)."""
    problems = []
    with (
        xr.open_dataset(folder / "surface.nc") as sfc_all,
        xr.open_dataset(folder / "level137.nc") as lev_all,
        xr.open_dataset(static_lsm_file()) as lsm_all,
    ):
        files = {"surface": grid.lon_180(sfc_all), "level137": grid.lon_180(lev_all)}
        for part, ds in files.items():
            hours = pd.to_datetime(np.asarray(ds["valid_time"].values).ravel()).unique()
            if len(hours) != MAX_LEAD + 1:
                problems.append(f"{part}: {len(hours)} of {MAX_LEAD + 1} hours")
            problems += [f"{part}: {name} missing" for name in PARTS[part] if name not in ds]
        if problems:
            return problems
        for cid in showcase.city_ids():
            loc = showcase.location(cid)
            if not in_box(loc):
                problems.append(f"{cid}: outside the prepared box")
                continue
            sfc, lev, share = near_with_mask(files["surface"], files["level137"], lsm_all, loc)
            if sfc.latitude.size == 0 or sfc.longitude.size == 0:
                problems.append(f"{cid}: no CAMS cell within {POINT_HALF_DEG} deg")
                continue
            cell = choose_cell(sfc.latitude.values, sfc.longitude.values, loc, None, share)
            for part, ds in (("surface", sfc), ("level137", lev)):
                for name in PARTS[part]:
                    values = _at(ds, name, cell)
                    bad = [h for h, v in enumerate(values.to_numpy()) if not np.isfinite(v)]
                    if bad:
                        hours = prepared.hours_text(bad)
                        problems.append(f"{cid}: {name} missing in {len(bad)} hour(s), leads {hours}")
    return problems


def mark_passed(folder: Path) -> None:
    """Write the quality record of a run that passed the gate."""
    record = prepared.passed(MAX_LEAD + 1, STORE_VARS, showcase.city_ids())
    (folder / "quality.json").write_text(json.dumps(record))


def in_box(loc: dict) -> bool:
    lat_min, lat_max, lon_min, lon_max = BOX
    return lat_min <= loc["lat"] <= lat_max and lon_min <= loc["lon"] <= lon_max


def near_with_mask(sfc_all, lev_all, lsm_all, loc: dict):
    """Surface and level-137 data within POINT_HALF_DEG of the location (longitudes -180..180), and the
    CAMS land share of those cells. The same inputs for read_point and the quality gate."""
    sfc = _near(sfc_all, loc).load()
    lev = _near(lev_all, loc).load()
    lsm = grid.lon_180(lsm_all["lsm"].squeeze(drop=True))
    share = lsm.sel(latitude=sfc.latitude, longitude=sfc.longitude, method="nearest").values
    return sfc, lev, share


def _near(ds, loc: dict):
    """The part of ds within POINT_HALF_DEG of the location."""
    h = POINT_HALF_DEG
    return grid.crop(ds, [loc["lat"] - h, loc["lat"] + h, loc["lon"] - h, loc["lon"] + h])


def read_point(loc_id: str, loc: dict, now=None, store: tuple | None = None) -> Batch:
    """Rows for one location from one prepared run: `store` (folder, run time) as resolved by the caller,
    else the newest. Land cell from the CAMS land-sea mask. Both files are opened together, once."""
    folder, run = store or prepared.newest(NAME, MAX_AGE, now)
    if not in_box(loc):
        raise prepared.OutsideDomain("outside the prepared Argentina box")
    with (
        xr.open_dataset(folder / "surface.nc") as sfc_all,
        xr.open_dataset(folder / "level137.nc") as lev_all,
        xr.open_dataset(static_lsm_file()) as lsm_all,
    ):
        sfc, lev, share = near_with_mask(grid.lon_180(sfc_all), grid.lon_180(lev_all), lsm_all, loc)
        frames, sites = cell_rows_and_sites(sfc, lev, loc_id, loc, run, cams_lsm=share)
    hourly = pd.concat(frames, ignore_index=True)
    manifest = {"publish_time_utc": None, "fetched_time_utc": None, "missing_steps": []}
    return Batch(hourly, pd.DataFrame(sites, columns=SITE_COLUMNS), cycle_rows(hourly, manifest))
