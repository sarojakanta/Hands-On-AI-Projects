"""Side-panel summary: role-filtered aggregate counts, no patient details."""
import json

import pytest

from tests.conftest import staff_headers

EXPECTED_GROUPS = {
    "admin": {"approvals", "appointments", "tickets", "insurance", "activity"},
    "approver": {"approvals", "appointments", "tickets", "insurance", "activity"},
    "support": {"approvals", "appointments", "tickets"},
    "insurance_desk": {"approvals", "insurance"},
}


@pytest.mark.parametrize("role", list(EXPECTED_GROUPS))
def test_summary_groups_follow_role_permissions(client, role):
    r = client.get("/api/v1/staff/summary", headers=staff_headers(client, role))
    assert r.status_code == 200
    body = r.json()
    groups = {k for k in body if k not in ("generated_at", "role")}
    assert groups == EXPECTED_GROUPS[role] and body["role"] == role
    for g in groups:
        for key, value in body[g].items():
            assert value is None or isinstance(value, (int, str)), (g, key, value)


def test_summary_counts_are_consistent(client):
    body = client.get("/api/v1/staff/summary", headers=staff_headers(client, "admin")).json()
    a = body["appointments"]
    assert 0 <= a["remaining_today"] <= a["today"]  # confirmed-and-still-ahead is a subset of today's bookings
    # Seed data books Ravi's appointments within the next 24 hours.
    assert a["next_7_days"] >= 1
    assert body["approvals"]["my_queue"] == body["approvals"]["pending"] + body["approvals"]["escalated"]
    t = body["tickets"]
    assert 0 <= t["resolved_today"] <= t["resolved_7_days"]


def test_resolved_counts_follow_ticket_resolution(client):
    """Creating and resolving a ticket moves 'created today', 'resolved today' and 'resolved in 7 days' by one."""
    from tests.conftest import new_session

    admin = staff_headers(client, "admin")
    before = client.get("/api/v1/staff/summary", headers=admin).json()["tickets"]
    tk = client.post("/api/v1/support/tickets", headers=new_session(client),
                     json={"subject": "Summary count check", "description": "Please call me", "category": "general"}).json()
    support = staff_headers(client, "support")
    queue = client.get("/api/v1/support/queue", headers=support).json()
    ticket_id = next(t["id"] for t in queue if t["reference"] == tk["reference"])
    assert client.post(f"/api/v1/support/queue/{ticket_id}/resolve", headers=support,
                       json={"note": "Called back"}).status_code == 200
    after = client.get("/api/v1/staff/summary", headers=admin).json()["tickets"]
    assert after["created_today"] == before["created_today"] + 1
    assert after["resolved_today"] == before["resolved_today"] + 1
    assert after["resolved_7_days"] == before["resolved_7_days"] + 1
    assert after["open"] == before["open"]


def test_my_queue_only_counts_types_the_role_can_decide(client):
    support = client.get("/api/v1/staff/summary", headers=staff_headers(client, "support")).json()["approvals"]
    assert support["my_queue"] <= support["answer_reviews"]
    desk = client.get("/api/v1/staff/summary", headers=staff_headers(client, "insurance_desk")).json()["approvals"]
    assert desk["my_queue"] <= desk["insurance"]


def test_summary_has_no_patient_details(client):
    text = json.dumps(client.get("/api/v1/staff/summary", headers=staff_headers(client, "admin")).json())
    for needle in ("+91", "Ravi", "Meera", "APT-", "SUP-", "@"):
        assert needle not in text


def test_summary_requires_staff(client):
    assert client.get("/api/v1/staff/summary").status_code == 401
