"""Request/response schemas for the REST API."""
from typing import Any

from pydantic import BaseModel, Field

from app.guardrails.input_validation import ChatAction


class SessionOut(BaseModel):
    session_token: str
    expires_at: str


class ChatRequest(BaseModel):
    message: str = Field("", max_length=2000)
    conversation_id: str | None = Field(None, max_length=40)
    action: ChatAction | None = None


class ChatResponse(BaseModel):
    conversation_id: str
    reply: str
    agent: str
    agent_trace: list[str]
    intent: str
    intent_source: str = ""
    status: str
    sources: list[dict] = []
    ui: dict[str, Any] = {}
    verification: dict[str, Any] = {}
    approval: dict[str, Any] | None = None
    handoff: dict[str, Any] | None = None
    emergency: bool = False
    tool_calls: list[dict] = []
    agent_steps: list[dict] = []  # agentic mode trace: tool names, success, timings (no arguments or prompts)


class IntakeRequest(BaseModel):
    full_name: str = Field(min_length=2, max_length=80)
    phone: str = Field(min_length=8, max_length=20)
    email: str | None = Field(None, max_length=160)
    consent: bool


class OtpVerifyRequest(BaseModel):
    code: str = Field(pattern=r"^\d{6}$")


class ContactUpdate(BaseModel):
    email: str | None = Field(None, max_length=160)


class EligibilityRequest(BaseModel):
    provider: str = Field(min_length=2, max_length=80)
    member_id: str = Field(min_length=6, max_length=24)


class TicketCreate(BaseModel):
    subject: str = Field(min_length=3, max_length=200)
    description: str = Field("", max_length=4000)
    category: str = Field("handoff", pattern="^(handoff|complaint|appointment|insurance|records|general)$")


class TicketResolve(BaseModel):
    note: str = Field(min_length=3, max_length=1000)


class TicketAssign(BaseModel):
    assignee_staff_id: int | None = Field(None, ge=1)


class StaffLogin(BaseModel):
    email: str = Field(min_length=3, max_length=160)
    password: str = Field(min_length=1, max_length=200)


class DecisionRequest(BaseModel):
    decision: str = Field(pattern="^(approve|reject|modify|escalate)$")
    reason: str = Field(min_length=3, max_length=1000)
    modified_payload: dict[str, Any] | None = None
