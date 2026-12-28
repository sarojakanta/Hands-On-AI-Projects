"""Mock insurer eligibility API (deterministic, synthetic).

Outcome by the LAST DIGIT of the member id, so every branch can be demonstrated:
    0-5 -> active policy (eligible)
    6-7 -> lapsed policy (not eligible)
    8   -> insurer cannot decide automatically (pending manual review)
    9   -> insurer service timeout (error)
Documents already on file: even last digit -> photo ID and insurance card; odd -> photo ID only.
A real integration (e.g. a TPA or claims exchange API) would implement the same ``check`` method.
"""
import uuid
from dataclasses import dataclass, field


class InsurerUnavailable(Exception):
    """The insurer service did not answer."""


@dataclass
class EligibilityResponse:
    status: str  # active | inactive | pending
    gateway_reference: str
    plan_name: str = ""
    coverage: dict = field(default_factory=dict)
    documents_on_file: list[str] = field(default_factory=list)
    message: str = ""


class MockInsurerGateway:
    def check(self, provider_code: str, member_id: str, cashless_supported: bool) -> EligibilityResponse:
        digit = int(next((c for c in reversed(member_id) if c.isdigit()), "0"))
        ref = f"{provider_code}-{uuid.uuid4().hex[:8].upper()}"
        on_file = ["Government photo ID", "Insurance card or e-card"] if digit % 2 == 0 else ["Government photo ID"]
        if digit == 9:
            raise InsurerUnavailable("Insurer service timed out")
        if digit == 8:
            return EligibilityResponse("pending", ref, documents_on_file=on_file,
                                       message="Member record needs manual verification by the insurer")
        if digit in (6, 7):
            return EligibilityResponse("inactive", ref, plan_name="Individual Health Plan", documents_on_file=on_file,
                                       message="Policy is not active (lapsed or expired)")
        return EligibilityResponse(
            "active", ref, plan_name="Family Floater Health Plan", documents_on_file=on_file,
            coverage={"outpatient_consultation": True, "cashless": cashless_supported,
                      "copay_percent": 10 if digit < 3 else 20, "valid_until": "2027-03-31"},
            message="Policy active")


_gateway = MockInsurerGateway()


def get_insurer_gateway() -> MockInsurerGateway:
    return _gateway
