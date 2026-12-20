import asyncio
import httpx
import hashlib
import logging
from datetime import datetime, timezone

from app.config.settings import settings

logger = logging.getLogger(__name__)

_EMAIL_LOG: list[dict] = []

_RESEND_ENDPOINT = "https://api.resend.com/emails"


def _body_fingerprint(body: str) -> str:
    digest = hashlib.sha256((body or "").encode("utf-8")).hexdigest()[:12]
    return f"len={len(body or '')} sha256={digest}"


async def send_email(
    to: str, subject: str, body: str, *, idempotency_key: str | None = None
) -> dict:
    """Send an email via Resend, or fall back to an in-memory stub when no
    API key is configured (local dev).

    ``RESEND_API_KEY`` is required for real delivery; ``RESEND_FROM_EMAIL``
    is the verified sender address. The blocking HTTP call is offloaded to a
    thread via ``asyncio.to_thread``.
    """
    now = datetime.now(timezone.utc).isoformat()

    if not settings.resend_api_key:
        logger.debug("email stub %s", _body_fingerprint(body))
        if idempotency_key:
            return {"status": "stub", "reason": "stub", "id": None}
        entry = {
            "id": f"stub-{len(_EMAIL_LOG)}",
            "status": "stub",
            "reason": "stub",
            "to": to,
            "subject": subject,
            "body": body,
            "sent_at": now,
        }
        _EMAIL_LOG.append(entry)
        return entry

    def _send():
        import httpx

        resp = httpx.post(
            _RESEND_ENDPOINT,
            headers={
                "Authorization": f"Bearer {settings.resend_api_key}",
                **({"Idempotency-Key": idempotency_key} if idempotency_key else {}),
            },
            json={
                "from": settings.resend_from_email,
                "to": [to],
                "subject": subject,
                "text": body,
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        return resp.json()

    try:
        result = await asyncio.wait_for(asyncio.to_thread(_send), timeout=10)
        message_id = result.get("id")
        if not message_id:
            return {"status": "failed", "reason": "unknown", "id": None}
        logger.debug("email accepted: id=%s", message_id)
        return {
            "id": message_id,
            "status": "sent",
            "to": to,
            "subject": subject,
            "body": body,
            "sent_at": now,
        }
    except Exception as e:
        logger.warning("email failed: %s", type(e).__name__)
        reason = "unknown"
        if isinstance(e, (httpx.TimeoutException, TimeoutError)):
            reason = "timeout"
        elif isinstance(e, httpx.HTTPStatusError):
            reason = "rate_limited" if e.response.status_code == 429 else "rejected"
        return {
            "id": None,
            "status": "failed",
            "to": to,
            "subject": subject,
            "body": body,
            "sent_at": now,
            "reason": reason,
        }


def get_email_log() -> list[dict]:
    return list(_EMAIL_LOG)
