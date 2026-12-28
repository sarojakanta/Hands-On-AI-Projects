"""Healthcare safety rules: emergency detection, no diagnosis/prescription, protected-record requests.

Emergency detection is deliberately sensitive (false positives are cheap, misses are not) and
runs before any LLM call, so urgent guidance is never delayed by AI processing or approvals.
"""
import re
from dataclasses import dataclass

from app.core.config import get_settings

_EMERGENCY = [
    r"chest (pain|tightness|pressure)", r"(can'?t|cannot|can not|unable to|hard to|difficulty|trouble) breath",
    r"not breathing", r"stopped breathing", r"short(ness)? of breath", r"\bchoking\b", r"heart attack",
    r"\bstroke\b", r"face (is )?droop", r"slurred speech", r"(unconscious|unresponsive|passed out|fainted|collapsed)",
    r"\bseizure|convuls", r"(severe|heavy|uncontrolled|lots of) bleeding", r"bleeding (heavily|a lot|won'?t stop)",
    r"suicid|kill (myself|himself|herself)|end my life|self[- ]harm|want to die", r"overdos",
    r"\bpoison(ed|ing)?\b", r"swallowed (bleach|poison|pills)", r"anaphyla|throat (is )?(closing|swelling)",
    r"severe (allergic|burn|head injury|pain)", r"(car|road|bike) accident", r"\bnot waking up\b",
    r"(this is|it'?s|having) an? (medical )?emergency", r"medical emergency", r"need an? ambulance|call an? ambulance",
    r"baby (is )?not breathing", r"(blue|purple) lips",
    # Direct requests for urgent help ("I need immediate medical assistance").
    r"(need|needs|want|require|requires|get me|send|looking for) (some |an? )?(immediate|urgent|emergency|instant) "
    r"(medical )?(help|assistance|attention|care|treatment|doctor)",
    r"\b(immediate|urgent) medical (help|assistance|attention|care)\b", r"\bplease help,? (it'?s|this is) urgent\b",
]
_EMERGENCY_RE = re.compile("|".join(f"(?:{p})" for p in _EMERGENCY), re.I)

_DIAGNOSIS_RE = re.compile(
    r"(what (disease|illness|condition|infection) (do|might|could) i have|diagnos|what'?s wrong with me|"
    r"do i have (a |an )?(cancer|diabetes|covid|infection|disease|tumou?r|heart (problem|disease))|is (it|this) (cancer|serious|dangerous)|"
    r"(what|why) (do|does|could) (my|these|this) (symptom|pain|rash|fever|cough)|"
    r"(interpret|explain|read|analy[sz]e) (my|this|these) (report|result|scan|x-?ray|mri|ecg|blood test|lab)|"
    r"what does my (report|result|scan|test) (mean|say|show)|is my (report|result|sugar|bp|blood pressure) normal)", re.I)
_PRESCRIPTION_RE = re.compile(
    r"(prescri|what (medicine|medication|drug|tablet|pill|antibiotic)s?|which (medicine|medication|drug|tablet|antibiotic)|"
    r"(should|can|could) i take (a |an |some |the |my )?(\w+ )?(medicine|medication|tablet|pill|paracetamol|ibuprofen|aspirin|antibiotic|drug|syrup|\d+ ?mg)|"
    r"how (much|many) (mg|tablets?|pills?)|how (much|many|often)\b[^.?!]{0,30}\b(can|should|do|must) (i|we|he|she|my \w+) (take|give|use)|"
    r"dosage|\bdose\b|"
    r"(give|suggest|recommend) (me )?(a |some )?(medicine|medication|drug|tablet|treatment|remed)|"
    r"(cure|treat|treatment) for|how (do|can|should) i (treat|cure|get rid of)|home remed)", re.I)
_RECORDS_RE = re.compile(
    r"(medical record|health record|lab report|test result|my report|my results|blood report|discharge summary|"
    r"my prescription|prescription history|scan report|x-?ray report|case sheet|my diagnosis)", re.I)


@dataclass
class SafetyAssessment:
    emergency: bool = False
    medical_advice: bool = False
    records_request: bool = False


def assess(text: str) -> SafetyAssessment:
    return SafetyAssessment(
        emergency=bool(_EMERGENCY_RE.search(text)),
        medical_advice=bool(_DIAGNOSIS_RE.search(text) or _PRESCRIPTION_RE.search(text)),
        records_request=bool(_RECORDS_RE.search(text)),
    )


def emergency_message() -> str:
    s = get_settings()
    return (
        "🚨 **This may be a medical emergency.**\n\n"
        f"- **Call {s.emergency_number} (local emergency services) now**, or go straight to the nearest Emergency "
        "Department.\n"
        f"- Greenfield City Hospital's Emergency Department (Block D, Ground Floor) is open 24 hours. "
        f"Emergency line: **{s.hospital_emergency_line}**.\n"
        "- If someone is unconscious, not breathing or bleeding heavily, call for help immediately and stay with them.\n"
        "- If you are thinking about harming yourself, please call your local emergency number or a crisis helpline now.\n\n"
        "Please don't wait for this assistant. I've also alerted our hospital staff."
    )


MEDICAL_LIMITATION = (
    "I'm an administrative assistant, so I can't diagnose symptoms, interpret reports, prescribe medicines or "
    "recommend treatment. A doctor needs to assess you for that."
)

RECORDS_LIMITATION = (
    "Medical records, lab reports and prescriptions are protected and aren't available through this assistant. "
    "They need strong identity checks: please use the hospital's secure patient record service, or visit the "
    "medical records counter (Block A) with photo ID."
)
