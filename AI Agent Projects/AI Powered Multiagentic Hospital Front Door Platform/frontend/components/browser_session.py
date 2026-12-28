"""Keep a portal session across browser refreshes without giving the browser any API token.

A browser refresh starts a new Streamlit session, which loses ``st.session_state``. To survive it:

* The portal's state (API token, conversation id, ...) is kept in a server-side store held by the
  Streamlit process (``st.cache_resource``), under a random 256-bit id.
* The browser only gets that random id, in a cookie scoped to the portal path
  (``Path=/staff`` or ``Path=/enquiry``), ``SameSite=Strict``, ``Secure`` on https, expiring with
  the API token.
* On a new session the id is read from ``st.context.cookies`` and the state restored. The portal
  must still validate it against the API (an expired or revoked token is rejected there).
* Signing out deletes the server-side entry and the cookie.

The API token never reaches the browser, so it cannot leak through the URL, browser storage or
JavaScript. Restarting the Streamlit process empties the store, so users sign in again.
"""
import copy
import json
import re
import secrets
import threading
import time

import streamlit as st

_SID = re.compile(r"^[A-Za-z0-9_-]{32,64}$")
MAX_ENTRIES = 5000


@st.cache_resource(show_spinner=False)
def _store() -> dict:
    return {"lock": threading.Lock(), "entries": {}}


class BrowserSession:
    def __init__(self, cookie_name: str, path: str):
        self.cookie = cookie_name
        self.path = "/" + path.strip("/")
        self._sid_key = f"_bs_{cookie_name}_sid"
        self._tried_key = f"_bs_{cookie_name}_restored"
        self._delete_key = f"_bs_{cookie_name}_delete"

    # ---------------------------------------------------------------- store
    def _cookie_sid(self) -> str | None:
        try:
            value = st.context.cookies.get(self.cookie)
        except Exception:  # no browser context (e.g. AppTest)
            return None
        return value if isinstance(value, str) and _SID.match(value) else None

    @staticmethod
    def _purge(entries: dict, now: float) -> None:
        for sid in [s for s, (exp, _) in entries.items() if exp <= now]:
            del entries[sid]
        while len(entries) > MAX_ENTRIES:  # oldest-expiring first
            del entries[min(entries, key=lambda s: entries[s][0])]

    def restore(self) -> dict | None:
        """State saved by an earlier session of this browser, once per new Streamlit session."""
        if st.session_state.get(self._tried_key):
            return None
        st.session_state[self._tried_key] = True
        sid = self._cookie_sid()
        if not sid:
            return None
        store = _store()
        with store["lock"]:
            self._purge(store["entries"], time.time())
            entry = store["entries"].get(sid)
        if entry is None:
            st.session_state[self._delete_key] = True  # stale cookie: remove it
            return None
        st.session_state[self._sid_key] = sid
        return copy.deepcopy(entry[1])

    def save(self, data: dict, ttl_seconds: float) -> None:
        """Create or update this browser's entry. Keeps the expiry of an existing entry unless ``ttl`` is given anew."""
        sid = st.session_state.get(self._sid_key) or secrets.token_urlsafe(32)
        store = _store()
        with store["lock"]:
            self._purge(store["entries"], time.time())
            store["entries"][sid] = (time.time() + max(1.0, ttl_seconds), copy.deepcopy(data))
        st.session_state[self._sid_key] = sid
        st.session_state[self._delete_key] = False

    def update(self, data: dict) -> None:
        """Replace the saved data, keeping the current expiry."""
        sid = st.session_state.get(self._sid_key)
        if not sid:
            return
        store = _store()
        with store["lock"]:
            entry = store["entries"].get(sid)
            if entry is not None:
                store["entries"][sid] = (entry[0], copy.deepcopy(data))

    def clear(self) -> None:
        """Sign-out: forget the entry and delete the cookie on the next render."""
        sid = st.session_state.get(self._sid_key) or self._cookie_sid()
        if sid:
            store = _store()
            with store["lock"]:
                store["entries"].pop(sid, None)
        st.session_state[self._sid_key] = None
        st.session_state[self._delete_key] = True

    def remaining_seconds(self) -> int:
        sid = st.session_state.get(self._sid_key)
        entry = _store()["entries"].get(sid) if sid else None
        return max(0, int(entry[0] - time.time())) if entry else 0

    # --------------------------------------------------------------- cookie
    def render_cookie(self) -> None:
        """Write or delete the cookie in the browser. Call once per script run (renders an invisible element)."""
        sid = st.session_state.get(self._sid_key)
        if sid:
            value, max_age = sid, self.remaining_seconds()
            if max_age <= 0:
                value, max_age = "", 0
        elif st.session_state.get(self._delete_key) or self._cookie_sid():
            value, max_age = "", 0
        else:
            return
        cookie = json.dumps(f"{self.cookie}={value}; Max-Age={max_age}; Path={self.path}; SameSite=Strict")
        st.html(f"<script>document.cookie = {cookie} + (location.protocol === 'https:' ? '; Secure' : '');</script>",
                unsafe_allow_javascript=True)
