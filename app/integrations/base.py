from enum import StrEnum
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import UUID


class DeliveryStatus(StrEnum):
    DELIVERED = "delivered"
    QUEUED = "queued"
    NOT_CONFIGURED = "not_configured"
    FAILED = "failed"
    UNSUPPORTED = "unsupported"


@dataclass
class PushResult:
    success: bool
    external_id: str | None = None
    status: DeliveryStatus = DeliveryStatus.FAILED
    error_message: str | None = None
    raw_response: dict | None = None
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    http_status: int | None = None

    def __post_init__(self):
        if self.status in ("connect_failed", "no_company_id"):
            self.status = DeliveryStatus.NOT_CONFIGURED
        elif self.status not in set(DeliveryStatus):
            self.status = DeliveryStatus.FAILED
        else:
            self.status = DeliveryStatus(self.status)
        if (
            self.success
            and self.http_status
            and 200 <= self.http_status < 300
            and self.external_id
            and self.external_id.strip()
        ):
            self.status = DeliveryStatus.DELIVERED
        else:
            self.success = False
            if self.status == DeliveryStatus.DELIVERED:
                self.status = DeliveryStatus.FAILED

    @classmethod
    def from_response(cls, response, record_id):
        if (
            isinstance(record_id, bool)
            or not isinstance(record_id, (str, int))
            or not str(record_id).strip()
        ):
            return cls(False, error_message="Missing vendor record ID")
        return cls(
            True,
            external_id=str(record_id),
            http_status=response.status_code,
            raw_response={"id": str(record_id)},
        )


@dataclass
class CRMConfig:
    integration_type: str
    credentials: dict  # decrypted
    field_mapping: dict | None = None
    is_active: bool = True


class CRMIntegration(ABC):
    integration_type: str = ""

    def __init__(self, tenant_id: UUID, config: CRMConfig):
        self.tenant_id = tenant_id
        self.config = config
        self._connected = False

    @abstractmethod
    async def connect(self) -> bool: ...

    @abstractmethod
    async def refresh_token(self) -> bool: ...

    @abstractmethod
    async def push_lead(self, lead_data: dict) -> PushResult: ...

    @abstractmethod
    async def pull_status(self, external_id: str) -> dict | None: ...

    async def disconnect(self) -> bool:
        self._connected = False
        return True

    def _apply_field_mapping(self, lead_data: dict) -> dict:
        if not self.config.field_mapping:
            return lead_data
        mapped = {}
        for our_key, crm_key in self.config.field_mapping.items():
            if our_key in lead_data:
                mapped[crm_key] = lead_data[our_key]
        return mapped
