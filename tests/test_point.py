"""Point lookup with every source replaced by a stub (no network): fallback, statuses, table."""

import pandas as pd
import pytest

from gotime_data import point
from gotime_data.config import locations, only_location
from gotime_data.schema import Batch
from gotime_data.sources import cams_global, ecmwf, smn_wrf
from gotime_data.sources._common import rows

NOW = pd.Timestamp("2026-12-05T12:00", tz="UTC")
HOURS = pd.date_range(NOW - pd.Timedelta(hours=24), NOW + pd.Timedelta(hours=48), freq="h")


def batch(source: str, variables: dict[str, float]) -> Batch:
    issue = NOW - pd.Timedelta(hours=30)
    frames = [
        rows("point", var, pd.Series(value, index=HOURS), "ok", source, "forecast", issue)
        for var, value in variables.items()
    ]
    return Batch(pd.concat(frames, ignore_index=True))


def test_default_time_zone():
    assert point.default_tz(-34.6, -58.38) == "America/Argentina/Buenos_Aires"
    assert point.default_tz(52.37, 4.90) == "UTC"


def test_bad_coordinates_are_refused():
    with pytest.raises(ValueError):
        point.lookup(123.0, 0.0)


def test_only_location_is_temporary():
    before = set(locations())
    with only_location("point", point.ad_hoc_location(-34.6, -58.38, "UTC")):
        assert set(locations()) == {"point"}
    assert set(locations()) == before


@pytest.fixture
def stubs(storage, monkeypatch):
    """Every source stubbed; empty storage root, so no prepared CAMS store exists (live CAMS stub answers)."""

    def smn_fails(*a, **k):
        raise smn_wrf.NotPrepared("not prepared: run `gotime-data prepare smn_wrf`")

    monkeypatch.setattr(smn_wrf, "read_point", smn_fails)
    monkeypatch.setattr(ecmwf, "fetch", lambda *a, **k: "raw")
    monkeypatch.setattr(ecmwf, "to_points", lambda raw: batch("ecmwf_ifs", {"t2m_c": 21.0, "rh2m_pct": 55.0}))
    monkeypatch.setattr(cams_global, "fetch", lambda *a, **k: "raw")
    air = {"pm25_ugm3": 12.0, "pm10_ugm3": 20.0, "no2_ugm3": 30.0, "o3_ugm3": 80.0}
    monkeypatch.setattr(cams_global, "to_points", lambda raw: batch("cams_global", air))


def test_ecmwf_takes_over_when_smn_fails(stubs):
    result = point.lookup(-34.6, -58.38, hours=24, openaq=False, local_climate=False, now=NOW)
    assert result.sources["smn_wrf"].startswith("not prepared")
    assert result.sources["ecmwf_ifs"] == "ok" and result.sources["cams_global"] == "ok"
    assert "validation" not in result.sources
    table = result.table()
    assert len(table) == 24 and table["t2m_c"].eq(21.0).all() and table["o3_ugm3"].eq(80.0).all()
    assert str(table.index.tz) == "America/Argentina/Buenos_Aires"


def test_daily_air_uses_who_averaging_periods(stubs):
    result = point.lookup(-34.6, -58.38, hours=24, openaq=False, local_climate=False, now=NOW)
    assert {"pm25_ugm3_max_mean24h", "o3_ugm3_max_mean8h"} <= set(result.daily.columns)
    assert result.daily["pm25_ugm3_max_mean24h"].dropna().eq(12.0).all()


def test_smn_answers_and_ecmwf_is_skipped(stubs, monkeypatch):
    weather = {"t2m_c": 25.0, "rh2m_pct": 50.0, "wind10m_ms": 3.0}
    monkeypatch.setattr(smn_wrf, "read_point", lambda *a, **k: batch("smn_wrf", weather))
    result = point.lookup(-34.6, -58.38, hours=24, openaq=False, local_climate=False, now=NOW)
    assert result.sources["smn_wrf"] == "ok" and result.sources["ecmwf_ifs"].startswith("skipped")
    assert result.table()["t2m_c"].eq(25.0).all()


def test_cams_store_is_used_when_prepared(stubs, monkeypatch):
    air = {"pm25_ugm3": 7.0, "pm10_ugm3": 9.0, "no2_ugm3": 10.0, "o3_ugm3": 60.0}
    monkeypatch.setattr(cams_global, "read_point", lambda *a, **k: batch("cams_global", air))
    monkeypatch.setattr(cams_global, "fetch", lambda *a, **k: pytest.fail("no live CAMS request expected"))
    result = point.lookup(-34.6, -58.38, hours=24, openaq=False, local_climate=False, now=NOW)
    assert result.sources["cams_global"] == "ok" and "cams_global_store" not in result.sources
    assert result.table()["pm25_ugm3"].eq(7.0).all()


def test_cams_falls_back_to_a_live_request_when_not_prepared(stubs):
    result = point.lookup(-34.6, -58.38, hours=24, openaq=False, local_climate=False, now=NOW)
    assert result.sources["cams_global_store"].startswith("not prepared")
    assert result.sources["cams_global"] == "ok"  # the live (stubbed) request
