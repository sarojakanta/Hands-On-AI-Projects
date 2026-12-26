"""Permission catalogue and role mapping: the single source of truth for RBAC.

Permissions are checked in the backend (API dependencies and the policy engine). The UI
only uses them to hide controls; hiding is never treated as protection.
"""

from __future__ import annotations

from models.enums import RoleName


class P:
    """Permission codes (use these constants instead of string literals)."""

    DASHBOARD_READ = "dashboard:read"
    TRANSACTIONS_READ = "transactions:read"
    TRANSACTIONS_INGEST = "transactions:ingest"
    ALERTS_READ = "alerts:read"
    ALERTS_TRIAGE = "alerts:triage"
    INVESTIGATIONS_READ = "investigations:read"
    INVESTIGATIONS_READ_ASSIGNED = "investigations:read_assigned"
    INVESTIGATIONS_RUN = "investigations:run"
    INVESTIGATIONS_NOTE = "investigations:note"
    INVESTIGATIONS_RECOMMEND = "investigations:recommend"
    REPORTS_READ = "reports:read"
    REPORTS_GENERATE = "reports:generate"
    APPROVALS_READ = "approvals:read"
    APPROVALS_DECIDE = "approvals:decide"
    KNOWLEDGE_READ = "knowledge:read"
    KNOWLEDGE_MANAGE = "knowledge:manage"
    RULES_MANAGE = "rules:manage"
    ML_MANAGE = "ml:manage"
    LLM_CONFIGURE = "llm:configure"
    USERS_MANAGE = "users:manage"
    AUDIT_READ = "audit:read"


PERMISSIONS: dict[str, str] = {
    P.DASHBOARD_READ: "View dashboards",
    P.TRANSACTIONS_READ: "View transactions and customer data",
    P.TRANSACTIONS_INGEST: "Submit transactions for scoring (simulated ingestion)",
    P.ALERTS_READ: "View fraud alerts and risk assessments",
    P.ALERTS_TRIAGE: "Change fraud alert status",
    P.INVESTIGATIONS_READ: "View all investigations",
    P.INVESTIGATIONS_READ_ASSIGNED: "View assigned investigations only",
    P.INVESTIGATIONS_RUN: "Start agent investigations",
    P.INVESTIGATIONS_NOTE: "Add investigation notes",
    P.INVESTIGATIONS_RECOMMEND: "Submit investigation recommendations",
    P.REPORTS_READ: "View reports",
    P.REPORTS_GENERATE: "Generate reports",
    P.APPROVALS_READ: "View approval queue",
    P.APPROVALS_DECIDE: "Approve or reject proposed actions",
    P.KNOWLEDGE_READ: "Search the knowledge base",
    P.KNOWLEDGE_MANAGE: "Upload and manage knowledge documents",
    P.RULES_MANAGE: "Manage fraud rules and thresholds",
    P.ML_MANAGE: "Train ML models and re-score transactions",
    P.LLM_CONFIGURE: "Configure LLM providers and models",
    P.USERS_MANAGE: "Manage users and roles",
    P.AUDIT_READ: "View audit logs",
}

ROLE_PERMISSIONS: dict[RoleName, frozenset[str]] = {
    RoleName.ADMIN: frozenset(PERMISSIONS),
    RoleName.FRAUD_ANALYST: frozenset(
        {
            P.DASHBOARD_READ, P.TRANSACTIONS_READ, P.ALERTS_READ, P.ALERTS_TRIAGE, P.INVESTIGATIONS_READ, P.INVESTIGATIONS_RUN,
            P.INVESTIGATIONS_NOTE, P.INVESTIGATIONS_RECOMMEND, P.REPORTS_READ, P.REPORTS_GENERATE,
            P.APPROVALS_READ, P.APPROVALS_DECIDE, P.KNOWLEDGE_READ,
        }
    ),
    RoleName.INVESTIGATOR: frozenset(
        {
            P.DASHBOARD_READ, P.INVESTIGATIONS_READ_ASSIGNED, P.INVESTIGATIONS_NOTE, P.INVESTIGATIONS_RECOMMEND,
            P.REPORTS_READ, P.KNOWLEDGE_READ,
        }
    ),
    RoleName.READ_ONLY: frozenset({P.DASHBOARD_READ, P.REPORTS_READ}),
}

ROLE_DESCRIPTIONS: dict[RoleName, str] = {
    RoleName.ADMIN: "Full application access",
    RoleName.FRAUD_ANALYST: "Investigate alerts, review findings, decide approvals",
    RoleName.INVESTIGATOR: "Work assigned investigation cases",
    RoleName.READ_ONLY: "View authorised dashboards and reports",
}
