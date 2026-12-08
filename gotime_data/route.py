"""Route lookup: conditions along a ride or run, as they are when the rider passes each point.

Input: the route as a list of (lat, lon) points in order, a start time and an average speed (km/h).

1. resample()  the route every STEP_KM (2 km) along its length, plus its end point; each sample has its
               distance from the start and the bearing of travel (degrees, 0 = north, clockwise).
2. lookup()    the hourly conditions at each sample, once (gotime_data.point.lookup_prepared: prepared
               stores only, as /v1/conditions). One lookup per sample serves every start time.
3. evaluate()  for one start time and speed: the passing time at each sample (start + distance / speed),
               the conditions of the hour that contains it, and the 10 m headwind component:

                   headwind = wind speed * cos(wind FROM direction - bearing of travel)

               positive = wind against the rider, negative = tail wind. It uses the 10 m wind as forecast
               (not scaled to rider height). Null when the hour has no wind direction.

Distances on the sphere (haversine); between two route points the line is interpolated linearly in
lat/lon, which is exact enough for points a few km apart. CLI: `gotime-data route`.
"""

import json
import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from .grid import distance_km

STEP_KM = 2.0
COLUMNS = [
    "t2m_c",
    "rh2m_pct",
    "wind10m_ms",
    "wind10m_dir_deg",
    "precip_mm",
    "ssrd_wm2",
    "wbgt_c",
    "pm25_ugm3",
    "o3_ugm3",
]


@dataclass
class Sample:
    km: float
    lat: float
    lon: float
    bearing_deg: float


def bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Initial great-circle bearing from point 1 to point 2, degrees 0-360 (0 = north, 90 = east)."""
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return math.degrees(math.atan2(x, y)) % 360


def resample(points: list[tuple[float, float]], step_km: float = STEP_KM) -> list[Sample]:
    """A sample every step_km along the route (from 0 km) and one at the end. Bearing: direction of the
    route segment the sample lies on (towards the next route point)."""
    pts = [(float(a), float(b)) for a, b in points]
    if len(pts) < 2:
        raise ValueError("a route needs at least two points")
    seg = [float(distance_km(*pts[k], *pts[k + 1])) for k in range(len(pts) - 1)]
    total = sum(seg)
    if total == 0:
        raise ValueError("the route has no length")
    marks = list(np.arange(0, total, step_km)) + [total]
    if total - marks[-2] < 1e-6:
        marks.pop(-2)
    out, k, start = [], 0, 0.0
    for d in marks:
        while k < len(seg) - 1 and (seg[k] == 0 or d > start + seg[k]):
            start += seg[k]
            k += 1
        f = 0.0 if seg[k] == 0 else min(max((d - start) / seg[k], 0.0), 1.0)
        (la1, lo1), (la2, lo2) = pts[k], pts[k + 1]
        lat, lon = la1 + f * (la2 - la1), lo1 + f * (lo2 - lo1)
        out.append(Sample(round(d, 3), lat, lon, bearing(la1, lo1, la2, lo2)))
    return out


def headwind(speed_ms: float, from_deg: float, bearing_deg: float) -> float:
    """Component of the wind against the direction of travel (m/s); + = headwind, - = tail wind."""
    if not (np.isfinite(speed_ms) and np.isfinite(from_deg)):
        return float("nan")
    return speed_ms * math.cos(math.radians(from_deg - bearing_deg))


def lookup(samples: list[Sample], now=None, lookup_fn=None) -> list[pd.DataFrame]:
    """Hourly conditions (index: hour start, UTC) at each sample, from the prepared stores."""
    if lookup_fn is None:
        from .point import lookup_prepared

        def lookup_fn(lat, lon):
            result = lookup_prepared(lat, lon, hours=72, now=now)
            table = result.table()
            if not table.empty:
                table.index = table.index.tz_convert("UTC")
            return table

    return [lookup_fn(s.lat, s.lon) for s in samples]


def evaluate(samples: list[Sample], tables: list[pd.DataFrame], start, speed_kmh: float) -> pd.DataFrame:
    """One row per sample for a ride that starts at `start` at `speed_kmh` (see the module docstring)."""
    if speed_kmh <= 0:
        raise ValueError("speed must be above 0 km/h")
    start = pd.Timestamp(start)
    if start.tzinfo is None:
        raise ValueError("start time needs a time zone")
    rows = []
    for s, table in zip(samples, tables, strict=True):
        passing = start + pd.Timedelta(hours=s.km / speed_kmh)
        hour = passing.tz_convert("UTC").floor("h")
        values = table.loc[hour] if (not table.empty and hour in table.index) else pd.Series(dtype=float)
        row = {c: float(values.get(c, np.nan)) for c in COLUMNS}
        row["headwind_ms"] = headwind(row["wind10m_ms"], row["wind10m_dir_deg"], s.bearing_deg)
        rows.append(
            {
                "km": s.km,
                "lat": round(s.lat, 5),
                "lon": round(s.lon, 5),
                "bearing_deg": round(s.bearing_deg, 1),
                "passing_time": passing,
                "hour_utc": hour,
                **row,
            }
        )
    return pd.DataFrame(rows)


def summary(ride: pd.DataFrame) -> dict:
    """Mean and max WBGT, max headwind, mean headwind, rain (max hourly mm, samples with >= 0.1 mm) and
    how many samples had no weather (null values never count as 0)."""

    def stat(col, fn):
        v = ride[col].dropna()
        return None if v.empty else round(float(fn(v)), 1)

    duration = ride["passing_time"].max() - ride["passing_time"].min()
    return {
        "distance_km": round(float(ride["km"].max()), 1),
        "duration_h": round(duration.total_seconds() / 3600, 2),
        "wbgt_c_mean": stat("wbgt_c", np.mean),
        "wbgt_c_max": stat("wbgt_c", np.max),
        "t2m_c_max": stat("t2m_c", np.max),
        "headwind_ms_max": stat("headwind_ms", np.max),
        "headwind_ms_mean": stat("headwind_ms", np.mean),
        "precip_mm_max": stat("precip_mm", np.max),
        "samples_with_rain": int((ride["precip_mm"] >= 0.1).sum()),
        "samples_without_weather": int(ride["t2m_c"].isna().sum()),
        "samples": len(ride),
    }


def read_route(path: Path) -> list[tuple[float, float]]:
    """Route points (lat, lon) from a JSON file: a GeoJSON LineString (or a Feature holding one;
    coordinates are lon, lat as GeoJSON has them) or {"points": [[lat, lon], ...]}."""
    data = json.loads(Path(path).read_text())
    if isinstance(data, dict) and "points" in data:
        return [(float(a), float(b)) for a, b in data["points"]]
    geom = data.get("geometry", data) if isinstance(data, dict) else None
    if not geom or geom.get("type") != "LineString":
        raise ValueError("expected a GeoJSON LineString (or Feature) or {'points': [[lat, lon], ...]}")
    return [(float(c[1]), float(c[0])) for c in geom["coordinates"]]
