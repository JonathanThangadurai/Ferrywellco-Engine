"""Off-server copy of what the API cannot rebuild by itself: `gotime-ops offsite-copy --target URL`.

Copied (small, a few hundred KB):
    api_keys/api_keys.json   the API key records (hashed keys, modes, revocations; GOTIME_API_KEYS_FILE)
    era5_climate/*.json      the ERA5 climate cache of the showcase cities (hours of CDS queue to refetch)

The target is set by the operator: a folder, or any fsspec URL (s3://bucket/prefix needs the s3fs package
and the usual AWS_* variables; s3fs is not in the image yet). Everything is copied every time (it is
small), each file written whole. Not scheduled yet: run it by hand (docs/operations.md). Restore = copy
the files back to the same places. Prints counts only, never file contents.
"""

import logging
import os

import fsspec

from gotime_api.settings import keys_file
from gotime_data import climate

log = logging.getLogger(__name__)


def target_url(target: str | None = None) -> str:
    url = target or os.environ.get("GOTIME_OFFSITE_TARGET")
    if not url:
        raise RuntimeError("no target: pass --target or set GOTIME_OFFSITE_TARGET (a folder or s3://...)")
    return url.rstrip("/")


def copy(target: str | None = None) -> dict[str, int]:
    """Copy the key records and the climate cache to the target. Returns files copied per part."""
    fs, root = fsspec.core.url_to_fs(target_url(target))
    keys = keys_file()
    if not keys.exists():
        raise RuntimeError(f"API keys file not found at {keys} (is the keys folder mounted?)")
    fs.makedirs(f"{root}/api_keys", exist_ok=True)
    fs.pipe_file(f"{root}/api_keys/{keys.name}", keys.read_bytes())
    cells = sorted(climate.cache_dir().glob("*.json")) if climate.cache_dir().exists() else []
    fs.makedirs(f"{root}/era5_climate", exist_ok=True)
    for cell in cells:
        fs.pipe_file(f"{root}/era5_climate/{cell.name}", cell.read_bytes())
    counts = {"api_keys": 1, "era5_climate": len(cells)}
    log.info("off-server copy done", extra={"fields": {"copied": counts}})
    return counts
