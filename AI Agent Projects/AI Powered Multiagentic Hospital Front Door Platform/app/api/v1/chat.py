"""Chat, sessions and conversations (patient portal)."""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import current_session, orchestrator
from app.core.errors import ValidationFailed
from app.database.session import get_db
from app.guardrails.input_validation import validate_message
from app.models import UserSession
from app.schemas.api import ChatRequest, ChatResponse, SessionOut
from app.security.rate_limit import rate_limit
from app.services.conversation_service import ConversationService
from app.services.session_service import SessionService

router = APIRouter(tags=["chat"])


@router.post("/sessions", response_model=SessionOut, dependencies=[Depends(rate_limit("auth"))])
def create_session(db: Session = Depends(get_db)):
    """Start an anonymous portal session. No account is needed; verification happens later if required."""
    s, token = SessionService(db).create()
    return SessionOut(session_token=token, expires_at=s.expires_at.isoformat())


@router.post("/chat", response_model=ChatResponse, dependencies=[Depends(rate_limit("chat"))])
async def chat(body: ChatRequest, s: UserSession = Depends(current_session), orch=Depends(orchestrator)):
    """One conversational turn through the LangGraph supervisor and agents."""
    message = validate_message(body.message)
    if not message and body.action is None:
        raise ValidationFailed("Please type a message", code="EMPTY_MESSAGE")
    action = body.action.model_dump(exclude_none=True) if body.action else None
    return await orch.handle(s.id, message, action, body.conversation_id)


@router.get("/conversations")
def list_conversations(s: UserSession = Depends(current_session), db: Session = Depends(get_db)):
    return ConversationService(db).list_for_session(s.id)


@router.get("/conversations/{conversation_id}/messages")
def conversation_messages(conversation_id: str, after_id: int = Query(0, ge=0),
                          s: UserSession = Depends(current_session), db: Session = Depends(get_db)):
    """Messages of one of this session's conversations (other sessions get 404)."""
    return ConversationService(db).messages(s.id, conversation_id, after_id)
