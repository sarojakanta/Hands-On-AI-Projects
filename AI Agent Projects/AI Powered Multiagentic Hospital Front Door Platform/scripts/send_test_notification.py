"""Send a test e-mail and/or SMS, or run a full local simulation.

Usage (from the project folder):
    python scripts/send_test_notification.py --status
        Which providers are active (from .env). Prints no secrets.
    python scripts/send_test_notification.py --email                 # to sarojakanta16@gmail.com
    python scripts/send_test_notification.py --sms                   # to +919966697165
    python scripts/send_test_notification.py --email other@example.com --sms 98xxxxxxxx
        Real messages through Gmail SMTP / Twilio, as configured in .env. Recorded in the app's
        notification history (kind "test") and the audit log.
    python scripts/send_test_notification.py --simulate
        Nothing real is sent: starts a local SMTP server and a local Twilio stand-in, sends a test
        e-mail, a test SMS and a sample appointment confirmation through the real provider code,
        and prints exactly what was received. Writes nothing to the app database.
"""
import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DEFAULT_EMAIL = "sarojakanta16@gmail.com"
DEFAULT_PHONE = "+919966697165"


def show(label: str, status: str, detail: str = "") -> None:
    print(f"  {label:<26} {status:<9} {detail}")


def simulate() -> int:
    from scripts.notification_fakes import FakeSmtpServer, FakeTwilioServer

    with FakeSmtpServer() as smtp, FakeTwilioServer() as twilio:
        os.environ.update({
            "EMAIL_PROVIDER": "smtp", "SMTP_HOST": "127.0.0.1", "SMTP_PORT": str(smtp.port), "SMTP_SECURITY": "none",
            "EMAIL_FROM": smtp.username, "SMTP_USERNAME": smtp.username, "EMAIL_APP_PASSWORD": smtp.password,
            "SMS_PROVIDER": "twilio", "TWILIO_ACCOUNT_SID": twilio.account_sid, "TWILIO_AUTH_TOKEN": twilio.auth_token,
            "TWILIO_FROM_NUMBER": "+15005550006", "TWILIO_MESSAGING_SERVICE_SID": "", "TWILIO_API_KEY_SID": "",
            "TWILIO_API_KEY_SECRET": "", "TWILIO_BASE_URL": twilio.base_url, "NOTIFY_ALLOWED_RECIPIENTS": "",
        })
        from app.core.config import get_settings

        get_settings.cache_clear()
        from app.integrations.messaging import DeliveryError, build_gateway
        from app.services.notification_service import NotificationService
        from app.services.notification_templates import render

        gw = build_gateway()
        hospital = NotificationService._hospital()
        sample = {**hospital, "patient_name": "Ravi Kumar", "doctor_name": "Dr. Neha Kapoor",
                  "department_name": "Cardiology", "room": "204", "appointment_date": "Mon 29 Dec 2026",
                  "appointment_time": "10:30 AM", "appointment_reference": "APT-DEMO01"}
        print(f"Simulation (local SMTP on port {smtp.port}, local Twilio at {twilio.base_url}); nothing real is sent.\n")
        failures = 0
        for event, values in (("test", hospital), ("confirmation", sample)):
            for channel, to in (("email", DEFAULT_EMAIL), ("sms", DEFAULT_PHONE)):
                msg = render(event, channel, values)
                try:
                    mid = gw.send(channel, to, msg.subject, msg.text, msg.html)
                    show(f"{event} {channel}", "sent", f"provider={gw.provider_for(channel)} id={mid[:40]}")
                except DeliveryError as exc:
                    failures += 1
                    show(f"{event} {channel}", "failed", str(exc))
        print("\nReceived by the local SMTP server:")
        for m in smtp.messages:
            print(f"  To: {m['to']}  Subject: {m['subject']}")
            print("    " + m["text"].strip().replace("\n", "\n    "))
        print("\nReceived by the local Twilio stand-in:")
        for m in twilio.messages:
            print(f"  To: {m['To']}  From: {m['From']}\n    {m['Body']}")
        ok = len(smtp.messages) == 2 and len(twilio.messages) == 2 and not failures
        print("\nSimulation " + ("PASSED" if ok else "FAILED"))
        return 0 if ok else 1


def status() -> int:
    from app.core.config import get_settings
    from app.integrations.messaging import build_gateway

    s = get_settings()
    gw = build_gateway(s)
    print(f"  E-mail provider : {gw.provider_for('email')}  (sender: {s.email_from or 'not set'}, "
          f"app password: {'set' if s.email_app_password.get_secret_value() else 'not set'}, "
          f"server: {s.smtp_host}:{s.smtp_port} {s.smtp_security})")
    print(f"  SMS provider    : {gw.provider_for('sms')}  (account: {'set' if s.twilio_account_sid else 'not set'}, "
          f"auth: {'set' if s.twilio_auth_token.get_secret_value() or s.twilio_api_key_sid else 'not set'}, "
          f"from: {'set' if s.twilio_from_number or s.twilio_messaging_service_sid else 'not set'})")
    print(f"  Allow-list      : {', '.join(sorted(gw.allowed)) if gw.allowed else 'off (anyone)'}")
    print(f"  OTP delivery    : {s.otp_delivery}")
    print("  'mock' means simulated: add the settings to .env to use the real provider.")
    return 0


def send_real(email: str | None, phone: str | None) -> int:
    from app.database.init import init_database
    from app.database.session import session_scope
    from app.services.notification_service import NotificationService
    from app.services.patient_service import normalize_phone, validate_email

    init_database()  # applies pending migrations; harmless when up to date
    failures = 0
    with session_scope() as db:
        svc = NotificationService(db)
        for channel, to in (("email", email), ("sms", phone)):
            if not to:
                continue
            to = validate_email(to) if channel == "email" else normalize_phone(to)
            n = svc.send_test(channel, to, actor_id="script:send_test_notification")
            failures += n.status != "sent"
            detail = f"provider={n.provider_name}" + (f" id={n.provider_message_id[:40]}" if n.provider_message_id
                                                      else f" reason={n.failure_reason}")
            show(f"test {channel} to {n.recipient_masked}", n.status, detail)
    if failures:
        print("\nSee the reason above. 'mock' means the provider is not configured in .env (nothing was sent).")
    else:
        print("\n'sent' means the provider accepted the message; check the inbox / phone for delivery.")
    return 1 if failures else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--email", nargs="?", const=DEFAULT_EMAIL, help=f"send a test e-mail (default {DEFAULT_EMAIL})")
    ap.add_argument("--sms", nargs="?", const=DEFAULT_PHONE, help=f"send a test SMS (default {DEFAULT_PHONE})")
    ap.add_argument("--simulate", action="store_true", help="local simulation; nothing real is sent")
    ap.add_argument("--status", action="store_true", help="show which providers are active")
    args = ap.parse_args()
    if args.simulate:
        return simulate()
    if args.status or not (args.email or args.sms):
        return status()
    return send_real(args.email, args.sms)


if __name__ == "__main__":
    sys.exit(main())
