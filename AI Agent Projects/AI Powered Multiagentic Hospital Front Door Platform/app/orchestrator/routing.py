"""Deterministic intent rules and intent -> agent mapping.

Rules handle the common cases without an LLM (fast, testable, private). The supervisor asks the
configured LLM only when no rule matches, and the LLM can only pick from ``INTENTS``.
"""
import re

INTENT_TO_AGENT = {
    "hospital_info": "hospital_rag",
    "doctor_search": "appointment",
    "book_appointment": "appointment",
    "manage_appointment": "appointment",
    "insurance": "insurance",
    "followup": "followup",
    "human_handoff": "escalation",
    "complaint": "escalation",
    "ticket_status": "escalation",
    "greeting": "hospital_rag",
    "unknown": "hospital_rag",
}
INTENTS = tuple(INTENT_TO_AGENT)

ACTION_TO_AGENT = {
    "select_doctor": "appointment", "select_slot": "appointment", "confirm_booking": "appointment",
    "decline_booking": "appointment", "show_appointments": "appointment", "cancel_request": "appointment",
    "confirm_cancel": "appointment", "reschedule_request": "appointment", "confirm_reschedule": "appointment",
    "submit_intake": "patient_intake", "verify_otp": "patient_intake", "resend_otp": "patient_intake",
    "insurance_check": "insurance", "insurance_submit_review": "insurance",
    "request_human": "escalation", "send_reminder": "followup",
}

_R = lambda p: re.compile(p, re.I)  # noqa: E731
_DAY_WORDS = r"(today|tonight|tomorrow|this weekend|weekend|monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
RULES: list[tuple[str, re.Pattern]] = [
    ("ticket_status", _R(r"\b(SUP-[A-Z0-9]{6}|ticket status|status of my (ticket|request|complaint))\b")),
    ("complaint", _R(r"\b(complain|complaint|not happy|unhappy|disappointed|terrible service|rude|grievance|very bad experience)\b")),
    ("human_handoff", _R(r"\b(human|real person|someone real|live agent|talk to (someone|a person|staff|an agent)|"
                         r"speak (to|with) (someone|a person|staff|an agent|the hospital|a (hospital )?representative)|"
                         r"representative|call ?back|call-back|call me back|request a call|front desk|receptionist)\b")),
    ("hospital_info", _R(r"\b(polic(y|ies)|rules?|charges?|fees?|penalt|what happens if|same day|allowed to|refund)\b.*\b(cancel|reschedul)|"
                         r"\b(cancel|reschedul)\w*\b.*\b(polic(y|ies)|rules?|charges?|fees?|penalt|same day|on the day|"
                         r"within 24|how (late|early)|last minute)")),
    # "How do I / can I ..." questions about a process are answered from approved documents,
    # e.g. "How can I cancel my appointment?", "Can I book for my father?". Requests that name an
    # appointment reference are actions, not questions.
    ("hospital_info", _R(r"^\s*(how (do|can|should|would|to) (i|we)|how to|how long|can (i|we)|could (i|we)|may (i|we)|"
                         r"do (i|we)|is it|is there|is (aadhaar|an? \w+) (mandatory|required|needed)|"
                         r"are \w+ (mandatory|required))\b"
                         r"(?!.*\bAPT-[A-Z0-9]{6}\b)"
                         r"(?=.*\b(without|for (my|another|someone|other)|family|relative|someone else|confirm\w*|"
                         r"cancel\w*|reschedul\w*|change|update|register\w*|pay\w*|refund|bring|carry|mandatory|"
                         r"required|need to|held|hold)\b)")),
    ("manage_appointment", _R(r"\bwhen is my (next )?(follow[- ]?up|appointment|visit|consultation)\b|"
                              r"\bmy next (follow[- ]?up|appointment|visit)\b")),
    ("followup", _R(r"\b(remind(er)?s?|follow[- ]?up|notify me|notifications?)\b")),
    ("manage_appointment", _R(r"\b(cancel|reschedul|postpone|move|change|shift|prepone)\w*\b.*\b(appointment|booking|visit|slot)|"
                              r"\bmy (appointments?|bookings?)\b|\b(upcoming|existing) (appointment|booking)s?\b|"
                              r"\bAPT-[A-Z0-9]{6}\b|\bcancel (it|this|that)\b")),
    ("insurance", _R(r"\b(insurance|insurer|insured|cashless|tpa|mediclaim|health cover|member id|policy number|"
                     r"aarogya|blueleaf|sunrise mutual|careplus|eligib)")),
    ("book_appointment", _R(r"\b(book|schedule|make|fix|get|need|want)\b.{0,25}\b(appointment|consultation|slot|visit)\b|"
                            r"\b(consult|see|meet|visit)\b.{0,15}\b(a |an |the )?(doctor|dr\.?|specialist|\w+(ologist|ician|iatrician|ist))\b|"
                            r"\bappointment with\b")),
    # "Do you have an orthopaedic department?" is a department question, not a doctor search.
    ("hospital_info", _R(r"\b(do you have|is there|have you got|do you offer|do you provide)\b[^?.]{0,40}\bdepartments?\b|"
                         r"\bwhich department\b|\b(dental|dentist|teeth|tooth)\b")),
    ("doctor_search", _R(r"\b(doctors?|dr\.?|specialists?|physician|surgeon|consultant|\w+ologists?|pediatrician|"
                         r"paediatrician|gynaecologist|gynecologist|dermatologist|orthopaedic|orthopedic|ent specialist)\b|"
                         r"\bwho (treats|handles|sees)\b|"
                         rf"\bslots?\b[^.?]{{0,30}}\b{_DAY_WORDS}\b|\b{_DAY_WORDS}\b[^.?]{{0,30}}\bslots?\b")),
    ("hospital_info", _R(r"\b(department|services?|visiting|visit(ing)? hours|hours|timings?|open|close|location|address|where|"
                         r"parking|pharmacy|icu|ward|emergency (number|department|contact|line)|register|registration|"
                         r"polic(y|ies)|faq|facilit|languages?|contact|phone number|email|directions|metro|"
                         r"specialit|specialt|canteen|cafeteria|wifi|ambulance service|insurance accepted|"
                         r"fees?|cost|price|charges?|payments?|cash|card|upi|laborator|lab|x-?ray|ct scan|mri|scan|"
                         r"ultrasound|diagnostic|aadhaar|documents?|bring|emergency (care|services?)|"
                         r"arrive late|arriving late|late arrival)(s|ies|y)?\b")),
    ("greeting", _R(r"^\s*(hi|hello|hey|namaste|good (morning|afternoon|evening)|hola|thanks|thank you)\b[\s!.]*$")),
]


def classify(text: str) -> tuple[str, float]:
    """Return (intent, confidence) from rules, or ("unknown", 0.0)."""
    for intent, pattern in RULES:
        if pattern.search(text):
            return intent, 0.9
    return "unknown", 0.0


YES_RE = re.compile(r"^\s*(yes|y|yeah|yep|sure|ok(ay)?|confirm(ed)?|please do|go ahead|book it|do it|correct|"
                    r"that'?s (fine|right|correct)|proceed)\b", re.I)
NO_RE = re.compile(r"^\s*(no|n|nope|cancel|don'?t|do not|stop|not now|never ?mind|wrong)\b", re.I)
OTP_RE = re.compile(r"\b(\d{6})\b")


def is_yes(text: str) -> bool:
    return bool(YES_RE.search(text or ""))


def is_no(text: str) -> bool:
    return bool(NO_RE.search(text or ""))
