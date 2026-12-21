"""
Background worker for processing the CRM push retry queue.

Runs as a standalone process that polls Redis for queued CRM push attempts
and retries them with a delay between attempts.

Usage:
    python -m app.services.crm_worker

Or in production as a systemd service / supervisor process.
"""

import asyncio
import logging
from uuid import UUID

from app.integrations.registry import resolve_integration
import json
from app.integrations.base import PushResult
from app.services import redis as redis_service
from app.database.crud import log_crm_push
from app.services.redis import get_redis, close_redis

logger = logging.getLogger(__name__)

MAX_RETRIES = 5
BACKOFF_DELAY = 5.0


async def process_push(payload: dict) -> None:
    tenant_id = UUID(payload["tenant_id"])
    attempt = payload.get("attempt", 1) + 1
    try:
        integration = await resolve_integration(tenant_id)
        result = await integration.push_lead(payload["lead_data"])
    except Exception:
        result = PushResult(False, error_message="Provider error")
    await log_crm_push(
        organization_id=tenant_id,
        integration_type=payload["integration_type"],
        session_id=payload["session_id"],
        status=result.status,
        attempt=attempt,
        lead_data=payload["lead_data"],
        response_data=result.raw_response,
        error_message=result.error_message,
    )
    if result.status != "failed":
        return
    r = await get_redis()
    if r is None:
        raise RuntimeError("Retry storage unavailable")
    payload = {**payload, "attempt": attempt}
    if attempt >= MAX_RETRIES:
        await r.lpush(redis_service.CRM_PUSH_QUEUE + ":dead", json.dumps(payload))
        return
    await asyncio.sleep(min(60, BACKOFF_DELAY * 2 ** (attempt - 2)))
    await r.lpush(redis_service.CRM_PUSH_QUEUE, json.dumps(payload))


async def run_worker():
    import signal
    from redis.asyncio import from_url
    from app.config.settings import settings

    logger.info("CRM push worker starting...")
    r = await get_redis()
    if r is None:
        logger.warning("Redis unavailable, CRM push worker cannot start")
        return

    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    try:
        loop.add_signal_handler(signal.SIGTERM, stopping.set)
    except (NotImplementedError, RuntimeError):
        pass
    queue = redis_service.CRM_PUSH_QUEUE
    # Dedicated connection so BRPOP never hits the normal 2s socket deadline.
    reader = from_url(settings.redis_url, decode_responses=True, socket_timeout=65)
    try:
        while not stopping.is_set():
            try:
                await r.set("crm:heartbeat", "1", ex=180)
                item = await reader.brpop(queue, timeout=60)
                if item:
                    try:
                        await process_push(json.loads(item[1]))
                    except asyncio.CancelledError:
                        await r.rpush(queue, item[1])
                        raise
                    except Exception:
                        await r.lpush(queue + ":dead", item[1])
                        logger.exception("CRM processing failed")
            except asyncio.CancelledError:
                break
            except Exception:
                logger.warning("CRM worker storage unavailable")
                await asyncio.sleep(2)
    finally:
        await reader.aclose()
        await close_redis()


def main():
    from app.services.logging_config import configure_logging

    configure_logging()
    logger.info("Starting CRM push worker process")
    try:
        asyncio.run(run_worker())
    except KeyboardInterrupt:
        logger.info("CRM push worker interrupted")


if __name__ == "__main__":
    main()
