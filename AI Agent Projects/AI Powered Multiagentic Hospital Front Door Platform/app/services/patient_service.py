"""Patient intake and simulated OTP contact verification.

Design notes
* Only name, mobile number and optional e-mail are collected (data minimization).
* The response never reveals whether a phone number already belongs to a patient.
* An existing patient's stored name is never overwritten by an unverified visitor.
* OTP codes are stored as keyed HMACs, expire, have an attempt limit, a resend cooldown and an hourly cap.
"""
import re
import secrets
from datetime import timedelta

from sqlalchemy.orm import Session

from app.core.clock import now
from app.core.config import get_settings
from app.core.errors import NotFound, RateLimited, Unauthorized, ValidationFailed
from app.models import ContactVerification, Patient
from app.repositories.patients import PatientRepository, SessionRepository, VerificationRepository
from app.security.audit import audit
from app.security.authentication import hmac_digest
from app.security.authorization import Principal
from app.security.consent import audit_consent, record_consent
from app.security.masking import mask_email, mask_phone
from app.services.notification_service import NotificationService

NAME_RE = re.compile(r"^[A-Za-z][A-Za-z .'\-]{1,79}$")
EMAIL_RE = re.compile(r"^[\w.+-]{1,64}@[\w-]+(\.[\w-]+)+$")


def normalize_phone(raw: str, default_cc: str | None = None) -> str:
    """Normalize to ``+<digits>``. Ten-digit numbers get the default country code."""
    cc = default_cc or get_settings().default_country_code
    digits = re.sub(r"[^\d+]", "", raw or "")
    if digits.startswith("00"):
        digits = "+" + digits[2:]
    if not digits.startswith("+"):
        digits = digits.lstrip("0")
        if len(digits) == 10:
            digits = cc + digits
        else:
            digits = "+" + digits
    if not re.fullmatch(r"\+\d{8,15}", digits):
        raise ValidationFailed("Please enter a valid mobile number", code="INVALID_PHONE")
    return digits


def validate_name(name: str) -> str:
    name = re.sub(r"\s+", " ", (name or "").strip())
    if not NAME_RE.fullmatch(name):
        raise ValidationFailed("Please enter your full name using letters only", code="INVALID_NAME")
    return name.title() if name.islower() or name.isupper() else name


def validate_email(email: str | None) -> str | None:
    if not email:
        return None
    email = email.strip().lower()
    if not EMAIL_RE.fullmatch(email) or len(email) > 160:
        raise ValidationFailed("Please enter a valid e-mail address", code="INVALID_EMAIL")
    return email


class PatientService:
    def __init__(self, db: Session):
        self.db = db
        self.patients = PatientRepository(db)
        self.sessions = SessionRepository(db)
        self.verifications = VerificationRepository(db)
        self.settings = get_settings()

    def _session(self, session_id: str):
        s = self.sessions.get(session_id)
        if s is None or s.revoked or s.expires_at < now():
            raise Unauthorized("Session expired", code="SESSION_INVALID")
        return s

    # ------------------------------------------------------------ intake
    def create_intake(self, session_id: str, full_name: str, phone: str, email: str | None = None,
                      consent: bool = False) -> dict:
        if not consent:
            raise ValidationFailed("Consent is needed to use your contact details", code="CONSENT_REQUIRED")
        name, phone, email = validate_name(full_name), normalize_phone(phone), validate_email(email)
        s = self._session(session_id)
        patient = self.patients.by_phone_and_name(phone, name)  # a new name on a known number = a family member
        if patient is None:
            patient = self.patients.add(Patient(full_name=name, phone=phone, email=email))
        # Changing identity inside a session drops any earlier verification.
        if s.verified_patient_id and s.verified_patient_id != patient.id:
            s.verified_patient_id = s.verified_at = s.verification_expires_at = None
        s.pending_patient_id = patient.id
        record_consent(self.db, session_id, "appointment_contact", True, patient.id)
        self.db.commit()
        audit_consent(session_id, "appointment_contact", True)
        audit("patient_intake_created", actor_type="patient_session", actor_id=session_id, resource_type="patient",
              resource_id=patient.id)
        already = s.verified_patient_id == patient.id and s.verification_expires_at and s.verification_expires_at > now()
        return {"status": "verified" if already else "pending_verification", "phone_masked": mask_phone(phone)}

    # --------------------------------------------------------------- OTP
    def request_otp(self, session_id: str, channel: str = "sms") -> dict:
        if channel != "sms":
            raise ValidationFailed("Only SMS verification is supported", code="UNSUPPORTED_CHANNEL")
        s = self._session(session_id)
        if not s.pending_patient_id:
            raise ValidationFailed("Please share your name and mobile number first", code="INTAKE_REQUIRED")
        current = now()
        last = self.verifications.last_for_session(session_id)
        cooldown = self.settings.otp_resend_cooldown_seconds
        if last and cooldown and (current - last.created_at).total_seconds() < cooldown:
            raise RateLimited("Please wait before requesting another code",
                              details={"retry_after_seconds": cooldown - int((current - last.created_at).total_seconds())})
        patient = self.patients.get(s.pending_patient_id)
        # Limit per mobile number, so adding family members can't be used to send more codes.
        if self.verifications.sends_since(patient.phone, current - timedelta(hours=1)) >= self.settings.otp_max_sends_per_hour:
            audit("otp_rate_limited", outcome="denied", actor_type="patient_session", actor_id=session_id)
            raise RateLimited("Too many codes requested. Please try again later or contact the front desk.")
        self.verifications.expire_pending(session_id)
        code = f"{secrets.randbelow(10**6):06d}"
        cv = self.verifications.add(ContactVerification(
            session_id=session_id, patient_id=patient.id, channel=channel,
            code_hash=hmac_digest("otp", session_id, str(patient.id), code),
            expires_at=current + timedelta(seconds=self.settings.otp_ttl_seconds)))
        self.db.commit()
        notifier = NotificationService(self.db)
        # OTP_DELIVERY=twilio sends a real SMS; demo (default) uses the simulated provider. A real SMS is
        # only possible when Twilio is configured, otherwise the code would be lost: fall back to demo.
        real = (self.settings.otp_delivery.strip().lower() == "twilio"
                and notifier.gateway.provider_for("sms") == "twilio")
        notification = notifier.send_otp(patient, code, session_id, self.settings.otp_ttl_seconds, simulate=not real)
        delivered = notification.status == "sent"
        delivery = "sms" if real and delivered else "fallback" if real else "simulated"
        audit("otp_sent", actor_type="patient_session", actor_id=session_id, resource_type="contact_verification",
              resource_id=cv.id, details={"delivery": notification.status, "mode": delivery})
        result = {"sent": delivered, "channel": channel, "phone_masked": mask_phone(patient.phone),
                  "expires_in_seconds": self.settings.otp_ttl_seconds, "delivery": delivery}
        if self.settings.demo_show_otp and delivery != "sms":
            result["demo_code"] = code  # demo mode, or the real SMS failed: shown on screen (DEMO_SHOW_OTP)
        return result

    def verify_otp(self, session_id: str, code: str) -> dict:
        s = self._session(session_id)
        code = (code or "").strip()
        if not re.fullmatch(r"\d{6}", code):
            raise ValidationFailed("The code has 6 digits", code="OTP_INVALID")
        cv = self.verifications.latest_pending(session_id)
        if cv is None:
            raise ValidationFailed("Please request a verification code first", code="OTP_NOT_REQUESTED")
        if cv.expires_at < now():
            cv.status = "expired"
            self.db.commit()
            raise ValidationFailed("That code has expired. Please request a new one.", code="OTP_EXPIRED")
        expected = hmac_digest("otp", session_id, str(cv.patient_id), code)
        if not secrets.compare_digest(expected, cv.code_hash):
            cv.attempts += 1
            remaining = self.settings.otp_max_attempts - cv.attempts
            if remaining <= 0:
                cv.status = "failed"
            self.db.commit()  # persist the attempt before raising
            audit("otp_failed", outcome="denied", actor_type="patient_session", actor_id=session_id,
                  resource_type="contact_verification", resource_id=cv.id, details={"remaining": max(remaining, 0)})
            if remaining <= 0:
                raise ValidationFailed("Too many wrong codes. Please request a new code.", code="OTP_LOCKED")
            raise ValidationFailed("That code is not correct", code="OTP_INVALID", details={"attempts_remaining": remaining})
        current = now()
        cv.status, cv.verified_at = "verified", current
        s.verified_patient_id = cv.patient_id
        s.verified_at = current
        s.verification_expires_at = current + timedelta(minutes=self.settings.verification_ttl_minutes)
        patient = self.patients.get(cv.patient_id)
        patient.phone_verified_at = current
        self.db.commit()
        audit("otp_verified", actor_type="patient_session", actor_id=session_id, resource_type="patient",
              resource_id=patient.id)
        return {"verified": True, "first_name": patient.full_name.split()[0],
                "verified_until": s.verification_expires_at.isoformat()}

    # ----------------------------------------------------------- profile
    def profile(self, principal: Principal) -> dict:
        if principal.patient_id is None:
            raise ValidationFailed("Verified patient required", code="VERIFICATION_REQUIRED")
        p = self.patients.get(principal.patient_id)
        if p is None:
            raise NotFound("Patient not found")
        return {"first_name": p.full_name.split()[0], "phone_masked": mask_phone(p.phone),
                "email_masked": mask_email(p.email) if p.email else None}

    def update_contact(self, principal: Principal, email: str | None) -> dict:
        """Verified patients may update their e-mail. Phone changes need a new OTP flow at the front desk."""
        if principal.patient_id is None:
            raise ValidationFailed("Verified patient required", code="VERIFICATION_REQUIRED")
        p = self.patients.get(principal.patient_id)
        p.email = validate_email(email)
        self.db.commit()
        audit("patient_contact_updated", actor_type=principal.actor_type, actor_id=principal.actor_id,
              resource_type="patient", resource_id=p.id, details={"field": "email"})
        return self.profile(principal)
