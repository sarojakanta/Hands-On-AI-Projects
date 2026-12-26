"""Product name, copyright and the dashboard's visual style (sidebar brand, cards, tables)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import streamlit as st

APP_TITLE = "SGen Financial Fraud Detection Platform"  # browser tab and sign-in page
SIDEBAR_NAME = "Financial Fraud Detection Platform"  # under the SGen logo
COPYRIGHT_OWNER = "Sarojakanta Pattanayak"
ASSETS = Path(__file__).resolve().parent / "assets"
LOGO = ASSETS / "logo.svg"
ICON = ASSETS / "icon.svg"


def copyright_text() -> str:
    return f"© {datetime.now(UTC).year} {COPYRIGHT_OWNER}. All rights reserved."


_CSS = """
<style>
/* Chrome: no deploy button or Streamlit footer; a quieter header. */
[data-testid="stAppDeployButton"], footer, #MainMenu { display: none !important; }
header[data-testid="stHeader"] { background: transparent; }
.block-container { padding-top: 2.2rem; padding-bottom: 3rem; max-width: 1500px; }

/* Typography */
h1 { font-size: 1.65rem !important; font-weight: 600 !important; letter-spacing: -0.01em; color: #10233F; }
h2 { font-size: 1.25rem !important; }
h3 { font-size: 1.08rem !important; }
[data-testid="stCaptionContainer"] { color: #5B6B82; }

/* Cards: metrics, bordered containers, forms, tables, expanders */
[data-testid="stMetric"] {
  background: #FFFFFF; border: 1px solid #E1E6EE; border-radius: 8px; padding: 14px 16px;
  box-shadow: 0 1px 2px rgba(16, 24, 40, 0.05);
}
[data-testid="stMetricLabel"] p { font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.04em;
  color: #5B6B82; font-weight: 600; }
[data-testid="stMetricValue"] { font-weight: 600; color: #10233F; }
[data-testid="stForm"], [data-testid="stExpander"] details {
  background: #FFFFFF; border: 1px solid #E1E6EE !important; border-radius: 8px;
  box-shadow: 0 1px 2px rgba(16, 24, 40, 0.04);
}
[data-testid="stDataFrame"] { border: 1px solid #E1E6EE; border-radius: 8px; overflow: hidden; background: #FFFFFF; }
.stTabs [data-baseweb="tab-list"] { gap: 4px; border-bottom: 1px solid #E1E6EE; }
.stTabs [data-baseweb="tab"] { padding: 8px 14px; font-weight: 500; }

/* Sidebar brand block and footer */
.sg-brand { padding: 2px 0 10px 0; border-bottom: 1px solid #3A5C88; margin-bottom: 8px; }
.sg-brand .sg-name { font-size: 0.98rem; font-weight: 700; color: #FFFFFF; line-height: 1.25; }
.sg-brand .sg-env { display: inline-block; margin-top: 6px; padding: 1px 8px; border-radius: 10px;
  font-size: 0.68rem; font-weight: 600; letter-spacing: 0.05em; text-transform: uppercase;
  background: #33598A; color: #D3E2F7; }
.sg-user { padding: 10px 12px; border: 1px solid #3A5C88; border-radius: 8px; background: #284A75; margin: 6px 0; }
.sg-user .sg-u { font-weight: 600; color: #FFFFFF; }
.sg-user .sg-r { font-size: 0.78rem; color: #B7C7DE; }
.sg-status { font-size: 0.78rem; color: #B7C7DE; margin: 4px 0 8px 2px; }
.sg-dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 6px;
  background: #2FB37A; vertical-align: middle; }
.sg-dot.down { background: #E5534B; }
.sg-copy-top { font-size: 0.72rem; color: #A9BBD4; margin-top: 3px; line-height: 1.35; }
.sg-section { font-size: 0.7rem; font-weight: 700; letter-spacing: 0.08em; text-transform: uppercase;
  color: #A9BBD4; margin: 12px 0 2px 4px; }
[data-testid="stSidebar"] [data-testid="stPageLink"] a { padding: 4px 8px; border-radius: 6px; }
[data-testid="stSidebar"] [data-testid="stPageLink"] a:hover { background: #284A75; }

/* Sign-in card */
.sg-login-head { text-align: center; margin: 3rem 0 1.2rem 0; }
.sg-login-head .sg-t { font-size: 1.45rem; font-weight: 700; color: #10233F; }
.sg-login-head .sg-s { color: #5B6B82; font-size: 0.92rem; margin-top: 4px; }
.sg-login-foot { text-align: center; color: #7F8BA0; font-size: 0.75rem; margin-top: 2rem; }
</style>
"""


def apply_theme() -> None:
    st.html(_CSS)
    st.logo(str(LOGO), size="large", icon_image=str(ICON))


def sidebar_brand(environment: str) -> None:
    """Top of the sidebar, under the SGen logo: product name, copyright, environment."""
    label = "Demo · synthetic data" if environment != "production" else "Production"
    st.sidebar.html(f'<div class="sg-brand"><div class="sg-name">{SIDEBAR_NAME}</div>'
                    f'<div class="sg-copy-top">{copyright_text()}</div>'
                    f'<span class="sg-env">{label}</span></div>')


def sidebar_status(ok: bool, version: str = "") -> None:
    text = f"Connected · API v{version}" if ok else "API unavailable"
    st.sidebar.html(f'<div class="sg-status"><span class="sg-dot{"" if ok else " down"}"></span>{text}</div>')


def sidebar_user(username: str, roles: list[str]) -> None:
    from html import escape

    pretty = ", ".join(r.replace("_", " ").title() for r in roles)
    st.sidebar.html(f'<div class="sg-user"><div class="sg-u">{escape(username)}</div>'
                    f'<div class="sg-r">{escape(pretty)}</div></div>')


def login_header() -> None:
    st.html(f'<div class="sg-login-head"><div class="sg-t">{APP_TITLE}</div>'
            '<div class="sg-s">Fraud monitoring, investigation and approvals</div></div>')


def login_footer() -> None:
    st.html(f'<div class="sg-login-foot">{copyright_text()}</div>')
