"""The showcase cities (config/showcase_cities.yaml): one list for the quality gate, the climate cache,
/v1/ready and the monitor of the Argentina test endpoint.

A city is checked at the point the API would use for a request at its centre: coordinates rounded to
2 decimals (as on arrival in /v1/conditions), time zone Argentina.
"""

from functools import cache

import yaml

from .config import REPO_ROOT

CITIES_FILE = REPO_ROOT / "config" / "showcase_cities.yaml"
TZ = "America/Argentina/Buenos_Aires"  # all showcase cities are in mainland Argentina (UTC-3, no DST)


@cache
def _load() -> dict[str, dict]:
    return yaml.safe_load(CITIES_FILE.read_text())["cities"]


def cities() -> dict[str, dict]:
    """city id -> {name, lat, lon}, in file order."""
    return dict(_load())


def city_ids(names: list[str] | None = None) -> list[str]:
    """City ids for names such as "Buenos Aires", "buenos_aires" or "Mar del Plata" (default: all)."""
    known = cities()
    if not names:
        return list(known)
    by_name = {_key(c["name"]): cid for cid, c in known.items()} | {_key(cid): cid for cid in known}
    unknown = [n for n in names if _key(n) not in by_name]
    if unknown:
        raise ValueError(f"unknown cities: {', '.join(unknown)} (see {CITIES_FILE.name})")
    return [by_name[_key(n)] for n in names]


def _key(name: str) -> str:
    return name.strip().lower().replace("-", " ").replace("_", " ")


def point(city_id: str) -> tuple[float, float]:
    """The city centre as the API sees it: rounded to 2 decimals."""
    c = cities()[city_id]
    return round(c["lat"], 2), round(c["lon"], 2)


def location(city_id: str) -> dict:
    """A location record for the source readers (lat, lon, tz), at point(city_id)."""
    lat, lon = point(city_id)
    return {"name": cities()[city_id]["name"], "lat": lat, "lon": lon, "tz": TZ}
