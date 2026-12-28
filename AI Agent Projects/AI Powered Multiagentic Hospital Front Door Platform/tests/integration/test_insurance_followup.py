"""Scenario 5 (insurance) and follow-up/reminder flows end to end."""
from sqlalchemy import func, select

from app.models import InsuranceVerificationRequest, Notification
from tests.conftest import DEMO_PHONE, new_session, staff_headers
from tests.integration.test_chat_flows import API, chat, verify_in_chat


def test_public_insurance_information(client):
    providers = client.get(f"{API}/insurance/providers").json()
    assert {p["code"] for p in providers} == {"ASH", "BLF", "SUN", "CPT"}
    r = chat(client, new_session(client), "What documents do I need for Sunrise Mutual insurance?")
    assert r["agent"] == "insurance" and "Claim form" in r["reply"]
    r = chat(client, new_session(client), "Which insurance companies do you accept for cashless?")
    assert r["agent"] == "insurance" and "reimbursement only" in r["reply"]


def _start_check(client):
    h = new_session(client)
    r = chat(client, h, "Can you check my insurance eligibility?")
    conv = r["conversation_id"]
    assert r["agent_trace"][-1] == "patient_intake"  # verification first
    r = verify_in_chat(client, h, conv, "Meera Iyer", DEMO_PHONE)
    assert r["agent_trace"][-1] == "insurance" and "insurance_form" in r["ui"]
    return h, conv


def test_scenario5_eligible_with_missing_documents(client, db):
    h, conv = _start_check(client)
    r = chat(client, h, "BlueLeaf, member id BLF123456782", conv=conv)
    assert any(c["tool"] == "check_insurance_eligibility" and c["ok"] for c in r["tool_calls"])
    assert "**active**" in r["reply"] and "eligibility only" in r["reply"]
    assert "approved" not in r["reply"].lower()  # never claims an approval
    assert "Referral letter" in r["reply"]  # missing document identified
    result = r["ui"]["insurance_result"]
    assert result["status"] == "documents_missing" and result["member_id_masked"] == "****6782"
    db.expire_all()
    row = db.scalar(select(InsuranceVerificationRequest).where(InsuranceVerificationRequest.reference == result["reference"]))
    assert row.member_id_last4 == "6782" and "BLF123456782" not in (row.member_id_hash or "")


def test_scenario5_not_eligible(client):
    h, conv = _start_check(client)
    r = chat(client, h, action={"type": "insurance_check", "provider": "ASH", "member_id": "ASH55500016"}, conv=conv)
    assert "not active" in r["reply"] and r["ui"]["insurance_result"]["status"] == "not_eligible"


def test_scenario5_uncertain_case_goes_to_insurance_desk(client, db):
    h, conv = _start_check(client)
    r = chat(client, h, action={"type": "insurance_check", "provider": "CarePlus TPA", "member_id": "CPT77700018"}, conv=conv)
    assert r["status"] == "awaiting_approval" and r["approval"]["type"] == "insurance_exception"
    approval_id = r["approval"]["id"]
    desk = staff_headers(client, "insurance_desk")
    queue = client.get(f"{API}/approvals", params={"type": "insurance_exception", "status": "pending"}, headers=desk).json()
    assert any(a["id"] == approval_id for a in queue)
    assert client.get(f"{API}/insurance/requests", params={"status": "staff_review"}, headers=desk).status_code == 200
    d = client.post(f"{API}/approvals/{approval_id}/decision", headers=desk,
                    json={"decision": "approve", "reason": "Confirmed with CarePlus by phone"})
    assert d.status_code == 200, d.text
    assert d.json()["resume"]["result"]["executed"] is True
    db.expire_all()
    req = db.scalar(select(InsuranceVerificationRequest).where(InsuranceVerificationRequest.approval_id == approval_id))
    assert req.status == "staff_verified"
    msgs = client.get(f"{API}/conversations/{conv}/messages", headers=h).json()
    assert "insurance desk" in msgs[-1]["content"] and "verified" in msgs[-1]["content"]


def test_insurer_timeout_is_routed_to_staff(client):
    h, conv = _start_check(client)
    r = chat(client, h, action={"type": "insurance_check", "provider": "BLF", "member_id": "BLF99900019"}, conv=conv)
    assert r["status"] == "awaiting_approval" and "insurance desk" in r["reply"]


def test_reminders_chat_and_batch_job(client, db):
    admin, approver = staff_headers(client, "admin"), staff_headers(client, "approver")
    assert client.post(f"{API}/notifications/reminders/run", headers=approver).status_code == 403
    first = client.post(f"{API}/notifications/reminders/run", headers=admin).json()
    assert first["due"] >= 1 and first["sent"] == first["due"]
    again = client.post(f"{API}/notifications/reminders/run", headers=admin).json()
    assert again["due"] == 0  # idempotent: no duplicate reminders
    h = new_session(client)
    conv = chat(client, h, "Please send me a reminder for my appointment")["conversation_id"]
    r = verify_in_chat(client, h, conv, "Ravi Kumar", DEMO_PHONE)
    assert r["agent_trace"][-1] == "followup" and "Reminder for" in r["reply"]
    assert all(n["status"] == "sent" for n in r["ui"]["notifications"])
    mine = client.get(f"{API}/notifications", headers=h).json()
    assert any(n["kind"] == "reminder" for n in mine) and all(n["kind"] != "otp" for n in mine)
    db.expire_all()
    otp_bodies = [n.body for n in db.scalars(select(Notification).where(Notification.kind == "otp"))]
    assert otp_bodies and all("******" in b for b in otp_bodies)  # OTP codes never persisted
    assert db.scalar(select(func.count(Notification.id)).where(Notification.status == "failed")) is not None
