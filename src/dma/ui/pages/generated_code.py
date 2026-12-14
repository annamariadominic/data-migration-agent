"""Code: the package a run generated, split into what was generated for this migration and
the runtime library every package carries unchanged; downloadable whole."""

import streamlit as st

from dma.ui.common import get_service, pick_migration

LANGUAGES = {".py": "python", ".yaml": "yaml", ".json": "json", ".md": "markdown", ".sh": "bash"}
RUNTIME = "dma_runtime/"
ROLES = {
    "bronze.py": "reads the source files into bronze",
    "silver.py": "builds each silver entity from the mappings",
    "gold.py": "builds each gold table",
    "reconcile.py": "checks the disposition ledger and its invariants",
    "run_pipeline.py": "runs the layers in order and writes report.json",
    "config.yaml": "this run's paths, batch and table format",
    "contract_schema.json": "the source contract bronze parses with",
    "README.md": "how to run the package",
    "requirements.txt": "pinned Python dependencies",
    "run.sh": "runs the package with spark-submit",
}

service = get_service()

st.title("Code")

picked = pick_migration(service, key="code_migration")
if picked is None:
    st.stop()
migration_id: str = picked  # narrowed for the download callback
runs = service.list_runs(migration_id)
if not runs:
    st.caption("No runs yet. Each run generates its package; run one on the Runs & Report page.")
    st.stop()

run_id = st.selectbox("Run", [r.run_id for r in runs], key="code_run")
run = service.get_run(migration_id, run_id)
files = service.list_generated_files(migration_id, run_id)
if not files:
    st.caption("This run generated no package; see its error on the Runs & Report page.")
    st.stop()

generated = [f for f in files if not f.startswith(RUNTIME) and "__pycache__" not in f]
runtime = [f for f in files if f.startswith(RUNTIME) and "__pycache__" not in f]
with st.container(horizontal=True, vertical_alignment="center"):
    st.caption(
        f"Spec v{run.spec_version} · code hash `{run.code_hash}` · {len(generated)} generated "
        f"file(s), {len(runtime)} runtime file(s)"
    )
    st.space("stretch")
    st.download_button(
        "Download package (.zip)",
        data=lambda: service.generated_package_zip(migration_id, run_id),
        file_name=f"{migration_id}-{run_id}.zip",
        mime="application/zip",
        key="code_zip",
        icon=":material/download:",
        on_click="ignore",
    )
st.caption(
    "A complete PySpark package: unzip it and start it with `run.sh` (see its README). "
    "The generated files are rendered from this run's spec; `dma_runtime/` is the same "
    "reusable library in every migration's package. Its `config.yaml` holds this machine's "
    "paths: change them to run the package elsewhere."
)

group = (
    st.segmented_control(
        "Files",
        ["Generated for this migration", "Reusable runtime"],
        default="Generated for this migration",
        key="code_group",
    )
    or "Generated for this migration"
)
shown = generated if group == "Generated for this migration" or not runtime else runtime
if not shown:
    st.caption("No files in this group.")
    st.stop()
default = shown.index("silver.py") if "silver.py" in shown else 0
name = st.selectbox("File", shown, key="code_file", index=default)
if name in ROLES:
    st.caption(f"{name}: {ROLES[name]}.")
suffix = name[name.rfind(".") :] if "." in name else ""
st.code(service.read_generated_file(migration_id, run_id, name), language=LANGUAGES.get(suffix))
