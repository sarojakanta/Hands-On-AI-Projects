"""Graph analysis: shared links, money-flow paths, mule-ring detection, neighbourhoods.

All functions take ``as_of`` (``None`` = everything known now) and ignore edges first seen later.

Ring rule (deterministic, explainable):

* Customers are linked when they use the same DEVICE or IP ("strong" links) or saved/paid the same
  external PAYEE account ("weak" link). Attribute nodes shared by more than ``hub_max`` customers
  (a public Wi-Fi IP, a big biller) are treated as hubs and do not link anyone.
* A connected group of linked customers is a **ring** when either
  (a) it has a strong link and (3+ members, or a common collector payee, or 2+ outside payers), or
  (b) it pays a common collector, receives money from 2+ outside customers and forwards at least
      half of that inflow.
  So two people sharing a laptop (a household) are not a ring; three accounts on one device that
  forward funds to one offshore payee are.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

import networkx as nx

from knowledge_graph.builder import edge_known, edge_summary, events, node, split

STRONG = {"DEVICE", "IP"}
LINK_KINDS = {"USES_DEVICE": "DEVICE", "USES_IP": "IP", "SAVED_PAYEE": "PAYEE", "PAYS": "PAYEE"}


# ------------------------------------------------------------------ basics
def owner(g: nx.MultiDiGraph, account: str) -> str | None:
    return g.nodes[account].get("owner") if account in g else None


def customer_accounts(g: nx.MultiDiGraph, customer: str) -> list[str]:
    c = node("CUSTOMER", customer)
    return [v for _, v, k in g.out_edges(c, keys=True) if k == "OWNS"] if c in g else []


def users_of(g: nx.MultiDiGraph, attribute: str, as_of: datetime | None) -> set[str]:
    """Customer ids linked to a DEVICE, IP or PAYEE node (PAYEE: saved it or paid it)."""
    out: set[str] = set()
    for u, _, k, d in g.in_edges(attribute, keys=True, data=True):
        if not edge_known(d, as_of):
            continue
        if k in ("USES_DEVICE", "USES_IP", "SAVED_PAYEE"):
            out.add(split(u)[1])
        elif k == "PAYS" and (o := owner(g, u)):
            out.add(o)
    return out


def _linking_attributes(g: nx.MultiDiGraph, customer: str, as_of: datetime | None) -> set[str]:
    c = node("CUSTOMER", customer)
    attrs = {v for _, v, k, d in g.out_edges(c, keys=True, data=True)
             if k in ("USES_DEVICE", "USES_IP", "SAVED_PAYEE") and split(v)[0] != "ACCOUNT" and edge_known(d, as_of)}
    for acc in customer_accounts(g, customer):
        attrs |= {v for _, v, k, d in g.out_edges(acc, keys=True, data=True)
                  if k == "PAYS" and split(v)[0] == "PAYEE" and edge_known(d, as_of)}
    return attrs


def shared_links(g: nx.MultiDiGraph, customer: str, as_of: datetime | None = None,
                 hub_max: int = 25) -> list[dict[str, Any]]:
    """Devices, IPs and external payees this customer shares with other customers."""
    out = []
    for attr in sorted(_linking_attributes(g, customer, as_of)):
        others = sorted(users_of(g, attr, as_of) - {customer})
        if others:
            kind, ident = split(attr)
            out.append({"via_type": kind, "via": ident, "others": others[:50], "other_count": len(others),
                        "hub": len(others) + 1 > hub_max})
    return out


def inbound(g: nx.MultiDiGraph, target: str, as_of: datetime | None = None,
            exclude_customers: Iterable[str] = ()) -> dict[str, Any]:
    """Money paid into an ACCOUNT or PAYEE node: distinct paying customers, count and total."""
    excluded = set(exclude_customers)
    payers: set[str] = set()
    total, count = 0.0, 0
    for u, _, k, d in g.in_edges(target, keys=True, data=True):
        if k != "PAYS" or (o := owner(g, u)) is None or o in excluded:
            continue
        evs = events(d, as_of)
        if evs:
            payers.add(o)
            count += len(evs)
            total += sum(a or 0 for _, a, _ in evs)
    return {"payers": sorted(payers), "count": count, "total": round(total, 2)}


# ------------------------------------------------------------------ money paths
def _hop(current: str, v: str, evs: list[tuple[datetime, float | None, str | None]],
         g: nx.MultiDiGraph) -> dict[str, Any]:
    amounts = [a or 0 for _, a, _ in evs]
    return {"from": current, "to": v, "to_owner": owner(g, v), "kind": "PAYS", "count": len(evs),
            "total_amount": round(sum(amounts), 2), "first": evs[0][0].isoformat(), "last": evs[-1][0].isoformat(),
            "_times": [t for t, _, _ in evs]}


def money_paths(g: nx.MultiDiGraph, start: str, as_of: datetime | None = None, max_hops: int = 3,
                since: datetime | None = None, window_hours: float = 72, limit: int = 25) -> list[list[dict[str, Any]]]:
    """Where money went from ``start`` (an ACCOUNT node), following PAYS edges in time order.

    A hop only counts payments made after a payment of the previous hop and within ``window_hours``
    of it, so ordinary transfers made months apart are not chained together. The first hop counts
    payments from ``since`` (if given) to ``since + window``. Internal ACCOUNTs are followed further
    (that is how a mule account forwards funds); an external PAYEE ends the path. Paths are ranked by
    the amount that reaches their last hop.
    """
    window = timedelta(hours=window_hours)
    paths: list[list[dict[str, Any]]] = []

    def matched(d: dict[str, Any], after: list[datetime] | None) -> list[tuple[datetime, float | None, str | None]]:
        evs = events(d, as_of)
        if after is None:
            return evs
        return [ev for ev in evs if any(t <= ev[0] <= t + window for t in after)]

    def walk(current: str, hops: list[dict[str, Any]], seen: set[str], after: list[datetime] | None) -> None:
        if len(paths) >= limit * 4:
            return
        nexts = []
        if len(hops) < max_hops:
            for _, v, k, d in g.out_edges(current, keys=True, data=True):
                if k == "PAYS" and v not in seen and (evs := matched(d, after)):
                    nexts.append((v, evs))
        if not nexts:
            if hops:
                paths.append(hops)
            return
        for v, evs in nexts:
            hop = _hop(current, v, evs, g)
            if split(v)[0] == "PAYEE":
                paths.append([*hops, hop])
            else:
                walk(v, [*hops, hop], seen | {v}, hop["_times"])

    if start in g:
        walk(start, [], {start}, [since] if since else None)
    paths.sort(key=lambda p: (-p[-1]["total_amount"], len(p)))
    for p in paths:
        for h in p:
            h.pop("_times", None)
    return paths[:limit]


def money_sources(g: nx.MultiDiGraph, account: str, before: datetime, window_hours: float = 72,
                  as_of: datetime | None = None) -> list[dict[str, Any]]:
    """Payments into ``account`` from other customers in the ``window_hours`` before ``before``
    (where the money that left at ``before`` may have come from)."""
    start = before - timedelta(hours=window_hours)
    acc_owner = owner(g, account)
    out = []
    for u, _, k, d in g.in_edges(account, keys=True, data=True):
        if k != "PAYS" or owner(g, u) in (None, acc_owner):
            continue
        evs = [ev for ev in events(d, as_of) if start <= ev[0] <= before]
        if evs:
            out.append({"from": u, "from_owner": owner(g, u), "to": account, "count": len(evs),
                        "total_amount": round(sum(a or 0 for _, a, _ in evs), 2), "first": evs[0][0].isoformat(),
                        "last": evs[-1][0].isoformat()})
    return sorted(out, key=lambda x: -x["total_amount"])


# ------------------------------------------------------------------ rings
def customer_links(g: nx.MultiDiGraph, as_of: datetime | None = None, hub_max: int = 25) -> nx.Graph:
    """Customer-to-customer graph; each edge lists the shared attributes (``via``)."""
    p = nx.Graph()
    for attr, data in g.nodes(data=True):
        if data.get("type") not in ("DEVICE", "IP", "PAYEE"):
            continue
        users = sorted(users_of(g, attr, as_of))
        if len(users) < 2 or len(users) > hub_max:
            continue
        for i, a in enumerate(users):
            for b in users[i + 1:]:
                if p.has_edge(a, b):
                    p.edges[a, b]["via"].add(attr)
                else:
                    p.add_edge(a, b, via={attr})
    return p


def _ring_id(members: Iterable[str]) -> str:
    return "RING-" + hashlib.sha1(",".join(sorted(members)).encode()).hexdigest()[:8].upper()


def describe_group(g: nx.MultiDiGraph, members: set[str], p: nx.Graph, as_of: datetime | None,
                   min_members: int = 3) -> dict[str, Any] | None:
    via: set[str] = set()
    for a, b, d in p.subgraph(members).edges(data=True):
        via |= d["via"]
    by_type: dict[str, list[str]] = defaultdict(list)
    for attr in sorted(via):
        kind, ident = split(attr)
        by_type[kind].append(ident)
    accounts = {acc for m in members for acc in customer_accounts(g, m)}
    # Collectors: external payees paid by 2+ members.
    paid_by: dict[str, set[str]] = defaultdict(set)
    outflow: dict[str, float] = defaultdict(float)
    for acc in accounts:
        for _, v, k, d in g.out_edges(acc, keys=True, data=True):
            if k == "PAYS" and split(v)[0] == "PAYEE" and (evs := events(d, as_of)):
                paid_by[v].add(owner(g, acc) or "")
                outflow[v] += sum(a or 0 for _, a, _ in evs)
    collectors = sorted(v for v, who in paid_by.items() if len(who) >= 2)
    payers: set[str] = set()
    inflow = 0.0
    for acc in accounts:
        info = inbound(g, acc, as_of, exclude_customers=members)
        payers |= set(info["payers"])
        inflow += info["total"]
    to_collectors = sum(outflow[c] for c in collectors)
    pass_through = round(to_collectors / inflow, 2) if inflow else None
    strong = bool(STRONG & set(by_type))
    rule_a = strong and (len(members) >= min_members or bool(collectors) or len(payers) >= 2)
    rule_b = bool(collectors) and len(payers) >= 2 and (pass_through or 0) >= 0.5
    if not (rule_a or rule_b):
        return None
    score = min(100, 15 * len({"DEVICE", "IP", "PAYEE"} & set(by_type)) + (20 if collectors else 0)
                + (15 if len(payers) >= 2 else 0) + (20 if (pass_through or 0) >= 0.5 else 0)
                + (10 if len(members) >= min_members else 0))
    reasons = []
    if by_type.get("DEVICE"):
        reasons.append(f"{len(members)} customers share {len(by_type['DEVICE'])} device(s)")
    if by_type.get("IP"):
        reasons.append(f"share {len(by_type['IP'])} IP address(es)")
    if collectors:
        reasons.append(f"{len(collectors)} common external payee(s) (possible collector)")
    if payers:
        reasons.append(f"money in from {len(payers)} other customer(s)")
    if pass_through is not None and pass_through >= 0.5:
        reasons.append(f"{pass_through:.0%} of that inflow forwarded to the collector(s)")
    return {"ring_id": _ring_id(members), "members": sorted(members), "size": len(members), "score": score,
            "rule": "shared device/IP" if rule_a else "collector with pass-through",
            "shared_devices": by_type.get("DEVICE", []), "shared_ips": by_type.get("IP", []),
            "shared_payees": by_type.get("PAYEE", []), "collectors": [split(c)[1] for c in collectors],
            "payers": sorted(payers), "inflow_total": round(inflow, 2), "to_collectors_total": round(to_collectors, 2),
            "pass_through_ratio": pass_through, "reasons": reasons}


def detect_rings(g: nx.MultiDiGraph, as_of: datetime | None = None, *, min_members: int = 3,
                 hub_max: int = 25) -> list[dict[str, Any]]:
    p = customer_links(g, as_of, hub_max)
    rings = []
    for component in nx.connected_components(p):
        ring = describe_group(g, set(component), p, as_of, min_members)
        if ring:
            rings.append(ring)
    return sorted(rings, key=lambda r: (-r["score"], -r["size"], r["ring_id"]))


# ------------------------------------------------------------------ display
def neighbourhood(g: nx.MultiDiGraph, centres: Iterable[str], as_of: datetime | None = None, hops: int = 2,
                  max_nodes: int = 120, hub_max: int = 25) -> dict[str, Any]:
    """Nodes and edges within ``hops`` of the centres (either edge direction), capped at ``max_nodes``.
    Hub attributes are shown but not expanded."""
    keep: list[str] = []
    seen: set[str] = set()
    frontier = [c for c in centres if c in g]
    for depth in range(hops + 1):
        nxt: list[str] = []
        for n in frontier:
            if n in seen or len(keep) >= max_nodes:
                continue
            seen.add(n)
            keep.append(n)
            if depth == hops:
                continue
            if g.nodes[n].get("type") in ("DEVICE", "IP", "PAYEE") and len(users_of(g, n, as_of)) > hub_max:
                continue
            for _, v, d in g.out_edges(n, data=True):
                if edge_known(d, as_of):
                    nxt.append(v)
            for u, _, d in g.in_edges(n, data=True):
                if edge_known(d, as_of):
                    nxt.append(u)
        frontier = nxt
    kept = set(keep)
    nodes = [{"id": n, "type": g.nodes[n].get("type", split(n)[0]), "label": split(n)[1]} for n in keep]
    edges = [{"source": u, "target": v, **edge_summary(d, as_of)}
             for u, v, d in g.edges(data=True) if u in kept and v in kept and edge_known(d, as_of)]
    return {"nodes": nodes, "edges": edges, "truncated": len(keep) >= max_nodes}
