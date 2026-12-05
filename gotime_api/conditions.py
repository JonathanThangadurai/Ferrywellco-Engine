"""GET /v1/conditions: hourly weather and air quality, daily air means and local climate for one point.

Argentina only (V1 test endpoint). It reads ONLY the prepared stores (SMN WRF, CAMS global; made by
`gotime-data prepare ...`) and the ERA5 climate cache, through gotime_data.point.lookup_prepared. It never
starts a forecast download; the one exception is a climate cell that is not cached yet, which is fetched
once (about 30-40 s) and then cached. OpenAQ is never used here (internal only).

Coordinates are rounded to 2 decimals on arrival (as for /v1/guidance) and never logged.
"""

import math
from datetime import datetime

import pandas as pd

from gotime_data import grid
from gotime_data.point import AIR, WEATHER, in_argentina, lookup_prepared

from .problems import Problem
from .settings import Settings

MAX_HOURS = 72
PARAMS = {"lat", "lon", "hours"}
FORECAST_SOURCES = ("smn_wrf", "cams_global")
REASONS = {"not prepared": "not_prepared", "stale": "stale", "outside": "not_covered"}
DAILY = ["pm25_ugm3_max_mean24h", "pm10_ugm3_max_mean24h", "no2_ugm3_max_mean24h", "o3_ugm3_max_mean8h"]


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


def source_status(result, settings: Settings, now: datetime) -> list[dict]:
    """ok / degraded (by data age, serving.yaml freshness_h) / unavailable with a reason code."""
    out = []
    for source in FORECAST_SOURCES:
        state = result.sources.get(source, "failed")
        if state != "ok":
            out.append({"source": source, "status": "unavailable", "reason": _reason(state)})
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
            }
        )
    era5 = result.sources.get("era5", "failed")
    out.append(
        {"source": "era5", "status": "ok"}
        if era5 == "ok"
        else {"source": "era5", "status": "unavailable", "reason": "error"}
    )
    return out


def build(lat: float, lon: float, hours: int, settings: Settings, now: datetime, request_id: str):
    """The response body and the fields for the request log line (no coordinates)."""
    if not in_argentina(lat, lon):
        raise Problem(422, "not-covered", detail="This endpoint covers mainland Argentina only.")
    result = lookup_prepared(lat, lon, hours, now)
    tz = result.tz
    start = pd.Timestamp(now).tz_convert("UTC").floor("h")
    index = pd.date_range(start, periods=hours, freq="h").tz_convert(tz)
    table = result.table()
    table = table.reindex(index) if not table.empty else pd.DataFrame(index=index)
    hourly = [
        {"time": t.isoformat(), **{c: _value(row.get(c)) for c in WEATHER + AIR}}
        for t, row in zip(
            index, table.to_dict("records") if not table.empty else [{}] * len(index), strict=True
        )
    ]
    dates = sorted(set(index.date))
    daily = result.daily.reindex(dates) if not result.daily.empty else pd.DataFrame(index=dates)
    daily_air = [
        {"date": d.isoformat(), **{c: _value(daily.at[d, c]) if c in daily else None for c in DAILY}}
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
    """Warm-season percentiles of the daily mean temperature at the ERA5 cell, or status unavailable."""
    if state != "ok" or not clim:
        return {"status": "unavailable"}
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
