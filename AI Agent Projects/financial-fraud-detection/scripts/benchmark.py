"""Latency and batch-job benchmark, in process (FastAPI TestClient: no network, no uvicorn).

Run it against a COPY of your data, because it creates two benchmark users, re-scores everything and
starts one investigation (mock LLM)::

    $env:DATA_DIR = "C:\\temp\\ffd_bench"; $env:DATABASE_URL = "sqlite:///C:/temp/ffd_bench/fraud_platform.db"
    python scripts/benchmark.py [--iterations 30] [--json out.json]

It refuses to run on the default ./data folder unless --allow-real-data is given.
"""

from __future__ import annotations

import argparse
import json
import secrets
import statistics
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def percentile(values: list[float], p: float) -> float:
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, round(p / 100 * (len(ordered) - 1))))
    return ordered[k]


def timed(fn, n: int) -> dict[str, float]:  # type: ignore[no-untyped-def]
    samples, status = [], None
    for _ in range(n):
        start = time.perf_counter()
        r = fn()
        samples.append((time.perf_counter() - start) * 1000)
        status = r.status_code
    return {"n": n, "status": status, "p50_ms": round(statistics.median(samples), 1),
            "p95_ms": round(percentile(samples, 95), 1), "max_ms": round(max(samples), 1)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--iterations", type=int, default=30)
    parser.add_argument("--json", default=None)
    parser.add_argument("--allow-real-data", action="store_true")
    parser.add_argument("--skip-rescore", action="store_true")
    args = parser.parse_args()

    from app.config import get_settings

    settings = get_settings()
    if settings.data_dir.resolve() == (ROOT / "data").resolve() and not args.allow_real_data:
        print("Refusing to run on ./data (it writes users, scores and an investigation). Point DATA_DIR and "
              "DATABASE_URL at a copy, or pass --allow-real-data.", file=sys.stderr)
        return 2

    from fastapi.testclient import TestClient
    from sqlalchemy import func, select

    from app.main import create_app
    from auth.passwords import PasswordService
    from database.session import get_session_factory
    from knowledge_graph.service import GraphService
    from models.auth import User
    from models.banking import Transaction
    from models.enums import RoleName
    from models.fraud import FraudAlert
    from models.system import ModelConfiguration
    from schemas.auth import UserCreate
    from services.risk_service import ModelRegistry, RiskService
    from services.user_service import UserService

    s = get_session_factory()()
    passwords: dict[str, str] = {}
    for name, role in (("bench-analyst", RoleName.FRAUD_ANALYST), ("bench-admin", RoleName.ADMIN)):
        passwords[name] = secrets.token_urlsafe(12) + "Aa1!"
        existing = s.scalar(select(User).where(User.username == name))
        if existing is not None:
            existing.password_hash = PasswordService().hash(passwords[name])
        else:
            UserService(s, settings, PasswordService()).create_user(None, UserCreate(
                username=name, email=f"{name}@example.com", password=passwords[name], roles=[role]))
    default = s.scalar(select(ModelConfiguration).where(ModelConfiguration.scope == "default"))
    llm_before = (default.provider, default.model_name)
    default.provider, default.model_name = "mock", "mock-llm"  # agents: measure the platform, not the LLM
    s.commit()
    counts = {"transactions": s.scalar(select(func.count()).select_from(Transaction)),
              "alerts": s.scalar(select(func.count()).select_from(FraudAlert))}
    alert = s.scalars(select(FraudAlert).order_by(FraudAlert.risk_score.desc())).first()
    txn = s.get(Transaction, alert.transaction_id)
    s.close()

    client = TestClient(create_app(settings.model_copy(update={"api_rate_limit_per_minute": 1_000_000,
                                                                 "login_rate_limit_per_minute": 1_000_000})))
    n = args.iterations
    results: dict[str, Any] = {"data": counts, "iterations": n}

    login = {"username": "bench-analyst", "password": passwords["bench-analyst"]}
    results["POST /auth/token (Argon2 verify)"] = timed(lambda: client.post("/api/v1/auth/token", data=login),
                                                        min(n, 10))
    analyst = {"Authorization": "Bearer " + client.post("/api/v1/auth/token", data=login).json()["access_token"]}
    admin = {"Authorization": "Bearer " + client.post("/api/v1/auth/token", data={
        "username": "bench-admin", "password": passwords["bench-admin"]}).json()["access_token"]}

    get = {
        "GET /health/ready": ("/health/ready", None),
        "GET /data/risk-summary": ("/api/v1/data/risk-summary", analyst),
        "GET /transactions?limit=100": ("/api/v1/transactions?limit=100", analyst),
        "GET /alerts?limit=100": ("/api/v1/alerts?limit=100", analyst),
        "GET /alerts/{id}": (f"/api/v1/alerts/{alert.id}", analyst),
        "GET /transactions/{id}/risk (re-score one)": (f"/api/v1/transactions/{txn.id}/risk", analyst),
        "GET /customers/{id}/behaviour": (f"/api/v1/customers/{txn.customer_id}/behaviour", analyst),
        "GET /graph/transactions/{id}": (f"/api/v1/graph/transactions/{txn.id}", analyst),
        "GET /graph/rings": ("/api/v1/graph/rings", analyst),
        "GET /approvals": ("/api/v1/approvals", analyst),
        "GET /audit?limit=100": ("/api/v1/audit?limit=100", admin),
    }
    client.get("/api/v1/graph/stats", headers=analyst)  # warm the graph cache (cold build measured below)
    for label, (path, headers) in get.items():
        results[label] = timed(lambda p=path, h=headers: client.get(p, headers=h), n)
    results["POST /knowledge/search (embedding call included)"] = timed(lambda: client.post(
        "/api/v1/knowledge/search", json={"query": "large transfer to a new payee", "top_k": 4}, headers=analyst),
        min(n, 10))

    s = get_session_factory()()
    try:
        start = time.perf_counter()
        GraphService(settings).rings(s)
        results["graph cold build + ring detection"] = {"seconds": round(time.perf_counter() - start, 2)}
        if not args.skip_rescore:
            start = time.perf_counter()
            summary = RiskService(s, settings, ModelRegistry(settings)).rescore_all()
            s.commit()
            elapsed = time.perf_counter() - start
            results["re-score all transactions"] = {"seconds": round(elapsed, 1), "scored": summary["scored"],
                                                    "per_second": round(summary["scored"] / elapsed)}
    finally:
        s.close()

    start = time.perf_counter()
    inv = client.post("/api/v1/investigations", json={"alert_id": alert.id}, headers=analyst)
    detail = client.get(f"/api/v1/investigations/{inv.json()['id']}", headers=analyst).json() if inv.is_success \
        else {}
    results["investigation, 9 agents, mock LLM"] = {"seconds": round(time.perf_counter() - start, 1),
                                                    "status": inv.status_code, "run_status": detail.get("run_status")}

    s = get_session_factory()()
    default = s.scalar(select(ModelConfiguration).where(ModelConfiguration.scope == "default"))
    default.provider, default.model_name = llm_before
    s.commit()
    s.close()

    width = max(len(k) for k in results)
    for label, value in results.items():
        print(f"{label:<{width}}  {value}")
    if args.json:
        Path(args.json).write_text(json.dumps(results, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
