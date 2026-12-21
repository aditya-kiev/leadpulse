import csv
import io
import hmac
import hashlib
from uuid import uuid4
from unittest.mock import AsyncMock, patch
import httpx
import pytest
from sqlalchemy import delete
from app.database.models import CallbackRequest, User
from app.integrations.base import CRMConfig, PushResult
from app.integrations.registry import get_integration_class
from app.services.auth import create_access_token
from app.services import crm_worker
from app.tests.test_real_infra import live_stack as live_stack


@pytest.mark.parametrize("vendor", ["webhook", "fub", "kvcore"])
@pytest.mark.parametrize(
    "code,body,expected", [(201, {"id": 123}, True), (200, {}, False), (500, {"id": 123}, False)]
)
async def test_synthetic_contract(vendor, code, body, expected):
    # Synthetic fixtures, no vendor production capture.
    cfg = CRMConfig(
        vendor, {"url": "https://example.com/events", "signing_secret": "test", "company_id": "1"}
    )
    integration = get_integration_class(vendor)(uuid4(), cfg)
    integration._connected = True
    response = httpx.Response(code, json=body, request=httpx.Request("POST", "https://example.com"))
    with patch.object(
        httpx.AsyncClient, "post", new_callable=AsyncMock, return_value=response
    ) as send:
        result = await integration.push_lead({"lead_name": "Demo"})
    assert result.success is expected
    assert result.status == ("delivered" if expected else "failed")
    if expected:
        assert result.external_id == "123"
    if vendor == "webhook":
        data = send.await_args.kwargs
        assert (
            data["headers"]["X-LeadPulse-Signature"]
            == "sha256=" + hmac.new(b"test", data["content"], hashlib.sha256).hexdigest()
        )


async def test_unconfigured_no_retry(monkeypatch):
    from app.agent.tools import crm

    queue = AsyncMock()
    monkeypatch.setattr(crm, "enqueue_crm_push", queue)
    monkeypatch.setattr(crm, "log_crm_push", AsyncMock())
    for name, status in (("webhook", "not_configured"), ("ams360", "unsupported")):
        adapter = get_integration_class(name)(uuid4(), CRMConfig(name, {}))
        monkeypatch.setattr(crm, "resolve_integration", AsyncMock(return_value=adapter))
        assert (await crm.update_crm("s", {}, uuid4()))["status"] == status
    queue.assert_not_awaited()


async def test_dead_letter(monkeypatch):
    redis = AsyncMock()
    adapter = AsyncMock()
    adapter.push_lead.return_value = PushResult(False)
    monkeypatch.setattr(crm_worker, "get_redis", AsyncMock(return_value=redis))
    monkeypatch.setattr(crm_worker, "resolve_integration", AsyncMock(return_value=adapter))
    log = AsyncMock()
    monkeypatch.setattr(crm_worker, "log_crm_push", log)
    await crm_worker.process_push(
        dict(
            tenant_id=str(uuid4()), session_id="s", lead_data={}, integration_type="fub", attempt=4
        )
    )
    assert redis.lpush.await_args.args[0].endswith(":dead")
    assert log.await_args.kwargs["attempt"] == 5


@pytest.mark.real_infra
async def test_export(live_stack):
    client, (a, b), factory, _ = live_stack
    user = User(
        organization_id=a.id,
        role="org_admin",
        display_name="Demo",
        email=f"{uuid4()}@example.com",
        password_hash="unused",
    )
    async with factory.begin() as db:
        db.add(user)
        for org, name in [(a, "=1+2"), (a, "+1"), (a, "-2"), (a, "@foo"), (b, "other tenant")]:
            db.add(
                CallbackRequest(
                    tenant_id=org.id,
                    request_id=uuid4(),
                    name=name,
                    email="example@example.com",
                    contact_permission=True,
                )
            )
    try:
        assert (await client.get("/leads/export.csv")).status_code == 401
        headers = {"Authorization": "Bearer " + create_access_token(user.id, user.role, a.id)}
        resp = await client.get("/leads/export.csv", headers=headers)
        assert resp.status_code == 200
        rows = list(csv.DictReader(io.StringIO(resp.text)))
        assert len(rows) == 4 and all(r["name"].startswith("'") for r in rows)
        assert "other tenant" not in resp.text
    finally:
        async with factory.begin() as db:
            await db.execute(delete(User).where(User.id == user.id))
