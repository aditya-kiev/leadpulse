import csv
import io

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from app.api.webhook import staff_tenant
from app.database import session
from app.database.models import CallbackRequest

router = APIRouter(prefix="/leads", tags=["exports"])


def cell(value):
    raw = "" if value is None else str(value)
    return (
        "'" + raw
        if raw.lstrip().startswith(("=", "+", "-", "@")) or raw.startswith(("\t", "\r", "\n"))
        else raw
    )


def csv_line(values):
    buffer = io.StringIO(newline="")
    csv.writer(buffer).writerow(cell(value) for value in values)
    return buffer.getvalue()


@router.get("/export.csv")
async def export_callbacks(request: Request, tenant=Depends(staff_tenant)):
    from app.api.privacy import audit

    audit("csv_export", tenant, request)

    async def rows():
        fields = ["request_id", "created_at", "name", "email", "phone", "message", "status"]
        yield csv_line(fields)
        async with session.async_session_factory() as db:
            stmt = (
                select(CallbackRequest)
                .where(
                    CallbackRequest.tenant_id == tenant,
                    CallbackRequest.contact_permission.is_(True),
                )
                .order_by(CallbackRequest.created_at, CallbackRequest.id)
                .execution_options(yield_per=100)
            )
            async for row in await db.stream_scalars(stmt):
                yield csv_line(getattr(row, key) for key in fields)

    return StreamingResponse(
        rows(),
        media_type="text/csv",
        headers={
            "Content-Disposition": 'attachment; filename="callbacks.csv"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/integrations")
async def integration_status(tenant=Depends(staff_tenant)):
    return {"fub": "beta_unverified", "kvcore": "beta_unverified", "ams360": "unsupported"}
