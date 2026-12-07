"""Local climate of one point from ERA5: what counts as warm or hot *there*.

The same 30 C day is ordinary in one city and rare in another, so heat is judged against the local
climate. The ERA5 time-series service (CDS dataset reanalysis-era5-single-levels-timeseries) returns
hourly 2 m temperature for the ERA5 0.25 deg cell containing a point, for many years, in one request.
From YEARS complete years we take the daily mean temperature (local calendar days) in the local warm
season and report its 75th, 90th and 99th percentiles.

Warm season follows the hemisphere: May-September in the north, November-March in the south.

Cache: the percentiles of each ERA5 0.25 deg cell are kept permanently in
<root>/static/era5_climate/<lat>_<lon>.json (keyed by the cell the ERA5 file reports, with the years and
time zone used), so later lookups in the same cell need no CDS request. The cell of a point is predicted
by rounding to 0.25 deg; a point exactly halfway between two cells may miss the cache (it is then
fetched again, which is only slower).
"""

import json
import logging
import threading
from pathlib import Path

import numpy as np
import pandas as pd
import xarray as xr

from .config import raw_dir
from .convert import kelvin_to_celsius
from .sources._common import ads_retrieve, now_utc
from .sources.era5 import open_download

log = logging.getLogger(__name__)

DATASET = "reanalysis-era5-single-levels-timeseries"
YEARS = 20
PERCENTILES = (75, 90, 99)
_FETCH_LOCK = threading.Lock()  # one CDS request at a time per process (CDS queue rule)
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
    """Warm-season percentiles for the point, plus the ERA5 cell they come from.

    With `cache`, a stored result for the point's cell (same time zone) is returned without a request,
    and a new result is stored. `cache` in the result says "hit" or "stored".
    """
    cached = read_cache(cache, lat, lon, tz)
    if cached:
        return cached
    with _FETCH_LOCK:  # two requests for the same new cell: the second one finds the first one's result
        return (
            cached
            if (cached := read_cache(cache, lat, lon, tz))
            else _fetch_and_store(lat, lon, tz, workdir, now, cache)
        )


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
        path.write_text(json.dumps(out, indent=1))
        out = out | {"cache": "stored"}
    return out
