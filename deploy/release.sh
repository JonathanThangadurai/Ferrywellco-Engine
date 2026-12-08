#!/usr/bin/env bash
# Release one commit on this server (docs/operations.md, "Releases"):
#
#   deploy/release.sh <commit or tag>   check the env file, build (or reuse) the image gotime:<commit>,
#                                       start it, wait for /v1/ready, run the Newman smoke test; on any
#                                       failure roll back to the previous release
#   deploy/release.sh --check-env       only check the env file (names only, never values)
#   deploy/release.sh --smoke           readiness + smoke test of what is running now (e.g. after a reboot)
#
# The image of the running release is also tagged gotime:current; docker-compose.yml uses it, so a plain
# `docker compose up -d` or a reboot starts the same release. Data, key records and job state live in
# bind mounts outside the containers (GOTIME_DATA, GOTIME_ETC/keys) and survive container replacement.
#
# Settings (environment, all optional):
#   GOTIME_ETC              /etc/gotime: gotime.env, keys/, smoke_key, release/ (current + previous commit)
#   GOTIME_RELEASE_SERVICES services to start (default: every service in docker-compose.yml)
#   GOTIME_SMOKE_KEY_FILE   API key for the smoke test (default $GOTIME_ETC/smoke_key, chmod 600)
#   GOTIME_READY_TIMEOUT_S  how long to wait for /v1/ready (default 600)
set -euo pipefail

# Run from a copy: `git checkout` below may replace this very file while bash is still reading it.
if [ -z "${GOTIME_RELEASE_COPY:-}" ]; then
  repo="$(cd "$(dirname "$0")/.." && pwd)"
  copy="$(mktemp)"
  cp "$0" "$copy"
  GOTIME_RELEASE_COPY="$copy" GOTIME_REPO="$repo" exec bash "$copy" "$@"
fi
trap 'rm -f "$GOTIME_RELEASE_COPY"' EXIT

REPO="$GOTIME_REPO"
ETC="${GOTIME_ETC:-/etc/gotime}"
ENV_FILE="$ETC/gotime.env"
STATE="$ETC/release"
SMOKE_KEY_FILE="${GOTIME_SMOKE_KEY_FILE:-$ETC/smoke_key}"
READY_TIMEOUT_S="${GOTIME_READY_TIMEOUT_S:-600}"
cd "$REPO"

say() { echo "release: $*"; }
fail() { echo "release: FAILED: $*" >&2; exit 1; }

env_value_set() {  # name -> true when the env file sets it to something (the value is never printed)
  grep -Eq "^$1=.+" "$ENV_FILE"
}

services() {
  if [ -n "${GOTIME_RELEASE_SERVICES:-}" ]; then echo "$GOTIME_RELEASE_SERVICES"; else docker compose config --services | tr '\n' ' '; fi
}

serving_mode() {
  sed -n 's/^GOTIME_SERVING_MODE=//p' "$ENV_FILE" | tail -n 1
}

required_names() {  # what the serving mode and the services need
  local mode="$1" svc=" $2 "
  echo GOTIME_SERVING_MODE
  case "$mode" in
    conditions) echo COPERNICUS_KEY ADS_URL CDS_URL ;;
    guidance | both) echo COPERNICUS_KEY ADS_URL CDS_URL KNMI_API_KEY KNMI_EDR_API_KEY OPENAQ_API_KEY ;;
  esac
  case "$svc" in *" caddy "*) echo GOTIME_DOMAIN ACME_EMAIL ;; esac
  case "$svc" in *" monitor "*) echo GOTIME_MONITOR_KEY ;; esac
}

recommended_names() {
  local mode="$1"
  echo HC_PING_MONITOR
  case "$mode" in
    conditions) echo HC_PING_PREPARE_SMN HC_PING_PREPARE_CAMS HC_PING_PREPARE_CLIMATE ;;
    guidance) echo HC_PING_INGEST HC_PING_PRECOMPUTE ;;
    both) echo HC_PING_INGEST HC_PING_PRECOMPUTE HC_PING_PREPARE_SMN HC_PING_PREPARE_CAMS HC_PING_PREPARE_CLIMATE ;;
  esac
}

check_env() {
  [ -f "$ENV_FILE" ] || fail "$ENV_FILE not found"
  local mode missing="" name
  mode="$(serving_mode)"
  case "$mode" in
    guidance | conditions | both) ;;
    *) fail "GOTIME_SERVING_MODE in $ENV_FILE must be guidance, conditions or both" ;;
  esac
  for name in $(required_names "$mode" "$(services)"); do
    env_value_set "$name" || missing="$missing $name"
  done
  [ -z "$missing" ] || fail "required in $ENV_FILE but not set:$missing"
  for name in $(recommended_names "$mode"); do
    env_value_set "$name" || say "warning: $name not set (its heartbeat is skipped)"
  done
  say "env file ok (serving mode $mode)"
}

wait_ready() {
  local waited=0
  until docker compose exec -T api python -c \
    "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/v1/ready', timeout=5)" \
    > /dev/null 2>&1; do
    waited=$((waited + 5))
    [ "$waited" -le "$READY_TIMEOUT_S" ] || return 1
    sleep 5
  done
  say "/v1/ready is 200"
}

smoke() {  # Newman, in a container on the compose network, against the api service directly
  [ -s "$SMOKE_KEY_FILE" ] || { echo "release: no smoke test key at $SMOKE_KEY_FILE" >&2; return 1; }
  local mode net work folders
  mode="$(serving_mode)"
  net="$(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' \
    "$(docker compose ps -q api)" | awk '{print $1}')"
  work="$(mktemp -d)"
  chmod 700 "$work"
  # The key goes into an environment file (mode 600), never onto a command line.
  python3 - "$SMOKE_KEY_FILE" "$work/env.json" <<'PY'
import json, os, sys
key = open(sys.argv[1]).read().strip()
values = {"baseUrl": "http://api:8000", "apiKey": key, "expectFresh": "false"}
fd = os.open(sys.argv[2], os.O_WRONLY | os.O_CREAT, 0o644)
os.write(fd, json.dumps({"name": "release smoke", "values": [
    {"key": k, "value": v, "enabled": True} for k, v in values.items()]}).encode())
os.close(fd)
PY
  case "$mode" in
    conditions) folders=(--folder "Conditions (Argentina)") ;;
    guidance) folders=(--folder "Sandbox") ;;
    both) folders=(--folder "Sandbox" --folder "Conditions (Argentina)") ;;
  esac
  local rc=0
  docker run --rm --network "$net" \
    -v "$REPO/docs/postman:/collection:ro" -v "$work:/work:ro" \
    node:20-alpine npx -y newman@6.2.1 run /collection/gotime.postman_collection.json \
    -e /work/env.json "${folders[@]}" --bail || rc=$?
  rm -rf "$work"
  return "$rc"
}

start() {  # tag -> start that image for the selected services
  # shellcheck disable=SC2046
  GOTIME_TAG="$1" docker compose up -d --no-build --remove-orphans $(services)
}

release() {
  local ref="$1" sha tag previous=""
  check_env
  [ -z "$(git status --porcelain --untracked-files=no)" ] || fail "the checkout at $REPO has local changes"
  sha="$(git rev-parse --verify --quiet "$ref^{commit}" || true)"
  if [ -z "$sha" ]; then
    git fetch --quiet --tags origin
    sha="$(git rev-parse --verify --quiet "$ref^{commit}" || true)"
  fi
  [ -n "$sha" ] || fail "unknown commit or tag: $ref"
  tag="${sha:0:12}"
  mkdir -p "$STATE"
  [ -f "$STATE/current" ] && previous="$(cat "$STATE/current")"
  say "releasing $tag (previous: ${previous:0:12})"

  git checkout --quiet --detach "$sha"
  if docker image inspect "gotime:$tag" > /dev/null 2>&1; then
    say "image gotime:$tag exists"
  else
    docker build --quiet -t "gotime:$tag" . > /dev/null
    say "built gotime:$tag"
  fi
  start "$tag"
  if wait_ready && smoke; then
    docker tag "gotime:$tag" gotime:current
    [ -n "$previous" ] && [ "$previous" != "$sha" ] && echo "$previous" > "$STATE/previous"
    echo "$sha" > "$STATE/current"
    say "OK: gotime:$tag is live"
    return 0
  fi

  echo "release: $tag did not pass readiness and the smoke test" >&2
  if [ -z "$previous" ] || [ "$previous" = "$sha" ]; then
    fail "no previous release to roll back to; $tag stays running (see docker compose logs)"
  fi
  local ptag="${previous:0:12}"
  say "rolling back to $ptag"
  git checkout --quiet --detach "$previous"
  start "$ptag"
  docker tag "gotime:$ptag" gotime:current
  if wait_ready; then
    fail "rolled back to $ptag (ready); $tag was not released"
  fi
  fail "rolled back to $ptag, but /v1/ready is not 200 yet (see docker compose logs)"
}

case "${1:-}" in
  --check-env) check_env ;;
  --smoke) check_env && wait_ready && smoke && say "smoke test passed" ;;
  "" | -h | --help) sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//' ;;
  *) release "$1" ;;
esac
