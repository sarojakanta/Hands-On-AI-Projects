"""Entity graph of the bank's data (NetworkX ``MultiDiGraph``).

Nodes are ``"<TYPE>:<id>"`` strings: CUSTOMER, ACCOUNT, CARD, DEVICE, IP and PAYEE (an external
payee account number; payees held at this bank point at their internal ACCOUNT node instead).
Merchants are left out on purpose: a popular shop links thousands of unrelated customers.

Edges have a ``kind`` key and keep their events (time, amount, reference), so every query can be
limited to what was known at a point in time (``as_of``):

=================  ===========================  ==========================================
kind               from -> to                   source
=================  ===========================  ==========================================
OWNS               CUSTOMER -> ACCOUNT          accounts
HAS_CARD           CUSTOMER -> CARD             cards
USES_DEVICE        CUSTOMER -> DEVICE           transactions and online-banking logins
USES_IP            CUSTOMER -> IP               transactions and online-banking logins
SAVED_PAYEE        CUSTOMER -> PAYEE | ACCOUNT  beneficiaries (when the payee was added)
PAYS               ACCOUNT  -> PAYEE | ACCOUNT  outgoing transfers to a beneficiary
=================  ===========================  ==========================================

The input rows deliberately have no fraud labels or synthetic mule flags: the graph can only use
what a bank would really know.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import networkx as nx

NODE_TYPES = ("CUSTOMER", "ACCOUNT", "CARD", "DEVICE", "IP", "PAYEE")
ATTRIBUTE_KINDS = {"USES_DEVICE": "DEVICE", "USES_IP": "IP", "SAVED_PAYEE": "PAYEE"}


def node(kind: str, ident: str) -> str:
    return f"{kind}:{ident}"


def split(n: str) -> tuple[str, str]:
    kind, _, ident = n.partition(":")
    return kind, ident


@dataclass(frozen=True)
class AccountRow:
    id: str
    customer_id: str


@dataclass(frozen=True)
class CardRow:
    id: str
    customer_id: str
    account_id: str


@dataclass(frozen=True)
class BeneficiaryRow:
    id: str
    customer_id: str
    account_number: str
    internal_account_id: str | None
    added_on: datetime
    country: str


@dataclass(frozen=True)
class TransactionRow:
    id: str
    customer_id: str
    account_id: str
    beneficiary_id: str | None
    device_id: str | None
    ip_address: str | None
    occurred_at: datetime
    amount: float
    transaction_type: str


@dataclass(frozen=True)
class LoginRow:
    customer_id: str
    device_id: str
    ip_address: str
    occurred_at: datetime
    outcome: str


@dataclass
class GraphData:
    accounts: list[AccountRow] = field(default_factory=list)
    cards: list[CardRow] = field(default_factory=list)
    beneficiaries: list[BeneficiaryRow] = field(default_factory=list)
    transactions: list[TransactionRow] = field(default_factory=list)
    logins: list[LoginRow] = field(default_factory=list)


FAILED_LOGIN = "login:FAILED"


def _event(g: nx.MultiDiGraph, u: str, v: str, kind: str, at: datetime, amount: float | None = None,
           ref: str | None = None) -> None:
    if not g.has_edge(u, v, key=kind):
        g.add_edge(u, v, key=kind, kind=kind, events=[])
    g.edges[u, v, kind]["events"].append((at, amount, ref))


def payee_node(b: BeneficiaryRow) -> str:
    return node("ACCOUNT", b.internal_account_id) if b.internal_account_id else node("PAYEE", b.account_number)


def build_graph(data: GraphData) -> nx.MultiDiGraph:
    g = nx.MultiDiGraph()
    for a in data.accounts:
        g.add_node(node("CUSTOMER", a.customer_id), type="CUSTOMER")
        g.add_node(node("ACCOUNT", a.id), type="ACCOUNT", owner=a.customer_id)
        g.add_edge(node("CUSTOMER", a.customer_id), node("ACCOUNT", a.id), key="OWNS", kind="OWNS", events=[])
    for c in data.cards:
        g.add_node(node("CARD", c.id), type="CARD", account=c.account_id)
        g.add_edge(node("CUSTOMER", c.customer_id), node("CARD", c.id), key="HAS_CARD", kind="HAS_CARD", events=[])
    payees: dict[str, str] = {}
    for b in data.beneficiaries:
        target = payee_node(b)
        payees[b.id] = target
        if not g.has_node(target):
            g.add_node(target, type=split(target)[0], country=b.country)
        _event(g, node("CUSTOMER", b.customer_id), target, "SAVED_PAYEE", b.added_on, ref=b.id)
    for t in data.transactions:
        cust = node("CUSTOMER", t.customer_id)
        if t.device_id:
            g.add_node(node("DEVICE", t.device_id), type="DEVICE")
            _event(g, cust, node("DEVICE", t.device_id), "USES_DEVICE", t.occurred_at, ref=t.id)
        if t.ip_address:
            g.add_node(node("IP", t.ip_address), type="IP")
            _event(g, cust, node("IP", t.ip_address), "USES_IP", t.occurred_at, ref=t.id)
        if t.beneficiary_id and t.beneficiary_id in payees:
            _event(g, node("ACCOUNT", t.account_id), payees[t.beneficiary_id], "PAYS", t.occurred_at,
                   amount=t.amount, ref=t.id)
    for e in data.logins:
        cust = node("CUSTOMER", e.customer_id)
        ref = FAILED_LOGIN if e.outcome != "SUCCESS" else "login"
        g.add_node(node("DEVICE", e.device_id), type="DEVICE")
        g.add_node(node("IP", e.ip_address), type="IP")
        _event(g, cust, node("DEVICE", e.device_id), "USES_DEVICE", e.occurred_at, ref=ref)
        _event(g, cust, node("IP", e.ip_address), "USES_IP", e.occurred_at, ref=ref)
    for _, _, d in g.edges(data=True):
        d["events"].sort(key=lambda ev: ev[0])
    g.graph["built_from"] = {"accounts": len(data.accounts), "cards": len(data.cards),
                             "beneficiaries": len(data.beneficiaries), "transactions": len(data.transactions),
                             "logins": len(data.logins)}
    return g


# ------------------------------------------------------------ time-limited views
def events(d: dict[str, Any], as_of: datetime | None) -> list[tuple[datetime, float | None, str | None]]:
    if as_of is None:
        return d["events"]
    return [ev for ev in d["events"] if ev[0] <= as_of]


def edge_known(d: dict[str, Any], as_of: datetime | None) -> bool:
    """Structural edges (OWNS, HAS_CARD) have no events and are always known."""
    return not d["events"] or bool(events(d, as_of))


def edge_summary(d: dict[str, Any], as_of: datetime | None) -> dict[str, Any]:
    evs = events(d, as_of)
    amounts = [a for _, a, _ in evs if a is not None]
    failed = sum(1 for _, _, ref in evs if ref == FAILED_LOGIN)
    return {"kind": d["kind"], "count": len(evs), "first": evs[0][0].isoformat() if evs else None,
            "last": evs[-1][0].isoformat() if evs else None,
            **({"total_amount": round(sum(amounts), 2)} if amounts else {}),
            **({"failed_logins": failed} if failed else {})}
