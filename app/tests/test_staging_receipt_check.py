from datetime import datetime, timezone, timedelta
import json
import pytest
import httpx
from scripts import staging_receipt_check as check


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "@example.com",
        "http://example.com",
        "example.com/",
        "a.b,c.d",
        "example.com:443",
        "x@y.org",
    ],
)
def test_refuse(bad):
    with pytest.raises(ValueError):
        check.config(
            dict(
                STAGING_BASE_URL="https://staging.example.com",
                STAGING_WIDGET_KEY="demo",
                STAGING_ADMIN_TOKEN="fake",
                STAGING_TEST_DOMAIN=bad,
            )
        )


@pytest.mark.parametrize("drill", ["normal", "replay", "after-hours", "provider-down"])
def test_drill(drill):
    sent = []
    restored = False
    callback_id = "7a60013b-68a3-4fec-844e-24779729ce08"

    def handler(request):
        nonlocal restored
        if request.url.path == "/webhook/callback":
            body = json.loads(request.content)
            assert body["email"] == "receipt-" + body["request_id"] + "@staging.example.com"
            assert body["contact_permission"] is True and "authorization" not in request.headers
            sent.append(body)
            return httpx.Response(200, json=dict(received=True, request_id=body["request_id"]))
        assert "x-widget-key" not in request.headers
        if request.url.path == f"/callbacks/{callback_id}/retry":
            restored = True
            return httpx.Response(200, json={"status": "accepted"})
        pending = drill == "provider-down" and not restored
        return httpx.Response(
            200,
            json=[
                dict(
                    id=callback_id,
                    request_id=sent[0]["request_id"],
                    status="pending" if pending else "accepted",
                    provider_status="provider_accepted",
                    provider_message_id=None if pending else "unique",
                    attempts=2 if restored else 1,
                    accepted_at=datetime.now(timezone.utc).isoformat(),
                )
            ],
        )

    with httpx.Client(
        base_url="https://staging.example.com", transport=httpx.MockTransport(handler)
    ) as client:
        row = check.check_one(
            client,
            {"X-Widget-Key": "demo"},
            {"Authorization": "fake"},
            "staging.example.com",
            drill,
            set(),
            lambda: True,
        )
    assert len(sent) == (2 if drill == "replay" else 1)
    assert sent[0] == sent[-1]
    assert restored == (drill == "provider-down")
    passed, report = check.summarize([row], drill)
    assert (
        passed
        and "p95" in report
        and "@" not in report
        and "unique" not in report.split("| Request ID")[1]
    )
    assert ("US Eastern" in report) == (drill == "after-hours")


@pytest.mark.parametrize("mode", ["missing", "duplicate", "late", "reused"])
def test_failure(mode):
    rid = None

    def handler(request):
        nonlocal rid
        if request.method == "POST":
            rid = json.loads(request.content)["request_id"]
            return httpx.Response(200, json={"request_id": rid, "received": True})
        accepted = datetime.now(timezone.utc) + timedelta(seconds=61 if mode == "late" else 0)
        return httpx.Response(
            200,
            json=[
                dict(
                    request_id=rid,
                    status="accepted",
                    attempts=1,
                    provider_status="provider_accepted",
                    provider_message_id=None if mode == "missing" else "existing",
                    accepted_at=accepted.isoformat(),
                )
            ]
            * (2 if mode == "duplicate" else 1),
        )

    with httpx.Client(
        base_url="https://staging.example.com", transport=httpx.MockTransport(handler)
    ) as client:
        row = check.check_one(
            client,
            {},
            {},
            "staging.example.com",
            "normal",
            {"existing"} if mode == "reused" else set(),
            lambda: False,
        )
    assert not check.summarize([row], "normal")[0]
