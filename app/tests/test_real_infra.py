"""Release gates using authenticated requests, real SQL transactions and Redis."""

import os
from uuid import uuid4
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config.settings import settings
from app.database.models import LeadConversation, Organization
from app.main import app
from app.services.redis import close_redis, get_redis

pytestmark = pytest.mark.real_infra


@pytest.fixture
async def live_stack(monkeypatch):
    assert settings.auth_enabled
    engine = create_async_engine(os.environ["TEST_DATABASE_URL"])
    factory = async_sessionmaker(engine, expire_on_commit=False)
    for module in ("app.database.session", "app.services.memory", "app.api.conversation"):
        monkeypatch.setattr(module + ".async_session_factory", factory)
    await close_redis()
    redis = await get_redis()
    assert redis is not None and await redis.ping()
    monkeypatch.setattr(settings, "webhook_rpm_limit", 1)
    # Only the external inference boundary is replaced. Never call a vendor.
    monkeypatch.setattr(
        "app.api.webhook.run_agent",
        AsyncMock(
            return_value={"conversation_history": [{"role": "assistant", "content": "Hello"}]}
        ),
    )
    orgs = [Organization(name="Test", slug=uuid4().hex, widget_key=uuid4().hex) for _ in range(2)]
    async with factory.begin() as db:
        db.add_all(orgs)
    ids = [org.id for org in orgs]
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, orgs, factory, redis
    finally:
        async with factory.begin() as db:
            await db.execute(delete(LeadConversation).where(LeadConversation.tenant_id.in_(ids)))
            await db.execute(delete(Organization).where(Organization.id.in_(ids)))
        await engine.dispose()
        await close_redis()


async def start(client, org):
    return await client.post(
        "/webhook/start", json={"channel": "web"}, headers={"X-Widget-Key": org.widget_key}
    )


async def test_auth(live_stack):
    client, orgs, _, _ = live_stack
    assert (await client.post("/webhook/start", json={"channel": "web"})).status_code == 401
    assert (await start(client, orgs[0])).status_code == 200


async def test_tenant_isolation(live_stack):
    client, (a, b), _, _ = live_stack
    sid = (await start(client, a)).json()["session_id"]
    for org, status in ((a, 200), (b, 404)):
        assert (
            await client.get(f"/conversation/{sid}", headers={"X-Widget-Key": org.widget_key})
        ).status_code == status


async def test_persistence(live_stack):
    client, (a, _), factory, _ = live_stack
    response = (await start(client, a)).json()
    assert response["state_persisted"]
    async with factory() as db:
        row = await db.scalar(
            select(LeadConversation).where(LeadConversation.session_id == response["session_id"])
        )
        assert row.tenant_id == a.id
        assert row.conversation_history[-1]["content"] == "Hello"


async def test_redis_limits(live_stack):
    client, (a, b), _, redis = live_stack
    assert (await start(client, a)).status_code == 200
    assert await redis.exists(f"ratelimit:webhook:{a.id}:127.0.0.1:global")
    assert (await start(client, a)).status_code == 429
    assert (await start(client, b)).status_code == 200
