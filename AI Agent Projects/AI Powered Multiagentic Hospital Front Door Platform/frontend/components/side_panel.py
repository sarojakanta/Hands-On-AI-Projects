"""Right-hand "at a glance" panel shared by both portals.

``layout()`` splits the page into the main area and a narrower right panel, or gives the main area
the full width while the panel is hidden. The panel stays in view while the page scrolls and has
its own scrollbar when its cards are taller than the window (CSS in ``branding.py``).
``card()`` renders one group of label/count rows; a row's ``tone`` highlights values that need attention.
"""
import html
import json

import streamlit as st

TONES = {"alert", "warn", "good", "muted", ""}
STATE_KEY = "panel_open"


def is_open() -> bool:
    return st.session_state.get(STATE_KEY, True)


def restore_choice(cookie: str) -> None:
    """On a new session (e.g. a refresh), take the open/hidden choice from this browser's cookie.

    The cookie only holds "open" or "hidden" (a display preference, nothing sensitive).
    """
    if STATE_KEY in st.session_state:
        return
    try:
        value = st.context.cookies.get(cookie)
    except Exception:  # no browser context (e.g. AppTest)
        value = None
    st.session_state[STATE_KEY] = value != "hidden"


def remember_choice(cookie: str, path: str) -> None:
    """Write the current choice to the cookie (an invisible element; call once per run)."""
    value = "open" if is_open() else "hidden"
    text = json.dumps(f"{cookie}={value}; Max-Age=31536000; Path=/{path.strip('/')}; SameSite=Strict")
    st.html(f"<script>document.cookie = {text};</script>", unsafe_allow_javascript=True)


def layout(ratio: tuple[float, float] = (2.6, 1.0)):
    """Return (main area, right panel or ``None`` when hidden)."""

    def toggle() -> None:
        st.session_state[STATE_KEY] = not is_open()

    if not is_open():
        main = st.container()
        with main:
            st.button("At a glance", key="sg_panel_show", on_click=toggle, icon=":material/right_panel_open:",
                      help="Show the side panel")
        return main, None
    main, right = st.columns(ratio, gap="medium")
    panel = right.container(key="sg_right")
    with panel:
        st.button("Hide", key="sg_panel_hide", on_click=toggle, icon=":material/right_panel_close:",
                  help="Hide the side panel")
    return main, panel


def panel_title(text: str, subtitle: str = "") -> None:
    st.markdown(f'<div class="sg-ptitle">{html.escape(text)}</div>'
                + (f'<div class="sg-psub">{html.escape(subtitle)}</div>' if subtitle else ""), unsafe_allow_html=True)


def card(title: str, rows: list[tuple], icon: str = "", link=None, link_label: str = "Open") -> None:
    """``rows``: (label, value) or (label, value, tone). ``link``: an st.Page to open."""
    body = []
    for row in rows:
        label, value, tone = (row + ("",))[:3]
        tone = tone if tone in TONES else ""
        shown = "–" if value is None else (f"{value:,}" if isinstance(value, int) else str(value))
        body.append(f'<div class="sg-prow"><span>{html.escape(str(label))}</span>'
                    f'<b class="sg-v {tone}">{html.escape(shown)}</b></div>')
    st.markdown(f'<div class="sg-pcard"><div class="sg-pcard-h">{html.escape(icon + " " if icon else "")}'
                f'{html.escape(title)}</div>{"".join(body)}</div>', unsafe_allow_html=True)
    if link is not None:
        st.page_link(link, label=f"{link_label} →")


def note(text_html: str) -> None:
    st.markdown(f'<div class="sg-pcard sg-pnote">{text_html}</div>', unsafe_allow_html=True)


def alert_tone(n: int | None, level: str = "warn") -> str:
    return level if n else "muted"
