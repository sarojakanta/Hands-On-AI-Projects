"""Entry point for the patient enquiry portal: the Streamlit app plus a redirect for the bare address.

Run with:  streamlit run frontend/patient_app.py --server.baseUrlPath enquiry
  http://host:port/   -> /enquiry/
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import streamlit as st  # noqa: E402

from frontend.components.routing import redirect_routes  # noqa: E402

app = st.App("patient_portal.py", routes=redirect_routes({"/": ""}))
