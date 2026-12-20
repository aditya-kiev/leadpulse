from uuid import uuid4
import pytest
from sqlalchemy import select
from app.tests.test_real_infra import live_stack as live_stack
from app.database.models import CallbackRequest
from app.config.settings import settings

pytestmark = pytest.mark.real_infra


async def test_page(live_stack, monkeypatch):
    client, (a, b), factory, _ = live_stack
    async with factory.begin() as db:
        a.brand_name = '<img src=x onerror="alert(1)">'
        b.billing_status = "suspended"
        db.add_all([a, b])
    monkeypatch.setattr(
        settings, "intake_frame_origins", {str(a.id): ["https://agency.example", "*"]}
    )
    for key in ("", "unknown", b.widget_key):
        response = await client.get("/intake", params={"k": key})
        assert response.status_code == 404 and response.text == "Not found"
    for fallback in ("javascript:alert(1)", "//example.com", "https://u@example.com", "tel:abc"):
        assert (
            await client.get("/intake", params={"k": a.widget_key, "fb": fallback})
        ).status_code == 400
    response = await client.get("/intake", params={"k": a.widget_key})
    assert response.status_code == 200
    csp = response.headers["Content-Security-Policy"]
    assert "default-src 'self'" in csp and csp.endswith("frame-ancestors https://agency.example")
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-content-type-options"] == "nosniff"
    text = response.text
    assert "<img" not in text and "&lt;img" in text
    assert "https://" not in text and "http://" not in text
    assert "crypto.randomUUID()" in text and "8000" in text
    assert 'type="checkbox" required' in text and " checked" not in text
    for fallback in ("tel:+12025550123", "https://example.com/contact"):
        assert (
            fallback
            in (await client.get("/intake", params={"k": a.widget_key, "fb": fallback})).text
        )


async def test_submit(live_stack, monkeypatch):
    client, (a, _), factory, _ = live_stack
    monkeypatch.setattr(settings, "webhook_rpm_limit", 10)
    payload = dict(
        request_id=str(uuid4()),
        name=None,
        message=None,
        email="test@example.com",
        contact_permission=True,
    )
    for _ in range(2):
        response = await client.post(
            "/webhook/callback", headers={"X-Widget-Key": a.widget_key}, json=payload
        )
        assert response.status_code == 200 and response.json()["received"]
    async with factory() as db:
        row = (
            await db.scalars(select(CallbackRequest).where(CallbackRequest.tenant_id == a.id))
        ).one()
        assert row.status == "pending" and row.email == payload["email"]
