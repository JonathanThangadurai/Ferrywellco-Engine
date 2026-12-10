"""Route lookup (gotime_data/route.py): resampling, bearings, passing times, headwind sign, missing
values. Synthetic routes and conditions; no store, no network."""

import json

import numpy as np
import pandas as pd
import pytest

from gotime_data import route
from gotime_data.grid import distance_km

START = pd.Timestamp("2026-12-10T09:00", tz="America/Argentina/Buenos_Aires")
# 0.09 deg of latitude is about 10 km
NORTH = [(-34.60, -58.40), (-34.51, -58.40)]
EAST = [(-34.60, -58.40), (-34.60, -58.29)]


def table(wind_from=0.0, speed=5.0, hours=6, precip=0.0, **extra):
    """Hourly conditions from START's hour on (UTC index), the same everywhere."""
    index = pd.date_range(START.tz_convert("UTC").floor("h"), periods=hours, freq="h")
    data = {
        "t2m_c": 25.0,
        "rh2m_pct": 50.0,
        "wind10m_ms": speed,
        "wind10m_dir_deg": wind_from,
        "precip_mm": precip,
        "ssrd_wm2": 500.0,
        "wbgt_c": 22.0,
        "pm25_ugm3": 8.0,
        "o3_ugm3": 50.0,
        **extra,
    }
    return pd.DataFrame({k: [v] * hours if np.isscalar(v) else v for k, v in data.items()}, index=index)


def ride(points, start=START, speed_kmh=20.0, **conditions):
    samples = route.resample(points)
    tables = route.lookup(samples, lookup_fn=lambda lat, lon: table(**conditions))
    return route.evaluate(samples, tables, start, speed_kmh)


def test_samples_every_2_km_and_at_the_end():
    samples = route.resample(NORTH)
    total = distance_km(*NORTH[0], *NORTH[1])
    assert [s.km for s in samples[:-1]] == pytest.approx(list(np.arange(0, total, 2.0)))
    assert samples[-1].km == pytest.approx(total, abs=0.001)
    assert (samples[-1].lat, samples[-1].lon) == pytest.approx(NORTH[1])
    for a, b in zip(samples, samples[1:], strict=False):
        assert distance_km(a.lat, a.lon, b.lat, b.lon) <= 2.0 + 1e-6


def test_samples_follow_the_route_round_its_corners():
    corner = [(-34.60, -58.40), (-34.60, -58.29), (-34.51, -58.29)]  # east, then north
    samples = route.resample(corner)
    leg = distance_km(*corner[0], *corner[1])
    east = [s for s in samples if s.km < leg - 1e-6]
    north = [s for s in samples if s.km > leg + 1e-6]
    assert all(s.bearing_deg == pytest.approx(90, abs=0.1) for s in east)
    assert all(s.bearing_deg == pytest.approx(0, abs=0.1) for s in north)
    assert all(s.lat == pytest.approx(-34.60) for s in east)
    assert all(s.lon == pytest.approx(-58.29) for s in north)


def test_bearing():
    assert route.bearing(*EAST[0], *EAST[1]) == pytest.approx(90.03, abs=0.05)
    assert route.bearing(*NORTH[1], *NORTH[0]) == pytest.approx(180, abs=0.01)


def test_passing_time_is_distance_over_speed():
    r = ride(NORTH, speed_kmh=20.0)
    assert r["passing_time"].iloc[0] == START
    assert r["passing_time"].iloc[3] == START + pd.Timedelta(minutes=18)  # 6 km at 20 km/h


@pytest.mark.parametrize(
    "wind_from, expected",
    [(0.0, 5.0), (180.0, -5.0), (90.0, 0.0), (45.0, 5 * np.cos(np.radians(45)))],
)
def test_headwind_is_positive_into_the_wind(wind_from, expected):
    r = ride(NORTH, wind_from=wind_from)  # riding north
    assert r["headwind_ms"].to_numpy() == pytest.approx(expected, abs=0.01)


def test_headwind_follows_the_bearing_not_the_compass():
    r = ride(EAST, wind_from=90.0)  # riding east into an east wind
    assert r["headwind_ms"].to_numpy() == pytest.approx(5.0, abs=0.01)


def test_conditions_are_those_of_the_hour_the_rider_passes():
    temps = [20.0, 21.0, 22.0, 23.0, 24.0, 25.0]
    long_route = [(-34.60, -58.40), (-34.15, -58.40)]  # about 50 km north
    r = ride(long_route, speed_kmh=25.0, t2m_c=temps)
    for _, row in r.iterrows():
        hours_in = int((row["passing_time"] - START).total_seconds() // 3600)
        assert row["t2m_c"] == temps[hours_in]


def test_missing_wind_direction_gives_a_missing_headwind_and_hours_past_the_forecast_are_missing():
    r = ride(NORTH, wind_from=np.nan)
    assert r["headwind_ms"].isna().all() and r["t2m_c"].notna().all()
    late = ride(NORTH, start=START + pd.Timedelta(hours=10))  # beyond the 6 forecast hours
    assert late["t2m_c"].isna().all()
    s = route.summary(late)
    assert s["wbgt_c_mean"] is None and s["samples_without_weather"] == len(late)


def test_summary():
    rain = [0.0, 0.4, 0.0, 0.0, 0.0, 0.0]
    r = ride([(-34.60, -58.40), (-34.42, -58.40)], speed_kmh=20.0, precip=rain, wind_from=0.0)  # 20 km
    s = route.summary(r)
    assert s["distance_km"] == pytest.approx(20.0, abs=0.1)
    assert s["duration_h"] == pytest.approx(1.0, abs=0.01)
    assert s["headwind_ms_max"] == 5.0 and s["wbgt_c_mean"] == 22.0
    in_hour_2 = int((r["passing_time"] >= START + pd.Timedelta(hours=1)).sum())  # 20 km and the end (20.02)
    assert s["precip_mm_max"] == 0.4 and s["samples_with_rain"] == in_hour_2 == 2


def test_read_route_geojson_and_points(tmp_path):
    geo = tmp_path / "r.geojson"
    geo.write_text(
        json.dumps(
            {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": [[-58.4, -34.6], [-58.3, -34.5]]},
            }
        )
    )
    assert route.read_route(geo) == [(-34.6, -58.4), (-34.5, -58.3)]
    pts = tmp_path / "p.json"
    pts.write_text(json.dumps({"points": [[-34.6, -58.4], [-34.5, -58.3]]}))
    assert route.read_route(pts) == [(-34.6, -58.4), (-34.5, -58.3)]


def test_bad_input():
    with pytest.raises(ValueError):
        route.resample([(-34.6, -58.4)])
    with pytest.raises(ValueError):
        route.evaluate(route.resample(NORTH), [table()] * 6, START, 0)
    with pytest.raises(ValueError):
        route.evaluate(route.resample(NORTH), [table()] * 6, pd.Timestamp("2026-12-10T09:00"), 20)
