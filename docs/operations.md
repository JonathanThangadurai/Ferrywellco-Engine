# Operations: running GOTime on the Hetzner server

One server (4 GB RAM, 40 GB disk, Ubuntu 24.04), five containers from `docker-compose.yml`:

| container | what it does | memory limit |
|---|---|---|
| `api` | `gotime-api serve`, 1 uvicorn worker; serves the snapshot from memory and/or `/v1/conditions` from the prepared stores (serving mode) | 512 MB |
| `scheduler` | serving modes guidance/both: fetch + ingest each forecast cycle when published, data quality check, precompute, hourly observations; every mode: daily retention (03:15 UTC) and backup (03:45 UTC); conditions/both: prepare jobs for `/v1/conditions` | 1.5 GB |
| `climate` | ERA5 climate cache for the showcase cities, outside the scheduler: once at start, then Monday 04:00 UTC, each run with a hard 45 min budget (`gotime-ops climate --weekly`) | 384 MB |
| `monitor` | every 15 min: `/v1/ready`, then by serving mode one sandbox `/v1/guidance` and/or `/v1/conditions` for every showcase city with the monitor key | 256 MB |
| `caddy` | HTTPS (automatic certificates), reverse proxy for `/v1/*`, 8 KB request body limit | 128 MB |

That is about 2.8 GB in limits, leaving about 1.2 GB for the OS and file cache. The scheduler runs one job
at a time, so its peak is the SMN WRF prepare (~690 MB) or the ECMWF decode (~570 MB).

## Serving mode

`GOTIME_SERVING_MODE` in `/etc/gotime/gotime.env` (else `serving_mode` in `config/serving.yaml`, default
`both`). The API, the scheduler, the climate job and the monitor read the same variable.

**Showcase cities:** `config/showcase_cities.yaml` (Buenos Aires, Cordoba, Rosario, Mendoza, La Plata, Mar del
Plata, San Miguel de Tucuman, Salta, Neuquen, Bariloche, Ushuaia) is the one list used by the quality gate,
the climate job, `/v1/ready` and the monitor. Each city is checked at the point the API uses for a request
at its centre (coordinates rounded to 2 decimals).

| mode | endpoints | `/v1/ready` is 200 when | monitor checks |
|---|---|---|---|
| `guidance` | `/v1/guidance`, `/v1/coverage` | a snapshot younger than 18 h is loaded | ready, coverage, one guidance |
| `conditions` | `/v1/conditions` | for every showcase city: an SMN WRF run (< 24 h) and a CAMS global run (< 36 h) that passed the quality gate for that city, and its climate cell is cached; otherwise 503 `data-unavailable` whose `detail` names each missing source, check and city | ready, then `/v1/conditions` (1 hour) for every showcase city one after another: both sources `ok` with `run_quality: passed`, no rejected run, local climate cached; the `/fail` reason names the city |
| `both` | all | both conditions above | all of the above |

Endpoints of the other mode answer 404. For the Argentina showcase, `conditions` is enough (no snapshot).
The monitor makes 11 requests per run, within the default burst of 20 per key; more than about 19 showcase
cities would need a higher burst for the monitor key.

## Why one API worker

The compose file runs `gotime-api serve --workers 1`. Rate limits, request metrics and the loaded snapshot
live in each worker's memory: with two workers a key could make twice its rate limit, the metrics lines come
in pieces, and the snapshot is held twice. One worker keeps all three exact and the memory small. The D2 load
test found no gain from four workers (`api-design.md` section 6); `/v1/conditions` takes about 0.15 s per
request in a thread pool. Raise the worker count only after a load test on the server, together with a shared
rate limit.

Secrets are never in the repo. They live in:
- `/etc/gotime/gotime.env` (chmod 600): source keys, heartbeat URLs, monitor key, domain.
- `/etc/gotime/keys/`: the hashed partner API keys.

## Schedule (UTC, from the measured publish delays)

The city forecast cycle jobs below (and the hourly observations) feed `/v1/guidance`, so they run only in
serving mode `guidance` or `both`. In mode `conditions` the serving mode is the switch: the scheduler
skips them (log line `scheduler started (city forecast cycle jobs: off)`) and runs only the prepare jobs,
retention and backup.

Each job starts 10 min after the expected publish time and retries every 15 min until its deadline.

| forecast | run | published | first try | retried until |
|---|---|---|---|---|
| ECMWF 0.1° | 00 / 12 | + 9 h 34 | 09:44 / 21:44 | + 3 h |
| ECMWF 0.1° | 06 / 18 | + 8 h 27 | 14:37 / 02:37 | + 3 h |
| CAMS Europe | 00 | ~08:30 | 08:40 | + 3 h |
| CAMS global | 00 / 12 | not measured; asked at + 12 h | 12:10 / 00:10 | + 6 h |

When a cycle is complete, the scheduler:
1. Runs the data quality check (plausible ranges, completeness, missing cycles in the last 24 h).
2. Pings `HC_PING_INGEST` on success, or `/fail` with the reason.
3. Runs precompute and pings `HC_PING_PRECOMPUTE` (or `/fail`).

A source that fails its quality check is shown as `degraded` in API responses until a later cycle passes.

Observations (EEA, KNMI, OpenAQ) are fetched hourly at :25. They are for verification only: a failure is
logged, and the nightly source check in GitHub opens an issue.

CAMS global: check the `publish_time_utc` column in the cycles table after a week. Then set the real delay
in `gotime_ops/schedule.py`.

### Prepare jobs (`/v1/conditions`)

Separate from the cycle jobs above (`gotime_ops/prepare_jobs.py`, state in
`<storage root>/ops/prepare_state.json`). They run only in serving mode `conditions` or `both`, and never
wait on the CDS (the climate cache is its own container, below):

| job | run | first try | retried until | what it does | heartbeat |
|---|---|---|---|---|---|
| `smn_wrf` | 00 / 12 | 05:00 / 17:00 | + 10 h | waits until the run's last hourly file is in the bucket, then `prepare smn_wrf` (~4 min, ~2.7 GB download) | `HC_PING_PREPARE_SMN` |
| `cams_global` | 00 / 12 | 12:00 / 00:00 | + 10 h | `prepare cams_global` (~2.5 min, ADS queue) | `HC_PING_PREPARE_CAMS` |

Each job goes `pending` -> `running` -> `succeeded` or `failed`. It is saved as `succeeded` only after all its
steps have finished; a job left `running` by a restart is tried again. A failed attempt waits 10, 20, 40, then
60 min before the next try. At the deadline the job is `failed` and its own heartbeat gets a `/fail` ping
with the reason; each success pings the same check. A run already in the store (prepared by hand) counts
as done.

**Quality gate (per showcase city):** an SMN or CAMS run is published only when it has every expected hour
and variable, and every required variable has a value in every hour at the grid point (SMN) or land cell
(CAMS) the API reads for each showcase city. A gap elsewhere in the field does not block a run. Otherwise
the previous run stays in use, the rejection is written to `<storage root>/prepared/<source>/status.json`
with the city, variable and hours (e.g. `salta: PP missing in 2 hour(s), leads 40-41`), and the job retries
(SMN downloads the run again). `/v1/conditions` shows the served run's `run_quality` and a newer
`rejected_run`.

**On scheduler start** the runs already on disk are checked against the gate again (the city list may have
changed): a run that fails is removed and recorded; a run that passes gets its quality record.

**SMN stores from before API 0.5.0** lack `dirViento10` and `PSFC` (kept since 9 Dec 2026). They pass the
re-check and are served: wind direction null, WBGT with 1013.25 hPa (`methods.wbgt_c` says so). The next
prepared run has both. To upgrade the run in use at once, prepare it again in place (one atomic rename; a
request that already opened the old file reads it to the end):

```bash
docker compose exec scheduler gotime-data prepare smn_wrf --run <YYYYMMDDHH> --replace   # ~4 min
```

The store is now ~715 MB per run (~1.4 GB for the run in use plus the spare).

### Climate cache (container `climate`)

`gotime-ops climate --weekly` runs `gotime-data prepare climate` for every showcase city once when the
container starts and then every Monday 04:00 UTC. Only cells that are missing or older than the newest
complete year are fetched (~1 min per cell, CDS). Each run has a **hard budget of 45 min**: no new cell is
started in its last 5 min, and the child process is killed when the budget is used up (cells already stored
stay; the next run fetches the rest). `HC_PING_PREPARE_CLIMATE` gets a ping after each run (`/fail` with the
reason). Last and next run: `<storage root>/ops/climate_state.json`.

By hand (same commands as the jobs):
```
docker compose run --rm climate gotime-ops climate            # one climate run now (deploy warm-up)
docker compose exec scheduler gotime-data prepare smn_wrf
docker compose exec scheduler gotime-data prepare cams_global
docker compose exec scheduler cat /data/ops/prepare_state.json /data/ops/climate_state.json
```

## First deployment, step by step

1. **Server:** create the Hetzner server (Ubuntu 24.04) with your SSH key. Log in as root.
2. **DNS:** point an A record (and AAAA for IPv6) for the API domain, e.g. `api.<your domain>`, at the server.
3. **Firewall:** allow only 22, 80 and 443, both in the Hetzner Cloud firewall and on the server:
   ```
   ufw allow 22/tcp && ufw allow 80/tcp && ufw allow 443/tcp && ufw enable
   ```
   Disable SSH password login (`PasswordAuthentication no` in `/etc/ssh/sshd_config`).
4. **Docker:** install Docker Engine and the compose plugin from Docker's apt repository
   (docs.docker.com/engine/install/ubuntu).
5. **Code:** `git clone https://github.com/JonathanThangadurai/Ferrywellco-Engine.git /opt/gotime && cd /opt/gotime`.
6. **Folders** (uid 10001 is the user inside the containers):
   ```
   mkdir -p /etc/gotime/keys /srv/gotime/data /srv/gotime/backup
   chown 10001:10001 /etc/gotime/keys /srv/gotime/data /srv/gotime/backup
   chmod 700 /etc/gotime/keys
   ```
7. **Environment:** `cp deploy/gotime.env.example /etc/gotime/gotime.env && chmod 600 /etc/gotime/gotime.env`.
   Fill in the source keys, the heartbeat URLs, `GOTIME_SERVING_MODE` (`conditions` for the Argentina
   showcase), `GOTIME_DOMAIN` and `ACME_EMAIL`.
8. **Heartbeats** (healthchecks.io), one check each:

   | check | period | grace |
   |---|---|---|
   | ingest | 8 h | 3 h |
   | precompute | 8 h | 3 h |
   | monitor | 15 min | 10 min |
   | prepare SMN | 12 h | 6 h |
   | prepare CAMS | 12 h | 6 h |
   | prepare climate | 7 days | 1 day |

   The longest normal gap between ECMWF cycles is about 7 h (14:37 to 21:44 UTC); each prepare job runs
   twice a day, the climate job weekly. In conditions mode the ingest and precompute jobs do not run;
   leave those two checks unset for a conditions-only showcase.
9. **Build:** `docker build -t gotime:current .` (later releases: `deploy/release.sh`, below).
10. **First keys:** the monitor key and the partner's sandbox key. Each new key is written once to a file only root
    and uid 10001 can read:
    ```
    docker run --rm -v /etc/gotime/keys:/run/gotime/keys gotime:current gotime-api keys create --partner monitor --mode sandbox
    docker run --rm -v /etc/gotime/keys:/run/gotime/keys gotime:current gotime-api keys create --partner partner-app --mode sandbox
    ```
    - Put the monitor key into `GOTIME_MONITOR_KEY` in `/etc/gotime/gotime.env`.
    - Send the partner's key over a secure channel (not e-mail in plain text).
    - Then delete both `new_key_*.txt` files.
11. **Start:** `docker compose up -d`. The scheduler fetches the newest cycle of each forecast at once, then
    precomputes, then prepares the newest SMN WRF and CAMS global runs; the `climate` container fetches
    the climate cells (first start about 11 min). Follow it with `docker compose logs -f scheduler`. `/v1/ready` turns 200 once what the
    serving mode needs is there.
12. **Check:** `curl https://<domain>/v1/ready`. Then run the Postman collection with the partner environment
    (`docs/postman/`) and a sandbox key; the "Sandbox" folder (guidance) or the "Conditions (Argentina)"
    folder (conditions) must pass.
13. **Smoke key and first release record:** create one more sandbox key for the release smoke test and
    keep it as `/etc/gotime/smoke_key` (chmod 600, root only), then record the running commit:
    `deploy/release.sh $(git rev-parse HEAD)` (reuses the image when it exists under that tag; else builds).

## Releases (`deploy/release.sh`)

```
cd /opt/gotime && deploy/release.sh <commit or tag>    # e.g. a merge commit on main, or v0.4.0
```

1. Checks `/etc/gotime/gotime.env`: every name the serving mode and the services need is set (names only;
   values are never printed). Conditions: `GOTIME_SERVING_MODE`, `COPERNICUS_KEY`, `ADS_URL`, `CDS_URL`;
   guidance adds the KNMI and OpenAQ keys; caddy needs `GOTIME_DOMAIN`, `ACME_EMAIL`; monitor needs
   `GOTIME_MONITOR_KEY`. Missing heartbeat URLs are warnings.
2. Checks out the commit (detached), builds `gotime:<commit>` (or reuses it), starts it with
   `docker compose up -d`.
3. Waits for `/v1/ready` (up to `GOTIME_READY_TIMEOUT_S`, default 600 s) and runs the Newman smoke test
   (folder by serving mode) in a `node:20-alpine` container on the compose network against
   `http://api:8000`, with the key from `/etc/gotime/smoke_key` (passed in a file, never on a command line).
4. Success: the image is tagged `gotime:current` (what `docker compose up -d` and a reboot use) and the
   commit is recorded in `/etc/gotime/release/current` (the one before in `previous`).
5. Failure: checks out and starts the previous release again, tags it `gotime:current`, waits for ready
   and exits 1. With no previous release it leaves the new one running and exits 1.

`deploy/release.sh --check-env` checks only the env file; `deploy/release.sh --smoke` checks readiness and
runs the smoke test against what is running (after a reboot, say).

**What survives container replacement and a reboot:** everything stateful is outside the containers:
the storage root (`/srv/gotime/data`: prepared stores, climate cache, `ops/` job state), the key records
(`/etc/gotime/keys`), the env file and release record (`/etc/gotime`), the backups and Caddy's
certificates (named volumes `caddy_data`, `caddy_config`; `docker compose down` keeps them, `down -v` would
not). Containers are `restart: unless-stopped` and Docker starts at boot, so a reboot brings back the
same release (`gotime:current`). CI checks this on every push: release, `docker compose down` and `up`,
smoke test with the same key, then a release that fails its smoke test and rolls back.

The API reloads the snapshot by itself. A new SandboxEngine version makes the API refuse snapshots built
by the old version, until the next precompute. To avoid the gap, run
`docker compose exec scheduler gotime-api precompute --force` right after the update.

## Rotating keys

- **Partner API key:** create a new key (step 10), give it to the partner, and once they have switched,
  revoke the old one:
  ```
  docker run --rm -v /etc/gotime/keys:/run/gotime/keys gotime:current gotime-api keys revoke <key_id>
  ```
  The API picks up the change within 5 s, with no restart. List keys with `... gotime-api keys list`.
- **Monitor key:** create a new one, put it in `gotime.env`, `docker compose up -d monitor`, then revoke
  the old one.
- **Source keys** (KNMI, Copernicus, OpenAQ): change them in `gotime.env`, then `docker compose up -d`. Also
  update the GitHub repository secrets with the same names, which the nightly source checks use.
- **Heartbeat URLs:** change them in `gotime.env`, then `docker compose up -d`. Treat them like secrets.

## What each alert means

| alert | meaning | first step |
|---|---|---|
| ingest `/fail`: `<source>\|<run> not complete by HH:MM` | the cycle was not published or not fully downloaded within its retry window | `docker compose logs scheduler`; check the source's status page; the API keeps serving the previous cycle (it becomes `degraded`, later `unavailable`) |
| ingest `/fail`: `<source>\|<run> quality: ...` | the data arrived but failed a check (values out of range, cycle incomplete, missing earlier cycles) | read the problems in the message; `docker compose exec scheduler gotime-ops quality <source>` |
| ingest ping missing (no `/fail`) | the scheduler is not running or is stuck | `docker compose ps`; `docker compose restart scheduler` |
| precompute `/fail` or missing | no new snapshot; the API serves the old one until it is too old | `docker compose exec scheduler gotime-api precompute --force` and read the error |
| monitor `/fail`: `/v1/ready 503 snapshot-unavailable` | no snapshot, or the newest is older than 18 h | see precompute; check disk space (`df -h`) |
| monitor `/fail`: `/v1/guidance 503 data-unavailable` | the served forecast is older than the freshness limit | see ingest |
| monitor `/fail`: `401` | the monitor key was revoked or mistyped | rotate the monitor key |
| prepare SMN / CAMS `/fail`: `<source>\|<run> not prepared by ...` | an SMN WRF or CAMS global run did not arrive complete within its window (the reason says which step: `run published`, `prepare`, or `QualityFailed` with city, variable and hours) | `cat /data/ops/prepare_state.json` and `/data/prepared/<source>/status.json`; `/v1/conditions` keeps serving the previous run (`degraded`, later `unavailable`) |
| prepare climate `/fail`: `time budget ... used up` or `climate cells failed: ...` | ERA5 cells could not be fetched within 45 min (CDS slow, down or queue full) | `docker compose logs climate`; `docker compose run --rm climate gotime-ops climate`; check the CDS queue |
| monitor `/fail`: `/v1/ready 503 data-unavailable` (conditions) | a source is missing, stale, not gated for a city, or a city's climate is not cached (the detail names it) | see the prepare alerts; run the prepare command by hand |
| monitor `/fail`: `/v1/conditions: <city>: smn_wrf degraded` (or rejected, run quality, climate) | for that city the newest run is older than 18 h (SMN) / 24 h (CAMS), a newer run was rejected, or the climate is missing | see the prepare alerts |
| monitor `/fail`: `request failed` or ping missing | the API or the monitor is down | `docker compose ps`, `docker compose logs api` |
| GitHub issue "Source check failing: X" | the nightly live check of source X failed (access, key, licence or format change) | read the issue; it closes itself when the source passes again |
| CI red on a pull request | lint, tests, contract, golden files, audit, Docker build or Newman failed | open the run; do not merge until green |

## Backups and restore

- **What:** `archive/` and `meta/` from the storage root, plus `climatology/`. `live/` and `raw/` are
  rebuilt from the sources; snapshots are rebuilt by precompute.
- **When:** daily at 03:45 UTC, incrementally, to `/srv/gotime/backup` (`GOTIME_BACKUP_TARGET`). Off-site
  later: set the target to `s3://bucket/prefix` and add `s3fs` to the dependencies.
- **Off-server copy of the key records and the climate cache** (by hand, not scheduled yet): the hashed
  API key records (`/etc/gotime/keys/api_keys.json`) and the ERA5 climate cache (hours of CDS queue to
  fetch again) to a target the operator chooses, a folder or an fsspec URL:
  ```
  docker compose run --rm -v /etc/gotime/keys:/run/gotime/keys:ro -v /mnt/offsite:/offsite \
    scheduler gotime-ops offsite-copy --target /offsite
  ```
  It prints counts only. Everything is copied each time (a few hundred KB). An `s3://bucket/prefix` target
  needs `s3fs` in the image (not added yet) and AWS credentials in the environment. Restore: copy
  `api_keys/api_keys.json` back to `/etc/gotime/keys/` (owner uid 10001, chmod 600) and `era5_climate/*`
  to `/srv/gotime/data/static/era5_climate/`.
- **Restore:**
  ```
  docker compose stop scheduler
  docker compose run --rm scheduler gotime-ops restore
  docker compose run --rm scheduler gotime-api precompute --force
  docker compose up -d
  ```
  `climatology/` is also in the image. Restore it to a folder with `gotime-ops restore --climatology-to <dir>`.
- **Roll back a snapshot:** write an older id (`ls /srv/gotime/data/serving/sandbox/`) into
  `/srv/gotime/data/serving/sandbox/CURRENT`. The API switches within 30 s.

## Run consistency (`/v1/conditions`)

Guarantees, each covered by a test (`tests/test_conditions.py`, "one generation per source"):

- **One generation per source per request.** The request resolves the newest run of SMN WRF and of CAMS
  global once (`prepared.newest`) and reads that run only: data, `issue_time`, `run_quality`, available
  hours and `rejected_run` all refer to it, even when a newer run is published during the request. An SMN
  run is one file opened once; a CAMS run's two files are opened together, once.
- **Publishing never changes a run in place.** A run is written under `<run>.partial` and renamed when it
  passes the gate; a run that is already published is never written again (`prepare` returns it as is).
  The one exception is done by hand: `prepare smn_wrf --replace` (after the stored variables changed)
  renames a complete new file over the old one; a request that already opened the old file keeps reading
  the old file (Linux keeps it until it is closed), so it still sees one run.
- **Retention never deletes a run that is being read.** Two runs are kept per source. An older run is
  deleted only when the run that replaced it as the newest was published more than 10 min ago
  (`prepared.RETENTION_GRACE_S`); a request reads its run within a second. A run kept for that reason is
  deleted at the next prepare. Files already open stay readable after deletion (Linux keeps an open file).
- **Exception:** at scheduler start, a run that fails the quality gate again is removed at once (it must
  not be served); a request that has already opened it finishes with the data it read.
- The climate cache files are replaced whole (write, then rename), so a reader sees the old or the new
  file, never half of one.
- **Store reads take turns inside the API.** FastAPI runs `/v1/conditions` in a thread pool, and the
  NetCDF/HDF5 C libraries are not thread-safe (two threads opening store files at once crashed the process
  in the CI load test). One lock (`point.STORE_READ_LOCK`) lets one request at a time read the stores
  (~0.1 s); the rest of the request runs in parallel.

## Load test (`scripts/load_test.py`)

Run on the server while a prepare job runs (SMN 05:00 / 17:00 UTC, CAMS 00:00 / 12:00 UTC; or start one
by hand with `docker compose exec scheduler gotime-data prepare smn_wrf`):

```
docker run --rm -v /etc/gotime/keys:/run/gotime/keys gotime:current \
  gotime-api keys create --partner load-test --mode sandbox --rate-per-minute 100000
uv run python scripts/load_test.py --url https://<domain> --key-file <new_key file>   # or from a laptop
docker run --rm -v /etc/gotime/keys:/run/gotime/keys gotime:current gotime-api keys revoke <key_id>
```

It runs 1, 5, 10 and 20 concurrent clients, each with the showcase city centres repeated and with spread
points across Argentina (`--requests` per level, default 200), and prints p50/p95/max latency, requests per
second and the status codes (errors by code; exit code 1 when any request was not 2xx). Revoke the load-test
key afterwards.

## Logs and metrics

- All containers log JSON lines to stdout (`docker compose logs`). Each is limited to 5 × 20 MB per container.
- **No query strings, coordinates, keys or client addresses in any log.** The API's request line has the
  route without the query (tested); uvicorn's access log is off. Caddy writes no access log, and its own
  log (stderr, level WARN) has `request>uri`, headers and client addresses removed by an explicit `log`
  block in `deploy/Caddyfile` (CI sends a request with coordinates and a key through Caddy and checks the
  log).
- **API:**
  - One `request` line per request: request_id, key_id, route, status, problem code, latency_ms,
    location_id, distance_km, snapshot_id. Never coordinates, keys or IPs.
  - Every 60 s, a `metrics` line per worker: requests, by status class, 5xx count, p50/p95 latency, data
    age per source.
- **Monitor:** a `monitor ok` line with the guidance latency and data age per source.
- **Example:**
  ```
  docker compose logs api --no-log-prefix | grep '"msg": "metrics"' | tail -5
  ```

## Public test via Cloudflare Tunnel (laptop)

For an external tester who calls `GET /v1/conditions` (Argentina) with Postman, before there is a server.
**It only works while the laptop is on, awake and online**; the public URL changes every time the tunnel
starts.

1. **Prepare the data** (forecasts about twice a day, e.g. 06 and 18 UTC; SMN counts as stale after 24 h and
   CAMS after 36 h, and stale sources come back as `unavailable`; the climate once, it is kept):
   ```
   uv run gotime-data prepare smn_wrf        # ~4 min, ~2.7 GB download, ~0.5 GB store
   uv run gotime-data prepare cams_global    # ~2.5 min (ADS queue), 8 MB
   uv run gotime-data prepare climate        # 11 showcase cities, ~1 min per new cell (CDS); then cached
   ```
2. **Start the API** in conditions mode (no snapshot needed; `/v1/ready` checks the prepared stores):
   ```
   GOTIME_SERVING_MODE=conditions uv run gotime-api serve --port 8000
   ```
3. **Create a sandbox key** for the tester. The key is written once to a file readable by you only; send it
   over a secure channel, then delete the file:
   ```
   uv run gotime-api keys create --partner conditions-test --mode sandbox
   ```
4. **Install cloudflared** once (not done by the repo tooling). macOS: `brew install cloudflared`; other
   systems: Cloudflare's "Downloads" page for cloudflared.
5. **Start a quick tunnel** (no Cloudflare account needed):
   ```
   cloudflared tunnel --url http://localhost:8000
   ```
   It prints a `https://<random words>.trycloudflare.com` address. Give the tester that address as `baseUrl`
   for the Postman environment (`docs/postman/gotime.postman_environment.json`) and tell them to run the
   folder **Conditions (Argentina)**.
6. **Keep the laptop awake** while the test runs (macOS: `caffeinate -dimsu` in another terminal).
7. **Afterwards:** stop the tunnel (Ctrl-C) and the API, and revoke the key:
   ```
   uv run gotime-api keys revoke <key_id>
   ```

Notes:
- Cloudflare terminates TLS for the tunnel, so it sees full URLs, including the coordinates in the query
  string. Use test points (city centres), not people's real positions.
- The API never fetches the climate itself: a point outside the prepared cities' cells gets
  `local_climate` `unavailable` (`not_prepared`). Add a city to `config/showcase_cities.yaml` and run
  `prepare climate` to cover it.
- Rate limits and key checks are the same as on the server; the request log (stdout) holds no coordinates.
