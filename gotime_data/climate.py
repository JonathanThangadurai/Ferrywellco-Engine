"""Local climate of one point from ERA5: what counts as warm or hot *there*.

The same 30 C day is ordinary in one city and rare in another, so heat is judged against the local
climate. The ERA5 time-series service (CDS dataset reanalysis-era5-single-levels-timeseries) returns
hourly 2 m temperature for the ERA5 0.25 deg cell containing a point, for many years, in one request.
From YEARS complete years we take the daily mean temperature (local calendar days) in the local warm
season and report its 75th, 90th and 99th percentiles.

Warm season follows the hemisphere: May-September in the north, November-March in the south.
"""

import logging
from pathlib import Path

import numpy as np
import pandas as pd
import xarray as xr

from .convert import kelvin_to_celsius
from .sources._common import ads_retrieve, now_utc
from .sources.era5 import open_download

log = logging.getLogger(__name__)

DATASET = "reanalysis-era5-single-levels-timeseries"
YEARS = 20
PERCENTILES = (75, 90, 99)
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


def lookup(lat: float, lon: float, tz: str, workdir: Path, now=None) -> dict:
    """Warm-season percentiles for the point, plus the ERA5 cell they come from."""
    ds = open_download(fetch(lat, lon, workdir / "era5_timeseries.nc", now))
    out = warm_season_percentiles(hourly_t2m_c(ds), lat, tz)
    for name in ("latitude", "longitude"):
        if name in ds:
            out[f"era5_cell_{name[:3]}"] = round(float(np.asarray(ds[name].values).ravel()[0]), 2)
    out["source"] = "era5"
    return out
