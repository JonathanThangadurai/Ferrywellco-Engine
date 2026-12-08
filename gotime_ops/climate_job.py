"""The ERA5 climate cache job for /v1/conditions, outside the scheduler: `gotime-ops climate [--weekly]`.

The climate cells come from the CDS, whose queue can take minutes to hours. So this runs in its own
process (compose service `climate`), never in the scheduler loop: the SMN WRF / CAMS jobs and the forecast
pipeline never wait on the CDS.

    gotime-ops climate            one run now (deploy: `docker compose run --rm climate gotime-ops climate`)
    gotime-ops climate --weekly   one run at start, then every Monday 04:00 UTC (the compose service)

Each run has a hard time budget (BUDGET, --budget-min): `gotime-data prepare climate` runs as a child
process that stops starting new cells SOFT_MARGIN before the end, and is killed when the budget is used up.
Cells already stored stay stored; the next run fetches only what is still missing. Success or failure
pings HC_PING_PREPARE_CLIMATE (its own check). The last and next run are kept in
<storage root>/ops/climate_state.json.

Runs only when the serving mode includes conditions; in guidance mode the weekly loop idles.
"""

import json
import logging
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta

from gotime_data.config import filesystem

from . import heartbeat

log = logging.getLogger(__name__)

BUDGET = timedelta(minutes=45)  # 11 cells at ~1 min each, plus room for the CDS queue
SOFT_MARGIN = timedelta(minutes=5)  # no new cell is started this close to the end of the budget
WEEKLY = (0, 4)  # Monday (weekday 0), 04:00 UTC


def command(deadline: datetime) -> list[str]:
    """The child process: `gotime-data prepare climate` for all showcase cities, with a soft deadline."""
    return [sys.executable, "-m", "gotime_data.cli", "prepare", "climate", "--deadline", deadline.isoformat()]


def run_once(budget: timedelta = BUDGET, make_command=command, now=None) -> tuple[bool, str]:
    """One run within `budget`. Returns (ok, reason) and pings HC_PING_PREPARE_CLIMATE. Never raises."""
    started = now or datetime.now(UTC)
    cmd = make_command(started + budget - SOFT_MARGIN)
    try:
        result = subprocess.run(cmd, timeout=budget.total_seconds(), capture_output=True, text=True)
        lines = (result.stdout + result.stderr).strip().splitlines()
        for line in lines[-20:]:
            log.info("climate: %s", line)
        ok = result.returncode == 0
        reason = "" if ok else (lines[-1] if lines else f"exit code {result.returncode}")[:300]
    except subprocess.TimeoutExpired:  # subprocess.run has killed the child
        ok, reason = False, f"climate run stopped: time budget of {budget} used up"
    except OSError as e:
        ok, reason = False, f"climate run could not start: {type(e).__name__}"
    (log.info if ok else log.error)("climate run %s %s", "succeeded" if ok else "failed:", reason)
    heartbeat.ping(heartbeat.PREPARE_CLIMATE, ok, reason)
    save_state(
        {
            "last_run": {
                "started": started.isoformat(),
                "finished": datetime.now(UTC).isoformat(),
                "status": "succeeded" if ok else "failed",
                "reason": reason,
            },
            "next_run": next_weekly(datetime.now(UTC)).isoformat(),
        }
    )
    return ok, reason


def next_weekly(now: datetime) -> datetime:
    """The next Monday 04:00 UTC strictly after `now`."""
    day, hour = WEEKLY
    start = (now + timedelta(days=(day - now.weekday()) % 7)).replace(
        hour=hour, minute=0, second=0, microsecond=0
    )
    return start if start > now else start + timedelta(days=7)


def _state_path() -> tuple:
    fs, root = filesystem()
    return fs, f"{root}/ops/climate_state.json"


def load_state() -> dict:
    fs, path = _state_path()
    return json.loads(fs.cat_file(path)) if fs.exists(path) else {}


def save_state(state: dict) -> None:
    fs, path = _state_path()
    fs.makedirs(path.rsplit("/", 1)[0], exist_ok=True)
    fs.pipe_file(f"{path}.tmp", json.dumps(state, indent=1).encode())
    fs.mv(f"{path}.tmp", path)


def serves_conditions() -> bool:
    from gotime_api.settings import load_settings

    return load_settings().serves_conditions


def run(weekly: bool = False, budget: timedelta = BUDGET) -> int:
    """`gotime-ops climate`: one run, or one run now and then weekly (never returns)."""
    if not weekly:
        if not serves_conditions():
            print("serving mode has no conditions endpoint: nothing to prepare")
            return 0
        return 0 if run_once(budget)[0] else 1
    while True:
        if serves_conditions():
            run_once(budget)
        else:
            log.info("climate: serving mode has no conditions endpoint; idle")
        wake = next_weekly(datetime.now(UTC))
        log.info("climate: next run %s", wake.isoformat())
        while (left := (wake - datetime.now(UTC)).total_seconds()) > 0:
            time.sleep(min(left, 3600))
