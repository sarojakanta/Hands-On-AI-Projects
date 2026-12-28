"""FastAPI application entry point."""
import asyncio
import contextlib
import os
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.api.router import api_router
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.logging import configure_logging, get_logger
from app.database.init import init_database

log = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configure_logging(settings.log_level)
    generated = init_database()
    if generated:
        # Printed once to the operator console; never logged to files.
        print(f"[demo] Generated staff password: {generated}")
    app.state.orchestrator = None
    mcp = None
    if os.getenv("HDF_DISABLE_MCP") != "1":
        from app.integrations.llm.manager import LLMManager
        from app.mcp.client import MCPClient
        from app.orchestrator.engine import Orchestrator
        from app.security.masking import mask_for_llm

        mcp = MCPClient()
        await mcp.start()  # spawns the six MCP servers as stdio subprocesses
        llm = LLMManager.from_settings(masker=mask_for_llm)
        log.info("LLM providers: %s", [f"{p.name}:{p.model}" for p in llm.providers])
        app.state.orchestrator = Orchestrator(mcp, llm)
        app.state.llm = llm
    # Messaging: invalid templates or a half-configured provider stop startup with a clear error.
    from app.integrations.messaging import get_gateway
    from app.services.notification_templates import load_templates

    load_templates()
    get_gateway()
    notifier_task = None
    if settings.notification_worker_enabled:
        from app.services.notification_worker import run_forever

        notifier_task = asyncio.create_task(run_forever(settings.notification_worker_interval_seconds))
    warmup_task = None
    if mcp is not None and settings.rag_warmup_on_startup:
        from app.rag.warmup import warm_up

        warmup_task = asyncio.create_task(warm_up(mcp, app.state.llm,
                                                  keep_warm_seconds=settings.ollama_keep_warm_interval_seconds))
    try:
        yield
    finally:
        for task in (warmup_task, notifier_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        if mcp is not None:
            await mcp.aclose()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title=settings.app_name,
        version="1.0.0",
        description=(f"{settings.hospital_name} · Multi-agent hospital digital front door "
                     f"(synthetic data, mock integrations).\n\n"
                     f"© {datetime.now().year} {settings.copyright_holder}. All rights reserved."),
        lifespan=lifespan,
    )
    app.include_router(api_router)

    @app.exception_handler(AppError)
    async def app_error_handler(_: Request, exc: AppError):
        return JSONResponse(status_code=exc.status_code,
                            content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}})

    @app.exception_handler(RequestValidationError)
    async def validation_handler(_: Request, exc: RequestValidationError):
        fields = [{"field": ".".join(str(p) for p in e["loc"][1:]), "message": e["msg"]} for e in exc.errors()]
        return JSONResponse(status_code=422, content={"error": {"code": "VALIDATION_FAILED",
                                                                "message": "Invalid request", "details": {"fields": fields}}})

    @app.exception_handler(Exception)
    async def unhandled(_: Request, exc: Exception):
        log.exception("Unhandled error: %s", type(exc).__name__)  # no request data in logs
        return JSONResponse(status_code=500, content={"error": {"code": "INTERNAL_ERROR",
                                                                "message": "Something went wrong. Please try again.",
                                                                "details": {}}})

    return app


app = create_app()
