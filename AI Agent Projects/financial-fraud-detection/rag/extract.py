"""Upload validation and text extraction for PDF, DOCX, TXT and Markdown.

Validation uses the file's bytes, not just its name: the extension must be allowed and the
content must match it (PDF header, DOCX zip structure, decodable text without binary data).
DOCX archives are checked against zip bombs, and encrypted PDFs are refused.
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass, field

ALLOWED_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
}
MAX_PDF_PAGES = 500
MAX_DOCX_UNCOMPRESSED = 50 * 1024 * 1024
MAX_DOCX_ENTRIES = 2_000
MAX_TEXT_CHARS = 2_000_000


class DocumentValidationError(ValueError):
    pass


@dataclass(frozen=True)
class Section:
    """A run of text with its location, used for citations."""

    text: str
    page: int | None = None
    heading: str = ""


@dataclass
class ExtractedDocument:
    extension: str
    mime_type: str
    sections: list[Section] = field(default_factory=list)
    page_count: int | None = None

    @property
    def char_count(self) -> int:
        return sum(len(s.text) for s in self.sections)


def extension_of(filename: str) -> str:
    name = filename.lower().strip()
    match = re.search(r"(\.[a-z0-9]{1,10})$", name)
    return match.group(1) if match else ""


def validate_upload(filename: str, data: bytes, *, max_bytes: int) -> str:
    """Return the normalised extension, or raise DocumentValidationError."""
    ext = extension_of(filename)
    if ext not in ALLOWED_TYPES:
        raise DocumentValidationError(f"Unsupported file type '{ext or 'none'}'; allowed: PDF, DOCX, TXT, MD")
    if not data:
        raise DocumentValidationError("File is empty")
    if len(data) > max_bytes:
        raise DocumentValidationError(f"File is larger than {max_bytes // (1024 * 1024)} MB")
    if ext == ".pdf" and not data[:1024].lstrip().startswith(b"%PDF-"):
        raise DocumentValidationError("File content is not a PDF")
    if ext == ".docx":
        if not data.startswith(b"PK"):
            raise DocumentValidationError("File content is not a DOCX (zip) document")
        _check_docx_archive(data)
    if ext in (".txt", ".md", ".markdown"):
        _decode_text(data)  # raises if binary
    return ext


def _check_docx_archive(data: bytes) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_DOCX_ENTRIES:
                raise DocumentValidationError("DOCX archive has too many entries")
            if sum(i.file_size for i in infos) > MAX_DOCX_UNCOMPRESSED:
                raise DocumentValidationError("DOCX expands to more than 50 MB (possible zip bomb)")
            names = {i.filename for i in infos}
            if "word/document.xml" not in names:
                raise DocumentValidationError("Zip file is not a Word document")
            if any(n.lower().endswith(("vbaproject.bin",)) for n in names):
                raise DocumentValidationError("Macro-enabled documents are not accepted")
    except zipfile.BadZipFile as exc:
        raise DocumentValidationError("Corrupt DOCX file") from exc


def _decode_text(data: bytes) -> str:
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):  # UTF-16 with BOM (e.g. Windows Notepad "Unicode")
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError as exc:
            raise DocumentValidationError("Text file is not valid UTF-16") from exc
    if b"\x00" in data[:8192]:
        raise DocumentValidationError("Text file contains binary data")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("cp1252")
    except UnicodeDecodeError as exc:
        raise DocumentValidationError("Text file is not valid UTF-8 or Windows-1252") from exc


def _clean(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    text = re.sub(r"[ \t\f\v]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _markdown_sections(text: str) -> list[Section]:
    sections: list[Section] = []
    heading, buf = "", []
    for line in text.split("\n"):
        m = re.match(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$", line)
        if m:
            if "".join(buf).strip():
                sections.append(Section(_clean("\n".join(buf)), None, heading))
            heading, buf = m.group(1).strip()[:200], [line]
        else:
            buf.append(line)
    if "".join(buf).strip():
        sections.append(Section(_clean("\n".join(buf)), None, heading))
    return sections


def extract(filename: str, data: bytes, *, max_bytes: int) -> ExtractedDocument:
    ext = validate_upload(filename, data, max_bytes=max_bytes)
    doc = ExtractedDocument(ext, ALLOWED_TYPES[ext])
    if ext == ".pdf":
        doc.sections, doc.page_count = _pdf(data)
    elif ext == ".docx":
        doc.sections = _docx(data)
    elif ext in (".md", ".markdown"):
        doc.sections = _markdown_sections(_decode_text(data))
    else:
        text = _clean(_decode_text(data))
        doc.sections = [Section(text)] if text else []
    if doc.char_count == 0:
        raise DocumentValidationError("No extractable text (scanned PDFs need OCR, which is not supported)")
    if doc.char_count > MAX_TEXT_CHARS:
        raise DocumentValidationError(f"Document has more than {MAX_TEXT_CHARS:,} characters of text")
    return doc


def _pdf(data: bytes) -> tuple[list[Section], int]:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise DocumentValidationError("Encrypted PDFs are not accepted")
        if len(reader.pages) > MAX_PDF_PAGES:
            raise DocumentValidationError(f"PDF has more than {MAX_PDF_PAGES} pages")
        sections = []
        for number, page in enumerate(reader.pages, start=1):
            text = _clean(page.extract_text() or "")
            if text:
                sections.append(Section(text, number))
        return sections, len(reader.pages)
    except PdfReadError as exc:
        raise DocumentValidationError("Corrupt or unreadable PDF") from exc


def _docx(data: bytes) -> list[Section]:
    import docx

    try:
        document = docx.Document(io.BytesIO(data))
    except Exception as exc:  # python-docx raises several unrelated types for bad files
        raise DocumentValidationError("Corrupt or unreadable DOCX") from exc
    sections: list[Section] = []
    heading, buf = "", []
    for paragraph in document.paragraphs:
        style = (paragraph.style.name if paragraph.style is not None else "") or ""
        text = paragraph.text.strip()
        if not text:
            continue
        if style.lower().startswith(("heading", "title")):
            if buf:
                sections.append(Section(_clean("\n".join(buf)), None, heading))
            heading, buf = text[:200], [text]
        else:
            buf.append(text)
    for table in document.tables:
        rows = [" | ".join(cell.text.strip() for cell in row.cells) for row in table.rows]
        if any(r.strip(" |") for r in rows):
            buf.append("\n".join(rows))
    if buf:
        sections.append(Section(_clean("\n".join(buf)), None, heading))
    return sections
