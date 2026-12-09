"""Reference-suite annotation tool (issue #15). Temporary internal tooling, not part of dma.

Run from the repo root:
    uv run streamlit run tools/annotate/app.py -- --data-dir <data_dir> --workspace <workspace>
"""

from datetime import datetime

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

state.reload()  # every run starts from what is on disk
state.show_flash()

if msg := st.session_state.pop("conflict", None):
    st.warning(
        f"Not saved: {msg}. The page now shows the latest saved draft; redo the last change.",
        icon=":material/sync_problem:",
    )

with st.sidebar:
    d = state.draft()
    saved = d["meta"].get("updated_at")
    when = (
        datetime.fromisoformat(saved).astimezone().strftime("%d %b %H:%M:%S")
        if saved
        else "nothing saved yet"
    )
    st.markdown(f"**Last saved:** {when}  \n(revision {d['meta'].get('revision', 0)})")
    n_golden = {k: len(v) for k, v in d["golden"].items()}
    st.markdown(
        f"**Progress:** {len(d['design']['entities'])} entities · "
        f"{len(d['design']['gold'])} gold · {len(d['mappings'])}/20–30 mappings · "
        f"{n_golden['yelp']}/10–15 Yelp golden · {n_golden['fixture']} fixture golden · "
        f"{len(d['faults']['faults'])} faults · {len(d['drift'])} drift"
    )
    st.caption(f"Draft: `{state.loc().draft}` · backups in `annotation_backups/`")
    src = state.yelp_source()
    st.caption(f"Sample: {src.name if src else 'missing'}")
    st.caption(f"Contract & profile: {state.artifacts()[2]}")

pages.run()
