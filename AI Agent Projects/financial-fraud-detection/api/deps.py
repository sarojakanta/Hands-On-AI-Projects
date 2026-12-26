"""FastAPI dependency providers (dependency injection wiring).

Authentication and authorisation are enforced here, in the backend, for every protected
route. ``require(...)`` is the only way routes declare the permissions they need.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.logging_config import get_logger
from auth.passwords import PasswordService
from auth.service import AuthService, RequestMeta
from auth.tokens import TokenError, TokenService
from database.session import get_db
from security.audit import AuditAction, record_independent
from security.policy_engine import PolicyEnforcementEngine
from security.http import resolve_client_ip
from security.principal import Principal
from security.rate_limit import SlidingWindowRateLimiter
from services.alert_service import AlertService
from services.approval_service import ApprovalService
from services.banking_service import BankingService
from services.behaviour_service import BehaviourService
from services.confirmation_service import ConfirmationService
from llm.manager import LLMManager
from services.ingestion_service import IngestionService
from services.investigation_service import InvestigationRunner, InvestigationService
from services.knowledge_service import KnowledgeService
from services.llm_service import LLMConfigService
from services.risk_service import ModelRegistry, RiskService
from services.user_service import UserService

logger = get_logger(__name__)

SessionDep = Annotated[Session, Depends(get_db)]


def get_app_settings(request: Request) -> Settings:
    """The settings this app instance was created with (falls back to global settings)."""
    return getattr(request.app.state, "settings", None) or get_settings()


SettingsDep = Annotated[Settings, Depends(get_app_settings)]

oauth2_scheme = OAuth2PasswordBearer(tokenUrl=f"{get_settings().api_prefix}/auth/token", auto_error=False)
TokenDep = Annotated[str | None, Depends(oauth2_scheme)]


@dataclass
class SecurityComponents:
    """Process-wide security singletons, created once in ``create_app`` and stored on app.state."""

    tokens: TokenService
    passwords: PasswordService
    login_limiter: SlidingWindowRateLimiter
    api_limiter: SlidingWindowRateLimiter
    policy_engine: PolicyEnforcementEngine


def get_security(request: Request) -> SecurityComponents:
    return request.app.state.security  # type: ignore[no-any-return]


SecurityDep = Annotated[SecurityComponents, Depends(get_security)]


def client_ip(request: Request) -> str | None:
    # X-Forwarded-For only counts when the direct peer is one of TRUSTED_PROXIES.
    peer = request.client.host if request.client else None
    trusted = get_app_settings(request).trusted_proxies  # this app's settings, not the global ones
    return resolve_client_ip(peer, request.headers.get("x-forwarded-for"), trusted)


def request_meta(request: Request) -> RequestMeta:
    return RequestMeta(ip_address=client_ip(request), user_agent=request.headers.get("user-agent", "")[:255])


MetaDep = Annotated[RequestMeta, Depends(request_meta)]


def get_auth_service(session: SessionDep, settings: SettingsDep, security: SecurityDep) -> AuthService:
    return AuthService(session, settings, security.tokens, security.passwords, security.login_limiter)


AuthServiceDep = Annotated[AuthService, Depends(get_auth_service)]

_UNAUTHORIZED_HEADERS = {"WWW-Authenticate": "Bearer"}


def get_principal(request: Request, token: TokenDep, auth: AuthServiceDep) -> Principal:
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated", headers=_UNAUTHORIZED_HEADERS)
    try:
        principal = auth.authenticate(token)
    except TokenError as exc:
        record_independent(AuditAction.TOKEN_REJECTED, outcome="DENIED", ip_address=client_ip(request),
                           details={"reason": str(exc), "path": request.url.path})
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "Invalid or expired token", headers=_UNAUTHORIZED_HEADERS
        ) from exc
    request.state.principal = principal
    return principal


PrincipalDep = Annotated[Principal, Depends(get_principal)]


def require(*permissions: str) -> Callable[..., Principal]:
    """Dependency factory: authenticated principal holding *all* the given permissions."""

    def checker(request: Request, principal: PrincipalDep) -> Principal:
        missing = [p for p in permissions if p not in principal.permissions]
        if missing:
            record_independent(
                AuditAction.ACCESS_DENIED, actor_id=principal.user_id, outcome="DENIED",
                ip_address=client_ip(request),
                details={"path": request.url.path, "method": request.method, "missing": missing},
            )
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient permissions")
        return principal

    checker.__name__ = f"require_{'_'.join(p.replace(':', '_') for p in permissions)}"
    return checker


def require_any(*permissions: str) -> Callable[..., Principal]:
    """Authenticated principal holding *at least one* of the given permissions."""

    def checker(request: Request, principal: PrincipalDep) -> Principal:
        if not set(permissions) & principal.permissions:
            record_independent(
                AuditAction.ACCESS_DENIED, actor_id=principal.user_id, outcome="DENIED",
                ip_address=client_ip(request),
                details={"path": request.url.path, "method": request.method, "missing_any_of": list(permissions)},
            )
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient permissions")
        return principal

    checker.__name__ = f"require_any_{'_'.join(p.replace(':', '_') for p in permissions)}"
    return checker


def get_banking_service(session: SessionDep) -> BankingService:
    return BankingService(session)


BankingServiceDep = Annotated[BankingService, Depends(get_banking_service)]


def get_model_registry(request: Request) -> ModelRegistry:
    return request.app.state.model_registry  # type: ignore[no-any-return]


def get_risk_service(session: SessionDep, settings: SettingsDep,
                     registry: Annotated[ModelRegistry, Depends(get_model_registry)]) -> RiskService:
    return RiskService(session, settings, registry)


RiskServiceDep = Annotated[RiskService, Depends(get_risk_service)]


def get_confirmation_service(session: SessionDep, settings: SettingsDep,
                             security: SecurityDep) -> ConfirmationService:
    return ConfirmationService(session, settings, security.policy_engine)


ConfirmationServiceDep = Annotated[ConfirmationService, Depends(get_confirmation_service)]


def get_ingestion_service(session: SessionDep, risk: RiskServiceDep,
                          confirmations: ConfirmationServiceDep) -> IngestionService:
    return IngestionService(session, risk, confirmations=confirmations)


IngestionServiceDep = Annotated[IngestionService, Depends(get_ingestion_service)]


def get_alert_service(session: SessionDep) -> AlertService:
    return AlertService(session)


AlertServiceDep = Annotated[AlertService, Depends(get_alert_service)]


def get_behaviour_service(session: SessionDep) -> BehaviourService:
    return BehaviourService(session)


BehaviourServiceDep = Annotated[BehaviourService, Depends(get_behaviour_service)]


def get_llm_manager(request: Request) -> LLMManager:
    return request.app.state.llm_manager  # type: ignore[no-any-return]


LLMManagerDep = Annotated[LLMManager, Depends(get_llm_manager)]


def get_llm_config_service(request: Request, session: SessionDep, settings: SettingsDep,
                           manager: LLMManagerDep) -> LLMConfigService:
    return LLMConfigService(session, settings, request.app.state.secret_resolver, manager)


LLMConfigServiceDep = Annotated[LLMConfigService, Depends(get_llm_config_service)]


def get_knowledge_service(request: Request, session: SessionDep, settings: SettingsDep,
                          manager: LLMManagerDep) -> KnowledgeService:
    return KnowledgeService(session, settings, request.app.state.knowledge_index, manager)


KnowledgeServiceDep = Annotated[KnowledgeService, Depends(get_knowledge_service)]


def get_investigation_runner(request: Request) -> InvestigationRunner:
    return request.app.state.investigation_runner  # type: ignore[no-any-return]


InvestigationRunnerDep = Annotated[InvestigationRunner, Depends(get_investigation_runner)]


def get_investigation_service(session: SessionDep, settings: SettingsDep,
                              runner: InvestigationRunnerDep) -> InvestigationService:
    return InvestigationService(session, settings, runner)


InvestigationServiceDep = Annotated[InvestigationService, Depends(get_investigation_service)]


def get_approval_service(session: SessionDep, settings: SettingsDep, security: SecurityDep) -> ApprovalService:
    return ApprovalService(session, settings, security.policy_engine)


ApprovalServiceDep = Annotated[ApprovalService, Depends(get_approval_service)]


def get_user_service(session: SessionDep, settings: SettingsDep, security: SecurityDep) -> UserService:
    return UserService(session, settings, security.passwords)


UserServiceDep = Annotated[UserService, Depends(get_user_service)]
