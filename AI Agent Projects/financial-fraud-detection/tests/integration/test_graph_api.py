"""Knowledge graph API and service on the seeded synthetic data (1 mule ring: 3 mules, 3 victims)."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from database.session import get_session_factory
from models.banking import Customer, Transaction
from models.enums import FraudPattern, TransactionType

pytestmark = pytest.mark.integration
G = "/api/v1/graph"


def _db():  # type: ignore[no-untyped-def]
    return get_session_factory()()


def active_mules() -> set[str]:
    """Evaluation only: synthetic mules that actually forwarded money (labels are never graph inputs)."""
    s = _db()
    try:
        mules = set(s.scalars(select(Customer.id).where(Customer.is_synthetic_mule)))
        acted = set(s.scalars(select(Transaction.customer_id).where(
            Transaction.fraud_pattern == FraudPattern.MONEY_MULE, Transaction.transaction_type == TransactionType.TRANSFER)))
        return mules & acted
    finally:
        s.close()


def mule_forwarding_txn() -> Transaction:
    s = _db()
    try:
        mules = active_mules()
        return s.scalars(select(Transaction).where(Transaction.fraud_pattern == FraudPattern.MONEY_MULE,
                                                   Transaction.customer_id.in_(mules),
                                                   Transaction.beneficiary_id.is_not(None))).first()
    finally:
        s.close()


def test_graph_endpoints_need_transactions_read(client, client_as, seeded_db) -> None:  # type: ignore[no-untyped-def]
    for path in (f"{G}/stats", f"{G}/rings", f"{G}/customers/CUST-000001", f"{G}/transactions/TXN-00000001"):
        assert client.get(path).status_code == 401
        for role in ("READ_ONLY", "INVESTIGATOR"):
            assert client_as(role).get(path).status_code == 403, (role, path)
    assert client_as("FRAUD_ANALYST").get(f"{G}/stats").status_code == 200


def test_stats_match_the_database(client_as, seeded_db) -> None:  # type: ignore[no-untyped-def]
    body = client_as("ADMIN").get(f"{G}/stats").json()
    s = _db()
    try:
        assert body["built_from"]["transactions"] == s.scalar(select(func.count()).select_from(Transaction))
    finally:
        s.close()
    assert body["nodes_by_type"]["CUSTOMER"] == 60 and body["edges_by_kind"]["PAYS"] > 0
    assert body["build_seconds"] is not None and body["rings"] >= 1


def test_ring_detected_matches_the_synthetic_mules(client_as, seeded_db) -> None:  # type: ignore[no-untyped-def]
    analyst = client_as("FRAUD_ANALYST")
    rings = analyst.get(f"{G}/rings").json()
    members = {m for r in rings for m in r["members"]}
    assert members == active_mules() and len(members) >= 2  # every active mule, nobody else
    ring = rings[0]
    assert ring["collectors"] and len(ring["payers"]) >= 2 and ring["pass_through_ratio"] >= 0.5
    detail = analyst.get(f"{G}/rings/{ring['ring_id']}").json()
    assert {f"CUSTOMER:{m}" for m in ring["members"]} <= {n["id"] for n in detail["subgraph"]["nodes"]}
    assert analyst.get(f"{G}/rings/RING-00000000").status_code == 404
    assert analyst.get(f"{G}/rings/not-a-ring").status_code == 422
    assert analyst.get(f"{G}/rings", params={"min_score": 101}).status_code == 422


def test_customer_and_transaction_networks(client_as, seeded_db) -> None:  # type: ignore[no-untyped-def]
    analyst = client_as("FRAUD_ANALYST")
    txn = mule_forwarding_txn()
    view = analyst.get(f"{G}/customers/{txn.customer_id}").json()
    assert view["ring"] and any(x["via_type"] == "DEVICE" for x in view["shared"])
    assert any(p[-1]["to"].startswith("PAYEE:") for p in view["money_paths"])
    rel = analyst.get(f"{G}/transactions/{txn.id}").json()
    kinds = {x["type"] for x in rel["suspicious"]}
    assert {"shared_device", "mule_ring"} <= kinds and rel["provider"] == "networkx"
    assert next(x for x in rel["suspicious"] if x["type"] == "mule_ring")["role"] == "member"
    assert rel["subgraph"]["nodes"] and len(rel["subgraph"]["nodes"]) <= 60
    assert "full_name" not in str(rel) and "is_synthetic_mule" not in str(rel)
    assert analyst.get(f"{G}/customers/CUST-999999").status_code == 404
    assert analyst.get(f"{G}/transactions/TXN-99999999").status_code == 404
    assert analyst.get(f"{G}/customers/bad id!").status_code in (404, 422)


def test_graph_is_cached_and_rebuilt_when_data_changes(seeded_db, db_session) -> None:  # type: ignore[no-untyped-def]
    from datetime import UTC, datetime

    from app.config import get_settings
    from knowledge_graph.service import get_graph_service
    from models.auth import CustomerLoginEvent
    from models.enums import LoginOutcome

    service = get_graph_service(get_settings())
    first = service.graph(db_session)
    assert service.graph(db_session) is first  # unchanged data: no rebuild
    db_session.add(CustomerLoginEvent(customer_id="CUST-000001", occurred_at=datetime.now(UTC),
                                      outcome=LoginOutcome.SUCCESS, device_id="DEV-NEWTEST", ip_address="198.51.100.7",
                                      country="US", city="Test"))
    db_session.flush()
    rebuilt = service.graph(db_session)
    assert rebuilt is not first and "DEVICE:DEV-NEWTEST" in rebuilt
    db_session.rollback()
    assert "DEVICE:DEV-NEWTEST" not in service.graph(db_session)
