"""Health endpoints."""
from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.database.session import get_db

router = APIRouter(prefix="/health", tags=["health"])


@router.get("")
def health() -> dict:
    """Liveness probe."""
    return {"status": "ok", "service": get_settings().app_name}


@router.get("/ready")
def ready(db: Session = Depends(get_db)) -> dict:
    """Readiness probe: verifies the database is reachable."""
    db.execute(text("SELECT 1"))
    from app.rag.warmup import warmup_status

    return {"status": "ready", "database": "ok", "answer_warmup": warmup_status()}
