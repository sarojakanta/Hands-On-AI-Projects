"""Agent contract and the shared structured-LLM helper.

Prompt layout (tested against llama3.1 8B in Phase 5): trusted case facts as JSON, untrusted text
inside random-tag blocks, the task last, plus a placeholder output template (never concrete example
text: llama3.1 8B copied it verbatim). The prompt is sized to fit a 4096-token context. Every LLM call goes through
the LLMManager with the agent's own scope, so each agent can use a different provider and model,
and PII (including the customer's name) is masked before any non-local provider.
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Literal, TypeVar

from pydantic import BaseModel

from llm.guardrails import UNTRUSTED_NOTICE, wrap_untrusted
from llm.types import ChatMessage, LLMError, LLMRequest
from orchestration.context import RunContext

T = TypeVar("T", bound=BaseModel)

BASE_RULES = (
    "You are one specialist in a bank fraud investigation team. Use only the case facts and sources given.\n"
    "Do not invent amounts, dates, policies, thresholds or regulatory requirements. When information is "
    "missing, say so.\n"
    "You cannot take actions such as blocking, freezing or approving; you only report and recommend.\n"
    "Reply with a single JSON object that matches the required schema.\n"
    "Be brief: summaries under 60 words, at most 4 items per list, each item under 20 words.\n" + UNTRUSTED_NOTICE
)


@dataclass
class LLMUsage:
    provider: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    is_mock: bool = False
    calls: int = 0
    used_fallback: bool = False

    def add(self, other: LLMUsage) -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.calls += other.calls
        self.is_mock = self.is_mock or other.is_mock
        self.used_fallback = self.used_fallback or other.used_fallback


@dataclass
class EvidenceItem:
    evidence_type: str  # models.enums.EvidenceType value
    source: str
    title: str
    content: dict[str, Any]
    document_version_id: str | None = None


@dataclass
class AgentResult:
    findings: dict[str, Any]
    evidence: list[EvidenceItem] = field(default_factory=list)
    usage: LLMUsage | None = None
    warnings: list[str] = field(default_factory=list)
    status: Literal["SUCCEEDED", "SKIPPED"] = "SUCCEEDED"


class Agent(ABC):
    name: str
    description: str
    uses_llm: bool = False

    def should_run(self, state: dict[str, Any], ctx: RunContext) -> tuple[bool, str]:
        return True, ""

    @abstractmethod
    def run(self, state: dict[str, Any], ctx: RunContext) -> AgentResult: ...

    # ----------------------------------------------------------- LLM helper
    def ask(self, ctx: RunContext, schema: type[T], *, role: str, task: str, facts: dict[str, Any],
            untrusted: list[tuple[str, str]] = (), example: dict[str, Any] | None = None,
            mask_terms: tuple[str, ...] = (), max_tokens: int = 600) -> tuple[T, LLMUsage]:
        """``example`` is a *template*: free text as ``<placeholder>`` and enums as ``A|B``. Concrete
        examples get copied verbatim by small local models (seen with llama3.1 8B), so a reply that
        still contains a template placeholder is rejected as an LLM failure."""
        request = build_request(role=role, task=task, facts=facts, untrusted=untrusted, example=example,
                                max_tokens=max_tokens)
        parsed, result = ctx.llm.structured(request, schema, scope=self.name, mask_terms=mask_terms,
                                            user_id=ctx.principal.user_id)
        parsed = retag_citations(parsed, schema, request.messages[0].content)
        copied = copied_template_text(parsed.model_dump(), example)
        if copied:
            raise TemplateCopyError(f"reply repeated the output template ({copied[0][:60]!r})")
        r = result.response
        usage = LLMUsage(provider=r.provider, model=r.model, input_tokens=r.input_tokens or 0,
                         output_tokens=r.output_tokens or 0, is_mock=r.is_mock, calls=1,
                         used_fallback=result.used_fallback)
        return parsed, usage

    def try_ask(self, ctx: RunContext, schema: type[T], **kwargs: Any) -> tuple[T | None, LLMUsage | None, list[str]]:
        """Like ``ask`` but degrades: if every provider fails (after the manager's retries and fallbacks),
        the agent continues with its deterministic findings and a warning."""
        try:
            parsed, usage = self.ask(ctx, schema, **kwargs)
        except TemplateCopyError:
            return None, None, [f"{self.name}: LLM reply copied the output template and was discarded; "
                                "deterministic findings only"]
        except LLMError as exc:
            return None, None, [f"{self.name}: LLM unavailable ({exc.error_type}); deterministic findings only"]
        return parsed, usage, []


# Prompt budget. Ollama runs with num_ctx 4096 tokens: system rules + template (~550) + JSON schema sent
# as ``format`` (up to ~700) + output (max_tokens <= 700) + a repair turn leaves about 1,900 tokens
# (~5,500 characters) for the user message. Compact JSON (no indentation) saves ~25% on facts.
USER_BUDGET_CHARS = 5_500
UNTRUSTED_BUDGET_CHARS = 2_400
MIN_BLOCK_CHARS = 300
_PLACEHOLDER = re.compile(r"<[a-z][a-z ,'/-]{2,}>")  # lowercase words only, so "< 500 and >" is not one


class TemplateCopyError(LLMError):
    error_type = "template_copy"


def _compact(value: Any) -> str:
    return json.dumps(value, default=str, separators=(",", ":"), ensure_ascii=False)


def build_request(*, role: str, task: str, facts: dict[str, Any], untrusted: list[tuple[str, str]] = (),
                  example: dict[str, Any] | None = None, max_tokens: int = 600) -> LLMRequest:
    blocks = [(label, text) for label, text in untrusted if text]
    parts: list[str] = []
    used = 0
    if blocks:
        per_block = max(MIN_BLOCK_CHARS, UNTRUSTED_BUDGET_CHARS // len(blocks))
        for label, text in blocks:
            block, _ = wrap_untrusted(text, source=label, max_chars=per_block)
            parts.append(block)
            used += len(block)
    facts_text = _compact(facts)
    room = max(1_000, USER_BUDGET_CHARS - used - len(task) - 60)
    if len(facts_text) > room:
        facts_text = facts_text[:room] + "...(truncated)"
    parts.insert(0, "Case facts (system data, trusted, JSON):\n" + facts_text)
    parts.append(f"Task: {task}")
    # Shared rules first: Ollama reuses its cache for an identical prompt prefix across agent calls.
    system = f"{BASE_RULES}\n{role}"
    if example is not None:
        system += ("\nOutput format (replace every <...> with your own text from the facts; for A|B pick one "
                   "value): " + _compact(example))
    return LLMRequest(system=system, max_tokens=max_tokens, messages=(ChatMessage("user", "\n\n".join(parts)),))


_BLOCK_TAG = re.compile(r"<<UNTRUSTED ([0-9a-f]{12}) source=(S\d+)\b")
_ANY_TAG = re.compile(r"<<UNTRUSTED ([0-9a-f]{12}) ")


def _replace(value: Any, mapping: dict[str, str]) -> Any:
    if isinstance(value, str):
        for tag, source_id in mapping.items():
            value = value.replace(tag, source_id)
        return value
    if isinstance(value, dict):
        return {k: _replace(v, mapping) for k, v in value.items()}
    if isinstance(value, list):
        return [_replace(v, mapping) for v in value]
    return value


def retag_citations(parsed: T, schema: type[T], prompt: str) -> T:
    """Small models sometimes cite a source block by its random tag ('[9f7597b92105]') instead of its id.
    The tag -> id mapping is known from the prompt, so rewrite such citations to 'S<n>'."""
    mapping = dict(_BLOCK_TAG.findall(prompt))
    # Tags of non-source blocks (descriptions, earlier summaries) are not citations: remove them.
    for tag in set(_ANY_TAG.findall(prompt)) - set(mapping):
        mapping[f" [{tag}]"] = ""
        mapping[f"[{tag}]"] = ""
        mapping[tag] = ""
    if not mapping:
        return parsed
    data = parsed.model_dump()
    fixed = _replace(data, mapping)
    return parsed if fixed == data else schema.model_validate(fixed)


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, (list, tuple)):
        return [s for v in value for s in _strings(v)]
    return []


def copied_template_text(output: dict[str, Any], example: dict[str, Any] | None) -> list[str]:
    """Output strings that still contain a ``<placeholder>`` or repeat a template string verbatim."""
    templates = {s.strip().lower() for s in _strings(example or {}) if len(s) > 12}
    return [s for s in _strings(output) if _PLACEHOLDER.search(s) or s.strip().lower() in templates]


def sources_block(sources: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """Knowledge-base citations as untrusted blocks labelled with their source id."""
    out = []
    for s in sources:
        page = f" p{s['page']}" if s.get("page") else ""
        out.append((f"{s['source_id']} {s['title']} v{s['version']}{page}", f"[{s['source_id']}] {s['text']}"))
    return out


def citation_warnings(cited: list[str], sources: list[dict[str, Any]], text: str,
                      facts: dict[str, Any]) -> tuple[list[str], list[str]]:
    """(valid cited ids, warnings). Figures in ``text`` must come from the sources or the case facts."""
    from services.knowledge_service import describe_numbers, unsupported_numbers

    valid = {s["source_id"] for s in sources}
    # Only "S<n>" ids are citations. Small models sometimes "cite" the random tags around the prompt
    # blocks (e.g. b90dd6638547); those are dropped instead of reported as unknown sources.
    mentioned = {c.strip("[] ") for c in cited if re.fullmatch(r"\[?S\d+\]?", c.strip())}
    mentioned |= set(re.findall(r"\[(S\d+)\]", text))
    warnings = []
    unknown = sorted(mentioned - valid)
    if unknown:
        warnings.append(f"Referred to sources that were not provided ({', '.join(unknown)})")
    numbers = unsupported_numbers(text, [s["text"] for s in sources] + [json.dumps(facts, default=str)])
    if numbers:
        warnings.append(f"States {', '.join(describe_numbers(text, numbers))}, which is not in the case facts or "
                        "the policy sources")
    return sorted(mentioned & valid, key=lambda s: int(s[1:])), warnings
