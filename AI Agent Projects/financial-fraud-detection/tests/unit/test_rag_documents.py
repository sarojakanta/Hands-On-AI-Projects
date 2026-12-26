from __future__ import annotations

import io
import json
import zipfile

import httpx
import pytest

from rag import extract as extract_module
from rag.chunking import chunk_sections
from rag.embeddings import EmbeddingError, HashEmbedder, OllamaEmbedder
from rag.extract import DocumentValidationError, Section, extract, validate_upload
from services.knowledge_service import safe_filename

MB = 1024 * 1024


def make_pdf(pages: list[str]) -> bytes:
    """Minimal valid PDF with one text line per page (Helvetica)."""
    objects: list[bytes] = []
    n = len(pages)
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(n))
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode())
    font_id = 3 + 2 * n
    for i, text in enumerate(pages):
        content = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {4 + 2 * i} 0 R "
                       f"/Resources << /Font << /F1 {font_id} 0 R >> >> >>".encode())
        objects.append(b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream")
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets:
        out.write(f"{off:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def make_docx(heading: str, paragraphs: list[str], table: list[list[str]] | None = None) -> bytes:
    import docx

    document = docx.Document()
    document.add_heading(heading, level=1)
    for p in paragraphs:
        document.add_paragraph(p)
    if table:
        t = document.add_table(rows=len(table), cols=len(table[0]))
        for r, row in enumerate(table):
            for c, value in enumerate(row):
                t.cell(r, c).text = value
    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


# ------------------------------------------------------------ extraction
def test_pdf_pages_are_kept_for_citations() -> None:
    doc = extract("policy.pdf", make_pdf(["Critical alerts within thirty minutes", "Blocking needs approval"]),
                  max_bytes=MB)
    assert doc.page_count == 2 and [s.page for s in doc.sections] == [1, 2]
    assert "thirty minutes" in doc.sections[0].text and doc.mime_type == "application/pdf"


def test_docx_headings_paragraphs_and_tables() -> None:
    doc = extract("guide.DOCX", make_docx("Card fraud", ["Impossible travel means cloned cards."],
                                          [["Signal", "Action"], ["New device", "Review"]]), max_bytes=MB)
    text = " ".join(s.text for s in doc.sections)
    assert doc.sections[0].heading == "Card fraud" and "cloned cards" in text and "New device | Review" in text


def test_markdown_sections_by_heading_and_text_encodings() -> None:
    md = b"# Intro\nGeneral text.\n\n## Escalation\nEscalate to compliance.\n"
    doc = extract("p.md", md, max_bytes=MB)
    assert [s.heading for s in doc.sections] == ["Intro", "Escalation"]
    utf16 = "Caf\u00e9 policy text".encode("utf-16")
    assert "Caf\u00e9" in extract("n.txt", utf16, max_bytes=MB).sections[0].text
    assert "Caf\u00e9" in extract("n.txt", "Caf\u00e9 notes".encode("cp1252"), max_bytes=MB).sections[0].text


@pytest.mark.parametrize(
    ("name", "data", "fragment"),
    [
        ("malware.exe", b"MZ\x90\x00", "Unsupported"),
        ("noext", b"hello", "Unsupported"),
        ("fake.pdf", b"just text pretending", "not a PDF"),
        ("fake.docx", b"not a zip", "not a DOCX"),
        ("bin.txt", b"abc\x00\x01\x02", "binary"),
        ("empty.md", b"", "empty"),
        ("big.txt", b"a" * (MB + 1), "larger than"),
    ],
)
def test_invalid_uploads_rejected(name: str, data: bytes, fragment: str) -> None:
    with pytest.raises(DocumentValidationError, match=fragment):
        validate_upload(name, data, max_bytes=MB)


def test_zip_that_is_not_word_and_macro_documents_rejected() -> None:
    def zipped(files: dict[str, bytes]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for k, v in files.items():
                z.writestr(k, v)
        return buf.getvalue()

    with pytest.raises(DocumentValidationError, match="not a Word"):
        validate_upload("x.docx", zipped({"a.txt": b"x"}), max_bytes=MB)
    with pytest.raises(DocumentValidationError, match="Macro"):
        validate_upload("x.docx", zipped({"word/document.xml": b"<x/>", "word/vbaProject.bin": b"x"}), max_bytes=MB)


def test_zip_bomb_rejected(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(extract_module, "MAX_DOCX_UNCOMPRESSED", 1000)
    with pytest.raises(DocumentValidationError, match="zip bomb"):
        validate_upload("x.docx", make_docx("H", ["x" * 5000]), max_bytes=MB)


def test_encrypted_and_scanned_pdfs_rejected() -> None:
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    blank = io.BytesIO()
    writer.write(blank)
    with pytest.raises(DocumentValidationError, match="No extractable text"):
        extract("scan.pdf", blank.getvalue(), max_bytes=MB)
    writer.encrypt("secret")
    locked = io.BytesIO()
    writer.write(locked)
    with pytest.raises(DocumentValidationError, match="Encrypted"):
        extract("locked.pdf", locked.getvalue(), max_bytes=MB)


def test_safe_filename_strips_paths_and_odd_characters() -> None:
    assert safe_filename("../../etc/passwd") == "passwd"
    assert safe_filename("C:\\Windows\\system32\\evil<>.txt") == "evil__.txt"
    assert safe_filename("....") == "upload" and len(safe_filename("a" * 500 + ".md")) == 120


# -------------------------------------------------------------- chunking
def test_chunks_respect_size_overlap_and_keep_location() -> None:
    sentences = " ".join(f"Sentence number {i} explains a rule." for i in range(200))
    chunks = chunk_sections([Section(sentences, page=3, heading="Rules")], max_chars=400, overlap=80)
    assert len(chunks) > 5 and all(len(c.text) <= 400 for c in chunks)
    assert all(c.page == 3 and c.heading == "Rules" and c.text.startswith("Rules\n") for c in chunks)
    assert [c.index for c in chunks] == list(range(len(chunks)))
    first_tail = chunks[0].text[-40:].split()[-1]
    assert first_tail in chunks[1].text  # overlap carries context forward


def test_small_sections_become_single_chunks_and_bad_overlap_rejected() -> None:
    chunks = chunk_sections([Section("Short one.", 1), Section("Short two.", 2)], max_chars=500, overlap=50)
    assert [(c.text, c.page) for c in chunks] == [("Short one.", 1), ("Short two.", 2)]
    with pytest.raises(ValueError):
        chunk_sections([Section("x")], max_chars=100, overlap=100)


# ------------------------------------------------------------ embeddings
def test_hash_embedder_is_deterministic_normalised_and_lexical() -> None:
    e = HashEmbedder()
    a, b, c = e.embed(["money mule collector account", "mule collector account money", "weather forecast"])
    assert a == b and abs(sum(x * x for x in a) - 1) < 1e-9
    assert sum(x * y for x, y in zip(a, b)) > sum(x * y for x, y in zip(a, c))


def test_ollama_embedder_batches_and_normalises() -> None:
    seen: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        batch = json.loads(request.content)["input"]
        seen.append(len(batch))
        return httpx.Response(200, json={"embeddings": [[3.0, 4.0] for _ in batch]})

    e = OllamaEmbedder("http://localhost:11434", "qwen3-embedding:0.6b", batch_size=2,
                       transport=httpx.MockTransport(handler))
    vectors = e.embed(["a", "b", "c"])
    assert seen == [2, 1] and vectors[0] == [0.6, 0.8] and e.identifier == "ollama:qwen3-embedding:0.6b"


@pytest.mark.parametrize(
    ("response", "fragment"),
    [(httpx.Response(404, json={}), "is 'm' pulled"), (httpx.Response(200, json={"embeddings": []}), "wrong number")],
)
def test_ollama_embedder_errors(response: httpx.Response, fragment: str) -> None:
    e = OllamaEmbedder("http://localhost:11434", "m", transport=httpx.MockTransport(lambda r: response))
    with pytest.raises(EmbeddingError, match=fragment):
        e.embed(["x"])


def test_ollama_embedder_unreachable() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(EmbeddingError, match="Cannot reach Ollama"):
        OllamaEmbedder("http://localhost:1", "m", transport=httpx.MockTransport(boom)).embed(["x"])


# --------------------------------------------------------- answer checks
@pytest.mark.parametrize(
    ("answer", "sources", "expected"),
    [
        ("Pick up CRITICAL alerts within 1 hour [S2].", ["must be picked up within 30 minutes"], ["1"]),
        ("Pick up within 30 minutes [S1].", ["within 30 minutes during business hours"], []),
        ("Within thirty minutes [S1].", ["within 30 minutes"], []),
        ("Escalate above 10,000 or 10000 [S3].", ["exceeds 10,000 in any currency"], []),
        ("Forward 85 to 95 percent [S1] [S12].", ["typically 85 to 95 percent"], []),
        ("No figures at all [S1].", ["anything"], []),
        ("Hold for 48 hours and 7 days.", ["48 hours"], ["7"]),
    ],
)
def test_unsupported_numbers(answer: str, sources: list[str], expected: list[str]) -> None:
    from services.knowledge_service import unsupported_numbers

    assert unsupported_numbers(answer, sources) == expected


def test_describe_numbers_keeps_units() -> None:
    from services.knowledge_service import describe_numbers

    assert describe_numbers("Pick up within 1 hour [S2] and 3 business days.", ["1", "3"]) == ["1 hour",
                                                                                                "3 business days"]
    assert describe_numbers("within one hour", ["1"]) == ["1 hour"]
