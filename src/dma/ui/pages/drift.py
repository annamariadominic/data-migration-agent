"""Drift: a batch's contract diffed against the approved spec's (ADR-0019, contract J)."""

import streamlit as st

from dma.service import ServiceError
from dma.ui.common import get_service, pick_migration

service = get_service()

st.title("Drift")

migration_id = pick_migration(service, key="migration")
if migration_id is None:
    st.stop()
batches = {b.batch_id: b for b in service.list_batches(migration_id)}
if not batches:
    st.caption("This migration has no batches yet.")
    st.stop()
batch_id = st.selectbox(
    "Batch",
    sorted(batches, key=lambda i: batches[i].created_at, reverse=True),
    key="batch",
    format_func=lambda i: f"{i} · {', '.join(f.path for f in batches[i].files)}",
)

try:
    with st.spinner("Comparing contracts..."):
        report = service.get_drift_report(migration_id, batch_id)
except ServiceError as error:
    st.error(str(error))
    st.stop()

if report is None:
    spec = service.approved_spec(migration_id)
    if spec is None:
        st.info("Drift is measured against an approved spec, and this migration has none yet.")
    else:
        st.info(f"Spec v{spec.spec_version} is pinned to this batch's contract: no drift.")
    st.stop()

VERDICTS = {
    "compatible": (st.success, "The batch can run on the approved spec."),
    "compatible_with_warnings": (
        st.warning,
        "The batch can run; some nullable columns will be empty.",
    ),
    "requires_remap": (
        st.warning,
        "Some tables are blocked until their mappings are remapped.",
    ),
    "incompatible": (st.error, "The batch cannot run on the approved spec."),
}
alert, meaning = VERDICTS[report.verdict]
alert(meaning, title=report.verdict.replace("_", " ").capitalize())

cols = st.columns(4)
cols[0].metric("Changed paths", len(report.changes))
cols[1].metric("Rename candidates", len(report.rename_candidates))
cols[2].metric("Blocked tables", len(report.blocked_tables))
cols[3].metric("Parse failures", f"{report.parse_failure_rate:.0%}")
st.caption(
    f"Against spec v{report.spec_version}, pinned to batch `{report.baseline_batch_id}`"
    f" (fingerprint `{report.baseline_fingerprint}`); this batch's fingerprint is"
    f" `{report.schema_fingerprint}`."
)

# Paths come from source data: shown in tables, never as Markdown.
if report.reasons:
    st.subheader("Why it is incompatible")
    st.dataframe(
        [{"reason": r} for r in report.reasons],
        key="reasons",
        hide_index=True,
        alt="Reasons the batch is incompatible",
    )

st.subheader("Changed paths")
if report.changes:
    st.dataframe(
        [
            {
                "path": c.path,
                "change": c.change + (" (all null)" if c.newly_all_null else ""),
                "old type": c.old_type,
                "new type": c.new_type,
                "impact": c.impact,
                "mappings": ", ".join(c.mappings),
                "detail": c.detail,
            }
            for c in report.changes
        ],
        key="changes",
        hide_index=True,
        alt="Paths whose type or presence changed, with their impact",
    )
else:
    st.caption("The batch's contract matches the approved one.")

left, right = st.columns(2)
with left:
    st.subheader("Rename candidates")
    if report.rename_candidates:
        st.dataframe(
            [
                {
                    "removed": c.removed,
                    "added": c.added,
                    "types": f"{c.old_type} → {c.new_type}",
                    "similarity": c.similarity,
                }
                for c in report.rename_candidates
            ],
            key="renames",
            hide_index=True,
            alt="Removed paths that may have been renamed, ranked by profile similarity",
            column_config={
                "similarity": st.column_config.ProgressColumn(
                    "similarity", format="percent", min_value=0.0, max_value=1.0
                )
            },
        )
        st.caption("Reported only: remapping a renamed path is not built yet.")
    else:
        st.caption("No removed path has a compatible added path.")
with right:
    st.subheader("Blocked tables")
    if report.blocked_tables:
        st.dataframe(
            [{"table": t, "reason": why} for t, why in report.blocked_tables.items()],
            key="blocked",
            hide_index=True,
            alt="Tables a run of this batch would block, with why",
        )
    else:
        st.caption("No table is blocked.")

if report.warnings:
    st.subheader("Warnings")
    st.dataframe(
        [{"warning": w} for w in report.warnings],
        key="warnings",
        hide_index=True,
        alt="Changes a run would continue past",
    )

st.divider()
st.subheader("Runs of this batch")
st.caption(
    "History: each run kept the drift report it ran with. The assessment above is today's,"
    " against the current approved spec, and may differ from what a past run used."
)
batch_runs = [r for r in service.list_runs(migration_id) if r.batch_id == batch_id]
if not batch_runs:
    st.caption(
        "Not run yet. An incompatible batch is refused; any other runs from Runs & Report with"
        " the approved spec's code, its blocked tables listed in the run's config."
    )
    st.stop()
run = max(batch_runs, key=lambda r: r.run_id)  # run ids start with their UTC time
st.markdown(
    f"Latest run `{run.run_id}`: **{(run.status or 'unknown').replace('_', ' ')}**"
    f" · exit code {run.exit_code} · spec v{run.spec_version} · code `{run.code_hash}`"
)
used = service.get_run_drift_report(migration_id, run.run_id)
if used is None:
    st.caption(
        "This run kept no drift report (it ran before runs kept one, or its copy does not"
        " match the hash its run record holds), so what it was assessed against is unknown."
    )
else:
    same = (used.spec_sha256, used.verdict, used.blocked_tables) == (
        report.spec_sha256,
        report.verdict,
        report.blocked_tables,
    )
    st.caption(
        f"Ran with drift report: {used.verdict.replace('_', ' ')} against spec"
        f" v{used.spec_version} (report sha256 `{(run.drift_report_sha256 or '')[:16]}`),"
        f" {len(used.blocked_tables)} blocked table(s)."
    )
    if not same:
        st.warning(
            "The current assessment differs from the one this run used: rerun the batch to"
            " apply it.",
            title="Assessment changed since this run",
        )
run_report = service.get_report(migration_id, run.run_id)
if run_report is None:
    st.caption("This run has no readable report.")
else:
    st.dataframe(
        [
            {
                "table": name,
                "layer": table.layer,
                "status": table.status,
                "rows": table.row_count,
                "reason": table.reason,
            }
            for name, table in run_report.tables.items()
        ],
        key="run_tables",
        hide_index=True,
        alt="Each table of the batch's latest run: published, failed or blocked, and why",
    )
if len(batch_runs) > 1:
    st.caption(f"{len(batch_runs) - 1} earlier run(s) of this batch are on Runs & Report.")
