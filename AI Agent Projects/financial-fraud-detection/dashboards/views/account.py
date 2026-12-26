from __future__ import annotations

import streamlit as st

from dashboards.api_client import ApiError, SessionExpired, UserApi


def render(api: UserApi) -> None:
    st.title("My Account")
    st.write(f"Signed in as **{api.auth.username}**")
    st.write("Roles: " + ", ".join(api.auth.roles))
    with st.expander("Permissions"):
        st.write(sorted(api.auth.permissions))

    st.subheader("Change password")
    st.caption("At least 12 characters with three of: lowercase, uppercase, digit, symbol. "
               "All your sessions end after a change.")
    with st.form("change_password", clear_on_submit=True):
        current = st.text_input("Current password", type="password", max_chars=128)
        new = st.text_input("New password", type="password", max_chars=128)
        repeat = st.text_input("Repeat new password", type="password", max_chars=128)
        submitted = st.form_submit_button("Change password")
    if submitted:
        if new != repeat:
            st.error("New passwords do not match.")
            return
        try:
            api.change_password(current, new)
        except SessionExpired:
            raise
        except ApiError as exc:
            st.error(str(exc))
            return
        st.success("Password changed. Please sign in again.")
        raise SessionExpired("Password changed", 401)
