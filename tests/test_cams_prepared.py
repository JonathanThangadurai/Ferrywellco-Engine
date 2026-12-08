"""CAMS global prepared store (Argentina) on SYNTHETIC ADS responses (no network, no real data)."""

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from gotime_data import convert, prepared
from gotime_data.config import only_location
from gotime_data.point import ad_hoc_location
from gotime_data.schema import validate
from gotime_data.sources import cams_global
from tests.api_support import age_prepared_runs

# The synthetic grids here cover Buenos Aires only, so the quality gate checks that one city.
pytestmark = pytest.mark.usefixtures("showcase_ba")

RUN = pd.Timestamp("2026-12-05T00:00", tz="UTC")
BA = ad_hoc_location(-34.6037, -58.3816, "America/Argentina/Buenos_Aires")
LATS = [-34.0, -34.4, -34.8, -35.2]  # descending, as the ADS sends them
LONS = [-59.2, -58.8, -58.4, -58.0]
# Land share: the nearest cell to Buenos Aires (-34.8, -58.4) is made "sea", so the land cell is -34.4, -58.4.
LSM = np.array(
    [[1.0, 1.0, 1.0, 0.0], [1.0, 1.0, 0.9, 0.0], [1.0, 1.0, 0.3, 0.0], [1.0, 1.0, 1.0, 0.0]], dtype="float32"
)


def forecast(variables: dict[str, float], run: pd.Timestamp, level: bool) -> xr.Dataset:
    """A small file shaped like an ADS CAMS global NetCDF (forecast_period x reference time x lat x lon)."""
    steps = pd.to_timedelta(range(cams_global.MAX_LEAD + 1), unit="h")
    dims = (
        ("forecast_period", "forecast_reference_time")
        + (("model_level",) if level else ())
        + (
            "latitude",
            "longitude",
        )
    )
    shape = (len(steps), 1) + ((1,) if level else ()) + (len(LATS), len(LONS))
    coords = {
        "forecast_period": steps,
        "forecast_reference_time": [run.tz_localize(None)],
        "latitude": LATS,
        "longitude": [lon + 360 for lon in LONS] if level else LONS,  # as the ADS sends them
        "valid_time": (("forecast_reference_time", "forecast_period"), [run.tz_localize(None) + steps]),
    }
    if level:
        coords["model_level"] = [137.0]
    ds = xr.Dataset({k: (dims, np.full(shape, v, dtype="float32")) for k, v in variables.items()}, coords)
    if level:  # NO2 grows by column (1x, 2x, 3x, 4x from west to east), so a wrong cell shows
        ds["no2"] = ds["no2"] * xr.DataArray(np.arange(1, len(LONS) + 1, dtype="float32"), dims="longitude")
    return ds


@pytest.fixture
def ads(monkeypatch):
    """Answer ADS requests with synthetic files; record which variables were asked for."""
    asked = []

    def retrieve(url_name, dataset, request, target):
        asked.append(request["variable"])
        run = pd.Timestamp(request["date"][0].split("/")[0] + "T" + request["time"][0], tz="UTC")
        if request["variable"] == ["land_sea_mask"]:
            ds = xr.Dataset({"lsm": (("latitude", "longitude"), LSM)}, {"latitude": LATS, "longitude": LONS})
        elif "model_level" in request:
            ds = forecast({"no2": 2e-8, "go3": 5e-8}, run, level=True)
        else:
            ds = forecast({"pm2p5": 1.2e-8, "pm10": 2e-8, "sp": 101325.0, "t2m": 298.15}, run, level=False)
        ds.to_netcdf(target)

    monkeypatch.setattr(cams_global, "ads_retrieve", retrieve)
    return asked


def test_prepare_writes_the_run_and_fetches_the_mask_once(storage, ads):
    folder = cams_global.prepare(RUN)
    assert folder == prepared.store_dir("cams_global") / "2026120500"
    assert {p.name for p in folder.iterdir()} == {"surface.nc", "level137.nc", "quality.json"}
    assert prepared.run_quality(folder)["status"] == "passed"
    assert cams_global.static_lsm_file().exists()
    cams_global.prepare(RUN + pd.Timedelta(hours=12))
    assert sum(v == ["land_sea_mask"] for v in ads) == 1  # static: fetched once
    assert not list(folder.parent.glob("*.partial"))


def test_keeps_the_newest_run_plus_one_spare(storage, ads):
    runs = [RUN + pd.Timedelta(hours=12 * k) for k in range(3)]
    for run in runs:
        cams_global.prepare(run)
        age_prepared_runs("cams_global")  # published 12 h apart, as in operation
    assert [p.name for p in prepared.runs("cams_global")] == [f"{r:%Y%m%d%H}" for r in runs[1:]]


def test_land_cell_from_the_cams_mask_with_distance(storage, ads):
    cams_global.prepare(RUN)
    batch = cams_global.read_point("point", BA, now=RUN + pd.Timedelta(hours=13))
    sites = batch.sites.set_index("site_id")
    land = sites.loc["grid:cams_global:point"]
    assert (land["lat"], land["lon"]) == (-34.4, -58.4)
    assert "CAMS global land-sea mask" in land["name"] and "(22.7 km, land 0.9)" in land["name"]
    coastal = sites.loc["grid:cams_global:point:coastal"]
    assert (coastal["lat"], coastal["lon"]) == (-34.8, -58.4) and "(21.9 km" in coastal["name"]
    with only_location("point", BA):
        assert validate(batch.hourly) == []
    pm = batch.hourly.query("variable == 'pm25_ugm3' and site_id == 'grid:cams_global:point'")["value"]
    assert len(pm) == cams_global.MAX_LEAD + 1 and pm.round(3).eq(12.0).all()


def test_not_prepared_stale_and_outside_the_box(storage, ads):
    with pytest.raises(prepared.NotPrepared):
        cams_global.read_point("point", BA, now=RUN)
    cams_global.prepare(RUN)
    with pytest.raises(prepared.Stale):
        cams_global.read_point("point", BA, now=RUN + pd.Timedelta(hours=37))
    with pytest.raises(prepared.OutsideDomain):
        cams_global.read_point("point", ad_hoc_location(52.37, 4.90, "UTC"), now=RUN)


def test_live_path_lines_up_model_level_longitudes(storage, ads, monkeypatch):
    """Live point fetch (fallback): NO2/O3 come at 0..360 longitudes; values must be at the chosen cell."""
    with only_location("point", BA):
        raw = cams_global.fetch(RUN + pd.Timedelta(hours=13), ["point"])
        batch = cams_global.to_points(raw)
    site = batch.sites.set_index("site_id").loc["grid:cams_global:point"]
    assert (site["lat"], site["lon"]) == (-34.8, -58.4)  # plain nearest cell (no mask on the live path)
    no2 = batch.hourly.query("variable == 'no2_ugm3' and site_id == 'grid:cams_global:point'")["value"]
    expected = convert.mmr_to_ugm3(pd.Series([2e-8 * 3]), pd.Series([101325.0]), pd.Series([298.15]))[0]
    assert len(no2) == cams_global.MAX_LEAD + 1 and no2.to_numpy() == pytest.approx(expected, rel=1e-5)


def city_cell(ds):
    """True at the Buenos Aires land cell (-34.4, -58.4) of the synthetic grid."""
    return (ds["latitude"] == -34.4) & (ds["longitude"] == -58.4)


def hours(ds, first: int, end: int):
    """True for forecast steps first..end-1."""
    return ds["forecast_period"].isin(ds["forecast_period"].values[first:end])


@pytest.mark.parametrize(
    "damage, problem",
    [
        (lambda ds: ds.isel(forecast_period=slice(0, 100)), "surface: 100 of 121 hours"),
        (lambda ds: ds.drop_vars("pm10"), "surface: pm10 missing"),
        (
            lambda ds: ds.assign(t2m=ds["t2m"].where(ds["forecast_period"] != ds["forecast_period"][5])),
            "buenos_aires: t2m missing in 1 hour(s), leads 5",
        ),
        (  # only the Buenos Aires land cell (-34.4, -58.4) is empty, in hours 7-9; the rest is full
            lambda ds: ds.assign(pm2p5=ds["pm2p5"].where(~(city_cell(ds) & hours(ds, 7, 10)))),
            "buenos_aires: pm2p5 missing in 3 hour(s), leads 7-9",
        ),
    ],
)
def test_quality_gate_keeps_the_previous_run(storage, ads, monkeypatch, damage, problem):
    """An incomplete ADS run is not published; the previous run stays and the rejection is recorded."""
    cams_global.prepare(RUN)
    newer = RUN + pd.Timedelta(hours=12)
    good = cams_global.ads_retrieve

    def incomplete(url_name, dataset, request, target):
        good(url_name, dataset, request, target)
        if "model_level" not in request and request["variable"] != ["land_sea_mask"]:
            with xr.open_dataset(target) as ds:
                broken = damage(ds.load())
            broken.to_netcdf(target)

    monkeypatch.setattr(cams_global, "ads_retrieve", incomplete)
    with pytest.raises(prepared.QualityFailed, match="not published"):
        cams_global.prepare(newer)
    assert [p.name for p in prepared.runs("cams_global")] == ["2026120500"]
    assert not list(prepared.store_dir("cams_global").glob("*.partial"))
    report = prepared.quality_report("cams_global")
    assert report["rejected_run"]["problems"] == [problem]
    monkeypatch.setattr(cams_global, "ads_retrieve", good)
    cams_global.prepare(newer)  # the next try downloads the run again and passes
    assert prepared.quality_report("cams_global") == {"run_quality": "passed"}


def test_an_empty_cell_elsewhere_does_not_block_the_run(storage, ads, monkeypatch):
    """The gate checks the cell chosen for each showcase city, not "any cell": a gap at the sea cell
    (-34.8, -58.4) next to Buenos Aires is published."""
    good = cams_global.ads_retrieve

    def gap(url_name, dataset, request, target):
        good(url_name, dataset, request, target)
        if "model_level" not in request and request["variable"] != ["land_sea_mask"]:
            with xr.open_dataset(target) as ds:
                ds = ds.load()
            sea = (ds["latitude"] == -34.8) & (ds["longitude"] == -58.4)
            ds.assign(pm10=ds["pm10"].where(~sea)).to_netcdf(target)

    monkeypatch.setattr(cams_global, "ads_retrieve", gap)
    folder = cams_global.prepare(RUN)
    assert prepared.run_quality(folder)["cities"] == ["buenos_aires"]
