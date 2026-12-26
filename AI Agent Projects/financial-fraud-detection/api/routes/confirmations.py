"""Customer confirmations (simulation): held payments for staff, and the in-app customer simulator.

Nothing is sent to a real customer. The simulator endpoints stand in for the customer's banking
app and are disabled (404) in production.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from pydantic import BaseModel, ConfigDict, Field

from api.deps import ConfirmationServiceDep, SettingsDep, require
from models.enums import ChallengeStatus
from security.permissions import P
from security.principal import Principal

router = APIRouter(tags=["customer confirmations"])
Reader = Annotated[Principal, Depends(require(P.ALERTS_READ))]
Triage = Annotated[Principal, Depends(require(P.ALERTS_TRIAGE))]
Simulator = Annotated[Principal, Depends(require(P.TRANSACTIONS_INGEST))]
Uuid = Annotated[str, Path(min_length=36, max_length=36, pattern=r"^[0-9a-f\-]{36}$")]
CustomerId = Annotated[str | None, Query(max_length=36, pattern=r"^[A-Za-z0-9\-]+$")]


class ResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["RELEASE", "KEEP"]
    comment: str = Field(min_length=5, max_length=2000)


class AnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answer: Literal["YES", "NO"]


def _simulator_enabled(settings: SettingsDep) -> None:
    if settings.is_production:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")


SIMULATOR = [Depends(_simulator_enabled)]


def _redact(item: dict[str, Any], user: Principal) -> dict[str, Any]:
    # Customer names are customer data: only for users who may read it.
    if P.TRANSACTIONS_READ not in user.permissions:
        item = {**item, "customer_name": None}
    return item


# ------------------------------------------------------------------ staff
@router.get("/confirmations")
def list_confirmations(user: Reader, service: ConfirmationServiceDep,
                       status_: Annotated[ChallengeStatus | None, Query(alias="status")] = None,
                       customer_id: CustomerId = None,
                       limit: Annotated[int, Query(ge=1, le=200)] = 50,
                       offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    """Held transactions and their customer confirmations (newest first). Expired ones are updated first."""
    page = service.list(status=status_.value if status_ else None, customer_id=customer_id, limit=limit,
                        offset=offset)
    page["items"] = [_redact(i, user) for i in page["items"]]
    return page


@router.get("/confirmations/{challenge_id}")
def get_confirmation(challenge_id: Uuid, user: Reader, service: ConfirmationServiceDep) -> dict[str, Any]:
    return _redact(service.detail(challenge_id), user)


@router.post("/confirmations/{challenge_id}/resolve")
def resolve_hold(challenge_id: Uuid, body: ResolveRequest, user: Triage,
                 service: ConfirmationServiceDep) -> dict[str, Any]:
    """Analyst decision on a held transaction the customer has not answered: RELEASE or KEEP the hold."""
    return _redact(service.resolve(user, challenge_id, body.decision, body.comment), user)


# ------------------------------------------------------------------ in-app customer simulator
@router.get("/simulator/inbox", dependencies=SIMULATOR)
def simulator_inbox(_: Simulator, service: ConfirmationServiceDep, customer_id: CustomerId = None,
                    limit: Annotated[int, Query(ge=1, le=200)] = 50) -> dict[str, Any]:
    """What the customer's (simulated) banking app would show."""
    return service.list(customer_id=customer_id, limit=limit)


@router.post("/simulator/confirmations/{challenge_id}/answer", dependencies=SIMULATOR)
def simulator_answer(challenge_id: Uuid, body: AnswerRequest, user: Simulator,
                     service: ConfirmationServiceDep) -> dict[str, Any]:
    """Answer as the customer: YES = "it was me" (release), NO = "it wasn't me" (block + case). Single use."""
    return service.answer(challenge_id, body.answer, simulated_by=user.username)
