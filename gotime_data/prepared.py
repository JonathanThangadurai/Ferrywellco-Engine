"""Prepared stores: forecast runs downloaded once and kept locally so a point lookup is fast.

Used by `gotime-data prepare smn_wrf` and `gotime-data prepare cams_global`. Each source keeps its runs in
<root>/prepared/<source>/ under the run time (YYYYMMDDHH), newest run plus one spare. A point lookup
reads the newest run; the three exceptions below tell the caller why it cannot, so it can fall back.

One generation per request: a reader resolves the newest run once (newest) and reads only that path;
retention (remove_old) deletes a superseded run only when the run that replaced it was published more
than RETENTION_GRACE ago, so a run is never deleted while a request that picked it can still be reading.
A run already published is never written again (the prepare commands return it as is).

Quality gate: a run is published (renamed from .partial to its final name) only when every hour and
every required variable has values. Otherwise the previous run stays in use and the rejection is
recorded in <root>/prepared/<source>/status.json. Each published run carries its own quality record
(quality.json in a run folder, a `quality` attribute in a run file); run_quality() reads both kinds.
"""

import json
import logging
import shutil
import time
from pathlib import Path

import pandas as pd

from .config import raw_dir
from .sources._common import now_utc

log = logging.getLogger(__name__)

KEEP_RUNS = 2  # newest run plus one spare
# A request reads one run within a second; 10 minutes is far beyond any request (and the client timeout).
RETENTION_GRACE_S = 600


class NotPrepared(RuntimeError):
    """No prepared run exists for this source."""


class Stale(RuntimeError):
    """The newest prepared run is older than the source's maximum age."""


class OutsideDomain(ValueError):
    """The location is not covered by the prepared area."""


class QualityFailed(RuntimeError):
    """A downloaded run is incomplete; it was not published (the previous run stays in use)."""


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


def published(source: str, run: pd.Timestamp) -> Path | None:
    """The published run with this run time, if any (a run is never published twice)."""
    return next((p for p in runs(source) if run_time(p) == run), None)


def remove_old(source: str, now_s: float | None = None) -> list[str]:
    """Keep the newest KEEP_RUNS runs; delete older ones, but only once the run that superseded each was
    published more than RETENTION_GRACE_S ago (a request that picked it has finished by then). A run
    kept for that reason is deleted by the next call. Returns the names deleted."""
    now_s = time.time() if now_s is None else now_s
    found, removed = runs(source), []
    for k, path in enumerate(found[:-KEEP_RUNS]):
        successor = found[k + 1]  # the run that replaced `path` as the newest
        if now_s - successor.stat().st_mtime < RETENTION_GRACE_S:
            log.info(
                "%s: kept old run %s (replaced less than %d s ago)", source, path.name, RETENTION_GRACE_S
            )
            continue
        shutil.rmtree(path) if path.is_dir() else path.unlink()
        removed.append(path.name)
        log.info("%s: removed old prepared run %s", source, path.name)
    return removed


def passed(hours: int, variables: list[str], cities: list[str]) -> dict:
    """The quality record stored with a published run: the hours, variables and showcase cities checked."""
    return {
        "status": "passed",
        "hours": hours,
        "variables": list(variables),
        "cities": list(cities),
        "checked_utc": now_utc().isoformat(timespec="seconds"),
    }


def hours_text(leads: list[int]) -> str:
    """Leads as short ranges for a problem message: [3, 4, 5, 9] -> "3-5, 9"."""
    parts, start = [], None
    for k, lead in enumerate(leads):
        if start is None:
            start = lead
        if k + 1 == len(leads) or leads[k + 1] != lead + 1:
            parts.append(str(start) if start == lead else f"{start}-{lead}")
            start = None
    return ", ".join(parts)


def recheck(source: str, check, mark_passed) -> list[str]:
    """Check every run already on disk against the quality gate (scheduler start), newest first.

    check(path) -> problems; mark_passed(path) writes the quality record of a run that passes. A run
    that fails is removed and the rejection recorded, so an older passing run (if any) is served.
    Returns one line per run for the log.
    """
    out = []
    for path in reversed(runs(source)):
        try:
            problems = check(path)
        except Exception as exc:  # an unreadable run fails the gate too
            problems = [f"unreadable ({type(exc).__name__})"]
        run = run_time(path)
        if problems:
            shutil.rmtree(path) if path.is_dir() else path.unlink()
            record_attempt(source, run, ["recheck: " + p for p in problems])
            out.append(f"{source} {path.name}: removed ({'; '.join(problems)[:300]})")
        else:
            mark_passed(path)
            out.append(f"{source} {path.name}: passed")
    return out


def run_quality(path: Path) -> dict:
    """The quality record of a published run; status "not_checked" for runs made before the gate."""
    try:
        if path.is_dir():
            return json.loads((path / "quality.json").read_text())
        import h5py

        with h5py.File(path, "r") as f:
            return json.loads(f.attrs["quality"])
    except (OSError, KeyError, ValueError):
        return {"status": "not_checked"}


def _status_file(source: str) -> Path:
    return store_dir(source) / "status.json"


def record_attempt(source: str, run: pd.Timestamp, problems: list[str]) -> None:
    """Remember the last prepare attempt: published, or rejected with its problems (status.json)."""
    entry = {
        "run": run.isoformat(),
        "status": "rejected" if problems else "published",
        "problems": problems,
        "time_utc": now_utc().isoformat(timespec="seconds"),
    }
    path = _status_file(source)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".partial")
    partial.write_text(json.dumps({"last_attempt": entry}, indent=1))
    partial.replace(path)
    if problems:
        log.error("%s %s rejected, previous run kept: %s", source, run, "; ".join(problems))


def gate(source: str, run: pd.Timestamp, problems: list[str]) -> None:
    """Record the attempt and raise QualityFailed when there are problems."""
    record_attempt(source, run, problems)
    if problems:
        raise QualityFailed(f"{source} {run:%Y-%m-%d %H}z not published: " + "; ".join(problems))


def quality_report(source: str, served: Path | None = None) -> dict:
    """Quality of the run a request read (`served`; default the newest published run), and the last
    rejected run if it is newer (for source status). Pass the path the request read, so status and data
    describe the same generation even if a newer run is published meanwhile."""
    if served is None:
        found = runs(source)
        served = found[-1] if found else None
    out = {"run_quality": run_quality(served)["status"]} if served is not None else {}
    try:
        last = json.loads(_status_file(source).read_text())["last_attempt"]
    except (OSError, KeyError, ValueError):
        return out
    rejected = pd.Timestamp(last["run"])
    if last["status"] == "rejected" and (served is None or rejected > run_time(served)):
        out["rejected_run"] = {"issue_time": rejected, "problems": last["problems"]}
    return out
