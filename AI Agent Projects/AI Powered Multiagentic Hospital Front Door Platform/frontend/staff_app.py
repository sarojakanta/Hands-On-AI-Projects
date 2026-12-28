"""Entry point for the staff portal: the Streamlit app plus redirects for addresses outside /staff.

Run with:  streamlit run frontend/staff_app.py --server.baseUrlPath staff
  http://host:port/        -> /staff/login (via /staff/, which sends signed-out users to the sign-in page)
  http://host:port/login   -> /staff/login
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import streamlit as st  # noqa: E402

from frontend.components.routing import redirect_routes  # noqa: E402

app = st.App("staff_dashboard.py", routes=redirect_routes({"/": "", "/login": "login"}))
