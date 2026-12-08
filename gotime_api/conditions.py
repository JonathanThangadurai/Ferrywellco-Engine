"""GET /v1/conditions: hourly weather and air quality, daily air means and local climate for one point.

Argentina only (V1 test endpoint, not production). It reads ONLY the prepared stores (SMN WRF, CAMS
global) and the ERA5 climate cache, all written by `gotime-data prepare ...` (run by the scheduler), through
gotime_data.point.lookup_prepared. It never starts a download: a climate cell that is not cached is
reported as unavailable (not_prepared). OpenAQ is never used here (internal only). No ETag: the answer
depends on the clock and the stores, not on a snapshot.

Coordinates are rounded to 2 decimals on arrival (as for /v1/guidance) and never logged.

Time: `hours` counts from the current hour (UTC hour that contains the request time). Each forecast source
reports the hours its run has values for (available_from_utc .. available_until_utc). Hours after the
last hour any source has are left out of `hourly` (never filled); inside the range, a source without a
value for an hour gives null. Each daily value says how many hours of that local date it rests on
(n_hours) and whether the date is complete.

Heat stress: wbgt_c per hour is the wet bulb globe temperature computed from the hour's forecast weather
(gotime_data/wbgt.py, Liljegren et al. 2008; methods.wbgt_c says how). It is an estimate of the
environmental heat load at the place, not a measure of a person. Null when an input is missing.

Coverage per data product (COVERAGE): weather and air quality for the whole prepared mainland Argentina
domain; local climate only for the cached ERA5 cells (the showcase cities).
"""

import math
from datetime import datetime

import pandas as pd

from gotime_data import climate, grid, prepared, showcase
from gotime_data.point import AIR, HEAT, WEATHER, in_argentina, lookup_prepared
from gotime_data.sources import cams_global, smn_wrf

from .problems import Problem
from .settings import Settings

MAX_HOURS = 72
PARAMS = {"lat", "lon", "hours"}
FORECAST_SOURCES = ("smn_wrf", "cams_global")
REASONS = {"not prepared": "not_prepared", "stale": "stale", "outside": "not_covered"}
DAILY = ["pm25_ugm3_max_mean24h", "pm10_ugm3_max_mean24h", "no2_ugm3_max_mean24h", "o3_ugm3_max_mean8h"]
COVERAGE = {
    "weather": {"source": "smn_wrf", "area": "argentina_domain"},
    "air_quality": {"source": "cams_global", "area": "argentina_domain"},
    "climate": {"source": "era5", "area": "showcase_cities"},
}


def _number(query, name: str, low: float, high: float, errors: list, integer=False, default=None):
    """One query value as a number within [low, high]; adds a field error (never the value) otherwise."""
    raw = query.get(name)
    if raw is None:
        if default is None:
            errors.append({"field": name, "reason": "required"})
        return default
    try:
        value = int(raw) if integer else float(raw)
    except ValueError:
        errors.append({"field": name, "reason": "must be an integer" if integer else "must be a number"})
        return None
    if not math.isfinite(value) or not low <= value <= high:
        errors.append({"field": name, "reason": f"must be between {low:g} and {high:g}"})
        return None
    return value


def parse_query(query) -> tuple[float, float, int]:
    """lat, lon (rounded to 2 decimals) and hours, or 400 invalid-request listing the fields."""
    errors = [{"field": name, "reason": "unknown parameter"} for name in sorted(set(query) - PARAMS)]
    lat = _number(query, "lat", -90, 90, errors)
    lon = _number(query, "lon", -180, 180, errors)
    hours = _number(query, "hours", 1, MAX_HOURS, errors, integer=True, default=MAX_HOURS)
    if errors:
        raise Problem(400, "invalid-request", errors=errors)
    return round(lat, 2), round(lon, 2), hours


def _value(x):
    """A JSON number, or null for a missing value."""
    return None if x is None or (isinstance(x, float) and math.isnan(x)) else float(x)


def _reason(text: str) -> str:
    return next((code for start, code in REASONS.items() if text.startswith(start)), "error")


def _quality(report: dict) -> dict:
    """run_quality of the served run, and rejected_run when a newer run failed the quality gate."""
    out = {}
    if "rejected_run" in report:
        rejected = report["rejected_run"]
        out["rejected_run"] = {
            "issue_time": rejected["issue_time"].isoformat().replace("+00:00", "Z"),
            "problems": list(rejected["problems"])[:5],
        }
    return out


def _utc(t: pd.Timestamp) -> str:
    return t.tz_convert("UTC").isoformat().replace("+00:00", "Z")


def source_status(result, settings: Settings, now: datetime) -> list[dict]:
    """ok / degraded (by data age, serving.yaml freshness_h) / unavailable with a reason code.

    Forecast sources also say whether the served run passed the quality gate (run_quality) and list a
    newer run that was rejected (rejected_run), so a tester can see why the data is older than expected.
    """
    out = []
    for source in FORECAST_SOURCES:
        state = result.sources.get(source, "failed")
        report = result.quality.get(source, {})
        if state != "ok":
            entry = {"source": source, "status": "unavailable", "reason": _reason(state)}
            out.append(entry | _quality(report))
            continue
        issue = result.hourly.loc[result.hourly["source"] == source, "issue_time_utc"].max()
        age_h = max((pd.Timestamp(now) - issue).total_seconds() / 3600, 0)
        status = "ok" if age_h <= settings.thresholds(source)["ok"] else "degraded"
        out.append(
            {
                "source": source,
                "status": status,
                "issue_time": issue.isoformat().replace("+00:00", "Z"),
                "forecast_age_h": round(age_h, 1),
                "run_quality": report.get("run_quality", "not_checked"),
            }
            | _available(result, source)
            | _quality(report)
        )
    era5 = result.sources.get("era5", "failed")
    out.append(
        {"source": "era5", "status": "ok"}
        if era5 == "ok"
        else {"source": "era5", "status": "unavailable", "reason": _reason(era5)}
    )
    return out


def _available(result, source: str) -> dict:
    """First and last hour (UTC, start of the hour) with a value in the run that was read."""
    if source not in result.available:
        return {}
    first, last = result.available[source]
    return {"available_from_utc": _utc(first), "available_until_utc": _utc(last)}


def hour_index(result, start: pd.Timestamp, hours: int) -> pd.DatetimeIndex:
    """`hours` hours from the current hour, cut after the last hour any source has a value for (UTC)."""
    index = pd.date_range(start, periods=hours, freq="h")
    if not result.available:
        return index[:0]
    last = max(until for _, until in result.available.values())
    return index[index <= last]


def day_hours(d, tz: str) -> int:
    """Hours in the local date d (24, or 23/25 on a daylight saving change)."""
    day = pd.date_range(pd.Timestamp(d).tz_localize(tz), periods=2, freq="D")
    return int((day[1] - day[0]).total_seconds() // 3600)


def build(lat: float, lon: float, hours: int, settings: Settings, now: datetime, request_id: str):
    """The response body and the fields for the request log line (no coordinates)."""
    if not in_argentina(lat, lon):
        raise Problem(422, "not-covered", detail="This endpoint covers mainland Argentina only.")
    result = lookup_prepared(lat, lon, hours, now)
    tz = result.tz
    start = pd.Timestamp(now).tz_convert("UTC").floor("h")
    index = hour_index(result, start, hours).tz_convert(tz)
    table = result.table()
    table = table.reindex(index) if not table.empty else pd.DataFrame(index=index)
    hourly = [
        {"time": t.isoformat(), **{c: _value(row.get(c)) for c in WEATHER + HEAT + AIR}}
        for t, row in zip(
            index, table.to_dict("records") if not table.empty else [{}] * len(index), strict=True
        )
    ]
    dates = sorted(set(index.date))
    daily = result.daily.reindex(dates) if not result.daily.empty else pd.DataFrame(index=dates)
    counted = daily["n_hours"].fillna(0) if "n_hours" in daily else pd.Series(0, index=dates)
    n_hours = {d: int(counted[d]) for d in dates}  # 0 for a date the CAMS run does not reach
    daily_air = [
        {
            "date": d.isoformat(),
            **{c: _value(daily.at[d, c]) if c in daily else None for c in DAILY},
            "n_hours": n_hours[d],
            "complete": n_hours[d] == day_hours(d, tz),
        }
        for d in dates
    ]
    sources = source_status(result, settings, now)
    available = {s["source"] for s in sources if s["status"] != "unavailable"}
    worst = max(sources, key=lambda s: ["ok", "degraded", "unavailable"].index(s["status"]))["status"]
    grid_points = [
        {
            "source": row["source"],
            "lat": round(float(row["lat"]), 3),
            "lon": round(float(row["lon"]), 3),
            "distance_km": round(float(grid.distance_km(lat, lon, row["lat"], row["lon"])), 1),
        }
        for _, row in result.sites.iterrows()
    ]
    body = {
        "request_id": request_id,
        "location": {"lat": lat, "lon": lon, "timezone": tz, "grid_points": grid_points},
        "hourly": hourly,
        "daily_air": daily_air,
        "local_climate": local_climate(result.climate, result.sources.get("era5")),
        "pollen": {"status": "not_assessed"},
        "coverage": COVERAGE,
        "methods": {"wbgt_c": result.wbgt_method},
        "data": {
            "status": worst,
            "sources": sources,
            "attribution": [
                settings.attribution[s]
                for s in ("smn_wrf", "cams_global", "era5")
                if s in available and s in settings.attribution
            ],
        },
    }
    fields = {"data_status": worst, **{f"{s['source']}_status": s["status"] for s in sources}}
    return body, fields


def local_climate(clim: dict, state: str | None) -> dict:
    """Warm-season percentiles of the daily mean temperature at the ERA5 cell, or unavailable + reason."""
    if state != "ok" or not clim:
        return {"status": "unavailable", "reason": _reason(state or "failed")}
    return {
        "status": "ok",
        "season": clim["season"],
        "first_year": clim["first_year"],
        "last_year": clim["last_year"],
        "n_days": clim["n_days"],
        "t2m_c_daily_mean_p75": clim["p75_c"],
        "t2m_c_daily_mean_p90": clim["p90_c"],
        "t2m_c_daily_mean_p99": clim["p99_c"],
        "era5_cell": {"lat": clim.get("era5_cell_lat"), "lon": clim.get("era5_cell_lon")},
    }


def prepared_ready(now: datetime) -> dict:
    """/v1/ready in conditions mode: every showcase city can be served, else 503 naming what is missing.

    Per forecast source: the newest run is within its maximum age, passed the quality gate, and the gate
    covered every current showcase city (config/showcase_cities.yaml). Climate: every city's ERA5 cell is
    in the cache.
    """
    cities = showcase.city_ids()
    out, missing = {}, []
    for source, max_age in (("smn_wrf", smn_wrf.MAX_AGE), ("cams_global", cams_global.MAX_AGE)):
        try:
            path, run = prepared.newest(source, max_age, now)
        except (prepared.NotPrepared, prepared.Stale) as exc:
            missing.append(f"{source} {_reason(str(exc)).replace('_', ' ')}")
            continue
        quality = prepared.run_quality(path)
        if quality.get("status") != "passed":
            missing.append(f"{source} run quality {quality.get('status')}")
        elif unchecked := [c for c in cities if c not in quality.get("cities", [])]:
            missing.append(f"{source} run not checked for {', '.join(unchecked)}")
        age = (pd.Timestamp(now) - run).total_seconds()
        out[source] = {
            "issue_time": run.isoformat().replace("+00:00", "Z"),
            "age_s": int(max(age, 0)),
            "run_quality": quality.get("status", "not_checked"),
        }
    if no_climate := climate.missing_cities():
        missing.append(f"climate not prepared for {', '.join(no_climate)}")
    if missing:
        raise Problem(
            503,
            "data-unavailable",
            detail="Not ready for every showcase city: " + "; ".join(missing) + ".",
            headers={"Retry-After": "300"},
        )
    return out | {"showcase_cities": len(cities)}
