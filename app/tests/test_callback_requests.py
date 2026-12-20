import asyncio
import logging
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select
from app.config.settings import settings
from app.database.models import CallbackRequest, LeadConversation
from app.tests.test_real_infra import live_stack as live_stack

pytestmark = pytest.mark.real_infra


@pytest.fixture
async def intake(live_stack, monkeypatch):
    client, orgs, factory, _ = live_stack
    model = AsyncMock(side_effect=RuntimeError("offline"))
    monkeypatch.setattr("app.api.webhook.run_agent", model)
    monkeypatch.setattr(settings, "webhook_rpm_limit", 30)

    async def post(org, body):
        return await client.post(
            "/webhook/callback", headers={"X-Widget-Key": org.widget_key} if org else {}, json=body
        )

    yield post, orgs, factory
    model.assert_not_called()


def payload():
    return dict(
        request_id=str(uuid4()),
        email="alex@example.com",
        phone="+12025550147",
        contact_permission=True,
        message="private callback note",
    )


@pytest.mark.parametrize(
    "updates",
    [
        {"email": "bad"},
        {"phone": "broken"},
        {"contact_permission": False},
        {"contact_permission": "true"},
        {"contact_permission": 1},
        {"request_id": None},
        {"message": "x" * 501},
    ],
)
async def test_invalid(intake, updates):
    post, (a, _), _ = intake
    response = await post(a, payload() | updates)
    assert response.status_code == 422
    assert "example.com" not in response.text


async def test_permission_required(intake):
    post, (a, _), _ = intake
    data = payload()
    del data["contact_permission"]
    assert (await post(a, data)).status_code == 422
    assert (await post(None, payload())).status_code == 401


async def test_session_ownership(intake):
    post, (a, b), factory = intake
    sid = str(uuid4())
    async with factory.begin() as db:
        db.add(LeadConversation(tenant_id=a.id, session_id=sid))
    data = payload() | {"request_id": None, "session_id": sid}
    assert (await post(b, data)).status_code == 404
    assert (await post(a, data | {"session_id": "missing"})).status_code == 404
    assert (await post(a, data)).json()["request_id"] == sid
    async with factory() as db:
        assert (
            await db.scalar(
                select(LeadConversation.conversation_history).where(
                    LeadConversation.session_id == sid
                )
            )
            is None
        )


async def test_race_and_restart(intake, caplog):
    post, (a, b), factory = intake
    data = payload()
    with caplog.at_level(logging.INFO):
        responses = await asyncio.gather(*(post(a, data) for _ in range(6)))
        assert all(
            r.status_code == 200
            and r.json() == {"request_id": data["request_id"], "received": True}
            for r in responses
        )
        assert (await post(a, data | {"message": "changed"})).status_code == 409
        assert (await post(b, data)).status_code == 200
    for field in ("email", "phone", "message"):
        assert data[field] not in caplog.text
    await factory.kw["bind"].dispose()
    async with factory() as db:
        rows = (
            await db.scalars(
                select(CallbackRequest).where(CallbackRequest.request_id == data["request_id"])
            )
        ).all()
        assert len(rows) == 2 and {r.tenant_id for r in rows} == {a.id, b.id}
        for row in rows:
            assert row.status == "pending" and row.contact_permission
            assert row.email == data["email"] and row.message == data["message"]
            assert row.created_at.utcoffset().total_seconds() == 0
