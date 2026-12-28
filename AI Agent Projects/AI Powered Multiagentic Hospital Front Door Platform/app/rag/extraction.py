"""Text extraction for knowledge-base uploads: Markdown, text, HTML, PDF and Word.

Every format is turned into Markdown-style text (``##`` headings, one paragraph per block)
so the existing header-aware chunker can split it by section.
"""
import io
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from app.core.errors import ValidationFailed

SUPPORTED_SUFFIXES = {".md", ".markdown", ".txt", ".html", ".htm", ".pdf", ".docx"}
CONTENT_TYPES = {
    "text/markdown": ".md", "text/x-markdown": ".md", "text/plain": ".txt", "text/html": ".html",
    "application/xhtml+xml": ".html", "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
}
MIN_TEXT_CHARS = 40
_FRONT_MATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)


@dataclass
class Extracted:
    title: str
    text: str
    kind: str  # markdown | text | html | pdf | docx


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text.replace("\r\n", "\n").replace("\r", "\n"))
    text = "".join(ch for ch in text if ch in "\n\t" or unicodedata.category(ch)[0] != "C")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ValidationFailed("The file is not readable text", code="KB_UNREADABLE")


def _title_from(text: str, fallback: str) -> str:
    m = re.search(r"^#{1,2}\s+(.+)$", text, re.M)
    return (m.group(1) if m else fallback).strip()[:150]


def _from_markdown(data: bytes, stem: str) -> Extracted:
    raw = _decode(data)
    title = None
    m = _FRONT_MATTER.match(raw)
    if m:  # metadata of uploaded files is replaced by our own; keep only its title
        for line in m.group(1).splitlines():
            if line.lower().startswith("title:"):
                title = line.partition(":")[2].strip().strip("'\"")
        raw = raw[m.end():]
    text = _normalize(raw)
    return Extracted(title or _title_from(text, stem), text, "markdown")


def _from_text(data: bytes, stem: str) -> Extracted:
    text = _normalize(_decode(data))
    return Extracted(stem, text, "text")


def html_to_text(html: str, fallback_title: str) -> Extracted:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "nav", "footer", "header", "aside", "form", "iframe", "svg"]):
        tag.decompose()
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    h1 = soup.find("h1")
    title = (h1.get_text(" ", strip=True) if h1 else "") or title or fallback_title
    body = soup.find("main") or soup.find("article") or soup.body or soup
    blocks: list[str] = []
    for el in body.find_all(["h1", "h2", "h3", "h4", "p", "li", "pre", "blockquote", "td"]):
        if el.find_parent(["p", "li", "pre", "blockquote"]):
            continue  # already part of an enclosing block
        text = el.get_text(" ", strip=True)
        if not text:
            continue
        if el.name in ("h1", "h2", "h3", "h4"):
            blocks.append(f"\n## {text}\n")
        elif el.name == "li":
            blocks.append(f"- {text}")
        else:
            blocks.append(text)
    return Extracted(title[:150], _normalize("\n".join(blocks)), "html")


def _from_pdf(data: bytes, stem: str) -> Extracted:
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise ValidationFailed("Password-protected PDFs are not supported", code="KB_UNREADABLE")
        pages = [(p.extract_text() or "") for p in reader.pages]
        meta_title = (reader.metadata.title if reader.metadata else None) or ""
    except ValidationFailed:
        raise
    except Exception as exc:
        raise ValidationFailed("The PDF could not be read", code="KB_UNREADABLE") from exc
    text = _normalize("\n\n".join(pages))
    return Extracted((meta_title.strip() or stem)[:150], text, "pdf")


def _from_docx(data: bytes, stem: str) -> Extracted:
    import docx

    try:
        document = docx.Document(io.BytesIO(data))
    except Exception as exc:
        raise ValidationFailed("The Word document could not be read", code="KB_UNREADABLE") from exc
    blocks: list[str] = []
    for para in document.paragraphs:
        text = para.text.strip()
        if not text:
            continue
        style = (para.style.name or "").lower() if para.style is not None else ""
        level = re.match(r"heading (\d)", style)
        if style == "title" or level:
            blocks.append(f"\n## {text}\n")
        elif "list" in style:
            blocks.append(f"- {text}")
        else:
            blocks.append(text)
    for table in document.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                blocks.append(" | ".join(cells))
    title = (document.core_properties.title or "").strip()
    text = _normalize("\n".join(blocks))
    return Extracted((title or _title_from(text, stem))[:150], text, "docx")


def suffix_for(filename: str, content_type: str | None = None) -> str:
    suffix = Path(filename or "").suffix.lower()
    if suffix in SUPPORTED_SUFFIXES:
        return suffix
    ctype = (content_type or "").split(";")[0].strip().lower()
    return CONTENT_TYPES.get(ctype, suffix)


def extract(data: bytes, filename: str, content_type: str | None = None) -> Extracted:
    """Extract normalized text and a title. Raises :class:`ValidationFailed` for unusable input."""
    suffix = suffix_for(filename, content_type)
    if suffix not in SUPPORTED_SUFFIXES:
        raise ValidationFailed(
            f"Unsupported file type '{suffix or 'unknown'}'. Use Markdown, text, HTML, PDF or Word (.docx).",
            code="KB_UNSUPPORTED_TYPE")
    stem = re.sub(r"[_\-]+", " ", Path(filename or "document").stem).strip().title() or "Document"
    if suffix in (".md", ".markdown"):
        result = _from_markdown(data, stem)
    elif suffix == ".txt":
        result = _from_text(data, stem)
    elif suffix in (".html", ".htm"):
        result = html_to_text(_decode(data), stem)
    elif suffix == ".pdf":
        result = _from_pdf(data, stem)
    else:
        result = _from_docx(data, stem)
    if len(result.text) < MIN_TEXT_CHARS:
        hint = " (scanned PDFs without a text layer are not supported)" if suffix == ".pdf" else ""
        raise ValidationFailed(f"No usable text was found in the document{hint}", code="KB_NO_TEXT")
    result.title = re.sub(r"\s+", " ", result.title).strip() or stem
    return result
