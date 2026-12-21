import logging
from uuid import UUID

from app.database.crud import log_crm_push
from app.integrations.registry import resolve_integration
from app.integrations.retry import retry_with_backoff
from app.services.redis import enqueue_crm_push

logger = logging.getLogger(__name__)


async def update_crm(session_id: str, lead_data: dict, tenant_id: UUID | None = None) -> dict:
    if tenant_id is None:
        logger.info("CRM push skipped: no tenant_id for session=%s", session_id)
        return {"status": "not_configured", "reason": "no_tenant"}

    # Resolution must never break the conversation turn. If the CRM config
    # lookup itself fails (DB down, encryption key missing, ...), degrade to
    # a logged failure instead of raising into the graph node.
    lead_data = {**lead_data, "session_id": session_id}
    try:
        integration = await resolve_integration(tenant_id)
    except Exception as e:
        logger.error(
            "CRM integration resolution failed tenant=%s session=%s: %s",
            tenant_id,
            session_id,
            e,
        )
        try:
            await log_crm_push(
                organization_id=tenant_id,
                integration_type="unknown",
                session_id=session_id,
                status="resolution_failed",
                attempt=1,
                lead_data=lead_data,
                error_message=f"CRM integration resolution failed: {e}",
            )
        except Exception as log_err:
            logger.warning(
                "Failed to log CRM resolution failure for session=%s: %s", session_id, log_err
            )
        return {"status": "failed", "error": "resolution_failed"}

    try:
        result = await retry_with_backoff(
            integration.push_lead,
            lead_data,
            max_retries=3,
            base_delay=1.0,
        )
        logger.info(
            "CRM push %s tenant=%s session=%s integration=%s external_id=%s",
            "success" if result.success else "failed",
            tenant_id,
            session_id,
            integration.integration_type,
            result.external_id,
        )
    except Exception as e:
        logger.error(
            "CRM push failed after retries tenant=%s session=%s integration=%s: %s",
            tenant_id,
            session_id,
            integration.integration_type,
            e,
        )
        result = None

    # Log push attempt
    try:
        await log_crm_push(
            organization_id=tenant_id,
            integration_type=integration.integration_type,
            session_id=session_id,
            status=result.status if result else "failed",
            attempt=1,
            lead_data=lead_data,
            response_data=result.raw_response if result else None,
            error_message=result.error_message if result else "All retries exhausted",
        )
    except Exception as log_err:
        logger.warning("Failed to log CRM push for session=%s: %s", session_id, log_err)

        if result and result.success:
            return {"status": "failed", "error": "receipt_not_stored"}

    if result and result.status in ("unsupported", "not_configured"):
        return {"status": result.status}
    if result and result.success:
        return {"status": result.status, "external_id": result.external_id}

    # Enqueue for async retry via Redis-backed queue
    try:
        if await enqueue_crm_push(tenant_id, session_id, lead_data, integration.integration_type):
            return {"status": "queued"}
    except Exception as q_err:
        logger.warning("Failed to enqueue CRM push for session=%s: %s", session_id, q_err)

    return {"status": "failed", "error": result.error_message if result else "push_error"}


async def get_crm_lead(session_id: str, tenant_id: UUID | None = None) -> dict | None:
    if tenant_id is None:
        return None
    integration = await resolve_integration(tenant_id)
    result = await integration.pull_status(session_id)
    return result
