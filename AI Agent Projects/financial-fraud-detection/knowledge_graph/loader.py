"""Load graph input rows from the database.

Only the listed columns are selected. Fraud labels (``is_fraud_label``, ``fraud_pattern``) and the
synthetic ``is_synthetic_mule`` flag are never read (a test checks the compiled SQL).
"""

from __future__ import annotations

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

from knowledge_graph.builder import AccountRow, BeneficiaryRow, CardRow, GraphData, LoginRow, TransactionRow
from models.auth import CustomerLoginEvent
from models.banking import Account, Beneficiary, Card, Transaction


def statements() -> dict[str, Select]:  # type: ignore[type-arg]
    return {
        "accounts": select(Account.id, Account.customer_id),
        "cards": select(Card.id, Card.customer_id, Card.account_id),
        "beneficiaries": select(Beneficiary.id, Beneficiary.customer_id, Beneficiary.account_number,
                                Beneficiary.internal_account_id, Beneficiary.added_on, Beneficiary.country),
        "transactions": select(Transaction.id, Transaction.customer_id, Transaction.account_id,
                               Transaction.beneficiary_id, Transaction.device_id, Transaction.ip_address,
                               Transaction.occurred_at, Transaction.amount, Transaction.transaction_type),
        "logins": select(CustomerLoginEvent.customer_id, CustomerLoginEvent.device_id, CustomerLoginEvent.ip_address,
                         CustomerLoginEvent.occurred_at, CustomerLoginEvent.outcome),
    }


def load_graph_data(session: Session) -> GraphData:
    q = statements()
    return GraphData(
        accounts=[AccountRow(*r) for r in session.execute(q["accounts"])],
        cards=[CardRow(*r) for r in session.execute(q["cards"])],
        beneficiaries=[BeneficiaryRow(*r) for r in session.execute(q["beneficiaries"])],
        transactions=[TransactionRow(r[0], r[1], r[2], r[3], r[4], r[5], r[6], float(r[7]), str(r[8].value))
                      for r in session.execute(q["transactions"])],
        logins=[LoginRow(r[0], r[1], r[2], r[3], str(r[4].value)) for r in session.execute(q["logins"])],
    )


def data_signature(session: Session) -> tuple[object, ...]:
    """Cheap fingerprint: changes when rows are added, removed or (for transactions) re-timed."""
    return (
        session.scalar(select(func.count()).select_from(Account)),
        session.scalar(select(func.count()).select_from(Card)),
        tuple(session.execute(select(func.count(), func.max(Beneficiary.added_on)).select_from(Beneficiary)).one()),
        tuple(session.execute(select(func.count(), func.max(Transaction.occurred_at),
                                     func.max(Transaction.created_at)).select_from(Transaction)).one()),
        tuple(session.execute(select(func.count(), func.max(CustomerLoginEvent.occurred_at))
                              .select_from(CustomerLoginEvent)).one()),
    )
