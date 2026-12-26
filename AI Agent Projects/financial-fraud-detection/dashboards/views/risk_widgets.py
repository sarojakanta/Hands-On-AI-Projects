"""Shared widgets for showing why a transaction scored what it did."""

from __future__ import annotations

from typing import Any

import pandas as pd
import plotly.express as px
import streamlit as st

CATEGORY_COLOURS = {"LOW": "#6c9a6c", "MEDIUM": "#e0b040", "HIGH": "#e07030", "CRITICAL": "#c03030"}
SOURCE_NAMES = {"rule": "Rule", "ml": "ML model", "anomaly": "Anomaly"}


def score_header(score: float, category: str, rule_score: float | None, ml_score: float | None,
                 anomaly_score: float | None) -> None:
    c = st.columns(4)
    c[0].metric("Risk score", f"{score:.0f} / 100")
    c[1].markdown(f"**Category**  \n<span style='color:{CATEGORY_COLOURS.get(category, '#888')};"
                  f"font-size:1.6em;font-weight:600'>{category}</span>", unsafe_allow_html=True)
    c[2].metric("Rule score", "-" if rule_score is None else f"{rule_score:.0f}")
    c[3].metric("ML probability", "-" if ml_score is None else f"{ml_score:.1%}",
                help=None if anomaly_score is None else f"Anomaly score {anomaly_score:.2f}")


def factors(factors: list[dict[str, Any]]) -> None:
    if not factors:
        st.info("No risk factors: nothing in this transaction stands out.")
        return
    df = pd.DataFrame(factors)
    df["source"] = df["source"].map(lambda s: SOURCE_NAMES.get(s, s))
    fig = px.bar(df.sort_values("points"), x="points", y="label", color="source", orientation="h",
                 hover_data={"detail": True, "points": ":.1f"})
    fig.update_layout(height=max(220, 38 * len(df)), margin={"l": 10, "r": 10, "t": 10, "b": 10},
                      yaxis_title=None, xaxis_title="Points contributed to the score")
    st.plotly_chart(fig, width="stretch")
    st.dataframe(df[["source", "label", "points", "detail"]], hide_index=True, width="stretch",
                 column_config={"points": st.column_config.NumberColumn("Points", format="%.1f")})
    st.caption("Points add up to the score. Rule points come from deterministic rules; ML points are the model's "
               "probability split by TreeSHAP contributions. No LLM is involved in scoring.")
