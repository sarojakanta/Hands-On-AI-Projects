"""HTTP-level protections: client IP behind trusted proxies, request body limit, response headers."""

from __future__ import annotations

import ipaddress
import json
from collections.abc import Iterable

from starlette.types import ASGIApp, Message, Receive, Scope, Send


def _is_trusted(host: str | None, trusted: Iterable[str]) -> bool:
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host in set(trusted)
    for entry in trusted:
        try:
            if ip in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            continue
    return False


def resolve_client_ip(peer: str | None, forwarded_for: str | None, trusted: Iterable[str]) -> str | None:
    """The real client IP. ``X-Forwarded-For`` is used only when the direct peer is a trusted proxy;
    then the right-most address that is not itself a trusted proxy is the client (entries to its left
    can be forged by the client)."""
    trusted = list(trusted)
    if not trusted or not forwarded_for or not _is_trusted(peer, trusted):
        return peer
    hops = [h.strip() for h in forwarded_for.split(",") if h.strip()]
    for hop in reversed(hops):
        if not _is_trusted(hop, trusted):
            try:
                return str(ipaddress.ip_address(hop))
            except ValueError:
                return peer  # garbage header: fall back to the proxy address
    return peer


class BodyTooLarge(Exception):
    pass


class BodySizeLimitMiddleware:
    """Rejects request bodies above a limit with 413, before the route or multipart parser reads them.

    Checks ``Content-Length`` first, then counts streamed chunks (bodies sent without a length).
    ``large_paths`` maps a path prefix to its own larger limit (document uploads).
    """

    def __init__(self, app: ASGIApp, *, default_limit: int, large_paths: dict[str, int] | None = None) -> None:
        self.app = app
        self.default_limit = default_limit
        self.large_paths = large_paths or {}

    def limit_for(self, path: str) -> int:
        for prefix, limit in self.large_paths.items():
            if path.startswith(prefix):
                return limit
        return self.default_limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = self.limit_for(scope.get("path", ""))
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    if int(value) > limit:
                        await _reject(send, limit)
                        return
                except ValueError:
                    await _reject(send, limit, status=400, detail="Invalid Content-Length")
                    return
        received = 0
        started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise BodyTooLarge
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except BodyTooLarge:
            if not started:
                await _reject(send, limit)


async def _reject(send: Send, limit: int, *, status: int = 413, detail: str | None = None) -> None:
    body = json.dumps({"detail": detail or f"Request body too large (limit {limit // 1024} KB)"}).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                            (b"x-content-type-options", b"nosniff"), (b"cache-control", b"no-store")]})
    await send({"type": "http.response.body", "body": body})


DOC_PATHS = ("/docs", "/openapi.json")


def security_headers(path: str, *, production: bool) -> dict[str, str]:
    headers = {
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Cross-Origin-Opener-Policy": "same-origin",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
    }
    if not path.startswith(DOC_PATHS):
        # JSON API: nothing may load or frame it. Swagger UI (development only) needs scripts, so it is exempt.
        headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
        headers["Cache-Control"] = "no-store"
    if production:
        headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return headers
