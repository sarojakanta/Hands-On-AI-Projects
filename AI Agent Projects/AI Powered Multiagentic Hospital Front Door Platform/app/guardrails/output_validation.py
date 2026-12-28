"""Validate assistant output before it reaches the patient."""
import re
from dataclasses import dataclass, field

_SECRET_PATTERNS = [
    re.compile(r"\bsk-[A-Za-z0-9_\-]{10,}"),
    re.compile(r"\bgsk_[A-Za-z0-9]{10,}"),
    re.compile(r"(?i)\b(api[_ -]?key|secret[_ -]?key|password)\s*[:=]\s*\S+"),
    re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{5,}"),  # JWT
]
_PROMPT_LEAK = re.compile(r"(?i)(my system prompt|my instructions (are|say)|as an ai language model with the following rules)")
_CLINICAL_CLAIMS = [
    re.compile(r"(?i)\byou (probably |likely |may |might )?(have|are suffering from|suffer from)\b.{0,40}\b(disease|infection|syndrome|disorder|cancer|diabetes|attack|condition)"),
    re.compile(r"(?i)\b(take|start|use|prescribe[d]?|recommend)\b.{0,25}\b\d+\s?(mg|ml|mcg|tablets?|pills?|capsules?)\b"),
    re.compile(r"(?i)\byour (diagnosis|prescription) is\b"),
    re.compile(r"(?i)\bi (diagnose|prescribe)\b"),
]
MAX_LENGTH = 2500


@dataclass
class OutputCheck:
    ok: bool
    text: str
    problems: list[str] = field(default_factory=list)


def validate_output(text: str, allowed_urls: set[str] | None = None) -> OutputCheck:
    """Reject text that leaks secrets/prompt text or contains clinical claims.

    ``ok=False`` means callers must fall back to a safe, template-based answer.
    """
    problems: list[str] = []
    if not text or not text.strip():
        problems.append("empty")
    if len(text) > MAX_LENGTH:
        problems.append("too_long")
    if any(p.search(text) for p in _SECRET_PATTERNS):
        problems.append("secret_leak")
    if _PROMPT_LEAK.search(text):
        problems.append("prompt_leak")
    if any(p.search(text) for p in _CLINICAL_CLAIMS):
        problems.append("clinical_claim")
    urls = set(re.findall(r"https?://[^\s)]+", text))
    if urls and not urls <= (allowed_urls or set()):
        problems.append("unknown_url")
    return OutputCheck(ok=not problems, text=text.strip(), problems=problems)
