"""SMN WRF prepare + point read on SYNTHETIC files served by a fake HTTP server (no network, no real data)."""

import h5py
import httpx
import numpy as np
import pandas as pd
import pytest
import xarray as xr

from gotime_data import prepared, showcase
from gotime_data.config import only_location
from gotime_data.point import ad_hoc_location
from gotime_data.schema import validate
from gotime_data.sources import smn_wrf
from tests.api_support import age_prepared_runs

# The synthetic grids here cover Buenos Aires only, so the quality gate checks that one city.
pytestmark = pytest.mark.usefixtures("showcase_ba")

RUN = pd.Timestamp("2026-12-05T12:00", tz="UTC")
LEADS = 3
POINT = (-34.60, -58.39)  # Buenos Aires (grid point -34.60, -58.40)
BA = ad_hoc_location(*POINT, "America/Argentina/Buenos_Aires")


def fake_file(lead: int, empty_t2: str | None = None) -> bytes:
    """A small file shaped like an SMN hourly file: time x y x x, 2-D lat/lon, one chunk per field.

    empty_t2 (quality gate): "all" - T2 has no value anywhere in this hour; "city" - no value only at the
    Buenos Aires point, the rest of the field is full; "other" - no value at another point only.
    """
    y, x = np.arange(20), np.arange(15)
    lat = -35.0 + 0.04 * y[:, None] + 0.0 * x[None, :]
    lon = -58.8 + 0.0 * y[:, None] + 0.04 * x[None, :]
    field = np.ones((1, 20, 15), dtype="float32")
    ds = xr.Dataset(
        {
            "T2": (("time", "y", "x"), field * (20 + lead)),
            "HR2": (("time", "y", "x"), field * 60),
            "magViento10": (("time", "y", "x"), field * 4),
            "PP": (("time", "y", "x"), field * (0 if lead == 0 else 0.5)),
            "ACSWDNB": (("time", "y", "x"), field * 3600 * 100 * lead),  # 100 W/m2 every hour
            "dirViento10": (("time", "y", "x"), field * 270),  # wind from the west
            "PSFC": (("time", "y", "x"), field * 1010),
            "SMOIS": (("time", "y", "x"), field * 0.3),  # not one of ours: must not be stored
        },
        coords={
            "time": ("time", [float(lead)]),
            "lat": (("y", "x"), lat.astype("float32")),
            "lon": (("y", "x"), lon.astype("float32")),
        },
    )
    ds["T2"][0, 10, 10] = 30 + lead  # the point nearest to Buenos Aires gets its own value
    ds["HR2"][0, 10, 10] = 104 if lead == 2 else 60  # SMN sometimes gives RH above 100 %
    if empty_t2 == "all":
        ds["T2"][:] = np.nan
    elif empty_t2 == "city":  # the point the gate (and the API) uses for Buenos Aires
        f32 = lat.astype("float32"), lon.astype("float32")  # as stored, so a tie resolves the same way
        i, j, _ = smn_wrf.nearest_point(*f32, *showcase.point("buenos_aires"))
        ds["T2"][0, i, j] = np.nan
    elif empty_t2 == "other":
        ds["T2"][0, 2, 3] = np.nan
    return bytes(ds.to_netcdf(engine="h5netcdf"))


@pytest.fixture
def bucket(monkeypatch):
    """Serve fake files for RUN (and other runs added by tests); record the requests."""
    files = {}

    def add_run(run, leads=range(LEADS + 1), skip=(), empty_t2=(), how="all"):
        for lead in leads:
            if lead not in skip:
                files[smn_wrf.file_path(run, lead)] = fake_file(lead, how if lead in empty_t2 else None)
        files[smn_wrf.file_path(run, smn_wrf.MAX_LEAD)] = fake_file(LEADS)  # the run counts as complete

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.headers.get("range")))
        data = files.get(request.url.path)
        if data is None:
            return httpx.Response(404)
        headers = {"content-length": str(len(data))}
        return httpx.Response(200, headers=headers, content=b"" if request.method == "HEAD" else data)

    real = httpx.Client
    monkeypatch.setattr(smn_wrf.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler)))
    add_run(RUN)
    return add_run, seen


def prepare(run=RUN):
    return smn_wrf.prepare(run, max_lead=LEADS)


def test_prepare_writes_a_tiled_store_and_deletes_the_raw_files(storage, bucket):
    path = prepare()
    assert path == smn_wrf.store_path(RUN) and path.exists()
    with h5py.File(path) as f:
        assert set(smn_wrf.VARIABLES) <= set(f) and "SMOIS" not in f
        assert f["T2"].shape == (LEADS + 1, 20, 15) and f["T2"].chunks == (LEADS + 1, 20, 15)
        assert f["lead"][:].tolist() == list(range(LEADS + 1))
        assert f.attrs["bytes_downloaded"] > 0
    assert not (storage / "raw" / "smn_wrf").exists() or not any((storage / "raw" / "smn_wrf").rglob("*"))
    assert not list(path.parent.glob("*.partial"))
    _, seen = bucket
    assert all(r is None for _, _, r in seen)  # whole files, no range reads


def test_newest_complete_run_is_00z_or_12z(storage, bucket):
    add_run, _ = bucket
    add_run(RUN + pd.Timedelta(hours=6))  # an 18z run exists but is not used
    with httpx.Client() as http:
        assert smn_wrf.latest_run(http, RUN + pd.Timedelta(hours=10)) == RUN


def test_crop_keeps_only_the_index_box_around_argentina():
    lat = np.array([[-60.0, -60.0, -60.0], [-34.0, -34.0, -34.0], [-30.0, -30.0, -30.0]])
    lon = np.array([[-80.0, -60.0, -50.0], [-80.0, -60.0, -50.0], [-80.0, -60.0, -50.0]])
    ys, xs = smn_wrf.crop_slices(lat, lon)
    assert (ys, xs) == (slice(1, 3), slice(1, 2))


def test_rows_at_the_nearest_point(storage, bucket):
    prepare()
    batch = smn_wrf.read_point("point", BA, now=RUN + pd.Timedelta(hours=1))
    df = batch.hourly
    with only_location("point", BA):
        assert validate(df) == []
    t = df[df["variable"] == "t2m_c"].set_index("valid_time_utc")["value"]
    assert t[RUN] == 30 and t[RUN + pd.Timedelta(hours=3)] == 33
    site = batch.sites.iloc[0]
    assert site["lat"] == pytest.approx(-34.6, abs=0.001) and site["lon"] == pytest.approx(-58.4, abs=0.001)


def test_relative_humidity_above_100_is_capped_and_marked(storage, bucket):
    prepare()
    df = smn_wrf.read_point("point", BA, now=RUN).hourly
    rh = df[df["variable"] == "rh2m_pct"].set_index("valid_time_utc")
    capped = rh.loc[RUN + pd.Timedelta(hours=2)]
    assert capped["value"] == 100 and "capped" in capped["method"]
    assert rh["method"].isna().sum() == LEADS  # the other hours are untouched


def test_hour_sums_start_at_the_hour_before_the_file(storage, bucket):
    prepare()
    df = smn_wrf.read_point("point", BA, now=RUN).hourly
    pp = df[df["variable"] == "precip_mm"].set_index("valid_time_utc")["value"]
    assert pp.index.min() == RUN and len(pp) == LEADS  # file 1 holds RUN..RUN+1 h, stored at RUN
    sw = df[df["variable"] == "ssrd_wm2"].set_index("valid_time_utc")["value"]
    assert sw.tolist() == pytest.approx([100.0] * LEADS)


def test_a_published_run_records_that_it_passed(storage, bucket):
    prepare()
    assert prepared.run_quality(smn_wrf.store_path(RUN))["status"] == "passed"
    assert prepared.quality_report("smn_wrf") == {"run_quality": "passed"}


def test_an_empty_point_elsewhere_does_not_block_the_run(storage, bucket):
    """The gate checks the showcase cities' points, not "any cell": a gap at another point is published."""
    add_run, _ = bucket
    newer = RUN + pd.Timedelta(hours=12)
    add_run(newer, empty_t2=(1, 2), how="other")
    assert prepare(newer) == smn_wrf.store_path(newer)
    quality = prepared.run_quality(smn_wrf.store_path(newer))
    assert quality["status"] == "passed" and quality["cities"] == ["buenos_aires"]


@pytest.mark.parametrize(
    "broken, problem",
    [
        ({"skip": (1,)}, "1 of 4 hourly files missing"),
        ({"empty_t2": (2,)}, "buenos_aires: T2 missing in 1 hour(s), leads 2"),
        (
            {"empty_t2": (2, 3), "how": "city"},
            "buenos_aires: T2 missing in 2 hour(s), leads 2-3",
        ),  # rest full
    ],
)
def test_quality_gate_keeps_the_previous_run(storage, bucket, broken, problem):
    """An incomplete run is not published: the previous run stays in use and the rejection is recorded."""
    add_run, _ = bucket
    prepare()
    newer = RUN + pd.Timedelta(hours=12)
    add_run(newer, **broken)
    with pytest.raises(prepared.QualityFailed, match="not published"):
        prepare(newer)
    assert [p.stem for p in prepared.runs("smn_wrf")] == [f"{RUN:%Y%m%d%H}"]  # previous run kept
    assert not list(prepared.store_dir("smn_wrf").glob("*.partial"))
    assert not any((storage / "raw" / "smn_wrf").rglob("*.n*"))  # no raw or crop files left
    report = prepared.quality_report("smn_wrf")
    assert report["run_quality"] == "passed" and report["rejected_run"]["issue_time"] == newer
    assert any(problem in p for p in report["rejected_run"]["problems"])
    assert smn_wrf.read_point("point", BA, now=newer).hourly["issue_time_utc"].max() == RUN
    add_run(newer)  # the files are complete on the next try
    prepare(newer)
    assert prepared.quality_report("smn_wrf") == {"run_quality": "passed"}


def test_not_prepared_stale_and_outside_the_domain(storage, bucket):
    with pytest.raises(smn_wrf.NotPrepared):
        smn_wrf.read_point("point", BA, now=RUN)
    prepare()
    with pytest.raises(smn_wrf.Stale):
        smn_wrf.read_point("point", BA, now=RUN + pd.Timedelta(hours=25))
    with pytest.raises(smn_wrf.OutsideDomain):
        smn_wrf.read_point("point", ad_hoc_location(52.37, 4.90, "UTC"), now=RUN)  # Amsterdam


def test_keeps_the_newest_run_plus_one_spare(storage, bucket):
    add_run, _ = bucket
    runs = [RUN + pd.Timedelta(hours=12 * k) for k in range(3)]
    for run in runs:
        add_run(run)
        prepare(run)
        age_prepared_runs("smn_wrf")  # published 12 h apart, as in operation
    assert [p.stem for p in prepared.runs("smn_wrf")] == [f"{r:%Y%m%d%H}" for r in runs[1:]]


def test_wind_direction_and_surface_pressure_are_read(storage, bucket):
    prepare()
    df = smn_wrf.read_point("point", BA, now=RUN).hourly
    by_var = df.groupby("variable")["value"]
    assert by_var.get_group("wind10m_dir_deg").eq(270).all()
    assert by_var.get_group("psfc_hpa").eq(1010).all()


def strip_added_variables(path):
    """Make a store look like one written before dirViento10 and PSFC were kept."""
    with h5py.File(path, "r+") as f:
        for var in smn_wrf.ADDED_LATER:
            del f[var]


def test_a_store_from_before_the_new_variables_is_still_served_and_passes_the_recheck(storage, bucket):
    path = prepare()
    strip_added_variables(path)
    short_run = f"{LEADS + 1} of {smn_wrf.MAX_LEAD + 1} hours"  # the test run has 4 hours; nothing else
    assert smn_wrf.check_store(path) == [short_run]
    df = smn_wrf.read_point("point", BA, now=RUN).hourly
    assert not {"wind10m_dir_deg", "psfc_hpa"} & set(df["variable"])  # no rows, never zeros
    assert df.loc[df["variable"] == "t2m_c", "value"].notna().all()


def test_replace_prepares_a_published_run_again(storage, bucket):
    path = prepare()
    strip_added_variables(path)
    assert smn_wrf.prepare(RUN, max_lead=LEADS) == path  # published: left as it is
    with h5py.File(path) as f:
        assert "PSFC" not in f
    assert smn_wrf.prepare(RUN, max_lead=LEADS, replace=True) == path
    with h5py.File(path) as f:
        assert set(smn_wrf.VARIABLES) <= set(f)
    assert not list(path.parent.glob("*.partial"))
