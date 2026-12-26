"""Structured outputs the LLM must return for each agent. Validated with Pydantic; bounded sizes.

Note what is *not* here: the LLM never returns risk scores (the Fraud Risk agent is
deterministic) and never chooses action targets (targets are derived from the case data).
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Severity = Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"]
Text = Field(max_length=1500)


class Observation(BaseModel):
    category: Literal["amount", "frequency", "rapid_succession", "new_beneficiary", "location", "merchant",
                      "international", "withdrawal", "transfer", "device", "access", "other"]
    description: str = Field(max_length=500)


class TransactionAnalysis(BaseModel):
    summary: str = Text
    observations: list[Observation] = Field(default_factory=list, max_length=12)
    severity: Severity = "LOW"


class BehaviourAnalysis(BaseModel):
    summary: str = Text
    deviations: list[str] = Field(default_factory=list, max_length=12)
    consistent_with_history: bool = True


class RecommendedAction(BaseModel):
    action_type: Literal["FREEZE_TRANSACTION", "BLOCK_CARD", "BLOCK_BENEFICIARY", "BLOCK_ACCOUNT"]
    justification: str = Field(max_length=500)


class InvestigationAssessment(BaseModel):
    summary: str = Text
    likely_scenario: Literal["ACCOUNT_TAKEOVER", "UNUSUAL_TRANSFER", "RAPID_REPEATED", "NEW_BENEFICIARY",
                             "UNUSUAL_CARD_PURCHASE", "UNUSUAL_LOCATION", "MONEY_MULE", "LEGITIMATE",
                             "UNKNOWN"] = "UNKNOWN"
    confidence: Literal["low", "medium", "high"] = "low"
    key_evidence: list[str] = Field(default_factory=list, max_length=10)
    missing_information: list[str] = Field(default_factory=list, max_length=10)
    next_steps: list[str] = Field(default_factory=list, max_length=10)
    recommended_actions: list[RecommendedAction] = Field(default_factory=list, max_length=4)
    cited_sources: list[str] = Field(default_factory=list, max_length=10)


class ComplianceCheck(BaseModel):
    check: str = Field(max_length=300)
    status: Literal["met", "not_met", "unknown"] = "unknown"
    source: str = Field(default="", max_length=10)


class ComplianceReview(BaseModel):
    summary: str = Text
    concerns: list[str] = Field(default_factory=list, max_length=10)
    workflow_checks: list[ComplianceCheck] = Field(default_factory=list, max_length=10)
    escalation_required: bool = False
    cited_sources: list[str] = Field(default_factory=list, max_length=10)


class ReportNarrative(BaseModel):
    executive_summary: str = Field(max_length=2500)
    key_findings: list[str] = Field(default_factory=list, max_length=10)
    analyst_recommendations: list[str] = Field(default_factory=list, max_length=10)
