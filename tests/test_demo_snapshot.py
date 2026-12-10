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


def test_route_snapshot_at_three_speeds(stores):  # noqa: F811
    snap = load_script()
    data = snap.route_snapshot(NOW, load_settings())
    assert data["speeds_kmh"] == [22, 27, 32]
    by_speed = data["starts_by_speed"]
    assert list(by_speed) == ["22", "27", "32"]
    assert by_speed["27"] == data["starts"]  # the page that reads `starts` sees no change
    assert data["route"]["speed_kmh"] == 27.0
    starts = [e["start"] for e in data["starts"]]
    for speed in by_speed.values():
        assert [e["start"] for e in speed] == starts
        for entry in speed:
            assert set(entry["per_sample"]) == {"passing_time", *snap.PER_SAMPLE}
            nulls = sum(t is None for t in entry["per_sample"]["t2m_c"])
            assert entry["summary"]["samples_without_weather"] == nulls  # null, counted, never 0
    for slow, mid, fast in zip(by_speed["22"], by_speed["27"], by_speed["32"], strict=True):
        times = [e["per_sample"]["passing_time"] for e in (slow, mid, fast)]
        assert times[0][0] == times[1][0] == times[2][0]  # same start
        assert all(a > b > c for a, b, c in zip(*(t[1:] for t in times), strict=True))  # slower = later
        durations = [e["summary"]["duration_h"] for e in (slow, mid, fast)]
        assert durations[0] > durations[1] > durations[2]


def test_slow_rides_past_the_end_of_the_forecast_are_null_and_counted(stores, monkeypatch):  # noqa: F811
    """The synthetic SMN run (5 Dec 12z) has weather up to 8 Dec 12:00 UTC. A ride that starts at 11:00 UTC
    reaches 13:00 UTC at 44 km at 22 km/h (6 samples: 44, 46, 48, 50, 52, 53.5 km); at 27 and 32 km/h it
    has finished by then. Those samples are null (weather and WBGT), never 0, and counted."""
    import pandas as pd

    from gotime_data import prepared

    snap = load_script()
    monkeypatch.setattr(snap, "STARTS_H", 1)
    # The run is 70 h old on 8 Dec: serve it anyway (staleness is not what this test is about).
    monkeypatch.setattr(prepared, "newest", lambda name, max_age, now=None: _newest(name))
    now = pd.Timestamp("2026-12-08T10:30", tz="UTC").to_pydatetime()
    by_speed = snap.route_snapshot(now, load_settings())["starts_by_speed"]
    assert by_speed["22"][0]["start"] == "2026-12-08T08:00:00-03:00"
    missing = {k: v[0]["summary"]["samples_without_weather"] for k, v in by_speed.items()}
    assert missing == {"22": 6, "27": 0, "32": 0}
    slow = by_speed["22"][0]["per_sample"]
    assert slow["t2m_c"][-6:] == [None] * 6 and slow["wbgt_c"][-6:] == [None] * 6
    assert None not in slow["t2m_c"][:-6]


def _newest(name):
    from gotime_data import prepared

    path = prepared.runs(name)[-1]
    return path, prepared.run_time(path)
