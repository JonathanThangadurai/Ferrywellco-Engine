"""The GOTime API (FastAPI, kept thin): routes, auth, rate limits, request ids, errors, caching headers.

/v1/guidance and /v1/coverage only read the in-memory snapshot; they never read Parquet, download data or
run the expensive part of an engine (docs/api-design.md). /v1/conditions (Argentina test endpoint) reads
the prepared stores and the climate cache (conditions.py). Logic lives in guidance.py, locations.py,
freshness.py and conditions.py.

settings.serving_mode (guidance | conditions | both) decides which of these routes exist (the others
answer 404) and what /v1/ready checks: the snapshot, the prepared stores, or both.
"""

import logging
import os
import re
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .auth import KeyRecord, KeyStore
from .conditions import build as build_conditions
from .conditions import parse_query, prepared_ready
from .guidance import coverage, etag, handle, max_age_s
from .logs import ACCESS, setup_logging
from .metrics import Metrics
from .models import parse_request
from .problems import Problem, problem_response
from .ratelimit import RateLimiter
from .settings import Settings, load_settings
from .snapshots import Loaded, SnapshotStore

REQUEST_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
METRICS_EVERY_S = 60
log = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    clock: Callable[[], datetime] | None = None,
    stores: dict[str, SnapshotStore] | None = None,
    keys: KeyStore | None = None,
    reload_in_background: bool = True,
) -> FastAPI:
    settings = settings or load_settings()
    clock = clock or (lambda: datetime.now(UTC))
    keys = keys or KeyStore(settings.keys_file, settings.keys_reload_s)
    limiter = RateLimiter()
    metrics = Metrics()
    if not settings.serves_guidance:
        stores = {}  # conditions only: no snapshot is loaded or needed
    elif stores is None:
        stores = {mode: SnapshotStore(mode) for mode in settings.modes}
        for store in stores.values():
            store.reload()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """Check for a new snapshot every few seconds in a background thread (off the request path)."""
        stop = threading.Event()

        def loop():
            last_metrics = time.monotonic()
            while not stop.wait(settings.snapshot_reload_s):
                for store in stores.values():
                    store.reload()
                if time.monotonic() - last_metrics >= METRICS_EVERY_S:
                    last_metrics = time.monotonic()
                    current = {mode: store.current for mode, store in stores.items()}
                    ACCESS.info("metrics", extra={"fields": metrics.flush(current, clock())})

        if reload_in_background:
            threading.Thread(target=loop, name="snapshot-reload", daemon=True).start()
        yield
        stop.set()

    app = FastAPI(
        title="GOTime API",
        version="0.5.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings, app.state.stores, app.state.keys = settings, stores, keys

    @app.middleware("http")
    async def request_frame(request: Request, call_next):
        """Request id, unhandled errors as problem+json, and one JSON log line per request."""
        given = request.headers.get("x-request-id", "")
        rid = given if REQUEST_ID.match(given) else uuid.uuid4().hex
        request.state.request_id, request.state.log = rid, {}
        t0 = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            log.exception("unhandled error", extra={"fields": {"request_id": rid}})
            response = problem_response(Problem(500, "internal-error"), rid)
            request.state.log["code"] = "internal-error"
        response.headers["X-Request-ID"] = rid
        fields = {
            "request_id": rid,
            "method": request.method,
            "route": request.url.path,
            "status": response.status_code,
            "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
            **request.state.log,
        }
        ACCESS.info("request", extra={"fields": fields})
        metrics.record(response.status_code, fields["latency_ms"])
        return response

    @app.exception_handler(Problem)
    async def on_problem(request: Request, p: Problem):
        request.state.log["code"] = p.code
        if p.status >= 500 and p.__cause__ is not None:
            log.error(
                "%s", p.code, exc_info=p.__cause__, extra={"fields": {"request_id": request.state.request_id}}
            )
        return problem_response(p, request.state.request_id)

    @app.exception_handler(StarletteHTTPException)
    async def on_http_error(request: Request, e: StarletteHTTPException):
        code = {404: "not-found", 405: "method-not-allowed"}.get(e.status_code, "invalid-request")
        return await on_problem(request, Problem(e.status_code, code))

    def check_key(request: Request) -> KeyRecord:
        """Key -> rate limit (endpoints that do not need a snapshot)."""
        key = keys.verify(request.headers.get("authorization"))
        request.state.log.update(key_id=key.key_id, mode=key.mode)
        limiter.check(
            key.key_id, key.rate_per_minute or settings.rate_per_minute, key.rate_burst or settings.rate_burst
        )
        return key

    def authorise(request: Request) -> tuple[KeyRecord, Loaded]:
        """Key -> rate limit -> the snapshot for the key's mode."""
        key = check_key(request)
        store = stores.get(key.mode)
        loaded = store.current if store else None
        if loaded is None:
            raise Problem(503, "snapshot-unavailable", headers={"Retry-After": "60"})
        return key, loaded

    async def read_body(request: Request) -> bytes:
        """The body, refusing anything over max_body_bytes without reading it all."""
        limit = settings.max_body_bytes
        if int(request.headers.get("content-length") or 0) > limit:
            raise Problem(413, "payload-too-large")
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > limit:
                raise Problem(413, "payload-too-large")
        return body

    @app.get("/v1/health")
    def health():
        return {"status": "ok"}

    @app.get("/v1/ready")
    def ready():
        """503 unless what this serving mode needs is there: a recent snapshot, prepared stores, or both."""
        now = clock()
        body = {"status": "ready", "serving_mode": settings.serving_mode}
        if settings.serves_guidance:
            body |= snapshot_ready(now)
        if settings.serves_conditions:
            body["prepared"] = prepared_ready(now)
        return body

    def snapshot_ready(now: datetime) -> dict:
        ages = []
        for mode in settings.modes:
            loaded = stores[mode].current if mode in stores else None
            if loaded is None:
                raise Problem(503, "snapshot-unavailable", headers={"Retry-After": "60"})
            age = (now - loaded.created_utc).total_seconds()
            if age > settings.ready_max_snapshot_age_h * 3600:
                raise Problem(
                    503,
                    "snapshot-unavailable",
                    detail="The newest snapshot is too old.",
                    headers={"Retry-After": "300"},
                )
            ages.append((age, loaded.id))
        age, sid = max(ages)
        return {"snapshot_id": sid, "snapshot_age_s": int(max(age, 0))}

    if settings.serves_guidance:
        add_guidance_routes(app, authorise, read_body, settings, clock)
    if settings.serves_conditions:
        add_conditions_route(app, check_key, settings, clock)
    return app


def add_guidance_routes(app: FastAPI, authorise, read_body, settings: Settings, clock) -> None:
    """/v1/coverage and /v1/guidance (serving modes guidance and both)."""

    @app.get("/v1/coverage")
    def get_coverage(request: Request):
        _, loaded = authorise(request)
        tag = f'W/"{loaded.id}"'
        if request.headers.get("if-none-match") == tag:
            return Response(status_code=304, headers={"ETag": tag})
        return JSONResponse(coverage(loaded, settings, clock()), headers={"ETag": tag})

    @app.post("/v1/guidance")
    async def post_guidance(request: Request):
        _, loaded = authorise(request)
        req = parse_request(await read_body(request))
        now = clock()
        body, fields = handle(req, loaded, settings, now, request.state.request_id)
        request.state.log.update(fields)
        headers = {"ETag": etag(loaded, req), "Cache-Control": f"private, max-age={max_age_s(loaded, now)}"}
        if request.headers.get("if-none-match") == headers["ETag"]:
            return Response(status_code=304, headers=headers)
        return JSONResponse(body, headers=headers)


def add_conditions_route(app: FastAPI, check_key, settings: Settings, clock) -> None:
    """/v1/conditions (serving modes conditions and both)."""

    @app.get("/v1/conditions")
    def get_conditions(request: Request):
        """Sync on purpose: FastAPI runs it in a worker thread (it reads files, ~0.15 s).

        No ETag and no 304: the answer changes with the clock and the prepared stores, not with a snapshot.
        """
        check_key(request)
        lat, lon, hours = parse_query(request.query_params)
        body, fields = build_conditions(lat, lon, hours, settings, clock(), request.state.request_id)
        request.state.log.update(fields)
        return JSONResponse(body, headers={"Cache-Control": "private, max-age=300"})


def add_local_docs(app: FastAPI) -> None:
    """Swagger UI at /docs on top of docs/openapi.yaml, for trying the API on a laptop (GOTIME_ENV=local).

    Off everywhere else: production serves only /v1/* (and Caddy only proxies /v1/*).
    """
    from fastapi.openapi.docs import get_swagger_ui_html
    from fastapi.responses import HTMLResponse, PlainTextResponse

    from gotime_data.config import REPO_ROOT

    spec = (REPO_ROOT / "docs" / "openapi.yaml").read_text()

    @app.get("/openapi.yaml", include_in_schema=False)
    def openapi_yaml() -> PlainTextResponse:
        return PlainTextResponse(spec, media_type="application/yaml")

    @app.get("/docs", include_in_schema=False)
    def docs() -> HTMLResponse:
        return get_swagger_ui_html(openapi_url="/openapi.yaml", title="GOTime API (local)")


def serve_app() -> FastAPI:
    """Factory for uvicorn (`gotime-api serve`): JSON logs in every worker process, then the app.

    GOTIME_TEST_NOW (ISO time) fixes the clock for end-to-end tests against a fixed snapshot. It is refused
    unless GOTIME_ENV=test, so it can never be switched on by accident in production.
    GOTIME_ENV=local adds the Swagger UI at /docs (add_local_docs).
    """
    setup_logging()
    fixed = os.environ.get("GOTIME_TEST_NOW")
    if fixed:
        if os.environ.get("GOTIME_ENV") != "test":
            raise RuntimeError("GOTIME_TEST_NOW is only allowed with GOTIME_ENV=test")
        now = datetime.fromisoformat(fixed)
        log.warning("TEST MODE: the clock is fixed at %s", now.isoformat())
        return create_app(clock=lambda: now)
    app = create_app()
    if os.environ.get("GOTIME_ENV") == "local":
        add_local_docs(app)
    return app
