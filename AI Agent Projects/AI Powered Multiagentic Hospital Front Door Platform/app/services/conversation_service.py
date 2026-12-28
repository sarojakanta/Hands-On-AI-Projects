"""Conversations bound to a session (session isolation) with PII-minimized message storage."""
import json
import re
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import NotFound
from app.models import Conversation, Message
from app.security.audit import audit
from app.security.masking import mask_contact_pii

_OTP_LIKE = re.compile(r"(?<!\d)\d{6}(?!\d)")


def minimize(text: str) -> str:
    """Mask contact identifiers and 6-digit codes (OTPs) before a message is stored."""
    return _OTP_LIKE.sub("******", mask_contact_pii(text or ""))


class ConversationService:
    def __init__(self, db: Session):
        self.db = db

    def get_owned(self, session_id: str, conversation_id: str) -> Conversation:
        conv = self.db.get(Conversation, conversation_id)
        if conv is None or conv.session_id != session_id:
            audit("conversation_access_denied", outcome="denied", actor_type="patient_session", actor_id=session_id,
                  resource_type="conversation", resource_id=conversation_id[:40])
            raise NotFound("Conversation not found", code="CONVERSATION_NOT_FOUND")
        return conv

    def get_or_create(self, session_id: str, conversation_id: str | None) -> Conversation:
        if conversation_id:
            return self.get_owned(session_id, conversation_id)
        conv = Conversation(id=uuid.uuid4().hex, session_id=session_id, state_json="{}")
        self.db.add(conv)
        self.db.commit()
        return conv

    def get(self, conversation_id: str) -> Conversation | None:
        return self.db.get(Conversation, conversation_id)

    @staticmethod
    def load_state(conv: Conversation) -> dict:
        try:
            return json.loads(conv.state_json or "{}")
        except ValueError:
            return {}

    def save_state(self, conversation_id: str, state: dict) -> None:
        conv = self.db.get(Conversation, conversation_id)
        if conv:
            conv.state_json = json.dumps(state, default=str)
            self.db.commit()

    def add_message(self, conversation_id: str, role: str, content: str, agent: str | None = None,
                    metadata: dict | None = None) -> Message:
        m = Message(conversation_id=conversation_id, role=role, content=minimize(content)[:8000], agent=agent,
                    metadata_json=json.dumps(metadata, default=str) if metadata else None)
        self.db.add(m)
        self.db.commit()
        return m

    def messages(self, session_id: str, conversation_id: str, after_id: int = 0) -> list[dict]:
        self.get_owned(session_id, conversation_id)
        rows = self.db.scalars(select(Message).where(Message.conversation_id == conversation_id, Message.id > after_id)
                               .order_by(Message.id))
        return [{"id": m.id, "role": m.role, "content": m.content, "agent": m.agent,
                 "metadata": json.loads(m.metadata_json) if m.metadata_json else None,
                 "created_at": m.created_at.isoformat()} for m in rows]

    def recent(self, conversation_id: str, limit: int = 8, chars: int = 400) -> list[dict]:
        """The last ``limit`` patient/assistant messages, oldest first, as stored (contacts and codes masked).

        This is the shared conversation memory the supervisor and agents see in agentic mode.
        """
        if limit <= 0:
            return []
        rows = list(self.db.scalars(select(Message).where(Message.conversation_id == conversation_id,
                                                          Message.role.in_(("user", "assistant")))
                                    .order_by(Message.id.desc()).limit(limit)))
        return [{"role": m.role, "content": (m.content or "")[:chars], "agent": m.agent} for m in reversed(rows)]

    def list_for_session(self, session_id: str) -> list[dict]:
        rows = self.db.scalars(select(Conversation).where(Conversation.session_id == session_id)
                               .order_by(Conversation.created_at.desc()))
        return [{"id": c.id, "status": c.status, "created_at": c.created_at.isoformat(),
                 "updated_at": c.updated_at.isoformat()} for c in rows]
