"""Policy Enforcement Engine.

Every sensitive tool invocation, whether by an agent or by a human through a service, goes
through ``PolicyEnforcementEngine.invoke``. The engine:

1. denies by default (unknown tools are rejected);
2. requires an authenticated human principal (agents act on someone's behalf);
3. never lets an agent use an EXECUTE-level tool;
4. restricts tools to the agents they are registered for;
5. requires the principal to hold the tool's permission;
6. for high-impact EXECUTE tools, requires an APPROVED approval request that matches the
   action and target, and marks it EXECUTED atomically so it can never run twice;
7. audits every decision, allowed or denied.

Real banking operations are never performed: EXECUTE tools in this POC are simulations.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, TypeVar

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.logging_config import get_logger
from models.enums import ApprovalActionType, ApprovalStatus
from models.fraud import ApprovalRequest
from security.audit import AuditAction, AuditService
from security.permissions import P
from security.principal import Principal

logger = get_logger(__name__)
T = TypeVar("T")


class PermissionLevel(StrEnum):
    READ = "READ"  # retrieve and inspect authorised information
    PREPARE = "PREPARE"  # draft reports, recommendations, proposed actions
    EXECUTE = "EXECUTE"  # perform an approved operation


@dataclass(frozen=True)
class ToolPolicy:
    name: str
    level: PermissionLevel
    required_permission: str
    # None: any agent (or a human) may call it. Empty set: humans only.
    allowed_agents: frozenset[str] | None = None
    approval_action: ApprovalActionType | None = None
    description: str = ""

    def __post_init__(self) -> None:
        if self.level == PermissionLevel.EXECUTE and self.approval_action is None:
            raise ValueError(f"EXECUTE tool '{self.name}' must declare an approval_action")


@dataclass(frozen=True)
class PolicyRequest:
    tool: str
    principal: Principal | None
    agent_name: str | None = None
    resource_type: str | None = None
    resource_id: str | None = None
    approval_id: str | None = None
    context: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    reason: str
    tool: str
    level: PermissionLevel | None = None


class PolicyViolation(PermissionError):
    def __init__(self, decision: PolicyDecision) -> None:
        super().__init__(decision.reason)
        self.decision = decision


class DuplicateExecutionError(PolicyViolation):
    pass


def _now() -> datetime:
    return datetime.now(UTC)


class PolicyEnforcementEngine:
    def __init__(self, policies: Iterable[ToolPolicy] = ()) -> None:
        self._policies: dict[str, ToolPolicy] = {}
        for policy in policies:
            self.register(policy)

    # ------------------------------------------------------------- registry
    def register(self, policy: ToolPolicy) -> None:
        if policy.name in self._policies:
            raise ValueError(f"Tool policy already registered: {policy.name}")
        self._policies[policy.name] = policy

    def policy(self, tool: str) -> ToolPolicy | None:
        return self._policies.get(tool)

    @property
    def tools(self) -> list[ToolPolicy]:
        return sorted(self._policies.values(), key=lambda p: p.name)

    # ------------------------------------------------------------- decisions
    def _decide(self, req: PolicyRequest, session: Session) -> PolicyDecision:
        policy = self._policies.get(req.tool)
        if policy is None:
            return PolicyDecision(False, "Unknown tool (default deny)", req.tool)
        deny = lambda reason: PolicyDecision(False, reason, req.tool, policy.level)  # noqa: E731

        if req.principal is None:
            return deny("No authenticated principal")
        if req.agent_name is not None:
            if policy.level == PermissionLevel.EXECUTE:
                return deny("Agents may not invoke EXECUTE tools; human approval and execution required")
            if policy.allowed_agents is not None and req.agent_name not in policy.allowed_agents:
                return deny(f"Agent '{req.agent_name}' is not allowed to use this tool")
        if not req.principal.has(policy.required_permission):
            return deny(f"Missing permission: {policy.required_permission}")
        if policy.approval_action is not None:
            reason = self._check_approval(policy, req, session)
            if reason is not None:
                return deny(reason)
        return PolicyDecision(True, "Allowed", req.tool, policy.level)

    @staticmethod
    def _check_approval(policy: ToolPolicy, req: PolicyRequest, session: Session) -> str | None:
        if not req.approval_id:
            return "Approved approval request required"
        approval = session.get(ApprovalRequest, req.approval_id)
        if approval is None:
            return "Approval request not found"
        if approval.status == ApprovalStatus.EXECUTED or approval.executed_at is not None:
            return "Approval request already executed"
        if approval.status != ApprovalStatus.APPROVED:
            return f"Approval request is {approval.status.value}, not APPROVED"
        if approval.action_type != policy.approval_action:
            return "Approval request is for a different action"
        if req.resource_id is None or approval.target_entity_id != req.resource_id:
            return "Approval request is for a different target"
        return None

    def evaluate(self, req: PolicyRequest, session: Session, *, audit: bool = True) -> PolicyDecision:
        decision = self._decide(req, session)
        if audit:
            AuditService(session).record(
                AuditAction.POLICY_DECISION,
                actor_type="AGENT" if req.agent_name else "USER",
                actor_id=req.agent_name or (req.principal.user_id if req.principal else None),
                outcome="ALLOWED" if decision.allowed else "DENIED",
                entity_type=req.resource_type,
                entity_id=req.resource_id,
                details={
                    "tool": req.tool,
                    "level": decision.level.value if decision.level else None,
                    "reason": decision.reason,
                    "on_behalf_of": req.principal.user_id if req.principal else None,
                    "approval_id": req.approval_id,
                },
            )
        if not decision.allowed:
            logger.warning("Policy denied tool call", extra={"tool": req.tool, "reason": decision.reason})
        return decision

    def invoke(self, req: PolicyRequest, session: Session, func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """Evaluate, then run ``func`` only if allowed. Raises PolicyViolation on denial."""
        decision = self.evaluate(req, session)
        if not decision.allowed:
            raise PolicyViolation(decision)

        policy = self._policies[req.tool]
        if policy.approval_action is not None:
            # Claim the approval atomically before running: only one caller can flip
            # APPROVED -> EXECUTED, so concurrent or repeated calls cannot execute twice.
            claimed = session.execute(
                update(ApprovalRequest)
                .where(
                    ApprovalRequest.id == req.approval_id,
                    ApprovalRequest.status == ApprovalStatus.APPROVED,
                    ApprovalRequest.executed_at.is_(None),
                )
                .values(status=ApprovalStatus.EXECUTED, executed_at=_now())
                .execution_options(synchronize_session="fetch")
            ).rowcount
            if claimed != 1:
                raise DuplicateExecutionError(
                    PolicyDecision(False, "Approval request already executed", req.tool, policy.level)
                )

        result = func(*args, **kwargs)
        if policy.level != PermissionLevel.READ:
            AuditService(session).record(
                AuditAction.TOOL_EXECUTED,
                actor_type="AGENT" if req.agent_name else "USER",
                actor_id=req.agent_name or req.principal.user_id,  # type: ignore[union-attr]
                entity_type=req.resource_type,
                entity_id=req.resource_id,
                details={"tool": req.tool, "level": policy.level.value, "approval_id": req.approval_id},
            )
        return result


# Tool catalogue. Implementations arrive with the agents (Phase 6) and the approval
# workflow (Phase 8); policies are defined now so enforcement is in place from the start.
DEFAULT_TOOL_POLICIES: tuple[ToolPolicy, ...] = (
    ToolPolicy("transactions.read", PermissionLevel.READ, P.TRANSACTIONS_READ, description="Read transactions"),
    ToolPolicy("customer_profile.read", PermissionLevel.READ, P.TRANSACTIONS_READ,
               description="Read customer profile and history"),
    ToolPolicy("knowledge.search", PermissionLevel.READ, P.KNOWLEDGE_READ, description="RAG search"),
    ToolPolicy("graph.query", PermissionLevel.READ, P.TRANSACTIONS_READ, description="Knowledge graph queries"),
    ToolPolicy("report.prepare", PermissionLevel.PREPARE, P.REPORTS_GENERATE, description="Draft a report"),
    ToolPolicy("action.propose", PermissionLevel.PREPARE, P.INVESTIGATIONS_RECOMMEND,
               description="Create a PENDING approval request"),
    ToolPolicy("account.block", PermissionLevel.EXECUTE, P.APPROVALS_DECIDE, frozenset(),
               ApprovalActionType.BLOCK_ACCOUNT, "Simulated account block"),
    ToolPolicy("transaction.freeze", PermissionLevel.EXECUTE, P.APPROVALS_DECIDE, frozenset(),
               ApprovalActionType.FREEZE_TRANSACTION, "Simulated transaction freeze"),
    ToolPolicy("beneficiary.block", PermissionLevel.EXECUTE, P.APPROVALS_DECIDE, frozenset(),
               ApprovalActionType.BLOCK_BENEFICIARY, "Simulated beneficiary block"),
    ToolPolicy("card.block", PermissionLevel.EXECUTE, P.APPROVALS_DECIDE, frozenset(),
               ApprovalActionType.BLOCK_CARD, "Simulated card block"),
    ToolPolicy("investigation.close", PermissionLevel.EXECUTE, P.APPROVALS_DECIDE, frozenset(),
               ApprovalActionType.CLOSE_INVESTIGATION, "Close an investigation"),
)


def build_default_engine() -> PolicyEnforcementEngine:
    return PolicyEnforcementEngine(DEFAULT_TOOL_POLICIES)
