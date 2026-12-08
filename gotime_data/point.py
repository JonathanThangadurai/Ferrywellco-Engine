"""Point lookup: weather, air quality and local climate for one GPS location, fetched on demand.

Nothing is stored: every download goes to a temporary folder that is deleted afterwards. The sources
run through the same connectors as the scheduled pipeline, for one ad hoc location called "point".
Exceptions, kept under the storage root so a lookup takes about a second:
  SMN WRF and CAMS global are read from stores prepared once per run (`gotime-data prepare smn_wrf`,
  `gotime-data prepare cams_global`). Not prepared, stale or outside the area -> SMN: ECMWF takes over;
  CAMS: a live request for the point (slow, minutes in the ADS queue).
  ERA5 percentiles are cached per 0.25 deg cell after the first request (climate.py); the API's
  lookup_prepared only reads that cache.

Sources for Argentina (docs/data-sources.md section 11):
  weather        SMN WRF, 4 km, hourly, 0-72 h (T and wind debiased by SMN)   fallback: ECMWF IFS 0.1 deg
  air quality    CAMS global, 0.4 deg, hourly, PM2.5 / PM10 / NO2 / O3
  measured air   OpenAQ stations within 25 km: INTERNAL, to check the forecast, never for partners
  local climate  ERA5 time series: warm-season percentiles of the daily mean temperature

Each source runs on its own. A failure is reported per source and never stops the others; missing
values stay missing (null plus status 'missing'), never 0.
"""

import logging
import math
import os
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from . import climate, prepared, wbgt
from .config import only_location
from .read import max_8h_mean, mean_24h
from .schema import ALTERNATIVE_SITE_SUFFIX, SITE_COLUMNS, empty_hourly, normalise, validate
from .sources._common import utc

log = logging.getLogger(__name__)

POINT_ID = "point"
BOX_HALF_DEG = 0.6  # crop box around the point: 3 CAMS global cells (0.4 deg) each way
OPENAQ_RADIUS_KM = 25
# Mainland Argentina, roughly. All of it is on UTC-3 without daylight saving time.
ARGENTINA_BOX = (-55.1, -21.7, -73.6, -53.6)  # lat_min, lat_max, lon_min, lon_max
ARGENTINA_TZ = "America/Argentina/Buenos_Aires"
# The API runs lookup_prepared in a thread pool (FastAPI sync endpoint). The NetCDF/HDF5 C libraries are
# not thread-safe: two threads opening store files at once crashed the process (segfault, CI load test,
# 8 Dec 2026). So the prepared-store reads take turns within a process (~0.1 s per request).
STORE_READ_LOCK = threading.Lock()
WEATHER = ["t2m_c", "rh2m_pct", "wind10m_ms", "wind10m_dir_deg", "ssrd_wm2", "precip_mm"]
HEAT = ["wbgt_c"]  # computed on read from WEATHER (+ surface pressure): gotime_data/wbgt.py
AIR = ["pm25_ugm3", "pm10_ugm3", "no2_ugm3", "o3_ugm3"]


@dataclass
class PointResult:
    """Everything one lookup produced. `observed` is internal (OpenAQ) and must not reach partners."""

    lat: float
    lon: float
    tz: str
    hourly: pd.DataFrame
    daily: pd.DataFrame
    climate: dict
    sites: pd.DataFrame
    sources: dict[str, str]
    observed: pd.DataFrame = field(default_factory=empty_hourly)
    quality: dict[str, dict] = field(default_factory=dict)  # per prepared source: prepared.quality_report
    # per prepared source: first and last valid hour (UTC) with a value in the run that was read
    available: dict[str, tuple[pd.Timestamp, pd.Timestamp]] = field(default_factory=dict)
    wbgt_method: str = wbgt.METHOD  # set by table(): says when the standard pressure was used

    def table(self) -> pd.DataFrame:
        """One row per local hour, one column per variable; weather from SMN WRF where it has a value.
        wbgt_c is computed here from the hour's weather (and surface pressure, not shown)."""
        wide = self.wide()
        if wide.empty:
            return pd.DataFrame()
        wide["wbgt_c"], self.wbgt_method = wbgt.hourly_wbgt(wide, self.lat, self.lon)
        wide.index = wide.index.tz_convert(self.tz)
        wide.index.name = f"local time ({self.tz})"
        return wide.reindex(columns=[c for c in WEATHER + HEAT + AIR if c in wide.columns]).round(1)

    def wide(self) -> pd.DataFrame:
        """Hour (UTC) x variable, best source first, every variable read (also psfc_hpa)."""
        df = default_cells(self.hourly)
        if df.empty:
            return pd.DataFrame()
        rank = {"smn_wrf": 0, "ecmwf_ifs": 1, "cams_global": 0}
        df = df.assign(rank=df["source"].map(rank).fillna(9)).sort_values("rank")
        df = df[df["value"].notna()].drop_duplicates(["valid_time_utc", "variable"], keep="first")
        wide = df.pivot(index="valid_time_utc", columns="variable", values="value")
        return wide.reindex(columns=sorted(set(wide.columns) | set(WEATHER) | {"psfc_hpa"}))


def default_tz(lat: float, lon: float) -> str:
    """Argentina's zone inside the Argentina box; otherwise UTC (pass tz to set it)."""
    return ARGENTINA_TZ if in_argentina(lat, lon) else "UTC"


def ad_hoc_location(lat: float, lon: float, tz: str) -> dict:
    """A location record shaped like the entries in config/locations.yaml."""
    return {
        "name": f"point {lat:.4f}, {lon:.4f}",
        "lat": lat,
        "lon": lon,
        "tz": tz,
        "radius_km": 15,
        "bbox": [lat - BOX_HALF_DEG, lat + BOX_HALF_DEG, lon - BOX_HALF_DEG, lon + BOX_HALF_DEG],
        "openaq_radius_km": OPENAQ_RADIUS_KM,
    }


@contextmanager
def temporary_storage(path: Path):
    """Send every raw download of the lookup to `path` (deleted by the caller)."""
    old = os.environ.get("GOTIME_STORAGE_ROOT")
    os.environ["GOTIME_STORAGE_ROOT"] = str(path)
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("GOTIME_STORAGE_ROOT", None)
        else:
            os.environ["GOTIME_STORAGE_ROOT"] = old


def check_coordinates(lat: float, lon: float) -> None:
    if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError(f"not a valid GPS position: {lat}, {lon}")


def lookup(
    lat: float,
    lon: float,
    hours: int = 72,
    tz: str | None = None,
    openaq: bool = True,
    local_climate: bool = True,
    now=None,
) -> PointResult:
    """Fetch the point's hourly metrics for the next `hours` hours (from the current hour)."""
    from .sources import cams_global, ecmwf, smn_wrf
    from .sources import openaq as openaq_source

    check_coordinates(lat, lon)
    tz = tz or default_tz(lat, lon)
    loc = ad_hoc_location(lat, lon, tz)
    status: dict[str, str] = {}
    frames, site_frames, observed, clim = [], [], [], {}

    def attempt(name: str, job) -> bool:
        try:
            batch = job()
        except (prepared.NotPrepared, prepared.Stale, prepared.OutsideDomain) as exc:  # expected: say why
            log.info("point lookup: %s: %s", name, exc)
            status[name] = str(exc)
            return False
        except Exception as exc:  # one failing source must not stop the others
            log.warning("point lookup: %s failed: %s", name, exc)
            status[name] = f"failed: {type(exc).__name__}: {exc}"[:300]
            return False
        if batch.hourly.empty:
            status[name] = "failed: no rows"
            return False
        status[name] = "ok"
        (observed if name == "openaq" else frames).append(batch.hourly)
        site_frames.append(batch.sites)
        return True

    # The prepared stores (`gotime-data prepare smn_wrf|cams_global`) and the ERA5 climate cache live under
    # the real storage root, so they are read before the temporary root is set.
    smn_ok = attempt("smn_wrf", lambda: smn_wrf.read_point(POINT_ID, loc, now))
    cams_ok = attempt("cams_global", lambda: cams_global.read_point(POINT_ID, loc, now))
    if not cams_ok:  # say why the store was not used; the live request below sets cams_global
        status["cams_global_store"] = status.pop("cams_global")
    era5_cache = climate.cache_dir()
    with tempfile.TemporaryDirectory(prefix="gotime-point-") as tmp:
        with temporary_storage(Path(tmp)), only_location(POINT_ID, loc):
            if smn_ok:
                status["ecmwf_ifs"] = "skipped: SMN WRF answered (ECMWF is the fallback)"
            else:
                attempt("ecmwf_ifs", lambda: ecmwf.to_points(ecmwf.fetch(now)))
            if not cams_ok:  # live request for the point, as before the store existed
                attempt("cams_global", lambda: cams_global.to_points(cams_global.fetch(now, [POINT_ID])))
            if openaq:
                attempt("openaq", lambda: openaq_source.to_points(openaq_source.fetch(now, POINT_ID)))
            if local_climate:
                try:
                    clim = climate.lookup(lat, lon, tz, Path(tmp), now, cache=era5_cache)
                    status["era5"] = f"ok (cache {clim['cache']})"
                except Exception as exc:
                    log.warning("point lookup: ERA5 climate failed: %s", exc)
                    status["era5"] = f"failed: {type(exc).__name__}: {exc}"[:300]
            hourly = normalise(pd.concat(frames, ignore_index=True)) if frames else empty_hourly()
            problems = validate(hourly)  # inside the block: "point" is a known location here
            if problems:
                log.error("point lookup: rows failed validation: %s", problems)
                status["validation"] = "; ".join(problems)

    start = utc(now or pd.Timestamp.now(tz="UTC")).floor("h")
    end = start + pd.Timedelta(hours=hours)
    # Daily air values need the 23 hours before each hour, so compute them before cutting the window.
    daily = daily_air(hourly, tz)
    hourly = hourly[(hourly["valid_time_utc"] >= start) & (hourly["valid_time_utc"] < end)]
    sites = pd.concat(site_frames, ignore_index=True) if site_frames else pd.DataFrame(columns=SITE_COLUMNS)
    obs = normalise(pd.concat(observed, ignore_index=True)) if observed else empty_hourly()
    return PointResult(lat, lon, tz, hourly.reset_index(drop=True), daily, clim, sites, status, obs)


def default_cells(hourly: pd.DataFrame) -> pd.DataFrame:
    """Rows of the default cell per source (drops the CAMS `:coastal` alternative cell)."""
    if hourly.empty:
        return hourly
    return hourly[~hourly["site_id"].fillna("").str.endswith(ALTERNATIVE_SITE_SUFFIX)]


def in_argentina(lat: float, lon: float) -> bool:
    lat_min, lat_max, lon_min, lon_max = ARGENTINA_BOX
    return lat_min <= lat <= lat_max and lon_min <= lon <= lon_max


def lookup_prepared(lat: float, lon: float, hours: int = 72, now=None) -> PointResult:
    """The point lookup for the API: prepared stores and the climate cache only, never a live forecast fetch.

    SMN WRF and CAMS global come only from their prepared stores; when a store is missing, stale or does
    not cover the point, that source is reported (status text) and its values stay missing. There is no
    ECMWF fallback and no OpenAQ. The ERA5 percentiles come from the cache only (`gotime-data prepare
    climate`); a cell that is not cached is reported as not prepared, without a request.
    """
    from .sources import cams_global, smn_wrf

    check_coordinates(lat, lon)
    tz = default_tz(lat, lon)
    loc = ad_hoc_location(lat, lon, tz)
    status: dict[str, str] = {}
    frames, site_frames, clim, served, available = [], [], {}, {}, {}
    for name, module in (("smn_wrf", smn_wrf), ("cams_global", cams_global)):
        try:
            # One generation per source: the run is resolved once here; data and quality both use it.
            served[name] = prepared.newest(name, module.MAX_AGE, now)
            with STORE_READ_LOCK:
                batch = module.read_point(POINT_ID, loc, now, store=served[name])
        except (prepared.NotPrepared, prepared.Stale, prepared.OutsideDomain) as exc:
            status[name] = str(exc)
            continue
        except Exception as exc:  # a broken store must not stop the other source
            log.warning(
                "prepared lookup: %s failed: %s", name, type(exc).__name__
            )  # no message: no coordinates
            status[name] = f"failed: {type(exc).__name__}"
            continue
        status[name] = "ok"
        rows = default_cells(batch.hourly)
        times = rows.loc[rows["value"].notna(), "valid_time_utc"]
        if not times.empty:
            available[name] = (times.min(), times.max())
        frames.append(batch.hourly)
        site_frames.append(batch.sites)
    quality = {}
    for name in ("smn_wrf", "cams_global"):
        try:
            quality[name] = prepared.quality_report(name, served[name][0] if name in served else None)
        except Exception as exc:  # a broken status file must not stop the lookup
            log.warning("prepared lookup: %s quality unreadable: %s", name, type(exc).__name__)
    try:
        clim = climate.read_cached(lat, lon, tz)  # cache only: cells are filled by `prepare climate`
        status["era5"] = "ok"
    except prepared.NotPrepared as exc:
        status["era5"] = str(exc)
    except Exception as exc:
        log.warning("prepared lookup: ERA5 climate failed: %s", type(exc).__name__)
        status["era5"] = f"failed: {type(exc).__name__}"
    hourly = normalise(pd.concat(frames, ignore_index=True)) if frames else empty_hourly()
    hourly = default_cells(hourly)
    start = utc(now or pd.Timestamp.now(tz="UTC")).floor("h")
    end = start + pd.Timedelta(hours=hours)
    daily = daily_air(hourly, tz)
    hourly = hourly[(hourly["valid_time_utc"] >= start) & (hourly["valid_time_utc"] < end)]
    sites = pd.concat(site_frames, ignore_index=True) if site_frames else pd.DataFrame(columns=SITE_COLUMNS)
    sites = sites[~sites["site_id"].str.endswith(ALTERNATIVE_SITE_SUFFIX)]
    return PointResult(
        lat,
        lon,
        tz,
        hourly.reset_index(drop=True),
        daily,
        clim,
        sites.reset_index(drop=True),
        status,
        quality=quality,
        available=available,
    )


def daily_air(hourly: pd.DataFrame, tz: str) -> pd.DataFrame:
    """Per local day: the highest 24-hour mean of PM2.5, PM10 and NO2, and the maximum 8-hour O3 mean.

    These are the averaging periods of the WHO guidelines; single hours only rank hours.
    Column n_hours: the hours of that local date with a value for every air variable (all of the run,
    not only the requested window).
    """
    air = default_cells(hourly)
    air = air[air["source"] == "cams_global"]
    if air.empty:
        return pd.DataFrame()
    present = air[air["value"].notna()].assign(
        local_date=lambda d: d["valid_time_utc"].dt.tz_convert(tz).dt.date
    )
    per_var = present.groupby(["local_date", "variable"])["valid_time_utc"].nunique().unstack()
    n_hours = per_var.reindex(columns=AIR).fillna(0).min(axis=1).astype(int).rename("n_hours")
    out = []
    for var in ("pm25_ugm3", "pm10_ugm3", "no2_ugm3"):
        m = mean_24h(air, var)
        if m.empty:
            continue
        m["local_date"] = m["valid_time_utc"].dt.tz_convert(tz).dt.date
        out.append(m.groupby("local_date")["value"].max().rename(f"{var}_max_mean24h"))
    o3 = max_8h_mean(air, "o3_ugm3", tz)
    if not o3.empty:
        out.append(o3.set_index("local_date")["value"].rename("o3_ugm3_max_mean8h"))
    return pd.concat([*out, n_hours], axis=1).round(1) if out else pd.DataFrame()
