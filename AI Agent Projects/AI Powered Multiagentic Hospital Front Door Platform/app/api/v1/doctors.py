"""Public doctor, department and availability endpoints (no login required)."""
from datetime import datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.database.session import get_db
from app.schemas.doctor import DepartmentOut, DoctorOut, SlotOut
from app.services.doctor_service import DoctorService

router = APIRouter(tags=["doctors"])


@router.get("/departments", response_model=list[DepartmentOut])
def list_departments(db: Session = Depends(get_db)):
    return DoctorService(db).departments()


@router.get("/doctors", response_model=list[DoctorOut])
def search_doctors(q: str = Query("", max_length=200, description="Specialty, department or doctor name"),
                   limit: int = Query(10, ge=1, le=30), db: Session = Depends(get_db)):
    return DoctorService(db).search(q, limit)


@router.get("/doctors/{doctor_id}", response_model=DoctorOut)
def get_doctor(doctor_id: int, db: Session = Depends(get_db)):
    return DoctorService(db).get(doctor_id)


@router.get("/doctors/{doctor_id}/slots", response_model=list[SlotOut])
def doctor_slots(doctor_id: int, date_from: datetime | None = None, date_to: datetime | None = None,
                 limit: int = Query(12, ge=1, le=50), db: Session = Depends(get_db)):
    return DoctorService(db).available_slots(doctor_id, date_from, date_to, limit)
