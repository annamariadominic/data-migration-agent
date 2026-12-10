"""Design: L2 designs silver from the confirmed objective as a job the page polls; each frozen
design version shows its entities, grain, keys, dispositions and validation findings
(ADR-0020)."""

from __future__ import annotations

import streamlit as st

from dma.service import Job, ServiceError
from dma.spec.design import DesignVersion
from dma.spec.models import Entity, ExplodeRowSource
from dma.ui.common import get_service, pick_migration

service = get_service()

st.title("Design")
if flash := st.session_state.pop("design_flash", None):
    st.success(flash)

migration_id = pick_migration(service, key="migration")
if migration_id is None:
    st.stop()

try:
    objective = service.get_objective(migration_id)
except ServiceError:
    objective = None
designs = list(reversed(service.list_designs(migration_id)))  # newest first


def _badge(source: str | None) -> None:
    if source == "live":
        st.badge("Live", icon=":material/bolt:", color="green")
    else:
        st.badge("Replayed", icon=":material/replay:", color="blue")


def _row_source(entity: Entity) -> str:
    source = entity.row_source
    if not isinstance(source, ExplodeRowSource):
        return "root"
    pre = f" after {source.pre_transform.op}" if source.pre_transform is not None else ""
    return f"explode {source.path}{pre}"


# LLM text (names, descriptions, reasons, paths) echoes source data: st.dataframe and st.text,
# never Markdown (st.table renders its cells as Markdown).
def _show(record: DesignVersion) -> None:
    generation = record.generation
    _badge(generation.source)
    st.caption(
        f"design v{record.design_version:03d} · objective v{record.objective_ref:03d} · "
        f"batch {generation.batch_id} · {generation.prompt} · "
        f"created {record.created_at:%Y-%m-%d %H:%M} UTC"
    )

    st.subheader("Validation")
    repairs = generation.repairs
    st.success(
        "Static validation passed"
        + (f" after {repairs} repair(s)." if repairs else " on L2's first answer.")
    )
    for n, attempt in enumerate(generation.attempts[:-1], start=1):
        with st.expander(f"Findings L2 repaired (answer {n})"):
            st.dataframe([{"finding": f} for f in attempt.findings], hide_index=True)
    st.caption("Data checks on the sample (key uniqueness, containment, types) are not built yet.")

    design = record.design
    st.subheader("Entities")
    st.dataframe(
        [
            {
                "entity": e.name,
                "row source": _row_source(e),
                "grain": e.grain,
                "primary key": ", ".join(e.primary_key),
                "dedup": "first by source order" if e.dedup is not None else "no (duplicates fail)",
                "foreign keys": "; ".join(
                    f"{', '.join(fk.columns)} -> {fk.ref_entity}({', '.join(fk.ref_columns)})"
                    for fk in e.foreign_keys
                )
                or "-",
                "columns": len(e.columns),
            }
            for e in design.entities
        ],
        hide_index=True,
    )
    for entity in design.entities:
        with st.expander(f"{entity.name}: {len(entity.columns)} columns"):
            if entity.description:
                st.text(entity.description)
            st.dataframe(
                [
                    {
                        "column": c.name,
                        "type": c.type,
                        "nullable": "yes" if c.nullable else "no",
                        "key": "PK" if c.name in entity.primary_key else "",
                        "semantic role": c.semantic_role or "",
                        "expected domain": c.expected_domain or "",
                        "source hints": ", ".join(str(h) for h in c.source_hints) or "-",
                        "description": c.description,
                    }
                    for c in entity.columns
                ],
                hide_index=True,
            )

    st.subheader("Source dispositions")
    st.caption("Every source leaf no column reads, with why; it stays recoverable in bronze.")
    if record.source_dispositions:
        st.dataframe(
            [
                {"path": str(d.path), "status": d.status, "reason": d.reason}
                for d in record.source_dispositions
            ],
            hide_index=True,
        )
    else:
        st.caption("None: every source leaf is read by a column.")


job_key = f"design_job:{migration_id}"
version_key = f"design_version:{migration_id}"
active = service.active_job(migration_id)
if active is not None and active.kind == "design_silver":
    st.session_state[job_key] = active.job_id

with st.container(border=True):
    st.subheader("Design silver (L2)")
    if objective is None:
        st.caption("Confirm an objective on the Objective page first: L2 designs for it.")
    else:
        st.caption(
            f"Designs for objective v{objective.objective_version:03d}: "
            f"{len(objective.key_questions)} key question(s). The design is frozen as the next "
            "version once it passes the static validator (at most two repairs)."
        )
    running = job_key in st.session_state
    if st.button(
        "Design silver",
        key="design",
        type="primary",
        disabled=objective is None or running,
    ):
        try:
            job = service.start_design_silver(migration_id)
        except ServiceError as error:
            st.error(str(error))
        else:
            st.session_state[job_key] = job.job_id
            st.rerun()

    @st.fragment(run_every=2)
    def _poll(migration_id: str, job_id: str) -> None:
        job = service.get_job(migration_id, job_id)
        if not job.done:
            st.info(f"Designing silver (L2) as job {job.job_id}: {job.status}...")
            return
        st.session_state.pop(job_key, None)
        if job.status == "succeeded":
            version = job.result["design_version"]
            st.session_state["design_flash"] = f"Froze design v{version:03d}."
            st.session_state[version_key] = version  # show the new design, not the last pick
        st.rerun()

    if job_key in st.session_state:
        _poll(migration_id, st.session_state[job_key])
        st.stop()


def _last_failure(migration_id: str, designs: list[DesignVersion]) -> Job | None:
    """The newest design job, if it failed after the newest design was frozen: shown until a
    design succeeds, so a failure that ended unwatched is still seen."""
    runs = [j for j in service.list_jobs(migration_id) if j.kind == "design_silver" and j.done]
    if not runs or runs[0].status != "failed":
        return None
    failed = runs[0]
    if designs and failed.finished_at is not None and failed.finished_at < designs[0].created_at:
        return None
    return failed


if (failed := _last_failure(migration_id, designs)) is not None:
    st.error(f"The last design attempt (job {failed.job_id}) failed:")
    st.code(failed.error or "no error recorded", language=None)

if not designs:
    st.caption("No design yet.")
    st.stop()

version = st.selectbox(
    "Design version",
    [d.design_version for d in designs],
    key=version_key,
    format_func=lambda v: f"v{v:03d}" + (" (latest)" if v == designs[0].design_version else ""),
)
_show(next(d for d in designs if d.design_version == version))
