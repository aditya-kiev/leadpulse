import logging
import time
from collections import defaultdict, deque
from uuid import UUID

from fastapi import Header, HTTPException, Request, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.gemini import demo_rpm_limit
from app.config.settings import settings
from app.database.crud import get_organization_by_widget_key
from app.database.session import get_session
from app.services.auth import decode_token, get_user_by_id
from app.services.demo_tokens import verify_demo_token
from app.services.redis import RedisSlidingWindowRateLimiter

logger = logging.getLogger(__name__)

# Per-IP in-memory fallback used when Redis is unavailable (per-process only).
_webhook_inmem: dict[str, deque[float]] = defaultdict(deque)


def reset_webhook_rate_limits() -> None:
    """Clear in-memory rate-limit state (test helper)."""
    _webhook_inmem.clear()


def _inmem_webhook_allowed(ip: str, limit: int, window: float = 60.0) -> bool:
    now = time.monotonic()
    dq = _webhook_inmem[ip]
    while dq and now - dq[0] > window:
        dq.popleft()
    if len(dq) >= limit:
        return False
    dq.append(now)
    return True


async def rate_limit_webhook(request: Request) -> None:
    """Per-tenant + per-IP rate limiting for public webhook endpoints.

    Uses the shared Redis sliding-window limiter keyed by (tenant_id, client
    IP) so that in multi-tenant deployments one tenant's burst on a shared
    egress IP never exhausts every other tenant's budget (and vice versa).
    Falls back to a per-process in-memory sliding window when Redis is down so
    the webhook is never completely unguarded. Returns 429 with Retry-After
    when the limit (webhook_rpm_limit) is exceeded.
    """
    rpm = settings.webhook_rpm_limit
    if rpm <= 0:
        return
    ip = request.client.host if request.client else "unknown"

    # authenticate_request runs before this dependency (signature order) and
    # stamps request.state.tenant_id for widget/JWT-authenticated requests.
    # Key by tenant when known, else fall back to the raw IP so anonymous
    # traffic still gets a shared per-IP budget.
    tenant_id = getattr(request.state, "tenant_id", None)
    if tenant_id is not None:
        scope_key = f"ratelimit:webhook:{tenant_id}:{ip}"
    else:
        scope_key = f"ratelimit:webhook:{ip}"

    limiter = RedisSlidingWindowRateLimiter(key_prefix=scope_key)
    wait = await limiter.acquire(rpm, window=60)
    if wait == -1:
        if not _inmem_webhook_allowed(f"{scope_key}:inmem", rpm):
            raise HTTPException(
                status_code=429,
                detail="Too many requests. Please slow down.",
                headers={"Retry-After": "60"},
            )
        return
    if wait > 0:
        raise HTTPException(
            status_code=429,
            detail="Too many requests. Please slow down.",
            headers={"Retry-After": str(int(wait) + 1)},
        )


# In-memory fallbacks for the public auth endpoints (per-process only).
# Kept separate from _webhook_inmem so the two limiters never share state.
_pwreset_inmem: dict[str, deque[float]] = defaultdict(deque)
_login_inmem: dict[str, deque[float]] = defaultdict(deque)


def reset_password_reset_rate_limits() -> None:
    """Clear in-memory forgot-password rate-limit state (test helper)."""
    _pwreset_inmem.clear()


def reset_login_rate_limits() -> None:
    """Clear in-memory login rate-limit state (test helper)."""
    _login_inmem.clear()


def _inmem_pwreset_allowed(key: str, limit: int, window: float = 3600.0) -> bool:
    now = time.monotonic()
    dq = _pwreset_inmem[key]
    while dq and now - dq[0] > window:
        dq.popleft()
    if len(dq) >= limit:
        return False
    dq.append(now)
    return True


def _inmem_login_allowed(key: str, limit: int, window: float = 900.0) -> bool:
    now = time.monotonic()
    dq = _login_inmem[key]
    while dq and now - dq[0] > window:
        dq.popleft()
    if len(dq) >= limit:
        return False
    dq.append(now)
    return True


async def rate_limit_password_reset(request: Request) -> None:
    """Per-target-email rate limiting for /auth/forgot-password.

    Keyed by the requested email (lowercased, trimmed) rather than the caller
    IP: the real abuse this endpoint faces is mail-bombing a single inbox, not
    per-source volume, so the budget is scoped to the recipient. Uses the shared
    Redis sliding-window limiter with a 1-hour window (password_reset_rpm_limit),
    falling back to an in-memory sliding window when Redis is unavailable so the
    endpoint is never fully unguarded. Runs before the email-exists lookup and
    returns the same 429 regardless of account existence (no enumeration leak).
    """
    rpm = settings.password_reset_rpm_limit
    if rpm <= 0:
        return
    email = ""
    try:
        body = await request.json()
        if isinstance(body, dict):
            email = (body.get("email") or "").strip().lower()
    except Exception:
        email = ""
    if not email:
        email = request.client.host if request.client else "unknown"

    scope_key = f"ratelimit:pwreset:{email}"
    limiter = RedisSlidingWindowRateLimiter(key_prefix=scope_key)
    wait = await limiter.acquire(rpm, window=3600)
    if wait == -1:
        if not _inmem_pwreset_allowed(f"{scope_key}:inmem", rpm):
            raise HTTPException(
                status_code=429,
                detail="Too many requests. Please slow down.",
                headers={"Retry-After": "3600"},
            )
        return
    if wait > 0:
        raise HTTPException(
            status_code=429,
            detail="Too many requests. Please slow down.",
            headers={"Retry-After": str(int(wait) + 1)},
        )


async def rate_limit_login(request: Request) -> None:
    """Per-(email, IP) rate limiting for /auth/login (brute-force defense).

    Keyed by the combined (email, client IP) pair so hammering one account from
    one source trips the limiter, while a single NAT/office IP shared by many
    legitimate users isn't locked out for the whole cohort. Uses the shared Redis
    sliding-window limiter with a 15-minute window (login_rpm_limit), falling
    back to an in-memory sliding window when Redis is unavailable. A successful
    login does NOT reset the counter (only time passing frees budget) so this
    can't be used to probe whether a guess was correct.
    """
    rpm = settings.login_rpm_limit
    if rpm <= 0:
        return
    ip = request.client.host if request.client else "unknown"
    email = ""
    try:
        body = await request.json()
        if isinstance(body, dict):
            email = (body.get("email") or "").strip().lower()
    except Exception:
        email = ""

    scope_key = f"ratelimit:login:{email}:{ip}"
    limiter = RedisSlidingWindowRateLimiter(key_prefix=scope_key)
    wait = await limiter.acquire(rpm, window=900)
    if wait == -1:
        if not _inmem_login_allowed(f"{scope_key}:inmem", rpm):
            raise HTTPException(
                status_code=429,
                detail="Too many requests. Please slow down.",
                headers={"Retry-After": "900"},
            )
        return
    if wait > 0:
        raise HTTPException(
            status_code=429,
            detail="Too many requests. Please slow down.",
            headers={"Retry-After": str(int(wait) + 1)},
        )


# ── Shared limiter plumbing for the remaining public endpoints ───────────
# Same shape as the login/forgot-password limiters above: Redis sliding
# window (shared across workers) with a per-process in-memory fallback so a
# Redis outage never leaves an endpoint fully unguarded.

_register_inmem: dict[str, deque[float]] = defaultdict(deque)
_pwconsume_inmem: dict[str, deque[float]] = defaultdict(deque)
_refresh_inmem: dict[str, deque[float]] = defaultdict(deque)
_demomint_inmem: dict[str, deque[float]] = defaultdict(deque)


def reset_register_rate_limits() -> None:
    """Clear in-memory register rate-limit state (test helper)."""
    _register_inmem.clear()


def reset_reset_password_rate_limits() -> None:
    """Clear in-memory reset-password rate-limit state (test helper)."""
    _pwconsume_inmem.clear()


def reset_refresh_rate_limits() -> None:
    """Clear in-memory refresh rate-limit state (test helper)."""
    _refresh_inmem.clear()


def reset_demo_mint_rate_limits() -> None:
    """Clear in-memory demo-token mint rate-limit state (test helper)."""
    _demomint_inmem.clear()


def _inmem_sliding_allowed(
    store: dict[str, deque[float]], key: str, limit: int, window: float
) -> bool:
    now = time.monotonic()
    dq = store[key]
    while dq and now - dq[0] > window:
        dq.popleft()
    if len(dq) >= limit:
        return False
    dq.append(now)
    return True


async def _enforce_ip_window_limit(
    request: Request,
    *,
    scope: str,
    rpm: int,
    window: int,
    store: dict[str, deque[float]],
    retry_after: int,
) -> None:
    """Apply one sliding-window limit keyed by client IP; 429 when exceeded."""
    ip = request.client.host if request.client else "unknown"
    scope_key = f"{scope}:{ip}"
    limiter = RedisSlidingWindowRateLimiter(key_prefix=scope_key)
    wait = await limiter.acquire(rpm, window=window)
    if wait == -1:
        if not _inmem_sliding_allowed(store, f"{scope_key}:inmem", rpm, float(window)):
            raise HTTPException(
                status_code=429,
                detail="Too many requests. Please slow down.",
                headers={"Retry-After": str(retry_after)},
            )
        return
    if wait > 0:
        raise HTTPException(
            status_code=429,
            detail="Too many requests. Please slow down.",
            headers={"Retry-After": str(int(wait) + 1)},
        )


async def rate_limit_register(request: Request) -> None:
    """Per-IP rate limiting for /auth/register (spam-account prevention).

    Generous by design — this guards against scripted account farming, not
    credential brute force. Uses the shared Redis sliding-window limiter with
    a 1-hour window (register_rpm_limit), falling back to a per-process
    in-memory window when Redis is unavailable.
    """
    rpm = settings.register_rpm_limit
    if rpm <= 0:
        return
    await _enforce_ip_window_limit(
        request,
        scope="ratelimit:register",
        rpm=rpm,
        window=3600,
        store=_register_inmem,
        retry_after=3600,
    )


async def rate_limit_reset_password(request: Request) -> None:
    """Per-IP rate limiting for /auth/reset-password.

    This is the TOKEN-CONSUMPTION endpoint (/auth/forgot-password only
    requests the token and is limited separately), so an attacker with a
    stolen or guessed single-use token must not get unlimited attempts to
    redeem it before the token TTL expires. Keyed by IP with a 1-hour window
    (reset_password_rpm_limit), same Redis + in-memory-fallback pattern.
    """
    rpm = settings.reset_password_rpm_limit
    if rpm <= 0:
        return
    await _enforce_ip_window_limit(
        request,
        scope="ratelimit:pwconsume",
        rpm=rpm,
        window=3600,
        store=_pwconsume_inmem,
        retry_after=3600,
    )


async def rate_limit_refresh(request: Request) -> None:
    """Rate limiting for /auth/refresh.

    Keyed by the refresh token's VERIFIED subject when the body carries a
    signature-valid refresh token (decode_token rejects forged tokens, so the
    subject is trustworthy): this scopes the budget to the account being
    refreshed, so hammering one stolen refresh token from many IPs still hits
    one bucket, and colleagues behind one NAT never exhaust each other.
    Garbage/undecodable tokens fall back to the raw client IP. Moderate
    1-hour window (refresh_rpm_limit), same Redis + in-memory fallback.
    """
    rpm = settings.refresh_rpm_limit
    if rpm <= 0:
        return
    subject: str | None = None
    try:
        body = await request.json()
        if isinstance(body, dict):
            payload = decode_token(body.get("refresh_token") or "")
            if payload is not None and payload.get("type") == "refresh" and payload.get("sub"):
                subject = str(payload["sub"])
    except Exception:
        subject = None

    ip = request.client.host if request.client else "unknown"
    scope_key = f"ratelimit:refresh:{subject if subject else ip}"
    limiter = RedisSlidingWindowRateLimiter(key_prefix=scope_key)
    wait = await limiter.acquire(rpm, window=3600)
    if wait == -1:
        if not _inmem_sliding_allowed(_refresh_inmem, f"{scope_key}:inmem", rpm, 3600.0):
            raise HTTPException(
                status_code=429,
                detail="Too many requests. Please slow down.",
                headers={"Retry-After": "3600"},
            )
        return
    if wait > 0:
        raise HTTPException(
            status_code=429,
            detail="Too many requests. Please slow down.",
            headers={"Retry-After": str(int(wait) + 1)},
        )


async def rate_limit_demo_token(request: Request) -> None:
    """Per-IP rate limiting for /demo/token (public, unauthenticated).

    Allows real demo usage but stops unlimited demo-token minting. Replaces
    the previous per-process dict in app/api/demo.py with the shared Redis
    sliding-window limiter so the budget is enforced across workers, keeping
    the same 20/hour default (demo_token_mint_rpm_limit) and in-memory
    fallback semantics.
    """
    rpm = settings.demo_token_mint_rpm_limit
    if rpm <= 0:
        return
    await _enforce_ip_window_limit(
        request,
        scope="ratelimit:demomint",
        rpm=rpm,
        window=3600,
        store=_demomint_inmem,
        retry_after=3600,
    )


async def _extract_session_id(request: Request) -> str | None:
    """Extract session_id from request JSON body or path params."""
    try:
        body = await request.json()
        if isinstance(body, dict):
            return body.get("session_id")
    except Exception:
        pass
    return request.path_params.get("session_id")


async def _verify_demo_token(request: Request, x_demo_token: str) -> bool:
    """Verify a demo token, extracting session_id from body or path."""
    sid = await _extract_session_id(request)
    if sid and verify_demo_token(x_demo_token, sid):
        demo_rpm_limit.set(settings.demo_token_rpm_limit)
        return True
    return False


async def authenticate_request(
    request: Request,
    x_api_key: str | None = Header(None),
    x_demo_token: str | None = Header(None),
    x_widget_key: str | None = Header(None),
    authorization: str | None = Header(None),
    session: AsyncSession = Depends(get_session),
) -> tuple[UUID | None, str, UUID | None]:
    """
    Authenticate the request via JWT, master API key, widget key, or demo token.
    Returns (user_id, role, organization_id).

    In single-tenant mode (settings.auth_enabled=False), no auth is required
    and a synthetic super_admin identity is returned for backward compat.
    In multi-tenant mode (settings.auth_enabled=True), at least one auth
    method must succeed or a 401 is raised.
    """
    # 0 — Widget key (tenant-bound client widgets). Long-lived per-organization
    # key issued at onboarding. It must scope the request to that org ONLY —
    # never super_admin — and never fall back to unauthenticated/tenant-less.
    if x_widget_key:
        org = await get_organization_by_widget_key(session, x_widget_key)
        if org is None:
            raise HTTPException(status_code=401, detail="Invalid or missing widget key")
        request.state.tenant_id = org.id
        request.state.user_id = None
        request.state.role = "agent"
        return (None, "agent", org.id)

    if not settings.auth_enabled:
        # Legacy single-tenant mode — require API key if configured, allow local dev
        if settings.api_key:
            if x_api_key == settings.api_key:
                request.state.tenant_id = None
                request.state.user_id = None
                request.state.role = "super_admin"
                return (None, "super_admin", None)
            if x_demo_token and await _verify_demo_token(request, x_demo_token):
                request.state.tenant_id = None
                request.state.user_id = None
                request.state.role = "super_admin"
                return (None, "super_admin", None)
            raise HTTPException(status_code=401, detail="Invalid or missing API key")
        request.state.tenant_id = None
        request.state.user_id = None
        request.state.role = "super_admin"
        return (None, "super_admin", None)

    # 1 — JWT (dashboard users)
    if authorization and authorization.startswith("Bearer "):
        token = authorization[len("Bearer ") :]
        payload = decode_token(token)
        if payload is not None and payload.get("type") == "access":
            user_id_str = payload.get("sub")
            role = payload.get("role", "agent")
            org_id_str = payload.get("org_id")
            if user_id_str:
                user = await get_user_by_id(session, UUID(user_id_str))
                if user and user.is_active:
                    request.state.tenant_id = UUID(org_id_str) if org_id_str else None
                    request.state.user_id = UUID(user_id_str)
                    request.state.role = role
                    return (UUID(user_id_str), role, UUID(org_id_str) if org_id_str else None)

        raise HTTPException(
            status_code=401,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # 2 — Master API key (server-to-server integrations)
    if settings.api_key and x_api_key == settings.api_key:
        request.state.tenant_id = None
        request.state.user_id = None
        request.state.role = "super_admin"
        return (None, "super_admin", None)

    # 3 — Demo token (static HTML demo widgets, limited RPM)
    if x_demo_token and await _verify_demo_token(request, x_demo_token):
        request.state.tenant_id = None
        request.state.user_id = None
        request.state.role = "super_admin"
        return (None, "super_admin", None)

    raise HTTPException(
        status_code=401,
        detail="Authentication required. Provide a JWT (Authorization: Bearer "
        "<token>), API key (X-Api-Key), or demo token (X-Demo-Token).",
    )


async def verify_api_key(
    request: Request,
    x_api_key: str | None = Header(None),
    x_demo_token: str | None = Header(None),
) -> None:
    """Legacy auth dependency — kept for backward compat during migration.
    Delegates to authenticate_request internally."""
    # When auth_enabled, JWT auth is handled by authenticate_request
    if settings.auth_enabled:
        return
    # Legacy single-tenant mode
    if settings.api_key and x_api_key == settings.api_key:
        return
    if x_demo_token and await _verify_demo_token(request, x_demo_token):
        return
    if not settings.api_key:
        return
    raise HTTPException(status_code=401, detail="Invalid or missing API key")


async def get_current_user(
    request: Request,
    authorization: str | None = Header(None),
    session: AsyncSession = Depends(get_session),
) -> tuple[UUID | None, str, UUID | None]:
    """
    Resolve the current user from JWT. Returns (user_id, role, organization_id).

    When auth_enabled is False, returns a synthetic super_admin user for
    backward compatibility with single-tenant mode.
    """
    if not settings.auth_enabled:
        request.state.tenant_id = None
        request.state.user_id = None
        request.state.role = "super_admin"
        return (None, "super_admin", None)

    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=401,
            detail="Missing or invalid Authorization header. Expected: Bearer <token>",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = authorization[len("Bearer ") :]
    payload = decode_token(token)
    if payload is None:
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if payload.get("type") != "access":
        raise HTTPException(status_code=401, detail="Token is not an access token")

    user_id = payload.get("sub")
    role = payload.get("role", "agent")
    org_id = payload.get("org_id")

    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token payload")

    user = await get_user_by_id(session, UUID(user_id))
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="User not found or disabled")

    request.state.tenant_id = UUID(org_id) if org_id else None
    request.state.user_id = UUID(user_id)
    request.state.role = role

    return (UUID(user_id), role, UUID(org_id) if org_id else None)


async def get_optional_tenant_id(
    request: Request,
    authorization: str | None = Header(None),
    session: AsyncSession = Depends(get_session),
) -> UUID | None:
    """
    Resolve tenant_id from the current auth context.
    In single-tenant mode, returns None.
    In multi-tenant mode, returns org_id from JWT, or None if API key / demo
    token was used (those grant super_admin scope with no tenant restriction).
    """
    if not settings.auth_enabled:
        return None
    if authorization and authorization.startswith("Bearer "):
        _, _, org_id = await get_current_user(request, authorization, session)
        return org_id
    # API key or demo token path — super_admin scope, no tenant restriction
    return None


def require_role(*roles: str):
    """Dependency factory: requires the current user to have one of the given roles."""

    async def role_checker(current_user: tuple = Depends(get_current_user)) -> tuple:
        _, role, _ = current_user
        if role not in roles:
            raise HTTPException(
                status_code=403,
                detail=f"Requires one of these roles: {', '.join(roles)}",
            )
        return current_user

    return role_checker


def get_tenant_id(request: Request) -> UUID | None:
    """Extract tenant_id from request state (set by authenticate_request or get_current_user)."""
    return getattr(request.state, "tenant_id", None)
