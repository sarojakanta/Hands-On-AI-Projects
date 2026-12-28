"""SMTP e-mail provider (Gmail by default: smtp.gmail.com, SSL on port 465, App Password).

Sends a plain-text body with an HTML alternative. Returns the Message-ID as the provider id.
SMTP only reports acceptance by the server, so a sent e-mail is never marked "delivered".
"""
import smtplib
import socket
import ssl
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from app.integrations.delivery_errors import PermanentDeliveryError, TransientDeliveryError


class SmtpEmailSender:
    name = "smtp"

    def __init__(self, host: str, port: int, username: str, password: str, from_addr: str, from_name: str = "",
                 security: str = "ssl", timeout: float = 20.0):
        if not (host and from_addr and username and password):
            raise ValueError("SMTP needs a host, sender address, user name and password")
        self.host, self.port, self.security, self.timeout = host, port, security.lower(), timeout
        self.username = username
        self._password = password.replace(" ", "")  # Gmail shows App Passwords in groups of four
        self.from_addr, self.from_name = from_addr, from_name

    def _connect(self) -> smtplib.SMTP:
        context = ssl.create_default_context()
        if self.security == "ssl":
            return smtplib.SMTP_SSL(self.host, self.port, timeout=self.timeout, context=context)
        client = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
        if self.security == "starttls":
            client.starttls(context=context)
        return client

    def build(self, to: str, subject: str, text: str, html: str | None = None) -> EmailMessage:
        msg = EmailMessage()
        msg["From"] = formataddr((self.from_name, self.from_addr)) if self.from_name else self.from_addr
        msg["To"] = to
        msg["Subject"] = subject
        msg["Message-ID"] = make_msgid(domain=self.from_addr.split("@")[-1])
        msg.set_content(text)
        if html:
            msg.add_alternative(html, subtype="html")
        return msg

    def send(self, to: str, subject: str, text: str, html: str | None = None) -> str:
        msg = self.build(to, subject, text, html)
        try:
            with self._connect() as client:
                client.login(self.username, self._password)
                refused = client.send_message(msg)
        except smtplib.SMTPAuthenticationError as exc:
            raise PermanentDeliveryError("SMTP authentication failed (check EMAIL_FROM / EMAIL_APP_PASSWORD)") from exc
        except smtplib.SMTPRecipientsRefused as exc:
            codes = [code for code, _ in exc.recipients.values()]
            if codes and all(400 <= code < 500 for code in codes):  # e.g. 451 greylisting: try again later
                raise TransientDeliveryError(f"mail server deferred the recipient ({codes[0]})") from exc
            raise PermanentDeliveryError("recipient refused by the mail server") from exc
        except smtplib.SMTPSenderRefused as exc:
            raise PermanentDeliveryError("sender address refused by the mail server") from exc
        except smtplib.SMTPResponseException as exc:
            err = TransientDeliveryError if 400 <= exc.smtp_code < 500 else PermanentDeliveryError
            raise err(f"mail server replied {exc.smtp_code}") from exc
        except (smtplib.SMTPException, socket.timeout, TimeoutError, OSError) as exc:
            raise TransientDeliveryError(f"mail server unavailable ({type(exc).__name__})") from exc
        if refused:
            raise PermanentDeliveryError("recipient refused by the mail server")
        return msg["Message-ID"].strip("<>")
