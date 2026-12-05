"""Local climate percentiles on SYNTHETIC hourly temperatures (no network)."""

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from gotime_data import climate


def test_warm_season_follows_the_hemisphere():
    assert climate.warm_months(52.4) == (5, 6, 7, 8, 9)
    assert climate.warm_months(-34.6) == (11, 12, 1, 2, 3)


def test_south_uses_november_to_march_only():
    index = pd.date_range("2006-01-01", "2025-12-31 23:00", freq="h", tz="UTC")
    summer = index.month.isin([11, 12, 1, 2, 3])
    values = pd.Series(np.where(summer, 25.0, 10.0), index=index)
    out = climate.warm_season_percentiles(values, -34.6, "America/Argentina/Buenos_Aires")
    assert out["season"] == "Nov-Mar"
    assert out["p75_c"] == pytest.approx(25.0, abs=0.1)  # winter days (10 C) are left out
    assert out["first_year"] == 2006 and out["last_year"] == 2025


def test_kelvin_series_from_a_timeseries_file():
    times = pd.date_range("2025-01-01", periods=3, freq="h")
    ds = xr.Dataset({"t2m": ("valid_time", [293.15, 294.15, 295.15])}, coords={"valid_time": times})
    s = climate.hourly_t2m_c(ds)
    assert s.tolist() == pytest.approx([20.0, 21.0, 22.0]) and str(s.index.tz) == "UTC"


def test_years_are_complete_calendar_years():
    assert climate.years(pd.Timestamp("2026-12-05")) == (2006, 2025)


def test_cell_of_rounds_to_the_era5_grid():
    assert climate.cell_of(-34.6037, -58.3816) == (-34.5, -58.5)  # the cell the live file reported


def test_percentiles_are_cached_per_era5_cell(tmp_path, monkeypatch):
    """First lookup requests ERA5 and stores the result; a second point in the same cell reads the cache."""
    index = pd.date_range("2006-01-01", "2025-12-31 23:00", freq="h")
    ds = xr.Dataset(
        {"t2m": ("valid_time", np.full(len(index), 298.15, dtype="float32"))},
        coords={"valid_time": index, "latitude": -34.5, "longitude": -58.5},
    )
    calls = []
    monkeypatch.setattr(climate, "fetch", lambda *a, **k: calls.append(a) or tmp_path / "x.nc")
    monkeypatch.setattr(climate, "open_download", lambda path: ds)
    cache, tz = tmp_path / "cache", "America/Argentina/Buenos_Aires"
    first = climate.lookup(-34.6037, -58.3816, tz, tmp_path, cache=cache)
    assert first["cache"] == "stored" and (cache / "-34.50_-58.50.json").exists()
    assert (first["first_year"], first["last_year"]) == (2006, 2025)
    second = climate.lookup(-34.55, -58.45, tz, tmp_path, cache=cache)  # same 0.25 deg cell
    assert second["cache"] == "hit" and second["p90_c"] == first["p90_c"] == 25.0
    assert len(calls) == 1
    climate.lookup(-34.6037, -58.3816, "UTC", tmp_path, cache=cache)  # other time zone: computed again
    assert len(calls) == 2
