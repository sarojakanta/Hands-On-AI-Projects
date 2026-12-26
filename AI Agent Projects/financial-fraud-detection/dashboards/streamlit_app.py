"""Streamlit entry point: ``streamlit run dashboards/streamlit_app.py``.

Login is required. Navigation shows only the pages the user's permissions allow; the
backend still enforces every permission independently.

This file must not be named ``app.py``: Streamlit puts this folder on sys.path,
and that name would shadow the project's ``app`` package.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parent.parent)
# Project root must come first so top-level packages (app, database, ...) resolve correctly.
if ROOT in sys.path:
    sys.path.remove(ROOT)
sys.path.insert(0, ROOT)

import streamlit as st  # noqa: E402

from app.config import get_settings  # noqa: E402
from dashboards.api_client import ApiClient, ApiError, AuthSession, SessionExpired, UserApi  # noqa: E402
from dashboards import branding  # noqa: E402
from dashboards.navigation import grouped, visible_pages  # noqa: E402
from dashboards.views import (  # noqa: E402
    account,
    alerts,
    approvals,
    audit_log,
    confirmations,
    investigations,
    knowledge,
    llm_settings,
    network,
    overview,
    risk_settings,
    transactions,
    users,
)

st.set_page_config(page_title=branding.APP_TITLE, page_icon=":material/verified_user:", layout="wide",
                   initial_sidebar_state="expanded")
branding.apply_theme()

AUTH_KEY = "auth_session"


@st.cache_resource
def get_client() -> ApiClient:
    return ApiClient(get_settings().api_base_url)


def api_status(client: ApiClient) -> bool:
    try:
        st.session_state["api_version"] = str(client.health().get("version", ""))
        return True
    except ApiError as exc:
        branding.sidebar_status(False)
        st.sidebar.caption(str(exc))
        st.sidebar.caption("Start the app with restart_app.bat.")
        return False


def api_version(client: ApiClient) -> str:
    return st.session_state.get("api_version", "")


def login_page(client: ApiClient) -> None:
    branding.login_header()
    _, middle, _ = st.columns([1, 1.1, 1])
    with middle:
        st.title("Sign in")
        with st.form("login", clear_on_submit=False):
            username = st.text_input("Username", max_chars=64)
            password = st.text_input("Password", type="password", max_chars=128)
            submitted = st.form_submit_button("Sign in", type="primary", width="stretch")
        st.caption("Accounts are created by an administrator.")
        if submitted:
            if not username or not password:
                st.error("Enter username and password.")
                return
            try:
                st.session_state[AUTH_KEY] = client.login(username, password)
            except ApiError as exc:
                st.error(str(exc))
                return
            st.rerun()
    branding.login_footer()


def logout(client: ApiClient, auth: AuthSession) -> None:
    client.logout(auth)
    st.session_state.pop(AUTH_KEY, None)


def main() -> None:
    client = get_client()
    branding.sidebar_brand(get_settings().environment.value)  # name + copyright, at the top
    if not api_status(client):
        st.warning("The backend API is unavailable, so no data can be shown.")
        return

    auth: AuthSession | None = st.session_state.get(AUTH_KEY)
    if auth is None:
        branding.sidebar_status(True, api_version(client))
        login_page(client)
        return

    api = UserApi(client, auth)
    renderers = {"overview": overview.render, "transactions": transactions.render, "alerts": alerts.render,
                 "investigations": investigations.render, "network": network.render, "approvals": approvals.render,
                 "confirmations": confirmations.render,
                 "knowledge": knowledge.render, "risk_settings": risk_settings.render, "users": users.render,
                 "llm": llm_settings.render, "audit": audit_log.render, "account": account.render}
    specs = visible_pages(auth.permissions)
    first = specs[0].key
    pages = {
        section: [st.Page(lambda render=renderers[spec.key]: render(api), title=spec.title, icon=spec.icon,
                          url_path=spec.key, default=(spec.key == first)) for spec in group]
        for section, group in grouped(specs).items()
    }
    # Streamlit's own menu would sit above everything else in the sidebar; draw it ourselves so the
    # product name and copyright stay on top.
    nav = st.navigation(pages, position="hidden")
    for section, section_pages in pages.items():
        st.sidebar.html(f'<div class="sg-section">{section}</div>')
        for page in section_pages:
            st.sidebar.page_link(page)

    branding.sidebar_user(auth.username, list(auth.roles))
    branding.sidebar_status(True, api_version(client))
    if st.sidebar.button("Sign out", icon=":material/logout:", width="stretch"):
        logout(client, auth)
        st.rerun()
    try:
        nav.run()
    except SessionExpired:
        st.session_state.pop(AUTH_KEY, None)
        st.warning("Your session has expired. Please sign in again.")
        st.rerun()


main()
