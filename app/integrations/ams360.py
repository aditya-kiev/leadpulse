"""Unsupported. AMS360 requires SOAP/WCF WSAPI and a Vertafore partner agreement."""

from app.integrations.base import CRMIntegration, PushResult
from app.integrations.registry import register_integration


class AMS360Integration(CRMIntegration):
    integration_type = "ams360"

    async def connect(self):
        return False

    async def refresh_token(self):
        return False

    async def push_lead(self, lead_data):
        return PushResult(False, status="unsupported", error_message=__doc__)

    async def pull_status(self, external_id):
        return None


register_integration("ams360", AMS360Integration)
