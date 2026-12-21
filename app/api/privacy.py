"""Tenant-scoped pilot data export and deletion."""

import json
import logging
from datetime import datetime, timedelta, timezone
from uuid import UUID
from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.encoders import jsonable_encoder
from sqlalchemy import delete, select
from fastapi import APIRouter
from app.api.webhook import staff_tenant
from app.database.models import (
    CallbackRequest as Callback,
    LeadConversation as Lead,
    PushLog,
    UsageLog,
)
from app.database.session import get_session
from app.services.redis import get_redis, CRM_PUSH_QUEUE, _session_cache_key
from app.config.settings import settings

router = APIRouter(prefix="/leads", tags=["privacy"])
logger = logging.getLogger(__name__)


def audit(action, tenant, request=None):
    logger.info(
        "privacy action=%s actor=%s",
        action,
        getattr(getattr(request, "state", None), "user_id", "scheduler"),
        extra={
            "tenant_id": str(tenant),
            "request_id": getattr(getattr(request, "state", None), "request_id", None),
        },
    )


async def records(db, tenant, request_id):
    row = await db.scalar(
        select(Callback).filter_by(tenant_id=tenant, request_id=request_id).with_for_update()
    )
    if not row:
        raise HTTPException(404, "Request not found")
    return row


async def linked(db, tenant, sid):
    if not sid:
        return {}
    result = {}
    for model in (Lead, PushLog, UsageLog):
        owner = Lead.tenant_id if model is Lead else model.organization_id
        result[model.__tablename__] = list(
            await db.scalars(select(model).where(owner == tenant, model.session_id == sid))
        )
    return result


@router.get("/data/{request_id}")
async def export_record(
    request: Request, request_id: UUID, tenant=Depends(staff_tenant), db=Depends(get_session)
):
    row = await records(db, tenant, request_id)
    result = {"callback": row, **await linked(db, tenant, row.session_id)}
    audit("export", tenant, request)
    return JSONResponse(jsonable_encoder(result), headers={"Cache-Control": "no-store"})


async def remove_chat(db, tenant, sid):
    redis = await get_redis()
    if redis is None:
        raise HTTPException(503, "Retry when queue storage is available")
    from app.agent.graph import _tenant_graphs

    graph = _tenant_graphs.get(str(tenant))
    if graph and graph.checkpointer:
        await graph.checkpointer.adelete_thread(f"{tenant}:{sid}")
    await redis.delete(_session_cache_key(sid, tenant))
    for key in (CRM_PUSH_QUEUE, CRM_PUSH_QUEUE + ":dead"):
        for raw in await redis.lrange(key, 0, -1):
            data = json.loads(raw)
            if data.get("tenant_id") == str(tenant) and data.get("session_id") == sid:
                await redis.lrem(key, 0, raw)
    for model in (PushLog, UsageLog):
        await db.execute(delete(model).filter_by(organization_id=tenant, session_id=sid))
    await db.execute(delete(Lead).filter_by(tenant_id=tenant, session_id=sid))


@router.delete("/data/{request_id}", status_code=204)
async def delete_record(
    request: Request, request_id: UUID, tenant=Depends(staff_tenant), db=Depends(get_session)
):
    row = await records(db, tenant, request_id)
    if row.status == "alerting":
        raise HTTPException(409, "Alert in progress")
    if row.session_id:
        other = await db.scalar(
            select(Callback.id).where(
                Callback.tenant_id == tenant,
                Callback.session_id == row.session_id,
                Callback.id != row.id,
            )
        )
        if not other:
            await remove_chat(db, tenant, row.session_id)
    await db.delete(row)
    await db.commit()
    audit("delete", tenant, request)


async def purge_expired(tenant=None):
    from app.database.session import async_session_factory

    if settings.retention_days <= 0:
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(days=settings.retention_days)
    count = 0
    async with async_session_factory.begin() as db:
        expired = await db.scalars(
            select(Callback)
            .where(
                Callback.tenant_id == tenant if tenant else True,
                Callback.updated_at < cutoff,
                Callback.status.in_(["reconciled", "accepted"]),
            )
            .with_for_update(skip_locked=True)
            .limit(500)
        )
        for row in expired:
            await db.delete(row)
            audit("expire_callback", row.tenant_id)
            count += 1
        await db.flush()
        chats = await db.scalars(
            select(Lead)
            .where(
                Lead.tenant_id == tenant if tenant else True,
                Lead.updated_at < cutoff.replace(tzinfo=None),
                Lead.tenant_id.is_not(None),
                ~select(Callback.id)
                .where(Callback.tenant_id == Lead.tenant_id, Callback.session_id == Lead.session_id)
                .exists(),
            )
            .with_for_update(skip_locked=True)
            .limit(500)
        )
        for lead in chats:
            await remove_chat(db, lead.tenant_id, lead.session_id)
            audit("expire_chat", lead.tenant_id)
            count += 1
    return count
