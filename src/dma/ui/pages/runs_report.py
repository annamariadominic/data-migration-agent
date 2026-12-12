"""Runs & Report: run a spec on a batch, then each run's tables, counts and previews."""

import streamlit as st

from dma.service import ServiceError, SpecNotReady
from dma.service.models import TableReport
from dma.ui.common import get_service, pick_migration, spec_label

service = get_service()

st.title("Runs & Report")

migration_id = pick_migration(service, key="run_migration")
if migration_id is None:
    st.stop()
assert migration_id is not None

with st.container(border=True):
    st.subheader("Run")
    batches = service.list_batches(migration_id)
    if not batches:
        st.caption("This migration has no batch yet.")
        st.stop()
    batch_id = st.selectbox(
        "Batch",
        [b.batch_id for b in batches],
        key="run_batch",
        format_func=lambda i: next(
            f"{i} · {b.record_count:,} records" for b in batches if b.batch_id == i
        ),
    )
    if st.button("Use hand-written spec (development)", key="use_dev_spec"):
        try:
            saved = service.use_dev_spec(migration_id, batch_id)
            st.success(f"Saved spec v{saved.spec_version}, pinned to batch `{batch_id}`.")
        except ServiceError as error:
            st.error(str(error))
    specs = service.list_specs(migration_id)
    if specs:
        st.markdown(f"**Spec v{specs[-1].spec_version}:** {spec_label(specs[-1].origin)}")
    else:
        st.caption("No spec yet. Use the hand-written development spec to try a run.")

    findings = service.check_readiness(migration_id, batch_id) if specs else []
    if findings:
        st.warning("The spec cannot run on this batch:\n\n" + "\n".join(f"- {f}" for f in findings))
    if st.button("Run pipeline", key="run", type="primary", disabled=not specs or bool(findings)):
        try:
            with st.spinner("Running the pipeline. Spark takes a minute to start..."):
                run = service.run_pipeline(migration_id, batch_id)
            st.session_state["report_run"] = run.run_id  # show the run just finished
            if run.status == "published":
                st.success(f"Run `{run.run_id}` published every table.")
            else:
                st.error(f"Run `{run.run_id}` finished {run.status}. See its report below.")
        except SpecNotReady as error:
            st.error(str(error))

runs = service.list_runs(migration_id)
if not runs:
    st.caption("No runs yet.")
    st.stop()

st.subheader("Report")
run_id = st.selectbox("Run", [r.run_id for r in runs], key="report_run")
run = service.get_run(migration_id, run_id)
duration = f"{run.duration_seconds:.0f} s" if run.duration_seconds is not None else "-"
st.markdown(
    f"**{run.status or 'unknown'}** · exit code {run.exit_code} · {duration}"
    f" · spec v{run.spec_version} · batch `{run.batch_id}` · code `{run.code_hash}`"
)
if run.error:
    st.error("The run failed outside its report:")
    st.code(run.error, language="text")
# only the spec the run recorded: a run without one is never attributed the latest spec
run_spec = None
if run.spec_version is not None:
    try:
        run_spec = service.get_spec(migration_id, run.spec_version)
    except ServiceError:
        run_spec = None
run_design = run_spec.design if run_spec is not None else None
validation = run_design.validation if run_design is not None else None
if run_design is not None and validation is not None and validation.status == "overridden":
    # the reason is the user's text: st.text, never Markdown
    st.warning(
        f"Design v{run_design.design_version:03d} failed its data checks; "
        f"{validation.who or 'someone'} chose to proceed with this reason:"
    )
    st.text(validation.reason)
    st.dataframe([{"failed check": f} for f in validation.findings], hide_index=True)
report = service.get_report(migration_id, run_id)
if report is None:
    st.caption("This run has no readable report.")
    st.stop()
assert report is not None


def _count(value: int | None) -> str:
    return "" if value is None else f"{value:,}"


def _with_parent(t: TableReport) -> str:
    """Rows quarantined or deduplicated because their owner's row in the record was
    (ADR-0022); part of the quarantined and deduplicated counts, not added to them."""
    if t.parent_quarantined is None and t.parent_deduplicated is None:
        return ""
    return f"{t.parent_quarantined or 0:,} quarantined, {t.parent_deduplicated or 0:,} deduplicated"


st.table(
    [
        {
            "table": name,
            "layer": t.layer,
            "status": t.status,
            "rows": "-" if t.row_count is None else f"{t.row_count:,}",
            "parse errors": _count(t.parse_errors),
            "transform failed": _count(t.transform_failed),
            "quarantined": _count(t.quarantined),
            "deduplicated": _count(t.deduplicated),
            "with parent": _with_parent(t),
            "filtered": _count(t.filtered),
        }
        for name, t in report.tables.items()
    ]
)
for name, table in report.tables.items():
    if table.status != "published":
        st.error(f"`{name}` {table.status}: {table.reason or 'no reason recorded'}")

ledger = report.ledger
if ledger is not None:
    if ledger.status == "written":
        outcomes = ", ".join(f"{k} {v:,}" for k, v in ledger.outcomes.items())
        st.caption(f"Disposition ledger: {_count(ledger.row_count)} rows ({outcomes})")
    elif ledger.status == "failed":
        st.error(f"The disposition ledger could not be written: {ledger.reason}")

for name, table in report.tables.items():
    if table.layer == "bronze" or table.status == "blocked":
        continue
    title = "Rules and quarantine" if table.layer == "silver" else "Fail rules"
    with st.expander(f"{title} · {name}"):
        if table.rules:
            st.table(
                [
                    {
                        "rule": r.rule_id,
                        "kind": r.kind,
                        "column": r.column,
                        "severity": r.severity,
                        "level": r.level,
                        "failed rows": f"{r.failed:,}",
                    }
                    for r in table.rules
                ]
            )
        if table.layer != "silver":
            continue  # gold quarantines nothing: a broken rule fails the whole table
        quarantine = table.quarantine
        if quarantine is not None and quarantine.reasons:
            st.markdown(f"**Quarantine reasons** · {quarantine.row_count:,} rows")
            st.table([{"reason": k, "rows": f"{v:,}"} for k, v in quarantine.reasons.items()])
        else:
            st.caption("Nothing was quarantined.")
        dedup_log = table.dedup_log
        if dedup_log is not None and dedup_log.reasons:
            st.markdown(f"**Discarded by dedup** · {dedup_log.row_count:,} rows")
            st.table([{"disposition": k, "rows": f"{v:,}"} for k, v in dedup_log.reasons.items()])
            st.caption(f"Each row, with the occurrence kept instead: `{dedup_log.path}`")

for name, table in report.tables.items():
    if table.status != "published" or table.row_count is None:
        continue  # data only from published tables
    st.markdown(f"**{name}** · first {len(table.preview)} of {table.row_count:,} rows")
    st.dataframe(list(table.preview), hide_index=True)
