"""Twilio SMS provider over its REST API (no SDK needed).

Authenticates with the Account SID and Auth Token, or with an API Key SID and secret. Sends from
``TWILIO_FROM_NUMBER`` or a Messaging Service. Returns the message SID. Twilio's "accepted/queued"
only means it took the message; it is recorded as "sent", never "delivered".
"""
import httpx

from app.integrations.delivery_errors import PermanentDeliveryError, TransientDeliveryError

# Twilio error codes where retrying cannot help.
PERMANENT_CODES = {
    20003: "authentication failed (check TWILIO_ACCOUNT_SID / TWILIO_AUTH_TOKEN)",
    21211: "invalid 'To' phone number",
    21408: "SMS to this country is not enabled on the Twilio account",
    21606: "the 'From' number cannot send SMS",
    21608: "trial account: the number is not verified in the Twilio console",
    21610: "the recipient replied STOP (opted out)",
    21612: "this 'From' number cannot reach the recipient",
    21614: "the 'To' number is not a mobile number",
    21660: "the 'From' number does not belong to this account",
    572002: "trial account: TWILIO_FROM_NUMBER must be the trial number Twilio assigned to this verified recipient",
    572006: "trial account: only Twilio's predefined templates can be sent; upgrade the account to send custom text",
}


# Twilio trial accounts may only send predefined templates: the Body is the template name and Twilio sends
# its own example text (https://www.twilio.com/docs/usage/trials/try-out-sms). SMS_PROVIDER=twilio_trial
# sends this one template for every app SMS, to test real delivery before the account is upgraded.
TRIAL_TEMPLATE = "sms_appointment_reminders"


class TwilioSmsSender:
    name = "twilio"

    def __init__(self, account_sid: str, auth_token: str = "", from_number: str = "", messaging_service_sid: str = "",
                 api_key_sid: str = "", api_key_secret: str = "", base_url: str = "https://api.twilio.com",
                 timeout: float = 15.0, transport: httpx.BaseTransport | None = None, trial: bool = False):
        if not account_sid or not (auth_token or (api_key_sid and api_key_secret)):
            raise ValueError("Twilio needs TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN (or an API key and secret)")
        if not (from_number or messaging_service_sid):
            raise ValueError("Twilio needs TWILIO_FROM_NUMBER or TWILIO_MESSAGING_SERVICE_SID")
        self.account_sid = account_sid
        self._auth = (api_key_sid, api_key_secret) if api_key_sid and api_key_secret else (account_sid, auth_token)
        self.from_number, self.messaging_service_sid = from_number, messaging_service_sid
        self.url = f"{base_url.rstrip('/')}/2010-04-01/Accounts/{account_sid}/Messages.json"
        self.timeout, self._transport = timeout, transport
        self.trial = trial
        if trial:
            self.name = "twilio_trial"

    def send(self, to: str, body: str) -> str:
        """Send ``body``; in trial mode Twilio's standard template is sent instead (our text stays in history)."""
        data = {"To": to, "Body": TRIAL_TEMPLATE if self.trial else body}
        if self.messaging_service_sid:
            data["MessagingServiceSid"] = self.messaging_service_sid
        else:
            data["From"] = self.from_number
        try:
            with httpx.Client(timeout=self.timeout, transport=self._transport) as client:
                resp = client.post(self.url, data=data, auth=self._auth)
        except httpx.TimeoutException as exc:
            raise TransientDeliveryError("Twilio did not answer in time") from exc
        except httpx.HTTPError as exc:
            raise TransientDeliveryError(f"cannot reach Twilio ({type(exc).__name__})") from exc
        try:
            payload = resp.json()
        except ValueError:
            payload = {}
        if resp.status_code in (200, 201) and payload.get("sid"):
            if payload.get("status") in ("failed", "undelivered"):
                raise PermanentDeliveryError(f"Twilio rejected the message (error {payload.get('error_code')})")
            return str(payload["sid"])
        code = payload.get("code")
        if code in PERMANENT_CODES:
            raise PermanentDeliveryError(f"Twilio {code}: {PERMANENT_CODES[code]}")
        if resp.status_code in (401, 403):
            raise PermanentDeliveryError(f"Twilio refused the credentials (HTTP {resp.status_code})")
        if resp.status_code == 429 or resp.status_code >= 500:
            raise TransientDeliveryError(f"Twilio is busy or unavailable (HTTP {resp.status_code})")
        # Never include the response body: it can echo the phone number and message.
        raise PermanentDeliveryError(f"Twilio rejected the message (HTTP {resp.status_code}, code {code})")
