"""Knowledge-base administration: upload files, import from a server folder, import from a URL.

The API process extracts and validates text; the hospital MCP server (which owns the vector
index) stores and indexes it. Only admins can call this (``knowledge:manage``).

Security
* Uploads: type allow-list, size limit, text extraction only (files are never executed or served).
* Server folder import: the path must resolve inside a configured ``KB_IMPORT_ROOTS`` folder;
  symlinks and other locations are refused, so the admin portal cannot read arbitrary files.
* URL import: http(s) only, no credentials in the URL, every resolved address must be public
  (no loopback/private/link-local/metadata addresses), redirects are re-checked, size and
  time are capped. This blocks server-side request forgery (SSRF) to internal services.
* Every document goes through the prompt-injection scan before it is indexed.
"""
import ipaddress
import socket
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from app.core.config import get_settings
from app.core.errors import AppError, ValidationFailed
from app.core.logging import get_logger
from app.mcp.client import MCPClient
from app.models import Staff
from app.rag.extraction import SUPPORTED_SUFFIXES, extract
from app.security.audit import audit
from app.security.authorization import Principal

log = get_logger(__name__)
KB_TOOL_TIMEOUT = 600.0
MAX_REDIRECTS = 3
MAX_FOLDER_FILES = 50
USER_AGENT = "SGen-Hospital-KB-Importer/1.0"


@dataclass
class ItemResult:
    name: str
    ok: bool
    document: dict | None = None
    code: str = ""
    message: str = ""

    def to_dict(self) -> dict:
        return {"name": self.name, "ok": self.ok, "document": self.document, "code": self.code, "message": self.message}


# ----------------------------------------------------------------- URL guard
def _is_public(ip: str) -> bool:
    addr = ipaddress.ip_address(ip)
    if addr.version == 6 and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return addr.is_global and not addr.is_multicast


def resolve_host(host: str) -> list[str]:
    """DNS lookup (separate function so tests can replace it)."""
    return sorted({info[4][0] for info in socket.getaddrinfo(host, None)})


def check_public_url(url: str) -> str:
    """Return the normalized URL or raise if it is not a safe public http(s) URL."""
    url = (url or "").strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ValidationFailed("Only http:// and https:// links are supported", code="KB_URL_SCHEME")
    if not parts.hostname:
        raise ValidationFailed("The link has no host name", code="KB_URL_INVALID")
    if parts.username or parts.password:
        raise ValidationFailed("Links with embedded credentials are not allowed", code="KB_URL_INVALID")
    if len(url) > 2000:
        raise ValidationFailed("The link is too long", code="KB_URL_INVALID")
    if get_settings().kb_url_allow_private:
        return url
    try:
        addresses = resolve_host(parts.hostname)
    except (socket.gaierror, UnicodeError) as exc:
        raise ValidationFailed("The host name could not be resolved", code="KB_URL_UNRESOLVED") from exc
    if not addresses or not all(_is_public(a) for a in addresses):
        raise ValidationFailed("Links to local or private network addresses are not allowed", code="KB_URL_BLOCKED")
    return url


def http_get(url: str, max_bytes: int, timeout: float,
             transport: httpx.BaseTransport | None = None) -> tuple[bytes, str, str]:
    """GET with manual redirects (each hop re-checked). Returns (body, final_url, content_type)."""
    current = url
    with httpx.Client(timeout=timeout, follow_redirects=False, headers={"User-Agent": USER_AGENT},
                      transport=transport) as client:
        for _ in range(MAX_REDIRECTS + 1):
            current = check_public_url(current)
            with client.stream("GET", current) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if not location:
                        raise ValidationFailed("The site sent an invalid redirect", code="KB_URL_FETCH")
                    current = urljoin(current, location)
                    continue
                if resp.status_code >= 400:
                    raise ValidationFailed(f"The site answered HTTP {resp.status_code}", code="KB_URL_FETCH")
                declared = int(resp.headers.get("content-length") or 0)
                if declared > max_bytes:
                    raise ValidationFailed("The linked document is too large", code="KB_TOO_LARGE")
                body = bytearray()
                for chunk in resp.iter_bytes():
                    body.extend(chunk)
                    if len(body) > max_bytes:
                        raise ValidationFailed("The linked document is too large", code="KB_TOO_LARGE")
                return bytes(body), current, resp.headers.get("content-type", "")
    raise ValidationFailed("Too many redirects", code="KB_URL_FETCH")


# -------------------------------------------------------------- folder guard
def resolve_import_path(raw: str) -> Path:
    """Resolve ``raw`` and make sure it is inside one of the configured import roots."""
    if not raw or not raw.strip():
        raise ValidationFailed("Enter a file or folder path", code="KB_PATH_INVALID")
    candidate = Path(raw.strip().strip('"'))
    roots = [r.resolve() for r in get_settings().kb_import_paths]
    if not candidate.is_absolute() and roots:
        candidate = roots[0] / candidate
    try:
        resolved = candidate.resolve(strict=True)
    except (FileNotFoundError, OSError) as exc:
        raise ValidationFailed("That file or folder does not exist", code="KB_PATH_NOT_FOUND") from exc
    if candidate.is_symlink() or not any(resolved == r or resolved.is_relative_to(r) for r in roots):
        raise ValidationFailed("Imports are only allowed from the configured import folders: "
                               + "; ".join(str(r) for r in roots), code="KB_PATH_FORBIDDEN")
    return resolved


class KnowledgeBaseService:
    def __init__(self, mcp: MCPClient, staff: Staff):
        self.mcp = mcp
        self.staff = staff
        self.settings = get_settings()
        self.principal = Principal(session_id=f"staff-{staff.id}", agent="staff_console", role="staff",
                                   staff_id=staff.id, staff_role=staff.role)

    async def _tool(self, name: str, **args) -> dict:
        res = await self.mcp.call_tool(name, args, self.principal, timeout=KB_TOOL_TIMEOUT)
        return res.unwrap()

    def _audit(self, action: str, outcome: str, details: dict) -> None:
        audit(action, outcome=outcome, actor_type="staff", actor_id=f"staff:{self.staff.id}",
              resource_type="knowledge_base", resource_id=str(details.get("filename") or details.get("name", ""))[:60],
              details=details)

    async def _add(self, name: str, data: bytes, content_type: str | None, doc_type: str, category: str,
                   origin: str, source_ref: str, title: str | None = None) -> ItemResult:
        try:
            if len(data) > self.settings.kb_max_file_mb * 1024 * 1024:
                raise ValidationFailed(f"The file is larger than {self.settings.kb_max_file_mb} MB", code="KB_TOO_LARGE")
            extracted = extract(data, name, content_type)
            doc = (await self._tool("add_knowledge_document", title=(title or extracted.title)[:150],
                                    text=extracted.text, doc_type=doc_type, category=category or "general",
                                    origin=origin, source_ref=source_ref[:300],
                                    uploaded_by=f"{self.staff.full_name} ({self.staff.email})"))["document"]
        except AppError as exc:
            self._audit("kb_document_rejected", "denied" if exc.status_code in (403, 409, 422) else "failure",
                        {"name": name, "origin": origin, "code": exc.code})
            return ItemResult(name, False, code=exc.code, message=exc.message)
        self._audit("kb_document_added", "success", {"name": name, "filename": doc["filename"], "origin": origin,
                                                     "doc_type": doc_type, "chunks": doc["chunks"]})
        return ItemResult(name, True, document=doc)

    # ------------------------------------------------------------ operations
    async def stats(self) -> dict:
        return await self._tool("get_knowledge_base_stats")

    async def upload_files(self, files: list[tuple[str, bytes, str | None]], doc_type: str, category: str) -> list[dict]:
        if not files:
            raise ValidationFailed("Choose at least one file", code="KB_NO_FILES")
        if len(files) > 20:
            raise ValidationFailed("Upload at most 20 files at a time", code="KB_TOO_MANY_FILES")
        return [(await self._add(Path(n).name, d, t, doc_type, category, "upload", Path(n).name)).to_dict()
                for n, d, t in files]

    async def import_path(self, raw_path: str, doc_type: str, category: str) -> list[dict]:
        path = resolve_import_path(raw_path)
        if path.is_dir():
            files = sorted(p for p in path.iterdir()
                           if p.is_file() and not p.is_symlink() and p.suffix.lower() in SUPPORTED_SUFFIXES)
            if not files:
                raise ValidationFailed("The folder has no supported files (.md .txt .html .pdf .docx)",
                                       code="KB_NO_FILES")
            if len(files) > MAX_FOLDER_FILES:
                raise ValidationFailed(f"The folder has more than {MAX_FOLDER_FILES} files; import a smaller folder",
                                       code="KB_TOO_MANY_FILES")
        else:
            files = [path]
        results = []
        for f in files:
            if f.stat().st_size > self.settings.kb_max_file_mb * 1024 * 1024:
                results.append(ItemResult(f.name, False, code="KB_TOO_LARGE",
                                          message=f"The file is larger than {self.settings.kb_max_file_mb} MB").to_dict())
                continue
            results.append((await self._add(f.name, f.read_bytes(), None, doc_type, category, "disk", str(f))).to_dict())
        return results

    async def import_url(self, url: str, doc_type: str, category: str, title: str | None = None) -> list[dict]:
        name = url.strip()[:120]
        try:
            body, final_url, content_type = http_get(check_public_url(url), self.settings.kb_max_file_mb * 1024 * 1024,
                                                     self.settings.kb_url_timeout_seconds)
        except AppError as exc:
            self._audit("kb_document_rejected", "denied", {"name": name, "origin": "url", "code": exc.code})
            return [ItemResult(name, False, code=exc.code, message=exc.message).to_dict()]
        except httpx.HTTPError as exc:
            self._audit("kb_document_rejected", "failure", {"name": name, "origin": "url", "code": "KB_URL_FETCH"})
            return [ItemResult(name, False, code="KB_URL_FETCH",
                               message=f"The link could not be downloaded ({type(exc).__name__})").to_dict()]
        # The file type comes from the URL's extension or, failing that, the Content-Type header.
        path_name = Path(urlsplit(final_url).path).name or "page"
        return [(await self._add(path_name, body, content_type, doc_type, category, "url", final_url, title)).to_dict()]

    async def delete(self, filename: str) -> dict:
        result = await self._tool("remove_knowledge_document", filename=filename)
        self._audit("kb_document_deleted", "success", {"filename": filename})
        return result

    async def rebuild(self) -> dict:
        result = await self._tool("rebuild_knowledge_base")
        self._audit("kb_rebuilt", "success", {"documents": result["documents"], "chunks": result["chunks"]})
        return result
