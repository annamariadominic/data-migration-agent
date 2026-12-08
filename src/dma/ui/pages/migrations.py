"""Migrations: create a migration from a data-directory pick or an upload, and list them."""

import streamlit as st

from dma.service import ServiceError, Upload
from dma.ui.common import get_service

service = get_service()

st.title("Migrations")

with st.container(border=True):
    st.subheader("New migration")
    name = st.text_input("Name", key="name", placeholder="Yelp businesses")
    objective = st.text_area(
        "Objective (optional)",
        key="objective",
        placeholder="What the target tables should look like, in plain words.",
    )
    source = st.radio("Input files", ["Data directory", "Upload"], key="source", horizontal=True)
    datasets = {}
    picked: list[str] = []
    uploads: list[Upload] = []
    if source == "Data directory":
        datasets = {d.relative: d for d in service.list_datasets()}
        if datasets:
            picked = st.multiselect(
                "Files (one batch)",
                list(datasets),
                key="files",
                format_func=lambda r: f"{r} ({datasets[r].size:,} bytes)",
            )
        else:
            st.caption("No .jsonl or .ndjson files in the data directory (data_dir in dma.yaml).")
    else:
        files = st.file_uploader(
            "Files (one batch)", type=["jsonl", "ndjson"], accept_multiple_files=True, key="uploads"
        )
        uploads = [Upload(name=f.name, data=f.getvalue()) for f in files or []]

    if st.button("New migration", key="create", type="primary"):
        if not name.strip():
            st.error("Give the migration a name.")
        else:
            try:
                migration = service.create_migration(name.strip(), objective=objective)
                message = f"Created migration `{migration.migration_id}`."
                if picked or uploads:
                    with st.spinner("Registering the batch..."):
                        if uploads:
                            batch = service.register_uploads(migration.migration_id, uploads)
                        else:
                            paths = [datasets[r].path for r in picked]
                            batch = service.register_files(migration.migration_id, paths)
                    message += (
                        f" Registered batch `{batch.batch_id}`: {batch.record_count:,} records,"
                        f" {batch.parse_error_count:,} parse errors."
                    )
                st.success(message)
            except ServiceError as error:
                st.error(str(error))

st.subheader("Your migrations")
migrations = service.list_migrations()
if not migrations:
    st.caption("No migrations yet.")
for m in migrations:
    with st.expander(f"{m.name} · {m.migration_id}"):
        st.caption(
            f"Created {m.created_at:%Y-%m-%d %H:%M} UTC"
            f" · {m.batch_count} batches · {m.run_count} runs"
        )
        if m.objective_text:
            st.markdown(f"**Objective:** {m.objective_text}")
        for batch in service.list_batches(m.migration_id):
            st.markdown(
                f"Batch `{batch.batch_id}`: {', '.join(f.path for f in batch.files)} ·"
                f" {batch.record_count:,} records · {batch.parse_error_count:,} parse errors"
            )
        runs = service.list_runs(m.migration_id)
        if runs:
            st.table([{"run": r.run_id, "status": r.status or "-"} for r in runs])
        else:
            st.caption("No runs yet.")
