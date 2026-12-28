"""Create tables via Alembic and seed synthetic data.

Usage: python scripts/seed.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402

from app.database.seed import seed_all  # noqa: E402
from app.database.session import session_scope  # noqa: E402


def main() -> None:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    command.upgrade(cfg, "head")
    with session_scope() as db:
        generated = seed_all(db)
    print("Database migrated and seeded with synthetic data.")
    if generated:
        print(f"Generated staff password (shown once, demo only): {generated}")
    else:
        print("Staff password: value of DEMO_STAFF_PASSWORD")


if __name__ == "__main__":
    main()
