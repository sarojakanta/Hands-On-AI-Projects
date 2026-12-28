"""Database bootstrap: run Alembic migrations, then seed when empty."""
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import select

from app.core.config import BASE_DIR
from app.core.logging import get_logger
from app.database.seed import ensure_slots, seed_all
from app.database.session import session_scope
from app.models import Doctor

log = get_logger(__name__)


def run_migrations() -> None:
    """Apply all Alembic migrations to the configured database."""
    cfg = Config(str(Path(BASE_DIR) / "alembic.ini"))
    cfg.set_main_option("script_location", str(Path(BASE_DIR) / "migrations"))
    cfg.attributes["skip_logging"] = True
    command.upgrade(cfg, "head")


def init_database(seed: bool = True) -> str | None:
    """Migrate and seed. Returns a generated staff password if one was created."""
    run_migrations()
    if not seed:
        return None
    with session_scope() as db:
        if db.scalar(select(Doctor.id).limit(1)) is None:
            password = seed_all(db)
            log.info("Seeded synthetic data")
            return password
        created = ensure_slots(db)  # keep the booking horizon topped up
        if created:
            log.info("Created %d new appointment slots", created)
    return None
