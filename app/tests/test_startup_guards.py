import pytest
from uuid import uuid4
from app.config.settings import settings
from app.main import production_guards, scrub_event
from app.services.logging_config import redact
from app.tests.test_real_infra import live_stack as live_stack


@pytest.mark.parametrize(
    "field,value",
    [
        ("auth_enabled", False),
        ("debug", True),
        ("allowed_origins", []),
        ("allowed_origins", ["*"]),
        *(
            (name, "")
            for name in ("jwt_secret_key", "demo_token_secret", "crm_encryption_key", "api_key")
        ),
    ],
)
def test_guards(field, value, monkeypatch):
    for key in ("jwt_secret_key", "demo_token_secret", "crm_encryption_key", "api_key"):
        monkeypatch.setattr(settings, key, uuid4().hex)
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "debug", False)
    monkeypatch.setattr(settings, "allowed_origins", ["https://example.com"])
    monkeypatch.setattr(settings, "environment", "production")
    production_guards()
    monkeypatch.setattr(settings, field, value)
    with pytest.raises(RuntimeError):
        production_guards()


def test_scrub():
    sample = "test@example.com +1 (202) 555-0199"
    assert "example" not in redact(sample) and "0199" not in redact(sample)
    assert sample not in str(
        scrub_event(
            {
                "request": {"headers": sample, "data": sample},
                "breadcrumbs": [sample],
                "extra": {"x": sample},
            },
            None,
        )
    )


@pytest.mark.real_infra
async def test_registration_and_degraded(live_stack, monkeypatch):
    client, _, factory, redis = live_stack
    assert not settings.allow_public_registration
    body = dict(email=f"{uuid4()}@example.com", password=uuid4().hex, display_name="Example")
    from httpx import ASGITransport, AsyncClient
    from app.main import app
    from ipaddress import IPv6Address

    ip = str(IPv6Address(uuid4().int))
    async with AsyncClient(
        transport=ASGITransport(app=app, client=(ip, 1)), base_url="http://test"
    ) as isolated:
        assert (await isolated.post("/auth/register", json=body)).status_code == 403
    monkeypatch.setattr(settings, "environment", "production")
    response = await client.get("/health")
    assert (
        response.status_code == 503
        and response.json()["migrations"]
        and not response.json()["crm_worker"]
    )
    await redis.set("crm:heartbeat", "1", ex=10)
    try:
        assert (await client.get("/health")).status_code == 200
    finally:
        await redis.delete("crm:heartbeat")
