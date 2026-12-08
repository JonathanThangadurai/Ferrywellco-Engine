"""Shared test setup: a temporary storage root and access to the saved fixtures (no network)."""

import shutil
from pathlib import Path

import pytest

from gotime_data import keys, showcase

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def offline_keys(tmp_path_factory, monkeypatch):
    """Every test runs without real keys: ~/.config/gotime/keys.env is never read and key, heartbeat and
    serving-mode variables are unset. A test that reaches a real ADS/CDS request by mistake then fails at
    once ("COPERNICUS_KEY is not set") instead of sending it."""
    monkeypatch.setattr(keys, "KEYS_FILE", tmp_path_factory.getbasetemp() / "no-keys.env")
    names = [*keys.KEY_NAMES, "HC_PING_INGEST", "HC_PING_PRECOMPUTE", "HC_PING_MONITOR"]
    names += ["HC_PING_PREPARE_SMN", "HC_PING_PREPARE_CAMS", "HC_PING_PREPARE_CLIMATE"]
    for name in [*names, "GOTIME_SERVING_MODE", "GOTIME_MONITOR_KEY"]:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def storage(tmp_path, monkeypatch):
    """Point GOTIME_STORAGE_ROOT at an empty temporary folder."""
    monkeypatch.setenv("GOTIME_STORAGE_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture
def raw_batch(storage):
    """Copy one fixture batch into the temporary raw folder and return its path."""

    def copy(source: str) -> Path:
        src = next(p for p in (FIXTURES / source).iterdir() if p.is_dir())
        dst = storage / "raw" / source / src.name
        shutil.copytree(src, dst)
        (storage / "static").mkdir(exist_ok=True)
        for f in (FIXTURES / "static").iterdir():
            shutil.copy(f, storage / "static" / f.name)
        return dst

    return copy


@pytest.fixture
def showcase_ba(monkeypatch):
    """Showcase list = Buenos Aires only, for tests whose synthetic grid covers only Buenos Aires."""
    ba = {"buenos_aires": showcase.cities()["buenos_aires"]}
    monkeypatch.setattr(showcase, "cities", lambda: dict(ba))
