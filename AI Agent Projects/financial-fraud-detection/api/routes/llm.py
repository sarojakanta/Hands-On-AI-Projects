"""LLM administration (``llm:configure``, ADMIN). Changes apply on the next LLM call; no restart.

API keys are never accepted or returned here. Providers reference an environment variable by
name; responses only say whether that variable is configured.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query, Response, status

from api.deps import LLMConfigServiceDep, LLMManagerDep, require
from llm.scopes import ALL_SCOPES
from llm.types import ChatMessage, LLMError, LLMRequest
from schemas.llm import (
    ConnectionTest,
    ConnectionTestResult,
    PlaygroundRequest,
    PlaygroundResponse,
    ProviderCreate,
    ProviderRead,
    ProviderUpdate,
    ScopeRead,
    ScopeUpdate,
)
from security.audit import AuditAction, AuditService
from security.permissions import P
from security.principal import Principal
from services.errors import BusinessRuleError

router = APIRouter(prefix="/llm", tags=["llm"])
Admin = Annotated[Principal, Depends(require(P.LLM_CONFIGURE))]
ProviderName = Annotated[str, Path(pattern=r"^[a-z][a-z0-9_\-]{1,31}$")]
ScopeName = Annotated[str, Path(pattern=r"^[a-z_]{3,64}$")]


@router.get("/providers", response_model=list[ProviderRead])
def list_providers(admin: Admin, service: LLMConfigServiceDep) -> list[ProviderRead]:
    return service.list_providers()


@router.post("/providers", response_model=ProviderRead, status_code=status.HTTP_201_CREATED)
def create_provider(body: ProviderCreate, admin: Admin, service: LLMConfigServiceDep) -> ProviderRead:
    return service.create_provider(admin, body)


@router.get("/providers/{name}", response_model=ProviderRead)
def get_provider(name: ProviderName, admin: Admin, service: LLMConfigServiceDep) -> ProviderRead:
    return service.get_provider(name)


@router.patch("/providers/{name}", response_model=ProviderRead)
def update_provider(name: ProviderName, body: ProviderUpdate, admin: Admin,
                    service: LLMConfigServiceDep) -> ProviderRead:
    return service.update_provider(admin, name, body)


@router.delete("/providers/{name}", status_code=status.HTTP_204_NO_CONTENT)
def delete_provider(name: ProviderName, admin: Admin, service: LLMConfigServiceDep) -> Response:
    service.delete_provider(admin, name)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/providers/{name}/models", response_model=list[str])
def provider_models(name: ProviderName, admin: Admin, service: LLMConfigServiceDep) -> list[str]:
    return service.list_models(name)


@router.post("/providers/{name}/test", response_model=ConnectionTestResult)
def test_provider(name: ProviderName, body: ConnectionTest, admin: Admin,
                  service: LLMConfigServiceDep) -> ConnectionTestResult:
    return ConnectionTestResult(**service.test_connection(name, body.model))


@router.get("/scopes", response_model=list[ScopeRead])
def list_scopes(admin: Admin, service: LLMConfigServiceDep) -> list[ScopeRead]:
    return service.list_scopes()


@router.get("/scopes/available", response_model=list[str])
def available_scopes(admin: Admin) -> list[str]:
    return list(ALL_SCOPES)


@router.put("/scopes/{scope}", response_model=ScopeRead)
def upsert_scope(scope: ScopeName, body: ScopeUpdate, admin: Admin, service: LLMConfigServiceDep) -> ScopeRead:
    return service.upsert_scope(admin, scope, body)


@router.delete("/scopes/{scope}", status_code=status.HTTP_204_NO_CONTENT)
def delete_scope(scope: ScopeName, admin: Admin, service: LLMConfigServiceDep) -> Response:
    service.delete_scope(admin, scope)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/status")
def llm_status(admin: Admin, service: LLMConfigServiceDep) -> list[dict[str, Any]]:
    """Effective fallback chain per scope with the reason any target would be skipped."""
    return service.status()


@router.get("/usage")
def llm_usage(admin: Admin, service: LLMConfigServiceDep,
              hours: Annotated[int, Query(ge=1, le=24 * 30)] = 24) -> dict[str, Any]:
    return service.usage(hours)


@router.post("/playground", response_model=PlaygroundResponse)
def playground(body: PlaygroundRequest, admin: Admin, manager: LLMManagerDep,
               service: LLMConfigServiceDep) -> PlaygroundResponse:
    """Send a prompt through the full manager pipeline (routing, masking, fallbacks, logging)."""
    if body.scope not in ALL_SCOPES:
        raise BusinessRuleError(f"Unknown scope; use one of: {', '.join(ALL_SCOPES)}")
    request = LLMRequest(messages=(ChatMessage("user", body.prompt),), system=body.system, max_tokens=body.max_tokens)
    AuditService(service.session).record(AuditAction.LLM_PLAYGROUND_USED, actor_id=admin.user_id,
                                         entity_type="LLM_SCOPE", entity_id=body.scope,
                                         details={"prompt_chars": len(body.prompt)})
    try:
        result = manager.complete(request, scope=body.scope, user_id=admin.user_id)
    except LLMError as exc:
        raise BusinessRuleError(str(exc)) from exc
    r = result.response
    return PlaygroundResponse(
        text=r.text, provider=r.provider, model=r.model, is_mock=r.is_mock, input_tokens=r.input_tokens,
        output_tokens=r.output_tokens, used_fallback=result.used_fallback, pii_masked=result.pii_masked,
        injection_flags=result.injection_flags,
        attempts=[{"provider": a.provider, "model": a.model, "attempt": a.attempt, "status": a.status,
                   "error_type": a.error_type, "latency_ms": a.latency_ms, "is_fallback": a.is_fallback}
                  for a in result.attempts])
