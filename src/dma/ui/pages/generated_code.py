"""Code: the package a run generated, file by file."""

import streamlit as st

from dma.ui.common import get_service, pick_migration

LANGUAGES = {".py": "python", ".yaml": "yaml", ".json": "json", ".md": "markdown", ".sh": "bash"}

service = get_service()

st.title("Code")

migration_id = pick_migration(service, key="code_migration")
if migration_id is None:
    st.stop()
assert migration_id is not None
runs = service.list_runs(migration_id)
if not runs:
    st.caption("No runs yet. Each run generates its package; run one on the Runs & Report page.")
    st.stop()

run_id = st.selectbox("Run", [r.run_id for r in runs], key="code_run")
run = service.get_run(migration_id, run_id)
st.caption(f"Spec v{run.spec_version} · code hash `{run.code_hash}` · generated/ in the run folder")
files = service.list_generated_files(migration_id, run_id)
if not files:
    st.caption("This run generated no package; see its error on the Runs & Report page.")
    st.stop()
name = st.selectbox(
    "File", files, key="code_file", index=files.index("silver.py") if "silver.py" in files else 0
)
suffix = name[name.rfind(".") :] if "." in name else ""
st.code(service.read_generated_file(migration_id, run_id, name), language=LANGUAGES.get(suffix))
