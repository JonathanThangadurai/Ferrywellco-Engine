# GOTime API: partner guide (sandbox, version 0.5.0)

> **Draft.** Request and response fields are still to agree with the partner (`openapi.yaml`; open questions: partner
> integration). In the sandbox every answer is a **synthetic example, not guidance**: `mode` is
> `sandbox` and every guidance reason starts with `sandbox_`.

GOTime gives wellness guidance on when and how to be active outside. It is not a health service.

## Access

- **Base URL:** `https://<api domain>/v1` (HTTPS only).
- **Key:** one API key per partner, sent in a header. Keep it on your server; do not ship it inside a
  mobile app.
  ```
  Authorization: Bearer gt_<key_id>_<secret>
  ```
- **Mode:** a sandbox key always gets sandbox answers. Live keys come once the guidance engine is ready.
- **Rate limit:** 60 requests per minute per key, short bursts up to 20. Above that: `429` with `Retry-After`.
- **Request id:** send `X-Request-ID` (letters, digits, `-`, `_`, up to 64) to trace a call; otherwise we
  create one. It comes back in every response; quote it when you contact us.

## Privacy

- Send only what the request lists. Unknown fields are rejected, so no names, ids or e-mail addresses can
  come in by accident.
- Coordinates are rounded to 2 decimals (~1 km) as soon as they arrive. They are never logged or stored.
  You may round them yourself before sending.

## One request

```
POST /v1/guidance
Content-Type: application/json
Authorization: Bearer gt_...

{
  "location": {"lat": 52.37, "lon": 4.90},
  "date": "2026-11-19",
  "earliest_start": "07:00",
  "latest_start": "19:00",
  "activity_type": "run",
  "duration_min": 45,
  "hay_fever": "yes"
}
```

- `date`, `earliest_start` and `latest_start` are local to the place (today to today + 3). The window
  always fits the whole activity.
- `activity_type` is one of `walk`, `run`, `cycle` or `outdoor_workout`.
- `heat_adapted` and `hay_fever` are optional: `yes`, `no` or `unknown` (default).

Response (sandbox, shortened):

```json
{
  "mode": "sandbox",
  "request_id": "6c1f...",
  "snapshot_id": "20261119T00Z-a047de65",
  "location": {"id": "ecmwf0p1_n52.40_e4.90", "alias": "amsterdam", "timezone": "Europe/Amsterdam", "distance_km": 3.3},
  "date": "2026-11-19",
  "window": {"status": "found", "start": "2026-11-19T07:00:00+01:00", "end": "2026-11-19T11:00:00+01:00",
             "latest_start": "2026-11-19T10:15:00+01:00"},
  "intensity_hint": {"status": "given", "code": "as_planned"},
  "indoor_alternative": {"status": "not_suggested"},
  "reasons": [{"code": "sandbox_example", "params": {}, "source": "sandbox", "text": "Sandbox example, not guidance."}],
  "data": {
    "status": "ok",
    "sources": [{"source": "ecmwf_ifs", "required": true, "status": "ok", "issue_time": "2026-11-19T00:00:00Z", "forecast_age_h": 10.0},
                {"source": "cams_eu", "required": true, "status": "ok", "issue_time": "2026-11-19T00:00:00Z", "forecast_age_h": 10.0}],
    "attribution": ["Contains modified ECMWF open data (CC BY 4.0)",
                    "Generated using modified Copernicus Atmosphere Monitoring Service information (CC BY 4.0)"]
  }
}
```

How to read the response:
- Every optional part has an explicit `status`. Read it instead of testing for missing fields:
  - `window.status` is `found` or `none`. With `none`, nothing fits the options; that is a normal 200 answer.
  - With `found`, `start` to `end` is the suitable period, at least the activity's duration long. Start the
    activity any time from `start` to `latest_start`; it then ends by `end` (`latest_start` = `end` − duration).
    In the example, a 45-minute run can start from 07:00 until 10:15 and is finished by 11:00.
  - `intensity_hint.status` is `given` or `none`.
- Times are local, with the offset of that moment. Daylight-saving days are handled.
- `data.status` is `ok` or `degraded`. `degraded` means the forecast is older than usual, or a data check
  failed; the answer is still given.
- A reason with source `data_layer` is a note about the data, e.g. `pollen_not_assessed`: there is no
  pollen forecast for that place.
- Codes are stable; texts may change. Translate by `code`.
- `GET /v1/coverage` lists the supported places, their radius, time zone and available dates. Outside a
  radius: `422 not-covered`.

## Conditions for one point (Argentina, test)

`GET /v1/conditions` returns the data behind guidance for one point in mainland Argentina: hourly weather
and air quality, daily air means and the local climate. It is a test endpoint (draft fields).

```
GET /v1/conditions?lat=-34.6037&lon=-58.3816&hours=72
Authorization: Bearer gt_...
```

- `lat`, `lon` (required): rounded to 2 decimals on arrival, like every point. `hours` (optional): 1-72,
  default 72, counted from the current hour (the hour that contains the time of the request).
- Covered: mainland Argentina (lat -55.1 to -21.7, lon -73.6 to -53.6). Elsewhere: `422 not-covered`.
  `coverage` in each response says it per data product: weather and air quality for the whole area, the
  local climate only for the cities below.
- **Speed:** normally well under a second. Nothing is downloaded during a request.
- **Local climate** is prepared for the ERA5 cell (~25 km) of each of these cities: Buenos Aires, Cordoba,
  Rosario, Mendoza, La Plata, Mar del Plata, San Miguel de Tucuman, Salta, Neuquen, Bariloche and Ushuaia.
  Elsewhere `local_climate` is `{"status": "unavailable", "reason": "not_prepared"}`; the forecast is
  still returned.

Response (shortened):

```json
{
  "request_id": "…",
  "location": {"lat": -34.6, "lon": -58.38, "timezone": "America/Argentina/Buenos_Aires",
               "grid_points": [{"source": "smn_wrf", "lat": -34.604, "lon": -58.395, "distance_km": 1.5},
                               {"source": "cams_global", "lat": -34.8, "lon": -58.4, "distance_km": 22.3}]},
  "hourly": [{"time": "2026-12-05T17:00:00-03:00", "t2m_c": 28.9, "rh2m_pct": 17.9, "wind10m_ms": 2.4,
              "wind10m_dir_deg": 41.0, "ssrd_wm2": 406.6, "precip_mm": 0.0, "wbgt_c": 21.7, "pm25_ugm3": 4.7,
              "pm10_ugm3": 5.6, "no2_ugm3": 4.8, "o3_ugm3": 89.1}, "…"],
  "daily_air": [{"date": "2026-12-05", "pm25_ugm3_max_mean24h": 9.0, "pm10_ugm3_max_mean24h": 9.8,
                 "no2_ugm3_max_mean24h": 21.2, "o3_ugm3_max_mean8h": 92.0, "n_hours": 24, "complete": true}, "…"],
  "local_climate": {"status": "ok", "season": "Nov-Mar", "first_year": 2006, "last_year": 2025,
                    "t2m_c_daily_mean_p75": 24.9, "t2m_c_daily_mean_p90": 26.5, "t2m_c_daily_mean_p99": 29.3, "…": "…"},
  "pollen": {"status": "not_assessed"},
  "coverage": {"weather": {"source": "smn_wrf", "area": "argentina_domain"},
               "air_quality": {"source": "cams_global", "area": "argentina_domain"},
               "climate": {"source": "era5", "area": "showcase_cities"}},
  "methods": {"wbgt_c": "Liljegren et al. (2008); wind 10 m->2 m FAO-56 log profile, at least 0.5 m/s; direct/diffuse Erbs et al. (1982)"},
  "data": {"status": "ok",
           "sources": [{"source": "smn_wrf", "status": "ok", "issue_time": "2026-12-05T12:00:00Z", "forecast_age_h": 8.0,
                        "run_quality": "passed", "available_from_utc": "2026-12-05T12:00:00Z",
                        "available_until_utc": "2026-12-08T12:00:00Z"},
                       {"source": "cams_global", "status": "ok", "issue_time": "2026-12-05T00:00:00Z", "forecast_age_h": 20.0,
                        "run_quality": "passed", "available_from_utc": "2026-12-05T00:00:00Z",
                        "available_until_utc": "2026-12-10T00:00:00Z"},
                       {"source": "era5", "status": "ok"}],
           "attribution": ["Servicio Meteorologico Nacional (SMN-Arg), WRF deterministic forecast, modified (CC BY 2.5 AR)", "…"]}
}
```

- **Units are in the field names.** `ssrd_wm2` is the mean solar radiation over the hour that starts at
  `time`, and `precip_mm` is the rain in that hour; the other hourly values are at `time`.
- **Wind direction:** `wind10m_dir_deg` is the direction the wind blows FROM (0 = north, 90 = east).
- **WBGT:** `wbgt_c` is the wet bulb globe temperature (deg C) outdoors in the sun, computed from the hour's
  forecast temperature, humidity, wind, solar radiation and surface pressure (Liljegren et al. 2008;
  `methods.wbgt_c`). It is an estimate of the environmental heat load at the place, not a measure of a
  person: the same WBGT means different things for different people and efforts. It is `null` when one
  of its inputs is missing, e.g. in the last forecast hour.
- **Daily air** uses the WHO averaging periods: the highest 24-hour mean of PM2.5, PM10 and NO2 ending on
  that local date, and the maximum 8-hour mean of O3. `n_hours` says how many hours of that date the
  forecast run has; `complete` is `false` when it has fewer than the whole day (the first or last date of
  a run), so the value rests on part of the day.
- **Local climate**: percentiles of the daily mean temperature in the local warm season (Nov-Mar), so
  "warm for here" can be judged.
- **Missing values are `null`, never 0.** Each source says which hours its forecast run has
  (`available_from_utc` .. `available_until_utc`, UTC). Weather stops after the run's 72 hours, so the
  last hours can have weather `null` and air quality filled. Hours after the last hour of every source
  are left out, so `hourly` can be shorter than `hours`; they are never filled in.
- **Source status:** `ok`, `degraded` (older forecast) or `unavailable` with a `reason`: `not_prepared` or
  `stale` (our side is not up to date; retry later), `not_covered`, `error`. `data.status` is the worst one.
- **Run quality:** a forecast run is used only when it arrived complete (every hour, every variable):
  `run_quality: "passed"`. When a newer run arrived incomplete, the previous run is used and
  `rejected_run` gives its time and the problems.
- **No caching validators:** `/v1/conditions` sends no `ETag` and never answers 304; `Cache-Control` allows
  a private cache for 5 minutes.
- **Pollen** is not assessed in Argentina.
- Air quality comes from a ~40 km model grid, so it describes the area, not the street.

## Errors

Errors are `application/problem+json` (RFC 9457) with a stable `code`, and they never repeat your input.

| HTTP | code | what to do |
|---|---|---|
| 400 / 422 | `invalid-request` | fix the fields listed in `errors` (field and reason); for `/v1/conditions` query values it is 400 |
| 422 | `not-covered` | the place is outside every supported area (see `/v1/coverage`; `/v1/conditions`: mainland Argentina only) |
| 422 | `date-out-of-range` | use a date from today to today + 3 (local) |
| 422 | `beyond-forecast-horizon` | the activity would end after the forecast; choose an earlier time or date |
| 401 | `unauthorized` | missing, wrong or revoked key |
| 404 / 405 | `not-found` / `method-not-allowed` | wrong path or method |
| 413 | `payload-too-large` | the body is over 4 KB |
| 429 | `rate-limited` | wait `Retry-After` seconds |
| 500 | `engine-error` / `internal-error` | retry later; send us the `request_id` |
| 503 | `data-unavailable` | the forecast is too old to give guidance; retry after `Retry-After` |
| 503 | `snapshot-unavailable` | the service is starting or updating; retry after `Retry-After` |

## Caching

- Responses carry `ETag` and `Cache-Control: private, max-age=N`, where N is the time until the next
  forecast update (60–900 s).
- Send `If-None-Match` with the ETag to get `304 Not Modified` when nothing changed.

## Attribution (required)

The data comes from ECMWF and the Copernicus Atmosphere Monitoring Service under CC BY 4.0, and (for
`/v1/conditions`) from the Servicio Meteorologico Nacional (Argentina) under CC BY 2.5 Argentina and the
Copernicus Climate Change Service (ERA5) under CC BY 4.0. These licences require visible credit.
- Show the strings in `data.attribution` to your users in a visible place, e.g. a "Data sources" screen
  in your app reachable from the guidance view.
- Keep the wording; you may add "via GOTime".
- The list can change per place (CAMS Europe for Amsterdam, CAMS global for Chennai). Take it from the
  response rather than hard-coding it.

## Postman

- **Collection:** `docs/postman/gotime.postman_collection.json`.
- **Environment template:** `docs/postman/gotime.postman_environment.json`. Set `baseUrl` and `apiKey`;
  leave `date` empty to use tomorrow.
- **What to run:** the **Sandbox** folder runs against the sandbox. The **Conditions (Argentina)** folder
  calls `/v1/conditions` (Buenos Aires, Cordoba, Mendoza, outside Argentina 422, missing key 401, bad
  latitude 400), each with tests; a tester who has only this endpoint runs only this folder. Set
  `expectFresh` to `true` to also require `data.status = ok`. The **Test environment only** folder
  (revoked key, degraded, unavailable) needs our test setup.
