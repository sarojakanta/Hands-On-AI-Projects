"""LLM providers, per-agent models, status, playground and usage (ADMIN, llm:configure).

Changes apply on the next LLM call. API keys are never entered here: set them in the API
server's environment or .env, and this page shows whether each one is configured.
"""

from __future__ import annotations

import pandas as pd
import streamlit as st

from dashboards.api_client import ApiError, SessionExpired, UserApi

KINDS = ["openai_compatible", "openai", "anthropic", "ollama", "mock"]
MODES = ["json_object", "json_schema", "prompt"]


def _call(fn, success: str | None = None):  # type: ignore[no-untyped-def]
    try:
        result = fn()
    except SessionExpired:
        raise
    except ApiError as exc:
        st.error(str(exc))
        return None
    if success:
        st.success(success)
    return result if result is not None else True


def _providers_tab(api: UserApi, providers: list[dict]) -> None:  # type: ignore[type-arg]
    df = pd.DataFrame(providers)
    st.dataframe(df[["name", "kind", "enabled", "credential_status", "is_local", "mask_pii", "default_model",
                     "base_url", "timeout_seconds", "max_retries", "structured_output"]],
                 hide_index=True, width="stretch")
    st.caption("credential_status shows whether the API key environment variable is set on the API server. "
               "Keys are never stored in the database or shown here.")

    names = [p["name"] for p in providers]
    selected = st.selectbox("Provider", names, key="prov_sel")
    p = next(x for x in providers if x["name"] == selected)
    c1, c2, c3 = st.columns(3)
    if c1.button("Test connection", key="prov_test"):
        with st.spinner("Calling provider (a local model may need ~30 s to load)..."):
            r = _call(lambda: api.client.request(api.auth, "POST", f"/api/v1/llm/providers/{selected}/test", json={}))
        if isinstance(r, dict):
            (st.success if r["ok"] else st.error)(
                f"{r['message']} · model {r['model']} · {r.get('latency_ms') or '-'} ms · {r.get('sample', '')}")
    if c2.button("List models", key="prov_models"):
        models = _call(lambda: api.client.request(api.auth, "GET", f"/api/v1/llm/providers/{selected}/models"))
        if isinstance(models, list):
            st.session_state[f"models_{selected}"] = models
    if f"models_{selected}" in st.session_state:
        c3.write(st.session_state[f"models_{selected}"])

    with st.form("edit_provider"):
        st.markdown(f"**Edit `{selected}`** ({p['kind']})")
        a, b = st.columns(2)
        enabled = a.checkbox("Enabled", value=p["enabled"])
        is_local = b.checkbox("Local (on this machine/network)", value=p["is_local"])
        base_url = st.text_input("Base URL", value=p["base_url"], disabled=p["kind"] == "mock")
        api_key_env = st.text_input("API key environment variable (name only, e.g. GROQ_API_KEY)",
                                    value=p["api_key_env"] or "")
        default_model = st.text_input("Default model", value=p["default_model"])
        d, e, f = st.columns(3)
        timeout = d.number_input("Timeout (s)", 1, 900, int(p["timeout_seconds"]))
        retries = e.number_input("Max retries", 0, 5, int(p["max_retries"]))
        mode = f.selectbox("Structured output", MODES, index=MODES.index(p["structured_output"]))
        mask = st.checkbox("Mask PII before sending", value=p["mask_pii"],
                           help="Required for non-local providers")
        window = st.number_input("Context window (tokens; 0 = not set)", 0, 2_000_000,
                                 int(p.get("context_window") or 0), step=1024,
                                 help="Prompts that would not fit are refused instead of being silently truncated. "
                                      "Ollama's default is 4096.")
        if st.form_submit_button("Save provider", type="primary"):
            body = {"enabled": enabled, "is_local": is_local, "base_url": base_url, "api_key_env": api_key_env or None,
                    "default_model": default_model, "timeout_seconds": int(timeout), "max_retries": int(retries),
                    "structured_output": mode, "mask_pii": mask, "context_window": int(window) or None}
            if _call(lambda: api.client.request(api.auth, "PATCH", f"/api/v1/llm/providers/{selected}", json=body),
                     "Saved. Applies to the next LLM call."):
                st.rerun()

    with st.expander("Add a provider (any OpenAI-compatible API, e.g. Together, Mistral, DeepSeek, vLLM)"):
        with st.form("new_provider", clear_on_submit=True):
            a, b = st.columns(2)
            name = a.text_input("Name (lowercase)", max_chars=32)
            kind = b.selectbox("Kind", KINDS)
            base_url = st.text_input("Base URL", placeholder="https://api.together.xyz/v1")
            api_key_env = st.text_input("API key env var", placeholder="TOGETHER_API_KEY")
            default_model = st.text_input("Default model")
            is_local = st.checkbox("Local")
            enabled = st.checkbox("Enabled", value=True)
            if st.form_submit_button("Create provider"):
                body = {"name": name, "kind": kind, "base_url": base_url, "api_key_env": api_key_env or None,
                        "default_model": default_model, "is_local": is_local, "mask_pii": not is_local,
                        "enabled": enabled}
                if _call(lambda: api.client.request(api.auth, "POST", "/api/v1/llm/providers", json=body),
                         f"Created {name}"):
                    st.rerun()


def _scopes_tab(api: UserApi, providers: list[dict]) -> None:  # type: ignore[type-arg]
    scopes = _call(lambda: api.client.request(api.auth, "GET", "/api/v1/llm/scopes")) or []
    available = _call(lambda: api.client.request(api.auth, "GET", "/api/v1/llm/scopes/available")) or []
    if scopes:
        df = pd.DataFrame(scopes)
        df["fallbacks"] = df["fallbacks"].apply(lambda fs: " → ".join(f"{f['provider']}:{f['model']}" for f in fs))
        st.dataframe(df[["scope", "provider", "model", "fallbacks", "temperature", "max_tokens", "timeout_seconds",
                         "max_retries", "is_enabled"]], hide_index=True, width="stretch")
    st.caption("Agents without their own row use 'default'. Fallbacks are tried in order when a provider fails.")
    by_scope = {s["scope"]: s for s in scopes}
    scope = st.selectbox("Scope", available, key="scope_sel")
    current = by_scope.get(scope) or by_scope.get("default") or {}
    names = [p["name"] for p in providers]
    with st.form("edit_scope"):
        a, b = st.columns(2)
        provider = a.selectbox("Provider", names, index=names.index(current["provider"])
                               if current.get("provider") in names else 0)
        model = b.text_input("Model", value=current.get("model", ""))
        fallbacks = st.text_input("Fallbacks (provider:model, comma separated, in order)",
                                  value=", ".join(f"{f['provider']}:{f['model']}"
                                                  for f in current.get("fallbacks", [])))
        c, d, e, f = st.columns(4)
        temperature = c.number_input("Temperature", 0.0, 2.0, float(current.get("temperature", 0.0)), 0.1)
        max_tokens = d.number_input("Max output tokens", 16, 32000, int(current.get("max_tokens", 1024)))
        timeout = e.number_input("Deadline (s)", 5, 1800, int(current.get("timeout_seconds", 300)))
        retries = f.number_input("Max retries", 0, 5, int(current.get("max_retries", 2)))
        if st.form_submit_button("Save scope", type="primary"):
            chain = []
            for item in [x.strip() for x in fallbacks.split(",") if x.strip()]:
                if ":" not in item:
                    st.error(f"Fallback '{item}' must be provider:model")
                    return
                prov, mdl = item.split(":", 1)
                chain.append({"provider": prov.strip(), "model": mdl.strip()})
            body = {"provider": provider, "model": model, "fallbacks": chain, "temperature": temperature,
                    "max_tokens": int(max_tokens), "timeout_seconds": int(timeout), "max_retries": int(retries)}
            if _call(lambda: api.client.request(api.auth, "PUT", f"/api/v1/llm/scopes/{scope}", json=body),
                     f"Saved '{scope}'. Applies to the next LLM call."):
                st.rerun()
    if scope != "default" and scope in by_scope and st.button(f"Remove '{scope}' override (use default)") and _call(
            lambda: api.client.request(api.auth, "DELETE", f"/api/v1/llm/scopes/{scope}"), "Removed"):
        st.rerun()


def render(api: UserApi) -> None:
    st.title("LLM Settings")
    st.caption("LLM output is advisory: it never changes a fraud score or performs an action.")
    providers = _call(lambda: api.client.request(api.auth, "GET", "/api/v1/llm/providers"))
    if not isinstance(providers, list):
        return
    tabs = st.tabs(["Providers", "Models per agent", "Status", "Playground", "Usage"])
    with tabs[0]:
        _providers_tab(api, providers)
    with tabs[1]:
        _scopes_tab(api, providers)
    with tabs[2]:
        status = _call(lambda: api.client.request(api.auth, "GET", "/api/v1/llm/status")) or []
        rows = [{"scope": s["scope"] + (" (default)" if s.get("inherits_default") else ""),
                 "chain": " → ".join(f"{c['provider']}:{c['model']} [{c['status']}]" for c in s["chain"])}
                for s in status]
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    with tabs[3]:
        with st.form("playground"):
            scope = st.selectbox("Scope", ["default", "supervisor", "transaction_analysis", "customer_behaviour",
                                           "fraud_risk", "investigation", "compliance", "reporting",
                                           "knowledge_graph"])
            prompt = st.text_area("Prompt", max_chars=4000)
            submitted = st.form_submit_button("Send")
        if submitted and prompt:
            with st.spinner("Waiting for the model..."):
                r = _call(lambda: api.client.request(api.auth, "POST", "/api/v1/llm/playground",
                                                     json={"prompt": prompt, "scope": scope}))
            if isinstance(r, dict):
                (st.warning if r["is_mock"] else st.info)(
                    f"{r['provider']} · {r['model']} · tokens {r['input_tokens']}/{r['output_tokens']} · "
                    f"fallback used: {r['used_fallback']} · PII masked: {r['pii_masked']}"
                    + (f" · injection flags: {r['injection_flags']}" if r["injection_flags"] else ""))
                st.write(r["text"])
                st.dataframe(pd.DataFrame(r["attempts"]), hide_index=True, width="stretch")
    with tabs[4]:
        usage = _call(lambda: api.client.request(api.auth, "GET", "/api/v1/llm/usage"))
        if isinstance(usage, dict):
            st.markdown(f"**Last {usage['hours']} h**")
            st.dataframe(pd.DataFrame(usage["summary"]), hide_index=True, width="stretch")
            st.markdown("**Recent attempts** (metadata only; prompts are never stored)")
            st.dataframe(pd.DataFrame(usage["recent"]), hide_index=True, width="stretch")
