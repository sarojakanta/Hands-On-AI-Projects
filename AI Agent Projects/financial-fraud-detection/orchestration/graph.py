"""LangGraph investigation workflow.

    START -> supervisor -> (context | agent ...) -> supervisor -> ... -> END

The supervisor is deterministic. It routes to the next step of a fixed plan, skips steps whose
preconditions are not met, stops at the deadline, and halts the run if the case cannot be
loaded. An LLM router was rejected on purpose: for a fixed regulated workflow it adds cost and
unpredictability, and the order is easy to audit this way.

Every agent runs inside ``run_agent``, which:
- records one ``AgentExecution`` row per attempt (committed, so the UI can watch progress);
- retries failures up to ``AGENT_MAX_ATTEMPTS`` (policy denials are not retried);
- stores evidence; on final failure the run continues without that agent's findings.
"""

from __future__ import annotations

import json
import operator
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, StateGraph
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from agents.analysis import CustomerBehaviourAgent, FraudRiskAgent, TransactionAnalysisAgent
from agents.base import Agent, AgentResult
from agents.investigation import ComplianceAgent, InvestigationAgent, KnowledgeGraphAgent
from agents.reporting import ActionProposalAgent, ReportingAgent
from agents.tools import AgentTools
from app.logging_config import get_logger, redact
from models.enums import AgentExecutionStatus, ApprovalStatus, EvidenceType, InvestigationStatus
from models.fraud import AgentExecution, ApprovalRequest, Investigation, InvestigationEvidence
from orchestration.context import RunContext
from security.policy_engine import PolicyViolation

logger = get_logger(__name__)
SUPERVISOR = "supervisor"


def merge_dicts(left: dict[str, Any] | None, right: dict[str, Any] | None) -> dict[str, Any]:
    return {**(left or {}), **(right or {})}


class InvestigationState(TypedDict, total=False):
    investigation_id: str
    transaction_id: str
    run_number: int
    case: dict[str, Any]
    risk: dict[str, Any]
    findings: Annotated[dict[str, Any], merge_dicts]
    completed: Annotated[list[str], operator.add]
    failed: Annotated[list[str], operator.add]
    skipped: Annotated[list[str], operator.add]
    warnings: Annotated[list[str], operator.add]
    steps: int
    halted: str


def default_agents() -> list[Agent]:
    return [TransactionAnalysisAgent(), CustomerBehaviourAgent(), FraudRiskAgent(), KnowledgeGraphAgent(),
            InvestigationAgent(), ComplianceAgent(), ReportingAgent(), ActionProposalAgent()]


def _now() -> datetime:
    return datetime.now(UTC)


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


# ------------------------------------------------------------ execution
def _start_row(ctx: RunContext, name: str, attempt: int) -> str:
    row = AgentExecution(investigation_id=ctx.investigation_id, agent_name=name, run_number=ctx.run_number,
                         attempt=attempt, status=AgentExecutionStatus.RUNNING, started_at=_now(), findings={})
    ctx.session.add(row)
    ctx.session.commit()
    return row.id


def _finish_row(ctx: RunContext, row_id: str, status: AgentExecutionStatus, started: float, *,
                findings: dict[str, Any] | None = None, result: AgentResult | None = None,
                error: str | None = None) -> None:
    row = ctx.session.get(AgentExecution, row_id)
    if row is None:  # pragma: no cover - row was committed before the attempt started
        return
    row.status = status
    row.finished_at = _now()
    row.duration_ms = int((time.perf_counter() - started) * 1000)
    row.error = error
    if findings is not None:
        row.findings = _json_safe(findings)
    if result is not None and result.usage is not None:
        u = result.usage
        row.llm_provider, row.llm_model = u.provider, u.model
        row.input_tokens, row.output_tokens, row.is_mock = u.input_tokens, u.output_tokens, u.is_mock
    ctx.session.commit()


def _store_evidence(ctx: RunContext, result: AgentResult) -> None:
    for item in result.evidence:
        ctx.session.add(InvestigationEvidence(
            investigation_id=ctx.investigation_id, evidence_type=EvidenceType(item.evidence_type),
            source=item.source[:128], title=item.title[:255], content=_json_safe(item.content),
            document_version_id=item.document_version_id))


def _safe_error(exc: BaseException) -> str:
    return redact(f"{type(exc).__name__}: {exc}")[:500]


def run_agent(agent: Agent, state: InvestigationState, ctx: RunContext) -> dict[str, Any]:
    name = agent.name
    if ctx.time_left() <= 0:
        ok, reason = False, "Investigation deadline reached"
    else:
        ok, reason = agent.should_run(dict(state), ctx)
    if not ok:
        row_id = _start_row(ctx, name, 1)
        _finish_row(ctx, row_id, AgentExecutionStatus.SKIPPED, time.perf_counter(), findings={"reason": reason})
        return {"skipped": [name], "findings": {name: {"skipped": True, "reason": reason}}}

    error = "unknown error"
    for attempt in range(1, ctx.settings.agent_max_attempts + 1):
        row_id = _start_row(ctx, name, attempt)
        started = time.perf_counter()
        try:
            result = agent.run(dict(state), ctx)
        except PolicyViolation as exc:
            ctx.session.commit()  # keep the audited denial
            error = f"Policy denied: {exc.decision.reason}"
            _finish_row(ctx, row_id, AgentExecutionStatus.FAILED, started, error=error)
            break  # not retryable: the user's permissions will not change mid-run
        except Exception as exc:  # agent bugs, data errors, unexpected provider errors
            logger.exception("Agent attempt failed", extra={"agent": name, "attempt": attempt})
            ctx.session.rollback()
            error = _safe_error(exc)
            _finish_row(ctx, row_id, AgentExecutionStatus.FAILED, started, error=error)
            continue
        if result.usage is not None and result.usage.is_mock:
            result.warnings.append("used the mock LLM; its narrative is placeholder text")
        _store_evidence(ctx, result)
        _finish_row(ctx, row_id, AgentExecutionStatus.SUCCEEDED, started,
                    findings={**result.findings, "warnings": result.warnings}, result=result)
        return {"completed": [name], "findings": {name: _json_safe(result.findings)},
                "warnings": [f"{name}: {w}" if not w.startswith(name) else w for w in result.warnings]}
    return {"failed": [name], "warnings": [f"{name} failed: {error}"]}


# ------------------------------------------------------------------ graph
def _context_node(state: InvestigationState, config: RunnableConfig) -> dict[str, Any]:
    """Supervisor's own step: load the case and the deterministic risk assessment."""
    ctx: RunContext = config["configurable"]["ctx"]
    row_id = _start_row(ctx, SUPERVISOR, 1)
    started = time.perf_counter()
    tools = AgentTools(ctx)
    try:
        case = tools.load_case(SUPERVISOR, state["transaction_id"])
        risk = tools.risk_assessment(SUPERVISOR, state["transaction_id"])
    except PolicyViolation as exc:
        ctx.session.commit()
        error = f"Policy denied: {exc.decision.reason}"
        _finish_row(ctx, row_id, AgentExecutionStatus.FAILED, started, error=error)
        return {"halted": error, "failed": ["context"]}
    except Exception as exc:
        logger.exception("Investigation context failed")
        ctx.session.rollback()
        error = _safe_error(exc)
        _finish_row(ctx, row_id, AgentExecutionStatus.FAILED, started, error=error)
        return {"halted": error, "failed": ["context"]}
    _finish_row(ctx, row_id, AgentExecutionStatus.SUCCEEDED, started,
                findings={"step": "context", "risk_score": risk["score"], "risk_category": risk["category"],
                          "plan": [a for a in PLAN if a != "context"]})
    return {"case": _json_safe(case), "risk": _json_safe(risk), "completed": ["context"]}


PLAN: list[str] = ["context"] + [a.name for a in default_agents()]


def _agent_node(agent: Agent) -> Callable[[InvestigationState, RunnableConfig], dict[str, Any]]:
    def node(state: InvestigationState, config: RunnableConfig) -> dict[str, Any]:
        return run_agent(agent, state, config["configurable"]["ctx"])
    node.__name__ = agent.name
    return node


def build_graph(agents: list[Agent]):  # type: ignore[no-untyped-def]
    plan = ["context"] + [a.name for a in agents]

    def supervisor(state: InvestigationState, config: RunnableConfig) -> dict[str, Any]:
        return {"steps": state.get("steps", 0) + 1}

    def route(state: InvestigationState) -> str:
        if state.get("halted"):
            return END
        done = set(state.get("completed", [])) | set(state.get("failed", [])) | set(state.get("skipped", []))
        return next((step for step in plan if step not in done), END)

    graph = StateGraph(InvestigationState)
    graph.add_node(SUPERVISOR, supervisor)
    graph.add_node("context", _context_node)
    for agent in agents:
        graph.add_node(agent.name, _agent_node(agent))
        graph.add_edge(agent.name, SUPERVISOR)
    graph.add_edge(START, SUPERVISOR)
    graph.add_edge("context", SUPERVISOR)
    graph.add_conditional_edges(SUPERVISOR, route, [*plan, END])
    return graph.compile()


class InvestigationOrchestrator:
    def __init__(self, agents: list[Agent] | None = None) -> None:
        self.agents = agents or default_agents()
        self.graph = build_graph(self.agents)

    def run(self, ctx: RunContext, transaction_id: str) -> dict[str, Any]:
        s: Session = ctx.session
        # Agent evidence is regenerated per run; analyst notes are kept.
        s.execute(delete(InvestigationEvidence).where(InvestigationEvidence.investigation_id == ctx.investigation_id,
                                                      InvestigationEvidence.evidence_type != EvidenceType.NOTE))
        s.commit()
        initial: InvestigationState = {"investigation_id": ctx.investigation_id, "transaction_id": transaction_id,
                                       "run_number": ctx.run_number, "findings": {}, "completed": [], "failed": [],
                                       "skipped": [], "warnings": [], "steps": 0}
        try:
            final = self.graph.invoke(initial, config={"configurable": {"ctx": ctx},
                                                       "recursion_limit": ctx.settings.agent_max_steps})
        except GraphRecursionError:
            final = {**initial, "halted": f"Execution limit reached ({ctx.settings.agent_max_steps} steps)"}
        return dict(final)


def finalize(session: Session, investigation: Investigation, final: dict[str, Any]) -> Investigation:
    report = ((final.get("findings") or {}).get("reporting") or {}).get("report")
    failed = [f for f in final.get("failed", []) if f != "context"]
    if final.get("halted"):
        investigation.run_status, investigation.run_error = "FAILED", final["halted"]
    else:
        investigation.run_status = "PARTIAL" if failed or report is None else "COMPLETED"
        investigation.run_error = None
    investigation.state = _json_safe({k: final.get(k) for k in ("completed", "failed", "skipped", "warnings",
                                                                 "steps", "halted", "run_number")}
                                     | {"findings": {k: {kk: vv for kk, vv in v.items() if kk != "report"}
                                                     for k, v in (final.get("findings") or {}).items()},
                                        "risk": {k: (final.get("risk") or {}).get(k) for k in
                                                 ("score", "category", "basis", "model_version", "config_version")}})
    if report is not None:
        report = {**report, "warnings": final.get("warnings", [])}
        investigation.report = _json_safe(report)
        investigation.summary = report["executive_summary"][:4000]
    pending = session.scalar(select(ApprovalRequest.id).where(ApprovalRequest.investigation_id == investigation.id,
                                                              ApprovalRequest.status == ApprovalStatus.PENDING))
    if investigation.status != InvestigationStatus.CLOSED:
        investigation.status = InvestigationStatus.AWAITING_APPROVAL if pending else InvestigationStatus.IN_PROGRESS
    investigation.run_finished_at = _now()
    session.commit()
    return investigation
