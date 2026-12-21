import logging
from pathlib import Path

from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi import Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api.webhook import router as webhook_router, staff_router
from app.api.conversation import router as conversation_router
from app.api.export import router as export_router
from app.api.privacy import router as privacy_router
from app.api.debug import router as debug_router
from app.api.demo import router as demo_router
from app.api.auth import router as auth_router
from app.api.analytics import router as analytics_router
from app.api.branding import router as branding_router
from app.config.settings import settings
from app.database.session import init_db
from app.models.schemas import HealthOut
from app.services.logging_config import configure_logging

configure_logging(environment=settings.environment, debug=settings.debug)
logger = logging.getLogger(__name__)


def check_api_key_configured() -> None:
    """Raise RuntimeError if API_KEY is unset — never silently skip auth.

    An empty API_KEY means every webhook request is unauthenticated in
    single-tenant mode (``authenticate_request`` short-circuits). That is
    unacceptable once real client lead data flows through the app.
    """
    if not settings.api_key:
        raise RuntimeError(
            "API_KEY must be set. Generate one with: "
            'python -c "import secrets; print(secrets.token_urlsafe(32))"'
        )


def check_demo_token_secret_configured() -> None:
    """Raise RuntimeError if DEMO_TOKEN_SECRET is unset.

    ``/demo/token`` has no feature flag, so an empty secret means demo tokens
    can never be verified — a silent misconfiguration. Always require it.
    """
    if not settings.demo_token_secret:
        raise RuntimeError(
            "DEMO_TOKEN_SECRET must be set. Generate one with: "
            'python -c "import secrets; print(secrets.token_hex(32))"'
        )


def check_allowed_origins_production() -> None:
    """Raise RuntimeError if a wildcard origin is allowed in a context where
    real multi-tenant data flows: ENV=production or AUTH_ENABLED=true."""
    if "*" in (settings.allowed_origins or []) and (
        settings.environment == "production" or settings.auth_enabled
    ):
        raise RuntimeError(
            "ALLOWED_ORIGINS must not contain '*' when ENV=production or "
            "AUTH_ENABLED=true. List the explicit dashboard origins instead."
        )


check_api_key_configured()
check_demo_token_secret_configured()
check_allowed_origins_production()


def production_guards():
    if settings.environment.strip().lower() != "production":
        return
    if settings.environment != "production" or settings.debug or not settings.auth_enabled:
        raise RuntimeError(
            "Production requires ENVIRONMENT=production, authentication and debug off"
        )
    for field in ("jwt_secret_key", "demo_token_secret", "crm_encryption_key", "api_key"):
        if not getattr(settings, field).strip():
            raise RuntimeError(field.upper() + " required in production")
    if not settings.allowed_origins or any(
        not origin.strip() or "*" in origin for origin in settings.allowed_origins
    ):
        raise RuntimeError("Production requires explicit allowed origins")


def scrub_event(event, hint):
    safe = {
        key: event[key]
        for key in ("event_id", "timestamp", "environment", "level", "release", "platform")
        if key in event
    }
    safe["message"] = "Application error"
    for entry in event.get("exception", {}).get("values", []):
        safe["exception"] = {
            "values": [{"type": entry.get("type", "Error"), "value": "Details removed"}]
        }
    return safe


_redis_client = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _redis_client
    production_guards()
    logger.info(
        "Starting Lead Qualification Agent (vertical=%s, business_name=%s, environment=%s)...",
        settings.vertical,
        settings.business_name,
        settings.environment,
    )
    if settings.database_url and settings.environment != "production":
        try:
            await init_db()
            logger.info("Database initialized")
        except Exception as e:
            logger.warning("Database unavailable, running without persistence: %s", e)

    # Initialize Redis on startup
    if settings.redis_url:
        try:
            from app.services.redis import get_redis

            _redis_client = await get_redis()
            if _redis_client:
                logger.info("Redis initialized at startup")
            else:
                logger.info("Redis unavailable (starting without it)")
        except Exception as e:
            logger.warning("Redis initialization failed: %s", e)

    # Initialize Sentry in production
    if settings.environment == "production" and settings.sentry_dsn:
        try:
            import sentry_sdk

            sentry_sdk.init(
                dsn=settings.sentry_dsn,
                environment=settings.environment,
                before_send=scrub_event,
                send_default_pii=False,
                traces_sample_rate=0.0,
                profiles_sample_rate=0.0,
            )
            logger.info("Sentry initialized for environment=%s", settings.environment)
        except Exception as e:
            logger.warning("Sentry initialization failed: %s", e)

    # Start the daily analytics rollup scheduler (once at startup, then
    # every day at 00:00 UTC). Never blocks startup — runs as a background task.
    if settings.database_url:
        from app.services.rollup_scheduler import start_daily_rollup_scheduler

        start_daily_rollup_scheduler()

    yield

    logger.info("Shutting down Lead Qualification Agent...")
    from app.services.rollup_scheduler import stop_daily_rollup_scheduler

    await stop_daily_rollup_scheduler()
    if _redis_client:
        try:
            from app.services.redis import close_redis

            await close_redis()
            logger.info("Redis connection closed")
        except Exception:
            pass


app = FastAPI(
    title=settings.app_name,
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins or [],
    allow_credentials=settings.allowed_origins not in ([], ["*"]),
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def add_request_id(request: Request, call_next):
    import uuid

    request_id = str(uuid.uuid4())
    request.state.request_id = request_id
    response = await call_next(request)
    logger.info(
        "http_response status=%s",
        response.status_code,
        extra={
            "request_id": request_id,
            "tenant_id": str(getattr(request.state, "tenant_id", None)),
        },
    )
    response.headers["X-Request-ID"] = request_id
    return response


@app.middleware("http")
async def resolve_tenant_from_domain(request: Request, call_next):
    """Auto-detect tenant from Host header if not already set by auth."""
    if getattr(request.state, "tenant_id", None) is None:
        host = request.headers.get("host")
        if host:
            from app.services.domain import resolve_tenant_from_host

            try:
                tid = await resolve_tenant_from_host(host)
                if tid:
                    request.state.tenant_id = tid
            except Exception:
                pass
    response = await call_next(request)
    return response


class BodyLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS"):
            return await self.app(scope, receive, send)
        body = bytearray()
        while True:
            packet = await receive()
            if packet["type"] == "http.disconnect":
                return
            chunk = packet.get("body", b"")
            if len(body) + len(chunk) > settings.max_body_bytes:
                return await JSONResponse({"detail": "Body too large"}, 413)(scope, receive, send)
            body.extend(chunk)
            if not packet.get("more_body"):
                break
        sent = False

        async def replay():
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, send)


app.add_middleware(BodyLimit)
app.include_router(webhook_router)
app.include_router(staff_router)
app.include_router(conversation_router)
app.include_router(export_router)
app.include_router(privacy_router)
app.include_router(auth_router)
app.include_router(demo_router)
if settings.debug and settings.environment != "production":
    app.include_router(debug_router)
app.include_router(analytics_router)
app.include_router(branding_router)
if settings.stripe_enabled:
    from app.api.billing import router as billing_router

    app.include_router(billing_router)


# ── Static marketing pages (hosted from repo root `static/`) ──
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/case-studies.html", include_in_schema=False)
async def case_studies_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "case-studies.html", media_type="text/html")


@app.get("/demo-realestate", include_in_schema=False)
async def demo_realestate_page() -> FileResponse:
    return FileResponse(
        STATIC_DIR.parent / "legacy-demos" / "demo-realestate-pro.html", media_type="text/html"
    )


@app.get("/demo-insurance", include_in_schema=False)
async def demo_insurance_page() -> FileResponse:
    return FileResponse(
        STATIC_DIR.parent / "legacy-demos" / "demo-insurance-pro.html", media_type="text/html"
    )


@app.get("/health", response_model=HealthOut)
async def health_check() -> HealthOut:
    migrations = worker = False
    db_ok = False
    redis_ok = False

    if settings.database_url:
        from sqlalchemy import text
        from app.database.session import async_session_factory

        try:
            async with async_session_factory() as s:
                await s.execute(text("SELECT 1"))
                db_ok = True
                from alembic.config import Config
                from alembic.script import ScriptDirectory

                head = ScriptDirectory.from_config(Config("alembic.ini")).get_current_head()
                migrations = (
                    await s.execute(text("SELECT version_num FROM alembic_version"))
                ).scalar_one() == head
        except Exception as e:
            logger.warning("Health check: DB unavailable: %s", e)

    if settings.redis_url:
        try:
            from app.services.redis import is_redis_available

            redis_ok = await is_redis_available()
            if redis_ok:
                from app.services.redis import get_redis

                worker = bool(await (await get_redis()).exists("crm:heartbeat"))
        except Exception:
            redis_ok = False

    all_ok = (db_ok if settings.database_url else True) and (
        redis_ok if settings.redis_url else True
    )
    if settings.environment == "production":
        all_ok = bool(db_ok and redis_ok and worker and migrations)
    result = HealthOut(
        migrations=migrations,
        crm_worker=worker,
        status="ok" if all_ok else "degraded",
        version="1.0.0",
        database=db_ok,
        redis=redis_ok,
    )
    if not all_ok and settings.environment == "production":
        return JSONResponse(result.model_dump(), 503)
    return result


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=settings.debug)


def valid_fallback(value):
    import re
    from urllib.parse import urlsplit

    if re.fullmatch(r"tel:\+?[1-9]\d{6,14}", value):
        return True
    if re.search(r"[\s\\\x00-\x1f\x7f@]", value):
        return False
    try:
        url = urlsplit(value)
        return bool(
            url.scheme == "https"
            and url.hostname
            and re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", url.hostname)
            and url.port in (None, 443)
        )
    except ValueError:
        return False


@app.get("/intake", include_in_schema=False)
async def intake(k: str = "", fb: str = ""):
    from app.database.session import async_session_factory
    from app.database.crud import get_organization_by_widget_key
    from fastapi.responses import HTMLResponse, PlainTextResponse
    from html import escape
    from string import Template
    import secrets
    import re

    async with async_session_factory() as db:
        org = await get_organization_by_widget_key(db, k) if k and len(k) <= 128 else None
    if not org:
        return PlainTextResponse("Not found", 404)
    if fb and not valid_fallback(fb):
        return PlainTextResponse("Invalid fallback", 400)
    origins = settings.intake_frame_origins.get(str(org.id), [])
    ancestors = (
        " ".join(o for o in origins if re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?", o))
        or "'none'"
    )
    nonce = secrets.token_urlsafe(24)
    fallback = (
        f'<a href="{escape(fb)}">Contact the team directly</a>'
        if fb
        else "You can also use the contact page on our website."
    )
    html = Template((STATIC_DIR / "intake.html").read_text(encoding="utf-8-sig")).substitute(
        brand=escape(org.brand_name or org.name), fallback=fallback, nonce=nonce
    )
    return HTMLResponse(
        html,
        headers={
            "Content-Security-Policy": f"default-src 'self'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; base-uri 'none'; object-src 'none'; form-action 'none'; frame-ancestors {ancestors}",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-store",
        },
    )
