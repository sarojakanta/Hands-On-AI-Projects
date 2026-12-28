"""Appointment Agent: doctor search, availability, booking, cancellation, rescheduling.

Booking is a two-step commit: the slot is *held* for the verified patient, the patient reviews the
summary and explicitly confirms, then the appointment is *confirmed*. Late changes become staff
approval requests; the workflow resumes when staff decide (``approval_resolved``).
"""
import re

from app.agents.base import ON_ITS_WAY as _ON_ITS_WAY
from app.agents.base import Agent, failure_text, reply, when
from app.agents.runtime import AgentRuntime, AgentSpec, RuntimeResult
from app.core.clock import now
from app.core.config import get_settings
from app.core.logging import get_logger
from app.integrations.llm.base import LLMMessage
from app.orchestrator.routing import is_no, is_yes
from app.orchestrator.state import ConversationState
from app.orchestrator.tools import AgentTools
from app.services.doctor_service import date_window, extract_search_terms

BOOKING_KEYS = ("doctor_options", "doctor_id", "doctor_fee", "slot_options", "slot_id", "appointment_id",
                "appointment_options", "manage_action", "new_slot_id", "late", "mode", "date_from", "date_to",
                "date_label")
_SENIOR = re.compile(r"\b(senior|most experienced|experienced|experience|longest)\b", re.I)
_DR_NAME = re.compile(r"\bdr\.?\s+([a-z][a-z\-]+)", re.I)
_QUALIFICATIONS = re.compile(r"\b(qualification|profile|degree|experience)", re.I)
_NOT_RECEIVED = re.compile(r"(\bnot\b|n['\u2019]?t\b|\bnever\b|\bno\b).*\b(receiv|got|get|arriv)|\bresend\b|"
                           r"\bsend (it |me )?again\b|\bmissing\b", re.I)
_ORDINALS = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4,
             "fifth": 5, "5th": 5, "last": -1}
_REF = re.compile(r"\bAPT-[A-Z0-9]{6}\b", re.I)
log = get_logger(__name__)


# ------------------------------------------------------------------ agentic mode (AGENT_MODE=agentic)
# The LLM chooses read tools and proposes an action. Proposed holds, cancellations and reschedules are
# never executed by the runtime: they go to the same deterministic steps the buttons use (summary,
# explicit confirmation, 24-hour approval, notifications). Ids must come from earlier tool results.
AGENT_RESUME_STAGE = "awaiting_verification_for_agent"
_CONFIRM_STAGES = ("awaiting_booking_confirmation", "awaiting_cancel_confirmation", "awaiting_reschedule_confirmation")
_CHOICE_STAGES = {"selecting_doctor": "doctor_options", "selecting_slot": "slot_options",
                  "selecting_reschedule_slot": "slot_options", "choosing_appointment": "appointment_options"}
_MEMORY_LIMITS = {"doctors": 10, "slots": 12, "appointments": 10}

APPOINTMENT_SPEC = AgentSpec(
    name="appointment",
    system_prompt=(
        "You are the appointment assistant of Greenfield City Hospital. You help patients find doctors, see "
        "open times, and book, cancel or reschedule their appointments.\n"
        "- Find doctors with search_doctors using short keywords (a specialty such as 'cardiology', a "
        "department, or a doctor's surname).\n"
        "- Show open times with get_available_slots for one doctor_id. When the patient names a day or period, "
        "pass date_from and date_to as ISO datetimes.\n"
        "- To book, call create_appointment_request with a slot_id taken from get_available_slots.\n"
        "- For the patient's own appointments call get_patient_appointments first. To cancel, call "
        "cancel_appointment with that appointment_id. To reschedule, call get_available_slots for the same "
        "doctor, then reschedule_appointment with the appointment_id and the new_slot_id.\n"
        "- Booking, cancelling and rescheduling are only proposals: the patient reviews and confirms them "
        "afterwards. Never say that something is booked, cancelled or changed.\n"
        "- When the patient clearly asks to book a time, or to cancel or reschedule one specific appointment, "
        "call the tool right away; do not ask \"would you like to...?\" first, because the system always "
        "asks the patient to confirm.\n"
        "- Use only ids that appear in tool results or in the known facts below. Ids are for tool arguments only: "
        "never show slot, doctor or appointment ids to the patient (the portal shows cards to choose from); "
        "appointment references such as APT-ABC123 may be shown.\n"
        "- Never ask for a patient ID, password or other identity details. When the patient asks about their own "
        "appointments, call get_patient_appointments; the system verifies the patient's mobile number if needed."
    ),
    include={"search_doctors", "get_doctor_details", "get_available_slots", "get_department_information",
             "get_patient_appointments", "create_appointment_request", "cancel_appointment",
             "reschedule_appointment"},
    confirm_tools={"create_appointment_request": "hold this time and show the booking summary",
                   "cancel_appointment": "ask the patient to confirm the cancellation",
                   "reschedule_appointment": "ask the patient to confirm the new time"},
    verified_tools={"get_patient_appointments", "cancel_appointment", "reschedule_appointment"},
    max_tokens=500,
)


def _int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _remember(memory: dict, res: RuntimeResult) -> dict:
    """Merge ids and short facts from this turn's tool results into the workflow memory."""
    mem = {k: dict(memory.get(k) or {}) for k in _MEMORY_LIMITS}
    for o in res.outcomes:
        if not o.result.ok:
            continue
        data = o.result.data or {}
        if o.name in ("search_doctors", "get_doctor_details"):
            for d in data.get("doctors") or ([data["doctor"]] if data.get("doctor") else []):
                mem["doctors"][str(d["id"])] = {"name": d["full_name"], "specialization": d.get("specialization", ""),
                                                "department": d.get("department", ""), "fee": d.get("consultation_fee")}
        elif o.name == "get_available_slots":
            for s in data.get("slots") or []:
                mem["slots"][str(s["id"])] = {"doctor_id": s["doctor_id"], "start": s["start_time"]}
        elif o.name == "get_patient_appointments":
            for a in data.get("appointments") or []:
                mem["appointments"][str(a["id"])] = {"reference": a["reference"], "doctor_id": a["doctor_id"],
                                                     "doctor": a["doctor_name"], "start": a["start_time"],
                                                     "status": a["status"]}
    # keep the most recent entries only (dicts keep insertion order; re-inserted keys move to the end)
    return {k: dict(list(v.items())[-_MEMORY_LIMITS[k]:]) for k, v in mem.items()}


def _known_doctor_check(memory: dict):
    """Refuse lookups for a doctor_id the model has not seen in a tool result (it must search first)."""
    def check(tool: str, args: dict, outcomes: list) -> str | None:
        if tool not in ("get_available_slots", "get_doctor_details") or "doctor_id" not in args:
            return None
        known = set((memory.get("doctors") or {}).keys())
        known |= {str(a["doctor_id"]) for a in (memory.get("appointments") or {}).values()}
        for o in outcomes:
            data = (o.result.data or {}) if o.result.ok else {}
            known |= {str(d["id"]) for d in data.get("doctors") or []}
            known |= {str(data["doctor"]["id"])} if data.get("doctor") else set()
            known |= {str(a["doctor_id"]) for a in data.get("appointments") or []}
        if str(args["doctor_id"]) in known:
            return None
        return ("Unknown doctor_id. Use search_doctors (or get_patient_appointments) first and take the id from "
                "its result.")
    return check


def _facts(memory: dict) -> str:
    lines = []
    for i, d in (memory.get("doctors") or {}).items():
        fee = f", fee ₹{d['fee']}" if d.get("fee") else ""
        lines.append(f"doctor_id {i}: {d['name']} ({d['specialization']}, {d['department']}{fee})")
    for i, s in (memory.get("slots") or {}).items():
        lines.append(f"slot_id {i}: {when(s['start'])} with doctor_id {s['doctor_id']}")
    for i, a in (memory.get("appointments") or {}).items():
        lines.append(f"appointment_id {i}: {a['reference']} with {a['doctor']} on {when(a['start'])} [{a['status']}]")
    return ("Known facts from earlier in this conversation (ids are for tool arguments):\n" + "\n".join(lines)
            if lines else "")


def _clean(wf: dict, **updates) -> dict:
    out = {k: v for k, v in wf.items() if k not in BOOKING_KEYS and k != "stage"}
    out.update({k: v for k, v in updates.items() if v is not None})
    return out


def _pick(text: str, options: list) -> object | None:
    """Pick an option by number ('2'), ordinal ('second') or None."""
    if not options:
        return None
    t = (text or "").strip().lower()
    m = re.fullmatch(r"(?:option |number |no\.? ?|#)?(\d{1,2})\.?", t)
    idx = int(m.group(1)) if m else next((v for k, v in _ORDINALS.items() if re.search(rf"\b{k}\b", t)), None)
    if idx is None:
        return None
    if idx == -1:
        return options[-1]
    return options[idx - 1] if 1 <= idx <= len(options) else None


def _manage_action(text: str) -> str:
    t = (text or "").lower()
    if "confirmation" in t and _NOT_RECEIVED.search(t):
        return "confirmation"
    if re.search(r"reschedul|postpone|prepone|move|change|shift", t):
        return "reschedule"
    if "cancel" in t:
        return "cancel"
    return "view"


def _appt_line(a: dict, i: int | None = None) -> str:
    prefix = f"{i}. " if i else "- "
    return (f"{prefix}**{a['reference']}**: {a['doctor_name']} ({a['department']}) on {when(a['start_time'])}, "
            f"room {a['room']} [{a['status']}]")


class AppointmentAgent(Agent):
    name = "appointment"

    # ------------------------------------------------------------- entry
    async def run(self, state: ConversationState, tools: AgentTools) -> dict:
        wf = dict(state.get("workflow") or {})
        action = state.get("action") or {}
        t = action.get("type")
        msg = state.get("message", "")
        stage = wf.get("stage")

        if t == "approval_resolved":
            return await self._approval_resolved(action, tools, wf)
        if t == "select_doctor":
            return await self._show_slots(tools, wf, action["doctor_id"])
        if t == "select_slot":
            if stage in ("selecting_reschedule_slot", "awaiting_reschedule_confirmation"):
                return self._reschedule_prompt(wf, action["slot_id"])
            return await self._hold(tools, wf, action["slot_id"])
        if t == "confirm_booking":
            return await self._confirm(tools, wf, action.get("appointment_id") or wf.get("appointment_id"))
        if t == "decline_booking":
            return await self._release(tools, wf, action.get("appointment_id") or wf.get("appointment_id"))
        if t == "show_appointments":
            return await self._list(tools, wf, "view", msg)
        if t == "cancel_request":
            return await self._cancel_prompt(tools, wf, action["appointment_id"])
        if t == "confirm_cancel":
            return await self._cancel(tools, wf, action.get("appointment_id") or wf.get("appointment_id"),
                                      action.get("reason") or "")
        if t == "reschedule_request":
            return await self._reschedule_slots(tools, wf, action["appointment_id"])
        if t == "confirm_reschedule":
            return await self._reschedule(tools, wf)

        # resume after verification
        if stage == "awaiting_verification_for_booking" and wf.get("slot_id"):
            return await self._hold(tools, wf, wf["slot_id"])
        if stage == "awaiting_verification_for_manage":
            return await self._list(tools, wf, wf.get("manage_action", "view"), wf.get("manage_text", ""))

        # conversational continuation
        if stage == "awaiting_booking_confirmation":
            if is_yes(msg):
                return await self._confirm(tools, wf, wf.get("appointment_id"))
            if is_no(msg):
                return await self._release(tools, wf, wf.get("appointment_id"))
        if stage == "awaiting_cancel_confirmation":
            if is_yes(msg):
                return await self._cancel(tools, wf, wf.get("appointment_id"), "")
            if is_no(msg):
                return reply("Okay, I haven't changed anything. Your appointment stays booked.", workflow=_clean(wf))
        if stage == "awaiting_reschedule_confirmation":
            if is_yes(msg):
                return await self._reschedule(tools, wf)
            if is_no(msg):
                return reply("Okay, your appointment stays as it is.", workflow=_clean(wf))
        if stage == "selecting_doctor":
            choice = _pick(msg, wf.get("doctor_options", []))
            if choice:
                return await self._show_slots(tools, wf, choice)
        if stage in ("selecting_slot", "selecting_reschedule_slot"):
            choice = _pick(msg, wf.get("slot_options", []))
            if choice:
                if stage == "selecting_reschedule_slot":
                    return self._reschedule_prompt(wf, choice)
                return await self._hold(tools, wf, choice)
        if stage == "choosing_appointment":
            choice = _pick(msg, wf.get("appointment_options", []))
            if choice:
                return await self._act_on(tools, wf, choice, wf.get("manage_action", "view"))

        if state.get("intent") == "manage_appointment":
            return await self._list(tools, wf, _manage_action(msg), msg)
        return await self._search(tools, wf, msg)

    # ----------------------------------------------------------- search
    async def _ask_specialty(self, tools: AgentTools, wf: dict, lead: str) -> dict:
        res = await tools.call("get_department_information")
        depts = [d["name"] for d in res.data.get("departments", []) if d["accepts_appointments"]] if res.ok else []
        text = lead + (" Our departments: " + ", ".join(depts) + "." if depts else "")
        return reply(text, status="awaiting_input", workflow=_clean(wf),
                     ui={"quick_replies": [f"Find a doctor in {d}" for d in depts[:6]]})

    async def _search(self, tools: AgentTools, wf: dict, query: str) -> dict:
        window = date_window(query)
        depts, leftovers = extract_search_terms(query)
        if not depts and not leftovers:
            if window:  # "Which doctors are available today?"
                return await self._available_in_window(tools, wf, "", window)
            lead = ("Each doctor's qualifications, experience and languages are shown in the search results. "
                    if _QUALIFICATIONS.search(query) else "")
            return await self._ask_specialty(tools, wf, lead + "Which specialty or doctor would you like to see?")
        if window:  # "Is a cardiologist available this weekend?"
            return await self._available_in_window(tools, wf, query, window)
        res = await tools.call("search_doctors", query=query, limit=8)
        if not res.ok:
            return reply(failure_text(res), status="error")
        doctors = res.data["doctors"]
        if not doctors:
            name = _DR_NAME.search(query)
            lead = (f"There is no doctor named {name.group(1).title()} at Greenfield City Hospital." if name
                    else "I couldn't find a doctor matching that.")
            return await self._ask_specialty(tools, wf, lead)
        head = "Here are the matching doctors:"
        if _SENIOR.search(query):  # "Who is the senior cardiologist?" -> most experienced first, from the database
            doctors = sorted(doctors, key=lambda d: -d["years_experience"])
            top = doctors[0]
            head = (f"The most experienced is **{top['full_name']}** ({top['specialization']}, "
                    f"{top['years_experience']} years of experience). All matching doctors:")
        return self._doctor_list(wf, doctors, head)

    def _doctor_list(self, wf: dict, doctors: list[dict], head: str, window: tuple | None = None,
                     slot_counts: dict | None = None) -> dict:
        lines = []
        for i, d in enumerate(doctors, 1):
            if slot_counts is not None:
                n = slot_counts[d["id"]]
                avail = f"{n} open time{'s' if n != 1 else ''} {window[2]}, first at {when(d['next_available'])}"
            elif d.get("next_available"):
                avail = f"next available {when(d['next_available'])}"
            else:
                avail = "no open slots in the next 2 weeks"
            lines.append(f"{i}. **{d['full_name']}**: {d['specialization']} ({d['department']}), "
                         f"{d['qualifications']}, {d['years_experience']} yrs, languages: {d['languages']}, "
                         f"fee ₹{d['consultation_fee']}; {avail}")
        text = f"{head}\n\n" + "\n".join(lines) + "\n\nSelect a doctor to see available times."
        fees = {str(d["id"]): d["consultation_fee"] for d in doctors}
        dates = {"date_from": window[0].isoformat(), "date_to": window[1].isoformat(), "date_label": window[2]} if window else {}
        return reply(text, status="awaiting_input", ui={"doctors": doctors},
                     workflow=_clean(wf, stage="selecting_doctor", doctor_options=[d["id"] for d in doctors],
                                     doctor_fee=fees, **dates))

    async def _available_in_window(self, tools: AgentTools, wf: dict, query: str, window: tuple) -> dict:
        """Doctors (optionally of a specialty) with open slots inside a date window, from the live schedule."""
        start, end, label = window
        res = await tools.call("search_doctors", query=query, limit=20)
        if not res.ok:
            return reply(failure_text(res), status="error")
        found, counts = [], {}
        for d in res.data["doctors"]:
            slots = await tools.call("get_available_slots", doctor_id=d["id"], date_from=start.isoformat(),
                                     date_to=end.isoformat(), limit=50)
            if slots.ok and slots.data["slots"]:
                found.append({**d, "next_available": slots.data["slots"][0]["start_time"]})
                counts[d["id"]] = len(slots.data["slots"])
        what = "doctors" if not query.strip() else "matching doctors"
        if not found:
            others = [d for d in res.data["doctors"] if d.get("next_available")][:8]
            if not others:
                return await self._ask_specialty(tools, wf, f"No {what} have open times {label}.")
            return self._doctor_list(wf, others, f"No {what} have open times {label}. These are the next available:")
        found.sort(key=lambda d: d["next_available"])
        return self._doctor_list(wf, found[:8], f"These {what} have open times {label}:", window, counts)

    async def _show_slots(self, tools: AgentTools, wf: dict, doctor_id: int, *, lead: str = "",
                          mode: str = "book", appointment_id: int | None = None, exclude: int | None = None) -> dict:
        doc = await tools.call("get_doctor_details", doctor_id=doctor_id)
        if not doc.ok:
            return reply(failure_text(doc), status="error")
        d = doc.data["doctor"]
        # A date window from "available today / this weekend" applies to new bookings only.
        window = {k: wf.get(k) for k in ("date_from", "date_to", "date_label")} if mode == "book" and wf.get("date_from") else {}
        res = await tools.call("get_available_slots", doctor_id=doctor_id, limit=9,
                               date_from=window.get("date_from"), date_to=window.get("date_to"))
        if res.ok and window and not res.data["slots"]:
            lead += f"{d['full_name']} has no open times {window['date_label']}. "
            window = {}
            res = await tools.call("get_available_slots", doctor_id=doctor_id, limit=9)
        if not res.ok:
            return reply(failure_text(res), status="error")
        slots = [s for s in res.data["slots"] if s["id"] != exclude][:8]
        if not slots:
            return reply(f"{lead}{d['full_name']} has no open slots in the next two weeks. Would you like to see "
                         f"another {d['department']} doctor?", status="awaiting_input", workflow=_clean(wf),
                         ui={"quick_replies": [f"Find a doctor in {d['department']}", "Talk to a person"]})
        lines = [f"{i}. {when(s['start_time'])}" for i, s in enumerate(slots, 1)]
        period = f" {window['date_label']}" if window else ""
        text = f"{lead}Available times{period} with **{d['full_name']}** ({d['specialization']}):\n\n" + "\n".join(lines)
        text += "\n\nPick a time." if mode == "book" else "\n\nPick the new time for your appointment."
        stage = "selecting_slot" if mode == "book" else "selecting_reschedule_slot"
        new_wf = _clean(wf, stage=stage, doctor_id=doctor_id, slot_options=[s["id"] for s in slots],
                        doctor_fee=wf.get("doctor_fee"), appointment_id=appointment_id, mode=mode,
                        late=wf.get("late") if mode == "reschedule" else None, **window)
        return reply(text, status="awaiting_input", workflow=new_wf,
                     ui={"slots": slots, "doctor": d, "slot_mode": mode})

    # ---------------------------------------------------------- booking
    async def _hold(self, tools: AgentTools, wf: dict, slot_id: int) -> dict:
        if not tools.verification().get("verified"):
            new_wf = {**wf, "slot_id": slot_id, "resume_agent": self.name,
                      "resume_stage": "awaiting_verification_for_booking", "stage": "intake_requested"}
            return reply("Good choice. Before I can hold this time for you, I need to verify your contact details.",
                         status="awaiting_verification", workflow=new_wf, next_agent="patient_intake")
        res = await tools.call("create_appointment_request", slot_id=slot_id)
        if not res.ok:
            if res.code in ("SLOT_UNAVAILABLE", "SLOT_TOO_SOON", "SLOT_NOT_FOUND") and wf.get("doctor_id"):
                return await self._show_slots(tools, wf, wf["doctor_id"],
                                              lead="Sorry, that time was just taken or is no longer bookable. ")
            if res.code in ("DUPLICATE_APPOINTMENT", "TIME_CONFLICT"):
                return reply(failure_text(res) + " You can view or change your existing appointments, or I can "
                             "connect you with the front desk.", status="awaiting_input", workflow=_clean(wf),
                             ui={"quick_replies": ["My appointments", "Talk to a person"]})
            return reply(failure_text(res), status="error", workflow=_clean(wf))
        a = res.data["appointment"]
        fee = (wf.get("doctor_fee") or {}).get(str(a["doctor_id"]))
        text = (f"Please review your booking:\n\n- **Doctor:** {a['doctor_name']} ({a['specialization']}, {a['department']})\n"
                f"- **When:** {when(a['start_time'])}\n- **Where:** Room {a['room']}\n"
                + (f"- **Consultation fee:** ₹{fee}\n" if fee else "") +
                "\nI'm holding this time for 10 minutes. Shall I confirm the booking?")
        return reply(text, status="awaiting_confirmation",
                     workflow=_clean(wf, stage="awaiting_booking_confirmation", appointment_id=a["id"],
                                     doctor_id=a["doctor_id"]),
                     ui={"booking_summary": {**a, "consultation_fee": fee},
                         "quick_replies": ["Yes, confirm", "No, cancel"]})

    async def _confirm(self, tools: AgentTools, wf: dict, appointment_id: int | None) -> dict:
        if not appointment_id:
            return reply("There's no booking waiting for confirmation. Which doctor would you like to see?",
                         status="awaiting_input", workflow=_clean(wf))
        res = await tools.call("confirm_appointment", appointment_id=appointment_id)
        if not res.ok:
            if res.code in ("HOLD_EXPIRED", "SLOT_UNAVAILABLE") and wf.get("doctor_id"):
                return await self._show_slots(tools, wf, wf["doctor_id"], lead="Your hold expired. ")
            return reply(failure_text(res), status="error", workflow=_clean(wf))
        a = res.data["appointment"]
        sent = await tools.call("send_appointment_confirmation", appointment_id=a["id"])
        notes = sent.data.get("notifications", []) if sent.ok else []
        delivered = [n["recipient"] for n in notes if n["status"] == "sent"]
        on_way = [n["recipient"] for n in notes if n["status"] in _ON_ITS_WAY]
        note = (f" A confirmation was sent to {', '.join(delivered)}." if delivered
                else f" A confirmation is on its way to {', '.join(on_way)}." if on_way
                else " I couldn't send the confirmation message, but your booking is saved.")
        text = (f"✅ Your appointment is **confirmed**.\n\n- **Reference:** {a['reference']}\n- **Doctor:** {a['doctor_name']}\n"
                f"- **When:** {when(a['start_time'])}\n- **Where:** Room {a['room']}\n\n"
                f"Please arrive 15 minutes early with a photo ID.{note}")
        return reply(text, workflow=_clean(wf), ui={"confirmation": a})

    async def _release(self, tools: AgentTools, wf: dict, appointment_id: int | None) -> dict:
        if appointment_id:
            await tools.call("cancel_appointment", appointment_id=appointment_id, reason="declined at review")
        return reply("No problem, I've released that time. Would you like to pick another one?",
                     workflow=_clean(wf), ui={"quick_replies": ["Find a doctor", "Talk to a person"]})

    # ----------------------------------------------------------- manage
    def _need_verification(self, wf: dict, manage_action: str, text: str) -> dict:
        new_wf = {**wf, "manage_action": manage_action, "manage_text": text[:200], "resume_agent": self.name,
                  "resume_stage": "awaiting_verification_for_manage", "stage": "intake_requested"}
        return reply("To protect your privacy, I need to verify your mobile number before I can show or change "
                     "appointments.", status="awaiting_verification", workflow=new_wf, next_agent="patient_intake")

    async def _my_appointments(self, tools: AgentTools) -> tuple[list[dict] | None, dict | None]:
        res = await tools.call("get_patient_appointments", upcoming_only=True)
        if not res.ok:
            return None, reply(failure_text(res), status="error")
        return res.data["appointments"], None

    async def _list(self, tools: AgentTools, wf: dict, manage_action: str, text: str) -> dict:
        if not tools.verification().get("verified"):
            return self._need_verification(wf, manage_action, text)
        appts, err = await self._my_appointments(tools)
        if err:
            return err
        wf = {k: v for k, v in wf.items() if k not in ("manage_text",)}
        if not appts:
            return reply("You don't have any upcoming appointments. Would you like to book one?", workflow=_clean(wf),
                         ui={"quick_replies": ["Find a doctor"]})
        ref = _REF.search(text or "")
        if ref:
            match = next((a for a in appts if a["reference"].upper() == ref.group(0).upper()), None)
            if match is None:
                return reply("I couldn't find that reference among your appointments.", workflow=_clean(wf),
                             ui={"appointments": appts})
            return await self._act_on(tools, wf, match["id"], manage_action, appts)
        if manage_action in ("cancel", "reschedule") and len(appts) == 1:
            return await self._act_on(tools, wf, appts[0]["id"], manage_action, appts)
        if manage_action == "confirmation":
            return await self._confirmation_status(tools, wf, appts)
        lines = "\n".join(_appt_line(a, i) for i, a in enumerate(appts, 1))
        verb = {"cancel": "Which one would you like to cancel?", "reschedule": "Which one would you like to reschedule?"}
        lead = ""
        if re.search(r"\b(next|follow[- ]?up|when)\b", text or "", re.I):  # "When is my next follow-up?"
            nxt = appts[0]
            lead = (f"Your next appointment is on **{when(nxt['start_time'])}** with {nxt['doctor_name']} "
                    f"({nxt['department']}), room {nxt['room']}. Reference {nxt['reference']}.\n\n")
        body = f"{lead}Your upcoming appointments:\n\n{lines}\n\n{verb.get(manage_action, 'You can cancel or reschedule any of them.')}"
        return reply(body, status="awaiting_input", ui={"appointments": appts},
                     workflow=_clean(wf, stage="choosing_appointment", appointment_options=[a["id"] for a in appts],
                                     manage_action=manage_action))

    async def _confirmation_status(self, tools: AgentTools, wf: dict, appts: list[dict]) -> dict:
        """Show the booking details (they are the confirmation) and the SMS/e-mail delivery status.

        ``send_appointment_confirmation`` is idempotent: it returns the earlier confirmation if one was
        sent, and sends one now if none was ever sent.
        """
        lines = []
        for a in appts:
            if a["status"] != "confirmed":
                lines.append(f"{_appt_line(a)}: not confirmed yet. Please confirm it to receive a confirmation.")
                continue
            res = await tools.call("send_appointment_confirmation", appointment_id=a["id"])
            notes = res.data.get("notifications", []) if res.ok else []
            sent = [n["recipient"] for n in notes if n["status"] == "sent"]
            on_way = [n["recipient"] for n in notes if n["status"] in _ON_ITS_WAY]
            status = (f"confirmation sent to {', '.join(sent)}" if sent
                      else f"confirmation on its way to {', '.join(on_way)}" if on_way
                      else "the confirmation message could not be delivered")
            lines.append(f"{_appt_line(a)}: {status}")
        text = ("Your booking details are below. This message is your confirmation.\n\n" + "\n".join(lines) +
                "\n\nIf the SMS still hasn't arrived, please check that the mobile number is correct, or I can connect "
                "you with the front desk.")
        return reply(text, workflow=_clean(wf), ui={"appointments": appts, "quick_replies": ["Talk to a person"]})

    async def _act_on(self, tools: AgentTools, wf: dict, appointment_id: int, manage_action: str,
                      appts: list[dict] | None = None) -> dict:
        if manage_action == "reschedule":
            return await self._reschedule_slots(tools, wf, appointment_id, appts)
        if manage_action == "cancel":
            return await self._cancel_prompt(tools, wf, appointment_id, appts)
        appts = appts or (await self._my_appointments(tools))[0] or []
        a = next((x for x in appts if x["id"] == appointment_id), None)
        if a is None:
            return reply("I couldn't find that appointment among yours.", workflow=_clean(wf))
        return reply(_appt_line(a) + "\n\nWould you like to cancel or reschedule it?", status="awaiting_input",
                     workflow=_clean(wf), ui={"appointments": [a]})

    async def _find_own(self, tools: AgentTools, appointment_id: int, appts: list[dict] | None):
        if appts is None:
            appts, err = await self._my_appointments(tools)
            if err:
                return None, err
        a = next((x for x in appts if x["id"] == appointment_id), None)
        if a is None:
            return None, reply("I couldn't find that appointment among yours.", workflow=None)
        return a, None

    async def _cancel_prompt(self, tools: AgentTools, wf: dict, appointment_id: int, appts=None) -> dict:
        if not tools.verification().get("verified"):
            return self._need_verification(wf, "cancel", "")
        a, err = await self._find_own(tools, appointment_id, appts)
        if err:
            return err
        late = not a["free_change_allowed"]
        text = f"Do you want to cancel this appointment?\n\n{_appt_line(a)}"
        if late:
            text += ("\n\nIt is less than 24 hours away, so under the hospital's cancellation policy a staff member "
                     "must approve the cancellation. If you confirm, I'll send the request to them.")
        return reply(text, status="awaiting_confirmation", ui={"cancel_summary": a, "quick_replies": ["Yes, cancel it", "No, keep it"]},
                     workflow=_clean(wf, stage="awaiting_cancel_confirmation", appointment_id=a["id"], late=late))

    async def _request_approval(self, tools: AgentTools, wf: dict, approval_type: str, appointment_id: int,
                                payload: dict, summary: str) -> dict:
        res = await tools.call("create_approval_request", type=approval_type, summary=summary,
                               payload={"appointment_id": appointment_id, **payload}, priority="high",
                               conversation_id=tools.conversation_id)
        if not res.ok:
            return reply(failure_text(res), status="error", workflow=_clean(wf))
        ap = res.data["approval"]
        text = (f"Because this change is within 24 hours of the appointment, I've sent it to hospital staff for "
                f"approval (request **{ap['reference']}**). Your appointment stays booked until they decide. "
                "I'll post the decision here and send you an SMS.")
        return reply(text, status="awaiting_approval", workflow=_clean(wf, stage="awaiting_approval"),
                     approval={"id": ap["id"], "reference": ap["reference"], "type": ap["type"], "status": ap["status"]},
                     ui={"approval": ap})

    async def _cancel(self, tools: AgentTools, wf: dict, appointment_id: int | None, reason: str) -> dict:
        if not appointment_id:
            return reply("Which appointment would you like to cancel?", status="awaiting_input", workflow=_clean(wf))
        res = await tools.call("cancel_appointment", appointment_id=appointment_id, reason=reason or "patient request")
        if res.code == "APPROVAL_REQUIRED":
            return await self._request_approval(tools, wf, "late_cancellation", appointment_id,
                                                {"reason": reason or "patient request"},
                                                "Patient requests cancellation inside the 24-hour window")
        if not res.ok:
            if res.code in ("FORBIDDEN", "APPOINTMENT_NOT_FOUND"):
                return reply("I couldn't find that appointment among yours, so nothing was changed.", workflow=_clean(wf))
            return reply(failure_text(res), status="error", workflow=_clean(wf))
        a = res.data["appointment"]
        await tools.call("send_patient_notification", subject=f"Appointment cancelled: {a['reference']}",
                         message=f"Your appointment {a['reference']} with {a['doctor_name']} on {when(a['start_time'])} "
                                 "has been cancelled.")
        return reply(f"Your appointment **{a['reference']}** with {a['doctor_name']} on {when(a['start_time'])} has been "
                     "cancelled. You'll receive an SMS confirmation.", workflow=_clean(wf), ui={"cancelled": a})

    async def _reschedule_slots(self, tools: AgentTools, wf: dict, appointment_id: int, appts=None) -> dict:
        if not tools.verification().get("verified"):
            return self._need_verification(wf, "reschedule", "")
        a, err = await self._find_own(tools, appointment_id, appts)
        if err:
            return err
        wf = {**wf, "late": not a["free_change_allowed"]}
        return await self._show_slots(tools, wf, a["doctor_id"], lead=f"Rescheduling {a['reference']}. ",
                                      mode="reschedule", appointment_id=a["id"], exclude=a["slot_id"])

    def _reschedule_prompt(self, wf: dict, slot_id: int) -> dict:
        if not wf.get("appointment_id"):
            return reply("Which appointment would you like to reschedule?", status="awaiting_input", workflow=_clean(wf))
        text = "Shall I move your appointment to the selected time?"
        if wf.get("late"):
            text += " Because your current appointment is less than 24 hours away, staff will need to approve this."
        return reply(text, status="awaiting_confirmation", ui={"quick_replies": ["Yes, reschedule", "No"]},
                     workflow={**wf, "stage": "awaiting_reschedule_confirmation", "new_slot_id": slot_id})

    async def _reschedule(self, tools: AgentTools, wf: dict) -> dict:
        appointment_id, new_slot_id = wf.get("appointment_id"), wf.get("new_slot_id")
        if not appointment_id or not new_slot_id:
            return reply("Please choose the appointment and the new time first.", status="awaiting_input",
                         workflow=_clean(wf))
        res = await tools.call("reschedule_appointment", appointment_id=appointment_id, new_slot_id=new_slot_id)
        if res.code == "APPROVAL_REQUIRED":
            return await self._request_approval(tools, wf, "late_reschedule", appointment_id,
                                                {"new_slot_id": new_slot_id},
                                                "Patient requests reschedule inside the 24-hour window")
        if not res.ok:
            if res.code in ("SLOT_UNAVAILABLE", "SLOT_TOO_SOON") and wf.get("doctor_id"):
                return await self._show_slots(tools, wf, wf["doctor_id"], lead="That time is no longer available. ",
                                              mode="reschedule", appointment_id=appointment_id)
            return reply(failure_text(res), status="error", workflow=_clean(wf))
        a = res.data["appointment"]
        await tools.call("send_appointment_confirmation", appointment_id=a["id"])
        return reply(f"Done. Your appointment is now on **{when(a['start_time'])}** with {a['doctor_name']}. "
                     f"New reference: **{a['reference']}**.", workflow=_clean(wf), ui={"confirmation": a})

    # --------------------------------------------------- approval resume
    async def _approval_resolved(self, action: dict, tools: AgentTools, wf: dict) -> dict:
        decision, ref, a_type = action["decision"], action["reference"], action["approval_type"]
        payload = action.get("payload") or {}
        approval_state = {"id": action["approval_id"], "reference": ref, "type": a_type, "status": decision}
        what = "cancellation" if a_type == "late_cancellation" else "reschedule"
        if decision in ("approved", "modified"):
            if a_type == "late_cancellation":
                res = await tools.call("cancel_appointment", appointment_id=payload["appointment_id"],
                                       reason=payload.get("reason") or "late cancellation approved",
                                       approval_id=action["approval_id"])
            else:
                res = await tools.call("reschedule_appointment", appointment_id=payload["appointment_id"],
                                       new_slot_id=int(payload["new_slot_id"]), approval_id=action["approval_id"])
            if res.ok:
                a = res.data["appointment"]
                detail = (f"Appointment {a['reference']} is cancelled." if a_type == "late_cancellation"
                          else f"Your appointment is now on {when(a['start_time'])} (new reference {a['reference']}).")
                text = f"**Update from hospital staff:** your {what} request {ref} was approved. {detail}"
                result = {"executed": True, "appointment": a}
            else:
                text = (f"**Update from hospital staff:** your {what} request {ref} was approved, but the change could "
                        f"not be completed ({failure_text(res)}). Our team will contact you.")
                result = {"executed": False, "error": res.error}
        elif decision == "rejected":
            reason = action.get("reason") or ""
            text = (f"**Update from hospital staff:** your {what} request {ref} was not approved"
                    f"{': ' + reason if reason else ''}. Your appointment remains booked.")
            result = {"executed": False, "rejected": True}
        else:
            return reply(f"Your request {ref} has been passed to a senior staff member.", status="awaiting_approval",
                         approval={**approval_state, "status": "escalated"}, resume_result={"executed": False})
        await tools.call("send_patient_notification", subject=f"Request {ref}: {decision}", message=re.sub(r"\*", "", text))
        return reply(text, workflow=_clean(wf), approval=approval_state, resume_result=result)

    # ------------------------------------------------------- agentic mode
    supports_agentic = True

    def _deterministic_turn(self, state: ConversationState, wf: dict, msg: str) -> bool:
        """Buttons, approval decisions, verification resumes and plain choices ("2", "yes") stay deterministic."""
        stage = wf.get("stage")
        if state.get("action") or not msg.strip():
            return True
        if stage in ("awaiting_verification_for_booking", "awaiting_verification_for_manage"):
            return True
        if stage in _CONFIRM_STAGES and (is_yes(msg) or is_no(msg)):
            return True
        options = wf.get(_CHOICE_STAGES.get(stage, ""), [])
        return bool(options and _pick(msg, options))

    def _verify_first(self, wf: dict, text: str) -> dict:
        new_wf = {**wf, "agent_text": text[:300], "resume_agent": self.name, "resume_stage": AGENT_RESUME_STAGE,
                  "stage": "intake_requested"}
        return reply("To protect your privacy, I need to verify your mobile number before I can show or change "
                     "appointments.", status="awaiting_verification", workflow=new_wf, next_agent="patient_intake")

    async def run_agentic(self, state: ConversationState, tools: AgentTools) -> dict | None:
        wf = dict(state.get("workflow") or {})
        msg = state.get("message", "") or ""
        if wf.get("stage") == AGENT_RESUME_STAGE:  # back from Patient Intake: answer the stored request
            msg = wf.pop("agent_text", "") or msg
            wf.pop("stage", None)
        elif self._deterministic_turn(state, wf, msg):
            return None
        verified = bool(tools.verification().get("verified"))
        if not verified and state.get("intent") == "manage_appointment":
            return self._verify_first(wf, msg)  # their own appointments: verification first, no model needed
        memory = dict(wf.get("agent_memory") or {})
        memory.pop("turns", None)  # older private turn list; the shared conversation memory replaces it
        memory = await self._seed_doctors(tools, wf, memory)
        s = get_settings()
        # shared conversation memory: what the patient and every agent said recently (stored, masked)
        history = [LLMMessage(m["role"], m["content"]) for m in (state.get("history") or [])[-s.agent_history_messages:]
                   if m.get("role") in ("user", "assistant") and m.get("content")]
        context = "\n".join(p for p in (
            f"Current date and time: {now().strftime('%A %d %B %Y, %H:%M')} (ISO {now().isoformat(timespec='minutes')}).",
            "The patient's mobile number is verified." if verified else
            "The patient is not verified yet; their own appointments are only available after verification.",
            _facts(memory)) if p)
        res = await AgentRuntime(self.llm).run(APPOINTMENT_SPEC, tools, msg, history, context, verified=verified,
                                               check=_known_doctor_check(memory))
        if not res.ok:
            log.warning("Appointment agent (agentic) stopped with %s; using the deterministic flow. Steps: %s",
                        res.stop, res.steps)
            return None
        if res.stop == "answered" and not res.outcomes and not _facts(memory):
            # nothing from hospital systems backs this answer: the deterministic flow answers from the database
            log.info("Appointment agent (agentic) answered without any tool result; using the deterministic flow")
            return None
        memory = _remember(memory, res)
        if res.stop == "needs_verification":
            update = self._verify_first(wf, msg)
        elif res.pending is not None:
            update = await self._propose(tools, wf, res, memory, msg)
        else:
            update = await self._answer(tools, wf, res, memory, msg)
        if update is None:
            return None
        update["workflow"] = {**(update.get("workflow") if "workflow" in update else wf), "agent_memory": memory}
        update["agent_steps"] = res.steps
        return update

    async def _seed_doctors(self, tools: AgentTools, wf: dict, memory: dict) -> dict:
        """Doctors the deterministic flow just showed (wf doctor_options / doctor_id) become known facts, so
        "is one of them free tomorrow?" can be resolved to real ids. Loaded from the database, never guessed."""
        known = dict(memory.get("doctors") or {})
        wanted = [*(wf.get("doctor_options") or []), *([wf["doctor_id"]] if wf.get("doctor_id") else [])]
        missing = [i for i in dict.fromkeys(wanted) if str(i) not in known][:8]
        for doctor_id in missing:
            res = await tools.call("get_doctor_details", doctor_id=doctor_id)
            if res.ok:
                d = res.data["doctor"]
                known[str(d["id"])] = {"name": d["full_name"], "specialization": d.get("specialization", ""),
                                       "department": d.get("department", ""), "fee": d.get("consultation_fee")}
        if not missing:
            return memory
        return {**memory, "doctors": dict(list(known.items())[-_MEMORY_LIMITS["doctors"]:])}

    async def _propose(self, tools: AgentTools, wf: dict, res: RuntimeResult, memory: dict, msg: str) -> dict | None:
        """Hand a proposed commit to the deterministic step that shows the summary and asks for confirmation."""
        p = res.pending
        args = p.arguments
        slots, appts = memory.get("slots") or {}, memory.get("appointments") or {}
        if p.tool == "create_appointment_request":
            slot_id = _int(args.get("slot_id"))
            slot = slots.get(str(slot_id))
            if slot is None:  # an id the model did not get from a tool result
                return None
            doctor = (memory.get("doctors") or {}).get(str(slot["doctor_id"])) or {}
            fees = {str(slot["doctor_id"]): doctor["fee"]} if doctor.get("fee") else None
            return await self._hold(tools, _clean(wf, doctor_id=slot["doctor_id"], doctor_fee=fees), slot_id)
        appointment_id = _int(args.get("appointment_id"))
        if p.tool == "cancel_appointment":  # the cancel reason is never taken from the model
            if str(appointment_id) not in appts:
                return await self._list(tools, wf, "cancel", msg)
            return await self._cancel_prompt(tools, wf, appointment_id)
        if p.tool == "reschedule_appointment":
            if str(appointment_id) not in appts:
                return await self._list(tools, wf, "reschedule", msg)
            new_slot_id = _int(args.get("new_slot_id"))
            slot = slots.get(str(new_slot_id))
            a, err = await self._find_own(tools, appointment_id, None)
            if err:
                return err
            if slot is None or slot["doctor_id"] != a["doctor_id"] or new_slot_id == a["slot_id"]:
                return await self._reschedule_slots(tools, wf, appointment_id)
            new_wf = _clean(wf, appointment_id=appointment_id, doctor_id=a["doctor_id"], mode="reschedule",
                            late=not a["free_change_allowed"])
            return self._reschedule_prompt(new_wf, new_slot_id)
        return None

    async def _answer(self, tools: AgentTools, wf: dict, res: RuntimeResult, memory: dict, msg: str) -> dict:
        """The model's answer, with portal cards and choices built from the latest real tool result."""
        # the latest lookup that found something (checking two doctors where the second has no times must still
        # show the first doctor's times as cards)
        listing = {"search_doctors": "doctors", "get_available_slots": "slots", "get_patient_appointments": "appointments"}
        card = next((o for o in reversed(res.outcomes) if o.result.ok and o.name in listing
                     and (o.result.data or {}).get(listing[o.name])), None)
        if card is None:
            return reply(res.text, workflow=_clean(wf))
        data = card.result.data
        if card.name == "search_doctors" and data.get("doctors"):
            doctors = data["doctors"][:8]
            return reply(res.text, status="awaiting_input", ui={"doctors": doctors},
                         workflow=_clean(wf, stage="selecting_doctor", doctor_options=[d["id"] for d in doctors],
                                         doctor_fee={str(d["id"]): d["consultation_fee"] for d in doctors}))
        if card.name == "get_available_slots" and data.get("slots"):
            slots = data["slots"][:8]
            doctor_id = slots[0]["doctor_id"]
            doc = res.last("get_doctor_details")
            doctor = doc.result.data["doctor"] if doc and doc.result.data["doctor"]["id"] == doctor_id else None
            if doctor is None:
                found = await tools.call("get_doctor_details", doctor_id=doctor_id)
                doctor = found.data["doctor"] if found.ok else None
            if doctor is None:
                return reply(res.text, workflow=_clean(wf))
            # Slots fetched to move an existing appointment of this doctor become reschedule choices.
            own = next((int(i) for i, a in (memory.get("appointments") or {}).items()
                        if a["doctor_id"] == doctor_id and a["status"] in ("held", "confirmed")), None)
            mode = "reschedule" if own and _manage_action(msg) == "reschedule" else "book"
            extra = {}
            if mode == "reschedule":
                a, err = await self._find_own(tools, own, None)
                if err:
                    mode = "book"
                else:
                    slots = [x for x in slots if x["id"] != a["slot_id"]]
                    extra = {"appointment_id": own, "late": not a["free_change_allowed"]}
            fee = {str(doctor_id): doctor["consultation_fee"]}
            return reply(res.text, status="awaiting_input", ui={"slots": slots, "doctor": doctor, "slot_mode": mode},
                         workflow=_clean(wf, stage="selecting_slot" if mode == "book" else "selecting_reschedule_slot",
                                         doctor_id=doctor_id, slot_options=[x["id"] for x in slots],
                                         doctor_fee=fee, mode=mode, **extra))
        if card.name == "get_patient_appointments" and data.get("appointments"):
            appts = data["appointments"]
            return reply(res.text, status="awaiting_input", ui={"appointments": appts},
                         workflow=_clean(wf, stage="choosing_appointment", appointment_options=[a["id"] for a in appts],
                                         manage_action=_manage_action(msg)))
        return reply(res.text, workflow=_clean(wf))
