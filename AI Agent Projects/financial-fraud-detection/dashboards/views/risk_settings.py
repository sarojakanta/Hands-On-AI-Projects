"""Risk engine settings (``rules:manage``): thresholds, blend weights, rules on/off and points.

Every save creates a new configuration version (the API validates it). Existing scores keep their
old version until transactions are re-scored.
"""

from __future__ import annotations

from typing import Any

import pandas as pd
import streamlit as st

from dashboards.api_client import ApiError, SessionExpired, UserApi


def _call(fn):  # type: ignore[no-untyped-def]
    try:
        return fn()
    except SessionExpired:
        raise
    except ApiError as exc:
        st.error(str(exc))
        return None


def build_config(current: dict[str, Any], thresholds: dict[str, float], alert_threshold: float,
                 weights: dict[str, float], rules_floor: bool, rules: pd.DataFrame) -> dict[str, Any]:
    """Config payload: rule overrides only where they differ from the default; params overrides kept."""
    overrides: dict[str, Any] = {}
    existing = current.get("rules") or {}
    for row in rules.to_dict("records"):
        params = (existing.get(row["code"]) or {}).get("params") or {}
        changed = (not row["enabled"]) or float(row["points"]) != float(row["default_points"]) or params
        if changed:
            overrides[row["code"]] = {"enabled": bool(row["enabled"]), "points": float(row["points"]),
                                      "params": params}
    return {"thresholds": thresholds, "alert_threshold": alert_threshold, "weights": weights,
            "rules_floor": rules_floor, "rules": overrides}


def render(api: UserApi) -> None:
    st.title("Risk Settings")
    st.caption("Deterministic scoring configuration. Each save is a new version; re-score to apply it to "
               "existing transactions.")
    current = _call(api.risk_config)
    rules = _call(api.risk_rules)
    if current is None or rules is None:
        return
    cfg = current["config"]
    st.caption(f"Active version {current['version']}" + (f" · {current['comment']}" if current.get("comment") else ""))
    with st.form("risk-settings"):
        st.markdown("**Category thresholds** (score from which a category starts)")
        t1, t2, t3, t4 = st.columns(4)
        medium = t1.number_input("MEDIUM from", 1.0, 99.0, float(cfg["thresholds"]["medium"]), 1.0)
        high = t2.number_input("HIGH from", 1.0, 99.0, float(cfg["thresholds"]["high"]), 1.0)
        critical = t3.number_input("CRITICAL from", 1.0, 100.0, float(cfg["thresholds"]["critical"]), 1.0)
        alert = t4.number_input("Alert from", 1.0, 100.0, float(cfg["alert_threshold"]), 1.0)
        st.markdown("**Blend weights** (must add up to 1)")
        w1, w2, w3, w4 = st.columns(4)
        w_rules = w1.number_input("Rules", 0.01, 1.0, float(cfg["weights"]["rules"]), 0.05)
        w_ml = w2.number_input("ML model", 0.0, 1.0, float(cfg["weights"]["ml"]), 0.05)
        w_anom = w3.number_input("Anomaly", 0.0, 1.0, float(cfg["weights"]["anomaly"]), 0.05)
        floor = w4.checkbox("Rules floor", value=bool(cfg.get("rules_floor", True)),
                            help="The final score is never below the rule score")
        st.markdown("**Rules**")
        df = pd.DataFrame(rules)[["code", "label", "enabled", "points", "default_points"]]
        edited = st.data_editor(df, hide_index=True, width="stretch", disabled=["code", "label", "default_points"],
                                column_config={"points": st.column_config.NumberColumn("Points", min_value=0,
                                                                                       max_value=100, step=1)})
        comment = st.text_input("Change comment (required)", max_chars=500)
        submitted = st.form_submit_button("Save new version", type="primary")
    if submitted:
        if len(comment.strip()) < 3:
            st.error("Add a comment of at least 3 characters.")
        else:
            payload = build_config(cfg, {"medium": medium, "high": high, "critical": critical}, alert,
                                   {"rules": w_rules, "ml": w_ml, "anomaly": w_anom}, floor, edited)
            saved = _call(lambda: api.update_risk_config(payload, comment.strip()))
            if saved:
                st.success(f"Saved version {saved['version']}. Re-score to apply it to existing transactions.")

    if api.auth.can("ml:manage") and st.button("Re-score all transactions now"):
        with st.spinner("Re-scoring (about a minute for 25k transactions)..."):
            summary = _call(api.rescore)
        if summary:
            st.success(f"Re-scored {summary.get('scored', 0):,} transactions with config v{summary.get('config_version')}")

    history = _call(api.risk_config_history) or []
    if history:
        with st.expander(f"Version history ({len(history)})"):
            st.dataframe(pd.DataFrame([{"version": h["version"], "created_at": h["created_at"],
                                        "comment": h["comment"], "alert_from": h["config"]["alert_threshold"],
                                        "critical_from": h["config"]["thresholds"]["critical"]} for h in history]),
                         hide_index=True, width="stretch")
