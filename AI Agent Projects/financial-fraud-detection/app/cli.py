"""Command-line entry points.

    python -m app.cli init-db                 # alembic upgrade head + reference data
    python -m app.cli generate-data           # write CSVs to data/synthetic
    python -m app.cli seed [--replace]        # generate + load into the database
    python -m app.cli seed-demo-users         # one user per role, random passwords printed once
    python -m app.cli create-user --username u --email e --role ADMIN   # prompts for password
    python -m app.cli train-model             # train + activate model, re-score everything
    python -m app.cli score-all               # re-score with the active model and config
    python -m app.cli seed-knowledge          # load + approve the sample policy documents
    python -m app.cli reindex-knowledge       # re-embed after changing the embedding model
    python -m app.cli investigate --alert <alert-id> --as-user analyst   # run the agents synchronously
    python -m app.cli cleanup-tokens          # delete expired token rows (also done at API startup)
    python -m app.cli backup-db [--keep 7] [--with-files]   # consistent SQLite backup to data/backups
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import secrets
import sys

from alembic import command
from alembic.config import Config
from pydantic import ValidationError

from app.config import PROJECT_ROOT, get_settings
from app.logging_config import configure_logging, get_logger
from auth.passwords import PasswordPolicyError, PasswordService
from database.reference_data import seed_reference_data
from database.session import get_session_factory
from models.enums import RoleName
from schemas.auth import UserCreate
from services.errors import BusinessRuleError, ConflictError
from services.synthetic_data import GeneratorConfig, SyntheticDataGenerator
from services.synthetic_data.loader import DatasetAlreadyLoadedError, load_dataset
from services.user_service import UserService

logger = get_logger(__name__)


def _generator_config(args: argparse.Namespace) -> GeneratorConfig:
    s = get_settings()
    return GeneratorConfig(
        seed=args.seed if args.seed is not None else s.synthetic_seed,
        num_customers=args.customers or s.synthetic_customers,
        days=args.days or s.synthetic_days,
    )


def init_db() -> None:
    settings = get_settings()
    settings.ensure_directories()
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))
    command.upgrade(cfg, "head")
    session = get_session_factory()()
    try:
        result = seed_reference_data(session)
        session.commit()
    finally:
        session.close()
    print(json.dumps({"migrated": True, **result}))


def generate_data(args: argparse.Namespace) -> None:
    dataset = SyntheticDataGenerator(_generator_config(args)).generate()
    out_dir = get_settings().synthetic_dir
    dataset.to_csv(out_dir)
    print(json.dumps({"output_dir": str(out_dir), **dataset.summary()}, indent=2))


def seed(args: argparse.Namespace) -> int:
    dataset = SyntheticDataGenerator(_generator_config(args)).generate()
    session = get_session_factory()()
    try:
        load_dataset(session, dataset, replace=args.replace)
        session.commit()
    except DatasetAlreadyLoadedError as exc:
        session.rollback()
        print(str(exc), file=sys.stderr)
        return 1
    except Exception:
        session.rollback()
        logger.exception("Seeding failed")
        raise
    finally:
        session.close()
    print(json.dumps(dataset.summary(), indent=2))
    return 0


PASSWORD_ENV_VAR = "FRAUD_PLATFORM_NEW_PASSWORD"

DEMO_USERS: list[tuple[str, str, RoleName]] = [
    ("admin", "Platform Administrator", RoleName.ADMIN),
    ("analyst", "Fraud Analyst", RoleName.FRAUD_ANALYST),
    ("investigator", "Case Investigator", RoleName.INVESTIGATOR),
    ("viewer", "Read-only Viewer", RoleName.READ_ONLY),
]


def _read_password() -> str:
    """Password from an env var (automation) or an interactive prompt. Never from argv (shell history)."""
    from_env = os.environ.get(PASSWORD_ENV_VAR)
    if from_env:
        return from_env
    first = getpass.getpass("Password: ")
    if first != getpass.getpass("Repeat password: "):
        raise SystemExit("Passwords do not match")
    return first


def generate_password() -> str:
    """Random password that always satisfies the password policy."""
    return secrets.token_urlsafe(18) + secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ") + \
        secrets.choice("abcdefghijkmnpqrstuvwxyz") + secrets.choice("23456789") + secrets.choice("!@#$%*-_")


def create_user_cmd(args: argparse.Namespace) -> int:
    settings = get_settings()
    session = get_session_factory()()
    try:
        data = UserCreate(username=args.username, email=args.email, full_name=args.full_name or "",
                          password=_read_password(), roles=[RoleName(r) for r in args.role])
        user = UserService(session, settings, PasswordService()).create_user(None, data)
        session.commit()
    except (ConflictError, BusinessRuleError, PasswordPolicyError, ValidationError) as exc:
        session.rollback()
        print(f"Cannot create user: {exc}", file=sys.stderr)
        return 1
    finally:
        session.close()
    print(json.dumps({"created": user.username, "roles": user.roles}))
    return 0


def seed_demo_users() -> int:
    settings = get_settings()
    if settings.is_production:
        print("seed-demo-users is disabled in production", file=sys.stderr)
        return 1
    session = get_session_factory()()
    created: list[dict[str, str]] = []
    try:
        service = UserService(session, settings, PasswordService())
        for username, full_name, role in DEMO_USERS:
            if service.users.by_username(username) is not None:
                continue
            password = generate_password()
            service.create_user(None, UserCreate(username=username, email=f"{username}@example.com",
                                                 full_name=full_name, password=password, roles=[role]))
            created.append({"username": username, "role": role.value, "password": password})
        session.commit()
    finally:
        session.close()
    if not created:
        print("Demo users already exist; nothing created. Use the admin UI or API to reset passwords.")
        return 0
    # Printed once to the terminal only (not logged, not stored in plaintext anywhere).
    print("Demo users created. Store these passwords now; they are not shown again:")
    for row in created:
        print(f"  {row['username']:<13} {row['role']:<14} {row['password']}")
    return 0


def _risk_service(session):  # type: ignore[no-untyped-def]
    from services.risk_service import ModelRegistry, RiskService

    settings = get_settings()
    settings.ensure_directories()
    return RiskService(session, settings, ModelRegistry(settings))


def train_model_cmd(args: argparse.Namespace) -> int:
    from services.errors import BusinessRuleError

    session = get_session_factory()()
    try:
        service = _risk_service(session)
        record = service.train(seed=args.seed)
        summary = service.rescore_all() if not args.no_rescore else None
        session.commit()
    except BusinessRuleError as exc:
        session.rollback()
        print(f"Cannot train: {exc}", file=sys.stderr)
        return 1
    finally:
        session.close()
    m = record.metrics
    print(json.dumps({"model_version": record.version, "training_rows": record.training_rows,
                      "ml_holdout": {k: m["holdout"][k] for k in ("roc_auc", "pr_auc", "precision", "recall")},
                      "engine_holdout": {name: {k: v[k] for k in ("precision", "recall", "tp", "fp", "fn")}
                                         for name, v in m["engine_holdout"].items() if isinstance(v, dict)},
                      "rescore": summary}, indent=2))
    return 0


def score_all_cmd() -> int:
    session = get_session_factory()()
    try:
        summary = _risk_service(session).rescore_all()
        session.commit()
    finally:
        session.close()
    print(json.dumps(summary, indent=2))
    return 0


def knowledge_cmd(command: str) -> int:
    from rag.index import KnowledgeIndex
    from services.errors import BusinessRuleError, ConflictError
    from services.knowledge_service import KnowledgeService, seed_sample_knowledge

    settings = get_settings()
    settings.ensure_directories()
    session = get_session_factory()()
    try:
        service = KnowledgeService(session, settings, KnowledgeIndex(settings))
        if command == "seed-knowledge":
            result = seed_sample_knowledge(service, PROJECT_ROOT / "data" / "sample_knowledge")
        else:
            result = service.reindex(None)
        session.commit()
    except (BusinessRuleError, ConflictError) as exc:
        session.rollback()
        print(f"Cannot {command}: {exc}", file=sys.stderr)
        return 1
    finally:
        session.close()
    print(json.dumps(result, indent=2))
    return 1 if result.get("failed") else 0


def investigate_cmd(args: argparse.Namespace) -> int:
    """Run the agent workflow for one alert synchronously, as a named user (for audit attribution)."""
    import time

    from sqlalchemy import select

    from llm.secrets import SecretResolver
    from models.auth import User
    from models.fraud import AgentExecution, Investigation
    from rag.index import KnowledgeIndex
    from security.permissions import P
    from security.policy_engine import build_default_engine
    from security.principal import Principal
    from services.errors import NotFoundError, RateLimitedError
    from services.investigation_service import InvestigationRunner, InvestigationService
    from services.llm_service import build_manager
    from services.risk_service import ModelRegistry

    settings = get_settings()
    settings.ensure_directories()
    session = get_session_factory()()
    try:
        user = session.scalar(select(User).where(User.username == args.as_user))
        if user is None or not user.is_active:
            print(f"User {args.as_user!r} not found or inactive", file=sys.stderr)
            return 1
        if P.INVESTIGATIONS_RUN not in user.permission_codes:
            print(f"User {args.as_user!r} lacks the {P.INVESTIGATIONS_RUN} permission", file=sys.stderr)
            return 1
        actor = Principal(user.id, user.username, frozenset(user.role_names), frozenset(user.permission_codes))
        from app.config import Environment

        secrets_file = None if settings.environment == Environment.TEST else PROJECT_ROOT / ".env"
        runner = InvestigationRunner(settings, build_manager(settings, SecretResolver(secrets_file)),
                                     KnowledgeIndex(settings), ModelRegistry(settings), build_default_engine())
        try:
            inv = InvestigationService(session, settings, runner).start(actor, args.alert)
        except (NotFoundError, ConflictError, BusinessRuleError, RateLimitedError) as exc:
            session.rollback()
            print(f"Cannot start: {exc}", file=sys.stderr)
            return 1
        inv_id, started = inv.id, time.monotonic()
        print(f"{inv.case_number}: run {inv.run_count} started (this can take several minutes with a local LLM)")
        runner.execute(inv_id, user.id)  # releases the run slot itself
        session.expire_all()
        inv = session.get(Investigation, inv_id)
        assert inv is not None
        rows = session.scalars(select(AgentExecution).where(AgentExecution.investigation_id == inv_id,
                                                            AgentExecution.run_number == inv.run_count)
                               .order_by(AgentExecution.started_at)).all()
        report = inv.report or {}
        print(json.dumps({
            "case_number": inv.case_number, "run_status": inv.run_status, "run_error": inv.run_error,
            "seconds": round(time.monotonic() - started, 1), "likely_scenario": report.get("likely_scenario"),
            "executive_summary": report.get("executive_summary"), "warnings": report.get("warnings", []),
            "agents": [{"agent": e.agent_name, "status": e.status.value, "attempt": e.attempt,
                        "seconds": round((e.duration_ms or 0) / 1000, 1),
                        "llm": f"{e.llm_provider}/{e.llm_model}" if e.llm_provider else None,
                        "is_mock": e.is_mock, "error": e.error} for e in rows],
        }, indent=2, default=str))
        return 0 if inv.run_status in ("COMPLETED", "PARTIAL") else 1
    finally:
        session.close()


def cleanup_cmd() -> int:
    from services.maintenance import cleanup_tokens, prune_rate_limits

    settings = get_settings()
    session = get_session_factory()()
    try:
        result = cleanup_tokens(session, retention_days=settings.token_retention_days)
        result["rate_limit_windows_deleted"] = prune_rate_limits(session)
        session.commit()
    finally:
        session.close()
    print(json.dumps(result))
    return 0


def hold_critical_cmd(args: argparse.Namespace) -> int:
    """Hold existing CRITICAL transactions (scored before customer confirmations existed)."""
    from security.policy_engine import build_default_engine
    from services.confirmation_service import ConfirmationService

    settings = get_settings()
    session = get_session_factory()()
    try:
        result = ConfirmationService(session, settings, build_default_engine()).hold_existing(
            dry_run=args.dry_run, expiry_minutes=args.expiry_minutes)
        session.commit()
    finally:
        session.close()
    print(json.dumps(result))
    return 0


def backup_cmd(args: argparse.Namespace) -> int:
    """Online, consistent copy of the SQLite database (safe while the API runs), checked with
    ``PRAGMA integrity_check``. ``--with-files`` also zips models/ and uploads/ (and chroma/)."""
    import shutil
    import sqlite3
    import zipfile
    from datetime import datetime
    from pathlib import Path

    from security.audit import AuditAction, record_independent

    settings = get_settings()
    url = settings.resolved_database_url
    if not url.startswith("sqlite:///"):
        print("backup-db supports SQLite only; use your database's own backup tool", file=sys.stderr)
        return 1
    source = Path(url.removeprefix("sqlite:///"))
    out_dir = Path(args.dir) if args.dir else settings.data_dir / "backups"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    target = out_dir / f"backup_{stamp}.db"  # own prefix: --keep never touches manually named copies
    src = sqlite3.connect(source)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
        check = dst.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        dst.close()
        src.close()
    if check != "ok":
        print(f"Backup integrity check failed: {check}", file=sys.stderr)
        return 1
    files = None
    if args.with_files:
        files = out_dir / f"files_{stamp}.zip"
        with zipfile.ZipFile(files, "w", zipfile.ZIP_DEFLATED) as z:
            for sub in ("models", "uploads", "chroma"):
                root = settings.data_dir / sub
                for p in root.rglob("*") if root.exists() else []:
                    if p.is_file():
                        z.write(p, p.relative_to(settings.data_dir))
    removed = []
    if args.keep:
        old = sorted(out_dir.glob("backup_*.db"))[:-args.keep]
        for p in old:
            p.unlink()
            removed.append(p.name)
            zipped = out_dir / p.name.replace("backup_", "files_").replace(".db", ".zip")
            if zipped.exists():
                zipped.unlink()
    record_independent(AuditAction.DATABASE_BACKUP, actor_type="SYSTEM",
                       details={"file": target.name, "bytes": target.stat().st_size, "with_files": bool(files)})
    print(json.dumps({"backup": str(target), "bytes": target.stat().st_size, "integrity": check,
                      "files": str(files) if files else None, "removed": removed,
                      "free_disk_gb": round(shutil.disk_usage(out_dir).free / 1e9, 1)}, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    settings = get_settings()
    configure_logging(settings.log_level, json_output=False)

    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init-db", help="Apply migrations and seed reference data")
    sub.add_parser("seed-demo-users", help="Create one demo user per role with random passwords (non-production)")
    cu = sub.add_parser("create-user", help=f"Create a user; password from prompt or ${PASSWORD_ENV_VAR}")
    cu.add_argument("--username", required=True)
    cu.add_argument("--email", required=True)
    cu.add_argument("--full-name", default="")
    cu.add_argument("--role", action="append", required=True, choices=[r.value for r in RoleName])
    tm = sub.add_parser("train-model", help="Train and activate the fraud model, then re-score all transactions")
    tm.add_argument("--seed", type=int, default=42)
    tm.add_argument("--no-rescore", action="store_true")
    sub.add_parser("score-all", help="Re-score every transaction with the active model and configuration")
    sub.add_parser("seed-knowledge", help="Upload and approve the sample policy documents in data/sample_knowledge")
    sub.add_parser("reindex-knowledge", help="Re-embed documents after changing RAG_EMBEDDING_PROVIDER/MODEL")
    inv = sub.add_parser("investigate", help="Run the multi-agent investigation for one alert (synchronous)")
    inv.add_argument("--alert", required=True, help="Fraud alert id")
    inv.add_argument("--as-user", required=True, help="Username with investigations:run (recorded in the audit log)")
    sub.add_parser("cleanup-tokens", help="Delete expired token rows and old rate-limit counters")
    hc = sub.add_parser("hold-critical", help="Hold existing CRITICAL transactions with an open alert and send "
                                              "the simulated customer confirmation")
    hc.add_argument("--dry-run", action="store_true", help="Only count what would be held")
    hc.add_argument("--expiry-minutes", type=int, default=None,
                    help="Minutes the customer has to answer (default CHALLENGE_EXPIRY_MINUTES)")
    bk = sub.add_parser("backup-db", help="Consistent SQLite backup (safe while the API runs)")
    bk.add_argument("--dir", default=None, help="Target folder (default data/backups)")
    bk.add_argument("--keep", type=int, default=0, help="Keep only the newest N backups (0 = keep all)")
    bk.add_argument("--with-files", action="store_true", help="Also zip data/models, data/uploads, data/chroma")
    for name in ("generate-data", "seed"):
        p = sub.add_parser(name)
        p.add_argument("--seed", type=int, default=None)
        p.add_argument("--customers", type=int, default=None)
        p.add_argument("--days", type=int, default=None)
        if name == "seed":
            p.add_argument("--replace", action="store_true", help="Delete existing banking data first")

    args = parser.parse_args(argv)
    if args.command == "init-db":
        init_db()
        return 0
    if args.command == "generate-data":
        generate_data(args)
        return 0
    if args.command == "create-user":
        return create_user_cmd(args)
    if args.command == "seed-demo-users":
        return seed_demo_users()
    if args.command in ("seed-knowledge", "reindex-knowledge"):
        return knowledge_cmd(args.command)
    if args.command == "train-model":
        return train_model_cmd(args)
    if args.command == "score-all":
        return score_all_cmd()
    if args.command == "investigate":
        return investigate_cmd(args)
    if args.command == "cleanup-tokens":
        return cleanup_cmd()
    if args.command == "backup-db":
        return backup_cmd(args)
    if args.command == "hold-critical":
        return hold_critical_cmd(args)
    return seed(args)


if __name__ == "__main__":
    raise SystemExit(main())
