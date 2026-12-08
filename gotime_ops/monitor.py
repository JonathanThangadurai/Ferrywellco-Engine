"""Synthetic monitoring: call the API like a partner would, every 15 minutes, and ping HC_PING_MONITOR.

What it checks follows the serving mode (GOTIME_SERVING_MODE / config/serving.yaml, as in the API):
  always              /v1/ready is 200
  guidance or both    /v1/coverage lists a location with a date; one sandbox /v1/guidance answers 200
  conditions or both  GET /v1/conditions for every showcase city (config/showcase_cities.yaml), one
                      after another with hours=1: 200, SMN WRF and CAMS global "ok" (fresh, not degraded
                      or unavailable), run quality passed, no rejected newer run, local climate cached
Uses a dedicated monitor key (GOTIME_MONITOR_KEY, a sandbox key; never logged). Logs latency and data
age per source as a metrics line.
"""

import logging
import os
import time

import httpx

from gotime_api.settings import load_settings
from gotime_data import showcase

from .heartbeat import MONITOR, ping

log = logging.getLogger(__name__)


class Failed(Exception):
    """One check failed; the message is the heartbeat reason."""


def _code(r) -> str:
    try:
        return r.json().get("code", "")
    except ValueError:
        return ""


def check_guidance(http: httpx.Client, headers: dict) -> dict:
    cov = http.get("/v1/coverage", headers=headers)
    if cov.status_code != 200:
        raise Failed(f"/v1/coverage {cov.status_code} {_code(cov)}")
    loc = cov.json()["locations"][0]
    body = {
        "location": {"lat": loc["lat"], "lon": loc["lon"]},
        "date": loc["dates_available"][0],
        "earliest_start": "00:00",
        "latest_start": "22:00",
        "activity_type": "walk",
        "duration_min": 30,
    }
    t0 = time.perf_counter()
    g = http.post("/v1/guidance", json=body, headers=headers)
    latency_ms = round((time.perf_counter() - t0) * 1000, 1)
    if g.status_code != 200:
        raise Failed(f"/v1/guidance {g.status_code} {_code(g)}")
    data = g.json()
    if data["mode"] != "sandbox":
        raise Failed("monitor key is not a sandbox key")
    return {
        "guidance_latency_ms": latency_ms,
        "data_status": data["data"]["status"],
        "data_age_h": {s["source"]: s["forecast_age_h"] for s in data["data"]["sources"]},
        "snapshot_id": data["snapshot_id"],
    }


def city_problems(data: dict) -> list[str]:
    """What is wrong in one /v1/conditions answer: forecast sources not ok, not gated or with a rejected
    newer run, and the local climate."""
    sources = {s["source"]: s for s in data["data"]["sources"]}
    problems = []
    for name in ("smn_wrf", "cams_global"):
        s = sources.get(name, {"status": "missing"})
        if s["status"] != "ok":
            problems.append(f"{name} {s['status']} {s.get('reason', '')}".strip())
        elif s.get("run_quality") != "passed":
            problems.append(f"{name} run quality {s.get('run_quality')}")
        if "rejected_run" in s:
            problems.append(f"{name} newer run rejected")
    if data["local_climate"]["status"] != "ok":
        problems.append(f"climate {data['local_climate'].get('reason', 'unavailable')}")
    return problems


def check_conditions(http: httpx.Client, headers: dict) -> dict:
    """GET /v1/conditions for every showcase city, one after another (1 hour each, light): 200, both
    forecast sources ok and gated, no rejected newer run, local climate cached."""
    failed, ages, slowest = [], {}, 0.0
    for cid, city in showcase.cities().items():
        t0 = time.perf_counter()
        params = {"lat": city["lat"], "lon": city["lon"], "hours": 1}
        r = http.get("/v1/conditions", params=params, headers=headers)
        slowest = max(slowest, (time.perf_counter() - t0) * 1000)
        if r.status_code != 200:
            raise Failed(f"/v1/conditions {cid}: {r.status_code} {_code(r)}")
        data = r.json()
        if problems := city_problems(data):
            failed.append(f"{cid}: {', '.join(problems)}")
        for s in data["data"]["sources"]:
            if "forecast_age_h" in s:
                ages[s["source"]] = max(ages.get(s["source"], 0), s["forecast_age_h"])
    if failed:
        raise Failed("/v1/conditions: " + "; ".join(failed))
    return {
        "conditions_cities": len(showcase.cities()),
        "conditions_slowest_ms": round(slowest, 1),
        "conditions_age_h": ages,
    }


def check_once(base_url: str, key: str, serving_mode: str = "guidance") -> tuple[bool, str, dict]:
    """(ok, reason, metrics). Never raises."""
    headers = {"Authorization": f"Bearer {key}"}
    metrics = {"serving_mode": serving_mode}
    try:
        with httpx.Client(base_url=base_url, timeout=10) as http:
            r = http.get("/v1/ready")
            if r.status_code != 200:
                raise Failed(f"/v1/ready {r.status_code} {_code(r)}")
            if serving_mode in ("guidance", "both"):
                metrics |= check_guidance(http, headers)
            if serving_mode in ("conditions", "both"):
                metrics |= check_conditions(http, headers)
            return True, "", metrics
    except Failed as e:
        return False, str(e), {}
    except (httpx.HTTPError, ValueError, KeyError, IndexError) as e:
        return False, f"monitor request failed: {type(e).__name__}", {}


def run(base_url: str | None = None, every_s: float = 0) -> int:
    """One check (every_s = 0) or a loop. Pings HC_PING_MONITOR on success, /fail with a reason otherwise."""
    base_url = base_url or os.environ.get("GOTIME_MONITOR_URL", "http://api:8000")
    serving_mode = load_settings().serving_mode
    while True:
        key = os.environ.get("GOTIME_MONITOR_KEY")
        if not key:
            ok, reason, metrics = False, "GOTIME_MONITOR_KEY is not set", {}
        else:
            ok, reason, metrics = check_once(base_url, key, serving_mode)
        if ok:
            log.info("monitor ok", extra={"fields": {"metrics": metrics}})
        else:
            log.error("monitor failed: %s", reason)
        ping(MONITOR, ok, reason)
        if not every_s:
            return 0 if ok else 1
        time.sleep(every_s)
