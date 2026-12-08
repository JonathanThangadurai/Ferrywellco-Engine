# Operations: running GOTime on the Hetzner server

One server (4 GB RAM, 40 GB disk, Ubuntu 24.04), four containers from `docker-compose.yml`:

| container | what it does | memory limit |
|---|---|---|
| `api` | `gotime-api serve`, 1 uvicorn worker; serves the snapshot from memory and/or `/v1/conditions` from the prepared stores (serving mode) | 512 MB |
| `scheduler` | fetch + ingest each forecast cycle when published, data quality check, precompute; hourly observations; daily retention (03:15 UTC) and backup (03:45 UTC); prepare jobs for `/v1/conditions` | 1.5 GB |
| `monitor` | every 15 min: `/v1/ready`, then by serving mode one sandbox `/v1/guidance` and/or `/v1/conditions` (Buenos Aires) with the monitor key | 256 MB |
| `caddy` | HTTPS (automatic certificates), reverse proxy for `/v1/*`, 8 KB request body limit | 128 MB |

That is about 2.4 GB in limits, leaving about 1.6 GB for the OS and file cache. The scheduler runs one job
at a time, so its peak is the SMN WRF prepare (~690 MB) or the ECMWF decode (~570 MB).

## Serving mode

`GOTIME_SERVING_MODE` in `/etc/gotime/gotime.env` (else `serving_mode` in `config/serving.yaml`, default
`both`). The API and the monitor read the same variable.

| mode | endpoints | `/v1/ready` is 200 when | monitor checks |
|---|---|---|---|
| `guidance` | `/v1/guidance`, `/v1/coverage` | a snapshot younger than 18 h is loaded | ready, coverage, one guidance |
| `conditions` | `/v1/conditions` | SMN WRF (< 24 h) and CAMS global (< 36 h) prepared stores have a run | ready, `/v1/conditions` for Buenos Aires: both sources `ok` with `run_quality: passed`, no rejected run, local climate cached |
| `both` | all | both conditions above | all of the above |

Endpoints of the other mode answer 404. For the Argentina showcase, `conditions` is enough (no snapshot).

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
`<storage root>/ops/prepare_state.json`). They run only in serving mode `conditions` or `both`:

| job | run | first try | retried until | what it does |
|---|---|---|---|---|
| `smn_wrf` | 00 / 12 | 05:00 / 17:00 | + 10 h | waits until the run's last hourly file is in the bucket, then `prepare smn_wrf` (~4 min, ~2.7 GB download) |
| `cams_global` | 00 / 12 | 12:00 / 00:00 | + 10 h | `prepare cams_global` (~2.5 min, ADS queue) |
| `climate` | - | when the scheduler starts, and Monday 04:00 | + 72 h | `prepare climate` for `config/climate_cities.yaml`; only cells not cached or older than the newest complete year are fetched (~1 min per cell) |

Each job goes `pending` -> `running` -> `succeeded` or `failed`. It is saved as `succeeded` only after all its
steps have finished; a job left `running` by a restart is tried again. A failed attempt waits 10, 20, 40, then
60 min before the next try. At the deadline the job is `failed` and `HC_PING_PREPARE` gets a `/fail` ping with
the reason; each success pings `HC_PING_PREPARE`. A run already in the store (prepared by hand) counts as done.

**Quality gate:** an SMN or CAMS run is published only when every hour and every required variable has
values. Otherwise the previous run stays in use, the rejection is written to
`<storage root>/prepared/<source>/status.json`, and the job retries (SMN downloads the run again).
`/v1/conditions` shows the served run's `run_quality` and a newer `rejected_run`.

By hand (same commands as the jobs):
```
docker compose exec scheduler gotime-data prepare smn_wrf
docker compose exec scheduler gotime-data prepare cams_global
docker compose exec scheduler gotime-data prepare climate --cities "Buenos Aires,Cordoba"
docker compose exec scheduler cat /data/ops/prepare_state.json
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
   Fill in the source keys, the four heartbeat URLs, `GOTIME_SERVING_MODE`, `GOTIME_DOMAIN` and `ACME_EMAIL`.
8. **Heartbeats** (healthchecks.io), four checks:

   | check | period | grace |
   |---|---|---|
   | ingest | 8 h | 3 h |
   | precompute | 8 h | 3 h |
   | monitor | 15 min | 10 min |
   | prepare | 8 h | 4 h |

   The longest normal gap between ECMWF cycles is about 7 h (14:37 to 21:44 UTC); between prepare jobs about
   7 h (05:00 SMN 00z to 12:00 CAMS 00z).
9. **Build:** `docker compose build`.
10. **First keys:** the monitor key and the partner's sandbox key. Each new key is written once to a file only root
    and uid 10001 can read:
    ```
    docker run --rm -v /etc/gotime/keys:/run/gotime/keys gotime:latest gotime-api keys create --partner monitor --mode sandbox
    docker run --rm -v /etc/gotime/keys:/run/gotime/keys gotime:latest gotime-api keys create --partner partner-app --mode sandbox
    ```
    - Put the monitor key into `GOTIME_MONITOR_KEY` in `/etc/gotime/gotime.env`.
    - Send the partner's key over a secure channel (not e-mail in plain text).
    - Then delete both `new_key_*.txt` files.
11. **Start:** `docker compose up -d`. The scheduler fetches the newest cycle of each forecast at once, then
    precomputes, then prepares the newest SMN WRF and CAMS global runs and the climate cells (first start
    about 20 min). Follow it with `docker compose logs -f scheduler`. `/v1/ready` turns 200 once what the
    serving mode needs is there.
12. **Check:** `curl https://<domain>/v1/ready`. Then run the Postman collection with the partner environment
    (`docs/postman/`) and a sandbox key; the "Sandbox" folder must pass.

## Updating

```
cd /opt/gotime && git pull && docker compose build && docker compose up -d
```

The API reloads the snapshot by itself. A new SandboxEngine version makes the API refuse snapshots built
by the old version, until the next precompute. To avoid the gap, run
`docker compose exec scheduler gotime-api precompute --force` right after the update.

## Rotating keys

- **Partner API key:** create a new key (step 10), give it to the partner, and once they have switched,
  revoke the old one:
  ```
  docker run --rm -v /etc/gotime/keys:/run/gotime/keys gotime:latest gotime-api keys revoke <key_id>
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
| prepare `/fail`: `<source>\|<run> not prepared by ...` | an SMN WRF or CAMS global run did not arrive complete within its window (the reason says which step: `run published`, `prepare`, or `QualityFailed` with the problems) | `cat /data/ops/prepare_state.json` and `/data/prepared/<source>/status.json`; `/v1/conditions` keeps serving the previous run (`degraded`, later `unavailable`) |
| prepare `/fail`: `climate\|... not prepared by ...` | ERA5 cells could not be fetched (CDS down or queue full) | `gotime-data prepare climate` by hand; check the CDS queue |
| monitor `/fail`: `/v1/ready 503 data-unavailable` (conditions) | a prepared store is missing or too old | see the prepare alerts; run the prepare command by hand |
| monitor `/fail`: `/v1/conditions: smn_wrf degraded` (or rejected, run quality) | the newest prepared run is older than 18 h (SMN) / 24 h (CAMS), or a newer run was rejected | see the prepare alerts |
| monitor `/fail`: `request failed` or ping missing | the API or the monitor is down | `docker compose ps`, `docker compose logs api` |
| GitHub issue "Source check failing: X" | the nightly live check of source X failed (access, key, licence or format change) | read the issue; it closes itself when the source passes again |
| CI red on a pull request | lint, tests, contract, golden files, audit, Docker build or Newman failed | open the run; do not merge until green |

## Backups and restore

- **What:** `archive/` and `meta/` from the storage root, plus `climatology/`. `live/` and `raw/` are
  rebuilt from the sources; snapshots are rebuilt by precompute.
- **When:** daily at 03:45 UTC, incrementally, to `/srv/gotime/backup` (`GOTIME_BACKUP_TARGET`). Off-site
  later: set the target to `s3://bucket/prefix` and add `s3fs` to the dependencies.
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

## Logs and metrics

- All containers log JSON lines to stdout (`docker compose logs`). Each is limited to 5 × 20 MB per container.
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
   uv run gotime-data prepare climate        # 11 cities, ~1 min per new cell (CDS); then cached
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
  `local_climate` `unavailable` (`not_prepared`). Add a city to `config/climate_cities.yaml` and run
  `prepare climate` to cover it.
- Rate limits and key checks are the same as on the server; the request log (stdout) holds no coordinates.
