from __future__ import annotations

import httpx
from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError

from api.deps import SessionDep, SettingsDep
from app import __version__
from app.logging_config import get_logger
from schemas.common import HealthResponse

router = APIRouter(tags=["health"])
logger = get_logger(__name__)


@router.get("/health", response_model=HealthResponse)
def health(session: SessionDep, settings: SettingsDep) -> HealthResponse | JSONResponse:
    db_status = "ok"
    try:
        session.execute(text("SELECT 1"))
    except SQLAlchemyError:
        logger.exception("Database health check failed")
        db_status = "unavailable"

    body = HealthResponse(
        status="ok" if db_status == "ok" else "degraded",
        app=settings.app_name,
        version=__version__,
        environment=settings.environment.value,
        database=db_status,
    )
    if db_status != "ok":
        return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content=body.model_dump())
    return body


_HEAD: str | None = None


def _schema_head() -> str:
    global _HEAD
    if _HEAD is None:
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        from app.config import PROJECT_ROOT

        cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))
        _HEAD = ScriptDirectory.from_config(cfg).get_current_head() or ""
    return _HEAD


@router.get("/health/ready")
def ready(request: Request, session: SessionDep, settings: SettingsDep) -> JSONResponse:
    """Readiness for probes and operators. 503 only when the database or schema is not usable;
    a missing model, empty knowledge base or unreachable LLM are warnings (the platform degrades)."""
    from models.banking import Transaction
    from models.enums import DocumentApprovalStatus
    from models.knowledge import DocumentVersion
    from models.system import LLMProviderConfig, ModelConfiguration
    from services.risk_service import RiskService

    checks: dict[str, str] = {}
    try:
        session.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except SQLAlchemyError:
        logger.exception("Readiness: database check failed")
        return JSONResponse(status_code=503, content={"status": "not_ready", "checks": {"database": "fail"}})
    try:
        current = session.execute(text("SELECT version_num FROM alembic_version")).scalar()
        checks["schema"] = "ok" if current == _schema_head() else "fail: migrations pending (run init-db)"
        checks["data"] = "ok" if session.scalar(select(func.count()).select_from(Transaction)) else \
            "warn: no transactions loaded"
        try:
            model = RiskService(session, settings, request.app.state.model_registry).active_model()
            checks["fraud_model"] = "ok" if model is not None else "warn: no active model (rules only)"
        except Exception:  # noqa: BLE001 - reported, not raised
            checks["fraud_model"] = "warn: active model failed to load (rules only)"
        approved = session.scalar(select(func.count()).select_from(DocumentVersion).where(
            DocumentVersion.approval_status == DocumentApprovalStatus.APPROVED))
        checks["knowledge"] = "ok" if approved else "warn: no approved documents"
        default = session.scalar(select(ModelConfiguration).where(ModelConfiguration.scope == "default"))
        provider = session.scalar(select(LLMProviderConfig).where(LLMProviderConfig.name == default.provider)) \
            if default else None
        if provider is None:
            checks["llm"] = "warn: no default provider"
        elif provider.kind == "ollama":
            try:
                httpx.get(provider.base_url.rstrip("/") + "/api/tags", timeout=2.0).raise_for_status()
                checks["llm"] = "ok"
            except httpx.HTTPError:
                checks["llm"] = "warn: Ollama not reachable (agents fall back to mock)"
        else:
            checks["llm"] = "ok" if provider.enabled else "warn: default provider disabled"
    except SQLAlchemyError:
        logger.exception("Readiness check failed")
        checks["schema"] = "fail: schema not initialised (run init-db)"
    ok = checks["database"] == "ok" and checks.get("schema") == "ok"
    return JSONResponse(status_code=200 if ok else 503,
                        content={"status": "ready" if ok else "not_ready", "version": __version__, "checks": checks})
