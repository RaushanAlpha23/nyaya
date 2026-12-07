"""FastAPI application.

Run locally (from the repo root, with PYTHONPATH=src or an editable install):
    uvicorn nyaya.main:app --reload
"""

import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request, Response
from sqlalchemy.ext.asyncio import AsyncEngine

from nyaya.api import routes_auth, routes_clausetree, routes_documents, routes_health
from nyaya.config import get_settings
from nyaya.db import make_engine
from nyaya.health import Check, default_checks
from nyaya.logging_setup import bind_tenant, configure_from_settings, request_id_var
from nyaya.ratelimit import RateLimiter, make_redis_client
from nyaya.tracing import configure_tracing

log = logging.getLogger("nyaya.access")

# A client may suggest a request id (for example a load balancer or a front end). Only accept a
# short, boring value: the id is written to logs, to audit_log and into a response header, so
# anything long or containing odd characters could be used to pollute them.
_REQUEST_ID_PATTERN = re.compile(r"[A-Za-z0-9._-]{8,64}")
_QUIET_PATHS = {"/health"}  # polled constantly by Docker and load balancers; log at DEBUG only


def create_app(
    engine: AsyncEngine | None = None,
    readiness_checks: dict[str, Check] | None = None,
    limiter: RateLimiter | None = None,
) -> FastAPI:
    settings = get_settings()
    configure_from_settings(settings)
    configure_tracing(settings)

    owns_engine = engine is None
    owns_limiter = limiter is None

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        redis_client = None
        if owns_engine:
            app.state.engine = make_engine()
        if owns_limiter:
            redis_client = make_redis_client(get_settings().redis_url.get_secret_value())
            app.state.limiter = RateLimiter.from_settings(redis_client)
        yield
        if redis_client is not None:
            await redis_client.aclose()
        if owns_engine:
            await app.state.engine.dispose()

    app = FastAPI(title="Nyaya", lifespan=lifespan)
    app.state.limiter = limiter  # None means no rate limiting (tests); lifespan creates one
    if engine is not None:
        app.state.engine = engine
    app.state.readiness_checks = readiness_checks or default_checks(lambda: app.state.engine)

    @app.middleware("http")
    async def request_context(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        suggested = request.headers.get("x-request-id", "")
        request_id = suggested if _REQUEST_ID_PATTERN.fullmatch(suggested) else uuid4().hex
        request.state.request_id = request_id
        token = request_id_var.set(request_id)
        started = time.perf_counter()

        def fields(status: int) -> dict[str, object]:
            return {
                "method": request.method,
                "path": request.url.path,  # path only: the query string can hold secrets
                "status": status,
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            }

        try:
            try:
                response = await call_next(request)
            except Exception:
                with bind_tenant(getattr(request.state, "tenant_id", None)):
                    log.exception("request failed", extra=fields(500))
                raise
            response.headers["X-Request-ID"] = request_id
            level = logging.DEBUG if request.url.path in _QUIET_PATHS else logging.INFO
            # The tenant id is set deeper in the request (once the token is verified), so read it
            # back from request.state to put it on this line.
            with bind_tenant(getattr(request.state, "tenant_id", None)):
                log.log(level, "request", extra=fields(response.status_code))
            return response
        finally:
            request_id_var.reset(token)

    app.include_router(routes_health.router)
    app.include_router(routes_auth.router)
    app.include_router(routes_documents.router)
    app.include_router(routes_clausetree.router)
    return app


app = create_app()
