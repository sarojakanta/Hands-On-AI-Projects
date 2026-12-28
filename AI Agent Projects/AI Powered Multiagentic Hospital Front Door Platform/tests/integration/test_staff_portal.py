"""Staff appointments view (front desk) and per-role capabilities."""
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.models import AuditLog
from app.services.staff_service import capabilities
from tests.conftest import new_session, staff_headers

API = "/api/v1"


def book_via_rest(client, name: str, phone: str, doctor_query: str) -> dict:
    """A real booking through the patient REST API (intake, OTP, hold, confirm)."""
    h = new_session(client)
    assert client.post(f"{API}/patients/intake", headers=h,
                       json={"full_name": name, "phone": phone, "consent": True}).status_code == 200
    code = client.post(f"{API}/patients/verify/request", headers=h).json()["demo_code"]
    assert client.post(f"{API}/patients/verify", headers=h, json={"code": code}).json()["verified"]
    doctor = client.get(f"{API}/doctors", params={"q": doctor_query}).json()[0]
    slot = client.get(f"{API}/doctors/{doctor['id']}/slots", params={"limit": 20}).json()[-1]
    held = client.post(f"{API}/appointments", headers=h, json={"slot_id": slot["id"]}).json()
    return client.post(f"{API}/appointments/{held['id']}/confirm", headers=h).json()


@pytest.fixture(scope="module")
def booking(client):
    return book_via_rest(client, "Portal Tester", "9833300011", "neurology")


def test_capabilities_per_role(client):
    expect = {
        "admin": dict(view_appointments=True, update_tickets=True, view_audit=True, decide_escalated=True),
        "approver": dict(view_appointments=True, update_tickets=False, view_audit=True, decide_escalated=False),
        "support": dict(view_appointments=True, update_tickets=True, view_audit=False, view_insurance=False),
        "insurance_desk": dict(view_appointments=False, view_tickets=False, view_audit=False, view_insurance=True),
    }
    for role, flags in expect.items():
        caps = client.get(f"{API}/staff/me", headers=staff_headers(client, role)).json()["capabilities"]
        assert caps == capabilities(role)
        for flag, value in flags.items():
            assert caps[flag] is value, (role, flag)
    assert capabilities("support")["decide_types"] == ["answer_review"]
    assert capabilities("insurance_desk")["decide_types"] == ["insurance_exception"]
    assert set(capabilities("approver")["decide_types"]) >= {"late_cancellation", "late_reschedule", "insurance_exception"}


@pytest.mark.parametrize("role,status", [("admin", 200), ("approver", 200), ("support", 200), ("insurance_desk", 403)])
def test_appointments_view_role_access(client, booking, role, status):
    r = client.get(f"{API}/staff/appointments", headers=staff_headers(client, role))
    assert r.status_code == status, r.text


def test_appointments_view_requires_staff_token(client):
    assert client.get(f"{API}/staff/appointments").status_code == 401
    assert client.get(f"{API}/staff/appointments", headers=new_session(client)).status_code == 401  # patient token


def test_new_booking_is_visible_with_masked_phone(client, booking):
    r = client.get(f"{API}/staff/appointments", headers=staff_headers(client, "support"),
                   params={"date_to": (date.today() + timedelta(days=30)).isoformat()})
    rows = r.json()
    row = next(x for x in rows if x["reference"] == booking["reference"])
    assert row["patient_name"] == "Portal Tester" and row["status"] == "confirmed"
    assert row["doctor_name"] == booking["doctor_name"] and row["department"] == "Neurology"
    assert row["patient_phone_masked"].endswith("011") and "*" in row["patient_phone_masked"]
    assert "9833300011" not in r.text and "+919833300011" not in r.text  # full number never returned
    assert set(row) >= {"start_time", "room", "visit_type"} and "email" not in row and "patient_id" not in row
    starts = [x["start_time"] for x in rows]
    assert starts == sorted(starts)


def test_filters(client, booking):
    h = staff_headers(client, "approver")
    end = (date.today() + timedelta(days=30)).isoformat()
    by_doc = client.get(f"{API}/staff/appointments", headers=h,
                        params={"doctor_id": booking["doctor_id"], "date_to": end}).json()
    assert by_doc and all(x["doctor_id"] == booking["doctor_id"] for x in by_doc)
    by_dept = client.get(f"{API}/staff/appointments", headers=h, params={"department": "neurology", "date_to": end}).json()
    assert booking["reference"] in {x["reference"] for x in by_dept} and all(x["department"] == "Neurology" for x in by_dept)
    other = client.get(f"{API}/staff/appointments", headers=h, params={"department": "Dermatology", "date_to": end}).json()
    assert booking["reference"] not in {x["reference"] for x in other}
    cancelled = client.get(f"{API}/staff/appointments", headers=h, params={"status": "cancelled", "date_to": end}).json()
    assert all(x["status"] == "cancelled" for x in cancelled)
    day = booking["start_time"][:10]
    one_day = client.get(f"{API}/staff/appointments", headers=h, params={"date_from": day, "date_to": day}).json()
    assert booking["reference"] in {x["reference"] for x in one_day}
    assert all(x["start_time"][:10] == day for x in one_day)
    before = (datetime.fromisoformat(booking["start_time"]).date() - timedelta(days=1)).isoformat()
    if before >= date.today().isoformat():
        earlier = client.get(f"{API}/staff/appointments", headers=h, params={"date_from": before, "date_to": before}).json()
        assert booking["reference"] not in {x["reference"] for x in earlier}


@pytest.mark.parametrize("params,code", [
    ({"date_from": "2027-01-10", "date_to": "2027-01-01"}, "INVALID_DATE_RANGE"),
    ({"date_from": "2027-01-01", "date_to": "2027-06-30"}, "INVALID_DATE_RANGE"),
    ({"status": "deleted"}, "INVALID_STATUS"),
    ({"department": "Astrology"}, "DEPARTMENT_NOT_FOUND"),
])
def test_filter_validation(client, params, code):
    r = client.get(f"{API}/staff/appointments", headers=staff_headers(client, "admin"), params=params)
    assert r.status_code == 422 and r.json()["error"]["code"] == code


def test_every_view_is_audited_without_patient_data(client, db, booking):
    def count():
        db.expire_all()
        return db.scalar(select(func.count(AuditLog.id)).where(AuditLog.action == "staff_viewed_appointments"))

    before = count()
    client.get(f"{API}/staff/appointments", headers=staff_headers(client, "support"), params={"department": "Neurology"})
    assert count() == before + 1
    db.expire_all()
    entry = db.scalars(select(AuditLog).where(AuditLog.action == "staff_viewed_appointments")
                       .order_by(AuditLog.id.desc())).first()
    assert entry.actor_type == "staff" and entry.actor_id.startswith("staff:")
    assert '"department": "Neurology"' in entry.details_json and '"rows":' in entry.details_json
    assert "Portal Tester" not in entry.details_json and "9833300011" not in entry.details_json
    denied_before = db.scalar(select(func.count(AuditLog.id)).where(AuditLog.action == "staff_permission_denied"))
    client.get(f"{API}/staff/appointments", headers=staff_headers(client, "insurance_desk"))
    db.expire_all()
    assert db.scalar(select(func.count(AuditLog.id)).where(AuditLog.action == "staff_permission_denied")) == denied_before + 1
