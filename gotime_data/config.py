"""Settings: locations from config/locations.yaml and the storage root.

The storage root (GOTIME_STORAGE_ROOT) is a local path now and can become s3://... later; all
processed data goes through fsspec, so that change needs no code change. Raw files are always local
working files, because cfgrib and cdsapi need a real file on disk.
"""

import os
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cache
from pathlib import Path

import fsspec
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
LOCATIONS_FILE = REPO_ROOT / "config" / "locations.yaml"

RAW_RETENTION_DAYS = 2
LIVE_RETENTION_DAYS = 10


# A point lookup (gotime_data/point.py) runs the sources for one ad hoc location instead of the
# configured cities. While it runs, locations() returns only that location.
_override: ContextVar[dict[str, dict] | None] = ContextVar("locations_override", default=None)


@cache
def _configured_locations() -> dict[str, dict]:
    return yaml.safe_load(LOCATIONS_FILE.read_text())["locations"]


def locations() -> dict[str, dict]:
    """All locations by id: name, lat, lon, tz, bbox [lat_min, lat_max, lon_min, lon_max]."""
    return _override.get() or _configured_locations()


@contextmanager
def only_location(loc_id: str, loc: dict):
    """Run the block with locations() = {loc_id: loc} (used by the point lookup)."""
    token = _override.set({loc_id: loc})
    try:
        yield
    finally:
        _override.reset(token)


def storage_root() -> str:
    """Root for live/, archive/ and meta/. Default ./data next to the repo."""
    return os.environ.get("GOTIME_STORAGE_ROOT", str(REPO_ROOT / "data")).rstrip("/")


def filesystem() -> tuple[fsspec.AbstractFileSystem, str]:
    """fsspec filesystem and root path inside it (local or s3)."""
    fs, root = fsspec.core.url_to_fs(storage_root())
    return fs, root


def raw_dir() -> Path:
    """Local folder for raw downloads: <root>/raw when the root is local, else ./data/raw."""
    root = storage_root()
    base = Path(root) if "://" not in root else REPO_ROOT / "data"
    return base / "raw"
