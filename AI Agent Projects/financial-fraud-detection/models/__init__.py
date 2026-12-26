"""Import all models so Base.metadata is complete (needed by Alembic and create_all)."""

from models.auth import (
    CustomerLoginEvent,
    Permission,
    RefreshToken,
    RevokedAccessToken,
    Role,
    User,
    role_permissions,
    user_roles,
)
from models.banking import Account, Beneficiary, Card, Customer, Merchant, Transaction
from models.fraud import (
    AgentExecution,
    ApprovalRequest,
    CustomerChallenge,
    FraudAlert,
    Investigation,
    InvestigationEvidence,
)
from models.knowledge import DocumentVersion, KnowledgeDocument
from models.system import (
    AuditLog,
    LLMCallLog,
    LLMProviderConfig,
    MLModelRecord,
    ModelConfiguration,
    RiskEngineSettings,
)

__all__ = [
    "Account",
    "AgentExecution",
    "ApprovalRequest",
    "AuditLog",
    "Beneficiary",
    "Card",
    "Customer",
    "CustomerChallenge",
    "CustomerLoginEvent",
    "DocumentVersion",
    "FraudAlert",
    "Investigation",
    "InvestigationEvidence",
    "KnowledgeDocument",
    "LLMCallLog",
    "LLMProviderConfig",
    "MLModelRecord",
    "Merchant",
    "ModelConfiguration",
    "Permission",
    "RefreshToken",
    "RevokedAccessToken",
    "RiskEngineSettings",
    "Role",
    "Transaction",
    "User",
    "role_permissions",
    "user_roles",
]
