# WBGT: wet bulb globe temperature from forecast weather

Code: `gotime_data/wbgt.py` (own implementation). Tests: `tests/test_wbgt.py`. Served as hourly `wbgt_c` in
`GET /v1/conditions` (API 0.5.0) and used by the route lookup (`gotime_data/route.py`).

**What it is.** WBGT (deg C) is the standard index of the environmental heat load outdoors. It combines air
temperature, humidity, wind and sunshine as a black globe and a naturally ventilated wet wick would feel
them:

    WBGT = 0.7 * natural wet bulb + 0.2 * black globe + 0.1 * air temperature

Here it is computed from the forecast for a place and hour. It is an **estimate of the environmental heat
load**, not a personal measure: what it means for a person depends on effort, clothing, acclimatisation and
the person, which belong to the health engine. No thresholds or verdicts are attached in this layer.

## Method

Liljegren, J.C., Carhart, R.A., Lawday, P., Tschopp, S., Sharp, R. (2008): *Modeling the wet bulb globe
temperature using standard meteorological measurements.* J. Occup. Environ. Hyg. 5(10), 645-655.

The globe (5.08 cm, emissivity 0.95, albedo 0.05) and the wick (7 mm x 25.4 mm, emissivity 0.95, albedo 0.4)
are each solved from their steady-state energy balance by fixed-point iteration (tolerance 0.01 K, at most
500 steps; a case that does not settle gives null). Ground: emissivity 0.999, albedo 0.45, at air
temperature. Air properties (viscosity, conductivity, vapour diffusivity), the heat transfer correlations
(sphere and cylinder in cross flow), the clear-sky emissivity and the vapour pressure (Buck 1981, x1.004)
follow the paper.

| Input | From | Choice |
|---|---|---|
| `t2m_c`, `rh2m_pct` | SMN WRF, at the hour | RH above 100 is capped (as on read) |
| 2 m wind | `wind10m_ms` (SMN, calibrated) | **FAO-56 logarithmic profile** over short grass: u2 = u10 x 4.87 / ln(67.8 x 10 - 5.42) = 0.748 x u10, **at least 0.5 m/s** (FAO-56's floor). Neutral profile, no stability correction. The floor matters: SMN forecasts 0.0 m/s in some hours (17 of 62 hours in Mendoza on 8 Dec 2026), and a still globe in full sun would read up to 5 C higher than any measurement shows. |
| Global radiation | `ssrd_wm2`, mean over [H, H+1) | Capped at 85 % of the top-of-atmosphere radiation (Liljegren). |
| Sun | time and place | Solar zenith angle at the **middle of the hour** the radiation covers (H + 30 min); declination and equation of time from Spencer (1971). Sun below 89.5 deg zenith: no direct beam. |
| Direct / diffuse | `ssrd_wm2`, sun | **Erbs et al. (1982)** diffuse fraction from the clearness index kt = ssrd / top-of-atmosphere; direct fraction at most 0.9. |
| Pressure | `psfc_hpa` (SMN `PSFC`) | When missing, **1013.25 hPa**; `methods.wbgt_c` then ends with "pressure 1013.25 hPa (surface pressure missing)". |

Any other missing input (temperature, humidity, wind, radiation) gives `wbgt_c: null`, never 0. The last
hour of an SMN run (run + 72 h) has no radiation for the hour after it, so its WBGT is null.

Times: the weather values are instant values at hour H; the radiation is the mean over H..H+1. WBGT at H
uses both, so it describes the start of that hour with the hour's sunshine.

## Check against ECMWF thermofeel

`thermofeel` 2.3.0 (`calculate_wbgt_liljegren`, the method KNMI runs operationally) is a **test-only**
dependency (pinned in the `dev` group). Synthetic cases (-5..45 C, 5..100 %, 850..1030 hPa, calm to 12 m/s,
night to high sun, overcast to clear; `tests/test_wbgt.py`):

| Comparison | Mean difference (ours - thermofeel) | 95 % within | Max |
|---|---|---|---|
| Same 2 m wind, same radiation split; latent heat as in thermofeel | 0.00 C | 0.01 C | 0.02 C |
| Same 2 m wind, same radiation split (our latent heat) | -0.08 C | 0.20 C | 0.30 C |
| End to end, each with its own wind profile (thermofeel default) | -0.12 C | 0.28 C | 0.67 C |

The two differences, both deliberate:

1. **Latent heat of vaporisation.** thermofeel (like the original reference code) uses
   `(313.15 - T) / 30 * (-71100) + 2.4073e6` J/kg, which *falls* towards lower temperature (2.31 MJ/kg at
   0 C). Water's latent heat rises towards lower temperature (2.50 MJ/kg at 0 C, 2.41 at 40 C), so we use
   `(T - 313.15) / 30 * (-71100) + 2.4073e6`. Both agree at 40 C. Ours cools the wick a little more: WBGT
   about 0.1 C lower on average, at most 0.3 C, least in the hot cases where WBGT matters most (above
   30 C: mean -0.04 C, max 0.18 C). With thermofeel's expression swapped in, the two implementations agree
   to the iteration tolerance (test `test_same_energy_balance_as_thermofeel_...`).
2. **10 m to 2 m wind.** thermofeel's default is a stability-dependent power law with a 0.62 m/s floor at
   10 m; we use the neutral FAO-56 log profile with a 0.5 m/s floor at 2 m. This adds up to about 0.4 C
   in the end-to-end comparison.

## Limits

- Grid weather (SMN 4 km): a street canyon, a park or a hot car park differs from the grid cell.
- No cloud field: the radiation split comes from the clearness index alone.
- Ground at air temperature: over hot asphalt in sun the real globe temperature is higher.
- SMN calibrates T2 and wind speed against stations; humidity, radiation and pressure are raw model output.
