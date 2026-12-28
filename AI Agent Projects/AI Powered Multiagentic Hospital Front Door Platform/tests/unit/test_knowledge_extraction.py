"""Knowledge-base upload: text extraction, URL (SSRF) guard and server-folder guard."""
import io

import httpx
import pytest

from app.core.config import get_settings
from app.core.errors import ValidationFailed
from app.rag.extraction import extract
from app.rag.knowledge_store import slugify
from app.services import knowledge_service as ks

BODY = "The hydrotherapy pool in Block E opens at 06:30 for registered rehabilitation patients."


def make_pdf(text: str) -> bytes:
    """A minimal valid one-page PDF with a text layer."""
    content = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
               b"/Resources << /Font << /F1 5 0 R >> >> >>",
               b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = b"%PDF-1.4\n", []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (len(objects) + 1, xref)
    return out


def make_docx() -> bytes:
    import docx

    d = docx.Document()
    d.core_properties.title = "Rehabilitation Services"
    d.add_heading("Hydrotherapy", 1)
    d.add_paragraph(BODY)
    t = d.add_table(rows=1, cols=2)
    t.rows[0].cells[0].text, t.rows[0].cells[1].text = "Pool", "06:30-20:00"
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


# ------------------------------------------------------------------ extraction
def test_markdown_front_matter_is_replaced_but_title_kept():
    r = extract(f"---\ntitle: Rehab Pool\napproved: false\norigin: hacked\n---\n## Hours\n{BODY}".encode(), "x.md")
    assert r.title == "Rehab Pool" and "approved" not in r.text and r.text.startswith("## Hours")


def test_text_file_title_from_name():
    r = extract(BODY.encode("cp1252"), "rehab_pool_hours.txt")
    assert r.title == "Rehab Pool Hours" and "06:30" in r.text


def test_html_strips_scripts_navigation_and_keeps_headings():
    page = (b"<html><head><title>Ignore</title><script>steal()</script><style>p{}</style></head><body>"
            b"<nav>Home | About</nav><main><h1>Rehabilitation</h1><h2>Pool</h2><p>" + BODY.encode() +
            b"</p><ul><li>Bring a towel</li></ul></main><footer>(c)</footer></body></html>")
    r = extract(page, "page", "text/html; charset=utf-8")
    assert r.title == "Rehabilitation"
    assert "## Pool" in r.text and "- Bring a towel" in r.text and "06:30" in r.text
    assert "steal" not in r.text and "Home | About" not in r.text and "(c)" not in r.text


def test_pdf_text_layer():
    r = extract(make_pdf("Hydrotherapy pool opens at 06:30 for registered rehabilitation patients"), "rehab.pdf")
    assert "06:30" in r.text and r.kind == "pdf"


def test_docx_headings_paragraphs_and_tables():
    r = extract(make_docx(), "rehab.docx")
    assert r.title == "Rehabilitation Services"
    assert "## Hydrotherapy" in r.text and "06:30 for registered" in r.text and "Pool | 06:30-20:00" in r.text


@pytest.mark.parametrize("data,name,code", [
    (b"MZ\x90\x00binary", "tool.exe", "KB_UNSUPPORTED_TYPE"),
    (b"short", "x.txt", "KB_NO_TEXT"),
    (make_pdf(""), "scan.pdf", "KB_NO_TEXT"),
    (b"%PDF-1.4 not really a pdf", "broken.pdf", "KB_UNREADABLE"),
    (b"PK\x03\x04 not a docx", "broken.docx", "KB_UNREADABLE"),
])
def test_unusable_files_are_rejected(data, name, code):
    with pytest.raises(ValidationFailed) as exc:
        extract(data, name)
    assert exc.value.code == code


def test_slugify():
    assert slugify("Rehab Pool: Hours & Rules!") == "rehab-pool-hours-rules"
    assert slugify("../../etc/passwd") == "etc-passwd"
    assert slugify("???") == "document"


# ------------------------------------------------------------------ URL guard
@pytest.fixture
def dns(monkeypatch):
    table = {"hospital.example": ["93.184.216.34"], "internal.example": ["10.1.2.3"],
             "mixed.example": ["93.184.216.34", "192.168.1.5"]}
    monkeypatch.setattr(ks, "resolve_host", lambda host: table.get(host, ["127.0.0.1"] if host == "localhost" else [host]))


@pytest.mark.parametrize("url,code", [
    ("ftp://hospital.example/x", "KB_URL_SCHEME"), ("file:///C:/Windows/win.ini", "KB_URL_SCHEME"),
    ("http://user:pass@hospital.example/", "KB_URL_INVALID"), ("http://localhost:8000/admin", "KB_URL_BLOCKED"),
    ("http://127.0.0.1/", "KB_URL_BLOCKED"), ("http://169.254.169.254/latest/meta-data", "KB_URL_BLOCKED"),
    ("http://internal.example/", "KB_URL_BLOCKED"), ("http://mixed.example/", "KB_URL_BLOCKED"),
    ("http://[::1]/", "KB_URL_BLOCKED"), ("http://0.0.0.0/", "KB_URL_BLOCKED"),
])
def test_unsafe_urls_are_blocked(dns, url, code):
    with pytest.raises(ValidationFailed) as exc:
        ks.check_public_url(url)
    assert exc.value.code == code


def test_public_url_allowed(dns):
    assert ks.check_public_url("https://hospital.example/visiting") == "https://hospital.example/visiting"


def test_redirect_to_internal_address_is_blocked(dns):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "hospital.example":
            return httpx.Response(302, headers={"location": "http://internal.example/secrets"})
        return httpx.Response(200, text="secret")

    with pytest.raises(ValidationFailed) as exc:
        ks.http_get("https://hospital.example/page", 1000, 5, transport=httpx.MockTransport(handler))
    assert exc.value.code == "KB_URL_BLOCKED"


def test_download_size_is_capped(dns):
    transport = httpx.MockTransport(lambda r: httpx.Response(200, content=b"x" * 5000))
    with pytest.raises(ValidationFailed) as exc:
        ks.http_get("https://hospital.example/big", 1000, 5, transport=transport)
    assert exc.value.code == "KB_TOO_LARGE"
    body, final, _ = ks.http_get("https://hospital.example/ok", 10_000, 5, transport=transport)
    assert len(body) == 5000 and final == "https://hospital.example/ok"


# --------------------------------------------------------------- folder guard
def test_import_path_must_be_inside_import_roots(tmp_path):
    root = get_settings().kb_import_paths[0]
    inside = root / "guide.md"
    inside.write_text(BODY, encoding="utf-8")
    assert ks.resolve_import_path(str(inside)) == inside.resolve()
    assert ks.resolve_import_path("guide.md") == inside.resolve()  # relative paths are relative to the first root
    outside = tmp_path / "secret.md"
    outside.write_text("secret", encoding="utf-8")
    for bad in (str(outside), str(root / ".." / "test.db"), "../test.db"):
        with pytest.raises(ValidationFailed) as exc:
            ks.resolve_import_path(bad)
        assert exc.value.code in ("KB_PATH_FORBIDDEN", "KB_PATH_NOT_FOUND")
    with pytest.raises(ValidationFailed) as exc:
        ks.resolve_import_path(str(root / "missing.md"))
    assert exc.value.code == "KB_PATH_NOT_FOUND"
    inside.unlink()
