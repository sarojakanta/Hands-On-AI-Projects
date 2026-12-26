"""FastAPI application factory. Wiring only; no business logic here."""

from __future__ import annotations

import secrets
import time
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta

from fastapi import FastAPI, Request, status
from sqlalchemy.exc import SQLAlchemyError
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from api.deps import SecurityComponents
from api.routes import (
    approvals,
    auth,
    banking,
    confirmations,
    graph,
    health,
    investigations,
    knowledge,
    llm,
    risk,
    users,
)
from app import __version__
from app.config import PROJECT_ROOT, Environment, Settings, get_settings
from app.logging_config import configure_logging, get_logger
from auth.passwords import PasswordPolicyError, PasswordService
from auth.tokens import TokenService
from security.http import BodySizeLimitMiddleware, resolve_client_ip, security_headers
from security.policy_engine import PolicyViolation, build_default_engine
from security.rate_limit import SlidingWindowRateLimiter, build_login_limiter
from llm.secrets import SecretResolver
from rag.index import KnowledgeIndex
from database.session import get_session_factory
from services.investigation_service import InvestigationRunner
from services.llm_service import build_manager
from services.maintenance import startup_maintenance
from services.risk_service import ModelRegistry
from services.errors import (
    AuthenticationError,
    BusinessRuleError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    RateLimitedError,
    ServiceUnavailableError,
)

logger = get_logger(__name__)

_RATE_LIMIT_EXEMPT = ("/health",)  # /health and /health/ready (probes)


def _jwt_secret(settings: Settings) -> str:
    secret = settings.jwt_secret_key.get_secret_value()
    if secret:
        return secret
    # Settings validation already refuses an empty secret in production.
    logger.warning(
        "JWT_SECRET_KEY not set: using an ephemeral key. Tokens become invalid when the API restarts. "
        "Set JWT_SECRET_KEY in .env for a stable local setup."
    )
    return secrets.token_urlsafe(64)


def build_security(settings: Settings) -> SecurityComponents:
    return SecurityComponents(
        tokens=TokenService(
            _jwt_secret(settings),
            algorithm=settings.jwt_algorithm,
            issuer=settings.jwt_issuer,
            audience=settings.jwt_audience,
            access_ttl=timedelta(minutes=settings.access_token_expire_minutes),
        ),
        passwords=PasswordService(),
        login_limiter=build_login_limiter(settings.rate_limit_store, settings.login_rate_limit_per_minute, 60),
        api_limiter=SlidingWindowRateLimiter(settings.api_rate_limit_per_minute, 60),
        policy_engine=build_default_engine(),
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_json)
    settings.ensure_directories()

    @asynccontextmanager
    async def lifespan(_: FastAPI):  # type: ignore[no-untyped-def]
        session = get_session_factory()()
        try:
            result = startup_maintenance(session, retention_days=settings.token_retention_days,
                                         recover_runs=settings.recover_runs_on_startup)
            logger.info("Startup maintenance", extra=result)
            if result["interrupted_runs"]:
                logger.warning("Agent runs interrupted by the previous shutdown were marked FAILED",
                               extra={"cases": result["interrupted_runs"]})
        except SQLAlchemyError:
            session.rollback()
            logger.warning("Startup maintenance skipped: database not ready (run `python -m app.cli init-db`)")
        finally:
            session.close()
        yield

    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        debug=settings.debug,
        lifespan=lifespan,
        # Interactive docs are a development aid; not exposed in production.
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None,
        openapi_url=None if settings.is_production else "/openapi.json",
    )
    app.state.settings = settings
    app.state.security = build_security(settings)
    app.state.model_registry = ModelRegistry(settings)
    # Tests never read the developer's real .env keys.
    app.state.secret_resolver = SecretResolver(None if settings.environment == Environment.TEST
                                               else PROJECT_ROOT / ".env")
    app.state.llm_manager = build_manager(settings, app.state.secret_resolver)
    app.state.knowledge_index = KnowledgeIndex(settings)  # embedder and Chroma are created on first use
    app.state.investigation_runner = InvestigationRunner(settings, app.state.llm_manager, app.state.knowledge_index,
                                                         app.state.model_registry, app.state.security.policy_engine)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
    )

    # Outermost (added last): oversized bodies are refused before anything reads them.
    upload_limit = (settings.rag_max_upload_mb + 1) * 1024 * 1024  # file plus multipart overhead
    body_limits = {"default_limit": settings.max_request_body_kb * 1024,
                   "large_paths": {f"{settings.api_prefix}/knowledge/documents": upload_limit}}

    @app.middleware("http")
    async def rate_limit(request: Request, call_next):  # type: ignore[no-untyped-def]
        if not request.url.path.startswith(_RATE_LIMIT_EXEMPT) and request.method != "OPTIONS":
            key = resolve_client_ip(request.client.host if request.client else None,
                                    request.headers.get("x-forwarded-for"), settings.trusted_proxies) or "unknown"
            result = app.state.security.api_limiter.hit(f"api:{key}")
            if not result.allowed:
                return JSONResponse(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    content={"detail": "Too many requests; try again later"},
                    headers={"Retry-After": str(result.retry_after_seconds)},
                )
        return await call_next(request)

    @app.middleware("http")
    async def request_logging_and_headers(request: Request, call_next):  # type: ignore[no-untyped-def]
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        start = time.perf_counter()
        response = await call_next(request)
        duration_ms = round((time.perf_counter() - start) * 1000, 2)
        response.headers["X-Request-ID"] = request_id[:64]
        for name, value in security_headers(request.url.path, production=settings.is_production).items():
            response.headers.setdefault(name, value)
        principal = getattr(request.state, "principal", None)
        # Path only (no query string), so search terms or identifiers in queries are not logged.
        logger.info(
            "request",
            extra={
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
                "status_code": response.status_code,
                "duration_ms": duration_ms,
                "user_id": principal.user_id if principal else None,
            },
        )
        return response

    @app.exception_handler(NotFoundError)
    async def not_found_handler(_: Request, exc: NotFoundError) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_404_NOT_FOUND, content={"detail": str(exc)})

    @app.exception_handler(ConflictError)
    async def conflict_handler(_: Request, exc: ConflictError) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_409_CONFLICT, content={"detail": str(exc)})

    @app.exception_handler(ForbiddenError)
    async def forbidden_handler(_: Request, exc: ForbiddenError) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_403_FORBIDDEN, content={"detail": str(exc)})

    @app.exception_handler(ServiceUnavailableError)
    async def unavailable_handler(_: Request, exc: ServiceUnavailableError) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content={"detail": str(exc)})

    @app.exception_handler(BusinessRuleError)
    async def business_rule_handler(_: Request, exc: BusinessRuleError) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content={"detail": str(exc)})

    @app.exception_handler(PasswordPolicyError)
    async def password_policy_handler(_: Request, exc: PasswordPolicyError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": [{"loc": ["body", "password"], "msg": f"Password {p}"}
                                                                 for p in exc.problems]})

    @app.exception_handler(AuthenticationError)
    async def authentication_handler(_: Request, exc: AuthenticationError) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_401_UNAUTHORIZED, content={"detail": str(exc)},
                            headers={"WWW-Authenticate": "Bearer"})

    @app.exception_handler(RateLimitedError)
    async def rate_limited_handler(_: Request, exc: RateLimitedError) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_429_TOO_MANY_REQUESTS, content={"detail": str(exc)},
                            headers={"Retry-After": str(exc.retry_after_seconds)})

    @app.exception_handler(PolicyViolation)
    async def policy_handler(_: Request, exc: PolicyViolation) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_403_FORBIDDEN, content={"detail": exc.decision.reason})

    @app.exception_handler(RequestValidationError)
    async def validation_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
        # Field locations and messages only; raw input (which may contain passwords) is not echoed.
        errors = [{"loc": list(e.get("loc", [])), "msg": e.get("msg", "")} for e in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": errors})

    @app.exception_handler(Exception)
    async def unhandled_handler(_: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled error", extra={"error_type": type(exc).__name__})
        return JSONResponse(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, content={"detail": "Internal error"})

    app.add_middleware(BodySizeLimitMiddleware, **body_limits)
    app.include_router(health.router)
    app.include_router(auth.router, prefix=settings.api_prefix)
    app.include_router(users.router, prefix=settings.api_prefix)
    app.include_router(banking.router, prefix=settings.api_prefix)
    app.include_router(risk.router, prefix=settings.api_prefix)
    app.include_router(llm.router, prefix=settings.api_prefix)
    app.include_router(knowledge.router, prefix=settings.api_prefix)
    app.include_router(investigations.router, prefix=settings.api_prefix)
    app.include_router(graph.router, prefix=settings.api_prefix)
    app.include_router(approvals.router, prefix=settings.api_prefix)
    app.include_router(confirmations.router, prefix=settings.api_prefix)
    return app


app = create_app()
