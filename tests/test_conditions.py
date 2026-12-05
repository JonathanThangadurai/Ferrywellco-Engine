"""GET /v1/conditions on SYNTHETIC prepared stores (no network). Every response is contract-checked."""

import io
import json
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from gotime_api.app import create_app
from gotime_api.auth import create_key
from gotime_api.logs import JsonFormatter
from gotime_api.settings import load_settings
from gotime_data import climate, prepared
from gotime_data.sources import cams_global, ecmwf, openaq, smn_wrf
from tests.api_support import (
    Contract,
    ContractClient,
    synthetic_cams_store,
    synthetic_climate_cache,
    synthetic_smn_store,
)

CONTRACT = Contract()
SMN_RUN = pd.Timestamp("2026-12-05T12:00", tz="UTC")
CAMS_RUN = pd.Timestamp("2026-12-05T00:00", tz="UTC")
NOW = datetime(2026, 12, 5, 18, 30, tzinfo=UTC)
BA = {"lat": -34.6037, "lon": -58.3816}
BA_POINT = (BA["lat"], BA["lon"])


@pytest.fixture
def stores(storage, monkeypatch):
    """Synthetic prepared SMN and CAMS stores and a cached climate for Buenos Aires (tests/api_support.py)."""
    synthetic_smn_store(SMN_RUN)
    synthetic_cams_store(CAMS_RUN)
    synthetic_climate_cache([BA_POINT])

    def no_live(*a, **k):
        raise AssertionError("the conditions endpoint must not start a live download")

    live = [(smn_wrf, "prepare"), (cams_global, "fetch"), (cams_global, "prepare"), (ecmwf, "fetch")]
    for module, name in [*live, (openaq, "fetch"), (climate, "fetch")]:
        monkeypatch.setattr(module, name, no_live)
    return storage


class Api:
    def __init__(self, tmp_path, monkeypatch, now=NOW, **settings_changes):
        monkeypatch.setenv("GOTIME_API_KEYS_FILE", str(tmp_path / "keys" / "api_keys.json"))
        self.settings = replace(load_settings(), keys_reload_s=0, **settings_changes)
        self.key_id, self.key = create_key(self.settings.keys_file, "test-partner", "sandbox")
        self.now = now
        app = create_app(self.settings, clock=lambda: self.now, reload_in_background=False)
        self.client = ContractClient(app, CONTRACT)

    def get(self, headers=None, **params):
        headers = {"Authorization": f"Bearer {self.key}"} if headers is None else headers
        return self.client.get("/v1/conditions", params=params, headers=headers)


@pytest.fixture
def api(stores, tmp_path, monkeypatch):
    return Api(tmp_path, monkeypatch)


def test_buenos_aires(api):
    r = api.get(**BA)
    assert r.status_code == 200, r.text
    body = r.json()
    loc = body["location"]
    assert (loc["lat"], loc["lon"], loc["timezone"]) == (-34.6, -58.38, "America/Argentina/Buenos_Aires")
    points = {p["source"]: p for p in loc["grid_points"]}
    assert set(points) == {"smn_wrf", "cams_global"}
    assert (points["cams_global"]["lat"], points["cams_global"]["lon"]) == (-34.4, -58.4)  # land cell
    assert points["smn_wrf"]["distance_km"] < 3
    hourly = body["hourly"]
    assert len(hourly) == 72 and hourly[0]["time"] == "2026-12-05T15:00:00-03:00"  # current hour, local
    assert hourly[0]["t2m_c"] == 26.0 and hourly[0]["pm25_ugm3"] == 12.0 and hourly[0]["ssrd_wm2"] == 100.0
    assert hourly[-1]["t2m_c"] is None  # SMN ends at run + 72 h; null, never 0
    assert hourly[-1]["pm25_ugm3"] == 12.0  # CAMS goes on to 120 h
    assert [d["date"] for d in body["daily_air"]] == ["2026-12-05", "2026-12-06", "2026-12-07", "2026-12-08"]
    assert body["daily_air"][1]["pm25_ugm3_max_mean24h"] == 12.0
    assert body["local_climate"]["status"] == "ok" and body["local_climate"]["t2m_c_daily_mean_p90"] == 26.5
    assert body["pollen"] == {"status": "not_assessed"}
    data = body["data"]
    sources = {s["source"]: s for s in data["sources"]}
    assert data["status"] == "ok" and sources["smn_wrf"]["forecast_age_h"] == 6.5
    assert sources["cams_global"]["issue_time"] == "2026-12-05T00:00:00Z"
    assert len(data["attribution"]) == 3 and any("CC BY 2.5 AR" in a for a in data["attribution"])
    assert "openaq" not in r.text.lower()
    assert r.headers["cache-control"].startswith("private")


def test_hours_parameter(api):
    assert len(api.get(hours=6, **BA).json()["hourly"]) == 6


@pytest.mark.parametrize(
    "params, field",
    [
        ({"lat": "abc", "lon": -58.38}, "lat"),
        ({"lat": 95, "lon": -58.38}, "lat"),
        ({"lon": -58.38}, "lat"),
        ({"lat": "nan", "lon": -58.38}, "lat"),
        ({**BA, "hours": 0}, "hours"),
        ({**BA, "hours": 73}, "hours"),
        ({**BA, "hours": "2.5"}, "hours"),
        ({**BA, "activity": "run"}, "activity"),
    ],
)
def test_bad_parameters_are_400(api, params, field):
    r = api.get(**params)
    assert r.status_code == 400 and r.json()["code"] == "invalid-request"
    assert [e["field"] for e in r.json()["errors"]] == [field]
    assert str(params.get(field)) not in json.dumps(r.json()["errors"])  # never echoes the value


def test_outside_argentina_is_422_not_covered(api):
    r = api.get(lat=52.37, lon=4.90)
    assert r.status_code == 422 and r.json()["code"] == "not-covered"


def test_key_required(api):
    assert api.get(headers={}, **BA).status_code == 401
    assert api.get(headers={"Authorization": "Bearer gt_00000000_nope"}, **BA).status_code == 401


def test_rate_limited(stores, tmp_path, monkeypatch):
    api = Api(tmp_path, monkeypatch, rate_burst=1, rate_per_minute=1)
    assert api.get(hours=1, **BA).status_code == 200
    r = api.get(hours=1, **BA)
    assert r.status_code == 429 and r.headers["retry-after"]


def test_not_prepared_is_unavailable(storage, tmp_path, monkeypatch):
    synthetic_climate_cache([BA_POINT])
    body = Api(tmp_path, monkeypatch).get(**BA).json()
    sources = {s["source"]: s for s in body["data"]["sources"]}
    assert sources["smn_wrf"] == {"source": "smn_wrf", "status": "unavailable", "reason": "not_prepared"}
    assert sources["cams_global"]["reason"] == "not_prepared" and body["data"]["status"] == "unavailable"
    assert all(h["t2m_c"] is None and h["pm25_ugm3"] is None for h in body["hourly"])
    assert body["location"]["grid_points"] == [] and len(body["data"]["attribution"]) == 1  # ERA5 only


def test_degraded_then_stale(stores, tmp_path, monkeypatch):
    api = Api(tmp_path, monkeypatch, now=datetime(2026, 12, 6, 8, tzinfo=UTC))  # SMN 20 h old (> 18)
    sources = {s["source"]: s for s in api.get(**BA).json()["data"]["sources"]}
    assert sources["smn_wrf"]["status"] == "degraded" and sources["cams_global"]["status"] == "degraded"
    api.now = datetime(2026, 12, 6, 13, tzinfo=UTC)  # SMN 25 h (> 24), CAMS 37 h (> 36)
    body = api.get(**BA).json()
    sources = {s["source"]: s for s in body["data"]["sources"]}
    assert sources["smn_wrf"]["reason"] == "stale" and sources["cams_global"]["reason"] == "stale"
    assert body["data"]["status"] == "unavailable"


def test_new_climate_cell_is_fetched_once_then_cached(stores, tmp_path, monkeypatch):
    index = pd.date_range("2006-01-01", "2025-12-31 23:00", freq="h")
    ds = xr.Dataset(
        {"t2m": ("valid_time", np.full(len(index), 300.15, dtype="float32"))},
        coords={"valid_time": index, "latitude": -34.75, "longitude": -58.25},
    )
    calls = []
    monkeypatch.setattr(climate, "fetch", lambda *a, **k: calls.append(1) or tmp_path / "era5.nc")
    monkeypatch.setattr(climate, "open_download", lambda path: ds)
    api = Api(tmp_path, monkeypatch)
    for _ in range(2):
        body = api.get(lat=-34.74, lon=-58.26, hours=1).json()
        assert body["local_climate"]["t2m_c_daily_mean_p75"] == 27.0
    assert len(calls) == 1 and prepared.store_dir("smn_wrf").exists()


def test_climate_failure_is_unavailable(stores, tmp_path, monkeypatch):
    monkeypatch.setattr(climate, "fetch", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("cds down")))
    body = Api(tmp_path, monkeypatch).get(lat=-34.74, lon=-58.26, hours=1).json()
    assert body["local_climate"] == {"status": "unavailable"}
    assert {"source": "era5", "status": "unavailable", "reason": "error"} in body["data"]["sources"]


def test_no_coordinates_in_logs(api):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.addHandler(handler)
    old = root.level
    root.setLevel(logging.INFO)
    try:
        api.get(lat=-34.6037, lon=-58.3816)
        api.get(lat=-31.4201, lon=-64.1888)  # outside the synthetic SMN grid
        api.get(lat=52.3791, lon=4.9003)
        api.get(lat=95.4321, lon=4.9)
    finally:
        root.removeHandler(handler)
        root.setLevel(old)
    lines = [json.loads(x) for x in stream.getvalue().splitlines()]
    lines = [x for x in lines if x["logger"] != "httpx"]  # the test client's own log of its request URL
    assert sum(x["msg"] == "request" for x in lines) == 4
    forbidden = ["34.60", "58.38", "31.42", "64.18", "64.19", "52.37", "52.38", "4.90", "95.43"]
    for line in lines:
        assert not {"lat", "lon", "location"} & set(line)
        text = json.dumps({k: v for k, v in line.items() if k not in ("ts", "latency_ms")})
        assert not any(f in text for f in forbidden), line


def test_responses_were_contract_checked():
    assert CONTRACT.checked > 15


def test_spec_lists_the_hourly_fields():
    props = CONTRACT.spec["components"]["schemas"]["ConditionsResponse"]["properties"]
    hourly = set(props["hourly"]["items"]["required"]) - {"time"}
    from gotime_data.point import AIR, WEATHER

    assert hourly == set(WEATHER + AIR)


def test_store_not_ready_then_ready(stores, tmp_path, monkeypatch):
    """A store prepared while the API runs is used on the next request (no restart)."""
    for path in prepared.runs("smn_wrf"):
        path.unlink()
    api = Api(tmp_path, monkeypatch)
    assert {"source": "smn_wrf", "status": "unavailable", "reason": "not_prepared"} in api.get(**BA).json()[
        "data"
    ]["sources"]
    synthetic_smn_store(SMN_RUN)
    api.now = NOW + timedelta(minutes=1)
    assert api.get(**BA).json()["hourly"][0]["t2m_c"] == 26.0
