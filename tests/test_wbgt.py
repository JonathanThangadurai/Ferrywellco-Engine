"""WBGT (gotime_data/wbgt.py): sun position, radiation split, missing inputs, and agreement with ECMWF's
thermofeel (test-only dependency, pinned) on synthetic cases. The differences are documented in
docs/wbgt.md; these tests keep them at that size."""

import math

import numpy as np
import pandas as pd
import pytest

from gotime_data import wbgt

thermofeel = pytest.importorskip("thermofeel")
from thermofeel import liljegren as reference  # noqa: E402


def synthetic(n=1500, seed=3):
    """Random but plausible hours: -5..45 C, 5..100 %, 850..1030 hPa, calm to strong wind, night to
    high sun, overcast to clear."""
    rng = np.random.default_rng(seed)
    t = rng.uniform(-5, 45, n)
    rh = rng.uniform(5, 100, n)
    p = rng.uniform(850, 1030, n)
    u10 = rng.uniform(0, 12, n)
    cza = rng.uniform(-0.2, 1, n)
    toa = wbgt.SOLAR_CONSTANT * np.maximum(cza, 0)
    ssrd = toa * rng.uniform(0, 0.9, n)
    solar, fdir = wbgt.split_radiation(ssrd, toa, cza)
    return t, rh, p, u10, solar, fdir, cza


# --- sun and radiation ---------------------------------------------------------------------------------


def test_sun_is_high_at_noon_in_summer_and_down_at_night_in_buenos_aires():
    lat, lon = -34.6, -58.4
    # Solar noon at 58.4 W is about 15:54 UTC (+ equation of time, about 2 min in late December).
    noon = wbgt.cos_zenith(pd.DatetimeIndex(["2026-12-21T15:52Z"]), lat, lon)[0]
    assert noon == pytest.approx(math.cos(math.radians(34.6 - 23.44)), abs=0.003)
    assert wbgt.cos_zenith(pd.DatetimeIndex(["2026-12-21T04:00Z"]), lat, lon)[0] < 0  # 01:00 local
    winter = wbgt.cos_zenith(pd.DatetimeIndex(["2026-06-21T15:58Z"]), lat, lon)[0]
    assert winter == pytest.approx(math.cos(math.radians(34.6 + 23.44)), abs=0.003)


def test_equator_at_the_equinox_has_the_sun_overhead_at_noon():
    assert wbgt.cos_zenith(pd.DatetimeIndex(["2026-03-20T12:07Z"]), 0.0, 0.0)[0] == pytest.approx(
        1, abs=0.001
    )


def test_radiation_split_erbs():
    toa = np.array([1000.0, 1000.0, 1000.0, 0.0])
    cza = np.array([0.8, 0.8, 0.8, -0.1])
    solar, fdir = wbgt.split_radiation(np.array([100.0, 500.0, 900.0, 0.0]), toa, cza)
    assert fdir[0] == pytest.approx(0.0, abs=0.05)  # overcast: almost all diffuse
    assert 0.3 < fdir[1] < 0.6  # partly cloudy (kt 0.5: Erbs diffuse fraction 0.66)
    assert solar[2] == 850  # capped at 85 % of the top of the atmosphere
    assert fdir[2] == pytest.approx(0.835, abs=0.001)  # clear: Erbs diffuse fraction 0.165
    assert fdir[3] == 0 and solar[3] == 0  # night


# --- agreement with thermofeel -------------------------------------------------------------------------


def test_same_energy_balance_as_thermofeel_when_the_latent_heat_is_taken_the_same_way(monkeypatch):
    """The only difference in the instrument models is the latent heat of vaporisation (docs/wbgt.md):
    with the reference code's expression the two agree to the iteration tolerance."""
    t, rh, p, u10, solar, fdir, cza = synthetic()
    monkeypatch.setattr(wbgt, "latent_heat", lambda tk: (313.15 - tk) / 30 * (-71100.0) + 2.4073e6)
    u2 = wbgt.wind_2m(u10)
    ours = wbgt.wbgt_core(t, rh, p, u2, solar, fdir, cza)
    ref = reference.wbgt(t + 273.15, rh, p, u2, solar, fdir, cza) - 273.15
    assert np.abs(ours - ref).max() < 0.03


def test_documented_difference_to_thermofeel_core():
    """Our latent heat falls with temperature as water's does (2.50 MJ/kg at 0 C, 2.41 at 40 C), which
    cools the wick a little more: WBGT about 0.1 C lower, at most about 0.3 C, none at 40 C."""
    t, rh, p, u10, solar, fdir, cza = synthetic()
    u2 = wbgt.wind_2m(u10)
    d = wbgt.wbgt_core(t, rh, p, u2, solar, fdir, cza) - (
        reference.wbgt(t + 273.15, rh, p, u2, solar, fdir, cza) - 273.15
    )
    assert -0.15 < d.mean() < 0 and np.abs(d).max() < 0.4
    assert wbgt.latent_heat(273.15) == pytest.approx(2.50e6, rel=0.002)
    assert wbgt.latent_heat(313.15) == pytest.approx(2.4073e6)


def test_documented_difference_to_thermofeel_end_to_end():
    """With each side's own 10 m -> 2 m wind (ours FAO-56 log profile with a 0.5 m/s floor; thermofeel's
    default stability-dependent profile with its 0.62 m/s floor at 10 m)."""
    t, rh, p, u10, solar, fdir, cza = synthetic()
    ours = wbgt.wbgt_core(t, rh, p, wbgt.wind_2m(u10), solar, fdir, cza)
    ref = thermofeel.calculate_wbgt_liljegren(t + 273.15, rh, p, u10, solar, fdir, cza) - 273.15
    d = ours - ref
    assert np.isfinite(d).all()
    assert abs(d.mean()) < 0.2 and np.quantile(np.abs(d), 0.95) < 0.4 and np.abs(d).max() < 1.0


# --- behaviour -------------------------------------------------------------------------------------------


def test_more_sun_and_more_humidity_give_a_higher_wbgt():
    base = dict(t_c=30.0, rh_pct=40.0, p_hpa=1013.0, u2=1.5, fdir=0.7, cza=0.9)
    low = wbgt.wbgt_core(solar=200.0, **base)
    high = wbgt.wbgt_core(solar=900.0, **base)
    assert high > low
    assert wbgt.wbgt_core(**{**base, "rh_pct": 80.0}, solar=900.0) > high


def test_at_night_wbgt_lies_between_the_dew_point_and_the_air_temperature():
    value = wbgt.wbgt_core(25.0, 50.0, 1013.0, 1.0, 0.0, 0.0, -0.3)
    assert 13.9 < value < 25.0  # dew point of 25 C at 50 % is 13.9 C


def hours_table(**override):
    index = pd.date_range("2026-12-10T12:00Z", periods=4, freq="h")
    data = {
        "t2m_c": [28.0, 30.0, 31.0, 31.0],
        "rh2m_pct": [50.0, 45.0, 40.0, 40.0],
        "wind10m_ms": [3.0, 3.0, 2.0, 2.0],
        "ssrd_wm2": [700.0, 850.0, 900.0, 900.0],
        "psfc_hpa": [1012.0, 1012.0, 1011.0, 1011.0],
    }
    data.update(override)
    return pd.DataFrame(data, index=index)


@pytest.mark.parametrize("column", ["t2m_c", "rh2m_pct", "wind10m_ms", "ssrd_wm2"])
def test_a_missing_input_gives_a_missing_wbgt_never_zero(column):
    table = hours_table(**{column: [28.0, np.nan, 31.0, 31.0]} if column == "t2m_c" else {})
    if column != "t2m_c":
        table[column] = table[column].where(table.index != table.index[1])
    values, method = wbgt.hourly_wbgt(table, -34.6, -58.4)
    assert np.isnan(values.iloc[1])
    assert values.drop(values.index[1]).notna().all() and (values.dropna() > 0).all()
    assert "1013.25" not in method


def test_missing_pressure_uses_the_standard_pressure_and_the_method_says_so():
    table = hours_table(psfc_hpa=[np.nan] * 4)
    values, method = wbgt.hourly_wbgt(table, -34.6, -58.4)
    assert values.notna().all()
    assert method.endswith("pressure 1013.25 hPa (surface pressure missing)")
    with_pressure, method2 = wbgt.hourly_wbgt(hours_table(psfc_hpa=[1013.25] * 4), -34.6, -58.4)
    assert (values == with_pressure).all() and "missing" not in method2


def test_an_absent_pressure_column_is_the_same_as_a_missing_pressure():
    values, method = wbgt.hourly_wbgt(hours_table().drop(columns="psfc_hpa"), -34.6, -58.4)
    assert values.notna().all() and "1013.25 hPa" in method


def test_calm_forecast_wind_is_raised_to_the_fao56_floor():
    assert wbgt.wind_2m(np.array([0.0, 0.5, 4.0, np.nan])).tolist()[:3] == pytest.approx(
        [0.5, 0.5, 2.992], abs=0.01
    )
    assert np.isnan(wbgt.wind_2m(np.array([np.nan]))[0])
