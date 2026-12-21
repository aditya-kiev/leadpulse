from datetime import datetime
from enum import Enum
from typing import Any

from uuid import UUID, uuid5, NAMESPACE_URL
from pydantic import EmailStr, StrictBool, ConfigDict, model_validator
from pydantic import BaseModel, Field


class LeadStatus(str, Enum):
    HOT = "hot"
    WARM = "warm"
    COLD = "cold"
    UNQUALIFIED = "unqualified"


class IntentType(str, Enum):
    PURCHASE = "purchase"
    SELL = "sell"
    INFORMATION = "information"
    SUPPORT = "support"
    PARTNERSHIP = "partnership"
    UNKNOWN = "unknown"


class MessageIn(BaseModel):
    session_id: str = Field(..., description="Unique session identifier")
    message: str = Field(..., description="Message content from the lead")
    channel: str = Field("web", description="Source channel: web, whatsapp, email, chat")


class StartConversationIn(BaseModel):
    session_id: str = Field(default="", description="Optional existing session ID")
    channel: str = Field("web", description="Source channel")


class StartConversationOut(BaseModel):
    meeting_status: str = "none"
    session_id: str
    message: str
    lead_status: str | None = None
    state_persisted: bool = True


class MessageOut(BaseModel):
    session_id: str
    reply: str
    lead_status: str | None = None
    meeting_status: str = "none"
    booking_confirmed: bool = False
    meeting_time: str | None = None
    human_escalated: bool = False
    next_action: str | None = None
    state_persisted: bool = True


class ConversationHistoryOut(BaseModel):
    score_breakdown: dict | None = None
    needs_human_context: bool | None = None
    budget_original: str | None = None
    session_id: str
    lead_name: str | None = None
    company_name: str | None = None
    industry: str | None = None
    budget: float | None = None
    timeline: str | None = None
    problem_statement: str | None = None
    qualification_score: float | None = None
    lead_status: str | None = None
    meeting_status: str = "none"
    booking_confirmed: bool = False
    meeting_time: datetime | None = None
    human_escalated: bool = False
    conversation_history: list[dict[str, Any]] | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class HealthOut(BaseModel):
    migrations: bool = False
    crm_worker: bool = False
    status: str = "ok"
    version: str = "1.0.0"
    database: bool | None = None
    redis: bool | None = None


class LeadScoreIn(BaseModel):
    budget: float | None = None
    timeline: str | None = None
    industry: str | None = None
    problem_statement: str | None = None
    intent: IntentType = IntentType.UNKNOWN
    vertical: str = "generic"
    lead_type: str | None = None


class LeadScoreOut(BaseModel):
    score: float
    status: LeadStatus
    reasoning: str


class DebugStateOut(BaseModel):
    session_id: str
    lead_name: str | None = None
    company_name: str | None = None
    industry: str | None = None
    budget: float | None = None
    timeline: str | None = None
    problem_statement: str | None = None
    lead_status: str | None = None
    qualification_score: float | None = None
    missing_fields: list[str] = []
    conversation_stage: str | None = "unknown"
    next_action: str | None = None
    current_question: str | None = None
    conversation_history_len: int = 0


class MeetingBookIn(BaseModel):
    session_id: str
    proposed_time: datetime
    timezone: str = "UTC"


class MeetingBookOut(BaseModel):
    confirmed: bool
    meeting_time: datetime | None = None
    message: str


class CallbackIn(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    request_id: UUID | None = None
    session_id: str | None = Field(None, min_length=1, max_length=255)
    email: EmailStr = Field(max_length=254)
    phone: str | None = Field(None, pattern=r"^\+[1-9][0-9]{7,14}$")
    name: str | None = Field(None, max_length=120)
    message: str | None = Field(None, max_length=500)
    contact_permission: StrictBool

    @model_validator(mode="after")
    def consent_and_identity(self):
        if not self.contact_permission or not (self.request_id or self.session_id):
            raise ValueError("Explicit permission and request identity required")
        if any("\x00" in (value or "") for value in (self.name, self.message, self.session_id)):
            raise ValueError("Invalid character")
        return self

    def identity(self) -> UUID:
        if self.request_id:
            return self.request_id
        try:
            return UUID(self.session_id)
        except ValueError:
            return uuid5(NAMESPACE_URL, "leadpulse:callback:" + self.session_id)


class CallbackReceipt(BaseModel):
    request_id: UUID
    received: bool = True
    fallback: str = "For urgent help, use the business contact page."
