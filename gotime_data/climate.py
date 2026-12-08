"""Local climate of one point from ERA5: what counts as warm or hot *there*.

The same 30 C day is ordinary in one city and rare in another, so heat is judged against the local
climate. The ERA5 time-series service (CDS dataset reanalysis-era5-single-levels-timeseries) returns
hourly 2 m temperature for the ERA5 0.25 deg cell containing a point, for many years, in one request.
From YEARS complete years we take the daily mean temperature (local calendar days) in the local warm
season and report its 75th, 90th and 99th percentiles.

Warm season follows the hemisphere: May-September in the north, November-March in the south.

Cache: the percentiles of each ERA5 0.25 deg cell are kept in <root>/static/era5_climate/<lat>_<lon>.json
(keyed by the cell the ERA5 file reports, with the years and time zone used). The cell of a point is
predicted by rounding to 0.25 deg.

Who writes the cache: `gotime-data prepare climate` (prepare(): the cities in config/climate_cities.yaml,
run by the scheduler on start and weekly; a cell is fetched again only when a new year has completed) and
the command line point lookup (lookup()). The API only reads it (read_cached()): an uncached cell is
"not prepared", never a CDS request inside a request.
"""

import json
import logging
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd
import xarray as xr
import yaml

from .config import REPO_ROOT, raw_dir
from .convert import kelvin_to_celsius
from .prepared import NotPrepared
from .sources._common import ads_retrieve, now_utc
from .sources.era5 import open_download

log = logging.getLogger(__name__)

DATASET = "reanalysis-era5-single-levels-timeseries"
YEARS = 20
PERCENTILES = (75, 90, 99)
CITIES_FILE = REPO_ROOT / "config" / "climate_cities.yaml"
ATTRIBUTION = "Copernicus Climate Change Service (C3S), ERA5 hourly time series, CC BY 4.0"


def warm_months(lat: float) -> tuple[int, ...]:
    """Months of the local warm season: May-Sep north of the equator, Nov-Mar south of it."""
    return (5, 6, 7, 8, 9) if lat >= 0 else (11, 12, 1, 2, 3)


def years(now=None) -> tuple[int, int]:
    """The last YEARS complete calendar years."""
    last = pd.Timestamp(now or now_utc()).year - 1
    return last - YEARS + 1, last


def fetch(lat: float, lon: float, target: Path, now=None) -> Path:
    """One CDS request: hourly 2 m temperature at the point for YEARS complete years."""
    first, last = years(now)
    if not target.exists():
        ads_retrieve(
            "CDS_URL",
            DATASET,
            {
                "variable": ["2m_temperature"],
                "location": {"latitude": round(lat, 3), "longitude": round(lon, 3)},
                "date": [f"{first}-01-01/{last}-12-31"],
                "data_format": "netcdf",
            },
            target,
        )
    return target


def hourly_t2m_c(ds: xr.Dataset) -> pd.Series:
    """Hourly 2 m temperature in deg C, indexed by UTC time (handles 'valid_time' or 'time')."""
    tname = "valid_time" if "valid_time" in ds.coords or "valid_time" in ds else "time"
    values = np.asarray(ds["t2m"].values, dtype="float64").ravel()
    index = pd.to_datetime(np.asarray(ds[tname].values).ravel(), utc=True)
    return pd.Series(kelvin_to_celsius(values), index=index).sort_index()


def warm_season_percentiles(hourly_c: pd.Series, lat: float, tz: str) -> dict:
    """Percentiles of the daily mean temperature on warm-season days (days with all 24 hours)."""
    local = hourly_c.tz_convert(tz)
    days = local.groupby(local.index.date).agg(["mean", "count"])
    days.index = pd.DatetimeIndex(days.index)
    days = days[days["count"] >= 23]  # 23/25-hour days around clock changes count too
    warm = days.loc[days.index.month.isin(warm_months(lat)), "mean"]
    names = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    season = warm_months(lat)
    return {
        "variable": "daily mean t2m_c, warm season",
        "season": f"{names[season[0] - 1]}-{names[season[-1] - 1]}",
        **{f"p{p}_c": round(float(np.percentile(warm, p)), 1) for p in PERCENTILES},
        "n_days": int(warm.size),
        "first_year": int(days.index.year.min()),
        "last_year": int(days.index.year.max()),
    }


def cache_dir() -> Path:
    """<root>/static/era5_climate/ (resolve it before a point lookup switches to a temporary root)."""
    return raw_dir().parent / "static" / "era5_climate"


def cell_of(lat: float, lon: float) -> tuple[float, float]:
    """The ERA5 0.25 deg cell centre nearest to the point."""
    return round(lat * 4) / 4, round(lon * 4) / 4


def cache_file(cache: Path, cell_lat: float, cell_lon: float) -> Path:
    return cache / f"{cell_lat:.2f}_{cell_lon:.2f}.json"


def lookup(lat: float, lon: float, tz: str, workdir: Path, now=None, cache: Path | None = None) -> dict:
    """Warm-season percentiles for the point, plus the ERA5 cell they come from (command line point lookup).

    With `cache`, a stored result for the point's cell (same time zone) is returned without a request,
    and a new result is stored. `cache` in the result says "hit" or "stored". The API never calls this:
    it reads the cache only (read_cached) and cells are filled by prepare().
    """
    return read_cache(cache, lat, lon, tz) or _fetch_and_store(lat, lon, tz, workdir, now, cache)


def read_cached(lat: float, lon: float, tz: str, cache: Path | None = None) -> dict:
    """The cached percentiles for the point's cell, or NotPrepared; never a request (API)."""
    found = read_cache(cache or cache_dir(), lat, lon, tz)
    if found is None:
        raise NotPrepared("not prepared: climate cell not cached (`gotime-data prepare climate`)")
    return found


def read_cache(cache: Path | None, lat: float, lon: float, tz: str) -> dict | None:
    if cache is None:
        return None
    path = cache_file(cache, *cell_of(lat, lon))
    if path.exists():
        out = json.loads(path.read_text())
        if out.get("tz") == tz:
            return out | {"cache": "hit"}
    return None


def _fetch_and_store(lat: float, lon: float, tz: str, workdir: Path, now, cache: Path | None) -> dict:
    ds = open_download(fetch(lat, lon, workdir / "era5_timeseries.nc", now))
    out = warm_season_percentiles(hourly_t2m_c(ds), lat, tz)
    for name in ("latitude", "longitude"):
        if name in ds:
            out[f"era5_cell_{name[:3]}"] = round(float(np.asarray(ds[name].values).ravel()[0]), 2)
    out |= {"source": "era5", "tz": tz, "computed_utc": now_utc().isoformat(timespec="seconds")}
    if cache is not None and "era5_cell_lat" in out:
        path = cache_file(cache, out["era5_cell_lat"], out["era5_cell_lon"])
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix(".partial")
        partial.write_text(json.dumps(out, indent=1))
        partial.replace(path)  # a reader never sees half a file
        out = out | {"cache": "stored"}
    return out


# ---- prepare: fill the cache for a list of cities (`gotime-data prepare climate`, scheduler weekly) ----


def cities() -> dict[str, dict]:
    """The cities in config/climate_cities.yaml: id -> {name, lat, lon}."""
    return yaml.safe_load(CITIES_FILE.read_text())["cities"]


def city_ids(names: list[str] | None) -> list[str]:
    """City ids for names such as "Buenos Aires", "buenos_aires" or "Mar del Plata" (default: all cities)."""
    known = cities()
    if not names:
        return list(known)
    by_name = {_key(c["name"]): cid for cid, c in known.items()} | {_key(cid): cid for cid in known}
    unknown = [n for n in names if _key(n) not in by_name]
    if unknown:
        raise ValueError(f"unknown cities: {', '.join(unknown)} (see {CITIES_FILE.name})")
    return [by_name[_key(n)] for n in names]


def _key(name: str) -> str:
    return name.strip().lower().replace("-", " ").replace("_", " ")


def cells_for(lat: float, lon: float, ring: int = 0) -> list[tuple[float, float]]:
    """The ERA5 cell of the point (rounded to 2 decimals, as the API does) and `ring` cells around it."""
    clat, clon = cell_of(round(lat, 2), round(lon, 2))
    steps = range(-ring, ring + 1)
    return [(clat + 0.25 * i, clon + 0.25 * j) for i in steps for j in steps]


def is_current(cache: Path, cell_lat: float, cell_lon: float, tz: str, now=None) -> bool:
    """The cell is cached for this time zone and covers the newest complete year."""
    path = cache_file(cache, cell_lat, cell_lon)
    if not path.exists():
        return False
    entry = json.loads(path.read_text())
    return entry.get("tz") == tz and entry.get("last_year") == years(now)[1]


def prepare(names: list[str] | None = None, ring: int = 0, now=None) -> dict[str, list[str]]:
    """Fetch every listed city's cell that is not cached (or not up to date) into the cache.

    One CDS request per cell, one at a time (about 1 min each). A cell that fails does not stop the
    others; RuntimeError afterwards lists the failures, so a scheduled job retries only those.
    Returns {"stored": [...], "cached": [...]} as "city lat_lon".
    """
    from .point import default_tz

    cache = cache_dir()
    done: dict[str, list[str]] = {"stored": [], "cached": [], "failed": []}
    known = cities()
    for cid in city_ids(names):
        city = known[cid]
        tz = default_tz(city["lat"], city["lon"])
        for cell_lat, cell_lon in cells_for(city["lat"], city["lon"], ring):
            label = f"{cid} {cell_lat:.2f}_{cell_lon:.2f}"
            if is_current(cache, cell_lat, cell_lon, tz, now):
                done["cached"].append(label)
                continue
            try:
                with tempfile.TemporaryDirectory(prefix="gotime-climate-") as tmp:
                    _fetch_and_store(cell_lat, cell_lon, tz, Path(tmp), now, cache)
                done["stored"].append(label)
                log.info("climate: %s stored", label)
            except Exception as exc:
                log.error("climate: %s failed: %s", label, type(exc).__name__)
                done["failed"].append(f"{label}: {type(exc).__name__}")
    if done["failed"]:
        raise RuntimeError("climate cells failed: " + "; ".join(done["failed"]))
    return {"stored": done["stored"], "cached": done["cached"]}
