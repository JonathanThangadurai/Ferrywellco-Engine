"""Demo snapshot: plain JSON files with the current forecast, for showing without a running API.

    uv run python scripts/demo_snapshot.py [--out ~/gotime-data-local/demo-snapshot]

Writes, from the prepared stores (as /v1/conditions; nothing is downloaded):
  route.json   the sample road loop (config/sample_route_buenos_aires.geojson, a synthetic route on public
               avenues) evaluated for every whole-hour start in the next 48 h (gotime_data/route.py): per
               start a summary (mean/max WBGT, max headwind, rain) and the values per 2 km sample.
               `starts` is at 27 km/h (as before); `starts_by_speed` holds the same start times at each of
               `speeds_kmh` (22, 27, 32), same structure; its "27" entry equals `starts`
  cities.json  the /v1/conditions body for each showcase city (config/showcase_cities.yaml)
Both carry the SMN and CAMS run times and the attribution. Null is a missing value, never 0.
"""

import argparse
import json
import math
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gotime_api import conditions  # noqa: E402
from gotime_api.settings import load_settings  # noqa: E402
from gotime_data import prepared, route, showcase  # noqa: E402
from gotime_data.sources import cams_global, smn_wrf  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
ROUTE = ROOT / "config" / "sample_route_buenos_aires.geojson"
SPEED_KMH = 27.0  # `starts`
SPEEDS_KMH = (22, 27, 32)  # `starts_by_speed`; a slower ride reaches further past the end of the forecast
STARTS_H = 48
PER_SAMPLE = ["t2m_c", "rh2m_pct", "wind10m_ms", "wind10m_dir_deg", "headwind_ms", "precip_mm", "wbgt_c"]


def clean(x):
    """JSON value: NaN -> null, numbers rounded to 2 decimals."""
    if isinstance(x, float):
        return None if math.isnan(x) else round(x, 2)
    return x


def runs(now) -> dict:
    out = {}
    for name, module in (("smn_wrf", smn_wrf), ("cams_global", cams_global)):
        try:
            _, run = prepared.newest(name, module.MAX_AGE, now)
            out[name] = run.isoformat().replace("+00:00", "Z")
        except (prepared.NotPrepared, prepared.Stale) as exc:
            out[name] = f"unavailable: {exc}"
    return out


def header(now, settings) -> dict:
    return {
        "generated_utc": now.isoformat().replace("+00:00", "Z"),
        "runs": runs(now),
        "attribution": [settings.attribution[s] for s in ("smn_wrf", "cams_global", "era5")],
        "notes": [
            "wbgt_c: wet bulb globe temperature computed from forecast weather (Liljegren et al. 2008); an "
            "estimate of the environmental heat load at the place, not a measure of a person",
            "headwind_ms: component of the 10 m forecast wind against the direction of travel; "
            "+ = headwind, - = tail wind",
            "null = no value (e.g. after the end of the SMN run), never 0",
        ],
    }


def route_snapshot(now, settings) -> dict:
    meta = json.loads(ROUTE.read_text())
    samples = route.resample(route.read_route(ROUTE))
    tables = route.lookup(samples, now=now)
    first = pd.Timestamp(now).tz_convert("America/Argentina/Buenos_Aires").ceil("h")
    start_times = [first + pd.Timedelta(hours=k) for k in range(STARTS_H)]
    by_speed = {str(v): rides(samples, tables, start_times, v) for v in SPEEDS_KMH}
    starts = rides(samples, tables, start_times, SPEED_KMH)
    return header(now, settings) | {
        "route": {
            "name": meta["properties"]["name"],
            "description": meta["properties"]["description"],
            "speed_kmh": SPEED_KMH,
            "step_km": route.STEP_KM,
            "distance_km": samples[-1].km,
            "samples": [
                {
                    "km": s.km,
                    "lat": round(s.lat, 5),
                    "lon": round(s.lon, 5),
                    "bearing_deg": round(s.bearing_deg, 1),
                }
                for s in samples
            ],
        },
        "starts": starts,
        "speeds_kmh": list(SPEEDS_KMH),
        "starts_by_speed": by_speed,
    }


def rides(samples, tables, start_times, speed_kmh) -> list[dict]:
    """One entry per start time at one speed: start, summary and the values per sample
    (route.evaluate / route.summary; the lookups in `tables` are shared by every start and speed)."""
    out = []
    for start in start_times:
        ride = route.evaluate(samples, tables, start, speed_kmh)
        out.append(
            {
                "start": start.isoformat(),
                "summary": route.summary(ride),
                "per_sample": {
                    "passing_time": [t.strftime("%Y-%m-%dT%H:%M%z") for t in ride["passing_time"]],
                    **{c: [clean(float(v)) for v in ride[c]] for c in PER_SAMPLE},
                },
            }
        )
    return out


def cities_snapshot(now, settings) -> dict:
    out = {}
    for cid, city in showcase.cities().items():
        body, _ = conditions.build(
            round(city["lat"], 2), round(city["lon"], 2), 72, settings, now, "snapshot"
        )
        body.pop("request_id")
        out[cid] = {"name": city.get("name", cid)} | body
    return header(now, settings) | {"cities": out}


def write(path: Path, data: dict) -> int:
    path.write_text(json.dumps(data, separators=(",", ":"), ensure_ascii=False, allow_nan=False))
    return path.stat().st_size


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out", type=Path, default=Path.home() / "gotime-data-local" / "demo-snapshot")
    a = p.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    now = pd.Timestamp.now(tz="UTC").to_pydatetime()
    settings = load_settings()
    for name, data in (
        ("route.json", route_snapshot(now, settings)),
        ("cities.json", cities_snapshot(now, settings)),
    ):
        size = write(a.out / name, data)
        print(f"{a.out / name}  {size / 1024:.0f} KB")
