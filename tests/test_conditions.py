"""GET /v1/conditions on SYNTHETIC prepared stores (no network). Every response is contract-checked."""

import io
import json
import logging
import shutil
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from gotime_api.app import create_app
from gotime_api.auth import create_key
from gotime_api.logs import JsonFormatter
from gotime_api.settings import load_settings
from gotime_data import climate, prepared
from gotime_data.sources import cams_global, ecmwf, openaq, smn_wrf
from tests.api_support import (
    CAMS_SEA_CELL,
    CITIES_AR,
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
        # no snapshot in these tests; keys re-read on every request unless a test sets keys_reload_s
        settings_changes = {"serving_mode": "conditions", "keys_reload_s": 0} | settings_changes
        self.settings = replace(load_settings(), **settings_changes)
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
    assert sources["smn_wrf"]["run_quality"] == sources["cams_global"]["run_quality"] == "passed"
    assert "rejected_run" not in sources["smn_wrf"]
    assert len(data["attribution"]) == 3 and any("CC BY 2.5 AR" in a for a in data["attribution"])
    assert "openaq" not in r.text.lower()
    assert r.headers["cache-control"].startswith("private")
    assert "etag" not in r.headers


def test_no_etag_and_no_304(api):
    """The answer depends on the clock and the stores, not on a snapshot: never an ETag, never 304."""
    first = api.get(hours=1, **BA)
    r = api.get(hours=1, headers={"Authorization": f"Bearer {api.key}", "If-None-Match": '"anything"'}, **BA)
    assert first.status_code == r.status_code == 200 and "etag" not in r.headers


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


def test_uncached_climate_cell_is_not_prepared_without_a_request(api):
    """A point outside the prepared climate cells: 200 at once, climate unavailable, no CDS request
    (the `stores` fixture makes climate.fetch raise)."""
    body = api.get(lat=-34.74, lon=-58.26, hours=1).json()  # another ERA5 cell than Buenos Aires
    assert body["local_climate"] == {"status": "unavailable", "reason": "not_prepared"}
    assert {"source": "era5", "status": "unavailable", "reason": "not_prepared"} in body["data"]["sources"]
    assert body["hourly"][0]["t2m_c"] == 26.0  # the forecast is still there
    assert body["data"]["status"] == "unavailable"  # worst source
    assert climate.cache_dir().exists() and len(list(climate.cache_dir().iterdir())) == 1  # nothing added


def test_broken_climate_cache_is_an_error(stores, tmp_path, monkeypatch):
    path = climate.cache_file(climate.cache_dir(), *climate.cell_of(*BA_POINT))
    path.write_text("{not json")
    body = Api(tmp_path, monkeypatch).get(**BA, hours=1).json()
    assert body["local_climate"] == {"status": "unavailable", "reason": "error"}
    assert {"source": "era5", "status": "unavailable", "reason": "error"} in body["data"]["sources"]


def test_rejected_newer_run_is_shown(stores, tmp_path, monkeypatch):
    """A newer SMN run failed the quality gate: the previous run is served and the rejection is listed."""
    newer = SMN_RUN + timedelta(hours=12)
    prepared.record_attempt("smn_wrf", newer, ["3 of 73 hourly files missing"])
    api = Api(tmp_path, monkeypatch, now=datetime(2026, 12, 6, 5, tzinfo=UTC))
    sources = {s["source"]: s for s in api.get(hours=1, **BA).json()["data"]["sources"]}
    assert sources["smn_wrf"]["issue_time"] == "2026-12-05T12:00:00Z"
    assert sources["smn_wrf"]["rejected_run"] == {
        "issue_time": "2026-12-06T00:00:00Z",
        "problems": ["3 of 73 hourly files missing"],
    }
    prepared.record_attempt("smn_wrf", SMN_RUN - timedelta(hours=12), ["old"])  # older than served: not shown
    sources = {s["source"]: s for s in api.get(hours=1, **BA).json()["data"]["sources"]}
    assert "rejected_run" not in sources["smn_wrf"]


def test_ready_in_conditions_mode_checks_every_showcase_city(stores, tmp_path, monkeypatch):
    api = Api(tmp_path, monkeypatch, serving_mode="conditions")
    r = api.client.get("/v1/ready")  # the `stores` fixture caches the climate of Buenos Aires only
    assert r.status_code == 503 and r.json()["code"] == "data-unavailable"
    detail = r.json()["detail"]
    assert "climate not prepared for cordoba, rosario," in detail and "buenos_aires" not in detail
    synthetic_climate_cache()  # every showcase city
    r = api.client.get("/v1/ready")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["serving_mode"] == "conditions" and "snapshot_id" not in body  # no snapshot needed
    assert body["prepared"]["smn_wrf"] == {
        "issue_time": "2026-12-05T12:00:00Z",
        "age_s": 23400,
        "run_quality": "passed",
    }
    assert body["prepared"]["showcase_cities"] == 11
    api.now = datetime(2026, 12, 6, 13, tzinfo=UTC)  # SMN 25 h old, CAMS 37 h: stale
    r = api.client.get("/v1/ready")
    assert r.status_code == 503 and r.headers["retry-after"]
    assert "smn_wrf stale; cams_global stale" in r.json()["detail"]


def test_ready_names_cities_a_run_was_not_checked_for(stores, tmp_path, monkeypatch):
    """A run gated before a city was added to the list (or before the gate) does not count for it."""
    import h5py

    synthetic_climate_cache()
    with h5py.File(prepared.runs("smn_wrf")[-1], "r+") as f:
        record = json.loads(f.attrs["quality"])
        f.attrs["quality"] = json.dumps(record | {"cities": ["buenos_aires", "cordoba"]})
    (prepared.runs("cams_global")[-1] / "quality.json").unlink()
    r = Api(tmp_path, monkeypatch, serving_mode="conditions").client.get("/v1/ready")
    detail = r.json()["detail"]
    assert r.status_code == 503
    assert "smn_wrf run not checked for rosario, mendoza," in detail and "ushuaia" in detail
    assert "cams_global run quality not_checked" in detail


def test_ready_in_conditions_mode_without_stores(storage, tmp_path, monkeypatch):
    r = Api(tmp_path, monkeypatch, serving_mode="conditions").client.get("/v1/ready")
    assert r.status_code == 503
    assert r.json()["detail"].startswith("Not ready for every showcase city: smn_wrf not prepared;")


def test_serving_mode_decides_the_routes(stores, tmp_path, monkeypatch):
    conditions = Api(tmp_path / "c", monkeypatch, serving_mode="conditions")
    auth = {"Authorization": f"Bearer {conditions.key}"}
    assert conditions.get(hours=1, **BA).status_code == 200
    assert conditions.client.get("/v1/coverage", headers=auth).status_code == 404
    assert conditions.client.post("/v1/guidance", headers=auth, json={}).status_code == 404
    guidance = Api(tmp_path / "g", monkeypatch, serving_mode="guidance")
    r = guidance.get(hours=1, **BA)
    assert r.status_code == 404 and r.json()["code"] == "not-found"


def test_serving_mode_from_the_environment(monkeypatch):
    monkeypatch.setenv("GOTIME_SERVING_MODE", "conditions")
    assert load_settings().serving_mode == "conditions"
    monkeypatch.setenv("GOTIME_SERVING_MODE", "everything")
    with pytest.raises(ValueError, match="serving_mode"):
        load_settings()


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


def test_no_query_string_in_logs(api, caplog):
    """The request line has the path only; nothing logged carries the query string."""
    caplog.set_level(logging.DEBUG)
    api.get(hours=2, **BA)
    api.get(lat="abc", lon=-58.3816)
    lines = [r for r in caplog.records if r.name != "httpx"]  # the test client logs its own request URL
    request_lines = [r for r in lines if r.getMessage() == "request"]
    assert [r.fields["route"] for r in request_lines] == ["/v1/conditions"] * 2
    for r in lines:
        text = r.getMessage() + json.dumps(getattr(r, "fields", {}), default=str)
        assert "lat=" not in text and "?" not in text and "58.38" not in text


def test_sandbox_key_in_conditions_mode_reaches_only_conditions(stores, tmp_path, monkeypatch):
    api = Api(tmp_path, monkeypatch, serving_mode="conditions")
    auth = {"Authorization": f"Bearer {api.key}"}
    assert api.get(hours=1, **BA).status_code == 200
    for method, path in [
        ("get", "/v1/coverage"),
        ("post", "/v1/guidance"),
        ("get", "/v1/guidance"),
        ("get", "/v1/conditions/extra"),
        ("get", "/v1/snapshot"),
        ("get", "/docs"),
        ("get", "/openapi.yaml"),
        ("get", "/openapi.json"),
    ]:
        r = getattr(api.client, method)(path, headers=auth)
        assert r.status_code in (404, 405), (path, r.status_code)
        assert "hourly" not in r.text
    assert api.client.get("/v1/health").status_code == 200  # no key needed, no data in it


def test_revoking_a_key_takes_effect_without_a_restart(stores, tmp_path, monkeypatch):
    from gotime_api import auth as auth_module
    from gotime_api.auth import revoke_key

    api = Api(tmp_path, monkeypatch, keys_reload_s=5)  # the default reload interval
    clock = {"t": auth_module.time.monotonic()}
    monkeypatch.setattr(auth_module.time, "monotonic", lambda: clock["t"])
    assert api.get(hours=1, **BA).status_code == 200
    assert revoke_key(api.settings.keys_file, api.key_id)  # right after the last write: same clock tick
    clock["t"] += 6  # the API checks the keys file every 5 s
    r = api.get(hours=1, **BA)
    assert r.status_code == 401 and r.json()["code"] == "unauthorized"
    assert api.get(hours=1, **BA).status_code == 401


def test_responses_were_contract_checked():
    assert CONTRACT.checked > 15


def test_spec_lists_the_hourly_fields():
    props = CONTRACT.spec["components"]["schemas"]["ConditionsResponse"]["properties"]
    hourly = set(props["hourly"]["items"]["required"]) - {"time"}
    from gotime_data.point import AIR, HEAT, WEATHER

    assert hourly == set(WEATHER + HEAT + AIR)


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


# ---------------------------------------------------------------- time semantics


def test_each_source_says_which_hours_its_run_has(api):
    sources = {s["source"]: s for s in api.get(**BA).json()["data"]["sources"]}
    assert sources["smn_wrf"]["available_from_utc"] == "2026-12-05T12:00:00Z"
    assert sources["smn_wrf"]["available_until_utc"] == "2026-12-08T12:00:00Z"  # run + 72 h
    assert sources["cams_global"]["available_from_utc"] == "2026-12-05T00:00:00Z"
    assert sources["cams_global"]["available_until_utc"] == "2026-12-10T00:00:00Z"  # run + 120 h
    assert "available_until_utc" not in sources["era5"]


def test_hours_past_the_newest_run_are_absent(stores, tmp_path, monkeypatch):
    """Only SMN prepared: the list stops at the SMN run's last hour (never filled up to `hours`)."""
    for path in prepared.runs("cams_global"):
        shutil.rmtree(path)
    body = Api(tmp_path, monkeypatch).get(**BA).json()
    hourly = body["hourly"]
    assert hourly[0]["time"] == "2026-12-05T15:00:00-03:00"  # the current hour (18:30 UTC)
    assert len(hourly) == 67 and hourly[-1]["time"] == "2026-12-08T09:00:00-03:00"  # 12z, SMN run + 72 h
    assert hourly[-1]["t2m_c"] is not None and hourly[-1]["pm25_ugm3"] is None
    assert all(d["n_hours"] == 0 and d["complete"] is False for d in body["daily_air"])
    assert all(d["pm25_ugm3_max_mean24h"] is None for d in body["daily_air"])


def test_no_forecast_source_means_no_hours(storage, tmp_path, monkeypatch):
    synthetic_climate_cache([BA_POINT])
    body = Api(tmp_path, monkeypatch).get(**BA).json()
    assert body["hourly"] == [] and body["daily_air"] == []


def test_daily_values_say_how_many_hours_they_rest_on(storage, tmp_path, monkeypatch):
    """CAMS 12z run = 09:00 local: the first local date has 15 hours of it, the next ones all 24."""
    run = pd.Timestamp("2026-12-04T12:00", tz="UTC")
    synthetic_smn_store(run)
    synthetic_cams_store(run)
    synthetic_climate_cache([BA_POINT])
    api = Api(tmp_path, monkeypatch, now=datetime(2026, 12, 5, 0, 30, tzinfo=UTC))  # 21:30 local, 4 Dec
    daily = {d["date"]: d for d in api.get(**BA).json()["daily_air"]}
    assert (daily["2026-12-04"]["n_hours"], daily["2026-12-04"]["complete"]) == (15, False)
    assert (daily["2026-12-05"]["n_hours"], daily["2026-12-05"]["complete"]) == (24, True)


# ---------------------------------------------------------------- coverage per data product

SANTIAGO_DEL_ESTERO = (-27.79, -64.26)  # inland, not a showcase city
COAST = {"lat": -34.78, "lon": -58.42}  # nearest CAMS cell is sea (CAMS_SEA_CELL): a land cell is used


def test_coverage_is_stated_per_data_product(api):
    assert api.get(hours=1, **BA).json()["coverage"] == {
        "weather": {"source": "smn_wrf", "area": "argentina_domain"},
        "air_quality": {"source": "cams_global", "area": "argentina_domain"},
        "climate": {"source": "era5", "area": "showcase_cities"},
    }


def test_inland_point_that_is_not_a_showcase_city(stores, tmp_path, monkeypatch):
    synthetic_smn_store(SMN_RUN, centres=(*CITIES_AR.values(), SANTIAGO_DEL_ESTERO))
    lat, lon = SANTIAGO_DEL_ESTERO
    body = Api(tmp_path, monkeypatch).get(hours=3, lat=lat, lon=lon).json()
    sources = {s["source"]: s for s in body["data"]["sources"]}
    assert sources["smn_wrf"]["status"] == sources["cams_global"]["status"] == "ok"  # weather and air
    assert body["hourly"][0]["t2m_c"] == 26.0 and body["hourly"][0]["pm25_ugm3"] == 12.0
    assert body["local_climate"] == {
        "status": "unavailable",
        "reason": "not_prepared",
    }  # climate: cities only
    assert sources["era5"] == {"source": "era5", "status": "unavailable", "reason": "not_prepared"}


def test_coastal_point_gets_a_land_cell(api):
    body = api.get(hours=1, **COAST).json()
    cams = next(p for p in body["location"]["grid_points"] if p["source"] == "cams_global")
    assert (cams["lat"], cams["lon"]) != CAMS_SEA_CELL and cams["distance_km"] < 60
    assert body["hourly"][0]["pm25_ugm3"] == 12.0 and body["hourly"][0]["t2m_c"] == 26.0


@pytest.mark.parametrize(
    ("lat", "smn"),
    [(-34.82, "ok"), (-34.86, "unavailable")],  # 2 km and 7 km past the edge row of the BA patch (-34.8)
)
def test_point_on_the_smn_grid_edge(api, lat, smn):
    body = api.get(hours=1, lat=lat, lon=-58.42).json()
    sources = {s["source"]: s for s in body["data"]["sources"]}
    assert sources["smn_wrf"]["status"] == smn and sources["cams_global"]["status"] == "ok"
    if smn == "unavailable":
        assert sources["smn_wrf"]["reason"] == "not_covered"
        assert body["hourly"][0]["t2m_c"] is None and body["hourly"][0]["pm25_ugm3"] == 12.0


@pytest.mark.parametrize("point", [(52.37, 4.9), (-55.2, -68.3), (-21.6, -60.0), (-40.0, -52.0)])
def test_point_outside_the_domain_is_422(api, point):
    r = api.get(hours=1, lat=point[0], lon=point[1])
    assert r.status_code == 422 and r.json()["code"] == "not-covered"


# ---------------------------------------------------------------- one generation per source


def test_one_request_reads_one_run_per_source(stores, tmp_path, monkeypatch):
    """Two newer runs are published (and retention runs) while a request is between choosing its runs
    and reading them: the request still reads, and reports, only the runs it chose."""
    import h5py

    with h5py.File(prepared.runs("smn_wrf")[-1], "r+") as f:
        del f.attrs["quality"]  # the chosen run: not_checked; the newer ones: passed
    real_newest = prepared.newest

    def newest_then_publish(source, max_age, now=None):
        chosen = real_newest(source, max_age, now)
        if source == "smn_wrf":
            for hours in (6, 12):
                synthetic_smn_store(SMN_RUN + pd.Timedelta(hours=hours))
            assert prepared.remove_old("smn_wrf") == []  # replaced seconds ago: kept
        return chosen

    monkeypatch.setattr(prepared, "newest", newest_then_publish)
    body = Api(tmp_path, monkeypatch).get(hours=1, **BA).json()
    smn = next(s for s in body["data"]["sources"] if s["source"] == "smn_wrf")
    assert smn["issue_time"] == "2026-12-05T12:00:00Z" and smn["status"] == "ok"
    assert smn["run_quality"] == "not_checked"  # the quality of the run that was read, not the newest
    assert body["hourly"][0]["t2m_c"] == 26.0
    assert len(prepared.runs("smn_wrf")) == 3


def test_retention_deletes_only_after_the_grace_time(stores):
    for hours in (6, 12):
        synthetic_smn_store(SMN_RUN + pd.Timedelta(hours=hours))
    oldest = prepared.runs("smn_wrf")[0]
    assert prepared.remove_old("smn_wrf") == []
    later = time.time() + prepared.RETENTION_GRACE_S + 1
    assert prepared.remove_old("smn_wrf", now_s=later) == [oldest.name]
    assert [p.name for p in prepared.runs("smn_wrf")] == ["2026120518.nc", "2026120600.nc"]


def test_a_published_run_is_never_written_again(storage, monkeypatch):
    synthetic_cams_store(CAMS_RUN)

    def no_download(*a, **k):
        raise AssertionError("a published run must not be downloaded or replaced")

    monkeypatch.setattr(cams_global, "fetch_lsm", no_download)
    monkeypatch.setattr(cams_global, "ads_retrieve", no_download)
    folder = prepared.runs("cams_global")[-1]
    assert cams_global.prepare(CAMS_RUN) == folder


def test_key_store_sees_a_revocation_with_the_same_mtime(tmp_path):
    """Linux file times move in clock ticks: a revoke right after a create can keep the mtime."""
    import os

    from gotime_api.auth import KeyStore, revoke_key

    path = tmp_path / "api_keys.json"
    key_id, key = create_key(path, "p", "sandbox")
    before = path.stat().st_mtime_ns
    store = KeyStore(path, reload_s=0)
    assert store.verify(f"Bearer {key}").key_id == key_id
    revoke_key(path, key_id)
    os.utime(path, ns=(before, before))  # same mtime as before the revoke
    with pytest.raises(Exception, match="401|unauthorized"):
        store.verify(f"Bearer {key}")


def test_concurrent_requests_read_the_stores_one_at_a_time(stores, monkeypatch):
    """Store reads never overlap within a process (the NetCDF/HDF5 libraries are not thread-safe)."""
    from concurrent.futures import ThreadPoolExecutor

    from gotime_data import point

    active, overlaps = [0], []
    real = cams_global.read_point

    def counting(*a, **k):
        active[0] += 1
        overlaps.append(active[0])
        try:
            time.sleep(0.01)
            return real(*a, **k)
        finally:
            active[0] -= 1

    monkeypatch.setattr(cams_global, "read_point", counting)
    with ThreadPoolExecutor(10) as pool:
        results = list(pool.map(lambda _: point.lookup_prepared(*BA_POINT, 3, NOW), range(20)))
    assert max(overlaps) == 1 and len(results) == 20
    assert all(r.sources["cams_global"] == "ok" for r in results)


def test_wind_direction_and_wbgt_per_hour(api):
    body = api.get(**BA).json()
    hourly = body["hourly"]
    first = hourly[0]
    assert first["wind10m_dir_deg"] == 90.0  # from the store, wind from the east
    assert first["wbgt_c"] is not None and 15 < first["wbgt_c"] < first["t2m_c"] + 5
    from gotime_data import wbgt

    expected, _ = wbgt.hourly_wbgt(
        pd.DataFrame(
            {
                "t2m_c": [26.0],
                "rh2m_pct": [60.0],
                "wind10m_ms": [4.0],
                "ssrd_wm2": [100.0],
                "psfc_hpa": [1005.0],
            },
            index=pd.DatetimeIndex([pd.Timestamp(first["time"]).tz_convert("UTC")]),
        ),
        -34.6,
        -58.38,
    )
    assert first["wbgt_c"] == expected.iloc[0]
    # The last SMN hour has no radiation for the hour after it; after SMN ends there is no weather: null.
    smn_last = next(k for k, h in enumerate(hourly) if h["t2m_c"] is None) - 1
    assert hourly[smn_last]["t2m_c"] is not None and hourly[smn_last]["wbgt_c"] is None
    assert all(h["wbgt_c"] is None and h["wind10m_dir_deg"] is None for h in hourly[smn_last + 1 :])
    assert body["methods"]["wbgt_c"].startswith("Liljegren et al. (2008)")
    assert "1013.25" not in body["methods"]["wbgt_c"]


def test_store_without_pressure_uses_the_standard_pressure_and_says_so(stores, tmp_path, monkeypatch):
    import h5py

    for path in prepared.runs("smn_wrf"):
        with h5py.File(path, "r+") as f:
            for var in smn_wrf.ADDED_LATER:
                del f[var]
    body = Api(tmp_path, monkeypatch).get(**BA).json()
    assert body["hourly"][0]["wbgt_c"] is not None and body["hourly"][0]["wind10m_dir_deg"] is None
    assert body["methods"]["wbgt_c"].endswith("pressure 1013.25 hPa (surface pressure missing)")
