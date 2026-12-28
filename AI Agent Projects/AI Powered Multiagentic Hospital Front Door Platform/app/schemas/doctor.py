"""Doctor, department and slot schemas."""
from datetime import datetime

from pydantic import BaseModel


class DepartmentOut(BaseModel):
    id: int
    name: str
    description: str
    location: str
    phone_extension: str
    accepts_appointments: bool
    specializations: list[str] = []


class SlotOut(BaseModel):
    id: int
    doctor_id: int
    start_time: datetime
    end_time: datetime


class DoctorOut(BaseModel):
    id: int
    full_name: str
    department: str
    specialization: str
    qualifications: str
    years_experience: int
    languages: str
    consultation_fee: int
    room: str
    bio: str = ""
    next_available: datetime | None = None
