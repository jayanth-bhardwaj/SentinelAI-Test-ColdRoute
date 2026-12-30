"""FastAPI application factory with security headers, health, and readiness probes."""

from __future__ import annotations

import logging
import time
import uuid

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import text

from coldroute.api.routes_admin import router as admin_router
from coldroute.api.routes_auth import router as auth_router
from coldroute.api.routes_device import router as device_router
from coldroute.api.routes_incidents import router as incidents_router
from coldroute.api.routes_trips import router as trips_router
from coldroute.config import get_settings
from coldroute.logging_utils import configure_logging, log_safe
from coldroute.storage.db import get_session_factory

logger = logging.getLogger("coldroute.api")


def create_app() -> FastAPI:
    configure_logging()
    app = FastAPI(
        title="ColdRoute API",
        version="0.1.0",
        description="Distributed cold-chain monitoring and dispatch API (private staging)",
    )

    @app.middleware("http")
    async def request_context_middleware(request: Request, call_next):
        request_id = uuid.uuid4().hex[:16]
        t0 = time.monotonic()
        try:
            response: Response = await call_next(request)
        except Exception:
            log_safe(
                logger,
                logging.ERROR,
                "unhandled_api_error",
                service="api",
                request_id=request_id,
                status=500,
            )
            return JSONResponse(
                status_code=500,
                content={
                    "code": "internal_error",
                    "message": "An unexpected error occurred",
                    "request_id": request_id,
                },
            )
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        log_safe(
            logger,
            logging.INFO,
            "http_request",
            service="api",
            request_id=request_id,
            status=response.status_code,
            latency_ms=elapsed_ms,
        )
        return response

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException):
        request_id = uuid.uuid4().hex[:16]
        if isinstance(exc.detail, dict):
            payload = dict(exc.detail)
        else:
            payload = {"code": "http_error", "message": str(exc.detail)}
        payload.setdefault("request_id", request_id)
        return JSONResponse(status_code=exc.status_code, content=payload, headers=exc.headers)

    @app.get("/health", tags=["health"])
    def health() -> dict:
        settings = get_settings()
        return {"status": "ok", "service": "coldroute-api", "env": settings.env}

    @app.get("/ready", tags=["health"])
    def ready() -> dict:
        settings = get_settings()
        degraded: list[str] = []
        session = get_session_factory()()
        try:
            # Verify writable DB access + current migration revision
            session.execute(text("SELECT 1")).scalar_one()
            rev = session.execute(
                text("SELECT version_num FROM alembic_version LIMIT 1")
            ).scalar_one_or_none()
            if rev is None:
                raise RuntimeError("No migration revision applied")

            # Non-blocking degraded signals
            gauges = session.execute(
                text(
                    "SELECT oldest_work_age_seconds, missing_contact_count, "
                    "pending_export_count, held_export_count, dropped_export_count "
                    "FROM telemetry_gauges"
                )
            ).mappings().first()
            mail_issues = session.execute(
                text(
                    "SELECT COUNT(*) FROM notification_jobs "
                    "WHERE status IN ('failed', 'uncertain')"
                )
            ).scalar_one()
            if mail_issues and int(mail_issues) > 0:
                degraded.append("notification_failures")
            if gauges and int(gauges["oldest_work_age_seconds"] or 0) > settings.overdue_work_seconds:
                degraded.append("rules_delayed")
            if gauges and int(gauges["held_export_count"] or 0) > 0:
                degraded.append("telemetry_held")
            return {
                "status": "degraded" if degraded else "ready",
                "db": "ok",
                "migration": rev,
                "degraded": degraded,
                "oldest_work_age_seconds": int(gauges["oldest_work_age_seconds"] or 0) if gauges else 0,
                "missing_contact_count": int(gauges["missing_contact_count"] or 0) if gauges else 0,
                "pending_export_count": int(gauges["pending_export_count"] or 0) if gauges else 0,
                "held_export_count": int(gauges["held_export_count"] or 0) if gauges else 0,
                "notification_issues": int(mail_issues or 0),
                "telemetry_enabled": settings.telemetry_enabled,
            }
        except Exception as exc:
            log_safe(
                logger,
                logging.ERROR,
                "readiness_failed",
                service="api",
                reason=type(exc).__name__,
            )
            raise HTTPException(
                status_code=503,
                detail={"code": "not_ready", "message": "Database or migrations not ready"},
            ) from exc
        finally:
            session.close()

    app.include_router(auth_router)
    app.include_router(device_router)
    app.include_router(trips_router)
    app.include_router(incidents_router)
    app.include_router(admin_router)

    return app


app = create_app()
