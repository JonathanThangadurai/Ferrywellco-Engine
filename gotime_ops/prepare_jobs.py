"""Scheduler jobs that fill the prepared stores for GET /v1/conditions (Argentina test endpoint).

    smn_wrf      00z/12z runs; first try PREPARE["smn_wrf"].delay after the run (the run is complete when
                 its last hourly file is in the bucket; 12z of 5 Dec 2026 was complete before 16:50 UTC)
    cams_global  00z/12z runs; first try 12 h after the run (as cams_global.READY_AFTER)
    climate      once when the scheduler starts, then weekly (Monday 04:00 UTC): `prepare climate` for the
                 cities in config/climate_cities.yaml; only missing or outdated cells are fetched

Each job goes pending -> running -> succeeded | failed. It is saved as succeeded only after all its steps
have finished. A failed attempt goes back to pending with a retry time that doubles (BACKOFF_FIRST up to
BACKOFF_MAX) until the job's deadline; then the job is failed and HC_PING_PREPARE gets a /fail ping with
the reason. A success pings HC_PING_PREPARE too, so a scheduler that stops is noticed.

The jobs run only when the serving mode includes conditions (GOTIME_SERVING_MODE conditions or both);
in guidance mode nothing reads the stores, so nothing is downloaded.

State lives in <storage root>/ops/prepare_state.json (separate from the cycle jobs' scheduler_state.json).
A job left "running" by a crash or restart is tried again. Only the newest run of each forecast counts.
"""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from gotime_data.config import filesystem

from . import heartbeat

log = logging.getLogger(__name__)

H, M = timedelta(hours=1), timedelta(minutes=1)
BACKOFF_FIRST = 10 * M
BACKOFF_MAX = 60 * M
KEEP_JOBS = 50
CLIMATE_WEEKLY = (0, 4)  # Monday (weekday 0), 04:00 UTC
CLIMATE_WINDOW = 72 * H


@dataclass(frozen=True)
class Forecast:
    delay: timedelta  # after the run time, for both 00z and 12z
    window: timedelta  # retries until start + window (before the next run's job starts)


PREPARE = {
    "smn_wrf": Forecast(delay=5 * H, window=10 * H),
    "cams_global": Forecast(delay=12 * H, window=10 * H),
}


@dataclass(frozen=True)
class Job:
    name: str  # smn_wrf | cams_global | climate
    key: str
    start: datetime
    deadline: datetime
    run: datetime | None = None


# ---------------------------------------------------------------- which jobs exist


def forecast_job(name: str, now: datetime) -> Job:
    """The newest 00z/12z run of this source whose first try time has passed."""
    fc = PREPARE[name]
    run = (now - fc.delay).replace(minute=0, second=0, microsecond=0)
    run = run.replace(hour=0 if run.hour < 12 else 12)
    start = run + fc.delay
    return Job(name, f"{name}|{run:%Y-%m-%dT%H}", start, start + fc.window, run)


def weekly_climate_job(now: datetime) -> Job:
    """The climate job of the current week (from Monday 04:00 UTC; before that, last week's)."""
    day, hour = CLIMATE_WEEKLY
    start = (now - timedelta(days=(now.weekday() - day) % 7)).replace(
        hour=hour, minute=0, second=0, microsecond=0
    )
    if start > now:
        start -= timedelta(days=7)
    year, week, _ = start.isocalendar()
    return Job("climate", f"climate|week-{year}-W{week:02d}", start, start + CLIMATE_WINDOW)


def start_climate_job(started: datetime) -> Job:
    """The climate job for one scheduler start."""
    return Job("climate", f"climate|start-{started:%Y-%m-%dT%H:%M}", started, started + CLIMATE_WINDOW)


# ---------------------------------------------------------------- the steps of each job


def steps(job: Job) -> list[tuple[str, Callable[[], object]]]:
    """(step name, function) in order. A step raises when it cannot finish (the job is retried)."""
    import pandas as pd

    from gotime_data import climate
    from gotime_data.sources import cams_global, smn_wrf

    if job.name == "climate":
        return [("prepare climate", lambda: climate.prepare())]
    run = pd.Timestamp(job.run)
    if job.name == "smn_wrf":

        def published():
            if not smn_wrf.run_complete(run):
                raise RuntimeError("run not complete in the bucket yet")

        return [("run published", published), ("prepare", lambda: smn_wrf.prepare(run))]
    return [("prepare", lambda: cams_global.prepare(run))]


def already_prepared(job: Job) -> bool:
    """A forecast run that is already in its store (e.g. prepared by hand) needs no work."""
    if job.run is None:
        return False
    from gotime_data import prepared

    return any(prepared.run_time(p) == job.run for p in prepared.runs(job.name))


# ---------------------------------------------------------------- state


def _state_path() -> tuple:
    fs, root = filesystem()
    return fs, f"{root}/ops/prepare_state.json"


def load_state() -> dict:
    fs, path = _state_path()
    return json.loads(fs.cat_file(path)) if fs.exists(path) else {"jobs": {}}


def save_state(state: dict) -> None:
    fs, path = _state_path()
    fs.makedirs(path.rsplit("/", 1)[0], exist_ok=True)
    tmp = f"{path}.tmp"
    fs.pipe_file(tmp, json.dumps(state, indent=1).encode())
    fs.mv(tmp, path)


def backoff(attempts: int) -> timedelta:
    """Wait before the next try: BACKOFF_FIRST, doubling per failed attempt, at most BACKOFF_MAX."""
    return min(BACKOFF_FIRST * 2 ** max(attempts - 1, 0), BACKOFF_MAX)


# ---------------------------------------------------------------- running


def run_job(job: Job, now: datetime, state: dict) -> None:
    """One attempt: running (saved), every step in order, then succeeded (saved) or pending with backoff."""
    entry = state["jobs"].setdefault(job.key, {"status": "pending", "attempts": 0})
    entry.update(status="running", attempts=entry["attempts"] + 1, started=now.isoformat(), step=None)
    save_state(state)
    try:
        if already_prepared(job):
            entry["note"] = "run already in the store"
        else:
            for name, step in steps(job):
                entry["step"] = name
                step()
    except Exception as e:
        entry.update(status="pending", last_error=f"{entry['step']}: {type(e).__name__}: {e}"[:300])
        entry["next_try"] = (now + backoff(entry["attempts"])).isoformat()
        log.warning(
            "prepare job %s failed (attempt %d), retry at %s: %s",
            job.key,
            entry["attempts"],
            entry["next_try"],
            entry["last_error"],
        )
    else:
        entry.update(status="succeeded", finished=now.isoformat(), step=None)
        entry.pop("next_try", None)
        log.info("prepare job %s succeeded", job.key)
        heartbeat.ping(heartbeat.PREPARE)
    save_state(state)


def fail_job(job: Job, state: dict) -> None:
    entry = state["jobs"][job.key]
    entry["status"] = "failed"
    reason = f"{job.key} not prepared by {job.deadline:%Y-%m-%d %H:%M} UTC ({entry.get('last_error', '')})"
    log.error(reason)
    heartbeat.ping(heartbeat.PREPARE, ok=False, reason=reason)
    save_state(state)


def due(job: Job, now: datetime, entry: dict | None) -> str | None:
    """'run', 'fail' or None for one job at `now`."""
    if now < job.start:
        return None
    status = (entry or {}).get("status", "pending")
    if status in ("succeeded", "failed"):
        return None
    if now > job.deadline:
        return "fail" if entry else None  # never tried (scheduler was down): nothing to report here
    next_try = (entry or {}).get("next_try")
    if status == "pending" and next_try and now < datetime.fromisoformat(next_try):
        return None
    return "run"  # pending and due, or "running" left over from a crash


def tick(now: datetime, started: datetime | None = None) -> None:
    """Run every prepare job that is due now, one after another. Never raises."""
    from gotime_api.settings import load_settings

    try:
        if not load_settings().serves_conditions:
            return
        state = load_state()
        jobs = [forecast_job(name, now) for name in PREPARE] + [weekly_climate_job(now)]
        if started is not None:
            jobs.append(start_climate_job(started))
        for job in jobs:
            action = due(job, now, state["jobs"].get(job.key))
            if action == "run":
                run_job(job, now, state)
            elif action == "fail":
                fail_job(job, state)
        for key in sorted(state["jobs"], key=lambda k: state["jobs"][k].get("started", ""))[:-KEEP_JOBS]:
            del state["jobs"][key]
        save_state(state)
    except Exception:
        log.exception("prepare jobs tick failed")
