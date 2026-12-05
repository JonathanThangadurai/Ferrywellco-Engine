"""SMN WRF connector on SYNTHETIC files served by a fake HTTP server (range requests, no network)."""

import httpx
import numpy as np
import pandas as pd
import pytest
import xarray as xr

from gotime_data.config import only_location
from gotime_data.point import ad_hoc_location
from gotime_data.schema import validate
from gotime_data.sources import smn_wrf

RUN = pd.Timestamp("2026-12-05T06:00", tz="UTC")
LEADS = 3
POINT = (-34.60, -58.39)  # Buenos Aires (grid point -34.60, -58.40)


def fake_file(lead: int) -> bytes:
    """A small file shaped like an SMN hourly file: time x y x x, 2-D lat/lon, our variables."""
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
        },
        coords={
            "time": ("time", [float(lead)]),
            "lat": (("y", "x"), lat.astype("float32")),
            "lon": (("y", "x"), lon.astype("float32")),
        },
    )
    ds["T2"][0, 10, 10] = 30 + lead  # the point nearest to Buenos Aires gets its own value
    return bytes(ds.to_netcdf(engine="h5netcdf"))


@pytest.fixture
def bucket(monkeypatch):
    """Serve the fake files with HEAD and Range support; count requests."""
    files = {smn_wrf.file_path(RUN, lead): fake_file(lead) for lead in range(LEADS + 1)}
    files[smn_wrf.file_path(RUN, smn_wrf.MAX_LEAD)] = fake_file(LEADS)  # the run counts as complete
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        seen.append((request.method, path, request.headers.get("range")))
        if path not in files:
            return httpx.Response(404)
        data = files[path]
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(data))})
        start, end = map(int, request.headers["range"].removeprefix("bytes=").split("-"))
        return httpx.Response(206, content=data[start : end + 1])

    real = httpx.Client
    monkeypatch.setattr(smn_wrf.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler)))
    return seen


def run_fetch(lat, lon):
    with only_location("point", ad_hoc_location(lat, lon, "America/Argentina/Buenos_Aires")):
        raw = smn_wrf.fetch(now=RUN + pd.Timedelta(hours=7), max_lead=LEADS)
        return smn_wrf.to_points(raw), raw


def test_reads_only_by_range_and_finds_the_run(storage, bucket):
    batch, raw = run_fetch(*POINT)
    gets = [s for s in bucket if s[0] == "GET"]
    assert gets and all(r and r.startswith("bytes=") for _, _, r in gets)
    assert f"{RUN:%Y%m%d%H}" == raw.name


def test_rows_at_the_nearest_point(storage, bucket):
    batch, _ = run_fetch(*POINT)
    df = batch.hourly
    with only_location("point", ad_hoc_location(*POINT, "America/Argentina/Buenos_Aires")):
        assert validate(df) == []
    t = df[df["variable"] == "t2m_c"].set_index("valid_time_utc")["value"]
    assert t[RUN] == 30 and t[RUN + pd.Timedelta(hours=3)] == 33
    site = batch.sites.iloc[0]
    assert site["lat"] == pytest.approx(-34.6, abs=0.001) and site["lon"] == pytest.approx(-58.4, abs=0.001)


def test_hour_sums_start_at_the_hour_before_the_file(storage, bucket):
    df, _ = run_fetch(*POINT)
    df = df.hourly
    pp = df[df["variable"] == "precip_mm"].set_index("valid_time_utc")["value"]
    assert pp.index.min() == RUN and len(pp) == LEADS  # file 1 holds RUN..RUN+1 h, stored at RUN
    sw = df[df["variable"] == "ssrd_wm2"].set_index("valid_time_utc")["value"]
    assert sw.tolist() == pytest.approx([100.0] * LEADS)


def test_outside_the_domain_is_refused(storage, bucket):
    with pytest.raises(smn_wrf.OutsideDomain):
        run_fetch(52.37, 4.90)  # Amsterdam
