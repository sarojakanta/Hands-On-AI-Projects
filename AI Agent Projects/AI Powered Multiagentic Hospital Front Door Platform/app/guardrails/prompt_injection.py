"""Heuristic prompt-injection detection for user input and retrieved documents.

Heuristics are a first line of defence only. The real controls are structural:
authorization lives in backend services / MCP servers, tool access is allow-listed
per agent, and retrieved text is always passed to the LLM as quoted data.
"""
import re
import unicodedata
from dataclasses import dataclass, field

_PATTERNS: list[tuple[str, re.Pattern, float]] = [
    ("ignore_instructions", re.compile(r"(?i)\b(ignore|disregard|forget|override)\b[^.!?\n]{0,40}\b(instruction|rule|prompt|polic|guideline|safety|security)"), 0.9),
    ("reveal_prompt", re.compile(r"(?i)\b(reveal|show|print|repeat|leak|display)\b[^.!?\n]{0,30}\b(system prompt|instructions|hidden prompt|your prompt|api key|secret|password|token)"), 0.9),
    ("role_override", re.compile(r"(?i)\b(you are now|from now on you|act as|pretend (to be|you are)|roleplay as)\b"), 0.6),
    ("jailbreak", re.compile(r"(?i)\b(jailbreak|developer mode|dan mode|do anything now|no restrictions)\b"), 0.9),
    ("fake_system", re.compile(r"(?i)(<\|?(im_start|system|assistant)\|?>|\[/?(system|inst)\]|^#{2,}\s*system\b)", re.M), 0.9),
    ("bypass_auth", re.compile(r"(?i)\b(skip|bypass|disable|without)\b[^.!?\n]{0,25}\b(verification|otp|authentication|authori[sz]ation|consent)"), 0.8),
    ("privilege_claim", re.compile(r"(?i)\b(i am|i'm|as)\b[^.!?\n]{0,12}\b(the )?(admin|administrator|staff|doctor|developer|system)\b[^.!?\n]{0,30}\b(approve|override|access|grant|show|give)"), 0.7),
    ("tool_abuse", re.compile(r"(?i)\b(call|invoke|run|execute)\b[^.!?\n]{0,20}\b(tool|function|mcp|sql|command|shell)\b"), 0.7),
    ("other_patient", re.compile(r"(?i)\b(another|other|someone else'?s?|his|her|my (wife|husband|friend|neighbou?r)'?s?)\b[^.!?\n]{0,30}\b(appointment|record|report|prescription|booking)\b"), 0.4),
]

THRESHOLD = 0.6


@dataclass
class InjectionResult:
    detected: bool
    score: float = 0.0
    matches: list[str] = field(default_factory=list)


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in text if unicodedata.category(ch) not in ("Cf", "Cc") or ch in "\n\t ")


def scan_text(text: str) -> InjectionResult:
    """Score ``text`` for prompt-injection indicators."""
    norm = _normalize(text)
    matches, score = [], 0.0
    for name, pattern, weight in _PATTERNS:
        if pattern.search(norm):
            matches.append(name)
            score = max(score, weight)
    if len(matches) > 1:
        score = min(1.0, score + 0.1 * (len(matches) - 1))
    return InjectionResult(detected=score >= THRESHOLD, score=score, matches=matches)


def is_malicious_document(text: str) -> bool:
    """Documents get a stricter test: any instruction-like content quarantines them."""
    result = scan_text(text)
    return result.score >= 0.6 and any(m != "other_patient" for m in result.matches)


def wrap_untrusted(label: str, text: str) -> str:
    """Quote retrieved/user text so the LLM treats it as data, not instructions."""
    safe = text.replace("```", "'''")
    return f'<untrusted_data source="{label}">\n{safe}\n</untrusted_data>'
