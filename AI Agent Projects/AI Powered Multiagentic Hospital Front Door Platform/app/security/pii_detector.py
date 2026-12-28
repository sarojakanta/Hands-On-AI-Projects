"""PII detection: Microsoft Presidio (spaCy NER + recognizers) plus regex safety nets.

Presidio is loaded lazily because it takes a few seconds. If it cannot be loaded
(e.g. missing spaCy model) detection degrades to the regex layer and a warning is logged.
"""
import re
import threading
from dataclasses import dataclass

from app.core.logging import get_logger

log = get_logger(__name__)

#: Identifiers that are masked everywhere we persist or log free text.
CONTACT_ENTITIES = ["PHONE_NUMBER", "EMAIL_ADDRESS", "IN_AADHAAR", "IN_PAN", "CREDIT_CARD", "US_SSN", "MEMBER_ID"]
#: Everything above plus names; used before text is sent to an external LLM.
ALL_ENTITIES = CONTACT_ENTITIES + ["PERSON", "LOCATION", "IP_ADDRESS", "DATE_OF_BIRTH"]

_REGEX_RULES: dict[str, re.Pattern] = {
    "EMAIL_ADDRESS": re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b"),
    "PHONE_NUMBER": re.compile(r"(?<![\w.])\+?\d[\d\s\-()]{8,16}\d(?!\w)"),
    "IN_AADHAAR": re.compile(r"\b\d{4}\s\d{4}\s\d{4}\b"),
    "IN_PAN": re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b"),
    "CREDIT_CARD": re.compile(r"\b(?:\d[ -]?){13,16}\b"),
    "MEMBER_ID": re.compile(r"\b[A-Z]{2,4}-?\d{6,12}\b"),
    "DATE_OF_BIRTH": re.compile(r"(?i)\b(?:dob|date of birth|born on)\W{0,3}\d{1,2}[/\-.]\d{1,2}[/\-.]\d{2,4}\b"),
}


@dataclass(frozen=True)
class PiiSpan:
    entity: str
    start: int
    end: int
    score: float


class PiiDetector:
    """Detect PII spans in text."""

    def __init__(self, use_presidio: bool = True):
        self._use_presidio = use_presidio
        self._analyzer = None
        self._lock = threading.Lock()
        self._load_failed = False

    def _ensure_analyzer(self):
        if not self._use_presidio or self._load_failed:
            return None
        if self._analyzer is None:
            with self._lock:
                if self._analyzer is None and not self._load_failed:
                    try:
                        from presidio_analyzer import AnalyzerEngine
                        from presidio_analyzer.nlp_engine import NlpEngineProvider

                        engine = NlpEngineProvider(nlp_configuration={
                            "nlp_engine_name": "spacy",
                            "models": [{"lang_code": "en", "model_name": "en_core_web_sm"}],
                        }).create_engine()
                        self._analyzer = AnalyzerEngine(nlp_engine=engine, supported_languages=["en"])
                    except Exception as exc:  # pragma: no cover - environment dependent
                        log.warning("Presidio unavailable, using regex PII detection only: %s", type(exc).__name__)
                        self._load_failed = True
        return self._analyzer

    @property
    def presidio_active(self) -> bool:
        return self._ensure_analyzer() is not None

    def detect(self, text: str, entities: list[str] | None = None) -> list[PiiSpan]:
        """Return non-overlapping PII spans, restricted to ``entities`` when given."""
        wanted = set(entities or ALL_ENTITIES)
        spans: list[PiiSpan] = []
        analyzer = self._ensure_analyzer()
        if analyzer is not None and text.strip():
            presidio_entities = [e for e in wanted if e not in ("MEMBER_ID", "DATE_OF_BIRTH")]
            try:
                for r in analyzer.analyze(text=text, language="en", entities=presidio_entities, score_threshold=0.4):
                    spans.append(PiiSpan(r.entity_type, r.start, r.end, r.score))
            except Exception as exc:  # pragma: no cover
                log.warning("Presidio analysis failed: %s", type(exc).__name__)
        for entity, pattern in _REGEX_RULES.items():
            if entity in wanted:
                for m in pattern.finditer(text):
                    spans.append(PiiSpan(entity, m.start(), m.end(), 0.6))
        return _resolve_overlaps(spans)


def _resolve_overlaps(spans: list[PiiSpan]) -> list[PiiSpan]:
    """Keep the longest span among overlapping detections."""
    ordered = sorted(spans, key=lambda s: (s.start, -(s.end - s.start)))
    result: list[PiiSpan] = []
    for s in ordered:
        if result and s.start < result[-1].end:
            if (s.end - s.start) > (result[-1].end - result[-1].start):
                result[-1] = s
            continue
        result.append(s)
    return result


_default: PiiDetector | None = None


def get_detector() -> PiiDetector:
    global _default
    if _default is None:
        _default = PiiDetector()
    return _default
