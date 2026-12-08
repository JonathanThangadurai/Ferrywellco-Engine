"""Operations: schedule, heartbeats, data quality, scheduler steps, monitor, backup, metrics, test clock."""

import json
import logging
import sys
import time
from datetime import UTC, datetime, timedelta

import h5py
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from gotime_api import app as app_module
from gotime_api.app import create_app
from gotime_api.auth import create_key
from gotime_api.metrics import Metrics
from gotime_api.settings import load_settings
from gotime_data import prepared, showcase
from gotime_data.sources import smn_wrf
from gotime_engine import SandboxEngine
from gotime_engine import snapshot as snapshot_files
from gotime_engine.precompute import run as precompute_run
from gotime_ops import backup, climate_job, heartbeat, monitor, prepare_jobs, quality, schedule, scheduler
from tests.api_support import write_forecast


def utc(s: str) -> datetime:
    return pd.Timestamp(s, tz="UTC").to_pydatetime()


# ---------------------------------------------------------------- schedule


def test_ecmwf_jobs_follow_measured_publish_times():
    ecmwf = schedule.FORECASTS[0]
    job = schedule.newest_job(ecmwf, utc("2026-11-19 09:50"))
    assert job.run == utc("2026-11-19 00:00")  # published 09:34, start 09:44
    assert job.start == utc("2026-11-19 09:44") and job.deadline == utc("2026-11-19 12:44")
    assert schedule.newest_job(ecmwf, utc("2026-11-19 09:40")).run == utc("2026-11-18 18:00")
    assert schedule.newest_job(ecmwf, utc("2026-11-19 14:40")).start == utc("2026-11-19 14:37")  # 06z: +8:27
    assert schedule.newest_job(ecmwf, utc("2026-11-19 01:00")).run == utc("2026-11-18 12:00")


def test_due_jobs_retry_then_fail():
    now = utc("2026-11-19 10:00")
    jobs = dict((j.forecast.source, (a, j)) for a, j in schedule.due_cycle_jobs(now, {}))
    assert jobs["ecmwf_ifs"][0] == "try" and jobs["cams_eu"][0] == "try"
    key = jobs["ecmwf_ifs"][1].key
    state = {key: {"status": "trying", "last_try": now.isoformat()}}
    later = [j.key for _, j in schedule.due_cycle_jobs(now + timedelta(minutes=5), state)]
    assert key not in later  # retry only every 15 minutes
    assert key in [j.key for _, j in schedule.due_cycle_jobs(now + timedelta(minutes=15), state)]
    actions = dict((j.key, a) for a, j in schedule.due_cycle_jobs(utc("2026-11-19 12:50"), state))
    assert actions[key] == "fail"
    assert key not in [j.key for _, j in schedule.due_cycle_jobs(now, {key: {"status": "ok"}})]


def test_slots():
    assert schedule.observation_slot(utc("2026-11-19 10:20")) is None
    assert schedule.observation_slot(utc("2026-11-19 10:26")) == "2026-11-19T10"
    assert schedule.daily_slot("clean", utc("2026-11-19 03:00")) is None
    assert schedule.daily_slot("clean", utc("2026-11-19 03:20")) == "2026-11-19"


# ---------------------------------------------------------------- heartbeat


class FakeHttp:
    calls: list = []

    def __init__(self, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url):
        FakeHttp.calls.append(("GET", url, None))

    def post(self, url, content=b""):
        FakeHttp.calls.append(("POST", url, content))


@pytest.fixture
def pings(monkeypatch):
    monkeypatch.setattr(heartbeat, "load_keys", lambda: None)
    monkeypatch.setattr(heartbeat.httpx, "Client", FakeHttp)
    FakeHttp.calls = []
    return FakeHttp.calls


def test_heartbeat_skips_when_unset(pings, monkeypatch, caplog):
    monkeypatch.delenv(heartbeat.INGEST, raising=False)
    with caplog.at_level(logging.WARNING):
        assert heartbeat.ping(heartbeat.INGEST) is False
    assert pings == [] and "not set" in caplog.text


def test_heartbeat_success_and_fail(pings, monkeypatch, caplog):
    secret_url = "https://hc.example/ping/0000-secret-uuid"
    monkeypatch.setenv(heartbeat.INGEST, secret_url)
    with caplog.at_level(logging.DEBUG):
        assert heartbeat.ping(heartbeat.INGEST)
        assert heartbeat.ping(heartbeat.INGEST, ok=False, reason="ecmwf 06z late")
    assert pings[0] == ("GET", secret_url, None)
    assert pings[1] == ("POST", secret_url + "/fail", b"ecmwf 06z late")
    assert "secret-uuid" not in caplog.text


def test_heartbeat_never_raises(monkeypatch):
    monkeypatch.setattr(heartbeat, "load_keys", lambda: None)
    monkeypatch.setenv(heartbeat.MONITOR, "http://127.0.0.1:9/unreachable")
    assert heartbeat.ping(heartbeat.MONITOR) is False


# ---------------------------------------------------------------- data quality


def test_value_ranges():
    df = pd.DataFrame(
        {"variable": ["t2m_c"] * 3 + ["pm25_ugm3"] * 2, "value": [10.0, 75.0, 12.0, None, None]}
    )
    problems = quality.check_values(df)
    assert any("t2m_c: 1 values outside" in p for p in problems)
    assert any("pm25_ugm3: no values" in p for p in problems)
    assert quality.check_values(pd.DataFrame({"variable": ["t2m_c"], "value": [5.0]})) == []


def test_quality_checks_on_stored_cycle(storage):
    write_forecast("2026-11-19 00:00")
    now = utc("2026-11-19 10:00")
    result = quality.run_checks("ecmwf_ifs", utc("2026-11-19 00:00"), now)
    assert result == quality.latest("ecmwf_ifs")
    assert result["status"] == "ok"  # fresh store: cycles before the first one were never expected
    assert quality.check_cycle("ecmwf_ifs", utc("2026-11-19 00:00")) == []
    assert quality.check_cycle("ecmwf_ifs", utc("2026-11-19 06:00")) == [
        "cycle 2026-11-19 06 UTC not ingested"
    ]


def test_missing_cycle_after_the_first_one(storage):
    write_forecast("2026-11-18 12:00")
    write_forecast("2026-11-19 00:00")
    now = utc("2026-11-19 10:00")
    # 18 UTC (deadline 05:37) is a gap after the first cycle; 06 UTC on the 18th predates it; 06 UTC today
    # is still within its retry window.
    assert quality.missing_cycles("ecmwf_ifs", now) == ["cycle 2026-11-18 18 UTC missing"]
    result = quality.run_checks("ecmwf_ifs", utc("2026-11-19 00:00"), now)
    assert result["status"] == "failed"
    assert quality.latest("ecmwf_ifs")["status"] == "failed"


def test_failed_quality_makes_source_degraded(storage, tmp_path, monkeypatch):
    write_forecast("2026-11-19 00:00", locations=("amsterdam",))
    (storage / "meta" / "quality").mkdir(parents=True)
    (storage / "meta" / "quality" / "ecmwf_ifs.json").write_text(json.dumps({"status": "failed"}))
    now = utc("2026-11-19 10:00")
    precompute_run(SandboxEngine(), now)
    monkeypatch.setenv("GOTIME_API_KEYS_FILE", str(tmp_path / "k.json"))
    settings = load_settings()
    _, key = create_key(settings.keys_file, "t", "sandbox")
    client = TestClient(create_app(settings, clock=lambda: now, reload_in_background=False))
    body = client.post(
        "/v1/guidance",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "location": {"lat": 52.37, "lon": 4.9},
            "date": "2026-11-19",
            "earliest_start": "08:00",
            "latest_start": "12:00",
            "activity_type": "walk",
            "duration_min": 30,
        },
    ).json()
    assert body["data"]["status"] == "degraded"
    assert next(s for s in body["data"]["sources"] if s["source"] == "ecmwf_ifs")["status"] == "degraded"


# ---------------------------------------------------------------- scheduler


def test_scheduler_ingests_checks_and_precomputes(storage, monkeypatch, pings):
    monkeypatch.setenv(heartbeat.INGEST, "https://hc.example/ingest")
    monkeypatch.setenv(heartbeat.PRECOMPUTE, "https://hc.example/precompute")
    fetched = []

    class FakeSource:
        def __init__(self, name):
            self.name = name

        def fetch(self):
            fetched.append(self.name)
            if self.name == "ecmwf":
                write_forecast("2026-11-19 00:00", locations=("amsterdam",))

    monkeypatch.setattr(scheduler, "SOURCES", {n: FakeSource(n) for n in ("ecmwf", "cams_eu", "cams_global")})
    monkeypatch.setattr(scheduler, "ingest", lambda name: 0)
    monkeypatch.setattr(scheduler, "run_slot_jobs", lambda now, state, observations=True: None)
    monkeypatch.setattr(scheduler.prepare_jobs, "tick", lambda now: None)  # tested below

    scheduler.tick(utc("2026-11-19 09:50"))
    state = scheduler.load_state()
    assert state["cycles"]["ecmwf_ifs|2026-11-19T00"]["status"] == "ok"
    assert snapshot_files.current_id("sandbox") is not None
    urls = [(m, u) for m, u, _ in pings]
    assert ("GET", "https://hc.example/precompute") in urls
    # Quality passed on this fresh store (no earlier cycles expected): ingest pinged as a success.
    assert ("GET", "https://hc.example/ingest") in urls
    fails = [c[2] for c in pings if c[1] == "https://hc.example/ingest/fail"]
    assert not [f for f in fails if f.startswith(b"ecmwf_ifs")]  # (the fake CAMS global never publishes)

    # CAMS global 00z is due from 12:10 and never arrives: after its 6 h window, one ingest /fail ping.
    pings.clear()
    for t in ("2026-11-19 12:10", "2026-11-19 18:15", "2026-11-19 18:16"):
        scheduler.tick(utc(t))
    fails = [c for c in pings if c[1].endswith("/fail") and b"cams_global|2026-11-19T00" in c[2]]
    assert len(fails) == 1


def test_conditions_mode_skips_the_city_forecast_cycle_jobs(storage, monkeypatch):
    """GOTIME_SERVING_MODE=conditions: no ECMWF/CAMS EU ingest, no precompute, no observations; the
    prepare jobs and the daily retention/backup still run."""
    monkeypatch.setenv("GOTIME_SERVING_MODE", "conditions")
    monkeypatch.setattr(scheduler, "try_cycle", lambda *a: pytest.fail("cycle job in conditions mode"))
    monkeypatch.setattr(scheduler, "fail_cycle", lambda *a: pytest.fail("cycle job in conditions mode"))
    monkeypatch.setattr(scheduler, "SOURCES", {})  # an observation fetch would raise KeyError
    daily, ticks = [], []
    monkeypatch.setattr("gotime_data.store.clean", lambda: daily.append("clean"))
    monkeypatch.setattr(scheduler.prepare_jobs, "tick", ticks.append)
    for t in ("2026-11-19 03:15", "2026-11-19 09:50", "2026-11-19 12:10", "2026-11-19 18:16"):
        scheduler.tick(utc(t))
    assert daily == ["clean"] and len(ticks) == 4
    assert scheduler.load_state()["cycles"] == {} and "observations" not in scheduler.load_state()["slots"]


# ---------------------------------------------------------------- monitor


def test_monitor_pings_on_success_and_failure(tmp_path, monkeypatch, pings):
    from tests.e2e.make_snapshot import NOW, OUT

    monkeypatch.setenv("GOTIME_STORAGE_ROOT", str(OUT))
    monkeypatch.setenv("GOTIME_API_KEYS_FILE", str(tmp_path / "k.json"))
    monkeypatch.setenv(heartbeat.MONITOR, "https://hc.example/monitor")
    settings = load_settings()
    _, key = create_key(settings.keys_file, "monitor", "sandbox")
    api = create_app(settings, clock=lambda: NOW, reload_in_background=False)
    # monitor and heartbeat share httpx: API calls (with base_url) go to the app, pings to FakeHttp.
    monkeypatch.setattr(
        monitor.httpx, "Client", lambda **kw: TestClient(api) if "base_url" in kw else FakeHttp()
    )
    monkeypatch.setenv("GOTIME_MONITOR_KEY", key)
    assert monitor.run("http://api") == 0
    assert pings[-1][:2] == ("GET", "https://hc.example/monitor")
    monkeypatch.setenv("GOTIME_MONITOR_KEY", "gt_00000000_wrong")
    assert monitor.run("http://api") == 1
    assert pings[-1][1] == "https://hc.example/monitor/fail" and b"401" in pings[-1][2]


# ---------------------------------------------------------------- backup


def test_backup_and_restore(storage, tmp_path, monkeypatch):
    (storage / "archive" / "hourly").mkdir(parents=True)
    (storage / "archive" / "hourly" / "part.parquet").write_bytes(b"x" * 10)
    (storage / "meta").mkdir()
    (storage / "meta" / "s.parquet").write_bytes(b"y")
    target = tmp_path / "backup"
    monkeypatch.setenv("GOTIME_BACKUP_TARGET", str(target))
    first = backup.backup()
    assert first["archive"] == 1 and first["meta"] == 1 and first["climatology"] > 0
    assert backup.backup()["archive"] == 0  # incremental: nothing changed
    (storage / "archive" / "hourly" / "part.parquet").unlink()
    backup.restore()
    assert (storage / "archive" / "hourly" / "part.parquet").read_bytes() == b"x" * 10


def test_offsite_copy_of_keys_and_climate_cache(storage, tmp_path, monkeypatch, capsys):
    from gotime_api.auth import create_key, read_keys, revoke_key
    from gotime_ops import cli, offsite
    from tests.api_support import synthetic_climate_cache

    keys = tmp_path / "keys" / "api_keys.json"
    monkeypatch.setenv("GOTIME_API_KEYS_FILE", str(keys))
    key_id, secret = create_key(keys, "showcase", "sandbox")
    synthetic_climate_cache()
    target = tmp_path / "offsite"
    assert cli.main(["offsite-copy", "--target", str(target)]) == 0
    out = capsys.readouterr().out
    assert "'api_keys': 1" in out and secret not in out  # counts only
    assert (target / "api_keys" / "api_keys.json").read_bytes() == keys.read_bytes()
    assert len(list((target / "era5_climate").glob("*.json"))) == 11
    revoke_key(keys, key_id)  # a later copy carries the revocation (same size or not)
    monkeypatch.setenv("GOTIME_OFFSITE_TARGET", str(target))
    offsite.copy()
    assert read_keys(target / "api_keys" / "api_keys.json")[key_id].revoked


def test_offsite_copy_needs_a_target_and_the_keys(storage, tmp_path, monkeypatch):
    from gotime_ops import offsite

    monkeypatch.setenv("GOTIME_API_KEYS_FILE", str(tmp_path / "missing.json"))
    with pytest.raises(RuntimeError, match="no target"):
        offsite.copy()
    with pytest.raises(RuntimeError, match="API keys file not found"):
        offsite.copy(str(tmp_path / "offsite"))


# ---------------------------------------------------------------- API metrics and test clock


def test_metrics_flush():
    m = Metrics()
    for status, ms in ((200, 2.0), (200, 4.0), (422, 1.0), (503, 3.0)):
        m.record(status, ms)
    out = m.flush({}, datetime.now(UTC))
    assert (
        out["requests"] == 4 and out["by_status"] == {"2xx": 2, "4xx": 1, "5xx": 1} and out["errors_5xx"] == 1
    )
    assert m.flush({}, datetime.now(UTC))["requests"] == 0


def test_test_clock_only_in_test_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GOTIME_STORAGE_ROOT", str(tmp_path))
    monkeypatch.setenv("GOTIME_API_KEYS_FILE", str(tmp_path / "k.json"))
    monkeypatch.setenv("GOTIME_TEST_NOW", "2026-11-19T10:00:00+00:00")
    monkeypatch.delenv("GOTIME_ENV", raising=False)
    with pytest.raises(RuntimeError):
        app_module.serve_app()
    monkeypatch.setenv("GOTIME_ENV", "test")
    assert app_module.serve_app() is not None


def test_source_check_reason_is_one_line(storage, monkeypatch):
    from types import SimpleNamespace

    from gotime_ops import source_check

    def fetch():
        raise ValueError("did not find a match\nin any backend,\n  see: https://example.org")

    monkeypatch.setitem(source_check.SOURCES, "broken", SimpleNamespace(fetch=fetch, to_points=None))
    ok, reason = source_check.check("broken")
    assert not ok
    assert reason == "ValueError: did not find a match in any backend, see: https://example.org"


# ---------------------------------------------------------------- prepare jobs (/v1/conditions)

SMN_HC, CAMS_HC, CLIMATE_HC = (
    "https://hc.example/smn",
    "https://hc.example/cams",
    "https://hc.example/climate",
)


def test_prepare_jobs_follow_the_runs():
    smn = prepare_jobs.forecast_job("smn_wrf", utc("2026-12-05 16:59"))
    assert (smn.key, smn.start, smn.deadline) == (
        "smn_wrf|2026-12-05T00",
        utc("2026-12-05 05:00"),
        utc("2026-12-05 15:00"),
    )
    assert prepare_jobs.forecast_job("smn_wrf", utc("2026-12-05 17:00")).key == "smn_wrf|2026-12-05T12"
    assert (
        prepare_jobs.forecast_job("cams_global", utc("2026-12-06 00:10")).key == "cams_global|2026-12-05T12"
    )
    assert (
        prepare_jobs.forecast_job("cams_global", utc("2026-12-05 11:59")).key == "cams_global|2026-12-04T12"
    )


def test_backoff_doubles_up_to_an_hour():
    assert [prepare_jobs.backoff(n) for n in (1, 2, 3, 4, 5)] == [
        timedelta(minutes=m) for m in (10, 20, 40, 60, 60)
    ]


@pytest.fixture
def heartbeats(monkeypatch, pings):
    monkeypatch.setenv(heartbeat.PREPARE_SMN, SMN_HC)
    monkeypatch.setenv(heartbeat.PREPARE_CAMS, CAMS_HC)
    monkeypatch.setenv(heartbeat.PREPARE_CLIMATE, CLIMATE_HC)
    return pings


@pytest.fixture
def fake_steps(storage, monkeypatch, heartbeats):
    """Replace the real prepare steps (network) by recorded fakes; `fail` names steps that raise."""
    done, fail, states = [], set(), []

    def steps(job):
        def step(name):
            def run():
                states.append(prepare_jobs.load_state()["jobs"][job.key]["status"])  # saved before the steps
                if (job.name, name) in fail:
                    raise RuntimeError(f"{name} broke")
                done.append((job.key, name))

            return run

        names = ["run published", "prepare"] if job.name == "smn_wrf" else ["prepare"]
        return [(n, step(n)) for n in names]

    monkeypatch.setattr(prepare_jobs, "steps", steps)
    return done, fail, states


def test_prepare_job_states_retries_and_deadline(fake_steps, pings):
    done, fail, states = fake_steps
    fail.add(("smn_wrf", "prepare"))
    t = utc("2026-12-05 17:30")  # SMN 12z due (17:00), CAMS 00z due (12:00)
    prepare_jobs.tick(t)
    jobs = prepare_jobs.load_state()["jobs"]
    assert set(states) == {"running"} and len(states) == 3  # saved as running before each step
    assert set(jobs) == {"cams_global|2026-12-05T00", "smn_wrf|2026-12-05T12"}  # no climate job here
    assert jobs["cams_global|2026-12-05T00"]["status"] == "succeeded"
    smn = jobs["smn_wrf|2026-12-05T12"]
    assert (
        smn["status"] == "pending" and smn["attempts"] == 1 and "prepare: RuntimeError" in smn["last_error"]
    )
    assert smn["next_try"] == "2026-12-05T17:40:00+00:00"  # first backoff 10 min
    assert ("smn_wrf|2026-12-05T12", "run published") in done  # the first step finished, the job did not
    assert [(m, u) for m, u, _ in pings] == [("GET", CAMS_HC)]  # only CAMS's own check

    prepare_jobs.tick(t + timedelta(minutes=5))  # before next_try: nothing
    assert prepare_jobs.load_state()["jobs"]["smn_wrf|2026-12-05T12"]["attempts"] == 1
    prepare_jobs.tick(t + timedelta(minutes=10))
    smn = prepare_jobs.load_state()["jobs"]["smn_wrf|2026-12-05T12"]
    assert smn["attempts"] == 2 and smn["next_try"] == "2026-12-05T18:00:00+00:00"  # 20 min

    pings.clear()
    prepare_jobs.tick(utc("2026-12-06 03:01"))  # past the SMN deadline (12z + 5 h + 10 h)
    assert prepare_jobs.load_state()["jobs"]["smn_wrf|2026-12-05T12"]["status"] == "failed"
    fails = [c for c in pings if c[1].endswith("/fail")]
    assert len(fails) == 1 and fails[0][1] == SMN_HC + "/fail"  # SMN's own check only
    assert b"smn_wrf|2026-12-05T12 not prepared by" in fails[0][2]
    prepare_jobs.tick(utc("2026-12-06 03:05"))
    assert len([c for c in pings if c[1].endswith("/fail")]) == 1  # reported once


def test_running_job_left_by_a_restart_is_tried_again(fake_steps):
    done, _, _ = fake_steps
    key = "cams_global|2026-12-05T00"
    prepare_jobs.save_state({"jobs": {key: {"status": "running", "attempts": 1, "started": "x"}}})
    prepare_jobs.tick(utc("2026-12-05 13:00"))
    entry = prepare_jobs.load_state()["jobs"][key]
    assert entry["status"] == "succeeded" and entry["attempts"] == 2 and (key, "prepare") in done


def test_a_run_already_in_the_store_needs_no_steps(fake_steps):
    from tests.api_support import synthetic_cams_store

    done, _, _ = fake_steps
    synthetic_cams_store(pd.Timestamp("2026-12-05T00:00", tz="UTC"))
    prepare_jobs.tick(utc("2026-12-05 13:00"))
    entry = prepare_jobs.load_state()["jobs"]["cams_global|2026-12-05T00"]
    assert entry["status"] == "succeeded" and entry["note"] == "run already in the store"
    assert not [d for d in done if d[0].startswith("cams_global")]


def test_no_prepare_jobs_in_guidance_mode(fake_steps, monkeypatch):
    done, _, _ = fake_steps
    monkeypatch.setenv("GOTIME_SERVING_MODE", "guidance")
    prepare_jobs.tick(utc("2026-12-05 17:30"))
    assert done == [] and prepare_jobs.load_state() == {"jobs": {}}
    assert prepare_jobs.recheck_on_start() == []


def test_recheck_on_start_removes_runs_that_fail_the_gate(storage):
    """Runs on disk are checked again at scheduler start (per showcase city): a run with an empty city
    point is removed and recorded, the older full run is kept and marked passed."""
    from tests.api_support import synthetic_cams_store, synthetic_smn_store

    old, new = pd.Timestamp("2026-12-05T00:00", tz="UTC"), pd.Timestamp("2026-12-05T12:00", tz="UTC")
    synthetic_smn_store(old)
    synthetic_smn_store(new, empty=("salta", "PP", [40, 41]))  # one city, one variable, two hours
    synthetic_cams_store(old)
    with h5py.File(smn_wrf.store_path(old), "r+") as f:
        del f.attrs["quality"]  # prepared before the gate existed
    lines = prepare_jobs.recheck_on_start()
    assert [p.stem for p in prepared.runs("smn_wrf")] == ["2026120500"]
    assert any("2026120512.nc: removed (salta: PP missing in 2 hour(s), leads 40-41)" in x for x in lines)
    assert prepared.run_quality(smn_wrf.store_path(old))["status"] == "passed"  # re-checked and marked
    assert prepared.run_quality(smn_wrf.store_path(old))["cities"] == list(showcase.city_ids())
    report = prepared.quality_report("smn_wrf")
    assert report["rejected_run"]["issue_time"] == new
    assert report["rejected_run"]["problems"] == ["recheck: salta: PP missing in 2 hour(s), leads 40-41"]
    assert "cams_global 2026120500: passed" in lines


# ---------------------------------------------------------------- climate job (outside the scheduler)


def test_climate_run_within_budget_pings_its_own_check(storage, heartbeats):
    ok, reason = climate_job.run_once(
        make_command=lambda deadline: [sys.executable, "-c", "print('2 stored')"]
    )
    assert ok and reason == ""
    assert [(m, u) for m, u, _ in heartbeats] == [("GET", CLIMATE_HC)]
    state = climate_job.load_state()
    assert state["last_run"]["status"] == "succeeded" and state["next_run"].endswith("T04:00:00+00:00")


def test_climate_run_is_stopped_at_its_budget(storage, heartbeats):
    """Hard budget: a run that takes longer (CDS queue) is killed and reported; nothing else waits on it."""
    slow = lambda deadline: [sys.executable, "-c", "import time; time.sleep(30)"]  # noqa: E731
    t0 = time.monotonic()
    ok, reason = climate_job.run_once(budget=timedelta(seconds=1), make_command=slow)
    assert not ok and "time budget" in reason and time.monotonic() - t0 < 10
    assert heartbeats[-1][1] == CLIMATE_HC + "/fail" and b"time budget" in heartbeats[-1][2]
    assert climate_job.load_state()["last_run"]["status"] == "failed"


def test_climate_failure_reports_the_last_line(storage, heartbeats):
    fails = lambda deadline: [sys.executable, "-c", "raise SystemExit('climate cells failed: salta: budget')"]  # noqa: E731
    ok, reason = climate_job.run_once(make_command=fails)
    assert not ok and reason == "climate cells failed: salta: budget"


def test_climate_command_passes_a_soft_deadline():
    deadline = utc("2026-12-08 10:40")
    cmd = climate_job.command(deadline)
    assert cmd[1:] == ["-m", "gotime_data.cli", "prepare", "climate", "--deadline", deadline.isoformat()]
    assert climate_job.next_weekly(utc("2026-12-08 10:00")) == utc("2026-12-14 04:00")
    assert climate_job.next_weekly(utc("2026-12-14 03:59")) == utc("2026-12-14 04:00")
    assert climate_job.next_weekly(utc("2026-12-14 04:00")) == utc("2026-12-21 04:00")


def test_scheduler_does_not_run_climate(storage, monkeypatch):
    """The scheduler loop never touches the CDS: climate is not one of its jobs."""
    from gotime_data import climate

    monkeypatch.setattr(climate, "prepare", lambda *a, **k: pytest.fail("climate in the scheduler loop"))
    monkeypatch.setattr(prepare_jobs, "run_job", lambda job, now, state: None)
    prepare_jobs.tick(utc("2026-12-07 04:30"))  # a Monday, after 04:00


# ---------------------------------------------------------------- monitor (conditions)


def test_monitor_in_conditions_mode_probes_every_showcase_city(tmp_path, monkeypatch, pings):
    from tests.e2e.make_snapshot import NOW, OUT

    monkeypatch.setenv("GOTIME_STORAGE_ROOT", str(OUT))
    monkeypatch.setenv("GOTIME_API_KEYS_FILE", str(tmp_path / "k.json"))
    monkeypatch.setenv("GOTIME_SERVING_MODE", "conditions")
    monkeypatch.setenv(heartbeat.MONITOR, "https://hc.example/monitor")
    settings = load_settings()
    _, key = create_key(settings.keys_file, "monitor", "sandbox")
    clock = {"now": NOW}
    seen = []

    def client(**kw):
        if "base_url" not in kw:
            return FakeHttp()
        # A new app per run: its rate limiter starts full, as 15 minutes later (11 requests per run).
        c = TestClient(create_app(settings, clock=lambda: clock["now"], reload_in_background=False))
        real = c.get
        c.get = lambda url, **k: seen.append((url, k.get("params", {}).get("lat"))) or real(url, **k)
        return c

    monkeypatch.setattr(monitor.httpx, "Client", client)
    monkeypatch.setenv("GOTIME_MONITOR_KEY", key)
    assert monitor.run("http://api") == 0, pings
    assert seen[0] == ("/v1/ready", None)
    assert [lat for _, lat in seen[1:]] == [c["lat"] for c in showcase.cities().values()]  # all 11, in order
    assert pings[-1][:2] == ("GET", "https://hc.example/monitor")
    clock["now"] = NOW + timedelta(hours=10)  # SMN 20 h old: degraded, still ready
    assert monitor.run("http://api") == 1
    assert pings[-1][1].endswith("/fail") and b"buenos_aires: smn_wrf degraded" in pings[-1][2]


def test_monitor_names_the_failing_city():
    data = {
        "data": {
            "sources": [
                {"source": "smn_wrf", "status": "ok", "run_quality": "passed"},
                {"source": "cams_global", "status": "unavailable", "reason": "stale"},
                {"source": "era5", "status": "unavailable", "reason": "not_prepared"},
            ]
        },
        "local_climate": {"status": "unavailable", "reason": "not_prepared"},
    }
    assert monitor.city_problems(data) == ["cams_global unavailable stale", "climate not_prepared"]
