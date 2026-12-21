import uuid
from fastapi import Query
from sqlalchemy import select, update, or_
from app.api.deps import require_role
from app.database.models import CallbackRequest, User
from app.services.notifications import dispatch_callback
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import SQLAlchemyError
from app.database.session import get_session
from app.database.crud import store_callback, UnknownSession, CallbackConflict
from app.models.schemas import CallbackIn, CallbackReceipt
import logging

from fastapi import APIRouter, Depends, HTTPException, Request

from app.agent.tools.calendar import verified_booking
from app.agent.graph import run_agent
from app.agent.gemini import GeminiRateLimitError
from app.api.deps import authenticate_request, rate_limit_webhook
from app.models.schemas import (
    MessageIn,
    MessageOut,
    StartConversationIn,
    StartConversationOut,
)
from app.services.memory import memory_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhook", tags=["webhook"])


def persistence_failure():
    from fastapi.responses import JSONResponse

    logger.error("state persistence failed")
    return JSONResponse(
        {
            "persisted": False,
            "state_persisted": False,
            "reply": "We could not verify that your request was saved. Please use the team's contact page.",
        },
        status_code=503,
    )


async def check_session(sid, tenant, message=None):
    from app.config.settings import settings
    from app.database.session import async_session_factory
    from app.database.models import LeadConversation
    from app.services.redis import RedisSlidingWindowRateLimiter
    from hashlib import sha256

    if len(sid) > 255 or not sid.strip():
        raise HTTPException(422, "Invalid session")
    if message is not None:
        if not message.strip() or len(message) > settings.max_message_length:
            raise HTTPException(422, "Invalid message length")
        key = sha256(sid.encode()).hexdigest()
        wait = await RedisSlidingWindowRateLimiter(
            key_prefix=f"ratelimit:session:{tenant}:{key}"
        ).acquire(settings.session_rpm_limit, window=60)
        if wait > 0:
            raise HTTPException(429, "Please slow down", headers={"Retry-After": "60"})
        if wait < 0 and settings.environment == "production":
            raise HTTPException(503, "Rate limiter unavailable")
    if tenant is not None:
        async with async_session_factory() as db:
            owner = (
                await db.execute(
                    select(LeadConversation.tenant_id).where(LeadConversation.session_id == sid)
                )
            ).first()
            if owner and owner[0] != tenant:
                raise HTTPException(404, "Session not found")


def _resolve_tenant_id(request: Request) -> uuid.UUID | None:
    return getattr(request.state, "tenant_id", None)


@router.post("/start", response_model=StartConversationOut)
async def start_conversation(
    request: Request,
    payload: StartConversationIn,
    _auth: tuple = Depends(authenticate_request),
    _rate: None = Depends(rate_limit_webhook),
) -> StartConversationOut:
    session_id = payload.session_id or str(uuid.uuid4())
    tenant_id = _resolve_tenant_id(request)
    if payload.session_id:
        await check_session(session_id, tenant_id)
    logger.debug("start_conversation session=%s tenant_id=%s", session_id, tenant_id)
    try:
        result = await run_agent(
            session_id, "Hi, I'm interested in your services.", payload.channel, tenant_id=tenant_id
        )

        state_persisted = True
        try:
            await memory_service.save_state(session_id, result, tenant_id=tenant_id)
        except Exception:
            return persistence_failure()

        last_message = ""
        if result.get("conversation_history"):
            for msg in reversed(result["conversation_history"]):
                if msg.get("role") == "assistant":
                    last_message = msg["content"]
                    break

        return StartConversationOut(
            session_id=session_id,
            message=last_message or "Hello! How can I help you today?",
            lead_status=result.get("lead_status"),
            meeting_status=result.get("meeting_status", "none"),
            state_persisted=state_persisted,
        )
    except GeminiRateLimitError as e:
        logger.exception("start_conversation Gemini rate limited")
        raise HTTPException(
            status_code=429,
            detail="The AI service is temporarily rate limited. Please try again in a minute.",
        ) from e
    except Exception as e:
        logger.exception("start_conversation failed")
        raise HTTPException(
            status_code=500,
            detail={
                "error": "ai_unavailable",
                "message": "The AI service is temporarily unavailable.",
            },
        ) from e


@router.post("/message", response_model=MessageOut)
async def handle_message(
    request: Request,
    payload: MessageIn,
    _auth: tuple = Depends(authenticate_request),
    _rate: None = Depends(rate_limit_webhook),
) -> MessageOut:
    tenant_id = _resolve_tenant_id(request)
    await check_session(payload.session_id, tenant_id, payload.message)
    logger.debug("handle_message session=%s tenant_id=%s", payload.session_id, tenant_id)
    try:
        result = await run_agent(
            payload.session_id,
            payload.message,
            payload.channel,
            tenant_id=tenant_id,
        )

        state_persisted = True
        try:
            await memory_service.save_state(payload.session_id, result, tenant_id=tenant_id)
        except Exception:
            return persistence_failure()

        last_message = ""
        if result.get("conversation_history"):
            for msg in reversed(result["conversation_history"]):
                if msg.get("role") == "assistant":
                    last_message = msg["content"]
                    break

        return MessageOut(
            session_id=payload.session_id,
            reply=last_message or "I understand. Let me help you with that.",
            lead_status=result.get("lead_status"),
            booking_confirmed=verified_booking(
                result.get("meeting_status"), result.get("provider_event_id")
            ),
            meeting_time=result.get("meeting_time")
            if verified_booking(result.get("meeting_status"), result.get("provider_event_id"))
            else None,
            human_escalated=result.get("human_escalated", False),
            next_action=result.get("next_action"),
            meeting_status=result.get("meeting_status", "none"),
            state_persisted=state_persisted,
        )
    except GeminiRateLimitError as e:
        logger.exception("handle_message Gemini rate limited")
        raise HTTPException(
            status_code=429,
            detail="The AI service is temporarily rate limited. Please try again in a minute.",
        ) from e
    except Exception as e:
        logger.exception("handle_message failed")
        raise HTTPException(
            status_code=500,
            detail={
                "error": "ai_unavailable",
                "message": "The AI service is temporarily unavailable.",
            },
        ) from e


@router.post("/callback", response_model=CallbackReceipt)
async def callback(
    request: Request,
    _auth: tuple = Depends(authenticate_request),
    _rate: None = Depends(rate_limit_webhook),
    db: AsyncSession = Depends(get_session),
):
    tenant = _resolve_tenant_id(request)
    if not tenant or not request.headers.get("X-Widget-Key"):
        raise HTTPException(401, "Widget authentication required")
    try:
        # Avoid echoing PII in FastAPI's default validation response.
        payload = CallbackIn.model_validate_json(await request.body())
    except ValueError:
        raise HTTPException(422, "Invalid request or missing consent") from None
    try:
        row = await store_callback(db, tenant, payload)
        receipt = CallbackReceipt(request_id=row.request_id)
        await db.commit()
    except UnknownSession:
        raise HTTPException(404, "Session not found") from None
    except CallbackConflict:
        raise HTTPException(409, "Request ID already used") from None
    except SQLAlchemyError:
        raise HTTPException(503, "Request could not be saved") from None
    await dispatch_callback(db, tenant, row.id)
    return receipt


staff_router = APIRouter(prefix="/callbacks", tags=["callbacks"])


async def staff_tenant(
    user=Depends(require_role("org_admin")), db: AsyncSession = Depends(get_session)
):
    uid, _, tenant = user
    if not tenant or not await db.scalar(
        select(User.id).where(
            User.id == uid,
            User.is_active.is_(True),
            User.organization_id == tenant,
            User.role == "org_admin",
        )
    ):
        raise HTTPException(403, "Organization admin required")
    return tenant


@staff_router.get("")
async def list_callbacks(
    status: str | None = None,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    tenant=Depends(staff_tenant),
    db: AsyncSession = Depends(get_session),
):
    query = select(CallbackRequest).where(CallbackRequest.tenant_id == tenant)
    if status:
        query = query.where(CallbackRequest.status == status)
    rows = await db.scalars(
        query.order_by(CallbackRequest.created_at.desc(), CallbackRequest.id)
        .offset(offset)
        .limit(limit)
    )
    return [
        {
            key: getattr(row, key)
            for key in (
                "id",
                "request_id",
                "created_at",
                "updated_at",
                "accepted_at",
                "name",
                "email",
                "message",
                "provider_status",
                "provider_message_id",
                "status",
                "attempts",
            )
        }
        for row in rows
    ]


@staff_router.post("/{callback_id}/retry")
async def retry(
    callback_id: uuid.UUID, tenant=Depends(staff_tenant), db: AsyncSession = Depends(get_session)
):
    if not await db.scalar(
        select(CallbackRequest.id).where(
            CallbackRequest.tenant_id == tenant, CallbackRequest.id == callback_id
        )
    ):
        raise HTTPException(404, "Not found")
    status = await dispatch_callback(db, tenant, callback_id, retry=True)
    if status is None:
        raise HTTPException(
            409, "Check the provider before reconciliation. This request cannot be retried."
        )
    return {"status": status}


@staff_router.post("/{callback_id}/mark-reconciled")
async def reconcile(
    callback_id: uuid.UUID, tenant=Depends(staff_tenant), db: AsyncSession = Depends(get_session)
):
    from datetime import datetime, timezone, timedelta

    found = await db.scalar(
        update(CallbackRequest)
        .where(
            CallbackRequest.tenant_id == tenant,
            CallbackRequest.id == callback_id,
            or_(
                CallbackRequest.status != "alerting",
                CallbackRequest.updated_at < datetime.now(timezone.utc) - timedelta(minutes=2),
            ),
        )
        .values(status="reconciled")
        .returning(CallbackRequest.id)
    )
    if not found:
        raise HTTPException(404, "Not found or still sending")
    await db.commit()
    return {"status": "reconciled"}
