"""Wet bulb globe temperature (WBGT) outdoors, from forecast weather: Liljegren et al. (2008).

WBGT combines air temperature, humidity, wind and sunshine into one number (deg C):

    WBGT = 0.7 * natural wet bulb + 0.2 * black globe + 0.1 * air temperature

It is an estimate of the environmental heat load at a place and hour, not a measure of how a person
feels or reacts (that depends on clothing, effort and the person). docs/wbgt.md has the method, the
choices below and the comparison with ECMWF's thermofeel.

Liljegren, J.C., Carhart, R.A., Lawday, P., Tschopp, S., Sharp, R. (2008): Modeling the wet bulb globe
temperature using standard meteorological measurements. J. Occup. Environ. Hyg. 5(10), 645-655.
The globe and the wet wick are each solved from their energy balance (fixed-point iteration).

Inputs and the choices made here (each stated in docs/wbgt.md):
  t2m_c, rh2m_pct   2 m air temperature and relative humidity
  wind10m_ms        10 m wind, brought to 2 m with the FAO-56 logarithmic profile (u2 = 0.748 * u10),
                    at least 0.5 m/s (FAO-56's floor: there is always some air movement; a forecast of
                    0 m/s in full sun would otherwise give a globe temperature no instrument shows)
  ssrd_wm2          mean global radiation over the hour [H, H+1); the solar zenith angle is taken at the
                    middle of that hour (H + 30 min). Split into direct and diffuse with Erbs et al. (1982)
  psfc_hpa          surface pressure; when missing, 1013.25 hPa and the method says so
Any other missing input gives a missing WBGT (NaN, null in the API), never 0.
"""

import math

import numpy as np
import pandas as pd

# Physical constants and instrument sizes (Liljegren et al. 2008)
STEFAN_BOLTZMANN = 5.6696e-8  # W m-2 K-4
CP = 1003.5  # J kg-1 K-1, specific heat of dry air
M_AIR = 28.97  # g/mol
M_H2O = 18.015  # g/mol
R_AIR = 8314.34 / M_AIR  # J kg-1 K-1
PRANDTL = CP / (CP + 1.25 * R_AIR)
PSYCHRO = CP * M_AIR / M_H2O  # J kg-1 K-1
GLOBE_D, GLOBE_EMIS, GLOBE_ALB = 0.0508, 0.95, 0.05  # 2-inch black globe
WICK_D, WICK_L, WICK_EMIS, WICK_ALB = 0.007, 0.0254, 0.95, 0.4  # natural wet bulb wick
SFC_EMIS, SFC_ALB = 0.999, 0.45  # ground under the instruments
MIN_SPEED = 0.13  # m/s at 2 m: still air still has some free convection
SOLAR_CONSTANT = 1367.0  # W/m2
CZA_MIN = 0.00873  # cos(89.5 deg): sun below this counts as down (no direct beam)
MAX_CLEARNESS = 0.85  # global radiation is capped at 85 % of the top of the atmosphere (Liljegren)
TOLERANCE_K = 0.01
MAX_ITER = 500

FAO56_WIND_2M = 4.87 / math.log(67.8 * 10 - 5.42)  # 0.748: 10 m -> 2 m over short grass (FAO-56 eq. 47)
MIN_WIND_2M = 0.5  # m/s, FAO-56's lower limit for the 2 m wind
STANDARD_PRESSURE_HPA = 1013.25
METHOD = (
    "Liljegren et al. (2008); wind 10 m->2 m FAO-56 log profile, at least 0.5 m/s; "
    "direct/diffuse Erbs et al. (1982)"
)


# --- sun ---------------------------------------------------------------------------------------------


def cos_zenith(times_utc, lat: float, lon: float) -> np.ndarray:
    """Cosine of the solar zenith angle at UTC times (negative: sun below the horizon).

    Solar declination and equation of time from Spencer's (1971) Fourier series (as in the NOAA
    solar calculator notes); accurate to a few tenths of a degree, far below what matters here.
    """
    t = pd.DatetimeIndex(pd.to_datetime(times_utc, utc=True))
    hours = (t.hour + t.minute / 60 + t.second / 3600).to_numpy(dtype=float)
    g = 2 * np.pi / 365 * (t.day_of_year.to_numpy() - 1 + (hours - 12) / 24)
    decl = (
        0.006918
        - 0.399912 * np.cos(g)
        + 0.070257 * np.sin(g)
        - 0.006758 * np.cos(2 * g)
        + 0.000907 * np.sin(2 * g)
        - 0.002697 * np.cos(3 * g)
        + 0.00148 * np.sin(3 * g)
    )
    eqtime_min = 229.18 * (
        0.000075
        + 0.001868 * np.cos(g)
        - 0.032077 * np.sin(g)
        - 0.014615 * np.cos(2 * g)
        - 0.040849 * np.sin(2 * g)
    )
    solar_time_min = hours * 60 + eqtime_min + 4 * lon
    hour_angle = np.radians(solar_time_min / 4 - 180)
    phi = math.radians(lat)
    return np.sin(phi) * np.sin(decl) + np.cos(phi) * np.cos(decl) * np.cos(hour_angle)


def top_of_atmosphere(times_utc, cza) -> np.ndarray:
    """Radiation on a horizontal surface at the top of the atmosphere (W/m2), with the earth-sun distance."""
    doy = pd.DatetimeIndex(pd.to_datetime(times_utc, utc=True)).day_of_year.to_numpy()
    return SOLAR_CONSTANT * (1 + 0.033 * np.cos(2 * np.pi * doy / 365)) * np.maximum(cza, 0)


def split_radiation(ssrd, toa, cza) -> tuple[np.ndarray, np.ndarray]:
    """(global radiation used, direct fraction). Erbs et al. (1982) diffuse fraction from the clearness
    index kt = ssrd / top of atmosphere; global radiation capped at MAX_CLEARNESS * toa; no direct beam
    with the sun below CZA_MIN (all of it diffuse then)."""
    ssrd, toa, cza = (np.asarray(a, dtype=float) for a in (ssrd, toa, cza))
    up = cza >= CZA_MIN
    solar = np.where(up, np.minimum(ssrd, MAX_CLEARNESS * toa), ssrd)
    kt = np.where(up, solar / np.where(up, toa, 1.0), 0.0)
    diffuse = np.where(
        kt <= 0.22,
        1 - 0.09 * kt,
        np.where(kt <= 0.80, 0.9511 - 0.1604 * kt + 4.388 * kt**2 - 16.638 * kt**3 + 12.336 * kt**4, 0.165),
    )
    fdir = np.where(up & (solar > 0), np.clip(1 - diffuse, 0, 0.9), 0.0)
    return solar, fdir


# --- air properties (all temperatures in K, pressures in hPa) ----------------------------------------


def saturation_vapour_pressure(tk):
    """hPa over water, Buck (1981) with the enhancement factor 1.004."""
    return 1.004 * 6.1121 * np.exp(17.502 * (tk - 273.15) / (tk - 32.18))


def dew_point(e_hpa):
    z = np.log(e_hpa / (6.1121 * 1.004))
    return 273.15 + 240.97 * z / (17.502 - z)


def viscosity(tk):
    """Dynamic viscosity of air, kg m-1 s-1 (Chapman-Enskog with Lennard-Jones parameters for air)."""
    omega = (tk / 97.0 - 2.9) / 0.4 * (-0.034) + 1.048
    return 2.6693e-6 * np.sqrt(M_AIR * tk) / (3.617**2 * omega)


def conductivity(tk):
    """Thermal conductivity of air, W m-1 K-1 (Eucken)."""
    return (CP + 1.25 * R_AIR) * viscosity(tk)


def diffusivity(tk, p_hpa):
    """Diffusivity of water vapour in air, m2/s (Bird, Stewart and Lightfoot)."""
    t_crit = 132.0 * 647.3
    scale = (36.4 * 218.0) ** (1 / 3) * t_crit ** (5 / 12) * math.sqrt(1 / M_AIR + 1 / M_H2O)
    return 3.640e-4 * (tk / math.sqrt(t_crit)) ** 2.334 * scale / (p_hpa / 1013.25) * 1e-4


def latent_heat(tk):
    """Heat of vaporisation of water, J/kg (linear around 40 deg C)."""
    return (tk - 313.15) / 30 * (-71100.0) + 2.4073e6


def atmosphere_emissivity(tk, rh):
    """Clear-sky emissivity from the vapour pressure (hPa); rh as a fraction."""
    return 0.575 * (rh * saturation_vapour_pressure(tk)) ** (1 / 7)


def density(tk, p_hpa):
    return p_hpa * 100 / (R_AIR * tk)


def h_sphere(tk, p_hpa, u2):
    """Convective heat transfer of the globe, W m-2 K-1 (sphere in cross flow)."""
    re = np.maximum(u2, MIN_SPEED) * density(tk, p_hpa) * GLOBE_D / viscosity(tk)
    return (2.0 + 0.6 * np.sqrt(re) * PRANDTL**0.3333) * conductivity(tk) / GLOBE_D


def h_cylinder(tk, p_hpa, u2):
    """Convective heat transfer of the wick, W m-2 K-1 (cylinder in cross flow)."""
    re = np.maximum(u2, MIN_SPEED) * density(tk, p_hpa) * WICK_D / viscosity(tk)
    return 0.281 * re**0.6 * PRANDTL**0.44 * conductivity(tk) / WICK_D


# --- the two instruments -----------------------------------------------------------------------------


def _iterate(step, start):
    """Fixed point of step(T) from start, relaxed (0.9 old + 0.1 new) for stability; NaN where it does
    not settle within MAX_ITER."""
    t = start.copy()
    done = ~np.isfinite(t)
    for _ in range(MAX_ITER):
        new = step(t)
        settled = np.abs(new - t) < TOLERANCE_K
        t = np.where(done, t, np.where(settled, new, 0.9 * t + 0.1 * new))
        done |= settled | ~np.isfinite(new)
        if done.all():
            break
    return np.where(done, t, np.nan)


def globe_temperature(ta, rh, p, u2, solar, fdir, cza):
    """Black globe temperature (K): absorbed sun and sky/ground radiation = emitted + convective loss."""
    eps_a = atmosphere_emissivity(ta, rh)
    cza_safe = np.where(cza >= CZA_MIN, cza, 1.0)
    sun = solar / (2 * STEFAN_BOLTZMANN * GLOBE_EMIS) * (1 - GLOBE_ALB)
    sun = sun * (fdir * (1 / (2 * cza_safe) - 1) + 1 + SFC_ALB)
    long_wave = 0.5 * (eps_a * ta**4 + SFC_EMIS * ta**4)  # ground at air temperature

    def step(tg):
        h = h_sphere(0.5 * (tg + ta), p, u2)
        return np.maximum(long_wave - h / (STEFAN_BOLTZMANN * GLOBE_EMIS) * (tg - ta) + sun, 0) ** 0.25

    return _iterate(step, ta)


def natural_wet_bulb(ta, rh, p, u2, solar, fdir, cza):
    """Natural (not ventilated) wet bulb temperature (K): evaporative cooling of the wick balances the
    heat it gains from the air and from radiation."""
    e_air = rh * saturation_vapour_pressure(ta)
    eps_a = atmosphere_emissivity(ta, rh)
    cza_safe = np.where(cza >= CZA_MIN, cza, 1.0)
    tan_zenith = np.sqrt(np.maximum(1 - cza_safe**2, 0)) / cza_safe
    shape = 0.25 * WICK_D / WICK_L
    sun = (1 - WICK_ALB) * solar * ((1 - fdir) * (1 + shape) + fdir * (tan_zenith / np.pi + shape) + SFC_ALB)

    def step(tw):
        tref = 0.5 * (tw + ta)
        h = h_cylinder(tref, p, u2)
        radiation = STEFAN_BOLTZMANN * WICK_EMIS * (0.5 * (eps_a * ta**4 + SFC_EMIS * ta**4) - tw**4) + sun
        e_wick = saturation_vapour_pressure(tw)
        schmidt = viscosity(tref) / (density(tref, p) * diffusivity(tref, p))
        vapour = (e_wick - e_air) / (p - e_wick) * (PRANDTL / schmidt) ** 0.56
        evaporation = latent_heat(tref) / PSYCHRO * vapour
        return ta - evaporation + radiation / h

    return _iterate(step, dew_point(e_air))


# --- public ------------------------------------------------------------------------------------------


def wind_2m(wind10m_ms):
    """10 m wind to 2 m: FAO-56 logarithmic profile over short grass (u2 = 0.748 * u10), at least
    MIN_WIND_2M. NaN stays NaN."""
    u2 = np.asarray(wind10m_ms, dtype=float) * FAO56_WIND_2M
    return np.where(np.isnan(u2), np.nan, np.maximum(u2, MIN_WIND_2M))


def wbgt_core(t_c, rh_pct, p_hpa, u2, solar, fdir, cza) -> np.ndarray:
    """WBGT (deg C) from the inputs at instrument level: 2 m wind, global radiation already capped,
    direct fraction and cos(zenith). NaN where an input is missing."""
    ta = np.asarray(t_c, dtype=float) + 273.15
    rh = np.clip(np.asarray(rh_pct, dtype=float), 0, 100) / 100
    args = [np.broadcast_to(np.asarray(a, dtype=float), ta.shape) for a in (p_hpa, u2, solar, fdir, cza)]
    ok = np.isfinite(ta) & np.isfinite(rh) & np.all([np.isfinite(a) for a in args], axis=0) & (rh > 0)
    ta_, rh_ = np.where(ok, ta, 293.15), np.where(ok, rh, 0.5)
    p, u2, solar, fdir, cza = (np.where(ok, a, d) for a, d in zip(args, (1013.25, 1, 0, 0, 0), strict=True))
    tg = globe_temperature(ta_, rh_, p, u2, solar, fdir, cza)
    tw = natural_wet_bulb(ta_, rh_, p, u2, solar, fdir, cza)
    out = 0.7 * tw + 0.2 * tg + 0.1 * ta_ - 273.15
    return np.where(ok, out, np.nan)


def hourly_wbgt(table: pd.DataFrame, lat: float, lon: float) -> tuple[pd.Series, str]:
    """WBGT (deg C, 1 decimal) per row of an hourly table (index: hour start, tz-aware; columns t2m_c,
    rh2m_pct, wind10m_ms, ssrd_wm2 and optionally psfc_hpa) and the method text.

    ssrd_wm2 at hour H is the mean over [H, H+1), so the sun is placed at H + 30 min. A row with any
    weather input missing gets NaN; a missing pressure uses 1013.25 hPa (said in the method).
    """
    if table.empty:
        return pd.Series(dtype=float, index=table.index), METHOD
    col = lambda name: table[name].to_numpy(dtype=float) if name in table else np.full(len(table), np.nan)  # noqa: E731
    mid = table.index.tz_convert("UTC") + pd.Timedelta(minutes=30)
    cza = cos_zenith(mid, lat, lon)
    solar, fdir = split_radiation(col("ssrd_wm2"), top_of_atmosphere(mid, cza), cza)
    solar = np.where(np.isfinite(col("ssrd_wm2")), solar, np.nan)
    pressure = col("psfc_hpa")
    fallback = ~np.isfinite(pressure)
    pressure = np.where(fallback, STANDARD_PRESSURE_HPA, pressure)
    values = wbgt_core(col("t2m_c"), col("rh2m_pct"), pressure, wind_2m(col("wind10m_ms")), solar, fdir, cza)
    used_fallback = (fallback & np.isfinite(values)).any()  # only hours that got a WBGT count
    method = METHOD + ("; pressure 1013.25 hPa (surface pressure missing)" if used_fallback else "")
    return pd.Series(values, index=table.index).round(1), method
