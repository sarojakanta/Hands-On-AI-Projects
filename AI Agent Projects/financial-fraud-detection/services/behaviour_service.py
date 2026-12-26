from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ml.behaviour import build_profile
from models.banking import Beneficiary, Customer
from repositories.risk import RiskDataRepository
from services.errors import NotFoundError


class BehaviourService:
    def __init__(self, session: Session, clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self.session = session
        self.clock = clock
        self.data = RiskDataRepository(session)

    def profile(self, customer_id: str, as_of: datetime | None = None) -> dict[str, Any]:
        if self.session.get(Customer, customer_id) is None:
            raise NotFoundError("Customer", customer_id)
        txns, logins = self.data.customer_events(customer_id)
        if as_of is None:
            # Synthetic history ends in the past, so "now" would show an empty recent window.
            # Default to just after the customer's latest transaction instead.
            as_of = (max(t.occurred_at for t in txns) + timedelta(seconds=1)) if txns else self.clock()
        added = list(self.session.scalars(select(Beneficiary.added_on).where(Beneficiary.customer_id == customer_id)))
        return {"customer_id": customer_id,
                **build_profile(txns, logins, as_of=as_of, beneficiaries_added=added)}
