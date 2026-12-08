"""scripts/demo_snapshot.py on synthetic stores (no network): the route over 48 start times and the
showcase cities, as plain JSON with run times and attribution."""

import importlib.util
import json
from pathlib import Path

from gotime_api.settings import load_settings
from tests.test_conditions import NOW, stores  # noqa: F401

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "demo_snapshot.py"


def load_script():
    spec = importlib.util.spec_from_file_location("demo_snapshot", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_sample_route_is_a_50_to_60_km_loop():
    from gotime_data import route

    snap = load_script()
    points = route.read_route(snap.ROUTE)
    assert points[0] == points[-1]
    assert 50 <= route.resample(points)[-1].km <= 60


def test_route_and_cities_snapshot(stores, tmp_path):  # noqa: F811
    snap = load_script()
    settings = load_settings()
    data = snap.route_snapshot(NOW, settings)
    assert data["runs"] == {"smn_wrf": "2026-12-05T12:00:00Z", "cams_global": "2026-12-05T00:00:00Z"}
    assert len(data["attribution"]) == 3
    assert len(data["starts"]) == 48
    first = data["starts"][0]
    assert first["start"] == "2026-12-05T16:00:00-03:00"  # the next whole hour after 15:30 local
    n = len(data["route"]["samples"])
    assert all(len(v) == n for v in first["per_sample"].values())
    assert first["summary"]["samples"] == n and first["summary"]["wbgt_c_mean"] is not None
    # Store wind: 4 m/s from the east; headwind = 4 * cos(90 - bearing)
    assert max(abs(h) for h in first["per_sample"]["headwind_ms"]) <= 4.0
    late = data["starts"][-1]  # 63 h after the run start + 2 h ride: still inside the 72 h SMN run
    assert late["summary"]["samples_without_weather"] == 0

    cities = snap.cities_snapshot(NOW, settings)
    assert len(cities["cities"]) == 11
    ba = cities["cities"]["buenos_aires"]
    assert "request_id" not in ba and ba["hourly"][0]["wbgt_c"] is not None

    for name, payload in (("route.json", data), ("cities.json", cities)):
        size = snap.write(tmp_path / name, payload)
        assert size < 1_000_000
        json.loads((tmp_path / name).read_text())  # plain JSON (no NaN)
