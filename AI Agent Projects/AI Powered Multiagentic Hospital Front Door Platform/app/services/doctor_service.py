"""Doctor and department search plus slot availability."""
import re
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.core.clock import now
from app.core.config import get_settings
from app.core.errors import NotFound, ValidationFailed
from app.repositories.doctors import DoctorRepository
from app.schemas.doctor import DepartmentOut, DoctorOut, SlotOut

# Administrative routing vocabulary: maps words to the department that handles them.
# This is not diagnosis; it only helps a visitor reach the right clinic.
_DEPARTMENT_TERMS: dict[str, str] = {
    "cardio": "Cardiology", "heart": "Cardiology",
    "ortho": "Orthopedics", "bone": "Orthopedics", "joint": "Orthopedics", "knee": "Orthopedics",
    "fracture": "Orthopedics", "spine": "Orthopedics",
    "pediatric": "Pediatrics", "paediatric": "Pediatrics", "child": "Pediatrics", "kid": "Pediatrics",
    "baby": "Pediatrics", "babies": "Pediatrics", "kids": "Pediatrics", "infant": "Pediatrics", "newborn": "Pediatrics",
    "neuro": "Neurology", "brain": "Neurology", "nerve": "Neurology",
    "derma": "Dermatology", "skin": "Dermatology", "hair": "Dermatology",
    "gyne": "Obstetrics & Gynecology", "gynae": "Obstetrics & Gynecology", "obstetric": "Obstetrics & Gynecology",
    "pregnan": "Obstetrics & Gynecology", "maternity": "Obstetrics & Gynecology",
    "ent": "ENT", "ear": "ENT", "nose": "ENT", "throat": "ENT", "otolaryng": "ENT",
    "physician": "General Medicine", "general": "General Medicine", "internal": "General Medicine",
    "family": "General Medicine", "checkup": "General Medicine", "fever": "General Medicine",
}
_STOPWORDS = {
    "i", "want", "to", "consult", "a", "an", "the", "with", "see", "doctor", "doctors", "dr", "appointment", "book",
    "for", "need", "find", "looking", "me", "my", "please", "who", "is", "are", "available", "any", "show", "can",
    "would", "like", "meet", "visit", "of", "in", "at", "on", "do", "you", "have", "there", "specialist", "and",
    "department", "search", "schedule", "make", "get", "talk", "speak", "what", "which", "whom", "should", "about",
    # date and descriptive words are not doctor names
    "today", "tonight", "tomorrow", "weekend", "this", "next", "day", "slots", "slot", "times", "time", "timings",
    "timing", "particular", "qualifications", "qualification", "profile", "profiles", "senior", "most", "experienced",
    "experience", "charge", "charges", "much", "does", "fee", "fees", "consultation", "cost", "open", "free",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "mondays", "tuesdays", "wednesdays",
    "thursdays", "fridays", "saturdays", "sundays", "there", "anyone", "someone", "list", "all",
}
_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def date_window(text: str, current: datetime | None = None) -> tuple[datetime, datetime, str] | None:
    """Date range named in ``text`` (today, tomorrow, this weekend, a weekday), as (start, end, label)."""
    t = (text or "").lower()
    current = current or now()
    day0 = current.replace(hour=0, minute=0, second=0, microsecond=0)
    one = timedelta(days=1)
    if re.search(r"\b(today|tonight)\b", t):
        return current, day0 + one, "today"
    if "day after tomorrow" in t:
        d = day0 + 2 * one
        return d, d + one, f"on {d:%A %d %b}"
    if re.search(r"\btomorrow\b", t):
        return day0 + one, day0 + 2 * one, "tomorrow"
    if re.search(r"\bweekend\b", t):
        wd = current.weekday()
        if wd >= 5:  # already the weekend: from now until Monday
            return current, day0 + (7 - wd) * one, "this weekend"
        saturday = day0 + (5 - wd) * one
        return saturday, saturday + 2 * one, "this weekend"
    for i, name in enumerate(_WEEKDAYS):
        if re.search(rf"\b{name}s?\b", t):
            delta = (i - current.weekday()) % 7
            d = day0 + delta * one
            return (current if delta == 0 else d), d + one, f"on {d:%A %d %b}"
    return None


def extract_search_terms(text: str) -> tuple[set[str], list[str]]:
    """Return (department names, remaining name/specialization tokens) for a free-text query."""
    tokens = [t for t in re.findall(r"[a-zA-Z][a-zA-Z\-]+", text.lower()) if t not in _STOPWORDS]
    departments: set[str] = set()
    leftovers: list[str] = []
    for tok in tokens:
        matched = False
        for term, dept in _DEPARTMENT_TERMS.items():
            if tok == term or (len(term) > 3 and tok.startswith(term)):
                departments.add(dept)
                matched = True
        if not matched and len(tok) > 2:
            leftovers.append(tok.strip("-"))
    return departments, leftovers


class DoctorService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = DoctorRepository(db)

    def departments(self) -> list[DepartmentOut]:
        return [
            DepartmentOut(
                id=d.id, name=d.name, description=d.description, location=d.location,
                phone_extension=d.phone_extension, accepts_appointments=d.accepts_appointments,
                specializations=[s.name for s in d.specializations],
            ) for d in self.repo.list_departments()
        ]

    def department_by_name(self, name: str) -> DepartmentOut:
        d = self.repo.get_department_by_name(name)
        if not d:
            raise NotFound(f"Department '{name}' not found", code="DEPARTMENT_NOT_FOUND")
        return DepartmentOut(
            id=d.id, name=d.name, description=d.description, location=d.location, phone_extension=d.phone_extension,
            accepts_appointments=d.accepts_appointments, specializations=[s.name for s in d.specializations],
        )

    def _to_out(self, d) -> DoctorOut:
        return DoctorOut(
            id=d.id, full_name=d.full_name, department=d.department.name, specialization=d.specialization.name,
            qualifications=d.qualifications, years_experience=d.years_experience, languages=d.languages,
            consultation_fee=d.consultation_fee, room=d.room, bio=d.bio,
            next_available=self.repo.next_open_slot(d.id, now() + timedelta(minutes=get_settings().booking_lead_minutes)),
        )

    def search(self, query: str = "", limit: int = 10) -> list[DoctorOut]:
        """Search doctors by specialty words, department, specialization or doctor name."""
        if len(query) > 200:
            raise ValidationFailed("Query too long")
        depts, leftovers = extract_search_terms(query)
        dept_ids = {d.id for d in self.repo.list_departments() if d.name in depts}
        # When a recognised specialty is present, ignore stray words (e.g. "tomorrow").
        tokens = [] if dept_ids else leftovers
        doctors = self.repo.search(dept_ids, tokens, limit)
        return [self._to_out(d) for d in doctors]

    def get(self, doctor_id: int) -> DoctorOut:
        d = self.repo.get(doctor_id)
        if not d:
            raise NotFound("Doctor not found", code="DOCTOR_NOT_FOUND")
        return self._to_out(d)

    def available_slots(self, doctor_id: int, date_from: datetime | None = None, date_to: datetime | None = None,
                        limit: int = 12) -> list[SlotOut]:
        """Open future slots for a doctor (respecting the booking lead time)."""
        if not self.repo.get(doctor_id):
            raise NotFound("Doctor not found", code="DOCTOR_NOT_FOUND")
        earliest = now() + timedelta(minutes=get_settings().booking_lead_minutes)
        start = max(date_from or earliest, earliest)
        end = date_to or (start + timedelta(days=get_settings().slot_horizon_days))
        limit = max(1, min(limit, 50))
        return [SlotOut(id=s.id, doctor_id=s.doctor_id, start_time=s.start_time, end_time=s.end_time)
                for s in self.repo.open_slots(doctor_id, start, end, limit)]
