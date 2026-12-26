"""Read-only banking data endpoints. Every route requires authentication and a permission."""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query

from api.deps import BankingServiceDep, require
from models.enums import RiskCategory, TransactionStatus, TransactionType
from schemas.banking import (
    AccountRead,
    CustomerRead,
    DatasetSummary,
    TransactionFilter,
    TransactionRead,
    TransactionStats,
)
from schemas.common import Page
from security.permissions import P

router = APIRouter(tags=["banking"])

EntityId = Annotated[str, Path(min_length=1, max_length=36, pattern=r"^[A-Za-z0-9\-]+$")]
Limit = Annotated[int, Query(ge=1, le=500)]
Offset = Annotated[int, Query(ge=0)]

DASHBOARD = [Depends(require(P.DASHBOARD_READ))]
TRANSACTIONS = [Depends(require(P.TRANSACTIONS_READ))]


@router.get("/data/summary", response_model=DatasetSummary, dependencies=DASHBOARD)
def dataset_summary(service: BankingServiceDep) -> DatasetSummary:
    return service.summary()


@router.get("/data/transaction-stats", response_model=TransactionStats, dependencies=DASHBOARD)
def transaction_stats(service: BankingServiceDep) -> TransactionStats:
    return service.transaction_stats()


@router.get("/customers", response_model=Page[CustomerRead], dependencies=TRANSACTIONS)
def list_customers(service: BankingServiceDep, limit: Limit = 50, offset: Offset = 0) -> Page[CustomerRead]:
    return service.list_customers(limit, offset)


@router.get("/customers/{customer_id}", response_model=CustomerRead, dependencies=TRANSACTIONS)
def get_customer(customer_id: EntityId, service: BankingServiceDep) -> CustomerRead:
    return service.get_customer(customer_id)


@router.get("/customers/{customer_id}/accounts", response_model=list[AccountRead], dependencies=TRANSACTIONS)
def customer_accounts(customer_id: EntityId, service: BankingServiceDep) -> list[AccountRead]:
    return service.customer_accounts(customer_id)


@router.get("/transactions", response_model=Page[TransactionRead], dependencies=TRANSACTIONS)
def list_transactions(
    service: BankingServiceDep,
    limit: Limit = 50,
    offset: Offset = 0,
    customer_id: Annotated[str | None, Query(max_length=36)] = None,
    account_id: Annotated[str | None, Query(max_length=36)] = None,
    transaction_type: TransactionType | None = None,
    status: TransactionStatus | None = None,
    risk_category: RiskCategory | None = None,
    min_amount: Annotated[Decimal | None, Query(ge=0)] = None,
    max_amount: Annotated[Decimal | None, Query(ge=0)] = None,
    search: Annotated[str | None, Query(max_length=64)] = None,
    transaction_id: Annotated[str | None, Query(max_length=36, pattern=r"^[A-Za-z0-9\-]+$")] = None,
) -> Page[TransactionRead]:
    filters = TransactionFilter(
        transaction_id=transaction_id,
        customer_id=customer_id,
        account_id=account_id,
        transaction_type=transaction_type,
        status=status,
        risk_category=risk_category,
        min_amount=min_amount,
        max_amount=max_amount,
        search=search,
    )
    return service.search_transactions(filters, limit, offset)


@router.get("/transactions/{transaction_id}", response_model=TransactionRead, dependencies=TRANSACTIONS)
def get_transaction(transaction_id: EntityId, service: BankingServiceDep) -> TransactionRead:
    return service.get_transaction(transaction_id)
