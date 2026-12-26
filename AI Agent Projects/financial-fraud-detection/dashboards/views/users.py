"""User and role administration (ADMIN). Every action is authorised and audited by the API."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from dashboards.api_client import ApiError, SessionExpired, UserApi

ROLES = ["ADMIN", "FRAUD_ANALYST", "INVESTIGATOR", "READ_ONLY"]


def _run(action, success: str) -> bool:  # type: ignore[no-untyped-def]
    try:
        action()
    except SessionExpired:
        raise
    except ApiError as exc:
        st.error(str(exc))
        return False
    st.success(success)
    return True


def render(api: UserApi) -> None:
    st.title("Users & Roles")
    try:
        page = api.users()
    except SessionExpired:
        raise
    except ApiError as exc:
        st.error(str(exc))
        return

    users = page["items"]
    df = pd.DataFrame(users)
    if not df.empty:
        df["roles"] = df["roles"].apply(", ".join)
        st.dataframe(
            df[["username", "full_name", "email", "roles", "is_active", "failed_login_attempts", "locked_until",
                "last_login_at"]],
            hide_index=True, width="stretch",
        )

    create_tab, edit_tab, roles_tab = st.tabs(["Create user", "Manage user", "Roles"])

    with create_tab, st.form("create_user", clear_on_submit=True):
        c1, c2 = st.columns(2)
        username = c1.text_input("Username (lowercase)", max_chars=64)
        email = c2.text_input("Email", max_chars=255)
        full_name = c1.text_input("Full name", max_chars=128)
        roles = c2.multiselect("Roles", ROLES, default=["READ_ONLY"])
        password = st.text_input("Initial password", type="password", max_chars=128)
        if st.form_submit_button("Create user", type="primary"):
            payload = {"username": username, "email": email, "full_name": full_name, "password": password,
                       "roles": roles}
            if _run(lambda: api.create_user(payload), f"Created {username}"):
                st.rerun()

    with edit_tab:
        if not users:
            st.info("No users yet.")
        else:
            by_name = {u["username"]: u for u in users}
            selected = by_name[st.selectbox("User", sorted(by_name))]
            with st.form("edit_user"):
                active = st.checkbox("Active", value=selected["is_active"])
                new_roles = st.multiselect("Roles", ROLES, default=selected["roles"])
                full = st.text_input("Full name", value=selected["full_name"], max_chars=128)
                if st.form_submit_button("Save changes"):
                    payload = {"is_active": active, "roles": new_roles, "full_name": full}
                    if _run(lambda: api.update_user(selected["id"], payload), "Saved. The user's sessions were ended "
                            "if roles or status changed."):
                        st.rerun()
            c1, c2 = st.columns(2)
            if c1.button("Unlock account", disabled=not selected["locked_until"]) and _run(
                lambda: api.unlock_user(selected["id"]), "Unlocked"
            ):
                st.rerun()
            if c2.button("Sign out everywhere"):
                _run(lambda: api.revoke_sessions(selected["id"]), "All sessions revoked")
            with st.form("reset_password", clear_on_submit=True):
                new_password = st.text_input("New password", type="password", max_chars=128)
                if st.form_submit_button("Reset password"):
                    _run(lambda: api.reset_password(selected["id"], new_password),
                         "Password reset; the user's sessions were ended")

    with roles_tab:
        try:
            for role in api.roles():
                with st.expander(f"{role['name']}: {role['description']}"):
                    st.write(role["permissions"])
        except SessionExpired:
            raise
        except ApiError as exc:
            st.error(str(exc))
