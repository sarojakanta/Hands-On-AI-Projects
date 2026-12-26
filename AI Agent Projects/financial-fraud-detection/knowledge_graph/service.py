"""Cached knowledge graph and the queries used by the API, the dashboard and the Knowledge Graph agent.

The graph is built in memory from the database (about 25k transactions build in a few seconds) and
rebuilt only when ``data_signature`` changes, for example after ingestion. One instance per database
URL is shared by API requests and background agent runs; building is serialised by a lock.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime
from typing import Any

import networkx as nx
from sqlalchemy.orm import Session

from app.config import Settings
from app.logging_config import get_logger
from knowledge_graph.analysis import (
    customer_accounts,
    detect_rings,
    inbound,
    money_paths,
    money_sources,
    neighbourhood,
    shared_links,
    users_of,
)
from knowledge_graph.builder import build_graph, node, payee_node, split
from knowledge_graph.loader import data_signature, load_graph_data
from models.banking import Beneficiary, Transaction

logger = get_logger(__name__)
_services: dict[str, GraphService] = {}
_registry_lock = threading.Lock()


def get_graph_service(settings: Settings) -> GraphService:
    key = settings.resolved_database_url
    with _registry_lock:
        if key not in _services:
            _services[key] = GraphService(settings)
        return _services[key]


class GraphService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._lock = threading.Lock()
        self._graph: nx.MultiDiGraph | None = None
        self._signature: tuple[object, ...] | None = None
        self._rings: list[dict[str, Any]] | None = None
        self.built_at: datetime | None = None
        self.build_seconds: float | None = None

    # ------------------------------------------------------------- cache
    def graph(self, session: Session) -> nx.MultiDiGraph:
        signature = data_signature(session)
        if self._graph is not None and signature == self._signature:
            return self._graph
        with self._lock:
            if self._graph is None or signature != self._signature:
                started = time.perf_counter()
                graph = build_graph(load_graph_data(session))
                self._graph, self._signature, self._rings = graph, signature, None
                self.build_seconds = round(time.perf_counter() - started, 2)
                self.built_at = datetime.now().astimezone()
                logger.info("Knowledge graph built", extra={"nodes": graph.number_of_nodes(),
                                                            "edges": graph.number_of_edges(),
                                                            "seconds": self.build_seconds})
            return self._graph

    def rings(self, session: Session) -> list[dict[str, Any]]:
        g = self.graph(session)
        with self._lock:
            if self._rings is None or self._graph is not g:
                self._rings = detect_rings(g, min_members=self.settings.graph_ring_min_members,
                                           hub_max=self.settings.graph_hub_max_customers)
            return self._rings

    def stats(self, session: Session) -> dict[str, Any]:
        g = self.graph(session)
        by_type: dict[str, int] = {}
        for _, d in g.nodes(data=True):
            by_type[d.get("type", "?")] = by_type.get(d.get("type", "?"), 0) + 1
        by_kind: dict[str, int] = {}
        for _, _, k in g.edges(keys=True):
            by_kind[k] = by_kind.get(k, 0) + 1
        return {"nodes": g.number_of_nodes(), "edges": g.number_of_edges(), "nodes_by_type": by_type,
                "edges_by_kind": by_kind, "rings": len(self.rings(session)), "built_from": g.graph.get("built_from"),
                "built_at": self.built_at.isoformat() if self.built_at else None, "build_seconds": self.build_seconds}

    # ------------------------------------------------------------- queries
    def ring_of(self, session: Session, customer_ids: set[str]) -> dict[str, Any] | None:
        for ring in self.rings(session):
            if customer_ids & set(ring["members"]):
                return ring
        return None

    def customer_view(self, session: Session, customer_id: str) -> dict[str, Any]:
        g = self.graph(session)
        c = node("CUSTOMER", customer_id)
        if c not in g:
            return {"found": False}
        s = self.settings
        accounts = customer_accounts(g, customer_id)
        return {"found": True, "customer_id": customer_id,
                "shared": shared_links(g, customer_id, hub_max=s.graph_hub_max_customers),
                "inbound": {split(a)[1]: inbound(g, a, exclude_customers=[customer_id]) for a in accounts},
                "money_paths": sorted((p for a in accounts for p in money_paths(
                    g, a, max_hops=s.graph_max_hops, window_hours=s.graph_flow_window_hours)),
                    key=lambda p: -p[-1]["total_amount"])[:25],
                "ring": self.ring_of(session, {customer_id}),
                "subgraph": neighbourhood(g, [c], hops=2, max_nodes=s.graph_view_max_nodes,
                                          hub_max=s.graph_hub_max_customers)}

    def related(self, session: Session, transaction_id: str) -> dict[str, Any]:
        """Relationships around one transaction, for the Knowledge Graph agent (all data known now)."""
        txn = session.get(Transaction, transaction_id)
        if txn is None:
            return {"entities": [], "links": [], "suspicious": [], "paths": [], "ring": None, "provider": "networkx"}
        g = self.graph(session)
        s = self.settings
        hub = s.graph_hub_max_customers
        customer = txn.customer_id
        account = node("ACCOUNT", txn.account_id)
        entities = [{"type": "CUSTOMER", "id": customer}, {"type": "ACCOUNT", "id": txn.account_id},
                    {"type": "TRANSACTION", "id": txn.id}]
        links: list[dict[str, Any]] = []
        suspicious: list[dict[str, Any]] = []
        involved = {customer}

        for attr, label in ((node("DEVICE", txn.device_id), "Device") if txn.device_id else (None, None),
                            (node("IP", txn.ip_address), "IP address") if txn.ip_address else (None, None)):
            if attr is None or attr not in g:
                continue
            kind, ident = split(attr)
            entities.append({"type": kind, "id": ident})
            others = sorted(users_of(g, attr, None) - {customer})
            links += [{"type": f"SHARES_{kind}", "from": customer, "to": o, "via": ident} for o in others[:50]]
            if others and len(others) + 1 <= hub:
                suspicious.append({"type": f"shared_{kind.lower()}",
                                   "detail": f"{label} {ident} is also used by {len(others)} other customer(s)"})

        destination = None
        if txn.beneficiary_id:
            ben = session.get(Beneficiary, txn.beneficiary_id)
            if ben is not None:
                destination = payee_node(ben)  # type: ignore[arg-type]
                entities.append({"type": "BENEFICIARY", "id": ben.id, "account_number": ben.account_number,
                                 "country": ben.country})
                payers = sorted(users_of(g, destination, None) - {customer})
                links += [{"type": "SAME_PAYEE_ACCOUNT", "from": customer, "to": c, "via": ben.account_number}
                          for c in payers[:50]]
                if split(destination)[0] == "PAYEE" and len(payers) >= 2:
                    suspicious.append({"type": "shared_collector",
                                       "detail": f"Payee account is also paid or saved by {len(payers)} other "
                                                 "customers (possible collector account)"})
                if split(destination)[0] == "ACCOUNT":
                    dest_owner = g.nodes[destination].get("owner")
                    if dest_owner:
                        involved.add(dest_owner)
                        links.append({"type": "PAYS_INTERNAL_ACCOUNT", "from": customer, "to": dest_owner,
                                      "via": ben.internal_account_id})
                    info = inbound(g, destination)
                    if len(info["payers"]) >= 3:
                        suspicious.append({"type": "many_payers_to_internal_account",
                                           "detail": f"Receiving account {ben.internal_account_id} receives money "
                                                     f"from {len(info['payers'])} customers"})

        own_in = set()
        for acc in customer_accounts(g, customer):
            own_in |= set(inbound(g, acc, exclude_customers=[customer])["payers"])
        links += [{"type": "RECEIVES_FROM", "from": c, "to": customer} for c in sorted(own_in)[:50]]
        if len(own_in) >= 3:
            suspicious.append({"type": "many_inbound_payers",
                               "detail": f"Customer's accounts receive money from {len(own_in)} other customers"})

        # Follow the money in time order (each hop within the flow window of the previous one).
        window = s.graph_flow_window_hours
        sources: list[dict[str, Any]] = []
        if destination and split(destination)[0] == "ACCOUNT":
            # Paid into an account at this bank: where did it go next?
            paths = money_paths(g, destination, max_hops=s.graph_max_hops, since=txn.occurred_at,
                                window_hours=window)
            onward = [p for p in paths if split(p[-1]["to"])[0] == "PAYEE"]
            if onward:
                p = onward[0]
                suspicious.append({"type": "funds_to_external_payee",
                                   "detail": f"Within {window:.0f} h the receiving account sent "
                                             f"{p[-1]['total_amount']:,.2f} on to external payee "
                                             f"{split(p[-1]['to'])[1]} via {len(p)} hop(s)"})
        else:
            # Paid out of this bank: where did the money come from just before?
            paths = money_paths(g, account, max_hops=s.graph_max_hops, since=txn.occurred_at, window_hours=0)
            sources = money_sources(g, account, before=txn.occurred_at, window_hours=window)
            received = sum(x["total_amount"] for x in sources)
            if sources and received >= 0.5 * float(txn.amount):
                payer_ids = sorted({x["from_owner"] for x in sources})
                suspicious.append({"type": "funds_received_then_sent",
                                   "detail": f"In the {window:.0f} h before, the account received {received:,.2f} "
                                             f"from {len(payer_ids)} other customer(s) (possible pass-through)"})
        ring = self.ring_of(session, involved)
        if ring:
            who = ("The customer is a member of" if customer in ring["members"]
                   else "The money went to a member of")
            suspicious.append({"type": "mule_ring", "role": "member" if customer in ring["members"] else "payer",
                               "detail": f"{who} suspected ring {ring['ring_id']} ({ring['size']} customers, score "
                                         f"{ring['score']}): " + "; ".join(ring["reasons"])})
        centres = [node("CUSTOMER", c) for c in involved] + ([destination] if destination else [])
        return {"entities": entities, "links": links[:200], "suspicious": suspicious,
                "paths": [[{k: h[k] for k in ("from", "to", "to_owner", "count", "total_amount", "first", "last")
                            if k in h} for h in p] for p in paths[:10]],
                "sources": sources[:10], "ring": ring, "subgraph": neighbourhood(g, centres, hops=2, max_nodes=min(60, s.graph_view_max_nodes),
                                                        hub_max=hub),
                "provider": "networkx"}
