from __future__ import annotations

import random
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.config import get_settings
from database.session import get_session_factory
from models.banking import Beneficiary, Card, Transaction
from models.enums import CardStatus
from models.fraud import FraudAlert
from models.system import AuditLog, MLModelRecord
from services.risk_service import ModelRegistry, RiskService

pytestmark = pytest.mark.integration


def service_session():  # type: ignore[no-untyped-def]
    session = get_session_factory()()
    return session, RiskService(session, get_settings(), ModelRegistry(get_settings()))


def total(points) -> float:  # type: ignore[no-untyped-def]
    return round(sum(f["points"] for f in points), 2)


# ----------------------------------------------------------- engine correctness
def test_batch_and_single_scoring_use_identical_features(trained, seeded_db) -> None:  # type: ignore[no-untyped-def]
    session, service = service_session()
    try:
        batch = dict((t.id, f) for t, f in service.batch_features())
        fraud = [t["id"] for t in seeded_db.transactions if t["is_fraud_label"]]
        random.seed(5)
        sample = fraud + random.sample(list(batch), 120)
        for txn_id in sample:
            _, single = service.single_features(txn_id)
            assert single == batch[txn_id], txn_id
    finally:
        session.close()


def test_every_transaction_scored_once_with_one_alert_max(trained, seeded_db) -> None:  # type: ignore[no-untyped-def]
    session = get_session_factory()()
    try:
        unscored = session.scalar(select(func.count()).select_from(Transaction).where(Transaction.scored_at.is_(None)))
        assert unscored == 0
        per_txn = session.execute(select(FraudAlert.transaction_id, func.count()).group_by(FraudAlert.transaction_id)
                                  .having(func.count() > 1)).all()
        assert per_txn == []
        assert trained["summary"]["scored"] == len(seeded_db.transactions)
    finally:
        session.close()


def test_detection_quality_on_synthetic_data(trained, seeded_db) -> None:  # type: ignore[no-untyped-def]
    """Quality gate (in-sample, synthetic): most labelled fraud alerts, and most alerts are fraud."""
    labels = {t["id"]: t["is_fraud_label"] for t in seeded_db.transactions}
    session = get_session_factory()()
    try:
        alerted = set(session.scalars(select(FraudAlert.transaction_id)))
    finally:
        session.close()
    fraud = {k for k, v in labels.items() if v}
    recall = len(alerted & fraud) / len(fraud)
    precision = len(alerted & fraud) / len(alerted)
    assert recall >= 0.8 and precision >= 0.7, (recall, precision)
    engine = trained["metrics"]["engine_holdout"]
    assert {"rules_only", "blended", "alert_threshold"} <= set(engine)


def test_rescoring_keeps_analyst_decisions_and_never_duplicates(trained, client_as) -> None:  # type: ignore[no-untyped-def]
    analyst = client_as("FRAUD_ANALYST")
    alert = analyst.get("/api/v1/alerts", params={"status": "OPEN", "limit": 1}).json()["items"][0]
    assert analyst.patch(f"/api/v1/alerts/{alert['id']}",
                         json={"status": "DISMISSED", "comment": "Customer confirmed by phone"}).status_code == 200
    session, service = service_session()
    try:
        before = session.scalar(select(func.count()).select_from(FraudAlert))
        service.rescore_all()
        session.commit()
        after = session.scalar(select(func.count()).select_from(FraudAlert))
        assert before == after
        assert session.get(FraudAlert, alert["id"]).status.value == "DISMISSED"
    finally:
        session.close()
    analyst.patch(f"/api/v1/alerts/{alert['id']}", json={"status": "OPEN", "comment": "Restore for other tests"})


def test_tampered_model_falls_back_to_rules(trained) -> None:  # type: ignore[no-untyped-def]
    path = get_settings().models_dir / trained["version"] / "xgb.json"
    original = path.read_bytes()
    try:
        path.write_bytes(original + b" ")
        session, service = service_session()  # fresh registry: nothing cached
        try:
            assert service.active_model() is None
            assert service.engine().model is None
        finally:
            session.close()
    finally:
        path.write_bytes(original)


def test_model_registered_with_hashes_and_single_active(trained) -> None:  # type: ignore[no-untyped-def]
    session = get_session_factory()()
    try:
        active = session.scalars(select(MLModelRecord).where(MLModelRecord.is_active.is_(True))).all()
        assert [m.version for m in active] == [trained["version"]]
        assert set(active[0].artifact_hashes) == {"xgb.json", "iforest.joblib", "meta.json"}
    finally:
        session.close()


# -------------------------------------------------------------------- alerts API
def test_alert_list_sorted_and_filtered(trained, client_as) -> None:  # type: ignore[no-untyped-def]
    page = client_as("FRAUD_ANALYST").get("/api/v1/alerts", params={"limit": 200}).json()
    scores = [a["risk_score"] for a in page["items"]]
    assert page["total"] > 0 and scores == sorted(scores, reverse=True)
    critical = client_as("FRAUD_ANALYST").get("/api/v1/alerts", params={"category": "CRITICAL"}).json()
    assert all(a["risk_category"] == "CRITICAL" for a in critical["items"])


def test_alert_list_filters_by_transaction_id(trained, client_as) -> None:  # type: ignore[no-untyped-def]
    analyst = client_as("FRAUD_ANALYST")
    txn_id = analyst.get("/api/v1/alerts", params={"limit": 1}).json()["items"][0]["transaction_id"]
    found = analyst.get("/api/v1/alerts", params={"transaction_id": txn_id.lower()}).json()
    assert [a["transaction_id"] for a in found["items"]] == [txn_id]
    partial = analyst.get("/api/v1/alerts", params={"transaction_id": txn_id[-5:]}).json()
    assert txn_id in [a["transaction_id"] for a in partial["items"]]
    assert analyst.get("/api/v1/alerts", params={"transaction_id": "TXN-NOPE"}).json()["total"] == 0
    assert analyst.get("/api/v1/alerts", params={"transaction_id": "a b"}).status_code == 422


def test_alert_detail_explains_score(trained, client_as) -> None:  # type: ignore[no-untyped-def]
    analyst = client_as("FRAUD_ANALYST")
    alert_id = analyst.get("/api/v1/alerts", params={"limit": 1}).json()["items"][0]["id"]
    detail = analyst.get(f"/api/v1/alerts/{alert_id}").json()
    assert abs(total(detail["risk_factors"]) - detail["risk_score"]) <= 0.1
    assert detail["model_version"] == trained["version"] and detail["transaction"]["id"] == detail["transaction_id"]
    assert all({"source", "code", "label", "points", "detail"} <= set(f) for f in detail["risk_factors"])
    assert "is_fraud_label" not in str(detail) and "fraud_pattern" not in str(detail)


def test_triage_workflow_and_audit(trained, client_as, role_users) -> None:  # type: ignore[no-untyped-def]
    analyst = client_as("FRAUD_ANALYST")
    alert_id = analyst.get("/api/v1/alerts", params={"status": "OPEN", "limit": 5}).json()["items"][-1]["id"]
    url = f"/api/v1/alerts/{alert_id}"
    assert analyst.patch(url, json={"status": "UNDER_INVESTIGATION"}).status_code == 200
    assert analyst.patch(url, json={"status": "UNDER_INVESTIGATION"}).status_code == 400  # no-op
    assert analyst.patch(url, json={"status": "CONFIRMED_FRAUD", "comment": "no"}).status_code == 400  # short comment
    ok = analyst.patch(url, json={"status": "CONFIRMED_FRAUD", "comment": "Customer did not make this payment"})
    assert ok.status_code == 200 and [h["to"] for h in ok.json()["history"]] == ["UNDER_INVESTIGATION",
                                                                                   "CONFIRMED_FRAUD"]
    assert analyst.patch(url, json={"status": "OPEN", "comment": "reopen attempt"}).status_code == 400  # final
    session = get_session_factory()()
    try:
        rows = session.scalars(select(AuditLog).where(AuditLog.action == "ALERT_STATUS_CHANGED",
                                                      AuditLog.entity_id == alert_id)).all()
        assert len(rows) == 2 and rows[0].actor_id == role_users["FRAUD_ANALYST"]["id"]
    finally:
        session.close()


def test_triage_permissions_and_validation(trained, client, client_as) -> None:  # type: ignore[no-untyped-def]
    alert_id = client_as("ADMIN").get("/api/v1/alerts", params={"status": "OPEN", "limit": 1}).json()["items"][0]["id"]
    body = {"status": "DISMISSED", "comment": "Looks fine to me"}
    assert client.patch(f"/api/v1/alerts/{alert_id}", json=body).status_code == 401
    for role in ("INVESTIGATOR", "READ_ONLY"):
        assert client_as(role).patch(f"/api/v1/alerts/{alert_id}", json=body).status_code == 403
    assert client_as("FRAUD_ANALYST").patch(f"/api/v1/alerts/{alert_id}",
                                            json={"status": "NOT_A_STATUS"}).status_code == 422
    assert client_as("FRAUD_ANALYST").patch(f"/api/v1/alerts/{alert_id}",
                                            json={**body, "risk_score": 0}).status_code == 422  # no score tampering
    assert client_as("FRAUD_ANALYST").get("/api/v1/alerts/00000000-0000-0000-0000-000000000000").status_code == 404


def test_transaction_risk_explanation(trained, seeded_db, client_as) -> None:  # type: ignore[no-untyped-def]
    fraud_id = next(t["id"] for t in seeded_db.transactions if t["is_fraud_label"])
    body = client_as("FRAUD_ANALYST").get(f"/api/v1/transactions/{fraud_id}/risk").json()
    assert body["transaction_id"] == fraud_id and body["stored_score"] == body["score"]
    assert abs(total(body["factors"]) - body["score"]) <= 0.1 and body["basis"] in {"blend", "rules"}
    assert client_as("INVESTIGATOR").get(f"/api/v1/transactions/{fraud_id}/risk").status_code == 403


def test_behaviour_profile(trained, seeded_db, client_as) -> None:  # type: ignore[no-untyped-def]
    cid = seeded_db.customers[0]["id"]
    profile = client_as("FRAUD_ANALYST").get(f"/api/v1/customers/{cid}/behaviour").json()
    expected = sum(1 for t in seeded_db.transactions if t["customer_id"] == cid)
    assert profile["transaction_count"] == expected
    assert {"amounts_by_type", "typical_hours", "countries", "logins", "activity"} <= set(profile)
    assert client_as("READ_ONLY").get(f"/api/v1/customers/{cid}/behaviour").status_code == 403
    assert client_as("FRAUD_ANALYST").get("/api/v1/customers/CUST-999999/behaviour").status_code == 404


def test_risk_summary_matches_database(trained, client_as) -> None:  # type: ignore[no-untyped-def]
    body = client_as("READ_ONLY").get("/api/v1/data/risk-summary").json()
    session = get_session_factory()()
    try:
        alerts = session.scalar(select(func.count()).select_from(FraudAlert))
    finally:
        session.close()
    assert body["alerts_total"] == alerts and body["model_version"] == trained["version"]
    assert sum(body["by_category"].values()) == body["scored_transactions"]


# ---------------------------------------------------------------- ingestion
def _customer_with_card(seeded_db):  # type: ignore[no-untyped-def]
    card = next(c for c in seeded_db.cards if c["card_type"].value == "DEBIT")
    customer = next(c for c in seeded_db.customers if c["id"] == card["customer_id"])
    merchant = next(m for m in seeded_db.merchants if not m["is_high_risk"] and m["country"] == customer["home_country"])
    return customer, card, merchant


def _purchase(customer, card, merchant, when, **overrides):  # type: ignore[no-untyped-def]
    body = {"customer_id": customer["id"], "account_id": card["account_id"], "card_id": card["id"],
            "merchant_id": merchant["id"], "transaction_type": "CARD_PURCHASE", "channel": "POS",
            "amount": "42.50", "currency": "USD", "occurred_at": when.isoformat(),
            "country": customer["home_country"], "city": customer["home_city"], "latitude": 40.71,
            "longitude": -74.0}
    body.update(overrides)
    return body


def test_ingest_scores_and_flags_impossible_travel(trained, seeded_db, client_as) -> None:  # type: ignore[no-untyped-def]
    admin = client_as("ADMIN")
    customer, card, merchant = _customer_with_card(seeded_db)
    now = datetime.now(UTC)
    first = admin.post("/api/v1/transactions", json=_purchase(customer, card, merchant, now - timedelta(minutes=20)))
    assert first.status_code == 201, first.text
    normal = first.json()
    assert normal["transaction_id"].startswith("TXN-") and "R07_IMPOSSIBLE_TRAVEL" not in \
        normal["assessment"]["triggered_rules"]

    second = admin.post("/api/v1/transactions", json=_purchase(
        customer, card, merchant, now - timedelta(minutes=5), amount="850.00", country="ZZ", city="Faraway",
        latitude=-33.9, longitude=151.2))
    assert second.status_code == 201, second.text
    body = second.json()
    rules = body["assessment"]["triggered_rules"]
    assert "R07_IMPOSSIBLE_TRAVEL" in rules and "R08_NEW_COUNTRY" in rules
    # CRITICAL transactions are held for customer confirmation; other alerts are only flagged.
    expected = "HELD" if body["assessment"]["category"] == "CRITICAL" else "FLAGGED"
    assert body["assessment"]["is_alert"] and body["alert_id"] and body["status"] == expected
    assert abs(total(body["assessment"]["factors"]) - body["assessment"]["score"]) <= 0.1

    session = get_session_factory()()
    try:
        txn = session.get(Transaction, body["transaction_id"])
        assert txn.is_fraud_label is False and txn.fraud_pattern.value == "NONE"
        assert session.get(FraudAlert, body["alert_id"]).transaction_id == txn.id
    finally:
        session.close()


@pytest.mark.parametrize(
    ("change", "status", "fragment"),
    [
        ({"account_id": "ACC-000002-1"}, 400, "account not found"),
        ({"occurred_at": "2099-01-01T00:00:00+00:00"}, 400, "future"),
        ({"occurred_at": "2026-11-01T10:00:00"}, 422, "timezone"),
        ({"amount": "0"}, 422, ""),
        ({"amount": "12.345"}, 422, ""),
        ({"currency": "usd"}, 422, ""),
        ({"merchant_id": None}, 400, "requires merchant_id"),
        ({"channel": "ATM"}, 400, "not valid"),
        ({"latitude": None}, 400, "together"),
        ({"merchant_id": "MER-99999"}, 400, "merchant not found"),
        ({"is_fraud_label": True}, 422, ""),  # mass-assignment of ground truth
        ({"risk_score": 0}, 422, ""),
        ({"customer_id": "CUST' OR 1=1"}, 422, ""),
    ],
)
def test_ingest_validation(trained, seeded_db, client_as, change, status, fragment) -> None:  # type: ignore[no-untyped-def]
    customer, card, merchant = _customer_with_card(seeded_db)
    body = _purchase(customer, card, merchant, datetime.now(UTC) - timedelta(minutes=1))
    if change.get("account_id") == "ACC-000002-1" and card["account_id"] == "ACC-000002-1":
        change = {"account_id": "ACC-000003-1"}
    body.update(change)
    response = client_as("ADMIN").post("/api/v1/transactions", json=body)
    assert response.status_code == status, response.text
    assert fragment in response.text


def test_ingest_rejects_blocked_card_and_beneficiary(trained, seeded_db, client_as) -> None:  # type: ignore[no-untyped-def]
    customer, card, merchant = _customer_with_card(seeded_db)
    ben = next(b for b in seeded_db.beneficiaries if b["customer_id"] == customer["id"])
    session = get_session_factory()()
    try:
        session.get(Card, card["id"]).status = CardStatus.BLOCKED
        session.get(Beneficiary, ben["id"]).is_blocked = True
        session.commit()
        now = datetime.now(UTC) - timedelta(minutes=1)
        r1 = client_as("ADMIN").post("/api/v1/transactions", json=_purchase(customer, card, merchant, now))
        transfer = {"customer_id": customer["id"], "account_id": card["account_id"], "beneficiary_id": ben["id"],
                    "transaction_type": "TRANSFER", "channel": "MOBILE", "amount": "100.00",
                    "occurred_at": now.isoformat(), "country": customer["home_country"], "city": customer["home_city"]}
        r2 = client_as("ADMIN").post("/api/v1/transactions", json=transfer)
        assert r1.status_code == 400 and "card is BLOCKED" in r1.text
        assert r2.status_code == 400 and "beneficiary is blocked" in r2.text
    finally:
        session.get(Card, card["id"]).status = CardStatus.ACTIVE
        session.get(Beneficiary, ben["id"]).is_blocked = False
        session.commit()
        session.close()


def test_ingest_requires_ingest_permission(trained, seeded_db, client, client_as) -> None:  # type: ignore[no-untyped-def]
    customer, card, merchant = _customer_with_card(seeded_db)
    body = _purchase(customer, card, merchant, datetime.now(UTC) - timedelta(minutes=1))
    assert client.post("/api/v1/transactions", json=body).status_code == 401
    for role in ("FRAUD_ANALYST", "INVESTIGATOR", "READ_ONLY"):
        assert client_as(role).post("/api/v1/transactions", json=body).status_code == 403


# --------------------------------------------------------- configuration and models
def test_risk_config_versioning(trained, client_as) -> None:  # type: ignore[no-untyped-def]
    analyst, admin = client_as("FRAUD_ANALYST"), client_as("ADMIN")
    current = analyst.get("/api/v1/risk/config").json()
    new_config = {**current["config"], "rules": {"R03_VELOCITY": {"enabled": True, "points": 30,
                                                                  "params": {"max_per_hour": 4}}}}
    assert analyst.put("/api/v1/risk/config", json={"config": new_config, "comment": "tune"}).status_code == 403
    updated = admin.put("/api/v1/risk/config", json={"config": new_config, "comment": "Tune velocity rule"})
    assert updated.status_code == 200 and updated.json()["version"] == current["version"] + 1
    rules = {r["code"]: r for r in analyst.get("/api/v1/risk/rules").json()}
    assert rules["R03_VELOCITY"]["points"] == 30 and rules["R03_VELOCITY"]["params"]["max_per_hour"] == 4
    history = analyst.get("/api/v1/risk/config/history").json()
    assert [h["version"] for h in history][:2] == [current["version"] + 1, current["version"]]

    bad = {**current["config"], "thresholds": {"medium": 70, "high": 60, "critical": 80}}
    assert admin.put("/api/v1/risk/config", json={"config": bad, "comment": "broken"}).status_code == 422
    assert admin.put("/api/v1/risk/config", json={"config": {**current["config"], "rules": {"R00_FAKE": {}}},
                                                  "comment": "broken"}).status_code == 422
    restore = admin.put("/api/v1/risk/config", json={"config": current["config"], "comment": "Restore defaults"})
    assert restore.status_code == 200

    session = get_session_factory()()
    try:
        audits = session.scalars(select(AuditLog).where(AuditLog.action == "RISK_CONFIG_UPDATED")).all()
        assert len(audits) >= 2
    finally:
        session.close()


def test_model_endpoints_rbac(trained, client, client_as) -> None:  # type: ignore[no-untyped-def]
    models = client_as("FRAUD_ANALYST").get("/api/v1/risk/models").json()
    assert models and models[0]["is_active"] and "holdout" in models[0]["metrics"]
    for path in ("/api/v1/risk/models/train", "/api/v1/risk/rescore"):
        assert client.post(path).status_code == 401
        assert client_as("FRAUD_ANALYST").post(path).status_code == 403


def test_admin_can_rescore_via_api(trained, client_as) -> None:  # type: ignore[no-untyped-def]
    body = client_as("ADMIN").post("/api/v1/risk/rescore").json()
    assert body["scored"] > 0 and body["model_version"] == trained["version"]
    assert Counter(body["by_category"]).total() == body["scored"]


# ------------------------------------------------------------------- races
def test_default_config_creation_race_is_handled(trained, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Another process committed version 1 after we looked: we must reuse it, not crash."""
    session, service = service_session()
    try:
        real = service.data.latest_settings
        calls = {"n": 0}

        def stale_then_real():  # type: ignore[no-untyped-def]
            calls["n"] += 1
            return None if calls["n"] == 1 else real()

        monkeypatch.setattr(service.data, "latest_settings", stale_then_real)
        version, config = service.active_config()
        assert version >= 1 and isinstance(config.alert_threshold, float | int)
        assert calls["n"] == 2  # re-read after the unique-constraint conflict
        session.rollback()
    finally:
        session.close()


def test_concurrent_config_update_returns_conflict(trained, monkeypatch, role_users) -> None:  # type: ignore[no-untyped-def]
    from ml.config import RiskConfig
    from security.principal import Principal
    from services.errors import ConflictError

    session, service = service_session()
    try:
        taken, _ = service.active_config()
        monkeypatch.setattr(service.data, "next_settings_version", lambda: taken)  # someone else used it
        admin = Principal(role_users["ADMIN"]["id"], "admin", frozenset({"ADMIN"}), frozenset({"rules:manage"}))
        with pytest.raises(ConflictError):
            service.update_config(admin, RiskConfig(), "racing update")
        session.rollback()
    finally:
        session.close()
