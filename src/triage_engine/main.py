"""FastAPI application factory, body-size security middleware, and health/telemetry routes."""

from __future__ import annotations

import math
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from triage_engine import __version__
from triage_engine.ai.router import LLMRouter
from triage_engine.config import Settings, get_settings
from triage_engine.hitl.dispatcher import HITLDispatcher
from triage_engine.hitl.webhook_routes import router as hitl_router
from triage_engine.ingestion.routes import router as inbound_router
from triage_engine.monday.client import (
    MondayAuthError,
    MondayClient,
    MondayRateLimitError,
    MondayTransientError,
)
from triage_engine.pipeline.orchestrator import TriageOrchestrator
from triage_engine.store.sqlite_repo import SQLiteRepository

MAX_WEBHOOK_BYTES = 64 * 1024  # 64 KB hard ceiling on untrusted webhook requests


def create_app(
    *,
    settings: Settings | None = None,
    repo: SQLiteRepository | None = None,
    llm_router: LLMRouter | None = None,
    monday_client: MondayClient | None = None,
) -> FastAPI:
    """Construct configured FastAPI service (supports clean dependency injection in tests)."""
    cfg = settings or get_settings()
    owns_repo = repo is None
    active_repo = repo or SQLiteRepository(cfg.sqlite_db_path)
    active_llm = llm_router or LLMRouter(cfg)
    active_monday = monday_client or MondayClient(cfg)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await active_repo.initialize()
        try:
            yield
        finally:
            if owns_repo:
                await active_repo.close()

    app = FastAPI(
        title="monday.com Bilingual AI Triage Engine",
        version=__version__,
        description=(
            "Deterministic Hebrew/English Inbound Lead, Missed-Call & WhatsApp AI Triage "
            "and Bi-Directional HITL Pipeline for monday.com CRM (GraphQL v2)."
        ),
        lifespan=lifespan,
    )

    app.state.settings = cfg
    app.state.repo = active_repo
    app.state.llm_router = active_llm
    app.state.monday_client = active_monday
    app.state.orchestrator = TriageOrchestrator(
        settings=cfg,
        repo=active_repo,
        llm_router=active_llm,
        monday_client=active_monday,
    )
    app.state.hitl_dispatcher = HITLDispatcher(
        settings=cfg,
        repo=active_repo,
        monday_client=active_monday,
    )

    @app.exception_handler(MondayRateLimitError)
    async def handle_monday_rate_limit(
        _request: Request,
        exc: MondayRateLimitError,
    ) -> JSONResponse:
        retry_after = str(max(1, math.ceil(exc.retry_after_seconds)))
        return JSONResponse(
            status_code=503,
            content={"detail": "Upstream monday.com rate limit exceeded; safe to retry"},
            headers={"Retry-After": retry_after},
        )

    @app.exception_handler(MondayTransientError)
    async def handle_monday_transient(
        _request: Request,
        _exc: MondayTransientError,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content={"detail": "Upstream monday.com transient error; safe to retry"},
        )

    @app.exception_handler(MondayAuthError)
    async def handle_monday_auth(
        _request: Request,
        _exc: MondayAuthError,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=502,
            content={"detail": "Upstream monday.com authentication rejected"},
        )

    @app.middleware("http")
    async def enforce_payload_size_limit(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        content_len = request.headers.get("content-length")
        if content_len:
            try:
                parsed_len = int(content_len)
            except ValueError:
                return JSONResponse(
                    status_code=400,
                    content={"detail": "Invalid Content-Length header"},
                )
            if parsed_len > MAX_WEBHOOK_BYTES:
                return JSONResponse(
                    status_code=413,
                    content={"detail": "Payload exceeds 64KB security ceiling"},
                )
        body = await request.body()
        if len(body) > MAX_WEBHOOK_BYTES:
            return JSONResponse(
                status_code=413,
                content={"detail": "Payload exceeds 64KB security ceiling"},
            )
        return await call_next(request)

    @app.get("/healthz", tags=["ops"])
    async def healthcheck() -> dict[str, object]:
        return {
            "status": "ok",
            "version": __version__,
            "monday_live_mode": active_monday.is_live,
            "llm_mode": cfg.triage_llm_mode,
        }

    @app.get("/api/v1/telemetry", tags=["ops"])
    async def telemetry_summary() -> dict[str, float | int]:
        return await active_repo.get_telemetry_summary()

    app.include_router(inbound_router)
    app.include_router(hitl_router)
    return app


app = create_app()
