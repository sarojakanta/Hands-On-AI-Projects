"""Patient Intake Agent: minimum contact details + simulated OTP verification.

Collects only name, mobile number and (optionally) e-mail. It never asks for symptoms or
medical history. After verification it hands control back to the agent that needed it
(``workflow.resume_agent``).
"""
import re

from app.agents.base import Agent, failure_text, reply
from app.orchestrator.routing import OTP_RE
from app.orchestrator.state import ConversationState
from app.orchestrator.tools import AgentTools
from app.security.consent import notice

_PHONE = re.compile(r"(\+?\d[\d\s\-]{8,15}\d)")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_FILLER = re.compile(r"\b(my|name|is|i am|i'm|this is|it'?s|phone|mobile|number|no|email|e-mail|and|here|are|details|"
                     r"contact|me|call|at|on|hi|hello)\b|[:,;]", re.I)

INTAKE_PROMPT = ("To continue I need to verify your contact details. Please share your **full name** and **mobile "
                 "number** (e-mail optional). " + notice("appointment_contact") +
                 " By sending them you agree to this use.")


def parse_intake(text: str) -> dict:
    phone = _PHONE.search(text or "")
    email = _EMAIL.search(text or "")
    rest = text or ""
    for m in (phone, email):
        if m:
            rest = rest.replace(m.group(0), " ")
    name = re.sub(r"\s+", " ", _FILLER.sub(" ", rest)).strip(" .-")
    return {"full_name": name if len(name) >= 2 else None,
            "phone": phone.group(0) if phone else None,
            "email": email.group(0) if email else None}


class PatientIntakeAgent(Agent):
    name = "patient_intake"

    def _resume(self, wf: dict, first_name: str, prefix: str = "") -> dict:
        wf = {**wf}
        resume_agent = wf.pop("resume_agent", None)
        wf["stage"] = wf.pop("resume_stage", None)
        greeting = prefix or f"Thank you{', ' + first_name if first_name else ''}. Your mobile number is verified."
        if not resume_agent:
            greeting += " How can I help you today?"
        return reply(greeting, workflow=wf, next_agent=resume_agent, status="completed",
                     verification={"verified": True, "first_name": first_name})

    async def _send_otp(self, tools: AgentTools, wf: dict, lead: str = "") -> dict:
        otp = await tools.call("request_phone_otp", channel="sms")
        if not otp.ok:
            return reply(failure_text(otp), status="awaiting_input", workflow=wf)
        wf = {**wf, "stage": "awaiting_otp", "phone_masked": otp.data["phone_masked"]}
        text = (f"{lead}I've sent a 6-digit code by SMS to {otp.data['phone_masked']}. Please enter it here. "
                f"It expires in {otp.data['expires_in_seconds'] // 60} minutes.")
        ui = {"otp_form": {"phone_masked": otp.data["phone_masked"], "demo_code": otp.data.get("demo_code")}}
        if otp.data.get("demo_code"):
            text += f"\n\n_(Demo mode: the simulated SMS code is **{otp.data['demo_code']}**.)_"
        return reply(text, status="awaiting_verification", workflow=wf, ui=ui)

    async def run(self, state: ConversationState, tools: AgentTools) -> dict:
        wf = dict(state.get("workflow") or {})
        action = state.get("action") or {}
        a_type = action.get("type")
        message = state.get("message", "")
        stage = wf.get("stage")
        verification = tools.verification()

        if verification.get("verified") and a_type != "submit_intake":
            return self._resume(wf, verification.get("first_name", ""))

        # 1) intake details
        if a_type == "submit_intake" or (stage == "awaiting_intake" and message and not OTP_RE.fullmatch(message.strip())):
            details = ({"full_name": action.get("full_name"), "phone": action.get("phone"), "email": action.get("email")}
                       if a_type == "submit_intake" else parse_intake(message))
            consent = bool(action.get("consent")) if a_type == "submit_intake" else True
            if not details["full_name"] or not details["phone"]:
                missing = " and ".join(k for k, v in (("your full name", details["full_name"]),
                                                      ("your mobile number", details["phone"])) if not v)
                return reply(f"I still need {missing}. " + INTAKE_PROMPT, status="awaiting_input",
                             workflow={**wf, "stage": "awaiting_intake"}, ui={"intake_form": {"notice": notice("appointment_contact")}})
            res = await tools.call("create_patient_intake", full_name=details["full_name"], phone=details["phone"],
                                   email=details["email"], consent=consent)
            if not res.ok:
                return reply(failure_text(res) + " " + INTAKE_PROMPT, status="awaiting_input",
                             workflow={**wf, "stage": "awaiting_intake"},
                             ui={"intake_form": {"notice": notice("appointment_contact")}})
            if res.data.get("status") == "verified":
                return self._resume(wf, details["full_name"].split()[0])
            return await self._send_otp(tools, wf, "Thanks. ")

        # 2) resend
        if a_type == "resend_otp" or (stage == "awaiting_otp" and re.search(r"\b(resend|new code|didn'?t get|not received)\b", message, re.I)):
            return await self._send_otp(tools, wf)

        # 3) verify
        code_match = OTP_RE.search(message or "")
        if a_type == "verify_otp" or (stage == "awaiting_otp" and code_match):
            code = (action.get("code") or "") if a_type == "verify_otp" else code_match.group(1)
            res = await tools.call("verify_phone_otp", code=code)
            if res.ok:
                return self._resume(wf, res.data.get("first_name", ""))
            text = failure_text(res)
            remaining = res.error.get("details", {}).get("attempts_remaining")
            if remaining is not None:
                text += f" You have {remaining} attempt{'s' if remaining != 1 else ''} left."
            if res.code in ("OTP_LOCKED", "OTP_EXPIRED", "OTP_NOT_REQUESTED"):
                text += " Use 'Resend code' to get a new one."
            return reply(text, status="awaiting_verification", workflow=wf,
                         ui={"otp_form": {"phone_masked": wf.get("phone_masked"), "demo_code": None}})

        if stage == "awaiting_otp":
            return reply("Please enter the 6-digit code we sent you, or ask me to resend it.",
                         status="awaiting_verification", workflow=wf,
                         ui={"otp_form": {"phone_masked": wf.get("phone_masked"), "demo_code": None}})

        # 4) start intake
        return reply(INTAKE_PROMPT, status="awaiting_input", workflow={**wf, "stage": "awaiting_intake"},
                     ui={"intake_form": {"notice": notice("appointment_contact")}})
