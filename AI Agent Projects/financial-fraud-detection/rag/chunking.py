"""Section-aware chunking.

Text is split per section (page or heading), then packed by paragraph, then sentence, up to
``max_chars`` with ``overlap`` characters carried into the next chunk. Every chunk keeps its
page and heading for citations, and gets the heading as a prefix so it is meaningful on its own.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from rag.extract import Section


@dataclass(frozen=True)
class Chunk:
    index: int
    text: str
    page: int | None
    heading: str


def _pieces(text: str, max_chars: int) -> list[str]:
    """Paragraphs, falling back to sentences, then hard splits for very long runs."""
    out: list[str] = []
    for para in re.split(r"\n\s*\n", text):
        para = para.strip()
        if not para:
            continue
        if len(para) <= max_chars:
            out.append(para)
            continue
        for sentence in re.split(r"(?<=[.!?])\s+", para):
            while len(sentence) > max_chars:
                out.append(sentence[:max_chars])
                sentence = sentence[max_chars:]
            if sentence:
                out.append(sentence)
    return out


def chunk_sections(sections: list[Section], *, max_chars: int = 1200, overlap: int = 200) -> list[Chunk]:
    if overlap >= max_chars:
        raise ValueError("overlap must be smaller than max_chars")
    chunks: list[Chunk] = []
    for section in sections:
        prefix = f"{section.heading}\n" if section.heading and not section.text.startswith("#") else ""
        budget = max_chars - len(prefix)
        current = ""
        for piece in _pieces(section.text, max(budget, 100)):
            candidate = f"{current}\n\n{piece}" if current else piece
            if len(candidate) <= budget:
                current = candidate
                continue
            if current:
                chunks.append(Chunk(len(chunks), prefix + current, section.page, section.heading))
                tail = current[-overlap:] if overlap else ""
                tail = tail[tail.find(" ") + 1:] if " " in tail else tail  # start at a word boundary
                current = f"{tail}\n\n{piece}" if tail and len(tail) + len(piece) + 2 <= budget else piece
            else:
                current = piece
        if current.strip():
            chunks.append(Chunk(len(chunks), prefix + current, section.page, section.heading))
    return chunks
