from __future__ import annotations

from collections import Counter

import pytest

pytestmark = pytest.mark.integration


@pytest.fixture
def client(client_as):  # type: ignore[no-untyped-def]
    """These data-endpoint tests run as a FRAUD_ANALYST (RBAC itself is tested in test_rbac.py)."""
    return client_as("FRAUD_ANALYST")


def test_health_reports_database_ok(client) -> None:  # type: ignore[no-untyped-def]
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok" and body["database"] == "ok" and body["environment"] == "test"
    assert response.headers["X-Request-ID"]


def test_summary_matches_seeded_dataset(client, seeded_db) -> None:  # type: ignore[no-untyped-def]
    body = client.get("/api/v1/data/summary").json()
    assert body["customers"] == len(seeded_db.customers)
    assert body["transactions"] == len(seeded_db.transactions)
    assert body["login_events"] == len(seeded_db.login_events)
    assert body["labelled_fraud_transactions"] == sum(t["is_fraud_label"] for t in seeded_db.transactions)
    expected = Counter(t["fraud_pattern"].value for t in seeded_db.transactions)
    assert body["fraud_patterns"] == dict(expected)


def test_transaction_stats(client, seeded_db) -> None:  # type: ignore[no-untyped-def]
    body = client.get("/api/v1/data/transaction-stats").json()
    assert sum(d["count"] for d in body["daily"]) == len(seeded_db.transactions)
    assert sum(t["count"] for t in body["by_type"]) == len(seeded_db.transactions)


def test_transaction_pagination(client, seeded_db) -> None:  # type: ignore[no-untyped-def]
    first = client.get("/api/v1/transactions", params={"limit": 10, "offset": 0}).json()
    second = client.get("/api/v1/transactions", params={"limit": 10, "offset": 10}).json()
    assert first["total"] == len(seeded_db.transactions)
    assert len(first["items"]) == 10
    assert not {t["id"] for t in first["items"]} & {t["id"] for t in second["items"]}
    times = [t["occurred_at"] for t in first["items"]]
    assert times == sorted(times, reverse=True)


def test_transaction_filters(client, seeded_db) -> None:  # type: ignore[no-untyped-def]
    customer_id = seeded_db.customers[0]["id"]
    body = client.get(
        "/api/v1/transactions",
        params={"customer_id": customer_id, "transaction_type": "TRANSFER", "min_amount": 10, "limit": 500},
    ).json()
    expected = [
        t for t in seeded_db.transactions
        if t["customer_id"] == customer_id and t["transaction_type"].value == "TRANSFER" and t["amount"] >= 10
    ]
    assert body["total"] == len(expected)
    assert all(t["customer_id"] == customer_id and t["transaction_type"] == "TRANSFER" for t in body["items"])


def test_search_by_transaction_id(client, seeded_db) -> None:  # type: ignore[no-untyped-def]
    txn_id = seeded_db.transactions[5]["id"]
    body = client.get("/api/v1/transactions", params={"search": txn_id}).json()
    assert [t["id"] for t in body["items"]] == [txn_id]


def test_transaction_id_filter_is_partial_and_case_insensitive(client, seeded_db) -> None:  # type: ignore[no-untyped-def]
    txn_id = seeded_db.transactions[7]["id"]  # e.g. TXN-00000008
    exact = client.get("/api/v1/transactions", params={"transaction_id": txn_id}).json()
    assert [t["id"] for t in exact["items"]] == [txn_id]
    partial = client.get("/api/v1/transactions", params={"transaction_id": txn_id.lower().removeprefix("txn-")}).json()
    assert txn_id in [t["id"] for t in partial["items"]]
    assert all(txn_id.removeprefix("TXN-") in t["id"] for t in partial["items"])
    assert client.get("/api/v1/transactions", params={"transaction_id": "TXN-NOPE"}).json()["total"] == 0
    assert client.get("/api/v1/transactions", params={"transaction_id": "x%' OR 1=1"}).status_code == 422


def test_ground_truth_labels_are_not_exposed(client) -> None:  # type: ignore[no-untyped-def]
    item = client.get("/api/v1/transactions", params={"limit": 1}).json()["items"][0]
    assert "is_fraud_label" not in item and "fraud_pattern" not in item


def test_get_customer_and_accounts(client, seeded_db) -> None:  # type: ignore[no-untyped-def]
    customer = seeded_db.customers[0]
    assert client.get(f"/api/v1/customers/{customer['id']}").json()["full_name"] == customer["full_name"]
    accounts = client.get(f"/api/v1/customers/{customer['id']}/accounts").json()
    assert {a["id"] for a in accounts} == {a["id"] for a in seeded_db.accounts if a["customer_id"] == customer["id"]}
    assert "is_synthetic_mule" not in client.get(f"/api/v1/customers/{customer['id']}").json()


def test_unknown_entities_return_404(client) -> None:  # type: ignore[no-untyped-def]
    assert client.get("/api/v1/customers/CUST-999999").status_code == 404
    assert client.get("/api/v1/transactions/TXN-99999999").status_code == 404


@pytest.mark.parametrize(
    "params",
    [{"limit": 0}, {"limit": 501}, {"offset": -1}, {"transaction_type": "NOT_A_TYPE"}, {"min_amount": -1},
     {"search": "x" * 65}],
)
def test_invalid_query_parameters_rejected(client, params) -> None:  # type: ignore[no-untyped-def]
    response = client.get("/api/v1/transactions", params=params)
    assert response.status_code == 422
    # Validation errors must not echo raw input back.
    assert "input" not in response.text


def test_sql_injection_in_search_is_inert(client, seeded_db) -> None:  # type: ignore[no-untyped-def]
    payload = "' OR 1=1; DROP TABLE transactions; --"
    response = client.get("/api/v1/transactions", params={"search": payload})
    assert response.status_code == 200
    assert response.json()["total"] == 0
    assert client.get("/api/v1/data/summary").json()["transactions"] == len(seeded_db.transactions)


def test_path_ids_with_unsafe_characters_rejected(client) -> None:  # type: ignore[no-untyped-def]
    assert client.get("/api/v1/customers/abc'%20OR%201=1").status_code == 422


def test_cors_allows_only_configured_origin(client) -> None:  # type: ignore[no-untyped-def]
    allowed = client.options("/health", headers={"Origin": "http://localhost:8501", "Access-Control-Request-Method": "GET"})
    blocked = client.options("/health", headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "GET"})
    assert allowed.headers.get("access-control-allow-origin") == "http://localhost:8501"
    assert "access-control-allow-origin" not in blocked.headers
