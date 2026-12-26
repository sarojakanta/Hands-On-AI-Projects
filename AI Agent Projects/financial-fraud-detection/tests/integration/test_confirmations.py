"""Customer confirmations (simulation): automatic hold, in-app simulator answers, analyst release/keep."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.config import Environment, get_settings
from database.session import get_session_factory
from models.banking import Account, Card, Customer, Transaction
from models.enums import AccountStatus, CardStatus, RiskCategory
from models.fraud import ApprovalRequest, CustomerChallenge, FraudAlert, Investigation
from models.system import AuditLog
from services.confirmation_service import ConfirmationService

pytestmark = pytest.mark.integration

_used: set[str] = set()


@pytest.fixture(scope="module", autouse=True)
def _cleanup(seeded_db):  # type: ignore[no-untyped-def]
    """The test database is shared by the session: remove what these tests ingest and undo card blocks,
    so seed counts and detection-quality checks in other modules are unaffected."""
    s = get_session_factory()()
    try:
        before = set(s.scalars(select(Transaction.id)))
    finally:
        s.close()
    yield
    s = get_session_factory()()
    try:
        new = [t for t in s.scalars(select(Transaction.id)) if t not in before]
        alerts = list(s.scalars(select(FraudAlert).where(FraudAlert.transaction_id.in_(new))))
        invs = list(s.scalars(select(Investigation).where(Investigation.alert_id.in_([a.id for a in alerts]))))
        for a in s.scalars(select(ApprovalRequest).where(
                (ApprovalRequest.investigation_id.in_([i.id for i in invs]))
                | (ApprovalRequest.target_entity_id.in_(new)))):
            s.delete(a)
        for obj in [*s.scalars(select(CustomerChallenge).where(CustomerChallenge.transaction_id.in_(new))),
                    *invs, *alerts]:
            s.delete(obj)
        s.flush()
        for t in new:
            s.delete(s.get(Transaction, t))
        for card_id in _used:
            s.get(Card, card_id).status = CardStatus.ACTIVE
        s.commit()
    finally:
        s.close()


def _fresh_card(seeded_db):  # type: ignore[no-untyped-def]
    """An active debit card not used by other ingestion tests (the NO path blocks it)."""
    debit = [c["id"] for c in seeded_db.cards if c["card_type"].value == "DEBIT"]
    reserved = {debit[0], debit[-1], *_used}
    s = get_session_factory()()
    try:
        for card_id in debit:
            card = s.get(Card, card_id)
            account = s.get(Account, card.account_id)
            if card_id in reserved or card.status != CardStatus.ACTIVE or account.status != AccountStatus.ACTIVE:
                continue
            _used.add(card_id)
            customer = s.get(Customer, card.customer_id)
            return {"card_id": card.id, "account_id": account.id, "customer_id": customer.id,
                    "currency": account.currency, "country": customer.home_country, "city": customer.home_city}
    finally:
        s.close()
    raise AssertionError("no free card")


def _merchant(seeded_db):  # type: ignore[no-untyped-def]
    return next(m for m in seeded_db.merchants if not m["is_high_risk"])["id"]


def _post(admin, c, merchant, minutes_ago, **extra):  # type: ignore[no-untyped-def]
    body = {"customer_id": c["customer_id"], "account_id": c["account_id"], "card_id": c["card_id"],
            "merchant_id": merchant, "transaction_type": "CARD_PURCHASE", "channel": "POS", "currency": c["currency"],
            "amount": "40.00", "occurred_at": (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat(),
            "country": c["country"], "city": c["city"], "latitude": 40.71, "longitude": -74.0} | extra
    r = admin.post("/api/v1/transactions", json=body)
    assert r.status_code == 201, r.text
    return r.json()


_FAR = {"amount": "950.00", "country": "ZZ", "city": "Faraway", "latitude": -33.9, "longitude": 151.2}


@pytest.fixture
def held(seeded_db, trained, client_as, monkeypatch):  # type: ignore[no-untyped-def]
    """Factory: ingest a home purchase, then a far-away one that is held (hold forced for any category)."""
    admin = client_as("ADMIN")

    def make(card=None, minutes_ago=10):  # type: ignore[no-untyped-def]
        c = card or _fresh_card(seeded_db)
        merchant = _merchant(seeded_db)
        _post(admin, c, merchant, minutes_ago + 20)
        with monkeypatch.context() as m:
            m.setattr(ConfirmationService, "should_hold", lambda self, category: True)
            far = _post(admin, c, merchant, minutes_ago, **_FAR)
        assert far["status"] == "HELD" and far["challenge_id"] and far["alert_id"], far
        return far | {"card": c}

    return make


def _db():  # type: ignore[no-untyped-def]
    return get_session_factory()()


# ---------------------------------------------------------------- threshold
def test_hold_threshold_setting() -> None:
    def svc(level: str) -> ConfirmationService:
        return ConfirmationService(None, get_settings().model_copy(update={"auto_hold_min_category": level}), None)  # type: ignore[arg-type]

    default = svc("CRITICAL")
    assert default.should_hold(RiskCategory.CRITICAL) and default.should_hold("CRITICAL")
    assert not default.should_hold(RiskCategory.HIGH) and not default.should_hold(None)
    assert svc("HIGH").should_hold(RiskCategory.HIGH) and not svc("HIGH").should_hold(RiskCategory.MEDIUM)
    assert not svc("OFF").should_hold(RiskCategory.CRITICAL)
    assert get_settings().auto_hold_min_category == "CRITICAL" and get_settings().challenge_expiry_minutes == 15


def test_ingestion_holds_only_critical(seeded_db, trained, client_as) -> None:  # type: ignore[no-untyped-def]
    """Real threshold, no patching: held exactly when the new transaction scores CRITICAL."""
    admin, c, merchant = client_as("ADMIN"), _fresh_card(seeded_db), _merchant(seeded_db)
    home = _post(admin, c, merchant, 40)
    far = _post(admin, c, merchant, 20, **_FAR)
    for r in (home, far):
        critical = r["assessment"]["category"] == "CRITICAL"
        assert (r["status"] == "HELD") == critical, r
        assert bool(r["challenge_id"]) == critical


def test_hold_creates_pending_challenge(held, client_as) -> None:  # type: ignore[no-untyped-def]
    far = held()
    analyst = client_as("FRAUD_ANALYST")
    item = analyst.get(f"/api/v1/confirmations/{far['challenge_id']}").json()
    assert item["status"] == "PENDING" and item["transaction_status"] == "HELD" and item["can_answer"]
    assert item["message"].startswith("Was this you?") and "950.00" in item["message"]
    assert item["channel"] == "IN_APP" and item["simulated"] is True
    page = analyst.get("/api/v1/confirmations", params={"status": "PENDING"}).json()
    assert far["challenge_id"] in [i["id"] for i in page["items"]] and page["counts"]["PENDING"] >= 1
    assert analyst.get("/api/v1/transactions", params={"status": "HELD"}).json()["total"] >= 1
    s = _db()
    try:
        ch = s.get(CustomerChallenge, far["challenge_id"])
        assert 14 <= (ch.expires_at - ch.created_at).total_seconds() / 60 <= 15.1
        actions = set(s.scalars(select(AuditLog.action).where(AuditLog.entity_id.in_([far["transaction_id"], ch.id]))))
        assert {"TRANSACTION_HELD", "CUSTOMER_CHALLENGE_SENT", "TRANSACTION_INGESTED"} <= actions
    finally:
        s.close()


# ---------------------------------------------------------------- customer answers
def test_yes_releases_and_dismisses_alert(held, client_as) -> None:  # type: ignore[no-untyped-def]
    far = held()
    admin, analyst = client_as("ADMIN"), client_as("FRAUD_ANALYST")
    inbox = admin.get("/api/v1/simulator/inbox", params={"customer_id": far["card"]["customer_id"]}).json()
    assert far["challenge_id"] in [i["id"] for i in inbox["items"]]
    done = admin.post(f"/api/v1/simulator/confirmations/{far['challenge_id']}/answer", json={"answer": "YES"})
    assert done.status_code == 200, done.text
    body = done.json()
    assert body["status"] == "CONFIRMED" and body["transaction_status"] == "FLAGGED"
    assert body["alert_status"] == "DISMISSED" and not body["can_answer"] and not body["can_resolve"]
    # Single use.
    again = admin.post(f"/api/v1/simulator/confirmations/{far['challenge_id']}/answer", json={"answer": "NO"})
    assert again.status_code == 409
    assert analyst.post(f"/api/v1/confirmations/{far['challenge_id']}/resolve",
                        json={"decision": "KEEP", "comment": "too late now"}).status_code == 409
    s = _db()
    try:
        assert s.get(Card, far["card"]["card_id"]).status == CardStatus.ACTIVE
        assert s.scalar(select(AuditLog).where(AuditLog.action == "CUSTOMER_CONFIRMED_GENUINE",
                                               AuditLog.entity_id == far["challenge_id"]))
    finally:
        s.close()


def test_no_freezes_blocks_card_and_opens_case(held, client_as) -> None:  # type: ignore[no-untyped-def]
    far = held()
    admin = client_as("ADMIN")
    body = admin.post(f"/api/v1/simulator/confirmations/{far['challenge_id']}/answer", json={"answer": "NO"}).json()
    assert body["status"] == "REJECTED" and body["transaction_status"] == "FROZEN", body
    assert body["alert_status"] == "UNDER_INVESTIGATION" and body["result"]["case_number"].startswith("INV-")
    assert {a["action"]: a["status"] for a in body["result"]["actions"]} == {
        "FREEZE_TRANSACTION": "EXECUTED", "BLOCK_CARD": "EXECUTED"}
    s = _db()
    try:
        assert s.get(Transaction, far["transaction_id"]).status.value == "FROZEN"
        assert s.get(Card, far["card"]["card_id"]).status == CardStatus.BLOCKED
        inv = s.scalar(select(Investigation).where(Investigation.alert_id == far["alert_id"]))
        assert inv is not None and inv.run_status == "PENDING" and "wasn't me" in inv.analyst_notes[-1]["text"]
        approvals = list(s.scalars(select(ApprovalRequest).where(ApprovalRequest.investigation_id == inv.id)))
        assert {a.requested_by for a in approvals} == {f"customer:{far['card']['customer_id']}"}
        assert all(a.status.value == "EXECUTED" and a.decided_by_id is None for a in approvals)
        assert s.scalar(select(AuditLog).where(AuditLog.action == "CUSTOMER_REPORTED_FRAUD",
                                               AuditLog.entity_id == far["challenge_id"]))
    finally:
        s.close()
    # The case shows up for analysts; the customer-authorised actions are in the approval queue.
    analyst = client_as("FRAUD_ANALYST")
    assert analyst.get(f"/api/v1/investigations/{inv.id}").status_code == 200
    queue = analyst.get("/api/v1/approvals", params={"investigation_id": inv.id}).json()
    assert queue["total"] == 2
    assert admin.post(f"/api/v1/simulator/confirmations/{far['challenge_id']}/answer",
                      json={"answer": "YES"}).status_code == 409


# ---------------------------------------------------------------- expiry and analyst decisions
def _expire(challenge_id: str) -> None:
    s = _db()
    try:
        s.get(CustomerChallenge, challenge_id).expires_at = datetime.now(UTC) - timedelta(minutes=1)
        s.commit()
    finally:
        s.close()


def test_expired_stays_held_then_analyst_keeps_or_releases(held, client_as) -> None:  # type: ignore[no-untyped-def]
    first = held()
    second = held(card=first["card"], minutes_ago=5)
    admin, analyst = client_as("ADMIN"), client_as("FRAUD_ANALYST")
    _expire(first["challenge_id"])
    item = analyst.get(f"/api/v1/confirmations/{first['challenge_id']}").json()
    assert item["status"] == "EXPIRED" and item["transaction_status"] == "HELD" and item["can_resolve"]
    assert admin.post(f"/api/v1/simulator/confirmations/{first['challenge_id']}/answer",
                      json={"answer": "YES"}).status_code == 409
    url = f"/api/v1/confirmations/{first['challenge_id']}/resolve"
    assert analyst.post(url, json={"decision": "KEEP", "comment": "no"}).status_code == 422
    kept = analyst.post(url, json={"decision": "KEEP", "comment": "Customer unreachable; keep it"})
    assert kept.status_code == 200, kept.text
    assert kept.json()["status"] == "KEPT" and kept.json()["transaction_status"] == "HELD"
    assert analyst.post(url, json={"decision": "RELEASE", "comment": "changed my mind"}).status_code == 409

    # An analyst may also release before the customer answers.
    released = analyst.post(f"/api/v1/confirmations/{second['challenge_id']}/resolve",
                            json={"decision": "RELEASE", "comment": "Known travel, called the customer"}).json()
    assert released["status"] == "RELEASED" and released["transaction_status"] == "FLAGGED"
    s = _db()
    try:
        actions = set(s.scalars(select(AuditLog.action).where(
            AuditLog.entity_id.in_([first["challenge_id"], second["challenge_id"]]))))
        assert {"CHALLENGE_EXPIRED", "HOLD_KEPT", "HOLD_RELEASED"} <= actions
    finally:
        s.close()


def test_rescore_keeps_held_status(app, held) -> None:  # type: ignore[no-untyped-def]
    from services.risk_service import RiskService

    far = held()
    s = _db()
    try:
        RiskService(s, get_settings(), app.state.model_registry).score_transaction(far["transaction_id"])
        s.commit()
        assert s.get(Transaction, far["transaction_id"]).status.value == "HELD"
        assert s.get(FraudAlert, far["alert_id"]) is not None
    finally:
        s.close()


# ---------------------------------------------------------------- access control
def test_access_control(held, client, client_as, app) -> None:  # type: ignore[no-untyped-def]
    from api.deps import get_app_settings

    far = held()
    cid = far["challenge_id"]
    answer = f"/api/v1/simulator/confirmations/{cid}/answer"
    resolve = f"/api/v1/confirmations/{cid}/resolve"
    for path in ("/api/v1/confirmations", f"/api/v1/confirmations/{cid}", "/api/v1/simulator/inbox"):
        assert client.get(path).status_code == 401
    assert client.post(answer, json={"answer": "YES"}).status_code == 401
    assert client_as("READ_ONLY").get("/api/v1/confirmations").status_code == 403
    assert client_as("INVESTIGATOR").post(resolve, json={"decision": "RELEASE",
                                                         "comment": "not mine"}).status_code == 403
    for role in ("FRAUD_ANALYST", "INVESTIGATOR", "READ_ONLY"):
        assert client_as(role).post(answer, json={"answer": "YES"}).status_code == 403
        assert client_as(role).get("/api/v1/simulator/inbox").status_code == 403
    admin = client_as("ADMIN")
    assert admin.post(answer, json={"answer": "MAYBE"}).status_code == 422
    assert admin.get("/api/v1/confirmations/not-a-uuid").status_code == 422

    production = get_settings().model_copy(update={"environment": Environment.PRODUCTION})
    app.dependency_overrides[get_app_settings] = lambda: production
    try:
        assert admin.get("/api/v1/simulator/inbox").status_code == 404
        assert admin.post(answer, json={"answer": "YES"}).status_code == 404
        assert admin.get("/api/v1/confirmations").status_code == 200
    finally:
        app.dependency_overrides.pop(get_app_settings, None)
    assert admin.get(f"/api/v1/confirmations/{cid}").json()["status"] == "PENDING"


def test_hold_existing_applies_to_open_critical_alerts_only(seeded_db, trained, client_as, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Backfill (CLI hold-critical): open CRITICAL alerts are held once; worked cases are left alone."""
    from security.policy_engine import build_default_engine

    admin, c, merchant = client_as("ADMIN"), _fresh_card(seeded_db), _merchant(seeded_db)
    monkeypatch.setattr(ConfirmationService, "should_hold", lambda self, category: False)  # scored "before"
    _post(admin, c, merchant, 40)
    old = _post(admin, c, merchant, 20, **_FAR)
    other = _post(admin, c, merchant, 10, **_FAR | {"amount": "990.00"})
    monkeypatch.undo()
    assert old["status"] == "FLAGGED" and old["alert_id"] and other["alert_id"]
    s = _db()
    try:
        for t in (old, other):  # make both CRITICAL; give the second one a case already
            s.get(Transaction, t["transaction_id"]).risk_category = RiskCategory.CRITICAL
            s.get(FraudAlert, t["alert_id"]).risk_category = RiskCategory.CRITICAL
        s.add(Investigation(case_number="INV-TEST-HOLD", alert_id=other["alert_id"], summary="", report={},
                            state={}, analyst_notes=[], run_status="PENDING", run_count=0))
        s.commit()
        before = {ch for ch in s.scalars(select(CustomerChallenge.id))}
        svc = ConfirmationService(s, get_settings(), build_default_engine())
        preview = svc.hold_existing(dry_run=True)
        assert preview["held"] == 0 and preview["eligible"] >= 1
        first = svc.hold_existing(expiry_minutes=1440)
        s.commit()
        assert first["held"] == first["eligible"] == preview["eligible"]
        assert s.get(Transaction, old["transaction_id"]).status.value == "HELD"
        assert s.get(Transaction, other["transaction_id"]).status.value == "FLAGGED"  # has a case: untouched
        ch = s.scalar(select(CustomerChallenge).where(CustomerChallenge.transaction_id == old["transaction_id"]))
        assert ch.status.value == "PENDING" and (ch.expires_at - ch.created_at).total_seconds() > 23 * 3600
        assert svc.hold_existing()["held"] == 0  # idempotent
        # Undo for the shared test database: seeded CRITICAL alerts go back to FLAGGED without a challenge.
        for extra in s.scalars(select(CustomerChallenge).where(CustomerChallenge.id.not_in(before))):
            txn = s.get(Transaction, extra.transaction_id)
            if txn.status.value == "HELD":
                txn.status = type(txn.status)("FLAGGED")
            s.delete(extra)
        s.commit()
    finally:
        s.close()


def test_open_case_and_hold_stay_consistent(held, client_as) -> None:  # type: ignore[no-untyped-def]
    """Yes while a case is open keeps the alert and notes the case; closing a case settles the hold;
    case and approval pages show the confirmation state."""
    admin, analyst = client_as("ADMIN"), client_as("FRAUD_ANALYST")
    first, second = held(), held(minutes_ago=4)
    s = _db()
    try:
        cases = {}
        for n, t in enumerate((first, second)):
            inv = Investigation(case_number=f"INV-TEST-CC{n}", alert_id=t["alert_id"], summary="", report={},
                                state={}, analyst_notes=[], run_status="COMPLETED", run_count=1)
            s.add(inv)
            s.get(FraudAlert, t["alert_id"]).status = type(s.get(FraudAlert, t["alert_id"]).status)("UNDER_INVESTIGATION")
            s.flush()
            cases[t["transaction_id"]] = inv.id
        s.commit()
    finally:
        s.close()

    # 1. The case page shows the hold while the customer has not answered.
    detail = analyst.get(f"/api/v1/investigations/{cases[first['transaction_id']]}").json()
    assert detail["customer_confirmation"]["waiting"] and detail["customer_confirmation"]["transaction_status"] == "HELD"

    # 2. "Yes" with an open case: payment released, alert left for the analyst, note on the case.
    yes = admin.post(f"/api/v1/simulator/confirmations/{first['challenge_id']}/answer", json={"answer": "YES"}).json()
    assert yes["transaction_status"] == "FLAGGED" and yes["alert_status"] == "UNDER_INVESTIGATION"
    detail = analyst.get(f"/api/v1/investigations/{cases[first['transaction_id']]}").json()
    assert any("Yes, it was me" in n["text"] for n in detail["notes"])
    assert detail["customer_confirmation"]["status"] == "CONFIRMED"

    # 3. Closing a case on a held payment as FALSE_POSITIVE releases the hold (four-eyes close).
    inv_id = cases[second["transaction_id"]]
    close = analyst.post(f"/api/v1/investigations/{inv_id}/close-request",
                         json={"outcome": "FALSE_POSITIVE", "comment": "Customer travel confirmed by phone"})
    assert close.status_code in (200, 201), close.text
    approval = admin.get(f"/api/v1/approvals/{close.json()['id']}").json()
    assert approval["customer_confirmation"]["waiting"]
    done = admin.post(f"/api/v1/approvals/{close.json()['id']}/decision",
                      json={"decision": "APPROVE", "comment": "Agree, genuine travel"}).json()
    assert done["status"] == "EXECUTED", done
    item = analyst.get(f"/api/v1/confirmations/{second['challenge_id']}").json()
    assert item["status"] == "RELEASED" and item["transaction_status"] == "FLAGGED"
    assert admin.post(f"/api/v1/simulator/confirmations/{second['challenge_id']}/answer",
                      json={"answer": "NO"}).status_code == 409
