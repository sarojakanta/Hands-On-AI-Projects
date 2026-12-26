"""Per-run dependencies, passed to every LangGraph node through ``config['configurable']['ctx']``.

Kept out of the graph state on purpose: the state is data that is persisted and shown to users;
the context holds live objects (database session, the acting principal, services).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.config import Settings
from llm.manager import LLMManager
from rag.index import KnowledgeIndex
from security.policy_engine import PolicyEnforcementEngine
from security.principal import Principal
from services.risk_service import ModelRegistry


@dataclass
class RunContext:
    session: Session
    settings: Settings
    principal: Principal
    policy: PolicyEnforcementEngine
    llm: LLMManager
    knowledge_index: KnowledgeIndex
    model_registry: ModelRegistry
    investigation_id: str
    run_number: int
    deadline: float
    clock: Callable[[], float] = field(default=time.monotonic)

    def time_left(self) -> float:
        return self.deadline - self.clock()
