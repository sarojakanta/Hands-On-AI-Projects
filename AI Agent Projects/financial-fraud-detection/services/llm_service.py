"""LLM configuration (database-backed, applied without restart), seeding, call logging and
admin operations (connection test, model listing, playground, usage)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import case, func, insert, select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.logging_config import get_logger
from database.session import get_session_factory
from llm.manager import LLMManager, ProviderRuntime, RuntimeConfig, ScopeConfig, Target
from llm.registry import EndpointError, builtin_providers, validate_base_url
from llm.scopes import ALL_SCOPES
from llm.secrets import SecretNameError, SecretResolver, validate_env_name
from llm.types import ChatMessage, LLMError, LLMRequest
from models.system import LLMCallLog, LLMProviderConfig, ModelConfiguration
from schemas.llm import ProviderCreate, ProviderRead, ProviderUpdate, ScopeRead, ScopeUpdate
from security.audit import AuditAction, AuditService
from security.principal import Principal
from services.errors import BusinessRuleError, ConflictError, NotFoundError

logger = get_logger(__name__)
KEYLESS_KINDS = {"ollama", "mock"}
LEGACY_DEFAULT_NOTE = "Mock provider until Phase 4 LLM integration"


def _utcnow() -> datetime:
    return datetime.now(UTC)


# --------------------------------------------------------------- seeding
def cloud_models(settings: Settings) -> dict[str, str]:
    """Configured default model per built-in cloud provider (*_DEFAULT_MODEL settings)."""
    return {"openai": settings.openai_default_model, "anthropic": settings.anthropic_default_model,
            "groq": settings.groq_default_model, "openrouter": settings.openrouter_default_model}


def seed_llm_defaults(session: Session, settings: Settings) -> dict[str, int]:
    """Idempotent. Creates built-in providers and the default scope; never overwrites admin edits."""
    existing = {p.name for p in session.scalars(select(LLMProviderConfig))}
    created = 0
    for b in builtin_providers(settings.ollama_base_url, settings.llm_default_model, cloud_models(settings)):
        if b.name in existing:
            continue
        session.add(LLMProviderConfig(
            name=b.name, kind=b.kind, base_url=b.base_url, api_key_env=b.api_key_env,
            enabled=b.name in ("ollama", "mock"), is_local=b.is_local, mask_pii=not b.is_local,
            default_model=b.default_model, timeout_seconds=b.timeout_seconds, max_retries=2,
            structured_output=b.structured_output, notes=b.notes, context_window=b.context_window))
        created += 1
    session.flush()

    default = session.scalar(select(ModelConfiguration).where(ModelConfiguration.scope == "default"))
    target = {"provider": settings.llm_default_provider, "model": settings.llm_default_model}
    if default is None:
        session.add(ModelConfiguration(scope="default", provider=target["provider"], model_name=target["model"],
                                       temperature=0.0, max_tokens=1024, timeout_seconds=300, max_retries=2,
                                       fallbacks=[{"provider": "mock", "model": "mock-llm"}], is_enabled=True,
                                       notes="Seeded default"))
    elif default.notes == LEGACY_DEFAULT_NOTE:
        # Phase 1 placeholder: switch to the real default once (admin-edited rows are left alone).
        default.provider, default.model_name = target["provider"], target["model"]
        default.timeout_seconds, default.fallbacks = 300, [{"provider": "mock", "model": "mock-llm"}]
        default.notes = "Seeded default"
    session.flush()
    return {"llm_providers_created": created}


# --------------------------------------------------------- runtime config
def load_runtime_config(session: Session, resolver: SecretResolver,
                        settings: Settings | None = None) -> RuntimeConfig:
    """Database configuration. Optional env overrides (LLM_TIMEOUT_OVERRIDE_SECONDS,
    LLM_DEADLINE_OVERRIDE_SECONDS) replace every provider timeout / scope deadline at runtime
    without changing the database; meant for development on slow hardware."""
    settings = settings or get_settings()
    timeout_override = settings.llm_timeout_override_seconds
    deadline_override = settings.llm_deadline_override_seconds
    providers: dict[str, ProviderRuntime] = {}
    for p in session.scalars(select(LLMProviderConfig)):
        try:
            key = resolver.get(p.api_key_env)
        except SecretNameError:
            key = None
        providers[p.name] = ProviderRuntime(
            name=p.name, kind=p.kind, base_url=p.base_url, api_key=key, enabled=p.enabled, is_local=p.is_local,
            mask_pii=p.mask_pii, default_model=p.default_model,
            timeout_seconds=float(timeout_override or p.timeout_seconds),
            max_retries=p.max_retries, structured_output=p.structured_output,
            requires_key=p.kind not in KEYLESS_KINDS and not p.is_local, context_window=p.context_window)
    scopes: dict[str, ScopeConfig] = {}
    stamps: list[str] = []
    for m in session.scalars(select(ModelConfiguration)):
        targets = [Target(m.provider, m.model_name)]
        targets += [Target(f["provider"], f["model"]) for f in (m.fallbacks or [])]
        scopes[m.scope] = ScopeConfig(scope=m.scope, targets=tuple(targets), temperature=m.temperature,
                                      max_tokens=m.max_tokens, deadline_seconds=float(deadline_override or m.timeout_seconds),
                                      max_retries=m.max_retries, enabled=m.is_enabled)
        stamps.append(m.updated_at.isoformat())
    return RuntimeConfig(providers=providers, scopes=scopes, version=max(stamps, default=""))


def write_call_logs(rows: list[dict[str, Any]]) -> None:
    """Own transaction: usage is recorded even if the caller's request later fails."""
    if not rows:
        return
    session = get_session_factory()()
    try:
        session.execute(insert(LLMCallLog), rows)
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def build_manager(settings: Settings, resolver: SecretResolver, **overrides: Any) -> LLMManager:
    def loader() -> RuntimeConfig:
        session = get_session_factory()()
        try:
            return load_runtime_config(session, resolver)
        finally:
            session.close()

    return LLMManager(loader, max_input_chars=settings.llm_max_input_chars,
                      max_output_tokens=settings.llm_max_output_tokens, allow_mock=not settings.is_production,
                      call_logger=write_call_logs, **overrides)


# ------------------------------------------------------------- admin ops
class LLMConfigService:
    def __init__(self, session: Session, settings: Settings, resolver: SecretResolver, manager: LLMManager,
                 clock: Callable[[], datetime] = _utcnow) -> None:
        self.session = session
        self.settings = settings
        self.resolver = resolver
        self.manager = manager
        self.clock = clock
        self.audit = AuditService(session)

    # -------------------------------------------------------- providers
    def _provider(self, name: str) -> LLMProviderConfig:
        p = self.session.scalar(select(LLMProviderConfig).where(LLMProviderConfig.name == name))
        if p is None:
            raise NotFoundError("LLM provider", name)
        return p

    def _read(self, p: LLMProviderConfig) -> ProviderRead:
        open_models = [s for k, s in self.manager.breaker.snapshot().items() if k.split("/", 1)[0] == p.name]
        circuit = max(open_models) if open_models else None
        return ProviderRead(name=p.name, kind=p.kind, base_url=p.base_url, api_key_env=p.api_key_env,
                            credential_status=("not_required" if p.kind in KEYLESS_KINDS and not p.api_key_env
                                               else self.resolver.status(p.api_key_env)),
                            enabled=p.enabled, is_local=p.is_local, mask_pii=p.mask_pii,
                            default_model=p.default_model, timeout_seconds=p.timeout_seconds,
                            max_retries=p.max_retries, structured_output=p.structured_output, notes=p.notes,
                            context_window=p.context_window,
                            circuit_open_seconds=circuit, updated_at=p.updated_at)

    def list_providers(self) -> list[ProviderRead]:
        return [self._read(p) for p in self.session.scalars(select(LLMProviderConfig).order_by(LLMProviderConfig.name))]

    def get_provider(self, name: str) -> ProviderRead:
        return self._read(self._provider(name))

    def _validate_provider(self, kind: str, base_url: str, api_key_env: str | None, is_local: bool,
                           mask_pii: bool) -> str:
        try:
            url = validate_base_url(base_url, kind=kind, is_local=is_local, local_hosts=self.settings.llm_local_hosts)
            if api_key_env:
                validate_env_name(api_key_env)
        except (EndpointError, SecretNameError) as exc:
            raise BusinessRuleError(str(exc)) from exc
        if not is_local and not mask_pii and kind != "mock":
            raise BusinessRuleError("PII masking cannot be disabled for a non-local provider")
        if kind not in KEYLESS_KINDS and not is_local and not api_key_env:
            raise BusinessRuleError("Remote providers need api_key_env (the name of the env var holding the key)")
        return url

    def create_provider(self, actor: Principal, data: ProviderCreate) -> ProviderRead:
        if self.session.scalar(select(LLMProviderConfig).where(LLMProviderConfig.name == data.name)):
            raise ConflictError("Provider name already exists")
        url = self._validate_provider(data.kind, data.base_url, data.api_key_env, data.is_local, data.mask_pii)
        p = LLMProviderConfig(**{**data.model_dump(), "base_url": url}, updated_by_id=actor.user_id)
        self.session.add(p)
        self.session.flush()
        self.audit.record(AuditAction.LLM_CONFIG_UPDATED, actor_id=actor.user_id, entity_type="LLM_PROVIDER",
                          entity_id=p.name, details={"change": "created", **data.model_dump()})
        return self._read(p)

    def update_provider(self, actor: Principal, name: str, data: ProviderUpdate) -> ProviderRead:
        p = self._provider(name)
        changes = data.model_dump(exclude_unset=True)
        merged = {k: changes.get(k, getattr(p, k)) for k in ("base_url", "api_key_env", "is_local", "mask_pii")}
        url = self._validate_provider(p.kind, merged["base_url"], merged["api_key_env"], merged["is_local"],
                                      merged["mask_pii"])
        before = {k: getattr(p, k) for k in changes}
        for key, value in changes.items():
            setattr(p, key, value)
        p.base_url = url
        p.updated_by_id = actor.user_id
        p.updated_at = self.clock()
        self.session.flush()
        self.manager.breaker.reset_provider(p.name)  # config changed: give it a fresh chance
        self.audit.record(AuditAction.LLM_CONFIG_UPDATED, actor_id=actor.user_id, entity_type="LLM_PROVIDER",
                          entity_id=p.name, details={"change": "updated", "before": before, "after": changes})
        return self._read(p)

    def delete_provider(self, actor: Principal, name: str) -> None:
        p = self._provider(name)
        if name in {b.name for b in builtin_providers("", "")}:
            raise BusinessRuleError("Built-in providers cannot be deleted; disable them instead")
        used = [m.scope for m in self.session.scalars(select(ModelConfiguration))
                if m.provider == name or any(f["provider"] == name for f in (m.fallbacks or []))]
        if used:
            raise BusinessRuleError(f"Provider is used by scopes: {', '.join(sorted(used))}")
        self.session.delete(p)
        self.audit.record(AuditAction.LLM_CONFIG_UPDATED, actor_id=actor.user_id, entity_type="LLM_PROVIDER",
                          entity_id=name, details={"change": "deleted"})

    # ------------------------------------------------------------ scopes
    @staticmethod
    def _scope_read(m: ModelConfiguration) -> ScopeRead:
        return ScopeRead(scope=m.scope, provider=m.provider, model=m.model_name, temperature=m.temperature,
                         max_tokens=m.max_tokens, timeout_seconds=m.timeout_seconds, max_retries=m.max_retries,
                         fallbacks=m.fallbacks or [], is_enabled=m.is_enabled, notes=m.notes, updated_at=m.updated_at)

    def list_scopes(self) -> list[ScopeRead]:
        return [self._scope_read(m) for m in
                self.session.scalars(select(ModelConfiguration).order_by(ModelConfiguration.scope))]

    def upsert_scope(self, actor: Principal, scope: str, data: ScopeUpdate) -> ScopeRead:
        if scope not in ALL_SCOPES:
            raise BusinessRuleError(f"Unknown scope; use one of: {', '.join(ALL_SCOPES)}")
        names = {p.name for p in self.session.scalars(select(LLMProviderConfig))}
        for t in [data, *data.fallbacks]:
            if t.provider not in names:
                raise BusinessRuleError(f"Unknown provider: {t.provider}")
        if scope == "default" and not data.is_enabled:
            raise BusinessRuleError("The default scope cannot be disabled")
        m = self.session.scalar(select(ModelConfiguration).where(ModelConfiguration.scope == scope))
        before = self._scope_read(m).model_dump(mode="json") if m else None
        if m is None:
            m = ModelConfiguration(scope=scope)
            self.session.add(m)
        m.provider, m.model_name = data.provider, data.model
        m.temperature, m.max_tokens = data.temperature, data.max_tokens
        m.timeout_seconds, m.max_retries = data.timeout_seconds, data.max_retries
        m.fallbacks = [f.model_dump() for f in data.fallbacks]
        m.is_enabled, m.notes = data.is_enabled, data.notes
        m.updated_by_id = actor.user_id
        m.updated_at = self.clock()
        self.session.flush()
        self.audit.record(AuditAction.LLM_CONFIG_UPDATED, actor_id=actor.user_id, entity_type="LLM_SCOPE",
                          entity_id=scope, details={"before": before, "after": data.model_dump(mode="json")})
        return self._scope_read(m)

    def delete_scope(self, actor: Principal, scope: str) -> None:
        if scope == "default":
            raise BusinessRuleError("The default scope cannot be deleted")
        m = self.session.scalar(select(ModelConfiguration).where(ModelConfiguration.scope == scope))
        if m is None:
            raise NotFoundError("LLM scope", scope)
        self.session.delete(m)
        self.audit.record(AuditAction.LLM_CONFIG_UPDATED, actor_id=actor.user_id, entity_type="LLM_SCOPE",
                          entity_id=scope, details={"change": "deleted (falls back to default)"})

    # ------------------------------------------------------- operations
    def status(self) -> list[dict[str, Any]]:
        config = load_runtime_config(self.session, self.resolver)
        out = []
        for scope in ALL_SCOPES:
            effective = config.scopes.get(scope)
            inherited = effective is None or not effective.enabled
            cfg = config.scope(scope)
            chain = []
            for t in cfg.targets:
                reason = self.manager._skip_reason(t, config.providers.get(t.provider))  # noqa: SLF001
                chain.append({"provider": t.provider, "model": t.model, "status": reason or "ready"})
            out.append({"scope": scope, "inherits_default": inherited and scope != "default", "chain": chain})
        return out

    def test_connection(self, name: str, model: str | None) -> dict[str, Any]:
        config = load_runtime_config(self.session, self.resolver)
        runtime = config.providers.get(name)
        if runtime is None:
            raise NotFoundError("LLM provider", name)
        model = model or runtime.default_model
        if not runtime.credential_ok:
            env_name = self._provider(name).api_key_env
            return {"provider": name, "model": model, "ok": False, "error_type": "auth",
                    "message": f"Environment variable {env_name} is not set (add it to .env; no restart needed)"}
        provider = self.manager.provider(name, config=config, timeout=min(runtime.timeout_seconds, 240))
        request = LLMRequest(messages=(ChatMessage("user", "Reply with the single word: OK"),), max_tokens=8)
        try:
            response = provider.chat(request, model)
        except LLMError as exc:
            return {"provider": name, "model": model, "ok": False, "error_type": exc.error_type, "message": str(exc)}
        return {"provider": name, "model": response.model, "ok": True, "latency_ms": response.latency_ms,
                "sample": response.text.strip()[:40], "message": "Connection OK"}

    def list_models(self, name: str) -> list[str]:
        config = load_runtime_config(self.session, self.resolver)
        runtime = config.providers.get(name)
        if runtime is None:
            raise NotFoundError("LLM provider", name)
        if not runtime.credential_ok:
            raise BusinessRuleError("API key not configured for this provider")
        try:
            return self.manager.provider(name, config=config, timeout=20).list_models()
        except LLMError as exc:
            raise BusinessRuleError(f"Could not list models: {exc}") from exc

    def usage(self, hours: int = 24) -> dict[str, Any]:
        since = self.clock() - timedelta(hours=hours)
        rows = self.session.execute(
            select(LLMCallLog.provider, LLMCallLog.model, func.count(),
                   func.sum(case((LLMCallLog.status == "SUCCESS", 1), else_=0)),
                   func.avg(LLMCallLog.latency_ms), func.coalesce(func.sum(LLMCallLog.input_tokens), 0),
                   func.coalesce(func.sum(LLMCallLog.output_tokens), 0))
            .where(LLMCallLog.occurred_at >= since, LLMCallLog.status != "SKIPPED")
            .group_by(LLMCallLog.provider, LLMCallLog.model)).all()
        summary = [{"provider": p, "model": m, "calls": int(n), "successes": int(s or 0), "failures": int(n) - int(s or 0),
                    "avg_latency_ms": round(float(lat), 1) if lat is not None else None,
                    "input_tokens": int(i), "output_tokens": int(o)} for p, m, n, s, lat, i, o in rows]
        recent = self.session.scalars(select(LLMCallLog).order_by(LLMCallLog.occurred_at.desc()).limit(50)).all()
        return {"hours": hours, "summary": summary, "recent": [
            {"at": r.occurred_at.isoformat(), "scope": r.scope, "provider": r.provider, "model": r.model,
             "attempt": r.attempt, "status": r.status, "error_type": r.error_type, "latency_ms": r.latency_ms,
             "input_tokens": r.input_tokens, "output_tokens": r.output_tokens, "is_fallback": r.is_fallback,
             "pii_masked": r.pii_masked, "injection_flags": r.injection_flags} for r in recent]}
