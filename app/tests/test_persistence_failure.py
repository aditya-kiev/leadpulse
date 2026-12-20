from unittest.mock import AsyncMock
from uuid import uuid4
import pytest
from app.config.settings import settings
from app.tests.test_real_infra import live_stack as live_stack, start
from app.services.memory import memory_service

pytestmark = pytest.mark.real_infra


@pytest.mark.parametrize("endpoint", ["start", "message"])
async def test_save_failure(live_stack, monkeypatch, endpoint):
    client, (org, _), _, _ = live_stack
    monkeypatch.setattr(
        memory_service, "save_state", AsyncMock(side_effect=RuntimeError("offline"))
    )
    resp = await client.post(
        "/webhook/" + endpoint,
        json={"session_id": str(uuid4()), "message": "Hi"},
        headers={"X-Widget-Key": org.widget_key},
    )
    assert resp.status_code == 503 and resp.json()["persisted"] is False
    assert "contact page" in resp.json()["reply"]


async def test_isolation_and_limits(live_stack, monkeypatch):
    client, (a, b), factory, _ = live_stack
    monkeypatch.setattr(settings, "webhook_rpm_limit", 50)
    monkeypatch.setattr(settings, "session_rpm_limit", 1)
    sid = (await start(client, b)).json()["session_id"]

    async def post(org, message="Hello", session=sid):
        return await client.post(
            "/webhook/message",
            headers={"X-Widget-Key": org.widget_key},
            json={"session_id": session, "message": message},
        )

    assert (await post(a)).status_code == 404
    assert (await post(b, "x" * 2001)).status_code == 422
    assert (await post(b, "x" * 70000)).status_code == 413
    assert (await post(b)).status_code == 200
    assert (await post(b)).status_code == 429
    assert (await post(b, session=str(uuid4()))).status_code == 200
    async with factory.begin() as db:
        a.billing_status = "suspended"
        db.add(a)
    assert (await start(client, a)).status_code == 401


async def test_jwt_cannot_switch_org(live_stack, monkeypatch):
    from app.services.auth import create_access_token
    from app.database.models import User, CallbackRequest
    from sqlalchemy import delete

    client, (a, b), factory, _ = live_stack
    monkeypatch.setattr("app.services.analytics.async_session_factory", factory)
    user = User(
        organization_id=a.id,
        email=f"{uuid4()}@example.com",
        display_name="Test",
        role="org_admin",
        password_hash="unused",
    )
    other = CallbackRequest(
        tenant_id=b.id, request_id=uuid4(), email="other@example.com", contact_permission=True
    )
    async with factory.begin() as db:
        db.add_all([user, other])
    try:
        headers = {"Authorization": "Bearer " + create_access_token(user.id, user.role, a.id)}
        assert (
            await client.post(f"/callbacks/{other.id}/retry", headers=headers)
        ).status_code == 404
        for url in ("/callbacks", "/leads/export.csv", "/analytics/metrics"):
            resp = await client.get(url, headers=headers, params={"tenant_id": str(b.id)})
            assert resp.status_code == 200
            assert str(b.id) not in resp.text and other.email not in resp.text
    finally:
        async with factory.begin() as db:
            await db.execute(delete(User).where(User.id == user.id))
