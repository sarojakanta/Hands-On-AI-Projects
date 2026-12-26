"""Knowledge graph (read-only): stats, mule rings, customer and transaction networks.

Same permission as the banking data (``transactions:read``). Results contain ids, not names.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query

from api.deps import SessionDep, SettingsDep, require
from knowledge_graph.analysis import neighbourhood
from knowledge_graph.builder import node
from knowledge_graph.service import get_graph_service
from security.permissions import P
from security.principal import Principal
from services.errors import NotFoundError

router = APIRouter(prefix="/graph", tags=["knowledge graph"])
Reader = Annotated[Principal, Depends(require(P.TRANSACTIONS_READ))]
EntityId = Annotated[str, Path(min_length=1, max_length=36, pattern=r"^[A-Za-z0-9\-]+$")]
RingId = Annotated[str, Path(pattern=r"^RING-[0-9A-F]{8}$")]


@router.get("/stats")
def graph_stats(_: Reader, session: SessionDep, settings: SettingsDep) -> dict[str, Any]:
    """Node and edge counts, ring count, build time. The graph is rebuilt when the data changes."""
    return get_graph_service(settings).stats(session)


@router.get("/rings")
def list_rings(_: Reader, session: SessionDep, settings: SettingsDep,
               min_score: Annotated[int, Query(ge=0, le=100)] = 0) -> list[dict[str, Any]]:
    """Suspected mule rings, highest score first. Rule-based; a ring is a lead, not a finding of fraud."""
    return [r for r in get_graph_service(settings).rings(session) if r["score"] >= min_score]


@router.get("/rings/{ring_id}")
def get_ring(ring_id: RingId, _: Reader, session: SessionDep, settings: SettingsDep) -> dict[str, Any]:
    service = get_graph_service(settings)
    ring = next((r for r in service.rings(session) if r["ring_id"] == ring_id), None)
    if ring is None:
        raise NotFoundError("Ring", ring_id)
    centres = [node("CUSTOMER", m) for m in ring["members"]]
    return {**ring, "subgraph": neighbourhood(service.graph(session), centres, hops=2,
                                              max_nodes=settings.graph_view_max_nodes,
                                              hub_max=settings.graph_hub_max_customers)}


@router.get("/customers/{customer_id}")
def customer_network(customer_id: EntityId, _: Reader, session: SessionDep, settings: SettingsDep) -> dict[str, Any]:
    """Shared devices/IPs/payees, money in, money paths out, ring membership and a display subgraph."""
    view = get_graph_service(settings).customer_view(session, customer_id)
    if not view["found"]:
        raise NotFoundError("Customer", customer_id)
    return view


@router.get("/transactions/{transaction_id}")
def transaction_network(transaction_id: EntityId, _: Reader, session: SessionDep,
                        settings: SettingsDep) -> dict[str, Any]:
    """What the Knowledge Graph agent sees for this transaction."""
    result = get_graph_service(settings).related(session, transaction_id)
    if not result["entities"]:
        raise NotFoundError("Transaction", transaction_id)
    return result
