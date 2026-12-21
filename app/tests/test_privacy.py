import pytest
from datetime import datetime, timezone, timedelta
from uuid import uuid4
from sqlalchemy import delete
from app.database.models import User, LeadConversation, CallbackRequest
from app.tests.test_real_infra import live_stack as live_stack
from app.services.auth import create_access_token
from app.api.privacy import purge_expired
from app.config.settings import settings


@pytest.mark.real_infra
async def test_privacy(live_stack, monkeypatch, caplog):
    client, (a, b), factory, redis = live_stack
    user = User(
        email=f"{uuid4()}@example.com",
        organization_id=a.id,
        display_name="Test",
        role="org_admin",
        password_hash="unused",
    )
    old = datetime.now(timezone.utc) - timedelta(days=100)
    sid = str(uuid4())

    def row(tenant, status="accepted", when=old):
        return CallbackRequest(
            tenant_id=tenant.id,
            status=status,
            request_id=uuid4(),
            email="lead@example.com",
            contact_permission=True,
            updated_at=when,
        )

    own, foreign, stale, unresolved = (
        row(a),
        row(b, when=datetime.now(timezone.utc)),
        row(a),
        row(a, "pending"),
    )
    own.session_id = sid
    chat = LeadConversation(tenant_id=a.id, session_id=sid, lead_name="Test")
    async with factory.begin() as db:
        db.add_all([own, foreign, stale, unresolved, user, chat])
    try:
        caplog.set_level("INFO", logger="app.api.privacy")
        headers = {"Authorization": "Bearer " + create_access_token(user.id, user.role, a.id)}
        path = "/leads/data/"
        for method in ("GET", "DELETE"):
            assert (
                await client.request(method, path + str(foreign.request_id), headers=headers)
            ).status_code == 404
            assert (
                await client.request(
                    method, path + str(own.request_id), headers={"X-Widget-Key": a.widget_key}
                )
            ).status_code == 401
        result = await client.get(path + str(own.request_id), headers=headers)
        assert (
            result.status_code == 200
            and result.json()["lead_conversations"][0]["lead_name"] == "Test"
        )
        assert (await client.delete(path + str(own.request_id), headers=headers)).status_code == 204
        assert "privacy action=delete" in caplog.text and "privacy action=export" in caplog.text
        monkeypatch.setattr(settings, "retention_days", 90)
        await purge_expired(a.id)
        async with factory() as db:
            for item in [chat, own, stale]:
                assert await db.get(type(item), item.id) is None
            for item in [foreign, unresolved]:
                assert await db.get(type(item), item.id) is not None
    finally:
        async with factory.begin() as db:
            await db.execute(delete(User).where(User.id == user.id))
