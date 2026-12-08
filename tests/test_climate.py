"""Local climate percentiles on SYNTHETIC hourly temperatures (no network)."""

import json

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from gotime_data import climate, showcase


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


def test_read_cached_never_requests(tmp_path, monkeypatch):
    monkeypatch.setattr(climate, "fetch", lambda *a, **k: pytest.fail("the API path must not request ERA5"))
    with pytest.raises(climate.NotPrepared, match="not prepared"):
        climate.read_cached(-34.6037, -58.3816, "America/Argentina/Buenos_Aires", cache=tmp_path)


def test_one_showcase_list_and_names():
    ids = showcase.city_ids()
    assert len(ids) == 11 and ids[0] == "buenos_aires" and "ushuaia" in ids
    assert showcase.city_ids(["Buenos Aires", "mar_del_plata", " San Miguel de Tucuman"]) == [
        "buenos_aires",
        "mar_del_plata",
        "san_miguel_de_tucuman",
    ]
    with pytest.raises(ValueError, match="unknown cities: Atlantis"):
        showcase.city_ids(["Atlantis"])
    assert showcase.point("buenos_aires") == (-34.6, -58.38)  # as the API rounds a request


def test_missing_cities_lists_uncached_cells(storage):
    from tests.api_support import synthetic_climate_cache

    assert climate.missing_cities() == showcase.city_ids()
    salta = showcase.cities()["salta"]
    synthetic_climate_cache([(salta["lat"], salta["lon"])])
    assert "salta" not in climate.missing_cities() and len(climate.missing_cities()) == 10
    synthetic_climate_cache()  # every showcase city
    assert climate.missing_cities() == []


def test_prepare_stops_starting_cells_at_the_deadline(storage, monkeypatch):
    calls = []
    monkeypatch.setattr(climate, "_fetch_and_store", lambda *a: calls.append(a))
    past = pd.Timestamp("2026-01-01", tz="UTC")
    with pytest.raises(RuntimeError, match="buenos_aires -34.50_-58.50: budget"):
        climate.prepare(["Buenos Aires", "Cordoba"], deadline=past)
    assert calls == []  # no CDS request after the deadline


def test_cells_for_a_city_and_a_ring():
    assert climate.cells_for(-34.6037, -58.3816) == [(-34.5, -58.5)]  # the cell the API looks up
    ring = climate.cells_for(-34.6037, -58.3816, ring=1)
    assert len(ring) == 9 and (-34.75, -58.25) in ring


def test_prepare_fetches_missing_cells_only_and_reports_failures(storage, monkeypatch):
    """First run stores the cells; the second finds them cached; a failing cell does not stop the others."""
    calls, failing = [], {(-31.5, -64.25)}  # Cordoba's cell fails on the first run

    def fake_fetch_and_store(lat, lon, tz, workdir, now, cache):
        calls.append((lat, lon))
        if (lat, lon) in failing:
            raise RuntimeError("cds busy")
        entry = {"tz": tz, "last_year": climate.years(now)[1], "era5_cell_lat": lat, "era5_cell_lon": lon}
        cache.mkdir(parents=True, exist_ok=True)
        climate.cache_file(cache, lat, lon).write_text(json.dumps(entry))

    monkeypatch.setattr(climate, "_fetch_and_store", fake_fetch_and_store)
    now = pd.Timestamp("2026-12-08")
    with pytest.raises(RuntimeError, match="cordoba -31.50_-64.25"):
        climate.prepare(["Buenos Aires", "Cordoba", "Mendoza"], now=now)
    assert len(calls) == 3
    failing.clear()
    done = climate.prepare(["Buenos Aires", "Cordoba", "Mendoza"], now=now)
    assert done == {
        "stored": ["cordoba -31.50_-64.25"],
        "cached": ["buenos_aires -34.50_-58.50", "mendoza -33.00_-68.75"],
    }
    found = climate.read_cached(-34.6037, -58.3816, "America/Argentina/Buenos_Aires")
    assert found["cache"] == "hit"
    # A new year has completed: the cells are fetched again (the cache is never older than one year).
    assert not climate.is_current(
        climate.cache_dir(), -34.5, -58.5, "America/Argentina/Buenos_Aires", pd.Timestamp("2027-01-02")
    )
