"""Signed, opt-in delivery to an operator-configured HTTPS endpoint."""

import hashlib
import hmac
import json
from urllib.parse import urlsplit
import httpx
from app.integrations.base import CRMIntegration, PushResult


class WebhookFallbackIntegration(CRMIntegration):
    integration_type = "webhook"

    async def connect(self):
        config = self.config.credentials
        url = urlsplit(config.get("url") or "")
        return bool(
            url.scheme == "https"
            and url.hostname
            and not url.username
            and not url.password
            and config.get("signing_secret")
        )

    async def refresh_token(self):
        return await self.connect()

    async def push_lead(self, lead_data):
        if not await self.connect():
            return PushResult(False, status="not_configured")
        cfg = self.config.credentials
        body = json.dumps(
            self._apply_field_mapping(lead_data), sort_keys=True, default=str, separators=(",", ":")
        ).encode()
        signature = hmac.new(cfg["signing_secret"].encode(), body, hashlib.sha256).hexdigest()
        headers = {
            "Content-Type": "application/json",
            "X-LeadPulse-Signature": "sha256=" + signature,
            "Idempotency-Key": hashlib.sha256(body).hexdigest(),
        }
        try:
            async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
                response = await client.post(cfg["url"], content=body, headers=headers)
                response.raise_for_status()
                return PushResult.from_response(response, response.json().get("id"))
        except (httpx.HTTPError, ValueError, AttributeError):
            return PushResult(False, status="failed", error_message="Webhook not acknowledged")

    async def pull_status(self, external_id):
        return {"external_id": external_id, "status": "unsupported"}
