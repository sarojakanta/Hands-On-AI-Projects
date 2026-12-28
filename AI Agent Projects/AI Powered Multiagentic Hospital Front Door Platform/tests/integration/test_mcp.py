"""Phase 3: real MCP client/server communication over stdio, discovery, permissions, structured errors."""
import asyncio
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core.clock import now
from app.mcp.client import MCPClient, mint_token
from app.models import Appointment, AuditLog, Doctor, Patient
from app.security.authentication import create_token
from app.security.authorization import Principal

PUBLIC = Principal(session_id="s-public", role="anonymous")


def P(agent: str, **kw) -> Principal:
    return Principal(session_id=kw.pop("session_id", "s-test"), agent=agent, **kw)


def patient_principal(db, name: str, agent: str = "appointment") -> Principal:
    """Demo family members share one mobile number, so they are looked up by name."""
    pid = db.scalar(select(Patient.id).where(Patient.full_name == name, Patient.is_synthetic.is_(True)))
    return Principal(session_id=f"s-{name.split()[0].lower()}", agent=agent, role="patient", patient_id=pid)


@pytest_asyncio.fixture(scope="session")
async def mcp():
    client = MCPClient(servers=["hospital", "appointment"])
    await client.start()
    yield client
    await client.aclose()


async def test_servers_are_discovered_over_mcp(mcp):
    hospital = {t.name for t in mcp.list_tools("hospital")}
    appointment = {t.name for t in mcp.list_tools("appointment")}
    assert hospital == {"search_hospital_faq", "search_hospital_policy", "get_department_information",
                        "get_hospital_hours", "get_hospital_location", "get_knowledge_base_stats",
                        "add_knowledge_document", "remove_knowledge_document", "rebuild_knowledge_base"}
    assert appointment == {"search_doctors", "get_doctor_details", "get_available_slots", "create_appointment_request",
                           "confirm_appointment", "get_patient_appointments", "cancel_appointment",
                           "reschedule_appointment"}
    schema = mcp.tools["cancel_appointment"].input_schema
    assert "auth_token" in schema["properties"] and "appointment_id" in schema["properties"]
    assert "patient_id" not in schema["properties"]  # identity is never a tool argument


async def test_hospital_search_via_mcp(mcp):
    res = await mcp.call_tool("search_hospital_faq", {"query": "What departments are available?"},
                              P("hospital_rag", role="anonymous"))
    assert res.ok
    assert res.data["sufficient"] and "departments.md" in res.data["chunks"][0]["source"]
    pol = await mcp.call_tool("search_hospital_policy", {"query": "cancellation within 24 hours"}, P("hospital_rag"))
    assert pol.ok and all(c["doc_type"] == "policy" for c in pol.data["chunks"])


async def test_hospital_info_tools(mcp):
    assert (await mcp.call_tool("get_hospital_hours", {}, P("hospital_rag"))).data["hours"]["Emergency"]
    assert "Lakeview" in (await mcp.call_tool("get_hospital_location", {}, P("hospital_rag"))).data["address"]
    dept = await mcp.call_tool("get_department_information", {"department_name": "cardiology"}, P("hospital_rag"))
    assert dept.data["departments"][0]["name"] == "Cardiology"
    missing = await mcp.call_tool("get_department_information", {"department_name": "Astrology"}, P("hospital_rag"))
    assert not missing.ok and missing.code == "DEPARTMENT_NOT_FOUND"


async def test_doctor_search_and_slots_are_public(mcp):
    res = await mcp.call_tool("search_doctors", {"query": "I want to consult a cardiologist"}, P("appointment"))
    assert res.ok
    names = {d["full_name"] for d in res.data["doctors"]}
    assert names == {"Dr. Anika Rao", "Dr. Vikram Sethi"}
    doc_id = res.data["doctors"][0]["id"]
    slots = await mcp.call_tool("get_available_slots", {"doctor_id": doc_id, "limit": 3}, P("appointment"))
    assert slots.ok and 0 < len(slots.data["slots"]) <= 3
    detail = await mcp.call_tool("get_doctor_details", {"doctor_id": doc_id}, P("appointment"))
    assert detail.data["doctor"]["id"] == doc_id


async def test_agent_cannot_call_tools_outside_its_allowlist(mcp):
    res = await mcp.call_tool("search_doctors", {"query": "heart"}, P("hospital_rag"))
    assert not res.ok and res.code == "TOOL_FORBIDDEN"
    res = await mcp.call_tool("search_hospital_faq", {"query": "visiting hours"}, P("appointment"))
    assert res.code == "TOOL_FORBIDDEN"


async def test_booking_tools_require_verified_patient(mcp):
    res = await mcp.call_tool("create_appointment_request", {"slot_id": 1}, P("appointment", role="anonymous"))
    assert not res.ok and res.code in ("TOOL_FORBIDDEN", "VERIFICATION_REQUIRED")


async def test_server_enforces_auth_even_if_client_is_bypassed(mcp):
    """Call the server session directly with bad tokens: the server itself must reject them."""
    session = mcp._conns["appointment"].session
    expired = create_token("mcp", "x", timedelta(seconds=-5), {"tool": "search_doctors", "agent": "appointment", "role": "anonymous"})
    wrong_tool = mint_token(P("appointment"), "get_doctor_details")
    forged_role = mint_token(P("hospital_rag"), "search_doctors")  # agent not allowed
    no_patient = mint_token(P("appointment", role="patient"), "create_appointment_request")  # patient role but no id
    for token, expected in [("", "TOKEN_INVALID"), ("garbage", "TOKEN_INVALID"), (expired, "TOKEN_EXPIRED"),
                            (wrong_tool, "TOKEN_INVALID"), (forged_role, "TOOL_FORBIDDEN")]:
        res = await session.call_tool("search_doctors", {"query": "heart", "auth_token": token})
        body = res.structuredContent
        assert body["ok"] is False and body["error"]["code"] == expected, (expected, body)
    res = await session.call_tool("create_appointment_request", {"slot_id": 1, "auth_token": no_patient})
    assert res.structuredContent["error"]["code"] == "VERIFICATION_REQUIRED"


async def test_input_validation_is_structured(mcp):
    res = await mcp.call_tool("search_doctors", {"query": "heart", "limit": 500}, P("appointment"))
    assert not res.ok and res.code == "VALIDATION_FAILED"
    res = await mcp.call_tool("get_doctor_details", {"doctor_id": 999999}, P("appointment"))
    assert res.code == "DOCTOR_NOT_FOUND"


async def _slots(mcp, doctor_name, db, n=4):
    doc = db.scalar(select(Doctor).where(Doctor.full_name == doctor_name))
    res = await mcp.call_tool("get_available_slots", {"doctor_id": doc.id, "limit": 40, "date_from":
                                                      (now() + timedelta(days=3)).isoformat()}, P("appointment"))
    return res.data["slots"][:n]


async def test_hold_confirm_list_cancel_roundtrip(mcp, db):
    ravi = patient_principal(db, "Ravi Kumar")
    slot = (await _slots(mcp, "Dr. Priya Menon", db))[0]
    held = await mcp.call_tool("create_appointment_request", {"slot_id": slot["id"]}, ravi)
    assert held.ok and held.data["appointment"]["status"] == "held"
    appt_id = held.data["appointment"]["id"]
    conf = await mcp.call_tool("confirm_appointment", {"appointment_id": appt_id}, ravi)
    assert conf.data["appointment"]["status"] == "confirmed"
    mine = await mcp.call_tool("get_patient_appointments", {}, ravi)
    assert appt_id in [a["id"] for a in mine.data["appointments"]]
    gone = await mcp.call_tool("cancel_appointment", {"appointment_id": appt_id, "reason": "plans changed"}, ravi)
    assert gone.ok and gone.data["appointment"]["status"] == "cancelled"
    db.expire_all()
    row = db.get(Appointment, appt_id)
    assert row.status == "cancelled"
    # slot is bookable again
    again = await mcp.call_tool("create_appointment_request", {"slot_id": slot["id"]}, patient_principal(db, "Sanjay Patel"))
    assert again.ok
    await mcp.call_tool("cancel_appointment", {"appointment_id": again.data["appointment"]["id"]},
                        patient_principal(db, "Sanjay Patel"))


async def test_cross_patient_access_is_denied_and_audited(mcp, db):
    ravi, meera = patient_principal(db, "Ravi Kumar"), patient_principal(db, "Meera Iyer")
    ravi_appt = (await mcp.call_tool("get_patient_appointments", {}, ravi)).data["appointments"][0]
    before = db.query(AuditLog).filter(AuditLog.action == "cross_patient_access_denied").count()
    res = await mcp.call_tool("cancel_appointment", {"appointment_id": ravi_appt["id"]}, meera)
    assert not res.ok and res.code == "FORBIDDEN"
    assert "Ravi" not in str(res.error) and ravi_appt["reference"] not in str(res.error)
    db.expire_all()
    assert db.query(AuditLog).filter(AuditLog.action == "cross_patient_access_denied").count() == before + 1
    assert db.get(Appointment, ravi_appt["id"]).status == "confirmed"
    # listing returns only own appointments
    meera_list = (await mcp.call_tool("get_patient_appointments", {}, meera)).data["appointments"]
    assert ravi_appt["id"] not in [a["id"] for a in meera_list]


async def test_late_cancellation_requires_staff_approval(mcp, db):
    ravi = patient_principal(db, "Ravi Kumar")
    appts = (await mcp.call_tool("get_patient_appointments", {}, ravi)).data["appointments"]
    soon = next(a for a in appts if not a["free_change_allowed"])
    res = await mcp.call_tool("cancel_appointment", {"appointment_id": soon["id"]}, ravi)
    assert not res.ok and res.code == "APPROVAL_REQUIRED"
    assert res.error["details"]["approval_type"] == "late_cancellation"
    forged = await mcp.call_tool("cancel_appointment", {"appointment_id": soon["id"], "approval_id": 99999}, ravi)
    assert forged.code == "APPROVAL_INVALID"
    db.expire_all()
    assert db.get(Appointment, soon["id"]).status == "confirmed"


async def test_concurrent_booking_of_one_slot_has_single_winner(mcp, db):
    """Two patients race for the same slot through MCP; the database guarantees one winner."""
    slot = (await _slots(mcp, "Dr. Priya Menon", db, n=8))[5]
    a, b = patient_principal(db, "Meera Iyer"), patient_principal(db, "Sanjay Patel")
    r1, r2 = await asyncio.gather(
        mcp.call_tool("create_appointment_request", {"slot_id": slot["id"]}, a),
        mcp.call_tool("create_appointment_request", {"slot_id": slot["id"]}, b))
    assert sorted([r1.ok, r2.ok]) == [False, True]
    loser = r1 if not r1.ok else r2
    assert loser.code == "SLOT_UNAVAILABLE"
    winner, who = (r1, a) if r1.ok else (r2, b)
    await mcp.call_tool("cancel_appointment", {"appointment_id": winner.data["appointment"]["id"]}, who)
