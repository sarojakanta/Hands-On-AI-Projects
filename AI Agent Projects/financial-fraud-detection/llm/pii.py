"""Reversible PII masking for prompts sent to non-local LLM providers.

Each distinct value becomes a stable placeholder such as ``[EMAIL_1]``; the same value always
maps to the same placeholder within one call, so the model can still reason about "the same
payee". Placeholders in the model's answer are mapped back before the caller sees it.

Masked: emails, card numbers (full or partly masked), IBAN-like and long account numbers,
phone numbers, IPv4/IPv6 addresses, and any extra literal values the caller supplies (for
example customer names, which no regex can find reliably).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("EMAIL", re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")),
    # 13-19 digit PANs, allowing spaces/dashes and masking characters (e.g. 4***********1234).
    ("CARD", re.compile(r"\b[2-6](?:[ \-]?[\d*]){12,18}\b")),
    ("IBAN", re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")),
    ("ACCOUNT", re.compile(r"\b(?:SYN|EXT)\d{8,14}\b|\b\d{10,18}\b")),
    ("PHONE", re.compile(r"(?<![\w+])\+?\d{1,3}[ \-.]?\(?\d{2,4}\)?[ \-.]?\d{3,4}[ \-.]?\d{3,4}\b")),
    ("IP", re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b")),
    ("IPV6", re.compile(r"\b(?:[0-9A-Fa-f]{1,4}:){4,7}[0-9A-Fa-f]{1,4}\b")),
)
_PLACEHOLDER = re.compile(r"\[(?:[A-Z]+)_\d+\]")


@dataclass
class PIIMasker:
    extra_terms: Iterable[str] = ()
    _forward: dict[str, str] = field(default_factory=dict)
    _reverse: dict[str, str] = field(default_factory=dict)
    _counters: dict[str, int] = field(default_factory=dict)

    def _token(self, kind: str, value: str) -> str:
        key = value.lower() if kind == "NAME" else value  # names match case-insensitively
        token = self._forward.get(key)
        if token is None:
            self._counters[kind] = self._counters.get(kind, 0) + 1
            token = f"[{kind}_{self._counters[kind]}]"
            self._forward[key] = token
            self._reverse[token] = value
        return token

    @property
    def count(self) -> int:
        return len(self._forward)

    def mask(self, text: str) -> str:
        # Literal terms first (longest first so "Alex Smith" wins over "Alex").
        for term in sorted({t.strip() for t in self.extra_terms if t and len(t.strip()) >= 3}, key=len, reverse=True):
            text = re.sub(re.escape(term), lambda m: self._token("NAME", m.group(0)), text, flags=re.IGNORECASE)
        for kind, pattern in _PATTERNS:
            text = pattern.sub(lambda m, k=kind: m.group(0) if _PLACEHOLDER.fullmatch(m.group(0))
                               else self._token(k, m.group(0)), text)
        return text

    def unmask(self, text: str) -> str:
        return _PLACEHOLDER.sub(lambda m: self._reverse.get(m.group(0), m.group(0)), text)
