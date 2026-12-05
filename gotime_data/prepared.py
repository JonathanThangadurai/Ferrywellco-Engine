"""Prepared stores: forecast runs downloaded once and kept locally so a point lookup is fast.

Used by `gotime-data prepare smn_wrf` and `gotime-data prepare cams_global`. Each source keeps its runs in
<root>/prepared/<source>/ under the run time (YYYYMMDDHH), newest run plus one spare. A point lookup
reads the newest run; the three exceptions below tell the caller why it cannot, so it can fall back.
"""

import logging
import shutil
from pathlib import Path

import pandas as pd

from .config import raw_dir

log = logging.getLogger(__name__)

KEEP_RUNS = 2  # newest run plus one spare


class NotPrepared(RuntimeError):
    """No prepared run exists for this source."""


class Stale(RuntimeError):
    """The newest prepared run is older than the source's maximum age."""


class OutsideDomain(ValueError):
    """The location is not covered by the prepared area."""


def store_dir(source: str) -> Path:
    """<root>/prepared/<source>/ (local, next to raw/)."""
    return raw_dir().parent / "prepared" / source


def runs(source: str) -> list[Path]:
    """Prepared runs (files or folders named YYYYMMDDHH[.nc]), oldest first."""
    folder = store_dir(source)
    return sorted(p for p in folder.glob("[0-9]" * 10 + "*") if not p.name.endswith(".partial"))


def run_time(path: Path) -> pd.Timestamp:
    return pd.to_datetime(path.name[:10], format="%Y%m%d%H").tz_localize("UTC")


def newest(source: str, max_age: pd.Timedelta, now=None) -> tuple[Path, pd.Timestamp]:
    """The newest prepared run and its run time, or NotPrepared / Stale (age counts from the run time)."""
    found = runs(source)
    if not found:
        raise NotPrepared(f"not prepared: run `gotime-data prepare {source}`")
    path = found[-1]
    run = run_time(path)
    now = pd.Timestamp(now) if now is not None else pd.Timestamp.now(tz="UTC")
    age = (now.tz_localize("UTC") if now.tzinfo is None else now) - run
    if age > max_age:
        hours = age.total_seconds() / 3600
        raise Stale(f"stale: newest prepared run {run:%Y-%m-%d %H}z is {hours:.0f} h old")
    return path, run


def remove_old(source: str) -> None:
    """Keep the newest KEEP_RUNS runs, delete the rest."""
    for path in runs(source)[:-KEEP_RUNS]:
        shutil.rmtree(path) if path.is_dir() else path.unlink()
        log.info("%s: removed old prepared run %s", source, path.name)
