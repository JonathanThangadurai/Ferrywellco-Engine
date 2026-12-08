"""scripts/load_test.py against the app in-process (synthetic stores, no network)."""

import asyncio
import importlib.util
from pathlib import Path

import httpx

from tests.test_conditions import Api, stores  # noqa: F401

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "load_test.py"


def load_script():
    spec = importlib.util.spec_from_file_location("load_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_levels_patterns_and_codes(stores, tmp_path, monkeypatch):  # noqa: F811
    from gotime_api.auth import create_key

    lt = load_script()
    api = Api(tmp_path, monkeypatch)
    _, load_key = create_key(api.settings.keys_file, "load-test", "sandbox", rate_per_minute=100000)
    transport = httpx.ASGITransport(app=api.client.app)
    results = asyncio.run(lt.run("http://api", load_key, n=20, hours=1, transport=transport))
    assert [(r["pattern"], r["clients"]) for r in results] == [
        (p, c) for p in ("repeated", "spread") for c in (1, 5, 10, 20)
    ]
    assert all(r["requests"] == 20 and r["p50_ms"] <= r["p95_ms"] <= r["max_ms"] for r in results)
    assert all(r["codes"] == {"200": 20} and r["errors"] == 0 for r in results)
    assert "p95 ms" in lt.report(results)


def test_rate_limit_shows_as_429_codes(stores, tmp_path, monkeypatch):  # noqa: F811
    lt = load_script()
    api = Api(tmp_path, monkeypatch)  # default key: 60 a minute, burst 20
    transport = httpx.ASGITransport(app=api.client.app)
    results = asyncio.run(
        lt.run(
            "http://api", api.key, levels=(20,), n=40, patterns=("repeated",), hours=1, transport=transport
        )
    )
    assert results[0]["codes"].get("429", 0) > 0 and results[0]["errors"] > 0
    assert "rate limit was reached" in lt.report(results)


def test_spread_points_stay_in_the_domain():
    lt = load_script()
    points = lt.spread_points(500)
    assert len(set(points)) == 500
    lat_min, lat_max, lon_min, lon_max = lt.ARGENTINA
    assert all(lat_min <= la <= lat_max and lon_min <= lo <= lon_max for la, lo in points)
    assert len(lt.conditions_requests("repeated", 30, 72)) == 30
