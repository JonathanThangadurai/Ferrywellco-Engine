"""deploy/release.sh --check-env: names only, never values (bash, no docker needed)."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "release.sh"
SECRET = "s3cr3t-value-never-printed"
CONDITIONS = {
    "GOTIME_SERVING_MODE": "conditions",
    "COPERNICUS_KEY": SECRET,
    "ADS_URL": "https://ads.example/api",
    "CDS_URL": "https://cds.example/api",
}


def check(tmp_path, env: dict, services="api scheduler climate") -> subprocess.CompletedProcess:
    (tmp_path / "gotime.env").write_text("".join(f"{k}={v}\n" for k, v in env.items()) + "# A_COMMENT=x\n")
    run_env = {k: v for k, v in os.environ.items() if not k.startswith("GOTIME_")}
    run_env |= {"GOTIME_ETC": str(tmp_path), "GOTIME_RELEASE_SERVICES": services}
    return subprocess.run(
        ["bash", str(SCRIPT), "--check-env"], env=run_env, capture_output=True, text=True, timeout=30
    )


def test_conditions_env_is_complete(tmp_path):
    r = check(tmp_path, CONDITIONS)
    assert r.returncode == 0, r.stderr
    assert "env file ok (serving mode conditions)" in r.stdout
    assert "warning: HC_PING_PREPARE_SMN not set" in r.stdout  # recommended, not required
    assert SECRET not in r.stdout + r.stderr


@pytest.mark.parametrize(
    ("drop", "services", "missing"),
    [
        ("COPERNICUS_KEY", "api scheduler climate", "COPERNICUS_KEY"),
        (None, "api caddy monitor", "GOTIME_DOMAIN ACME_EMAIL GOTIME_MONITOR_KEY"),
    ],
)
def test_missing_names_are_listed(tmp_path, drop, services, missing):
    env = {k: v for k, v in CONDITIONS.items() if k != drop}
    r = check(tmp_path, env, services)
    assert r.returncode == 1 and f"not set: {missing}" in r.stderr
    assert SECRET not in r.stdout + r.stderr


def test_empty_value_counts_as_missing(tmp_path):
    r = check(tmp_path, CONDITIONS | {"ADS_URL": ""})
    assert r.returncode == 1 and "not set: ADS_URL" in r.stderr


def test_guidance_needs_the_observation_keys(tmp_path):
    r = check(tmp_path, CONDITIONS | {"GOTIME_SERVING_MODE": "guidance"})
    assert r.returncode == 1
    assert "not set: KNMI_API_KEY KNMI_EDR_API_KEY OPENAQ_API_KEY" in r.stderr


def test_unknown_serving_mode(tmp_path):
    r = check(tmp_path, CONDITIONS | {"GOTIME_SERVING_MODE": "everything"})
    assert r.returncode == 1 and "must be guidance, conditions or both" in r.stderr


def test_no_env_file(tmp_path):
    run_env = {k: v for k, v in os.environ.items() if not k.startswith("GOTIME_")}
    r = subprocess.run(
        ["bash", str(SCRIPT), "--check-env"],
        env=run_env | {"GOTIME_ETC": str(tmp_path / "nowhere")},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 1 and "gotime.env not found" in r.stderr
