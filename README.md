# Ferrywellco Engine: GOTime data layer

This repository is `Ferrywellco-Engine` on GitHub; the Python package inside it is `gotime_data`.

The GOTime data layer turns weather and air quality forecasts and observations into one hourly table per location,
which the wellness algorithm reads through a small interface. GOTime gives wellness guidance (when and how to be active
outside); it is not a health service.

Status: stages A to D3 done (data layer, GOTime API with a sandbox engine, deployment, scheduler, monitoring, CI).
Not deployed to the server yet (`docs/operations.md`). The health engine plugs in later (`docs/engine-interface.md`).

## What each stage does

1. **fetch**: download the newest data per source, only our variables, cropped to the city boxes right away
   (`raw/<source>/<batch>/`, kept 2 days). ECMWF: own byte-range downloader, AWS first, ECMWF server as fallback.
2. **ingest**: turn raw files into the canonical hourly table: nearest land grid cell, unit conversion, UTC,
   3-hourly steps filled to hourly (`interpolated`), missing hours as null + `missing`. Validated, then written as
   Parquet (`live/`, 10 days; then `archive/`, kept). Chosen grid cells and stations go to the sites table, forecast
   cycles (issue, publish, complete) to the cycles table.
3. **read**: `gotime_data.read.get_hourly(...)` plus 24-hour and maximum 8-hour means, computed on read
   (`docs/data-interface.md`, draft pending health-engine review).
4. **clean**: retention (raw 2 days, live 10 days, then archive).

## How to run

```
uv sync
uv run gotime-data check                  # one small request per source: OK / FAILED and why (no keys printed)
uv run gotime-data fetch ecmwf            # sources: ecmwf cams_eu cams_global eea knmi era5 openaq
uv run gotime-data ingest ecmwf           # every raw batch not ingested yet
uv run gotime-data read amsterdam --hours 48 --variables t2m_c pm25_ugm3
uv run gotime-data clean
uv run gotime-data prepare smn_wrf         # newest 00z/12z SMN WRF run once -> tiled Argentina store (~4 min)
uv run gotime-data prepare cams_global     # newest CAMS global run for the Argentina box (~2.5 min, ADS queue)
uv run gotime-data prepare climate --cities "Buenos Aires,Cordoba"  # ERA5 climate cache (default: showcase cities)
uv run gotime-data point -34.6037 -58.3816  # one GPS position (Argentina): ~4 s with prepared stores
uv run gotime-data prepare smn_wrf --run <YYYYMMDDHH> --replace   # prepare a published run again (new variables)
uv run gotime-data route --file config/sample_route_buenos_aires.geojson --speed 27 --start 2026-12-11T07:00-03:00
                                          # every 2 km: passing time, WBGT, rain, 10 m headwind (+ = headwind)
uv run python scripts/demo_snapshot.py    # route over the next 48 h + showcase cities -> plain JSON
uv run pytest                             # no network; small saved fixtures in tests/fixtures/
uv run ruff check .
```

**Demo snapshot** (`scripts/demo_snapshot.py`, default `~/gotime-data-local/demo-snapshot/`): `cities.json` holds
the `/v1/conditions` body of each showcase city; `route.json` holds the sample loop for every whole-hour start
in the next 48 h. `starts` is at 27 km/h; `speeds_kmh` (22, 27, 32) and `starts_by_speed` give the same start
times at each speed, same structure (`"27"` equals `starts`). A slower ride reaches further past the end of the
forecast: those samples are null, never 0, and counted in `summary.samples_without_weather`. Both files carry
the SMN and CAMS run times and the attribution; rerun after each `prepare` to refresh them.

### API (stage D)

```
uv run gotime-api precompute              # after ingest: new serving snapshot if the forecast cycles changed
uv run gotime-api keys create --partner partner-app --mode sandbox   # key written once to a 600 file, never printed
uv run gotime-api keys list | revoke <key_id>
uv run gotime-api serve --port 8000       # POST /v1/guidance, GET /v1/coverage, /v1/conditions, /v1/health, /v1/ready
uv run python scripts/load_test.py --key-file <file>   # /v1/conditions, 1/5/10/20 clients: p50/p95, codes
```

Three separate processes share only storage: ingest, then precompute (`gotime_engine/`: the protocol where the
health engine plugs in, and a clearly synthetic `SandboxEngine`), then the API (`gotime_api/`). The API serves the
snapshot from memory. API keys live hashed in `GOTIME_API_KEYS_FILE` (default `~/.config/gotime/api_keys.json`,
outside the repo). Settings are in `config/serving.yaml`.

### Operations (stage D3)

```
uv run gotime-ops scheduler              # forecast schedule: fetch, ingest, quality check, precompute; prepare jobs; heartbeats
uv run gotime-ops monitor --every 900    # synthetic check of the API; HC_PING_MONITOR
uv run gotime-ops climate [--weekly]     # ERA5 climate cache for the showcase cities, 45 min hard budget
uv run gotime-ops offsite-copy --target <dir or fsspec URL>   # API key records + climate cache, by hand
uv run gotime-ops source-check ecmwf     # live access and format check of one source
uv run gotime-ops backup | restore       # archive/, meta/, climatology/ <-> GOTIME_BACKUP_TARGET
docker compose up -d                     # api, scheduler, climate, monitor, caddy (docs/operations.md)
deploy/release.sh <commit>               # release: env check, build, start, ready + Newman smoke, rollback
```

ADS/CDS (CAMS, ERA5) allow only a few queued requests per dataset; the pipeline sends one request at a time.
OpenAQ (`openaq`) is for internal verification only: it is left out of `get_hourly` unless
`include_internal=True`, never shown to partners, and its data is never committed here.

## Run locally

The whole chain on a Mac, without Docker or a server. Source keys come from the environment or
`~/.config/gotime/keys.env`.

```
scripts/run_local.sh               # fetch + ingest all sources, quality check, precompute, API on :8000
scripts/run_local.sh --serve-only  # later: skip fetching, start the API on the data you already have
```

- **Data folder:** everything stays in `~/gotime-data-local` (`data/`, `api_keys.json`), which is kept between
  runs. Use `GOTIME_LOCAL_DIR` to choose another folder.
- **Fetch time:** the first fetch takes a few minutes, mostly ECMWF and the CAMS queue.
- **ERA5:** left out, because its queue can take hours and the API does not use it.
- **When a source fails:** the script warns and carries on. A forecast that fails its quality check is shown as
  `degraded`.
- **Test key:** the first run creates a sandbox key and writes it to `~/gotime-data-local/sandbox_key.txt`
  (mode 600). It is never printed.
- **Swagger UI:** only with `GOTIME_ENV=local`, which the script sets. Production serves `/v1/*` only.

What to try (in a second terminal):

```
KEY="$(cat ~/gotime-data-local/sandbox_key.txt)"   # into a variable, not onto the screen
TODAY=$(date +%F)
H=(-H "Authorization: Bearer $KEY" -H "Content-Type: application/json")

curl -s localhost:8000/v1/ready
curl -s "${H[@]}" localhost:8000/v1/coverage
# Amsterdam
curl -s "${H[@]}" localhost:8000/v1/guidance -d '{"location":{"lat":52.37,"lon":4.90},"date":"'$TODAY'","earliest_start":"07:00","latest_start":"21:00","activity_type":"run","duration_min":45,"hay_fever":"yes"}'
# Chennai
curl -s "${H[@]}" localhost:8000/v1/guidance -d '{"location":{"lat":13.08,"lon":80.27},"date":"'$TODAY'","earliest_start":"06:00","latest_start":"20:00","activity_type":"walk","duration_min":30}'
# not covered (Berlin): 422 not-covered
curl -s "${H[@]}" localhost:8000/v1/guidance -d '{"location":{"lat":52.52,"lon":13.40},"date":"'$TODAY'","earliest_start":"07:00","latest_start":"21:00","activity_type":"run","duration_min":45}'
# no window fits (60 min starting 23:30 runs past the end of the day): 200 with window.status = none
curl -s "${H[@]}" localhost:8000/v1/guidance -d '{"location":{"lat":52.37,"lon":4.90},"date":"'$TODAY'","earliest_start":"23:30","latest_start":"23:30","activity_type":"run","duration_min":60}'
```

1. Open http://localhost:8000/docs. Click **Authorize**, paste the key, then use **Try it out** on `/guidance`.
2. Check that `/v1/ready` returns `"status": "ready"`.
3. Call `/v1/guidance` for each case above:
   - **Amsterdam** and **Chennai:** 200 with a `window`, `data.sources` and `attribution`.
   - **Not covered:** 422 `not-covered`.
   - **No window fits:** 200 with `window.status` `none`.
4. **Postman:**
   - Import `docs/postman/gotime.postman_collection.json` and `docs/postman/gotime.postman_environment.json`.
   - In the environment, set `baseUrl` to `http://localhost:8000` (no `/v1`) and `apiKey` to the contents of
     `sandbox_key.txt` (as the current value only, so it is not synced).
   - Run the **Sandbox** folder. The "Test environment only" folder needs the fixed CI setup (`docs/testing.md`).

## Docs

- `docs/data-sources.md`: every source, verified live: access, licence, units, time conventions, pitfalls.
- `docs/data-pipeline-design.md`: stages, canonical table, retention, size and memory estimates.
- `docs/size-test.md`: measured sizes, times and memory; storage recommendation.
- `docs/data-interface.md`: how the algorithm reads data (draft, pending health-engine review).
- `docs/api-design.md`: GOTime API design, stage D1 (draft for review).
- `docs/engine-interface.md`: where the guidance engine plugs in (draft, to agree with the health engine).
- `docs/openapi.yaml`: API draft (to agree with the partner).
- `docs/wbgt.md`: how `wbgt_c` is computed, the choices made and the comparison with ECMWF thermofeel.
- `docs/partner-guide.md`: how the partner app uses the sandbox; `docs/postman/`: Postman collection and environment template.
- `docs/operations.md`: deploying on the server, keys, alerts, backups.
- `docs/testing.md`: what runs where and when.
- `docs/architecture/gotime-data-architecture-v1.drawio`: architecture diagram (open with [diagrams.net](https://app.diagrams.net/)).

## Environment variables (names only; never commit values)

| name | used for |
|---|---|
| `KNMI_API_KEY` | KNMI Open Data API |
| `KNMI_EDR_API_KEY` | KNMI EDR API (hourly observations) |
| `COPERNICUS_KEY` | ADS and CDS key (CAMS, ERA5) |
| `ADS_URL` | ADS API URL (CAMS) |
| `CDS_URL` | CDS API URL (ERA5) |
| `OPENAQ_API_KEY` | OpenAQ (Chennai observations, internal use only) |
| `GOTIME_STORAGE_ROOT` | storage root, local path or `s3://...` (default `./data`) |
| `GOTIME_API_KEYS_FILE` | hashed partner API keys (default `~/.config/gotime/api_keys.json`) |
| `GOTIME_SERVING_CONFIG` | API settings file (default `config/serving.yaml`) |
| `GOTIME_SERVING_MODE` | `guidance`, `conditions` or `both`: which endpoints the API serves and what `/v1/ready` and the monitor check |
| `HC_PING_INGEST`, `HC_PING_PRECOMPUTE`, `HC_PING_MONITOR`, `HC_PING_PREPARE_SMN`, `HC_PING_PREPARE_CAMS`, `HC_PING_PREPARE_CLIMATE` | heartbeat ping URLs (treated as secrets; unset = skipped) |
| `GOTIME_MONITOR_KEY` | sandbox API key used by the synthetic monitor |
| `GOTIME_BACKUP_TARGET` | backup folder or `s3://...` |

ERA5 and CAMS both use `COPERNICUS_KEY`; `~/.cdsapirc` holds the same CDS key for other tools. If the variables are not set, scripts read `~/.config/gotime/keys.env`.

## Licences to accept (once, logged in on the website)

- ADS: `cams-europe-air-quality-forecasts`, `cams-global-atmospheric-composition-forecasts`
- CDS: `reanalysis-era5-single-levels`

## Licence

Proprietary: all rights reserved (`LICENSE`). The repository is public to read, but the code may not be used,
copied or distributed without written permission. Third-party data keeps its own licence (below).

## Attribution

Contains ECMWF open data (CC BY 4.0). Generated using Copernicus Atmosphere Monitoring Service and Copernicus Climate
Change Service information (CC BY 4.0). Air quality observations: European Environment Agency. Weather observations:
KNMI (CC BY 4.0). All data has been modified (cropped, converted, interpolated). Details per source are in `docs/data-sources.md`.
Test fixtures: see `tests/fixtures/README.md` (the OpenAQ fixture is synthetic). OpenAQ data (internal only):
CPCB / TNPCB via OpenAQ. Argentina point lookup: weather from the Servicio Meteorologico Nacional (SMN-Arg) WRF
forecast (CC BY 2.5 Argentina); local climate from the ERA5 time series (Copernicus Climate Change Service, CC BY 4.0).
