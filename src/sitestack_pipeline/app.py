"""Builds the ASGI app: /health, the MCP endpoint, the poller, behind the bearer check."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from .auth import BearerAuthMiddleware
from .config import Settings
from .jira import JiraClient
from .mcp_app import build_mcp
from .routines import RoutineClient
from .service import Pipeline
from .store import Store

logger = logging.getLogger(__name__)

_HEALTH_GRACE_SECONDS = 60


def build_pipeline(
    settings: Settings,
    jira_http: httpx.AsyncClient | None = None,
    routine_http: httpx.AsyncClient | None = None,
) -> Pipeline:
    """Wire the clients. Tests pass clients with mocked transports; production passes none."""
    timeout = httpx.Timeout(settings.http_timeout_seconds, connect=10.0)
    jira_http = jira_http or httpx.AsyncClient(
        base_url=settings.jira_base_url,
        auth=httpx.BasicAuth(settings.jira_email, settings.jira_api_token),
        headers={"Accept": "application/json"},
        timeout=timeout,
    )
    # Redirects stay off (the httpx default): a redirect must never carry the bearer token away.
    routine_http = routine_http or httpx.AsyncClient(timeout=timeout)
    records = Store(settings.db_path)
    recovered = records.recover_pending()
    if recovered:
        logger.warning("marked interrupted fires as unknown", extra={"count": recovered})
    pipeline = Pipeline(
        settings,
        records,
        JiraClient(jira_http),
        RoutineClient(routine_http, dict(settings.routines)),
    )
    pipeline.http_clients = (jira_http, routine_http)
    return pipeline


def _healthy(pipeline: Pipeline, started: datetime, poller: asyncio.Task[None] | None) -> bool:
    if poller is not None and poller.done():
        return False
    allowed = 3 * pipeline.settings.poll_interval_seconds + _HEALTH_GRACE_SECONDS
    now = datetime.now(UTC)
    if pipeline.last_ok_at is None:
        return (now - started).total_seconds() < allowed
    last_ok = datetime.fromisoformat(pipeline.last_ok_at.replace("Z", "+00:00"))
    return (now - last_ok).total_seconds() < allowed


def create_app(pipeline: Pipeline, *, run_poller: bool = True) -> Starlette:
    mcp = build_mcp(pipeline)
    mcp_app = mcp.streamable_http_app()
    started = datetime.now(UTC)
    poller: asyncio.Task[None] | None = None

    async def health(_: Request) -> JSONResponse:
        ok = _healthy(pipeline, started, poller)
        body = {
            "status": "ok" if ok else "degraded",
            "dry_run": pipeline.settings.dry_run,
            "paused": pipeline.store.is_paused(),
            "last_poll_ok_at": pipeline.last_ok_at,
        }
        return JSONResponse(body, status_code=200 if ok else 503)

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        nonlocal poller
        async with mcp.session_manager.run():
            if run_poller:
                poller = asyncio.create_task(pipeline.run_poller())
            logger.info(
                "pipeline started",
                extra={"dry_run": pipeline.settings.dry_run, "paused": pipeline.store.is_paused()},
            )
            try:
                yield
            finally:
                if poller is not None:
                    poller.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await poller
                for client in pipeline.http_clients:
                    await client.aclose()
                pipeline.store.close()

    return Starlette(
        routes=[Route("/health", health), Mount("/", app=mcp_app)],
        middleware=[
            Middleware(
                BearerAuthMiddleware,
                secret=pipeline.settings.mcp_auth_secret,
                public_paths=frozenset({"/health"}),
            )
        ],
        lifespan=lifespan,
    )
