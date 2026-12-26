"""Prompt construction for agents: fits a 4096-token Ollama context and rejects copied templates."""

from __future__ import annotations

from dataclasses import replace

import pytest

from agents.base import TemplateCopyError, build_request, copied_template_text
from agents.schemas import ComplianceReview, InvestigationAssessment
from llm.manager import estimate_tokens

TEMPLATE = {"summary": "<two or three sentences>", "likely_scenario": "ACCOUNT_TAKEOVER|MONEY_MULE",
            "key_evidence": ["<a fact that supports the scenario>"], "cited_sources": ["<source ids used>"]}
REPAIR_HEADROOM = 300  # tokens for one repair turn (previous reply + instruction)


@pytest.mark.parametrize(("schema", "max_tokens"), [(InvestigationAssessment, 700), (ComplianceReview, 600)])
def test_worst_case_prompt_fits_a_4096_token_context(schema, max_tokens) -> None:  # type: ignore[no-untyped-def]
    facts = {"transactions": [{"id": f"T{i}", "amount": 1234.56, "note": "x" * 80} for i in range(200)]}
    sources = [(f"S{i} policy v1", "policy text " * 400) for i in range(1, 7)]
    request = build_request(role="You are the Investigation agent.", task="Assess the case. " * 10, facts=facts,
                            untrusted=[("earlier agent summaries", "summary " * 500), *sources],
                            example=TEMPLATE, max_tokens=max_tokens)
    request = replace(request, json_schema=schema.model_json_schema())
    assert estimate_tokens(request) + max_tokens + REPAIR_HEADROOM <= 4096
    user = request.messages[0].content
    assert "...(truncated)" in user and user.index("Case facts") < user.index("Task:")
    assert '"amount":1234.56' in user  # compact JSON, no indentation


def test_small_prompt_is_not_truncated() -> None:
    request = build_request(role="r", task="t", facts={"a": 1}, untrusted=[("desc", "hello")])
    assert "truncated" not in request.messages[0].content and '{"a":1}' in request.messages[0].content


def test_template_is_described_as_placeholders() -> None:
    request = build_request(role="r", task="t", facts={}, example=TEMPLATE)
    assert "replace every <...>" in request.system and "<two or three sentences>" in request.system


def test_copied_placeholders_and_template_strings_are_detected() -> None:
    copied = {"summary": "<two or three sentences>", "key_evidence": ["4 failed logins"], "cited_sources": []}
    assert copied_template_text(copied, TEMPLATE) == ["<two or three sentences>"]
    nested = {"summary": "Mule pattern", "key_evidence": ["Funds in then out within 2 h", "<what is not known>"]}
    assert copied_template_text(nested, TEMPLATE) == ["<what is not known>"]
    echoed = {"summary": "  <A fact that supports the scenario>  ".lower(), "key_evidence": []}
    assert copied_template_text(echoed, TEMPLATE)


def test_genuine_text_with_comparison_signs_is_not_flagged() -> None:
    ok = {"summary": "Amount < 500 and > 100 for 30 days; then 9,800 sent [S1]", "key_evidence": ["<5 minutes"],
          "likely_scenario": "MONEY_MULE"}
    assert copied_template_text(ok, TEMPLATE) == []


def test_template_copy_error_is_an_llm_error() -> None:
    from llm.types import LLMError

    assert issubclass(TemplateCopyError, LLMError) and TemplateCopyError.error_type == "template_copy"


def test_block_tags_cited_by_the_model_are_mapped_back_to_source_ids() -> None:
    from agents.base import retag_citations

    request = build_request(role="r", task="t", facts={}, untrusted=[("S1 Mule playbook v1", "[S1] text"),
                                                                     ("S2 Escalation v1", "[S2] text")])
    import re

    tags = re.findall(r"<<UNTRUSTED ([0-9a-f]{12}) source=(S\d+)", request.messages[0].content)
    (t1, _), (t2, _) = tags
    reply = ComplianceReview(summary="s", concerns=[f"Pass-through of funds [{t2}]"], cited_sources=[t1, "S2"])
    fixed = retag_citations(reply, ComplianceReview, request.messages[0].content)
    assert fixed.concerns == ["Pass-through of funds [S2]"] and fixed.cited_sources == ["S1", "S2"]
    with_summary = build_request(role="r", task="t", facts={}, untrusted=[("investigation summary", "x"),
                                                                          ("S1 Mule playbook v1", "[S1] text")])
    (other,) = [t for t, label in re.findall(r"<<UNTRUSTED ([0-9a-f]{12}) source=(\S+)",
                                             with_summary.messages[0].content) if label == "investigation"]
    stripped = retag_citations(ComplianceReview(summary="s", concerns=[f"New device [{other}]"],
                                                cited_sources=[other]), ComplianceReview,
                               with_summary.messages[0].content)
    assert stripped.concerns == ["New device"] and stripped.cited_sources == [""]
    untouched = ComplianceReview(summary="s", cited_sources=["S1"])
    assert retag_citations(untouched, ComplianceReview, request.messages[0].content) is untouched
