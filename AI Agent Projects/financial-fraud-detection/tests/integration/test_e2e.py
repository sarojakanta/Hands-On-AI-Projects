"""End to end through every phase: ingest -> score -> alert -> agents -> graph -> approval -> close -> audit."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from database.session import get_session_factory
from models.banking import Transaction
from models.system import AuditLog

pytestmark = pytest.mark.integration


def test_full_case_lifecycle(seeded_db, trained, policies, client_as) -> None:  # type: ignore[no-untyped-def]
    admin, analyst = client_as("ADMIN"), client_as("FRAUD_ANALYST")
    # Not the card the ingestion tests use: this test freezes a transaction on it.
    card = [c for c in seeded_db.cards if c["card_type"].value == "DEBIT"][-1]
    customer = next(c for c in seeded_db.customers if c["id"] == card["customer_id"])
    merchant = next(m for m in seeded_db.merchants if not m["is_high_risk"])
    now = datetime.now(UTC)
    base = {"customer_id": customer["id"], "account_id": card["account_id"], "card_id": card["id"],
            "merchant_id": merchant["id"], "transaction_type": "CARD_PURCHASE", "channel": "POS", "currency": "USD"}

    # 1. Ingestion and scoring (Phase 3): a home purchase, then one far away minutes later.
    home = admin.post("/api/v1/transactions", json=base | {
        "amount": "40.00", "occurred_at": (now - timedelta(minutes=30)).isoformat(), "country": customer["home_country"],
        "city": customer["home_city"], "latitude": 40.71, "longitude": -74.0})
    assert home.status_code == 201, home.text
    far = admin.post("/api/v1/transactions", json=base | {
        "amount": "950.00", "occurred_at": (now - timedelta(minutes=10)).isoformat(), "country": "ZZ",
        "city": "Faraway", "latitude": -33.9, "longitude": 151.2}).json()
    assert far["assessment"]["is_alert"] and far["alert_id"], far
    assert "R07_IMPOSSIBLE_TRAVEL" in far["assessment"]["triggered_rules"]
    txn_id = far["transaction_id"]
    alert = analyst.get(f"/api/v1/alerts/{far['alert_id']}").json()
    assert alert["status"] == "OPEN" and alert["risk_factors"]

    # 2. Agents (Phase 6, mock LLM) with RAG (Phase 5) and the knowledge graph (Phase 7).
    inv = analyst.post("/api/v1/investigations", json={"alert_id": far["alert_id"]}).json()
    d = analyst.get(f"/api/v1/investigations/{inv['id']}").json()
    assert d["run_status"] in ("COMPLETED", "PARTIAL") and d["report"]["timeline"], d["run_status"]
    assert {e["type"] for e in d["evidence"]} >= {"TRANSACTION", "RULE_HIT", "GRAPH"}
    assert analyst.get(f"/api/v1/graph/transactions/{txn_id}").status_code == 200

    # 3. Human in the loop (Phase 8): a freeze, approved by someone else, executed once (simulated).
    freeze = next((a for a in d["approval_requests"] if a["action_type"] == "FREEZE_TRANSACTION"), None)
    if freeze is None:
        freeze = analyst.post(f"/api/v1/investigations/{inv['id']}/actions", json={
            "action_type": "FREEZE_TRANSACTION", "justification": "Impossible travel within twenty minutes"}).json()
    for other in d["approval_requests"]:
        if other["id"] != freeze["id"]:
            admin.post(f"/api/v1/approvals/{other['id']}/decision", json={"decision": "REJECT",
                                                                         "comment": "Freeze is sufficient"})
    assert analyst.post(f"/api/v1/approvals/{freeze['id']}/decision",
                        json={"decision": "APPROVE", "comment": "my own"}).status_code == 403
    done = admin.post(f"/api/v1/approvals/{freeze['id']}/decision",
                      json={"decision": "APPROVE", "comment": "Card used on two continents"}).json()
    assert done["status"] == "EXECUTED" and done["target_state"]["status"] == "FROZEN"

    # 4. Closure with an outcome, approved by a second person.
    close = analyst.post(f"/api/v1/investigations/{inv['id']}/close-request",
                         json={"outcome": "CONFIRMED_FRAUD", "comment": "Customer confirmed card theft"}).json()
    closed = admin.post(f"/api/v1/approvals/{close['id']}/decision",
                        json={"decision": "APPROVE", "comment": "Agree with the conclusion"}).json()
    assert closed["status"] == "EXECUTED"
    final = analyst.get(f"/api/v1/investigations/{inv['id']}").json()
    assert final["status"] == "CLOSED" and final["outcome"] == "CONFIRMED_FRAUD"
    assert analyst.get(f"/api/v1/alerts/{far['alert_id']}").json()["status"] == "CONFIRMED_FRAUD"

    # 5. Audit (Phases 2 and 8): every step recorded, in order, and readable by the admin only.
    history = [h["action"] for h in analyst.get(f"/api/v1/investigations/{inv['id']}/history").json()]
    for step in ("INVESTIGATION_STARTED", "APPROVAL_DECIDED", "ACTION_EXECUTED", "INVESTIGATION_CLOSED"):
        assert step in history, history
    assert history.index("ACTION_EXECUTED") < history.index("INVESTIGATION_CLOSED")
    s = get_session_factory()()
    try:
        assert s.get(Transaction, txn_id).status.value == "FROZEN"
        assert s.scalar(select(AuditLog).where(AuditLog.action == "TRANSACTION_INGESTED",
                                               AuditLog.entity_id == txn_id))
    finally:
        s.close()
    assert admin.get("/api/v1/audit", params={"entity_id": freeze["id"]}).json()["total"] >= 2
