"""Reference-suite annotation tool (issue #15). Temporary internal tooling, not part of dma.

Run from the repo root:
    uv run streamlit run tools/annotate/app.py -- --data-dir <data_dir> --workspace <workspace>
"""

import state
import streamlit as st

st.set_page_config(page_title="Reference suite annotation", layout="wide")

pages = st.navigation(
    [
        st.Page("app_pages/home.py", title="Progress & guide", icon=":material/checklist:"),
        st.Page("app_pages/source.py", title="1 · Inspect source", icon=":material/search:"),
        st.Page("app_pages/design.py", title="2 · Reference design", icon=":material/schema:"),
        st.Page("app_pages/mappings.py", title="3 · Reference mappings", icon=":material/link:"),
        st.Page("app_pages/golden.py", title="4 · Golden records", icon=":material/star:"),
        st.Page(
            "app_pages/faults_drift.py", title="5 · Faults & drift", icon=":material/bug_report:"
        ),
        st.Page("app_pages/export.py", title="6 · Validate & export", icon=":material/upload:"),
    ]
)

with st.sidebar:
    d = state.draft()
    st.caption(f"Draft: `{state.loc().draft}`")
    st.caption(f"Last saved: {d['meta'].get('updated_at') or 'not yet'}")
    src = state.yelp_source()
    st.caption(f"Sample: {src.name if src else 'missing'}")
    st.caption(f"Contract & profile: {state.artifacts()[2]}")

pages.run()
