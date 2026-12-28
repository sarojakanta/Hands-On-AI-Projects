"""Local stand-ins for an SMTP server and the Twilio API (simulation and automated tests only).

Nothing leaves the machine. ``FakeSmtpServer`` speaks enough SMTP (EHLO, AUTH PLAIN/LOGIN, MAIL, RCPT,
DATA, QUIT) for ``smtplib``; ``FakeTwilioServer`` answers ``POST /2010-04-01/Accounts/<sid>/Messages.json``
like Twilio. Both record what they received and can be told to fail, to exercise retries and errors.
"""
import base64
import json
import socket
import socketserver
import threading
import uuid
from email import message_from_bytes, policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs


# ------------------------------------------------------------------- SMTP
class FakeSmtpServer:
    """Plain (no TLS) SMTP server on 127.0.0.1. Use with SMTP_SECURITY=none."""

    def __init__(self, username: str = "sender@test.invalid", password: str = "app-password"):
        self.username, self.password = username, password
        self.messages: list[dict] = []
        self.fail_mode: str | None = None  # None | "auth" | "refuse_rcpt" | "temporary" | "drop"
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def reply(self, line: str) -> None:
                self.wfile.write((line + "\r\n").encode())

            def handle(self) -> None:
                if outer.fail_mode == "drop":
                    return  # close at once: the client sees a disconnect
                self.reply("220 fake.smtp ESMTP ready")
                authed, mail_from, rcpts = False, None, []
                while True:
                    raw = self.rfile.readline()
                    if not raw:
                        return
                    line = raw.decode(errors="replace").rstrip("\r\n")
                    cmd = line.split(" ", 1)[0].upper()
                    arg = line[len(cmd):].strip()
                    if cmd in ("EHLO", "HELO"):
                        self.wfile.write(b"250-fake.smtp\r\n250-AUTH PLAIN LOGIN\r\n250 OK\r\n")
                    elif cmd == "AUTH":
                        parts = arg.split()
                        if parts[0].upper() == "PLAIN":
                            blob = parts[1] if len(parts) > 1 else None
                            if blob is None:
                                self.reply("334 ")
                                blob = self.rfile.readline().decode().strip()
                            _, user, pwd = base64.b64decode(blob).decode().split("\0")
                        else:  # LOGIN
                            self.reply("334 VXNlcm5hbWU6")
                            user = base64.b64decode(self.rfile.readline().strip()).decode()
                            self.reply("334 UGFzc3dvcmQ6")
                            pwd = base64.b64decode(self.rfile.readline().strip()).decode()
                        if outer.fail_mode == "auth" or (user, pwd) != (outer.username, outer.password):
                            self.reply("535 5.7.8 Username and Password not accepted")
                        else:
                            authed = True
                            self.reply("235 2.7.0 Accepted")
                    elif cmd == "MAIL":
                        if not authed:
                            self.reply("530 5.7.0 Authentication required")
                            continue
                        mail_from, rcpts = arg, []
                        self.reply("250 OK")
                    elif cmd == "RCPT":
                        if outer.fail_mode == "refuse_rcpt":
                            self.reply("550 5.1.1 No such user")
                        elif outer.fail_mode == "temporary":
                            self.reply("451 4.3.0 Temporary failure, try again later")
                        else:
                            rcpts.append(arg)
                            self.reply("250 OK")
                    elif cmd == "DATA":
                        self.reply("354 End data with <CR><LF>.<CR><LF>")
                        data = bytearray()
                        while True:
                            chunk = self.rfile.readline()
                            if chunk in (b".\r\n", b".\n", b""):
                                break
                            data += chunk[1:] if chunk.startswith(b"..") else chunk
                        msg = message_from_bytes(bytes(data), policy=policy.default)
                        outer.messages.append({"from": mail_from, "rcpt": rcpts, "subject": str(msg["Subject"]),
                                               "to": str(msg["To"]), "message_id": str(msg["Message-ID"]),
                                               "text": msg.get_body(("plain",)).get_content(),
                                               "html": (msg.get_body(("html",)) or msg).get_content()})
                        self.reply("250 OK queued")
                    elif cmd == "QUIT":
                        self.reply("221 Bye")
                        return
                    elif cmd in ("RSET", "NOOP"):
                        self.reply("250 OK")
                    else:
                        self.reply("502 Command not implemented")

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = Server(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> "FakeSmtpServer":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()


# ----------------------------------------------------------------- Twilio
class FakeTwilioServer:
    """Twilio Messages API stand-in on 127.0.0.1. Use with TWILIO_BASE_URL=http://127.0.0.1:<port>."""

    def __init__(self, account_sid: str = "AC" + "0" * 32, auth_token: str = "test-token"):
        self.account_sid, self.auth_token = account_sid, auth_token
        self.messages: list[dict] = []
        self.fail_mode: str | None = None  # None | "auth" | "unverified" | "server_error" | "slow"
        self.slow_seconds = 3.0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:  # keep test output quiet
                pass

            def send_json(self, code: int, payload: dict) -> None:
                body = json.dumps(payload).encode()
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except ConnectionError:  # the client gave up (timeout test)
                    pass

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", 0))
                form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()}
                if outer.fail_mode == "slow":
                    threading.Event().wait(outer.slow_seconds)
                expected_path = f"/2010-04-01/Accounts/{outer.account_sid}/Messages.json"
                auth = self.headers.get("Authorization", "")
                good = "Basic " + base64.b64encode(f"{outer.account_sid}:{outer.auth_token}".encode()).decode()
                if self.path != expected_path:
                    return self.send_json(404, {"code": 20404, "message": "The requested resource was not found"})
                if outer.fail_mode == "auth" or auth != good:
                    return self.send_json(401, {"code": 20003, "message": "Authenticate"})
                if outer.fail_mode == "unverified":
                    return self.send_json(400, {"code": 21608, "message": "The number is unverified"})
                if outer.fail_mode == "server_error":
                    return self.send_json(503, {"code": 20500, "message": "Service unavailable"})
                if not form.get("To", "").startswith("+"):
                    return self.send_json(400, {"code": 21211, "message": "Invalid 'To' Phone Number"})
                sid = "SM" + uuid.uuid4().hex
                outer.messages.append({"sid": sid, **form})
                self.send_json(201, {"sid": sid, "status": "queued", "to": form.get("To")})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> "FakeTwilioServer":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
