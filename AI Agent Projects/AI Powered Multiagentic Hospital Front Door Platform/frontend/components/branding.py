"""Branding and production styling shared by the patient enquiry portal and the staff portal.

Two logos are used everywhere: the SGen platform logo and the hospital's own logo
(``frontend/assets``). The patient portal uses the teal theme; the staff portal uses an indigo
theme with a dark sidebar so staff can tell at a glance which portal they are in.
"""
import base64
import functools
import html
from datetime import date
from pathlib import Path

import streamlit as st

PLATFORM = "SGen Multiagentic Hospital Front Door Platform"
HOSPITAL = "Greenfield City Hospital"
COPYRIGHT = f"© {date.today().year} Sarojakanta Pattanayak"
ASSETS = Path(__file__).resolve().parents[1] / "assets"
APP_LOGO = ASSETS / "sgen_logo.svg"
HOSPITAL_LOGO = ASSETS / "hospital_logo.svg"


@functools.cache
def logo_uri(path: Path) -> str:
    """Inline data URI, so the logos render without a static file server."""
    return "data:image/svg+xml;base64," + base64.b64encode(path.read_bytes()).decode("ascii")

_CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');
html, body, .stApp { font-family: 'Inter', 'Segoe UI', system-ui, sans-serif; }

/* No dimming/blur of the page while a request is running */
[data-stale="true"], .stale-element { opacity: 1 !important; filter: none !important; transition: none !important; }

/* Hide developer chrome */
/* The toolbar must stay: it holds the button that re-opens a collapsed sidebar. Only developer items are hidden. */
#MainMenu, footer, [data-testid="stDecoration"], [data-testid="stMainMenu"], [data-testid="stAppDeployButton"],
[data-testid="stToolbarActions"] { display: none !important; }
[data-testid="stExpandSidebarButton"] { visibility: visible !important; }
header[data-testid="stHeader"] { background: transparent; }
.block-container { padding-top: 1.1rem; padding-bottom: 3rem; max-width: 1720px; padding-left: 2.2rem;
  padding-right: 2.2rem; }

/* Wider left sidebar (only while expanded, so collapsing still works) */
section[data-testid="stSidebar"][aria-expanded="true"] { width: 340px !important; min-width: 340px !important; }
section[data-testid="stSidebar"] [data-testid="stSidebarNav"] a span { font-size: 1rem; }
[data-testid="stNavSectionHeader"] { font-size: .8rem; font-weight: 700; letter-spacing: .5px; text-transform: uppercase; }

/* Right "at a glance" panel */
/* The right column stays in view while the page scrolls (sticky inside the row, which is as tall as the page)
   and scrolls on its own when its cards are taller than the window. */
[data-testid="stColumn"]:has(.st-key-sg_right) { position: sticky; top: 3.6rem; align-self: flex-start;
  max-height: calc(100vh - 4.6rem); overflow-y: auto; overscroll-behavior: contain; scrollbar-width: thin;
  border-radius: 16px; }
.st-key-sg_right { background: #EFF8F7; border: 1px solid #D3ECE9; border-radius: 16px; padding: 14px 12px 12px;
  gap: .5rem; }
.st-key-sg_panel_hide button, .st-key-sg_panel_show button { min-height: 0; padding: 2px 10px; font-size: .8rem; }
.st-key-sg_panel_show { display: flex; justify-content: flex-end; }
.sg-ptitle { font-size: 1.05rem; font-weight: 700; color: #0B3C5D; }
.sg-psub { font-size: .78rem; color: #667085; padding-bottom: 4px; }
.sg-pcard { background: #fff; border: 1px solid #E3E8EF; border-radius: 12px; padding: 8px 11px; margin-bottom: 2px; }
.sg-pcard-h { font-size: .74rem; font-weight: 700; letter-spacing: .5px; text-transform: uppercase; color: #475467;
  margin-bottom: 2px; }
.sg-prow { display: flex; justify-content: space-between; align-items: baseline; gap: 8px; padding: 3px 0;
  border-top: 1px dashed #EEF1F5; font-size: .86rem; line-height: 1.3; color: #344054; }
.sg-prow:first-of-type { border-top: none; }
.sg-prow span { flex: 1 1 auto; min-width: 0; }
.sg-v { font-size: .98rem; color: #0F172A; text-align: right; flex: 0 1 auto; overflow-wrap: anywhere; }
.sg-v.alert { color: #B42318; } .sg-v.warn { color: #B54708; } .sg-v.good { color: #067647; }
.sg-v.muted { color: #98A2B3; font-weight: 600; }
.sg-pnote { font-size: .88rem; color: #344054; line-height: 1.5; }
.st-key-sg_right [data-testid="stPageLink"] a { padding: 0 4px; }
.st-key-sg_right [data-testid="stMarkdownContainer"], .st-key-sg_right .stMarkdown { margin: 0 !important; }
.st-key-sg_right [data-testid="stMarkdownContainer"] > div { margin-bottom: 0 !important; }
[data-testid="stPageLink"] p { white-space: normal; overflow: visible; text-overflow: clip; }
.st-key-sg_right [data-testid="stPageLink"] p { font-size: .85rem; font-weight: 600; }

/* Header */
.sg-header { display: flex; justify-content: space-between; align-items: center; gap: 16px; flex-wrap: wrap;
  background: linear-gradient(120deg, #0B3C5D 0%, #0E7C86 60%, #14A3A8 100%); color: #fff;
  border-radius: 16px; padding: 18px 24px; margin-bottom: 18px; box-shadow: 0 8px 24px rgba(11, 60, 93, .18); }
.sg-brand { display: flex; align-items: center; gap: 14px; }
.sg-logo { width: 54px; height: 54px; border-radius: 14px; background: rgba(255,255,255,.95); padding: 4px;
  box-shadow: 0 2px 8px rgba(0,0,0,.15); flex: none; }
.sg-hlogo { width: 22px; height: 22px; vertical-align: -5px; margin-right: 6px; background: #fff; border-radius: 6px;
  padding: 1px; }
.sg-platform { font-size: 1.22rem; font-weight: 700; letter-spacing: .2px; line-height: 1.25; }
.sg-copy { font-size: .74rem; opacity: .78; margin-top: 1px; }
.sg-hospital { font-size: .95rem; font-weight: 500; margin-top: 4px; opacity: .95; }
.sg-portal { display: inline-block; margin-left: 8px; padding: 2px 10px; border-radius: 999px; font-size: .74rem;
  background: rgba(255,255,255,.18); font-weight: 600; vertical-align: middle; }
.sg-right { text-align: right; font-size: .82rem; }
.sg-chip { display: inline-block; background: #fff; color: #B42318; border-radius: 999px; padding: 6px 12px;
  font-weight: 600; font-size: .8rem; box-shadow: 0 2px 8px rgba(0,0,0,.12); }

/* Cards and metrics */
[data-testid="stMetric"] { background: #fff; border: 1px solid #E3E8EF; border-radius: 14px; padding: 14px 18px;
  box-shadow: 0 1px 2px rgba(15, 23, 42, .05); }
[data-testid="stMetricLabel"] p { font-weight: 600; color: #475467; }
[data-testid="stVerticalBlockBorderWrapper"] { border-radius: 14px !important; background: #fff; }
[data-testid="stChatMessage"] { background: #fff; border: 1px solid #E3E8EF; border-radius: 14px; padding: 10px 14px; }
.stButton > button, .stFormSubmitButton > button, .stDownloadButton > button { border-radius: 10px; font-weight: 600; }
[data-testid="stTabs"] button[role="tab"] p { font-weight: 600; }
section[data-testid="stSidebar"] { background: linear-gradient(180deg, #E6F4F2 0%, #F1F9F8 100%);
  border-right: 1px solid #CFE7E4; }
section[data-testid="stSidebar"] [data-testid="stSidebarNav"] a:hover { background: rgba(14,124,134,.08); }
section[data-testid="stSidebar"] [data-testid="stSidebarNav"] a[aria-current="page"] { background: rgba(14,124,134,.16); }
section[data-testid="stSidebar"] [data-testid="stSidebarNav"] a[aria-current="page"] span { color: #0B3C5D; font-weight: 700; }
section[data-testid="stSidebar"] .stButton > button { background: #FFFFFF; border-color: #CFE7E4; }
section[data-testid="stSidebar"] .stButton > button:hover { border-color: #0E7C86; color: #0E7C86; }

.sg-section-title { font-size: 1.15rem; font-weight: 700; color: #0B3C5D; margin: 4px 0 2px; }
.sg-muted { color: #667085; font-size: .86rem; }
.sg-user { background: #F1F6FA; border: 1px solid #E3E8EF; border-radius: 12px; padding: 10px 12px; margin: 6px 0 10px; }
.sg-user b { color: #0B3C5D; }
.sg-side-brand { font-size: .78rem; color: #475467; line-height: 1.35; margin-top: 8px; display: flex; gap: 10px;
  align-items: center; }
.sg-side-brand img { width: 34px; height: 34px; flex: none; }
.sg-side-brand b { color: #0B3C5D; }
.sg-side-title { font-size: .72rem; font-weight: 700; letter-spacing: .6px; text-transform: uppercase; color: #667085;
  margin: 6px 0 6px; }
section[data-testid="stSidebar"] .stButton > button { justify-content: flex-start; text-align: left; font-weight: 500; }
section[data-testid="stSidebar"] .stButton > button > div,
section[data-testid="stSidebar"] .stButton > button p { justify-content: flex-start; text-align: left; width: 100%; }
[data-testid="stSidebarHeader"] img, [data-testid="stHeaderLogo"] { height: 2.6rem !important; }

/* Knowledge-base document cards */
.sg-doc { background: #fff; border: 1px solid #E3E8EF; border-radius: 14px; padding: 14px 16px; height: 100%;
  box-shadow: 0 1px 2px rgba(15, 23, 42, .05); }
.sg-doc-title { font-weight: 700; color: #0F172A; margin: 8px 0 2px; font-size: .98rem; line-height: 1.3; }
.sg-doc-meta { color: #667085; font-size: .78rem; word-break: break-all; }
.sg-doc-chunks { display: flex; align-items: baseline; gap: 6px; margin: 10px 0 4px; }
.sg-doc-chunks .n { font-size: 1.9rem; font-weight: 700; color: #0E7C86; line-height: 1; }
.sg-doc-chunks .l { color: #475467; font-size: .82rem; }
.sg-badge { display: inline-block; padding: 2px 9px; border-radius: 999px; font-size: .7rem; font-weight: 700;
  margin-right: 4px; text-transform: uppercase; letter-spacing: .3px; }
.sg-faq { background: #E0F2F1; color: #0E7C86; } .sg-policy { background: #EEF2FF; color: #3949AB; }
.sg-bundled { background: #F2F4F7; color: #475467; } .sg-upload, .sg-disk, .sg-url { background: #FEF3C7; color: #92400E; }
.sg-zero { color: #B42318 !important; }

.sg-footer { margin-top: 36px; padding-top: 14px; border-top: 1px solid #E3E8EF; color: #667085; font-size: .78rem;
  text-align: center; }
</style>
"""


_PATIENT_CSS = """
<style>
html { font-size: 17px; }
</style>
"""

_STAFF_CSS = """
<style>
/* Staff portal: larger type for long reading sessions, indigo header, light indigo side panels */
html { font-size: 18px; }
.stApp p, .stApp li, .stApp label, .stApp input, .stApp textarea, [data-testid="stMarkdownContainer"] { font-size: 1rem; }
[data-testid="stCaptionContainer"], .stCaption { font-size: .9rem !important; }
[data-testid="stMetricValue"], [data-testid="stMetricValue"] * { font-size: 2.1rem !important; line-height: 1.2; }
[data-testid="stDataFrame"] { font-size: .95rem; }
[data-testid="stMetricLabel"] p { font-size: .9rem; white-space: normal; }
.sg-header { background: linear-gradient(120deg, #1E1B4B 0%, #3730A3 55%, #4F46E5 100%);
  box-shadow: 0 8px 24px rgba(49, 46, 129, .25); }
.sg-section-title { color: #312E81; font-size: 1.3rem; }
.sg-muted { font-size: .92rem; }
.sg-doc-chunks .n { color: #4F46E5; }
section[data-testid="stSidebar"] { background: linear-gradient(180deg, #E9EBFD 0%, #F3F4FE 100%);
  border-right: 1px solid #D9DCF7; }
section[data-testid="stSidebar"] [data-testid="stSidebarNav"] a span { color: #1E1B4B; }
section[data-testid="stSidebar"] [data-testid="stSidebarNav"] a:hover { background: rgba(79,70,229,.08); }
section[data-testid="stSidebar"] [data-testid="stSidebarNav"] a[aria-current="page"] { background: rgba(79,70,229,.16); }
section[data-testid="stSidebar"] [data-testid="stSidebarNav"] a[aria-current="page"] span { color: #312E81; font-weight: 700; }
section[data-testid="stSidebar"] [data-testid="stNavSectionHeader"],
section[data-testid="stSidebar"] [data-testid="stNavSectionHeader"] * { color: #4F46E5; }
section[data-testid="stSidebar"] .stButton > button { background: #FFFFFF; border-color: #D9DCF7; }
section[data-testid="stSidebar"] .stButton > button:hover { border-color: #4F46E5; color: #4F46E5; }
.sg-user { background: #FFFFFF; border: 1px solid #D9DCF7; }
.sg-user b, .sg-side-brand b, .sg-ptitle { color: #312E81; }
.st-key-sg_right { background: #F1F2FE; border-color: #DDE0FA; }
</style>
"""


def apply_theme(variant: str = "patient") -> None:
    """Shared CSS plus the portal variant ("patient" teal, "staff" indigo); both use light side panels."""
    st.markdown(_CSS + (_STAFF_CSS if variant == "staff" else _PATIENT_CSS), unsafe_allow_html=True)
    st.logo(str(APP_LOGO), size="large", icon_image=str(APP_LOGO))


def header(portal: str, right_html: str = "") -> None:
    """App logo, platform name, copyright directly under it, then the hospital logo, name and the portal."""
    st.markdown(
        f"""<div class="sg-header">
          <div class="sg-brand"><img class="sg-logo" src="{logo_uri(APP_LOGO)}" alt="SGen logo"><div>
            <div class="sg-platform">{PLATFORM}</div>
            <div class="sg-copy">{COPYRIGHT}</div>
            <div class="sg-hospital"><img class="sg-hlogo" src="{logo_uri(HOSPITAL_LOGO)}" alt="Hospital logo">{HOSPITAL}<span
              class="sg-portal">{html.escape(portal)}</span></div>
          </div></div>
          <div class="sg-right">{right_html}</div>
        </div>""",
        unsafe_allow_html=True)


def sidebar_title(text: str) -> None:
    st.sidebar.markdown(f'<div class="sg-side-title">{html.escape(text)}</div>', unsafe_allow_html=True)


def sidebar_brand() -> None:
    st.sidebar.markdown(f'<div class="sg-side-brand"><img src="{logo_uri(HOSPITAL_LOGO)}" alt="Hospital logo">'
                        f'<div><b>{HOSPITAL}</b><br>{PLATFORM}<br>{COPYRIGHT}</div></div>', unsafe_allow_html=True)


def footer() -> None:
    st.markdown(f'<div class="sg-footer">{PLATFORM} · {HOSPITAL}<br>{COPYRIGHT}. All rights reserved. '
                "Demonstration system with synthetic data.</div>", unsafe_allow_html=True)


def page_title(portal: str) -> str:
    return f"{portal} · {PLATFORM}"
