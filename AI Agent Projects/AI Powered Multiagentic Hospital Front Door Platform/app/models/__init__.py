"""Import all models so ``Base.metadata`` is complete (Alembic autogenerate relies on this)."""
from app.models.appointment import Appointment
from app.models.conversation import Conversation, Message, UserSession
from app.models.hospital import AppointmentSlot, Department, Doctor, Specialization
from app.models.insurance import InsuranceProvider, InsuranceVerificationRequest, RequiredDocument
from app.models.notification import AuditLog, Notification
from app.models.patient import ConsentRecord, ContactVerification, Patient
from app.models.staff import Staff
from app.models.workflow import HumanApproval, SupportTicket

__all__ = [
    "Appointment", "AppointmentSlot", "AuditLog", "ConsentRecord", "ContactVerification", "Conversation",
    "Department", "Doctor", "HumanApproval", "InsuranceProvider", "InsuranceVerificationRequest", "Message",
    "Notification", "Patient", "RequiredDocument", "Specialization", "Staff", "SupportTicket", "UserSession",
]
