"""Deterministic guards around the local LLM: scenario hints, known-missing filter, concern checks."""

from __future__ import annotations

from agents.base import citation_warnings
from agents.investigation import split_concerns
from agents.scenarios import available_information, drop_known_missing, repeats, scenario_hints

# Rules triggered by the live smoke cases (TXN-00019019 account takeover, TXN-00019666 money mule).
ATO_RULES = ["R01_LARGE_VS_HISTORY", "R05_NEW_BENEFICIARY_LARGE", "R06_FOREIGN_NEW_BENEFICIARY", "R08_NEW_COUNTRY",
             "R10_UNUSUAL_HOUR", "R11_FAILED_LOGINS", "R12_NEW_DEVICE"]
MULE_RULES = ["R01_LARGE_VS_HISTORY", "R05_NEW_BENEFICIARY_LARGE", "R06_FOREIGN_NEW_BENEFICIARY", "R14_PASS_THROUGH"]
MULE_GRAPH = [{"type": "shared_device", "detail": "Device D is also used by 2 other customer(s)"},
              {"type": "shared_collector", "detail": "Payee account is also paid by 2 other customers"}]


def test_failed_logins_new_device_and_new_payee_rank_account_takeover_first() -> None:
    hints = scenario_hints(ATO_RULES)
    assert hints[0]["scenario"] == "ACCOUNT_TAKEOVER" and "R11_FAILED_LOGINS" in hints[0]["matched"]
    assert "NEW_BENEFICIARY" in [h["scenario"] for h in hints]


def test_pass_through_and_shared_links_rank_money_mule_first() -> None:
    hints = scenario_hints(MULE_RULES, MULE_GRAPH)
    assert hints[0]["scenario"] == "MONEY_MULE"
    assert {"R14_PASS_THROUGH", "graph:collector", "graph:shared_device"} <= set(hints[0]["matched"])


def test_no_rules_no_hints() -> None:
    assert scenario_hints([]) == [] and len(scenario_hints(ATO_RULES, limit=2)) == 2


def test_missing_items_that_were_provided_are_removed() -> None:
    state = {"case": {"transaction": {"device_id": "D1"}, "beneficiary": {"id": "B"}},
             "findings": {"customer_behaviour": {"deterministic": {"logins_24h": [], "profile": {"x": 1}}},
                          "knowledge_graph": {"deterministic": {}}}}
    available = available_information(state)
    assert {"login history (24 h)", "device information", "payee details"} <= set(available)
    kept, removed = drop_known_missing(["Customer's login history", "Device information for usual transactions",
                                        "Customer confirmation of the payment"], available)
    assert kept == ["Customer confirmation of the payment"] and len(removed) == 2


def test_nothing_removed_when_the_topic_was_not_provided() -> None:
    assert drop_known_missing(["Customer's login history"], []) == (["Customer's login history"], [])


def test_concerns_need_a_valid_source_and_a_known_fact() -> None:
    kept, unverified = split_concerns(
        ["Funds passed straight through the account [S1]", "Transaction involves a bank employee (unknown) [S3]",
         "Customer is high risk", "Pass-through above the limit [S9]"], {"S1", "S3"})
    assert kept == ["Funds passed straight through the account [S1]"] and len(unverified) == 3


def test_block_tags_cited_as_sources_are_ignored() -> None:
    sources = [{"source_id": "S1", "text": "Check the pass-through ratio."}]
    cited, warnings = citation_warnings(["S1", "b90dd6638547", "[S1]"], sources, "Check it [S1]", {})
    assert cited == ["S1"] and warnings == []
    _, warnings = citation_warnings(["S4"], sources, "", {})
    assert warnings and "S4" in warnings[0]


def test_repeated_summary_is_detected() -> None:
    earlier = "transaction_analysis: Transaction flagged due to critical risk score and multiple unusual factors."
    assert repeats("Transaction flagged due to critical risk score and multiple unusual factors.", earlier)
    assert not repeats("Likely account takeover: failed logins, new device, then a new foreign payee.", earlier)


def test_satisfied_conditions_are_not_concerns() -> None:
    kept, unverified = split_concerns(["The customer KYC status is VERIFIED [S1]",
                                       "The transaction amount is below the configured threshold [S4]",
                                       "Funds sent out within 2 hours of arriving [S2]"], {"S1", "S2", "S4"})
    assert kept == ["Funds sent out within 2 hours of arriving [S2]"] and len(unverified) == 2


def test_escalation_required_for_suspected_mule_when_a_policy_says_so() -> None:
    from agents.investigation import escalation_by_policy

    policy = [{"source_id": "S1", "text": "Record keeping rules."},
              {"source_id": "S2", "text": "Analysts who suspect money laundering must escalate to compliance."}]
    assert escalation_by_policy("MONEY_MULE", None, policy) == "S2"
    assert escalation_by_policy("NEW_BENEFICIARY", "MONEY_MULE", policy) == "S2"  # rule hint is enough
    assert escalation_by_policy("ACCOUNT_TAKEOVER", "ACCOUNT_TAKEOVER", policy) is None
    assert escalation_by_policy("MONEY_MULE", None, policy[:1]) is None  # no policy, no rule
