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
            and r.json()
            == {
                "request_id": data["request_id"],
                "received": True,
                "fallback": "For urgent help, use the business contact page.",
            }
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


@pytest.mark.parametrize("reason", ["timeout", "rate_limited", "stub", "rejected", None])
async def test_alert_claim_and_retry(intake, live_stack, monkeypatch, reason, caplog):
    from app.database.models import User
    from app.services.auth import create_access_token
    from app.services import notifications

    post, (a, b), factory = intake
    client = live_stack[0]
    users = [
        User(
            organization_id=org.id,
            email=f"{uuid4()}@example.com",
            display_name="Test",
            role="org_admin",
            password_hash="unused",
        )
        for org in (a, b)
    ]
    async with factory.begin() as db:
        db.add_all(users)
    try:
        auth, other = [
            {"Authorization": "Bearer " + create_access_token(u.id, u.role, u.organization_id)}
            for u in users
        ]
        monkeypatch.setattr(notifications, "async_session_factory", factory)
        ok = {"status": "sent", "id": "provider-id"}
        send = AsyncMock(return_value=ok if not reason else {"status": "failed", "reason": reason})
        monkeypatch.setattr(notifications, "send_email", send)
        data = payload()
        replies = await asyncio.gather(*(post(a, data) for _ in range(4)))
        assert all(r.status_code == 200 for r in replies)
        send.assert_awaited_once()
        assert send.await_args.args[0] == users[0].email
        assert data["email"] not in caplog.text
        first = send.await_args.kwargs["idempotency_key"]
        await factory.kw["bind"].dispose()
        rows = (await client.get("/callbacks?limit=1", headers=auth)).json()
        row = rows[0]
        assert row["attempts"] == 1 and row["status"] == (
            "accepted" if not reason else "failed" if reason == "rejected" else "pending"
        )
        path = "/callbacks/" + row["id"]
        assert (await client.get("/callbacks", headers=other)).json() == []
        assert (await client.post(path + "/retry", headers=other)).status_code == 404
        assert (await client.post(path + "/mark-reconciled", headers=other)).status_code == 404
        if reason:
            send.return_value = ok
            assert (await client.post(path + "/retry", headers=auth)).json()["status"] == "accepted"
            assert send.await_args.kwargs["idempotency_key"] == first
        assert (await client.post(path + "/retry", headers=auth)).status_code == 409
        assert send.await_count == 1 + int(bool(reason))
        assert (await client.post(path + "/mark-reconciled", headers=auth)).json()[
            "status"
        ] == "reconciled"
    finally:
        from sqlalchemy import delete

        async with factory.begin() as db:
            await db.execute(delete(User).where(User.organization_id.in_([a.id, b.id])))


async def test_no_recipient(intake, monkeypatch):
    post, (a, _), factory = intake
    monkeypatch.setattr("app.services.notifications.async_session_factory", factory)
    send = AsyncMock()
    monkeypatch.setattr("app.services.notifications.send_email", send)
    assert (await post(a, payload())).status_code == 200
    async with factory() as db:
        row = await db.scalar(select(CallbackRequest).where(CallbackRequest.tenant_id == a.id))
        assert row.provider_status == "missing_admin" and row.attempts == 1
    send.assert_not_called()


async def test_reminder_once_per_tenant(intake, monkeypatch):
    from app.services import notifications
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import update

    post, (a, _), factory = intake
    monkeypatch.setattr(notifications, "async_session_factory", factory)
    await post(a, payload())
    async with factory.begin() as db:
        await db.execute(
            update(CallbackRequest)
            .where(CallbackRequest.tenant_id == a.id)
            .values(created_at=datetime.now(timezone.utc) - timedelta(minutes=11))
        )
    send = AsyncMock(return_value={"status": "sent", "id": "resend-test"})
    monkeypatch.setattr(notifications, "send_email", send)
    monkeypatch.setattr(
        notifications, "get_org_admin_email", AsyncMock(return_value="staff@example.com")
    )
    await notifications.remind_pending()
    await notifications.remind_pending()
    keys = [
        c.kwargs["idempotency_key"]
        for c in send.await_args_list
        if str(a.id) in c.kwargs["idempotency_key"]
    ]
    assert len(keys) == 1
