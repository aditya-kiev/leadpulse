from typing import Protocol
from datetime import datetime, timezone
import asyncio
import logging
import time
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from app.config.settings import settings

logger = logging.getLogger(__name__)


class Provider(Protocol):
    async def generate(self, messages): ...
    async def generate_structured(self, messages, schema): ...


class DailyLimit(Exception):
    pass


@dataclass
class Turn:
    tenant: UUID | None
    messages: int
    calls: int
    totals: dict


_turn: ContextVar[Turn | None] = ContextVar("turn", default=None)


async def begin_turn(tenant):
    turn = Turn(
        tenant,
        settings.daily_message_cap,
        settings.daily_llm_call_cap,
        {"calls": 0, "prompt_token_count": 0, "candidates_token_count": 0, "total_token_count": 0},
    )
    if tenant:
        from app.database.session import async_session_factory
        from app.database.models import Organization
        from sqlalchemy import select

        try:
            async with async_session_factory() as db:
                row = (
                    await db.execute(
                        select(
                            Organization.daily_message_cap, Organization.daily_llm_call_cap
                        ).where(Organization.id == tenant)
                    )
                ).first()
                if row:
                    if row[0] is not None:
                        turn.messages = row[0]
                    if row[1] is not None:
                        turn.calls = row[1]
        except Exception:
            if settings.environment == "production":
                raise DailyLimit() from None
            logger.warning("Daily overrides unavailable")
    _turn.set(turn)
    _last_usage.set(turn.totals)
    await reserve(turn, "messages", False)
    return turn


_RESERVE = """
for i,key in ipairs(KEYS) do
    if tonumber(redis.call("GET",key) or "0") >= tonumber(ARGV[i]) then return 0 end
end
for _,key in ipairs(KEYS) do
    redis.call("INCR",key)
    redis.call("EXPIRE",key,172800)
end
return 1
"""


async def reserve(turn, kind, platform):
    from app.services.redis import get_redis

    day = datetime.now(timezone.utc).date().isoformat()
    keys = [f"usage:{day}:{turn.tenant}:{kind}"]
    limits = [turn.messages if kind == "messages" else turn.calls]
    if platform:
        keys.append(f"usage:{day}:platform:calls")
        limits.append(settings.platform_daily_llm_call_cap)
    try:
        redis = await get_redis()
        if redis is None:
            raise RuntimeError()
        if await redis.eval(_RESERVE, len(keys), *keys, *limits):
            return
    except Exception:
        if settings.environment != "production":
            logger.warning("Development quota storage unavailable")
            return
        raise DailyLimit() from None
    if turn.tenant:
        try:
            from app.services.notifications import get_org_admin_email
            from app.agent.tools.email import send_email

            key = f"usage-notice:{day}:{turn.tenant}"
            if await redis.set(key, "1", ex=172800, nx=True):
                email = await get_org_admin_email(turn.tenant)
                if email:
                    await send_email(
                        email,
                        "Daily chat limit reached",
                        "The callback form remains available.",
                        idempotency_key=key,
                    )
        except Exception:
            logger.warning("Daily quota notice failed")
    raise DailyLimit()


def add_usage(totals, usage):
    prompt = usage.get("prompt_token_count") or usage.get("input_tokens") or 0
    # LangChain output_tokens includes reasoning. Native candidates exclude thoughts.
    output = (usage.get("candidates_token_count") or 0) + (usage.get("thoughts_token_count") or 0)
    output = max(output, usage.get("output_tokens") or 0)
    totals["prompt_token_count"] += prompt
    totals["candidates_token_count"] += output
    totals["total_token_count"] += max(
        prompt + output, usage.get("total_token_count") or usage.get("total_tokens") or 0
    )


# Per-turn Gemini call counter (reset per run_agent invocation)
gemini_call_counter: ContextVar[int] = ContextVar("gemini_call_counter", default=0)

# Override RPM limit for demo-token-authenticated requests (set per-request)
demo_rpm_limit: ContextVar[int] = ContextVar("demo_rpm_limit", default=0)

# In-memory fallback rate limiter (used when Redis is unavailable).
# Scoped per tenant so one tenant's burst never consumes another tenant's
# budget when the deployment is running without Redis.
_sliding_lock: asyncio.Lock | None = None
_sliding_timestamps: dict[str, deque[float]] = {}
_redis_limiters: dict[str, Any] = {}


def _rate_limit_scope(tenant_id: UUID | str | None) -> str:
    """Redis key prefix / in-memory scope for a Gemini caller.

    Every tenant gets its own sliding-window budget keyed by its tenant id;
    traffic without a tenant context (platform key, legacy single-tenant)
    shares the default ``ratelimit:gemini`` scope.
    """
    if tenant_id is None:
        return "ratelimit:gemini"
    return f"ratelimit:gemini:{tenant_id}"


# Tenants WITHOUT their own Gemini key silently fall back to
# ``settings.gemini_api_key`` (resolve_tenant_gemini_key) — meaning many
# tenants share ONE real Google quota while previously each got their own
# private-looking rate-limit bucket. All such traffic is pooled here so the
# limiter reflects the actual shared quota instead of multiplying it.
_PLATFORM_FALLBACK_SCOPE = "ratelimit:gemini:platform_fallback"


def _get_fallback_limiter(scope: str) -> tuple[asyncio.Lock, deque[float]]:
    global _sliding_lock
    if _sliding_lock is None:
        _sliding_lock = asyncio.Lock()
    timestamps = _sliding_timestamps.setdefault(scope, deque())
    return _sliding_lock, timestamps


async def _acquire_rate_limit(
    tenant_id: UUID | str | None = None,
    using_platform_key: bool = False,
) -> None:
    """Wait until a slot opens in the 60-second sliding window.

    Uses a Redis-backed sliding window scoped per tenant when Redis is
    available (so tenant A exhausting its budget never blocks tenant B),
    falling back to the per-process in-memory deque scoped per tenant as well.

    ``using_platform_key=True`` (tenant traffic actually running on the
    shared platform fallback key) pools the caller into ONE shared bucket
    with its own budget (gemini_platform_fallback_rpm_limit), because those
    tenants all draw on a single real Google quota. Tenants with their own
    key keep fully isolated per-tenant buckets.
    """
    override = demo_rpm_limit.get()
    if using_platform_key and tenant_id is not None:
        rpm_limit = int(override if override > 0 else settings.gemini_platform_fallback_rpm_limit)
        scope = _PLATFORM_FALLBACK_SCOPE
    else:
        rpm_limit = int(override if override > 0 else settings.gemini_rpm_limit)
        scope = _rate_limit_scope(tenant_id)
    if rpm_limit <= 0:
        return

    # Try Redis-backed limiter first
    limiter = _redis_limiters.get(scope)
    if limiter is None and settings.redis_url:
        from app.services.redis import RedisSlidingWindowRateLimiter

        limiter = RedisSlidingWindowRateLimiter(key_prefix=scope)
        _redis_limiters[scope] = limiter

    if limiter is not None:
        wait = await limiter.acquire(rpm_limit)
        if wait == 0:
            return
        if wait > 0:
            await asyncio.sleep(wait)
            return
        # wait == -1 means Redis unavailable — fall through

    # In-memory fallback
    lock, timestamps = _get_fallback_limiter(scope)
    while True:
        async with lock:
            now = time.monotonic()
            cutoff = now - 60.0
            while timestamps and timestamps[0] < cutoff:
                timestamps.popleft()

            if len(timestamps) < rpm_limit:
                timestamps.append(now)
                return

            wait = timestamps[0] + 60.0 - now

        await asyncio.sleep(wait)


class GeminiRateLimitError(Exception):
    """Raised when Gemini is rate limited after retrying."""


def _iter_exception_chain(error: BaseException):
    current: BaseException | None = error
    seen: set[int] = set()

    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _is_rate_limited_gemini_error(error: BaseException) -> bool:
    for current in _iter_exception_chain(error):
        code = getattr(current, "code", None)
        status_code = getattr(current, "status_code", None)
        status = getattr(current, "status", None)
        message = str(current).upper()

        if code == 429 or status_code == 429:
            return True
        if status == "RESOURCE_EXHAUSTED":
            return True
        if "RESOURCE_EXHAUSTED" in message and "429" in message:
            return True

    return False


def _parse_client_error_retry_info(details: dict) -> float | None:
    """Extract retry delay from ``google.genai.errors.ClientError.details``.

    The dict has the shape ``{"error": {"details": [{"@type": "...RetryInfo",
    "retryDelay": "5s"}, ...]}}`` — no protobuf involved.
    """
    error = details.get("error", {})
    if not isinstance(error, dict):
        return None
    for detail in error.get("details", []):
        if not isinstance(detail, dict):
            continue
        if detail.get("@type", "").endswith("RetryInfo"):
            retry_delay = detail.get("retryDelay", "")
            if not retry_delay:
                continue
            try:
                if retry_delay.endswith("s"):
                    return float(retry_delay[:-1])
                return float(retry_delay)
            except ValueError:
                continue
    return None


def _get_retry_delay(error: BaseException) -> float | None:
    """Try to extract a server-suggested retry delay from the exception.

    Priority:
    1. ``retry_after`` attribute (set by google-api-core for 429 responses)
    2. ``google.genai.ClientError`` dict-style details (``@type`` ending in
       ``RetryInfo`` with a ``retryDelay`` string like ``"5s"``)
    3. ``google.rpc.RetryInfo`` from protobuf ``Any`` (legacy path)
    4. Fall back to *None* (caller uses exponential backoff instead)
    """
    for current in _iter_exception_chain(error):
        retry_after = getattr(current, "retry_after", None)
        if retry_after is not None:
            return float(retry_after)

        # google.genai.errors.ClientError exposes .details as a dict
        details = getattr(current, "details", None)
        if isinstance(details, dict):
            delay = _parse_client_error_retry_info(details)
            if delay is not None:
                return delay

        # Protobuf RetryInfo (legacy, e.g. google-api-core)
        details = getattr(current, "error_details", None) or details
        if details and not isinstance(details, dict):
            try:
                from google.protobuf import any_pb2
                from google.rpc import retry_info_pb2

                for detail in details:
                    if isinstance(detail, any_pb2.Any):
                        ri = retry_info_pb2.RetryInfo()
                        if detail.Unpack(ri):
                            nanos = ri.retry_delay.nanos or 0
                            seconds = ri.retry_delay.seconds or 0
                            if seconds > 0 or nanos > 0:
                                return seconds + nanos / 1_000_000_000
            except ImportError:
                pass

    return None


_last_usage: ContextVar[dict | None] = ContextVar("_last_usage", default=None)


def get_last_usage() -> dict | None:
    return _last_usage.get()


def _extract_usage(response: Any) -> dict:
    usage = {}
    try:
        meta = getattr(response, "response_metadata", {}) or {}
        if "usage_metadata" in meta:
            usage = dict(meta["usage_metadata"])
        elif hasattr(response, "usage_metadata"):
            usage = dict(response.usage_metadata)
    except Exception:
        pass
    return usage


def estimate_gemini_cost(prompt_tokens: int, completion_tokens: int) -> float:
    return (
        prompt_tokens * settings.gemini_input_per_million
        + completion_tokens * settings.gemini_output_per_million
    ) / 1_000_000


@dataclass
class GeminiProvider:
    """Thin proxy that retries transient Gemini rate-limit failures."""

    model: Any
    max_retries: int = 2
    initial_backoff_seconds: float = 0.5
    tenant_id: UUID | None = None
    session_id: str | None = None
    using_platform_key: bool = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self.model, name)

    async def generate(self, messages):
        return await self.ainvoke(messages)

    async def generate_structured(self, messages, schema):
        from dataclasses import replace

        structured = self.model.with_structured_output(schema, include_raw=True)
        return (await replace(self, model=structured).ainvoke(messages))["parsed"]

    async def ainvoke(self, *args: Any, **kwargs: Any) -> Any:
        counter = gemini_call_counter
        counter.set(counter.get() + 1)

        delay = self.initial_backoff_seconds
        attempts = self.max_retries + 1

        for attempt in range(1, attempts + 1):
            await _acquire_rate_limit(self.tenant_id, using_platform_key=self.using_platform_key)

            turn = _turn.get()
            if turn:
                await reserve(turn, "calls", self.using_platform_key)
                turn.totals["calls"] += 1
            try:
                response = await self.model.ainvoke(*args, **kwargs)
                usage = _extract_usage(
                    response.get("raw") if isinstance(response, dict) else response
                )
                if turn:
                    add_usage(turn.totals, usage)
                else:
                    _last_usage.set(usage)
                return response
            except Exception as exc:
                if not _is_rate_limited_gemini_error(exc):
                    raise

                logger.exception(
                    "Gemini rate limit encountered (attempt %s/%s)",
                    attempt,
                    attempts,
                )

                if attempt >= attempts:
                    raise GeminiRateLimitError(
                        "The AI service is temporarily rate limited. Please try again in a minute."
                    ) from exc

                suggested = _get_retry_delay(exc)
                sleep_for = suggested if suggested is not None else delay
                await asyncio.sleep(sleep_for)
                delay *= 2


RetryingGeminiModel = GeminiProvider
