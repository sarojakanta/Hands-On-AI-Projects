"""Network analysis: suspected mule rings and the entity network around a customer or transaction."""

from __future__ import annotations

from typing import Any

import pandas as pd
import streamlit as st

from dashboards.api_client import ApiError, SessionExpired, UserApi
from dashboards.views import graph_widgets


def _call(fn):  # type: ignore[no-untyped-def]
    try:
        return fn()
    except SessionExpired:
        raise
    except ApiError as exc:
        st.error(str(exc))
        return None


def render(api: UserApi) -> None:
    st.title("Network Analysis")
    st.caption("Rule-based links between customers (shared devices, IP addresses and payees, money flows). "
               "A ring is a lead for investigation, not proof of fraud.")
    stats = _call(api.graph_stats)
    if stats:
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Nodes", f"{stats['nodes']:,}")
        m2.metric("Edges", f"{stats['edges']:,}")
        m3.metric("Suspected rings", stats["rings"])
        m4.metric("Build time", f"{stats['build_seconds'] or 0:.1f} s")
    rings_tab, customer_tab, txn_tab = st.tabs(["Suspected rings", "Customer network", "Transaction network"])
    with rings_tab:
        _rings(api)
    with customer_tab:
        customer_id = st.text_input("Customer ID", max_chars=36, placeholder="CUST-000001", key="net-customer")
        if customer_id.strip():
            view = _call(lambda: api.graph_customer(customer_id.strip()))
            if view:
                _customer(view)
    with txn_tab:
        txn_id = st.text_input("Transaction ID", max_chars=36, placeholder="TXN-00000001", key="net-txn")
        if txn_id.strip():
            rel = _call(lambda: api.graph_transaction(txn_id.strip()))
            if rel:
                network_findings(rel, key="net-txn-graph")


def _rings(api: UserApi) -> None:
    rings = _call(api.graph_rings) or []
    if not rings:
        st.info("No suspected rings in the current data.")
        return
    df = pd.DataFrame([{"ring": r["ring_id"], "score": r["score"], "members": r["size"], "rule": r["rule"],
                        "payers": len(r["payers"]), "collectors": ", ".join(r["collectors"]),
                        "inflow": r["inflow_total"], "pass_through": r["pass_through_ratio"]} for r in rings])
    st.dataframe(df, hide_index=True, width="stretch",
                 column_config={"score": st.column_config.ProgressColumn("Score", min_value=0, max_value=100),
                                "inflow": st.column_config.NumberColumn("Inflow", format="$%.2f"),
                                "pass_through": st.column_config.NumberColumn("Pass-through", format="%.2f")})
    ring_id = st.selectbox("Open ring", [r["ring_id"] for r in rings], index=None, placeholder="Choose a ring")
    if not ring_id:
        return
    ring = _call(lambda: api.graph_ring(ring_id))
    if not ring:
        return
    st.markdown("**Why it was flagged**")
    st.markdown("\n".join(f"- {r}" for r in ring["reasons"]))
    c1, c2 = st.columns(2)
    c1.markdown("**Members**  \n" + ", ".join(ring["members"]))
    c2.markdown("**Paid in by (possible victims)**  \n" + (", ".join(ring["payers"]) or "none"))
    st.caption(f"Shared devices: {', '.join(ring['shared_devices']) or '-'} · shared IPs: "
               f"{', '.join(ring['shared_ips']) or '-'} · collectors: {', '.join(ring['collectors']) or '-'}")
    graph_widgets.draw(ring.get("subgraph"), highlight={f"CUSTOMER:{m}" for m in ring["members"]}, key="ring-graph")


def _customer(view: dict[str, Any]) -> None:
    if view.get("ring"):
        st.warning(f"Member of suspected ring {view['ring']['ring_id']} (score {view['ring']['score']}).")
    shared = view.get("shared") or []
    if shared:
        st.markdown("**Shared with other customers**")
        st.dataframe(pd.DataFrame(shared), hide_index=True, width="stretch")
    else:
        st.caption("No device, IP address or payee shared with other customers.")
    inbound = [{"account": acc, **info, "payers": ", ".join(info["payers"])}
               for acc, info in (view.get("inbound") or {}).items() if info["count"]]
    if inbound:
        st.markdown("**Money received from other customers**")
        st.dataframe(pd.DataFrame(inbound), hide_index=True, width="stretch")
    _paths(view.get("money_paths") or [])
    graph_widgets.draw(view.get("subgraph"), highlight={f"CUSTOMER:{view['customer_id']}"}, key="cust-graph")


def _paths(paths: list[list[dict[str, Any]]]) -> None:
    if not paths:
        return
    st.markdown("**Money paths** (each hop within the flow window of the previous one)")
    rows = [{"path": " → ".join([p[0]["from"].split(":", 1)[1]] + [h["to"].split(":", 1)[1] for h in p]),
             "hops": len(p), "amount at last hop": p[-1].get("total_amount"), "last": p[-1].get("last")}
            for p in paths[:15]]
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")


def network_findings(rel: dict[str, Any], key: str) -> None:
    """Shared by this page and the investigation Evidence tab (GRAPH evidence has the same keys)."""
    for s in rel.get("suspicious") or []:
        st.warning(s["detail"])
    if not rel.get("suspicious"):
        st.caption("No suspicious shared links, money paths or rings.")
    _paths(rel.get("paths") or [])
    sources = rel.get("sources") or []
    if sources:
        st.markdown("**Money received shortly before**")
        st.dataframe(pd.DataFrame(sources), hide_index=True, width="stretch")
    highlight = {f"CUSTOMER:{e['id']}" for e in rel.get("entities", []) if e.get("type") == "CUSTOMER"}
    graph_widgets.draw(rel.get("subgraph"), highlight=highlight, key=key)
