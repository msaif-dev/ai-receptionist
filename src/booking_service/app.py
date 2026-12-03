"""FastAPI application: booking tools, voice webhooks, chat, dashboard and admin API."""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import anyio
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import text

from booking_service import __version__, outbox, scheduler
from booking_service.api import admin_router, tools_router
from booking_service.chat import router as chat_router
from booking_service.dashboard import router as dashboard_router
from booking_service.db import get_engine, init_engine, run_migrations, session_scope, startup_lock
from booking_service.oauth import router as oauth_router
from booking_service.portal import router as portal_router
from booking_service.privacy import configure_logging
from booking_service.settings import get_settings, validate_for_startup
from booking_service.tenant_config import sync_from_dir
from booking_service.voice import router as voice_router

log = logging.getLogger("booking_service")


def startup(run_background: bool = True) -> None:
    s = get_settings()
    configure_logging(s.log_level, s.mask_pii_in_logs)
    for w in validate_for_startup(s):  # raises in production on blocking problems
        log.warning("config: %s", w)
    with startup_lock(s.database_url):
        run_migrations(s.database_url)
        init_engine(s.database_url)
        if s.sync_tenants_on_startup:
            with session_scope() as sess:
                ids = sync_from_dir(sess, s.tenants_dir)
            if ids:
                log.info("seeded tenants from YAML: %s", ", ".join(ids))
    if run_background:
        outbox.start_worker()
        if s.scheduler_enabled:
            scheduler.start()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Enough worker threads for 50 concurrent calls plus chat (NFR-18).
    anyio.to_thread.current_default_thread_limiter().total_tokens = 100
    startup(run_background=get_settings().app_env != "test")
    yield
    outbox.stop_worker()
    scheduler.stop()


app = FastAPI(title="AI Receptionist", version=__version__, lifespan=lifespan)
app.include_router(tools_router)
app.include_router(voice_router)
app.include_router(chat_router)
app.include_router(admin_router)
app.include_router(dashboard_router)
app.include_router(portal_router)
app.include_router(oauth_router)


@app.middleware("http")
async def timing(request: Request, call_next: Any) -> Any:
    t0 = time.perf_counter()
    response = await call_next(request)
    response.headers["X-Response-Time-ms"] = f"{(time.perf_counter() - t0) * 1000:.0f}"
    return response


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse("/docs")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "version": __version__}


@app.get("/ready")
def ready() -> JSONResponse:
    try:
        with get_engine().connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:
        return JSONResponse({"status": "unavailable", "error": type(exc).__name__}, status_code=503)
    return JSONResponse({"status": "ready"})
