"""Render a knowledge-graph subgraph with ``st.graphviz_chart`` (DOT, drawn in the browser; no
Graphviz install needed). Node ids come from data, so every label is quoted and escaped."""

from __future__ import annotations

from typing import Any

import streamlit as st

STYLE = {"CUSTOMER": ("ellipse", "#cfe2ff"), "ACCOUNT": ("box", "#e2e3e5"), "CARD": ("box", "#f8f9fa"),
         "DEVICE": ("diamond", "#ffe5d0"), "IP": ("diamond", "#fff3cd"), "PAYEE": ("box", "#f8d7da")}
EDGE_STYLE = {"PAYS": "color=\"#b02a37\" penwidth=2", "USES_DEVICE": "style=dashed", "USES_IP": "style=dotted",
              "SAVED_PAYEE": "color=\"#6c757d\"", "OWNS": "color=\"#adb5bd\"", "HAS_CARD": "color=\"#dee2e6\""}


def _q(text: str) -> str:
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")[:80] + '"'


def to_dot(subgraph: dict[str, Any], highlight: set[str] | frozenset[str] = frozenset(),
           show_cards: bool = False) -> str:
    nodes = [n for n in subgraph.get("nodes", []) if show_cards or n["type"] != "CARD"]
    ids = {n["id"] for n in nodes}
    lines = ["digraph G {", "rankdir=LR; bgcolor=transparent; node [fontsize=10 style=filled]; edge [fontsize=8];"]
    for n in nodes:
        shape, fill = STYLE.get(n["type"], ("ellipse", "#ffffff"))
        border = ' color="#dc3545" penwidth=3' if n["id"] in highlight else ""
        lines.append(f"{_q(n['id'])} [label={_q(n['type'] + chr(10) + n['label'])} shape={shape} "
                     f"fillcolor=\"{fill}\"{border}];")
    for e in subgraph.get("edges", []):
        if e["source"] not in ids or e["target"] not in ids:
            continue
        label = e["kind"] if e["kind"] != "PAYS" else f"PAYS {e.get('count', 0)}x {e.get('total_amount', 0):,.0f}"
        lines.append(f"{_q(e['source'])} -> {_q(e['target'])} [label={_q(label)} "
                     f"{EDGE_STYLE.get(e['kind'], '')}];")
    lines.append("}")
    return "\n".join(lines)


def draw(subgraph: dict[str, Any] | None, highlight: set[str] | frozenset[str] = frozenset(),
         key: str = "graph") -> None:
    if not subgraph or not subgraph.get("nodes"):
        st.caption("No network to show.")
        return
    show_cards = st.checkbox("Show cards", value=False, key=f"{key}-cards")
    st.graphviz_chart(to_dot(subgraph, highlight, show_cards), width="stretch")
    st.caption(f"{len(subgraph['nodes'])} nodes, {len(subgraph['edges'])} edges"
               + (" (truncated)" if subgraph.get("truncated") else "")
               + ". Red arrows are payments; dashed = device, dotted = IP; red border = focus.")
