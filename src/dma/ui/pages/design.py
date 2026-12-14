"""Design: L2 designs silver from the confirmed objective as a job the page polls; each frozen
design version shows its entities, grain, keys, dispositions, its static validation and its
data checks on the sample. When a data check fails, L3 and L4 wait for the user: re-run the
design with the findings, abandon it, or proceed with a recorded reason (ADR-0020). On a ready
version L3 designs gold, shown with its rejected tables and the questions left unanswered."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial

import streamlit as st

from dma.service import DesignState, Job, ServiceError
from dma.spec.design import DesignCheck, DesignVersion, GoldDesign
from dma.spec.models import Entity, ExplodeRowSource
from dma.spec.objective import KeyQuestion
from dma.ui.common import batch_readiness, get_service, pick_migration, show_design_blocked
from dma.ui.jobs import last_job, show_job

service = get_service()

st.title("Design")
if flash := st.session_state.pop("design_flash", None):
    # an unverified design is never shown as a success
    (st.warning if st.session_state.pop("design_flash_unverified", False) else st.success)(flash)

picked = pick_migration(service, key="migration")
if picked is None:
    st.stop()
migration_id: str = picked  # narrowed for the functions below

try:
    objective = service.get_objective(migration_id)
except ServiceError:
    objective = None
designs = list(reversed(service.list_designs(migration_id)))  # newest first
DESIGN_JOBS = ("design_silver", "check_design", "rerun_design", "design_gold")
job_key = f"design_job:{migration_id}"
version_key = f"design_version:{migration_id}"


def _too_wide(batch_id: str | None) -> bool:
    """Provisional UI guardrail (dma.ui.source_readiness): L2 is not offered on a batch past
    the path limit. Shows why where the button is; the service itself does not enforce it."""
    readiness = batch_readiness(migration_id, batch_id) if batch_id else None
    if readiness is None or readiness.ai_design_ready:
        return False
    show_design_blocked(readiness)
    return True


def _l2_batch() -> str | None:
    """The batch `design_silver` reads: the one the objective was framed on, or the newest
    batch for an objective written by hand (as `Service.design_silver` picks it)."""
    if objective is not None and objective.framing is not None:
        return objective.framing.batch_id
    batches = service.list_batches(migration_id)
    return max(batches, key=lambda b: b.created_at).batch_id if batches else None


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
def _show(state: DesignState, migration_id: str) -> None:
    record = state.record
    generation = record.generation
    _badge(generation.source)
    st.caption(
        f"design v{record.design_version:03d} · objective v{record.objective_ref:03d} · "
        f"batch {generation.batch_id} · {generation.prompt} · "
        f"created {record.created_at:%Y-%m-%d %H:%M} UTC"
    )
    if record.revises is not None:
        st.info(f"Re-run of design v{record.revises:03d}, given its failed data checks:")
        st.dataframe(
            [{"finding": f} for f in record.revision_findings],
            hide_index=True,
            alt="Findings the design revision addressed",
        )

    st.subheader("Validation")
    repairs = generation.repairs
    st.success(
        "Static validation passed"
        + (f" after {repairs} repair(s)." if repairs else " on L2's first answer.")
    )
    for n, attempt in enumerate(generation.attempts[:-1], start=1):
        with st.expander(f"Findings L2 repaired (answer {n})"):
            st.dataframe(
                [{"finding": f} for f in attempt.findings],
                hide_index=True,
                alt="Findings L2 repaired in this answer",
            )
    _data_checks(state, migration_id)
    _gold(state, migration_id)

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
        alt="Designed entities with their keys and row sources",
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
                alt="This entity's columns, their types and source paths",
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
            alt="Source fields no column reads, with why each is left in bronze",
        )
    else:
        st.caption("None: every source leaf is read by a column.")


def _check_rows(checks: tuple[DesignCheck, ...]) -> list[dict]:
    return [
        {
            "entity": c.entity,
            "check": c.check.replace("_", " "),
            "target": c.target,
            "status": c.status.replace("_", " "),
            "detail": c.detail,
        }
        for c in checks
    ]


def _start(start: Callable[[], Job]) -> None:
    try:
        job = start()
    except ServiceError as error:
        st.error(str(error))
    else:
        st.session_state[job_key] = job.job_id
        st.rerun()


def _data_checks(state: DesignState, migration_id: str) -> None:
    """The data checks on the validation sample, the decision if any, and the three choices
    while L3 and L4 wait for one."""
    st.subheader("Data checks")
    v = state.record.design_version
    checks = state.checks
    if checks is None:
        st.warning("Not checked against the data yet: L3 and L4 wait for the checks.")
        if st.button("Check against the data", key="check_design", disabled=running):
            _start(partial(service.start_check_design, migration_id, v))
        return
    sample = (
        f"{checks.sample_records:,} sample records ({checks.edge_cases} edge cases), "
        f"batch {checks.batch_id}"
    )
    unassessed = len(checks.not_assessed)
    if checks.status == "failed":
        st.error(f"{len(checks.failures)} of {checks.assessed} data checks failed on {sample}:")
        st.dataframe(
            _check_rows(checks.failures), hide_index=True, alt="Data checks the design failed"
        )
    elif checks.coverage == "complete":
        st.success(f"All {checks.assessed} data checks passed on {sample}.")
    elif checks.coverage == "partial":
        st.success(f"{checks.assessed} data checks passed on {sample}.")
        st.warning(
            f"{unassessed} of {len(checks.checks)} checks could not be assessed from the "
            "raw values: they are unverified, not passed. They do not block L3 and L4."
        )
    else:
        st.warning(
            f"None of the {len(checks.checks)} data checks could be assessed on {sample}: "
            "the design is unverified, not validated. Not-assessed checks do not block L3 "
            "and L4."
        )
    if checks.advisories:
        st.info(
            f"{len(checks.advisories)} advisory finding(s): worth a look before mapping, "
            "never blocking."
        )
        st.dataframe(
            _check_rows(checks.advisories), hide_index=True, alt="Advisory data checks to look at"
        )
    with st.expander(f"Every check ({len(checks.checks)}, {unassessed} not assessed)"):
        st.dataframe(
            _check_rows(checks.checks),
            hide_index=True,
            alt="Every data check on the design and its result",
        )

    decision = state.decision
    if decision is not None:
        said = {
            "rerun": f"Re-run as design v{decision.rerun_design_version or 0:03d}",
            "abandon": "Abandoned",
            "override": "Proceeding past the failed checks",
        }[decision.action]
        st.info(f"{said} by {decision.who} on {decision.decided_at:%Y-%m-%d %H:%M} UTC.")
        if decision.reason:
            st.caption("Reason:")
            st.text(decision.reason)
    if state.ready:
        status = state.validation.status if state.validation else "passed"
        st.caption(f"L3 and L4 may run on this version (validation: {status}).")
        return
    if not state.awaiting_decision:
        for why in state.blocked:
            st.caption(why)
        return

    st.warning("L3 and L4 wait for your decision on this version.")
    rerun, abandon, override = st.columns(3)
    with rerun, st.container(border=True):
        st.markdown("**Re-run the design**")
        st.caption("One L2 call given the findings, changing only the affected entities.")
        too_wide = _too_wide(state.record.generation.batch_id)
        if st.button(
            "Re-run with the findings",
            key="rerun_design",
            type="primary",
            disabled=too_wide or running,
        ):
            _start(partial(service.start_rerun_design, migration_id, v))
    with abandon, st.container(border=True):
        st.markdown("**Abandon this design**")
        st.caption("L3 and L4 never run on it; design again from the objective.")
        if st.button("Abandon", key="abandon_design", disabled=running):
            _decide(partial(service.abandon_design, migration_id, v), "Abandoned")
    with override, st.container(border=True):
        st.markdown("**Proceed anyway**")
        reason = st.text_input(
            "Reason (recorded in the spec)", key=f"override_reason:{migration_id}:{v}"
        )
        if st.button("Proceed with this reason", key="override_design", disabled=running):
            _decide(
                partial(service.override_design, migration_id, v, reason=reason),
                "Proceeding past the failed checks",
            )


def _gold(state: DesignState, migration_id: str) -> None:
    """L3's gold tables for a ready version, or the button that designs them."""
    st.subheader("Gold (L3)")
    gold = state.gold
    if gold is None:
        if not state.ready:
            st.caption("L3 waits until this version's data checks pass or are overridden.")
            return
        st.caption(
            "One to three gold tables answering the confirmed questions; a table still invalid "
            "after two repairs is rejected and silver goes on without it."
        )
        if st.button("Design gold", key="design_gold", type="primary", disabled=running):
            _start(partial(service.start_design_gold, migration_id, state.record.design_version))
        return
    _badge(gold.generation.attempts[-1].source)
    repairs = len(gold.generation.attempts) - 1
    st.caption(
        f"{gold.generation.prompt} · {repairs} repair(s) · created "
        f"{gold.created_at:%Y-%m-%d %H:%M} UTC"
    )
    if gold.gold:
        st.dataframe(
            _gold_rows(gold),
            hide_index=True,
            alt="Gold tables designed and the questions each answers",
        )
    else:
        st.warning("No gold table passed the gold validator.")
    if gold.rejected_gold:
        st.error(f"Rejected gold ({len(gold.rejected_gold)}): still invalid after two repairs.")
        st.dataframe(
            [
                {"table": r.name, "plan": r.summary(), "finding": f}
                for r in gold.rejected_gold
                for f in r.findings
            ],
            hide_index=True,
            alt="Gold tables rejected after two repairs, with their findings",
        )
    if gold.unanswered_questions:
        st.warning(f"Unanswered questions ({len(gold.unanswered_questions)}):")
        texts = {q.question_id: q.text for q in _objective_questions(gold, migration_id)}
        st.dataframe(
            [
                {"question": q.question_id, "text": texts.get(q.question_id, ""), "why": q.reason}
                for q in gold.unanswered_questions
            ],
            hide_index=True,
            alt="Objective questions no gold table answers, and why",
        )


def _gold_rows(gold: GoldDesign) -> list[dict]:
    return [
        {
            "table": t.name,
            "answers": ", ".join(t.serves_questions),
            "plan": t.summary(),
            "description": t.description,
        }
        for t in gold.gold
    ]


def _objective_questions(gold: GoldDesign, migration_id: str) -> tuple[KeyQuestion, ...]:
    try:
        return service.get_objective(migration_id, gold.objective_ref).key_questions
    except ServiceError:
        return ()


def _decide(decide: Callable[[], object], flash: str) -> None:
    try:
        decide()
    except ServiceError as error:
        st.error(str(error))
    else:
        st.session_state["design_flash"] = f"{flash}."
        st.rerun()


active = service.active_job(migration_id)
if active is not None and active.kind in DESIGN_JOBS:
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
    too_wide = _too_wide(_l2_batch())
    if st.button(
        "Design silver",
        key="design",
        type="primary",
        disabled=objective is None or running or too_wide,
    ):
        _start(partial(service.start_design_silver, migration_id))


@st.fragment(run_every=2)
def _poll(migration_id: str, job_id: str) -> None:
    """The running job's panel, refreshed every two seconds; the page around it stays on
    view (a finished design is never hidden while gold or checks run)."""
    job = service.get_job(migration_id, job_id)
    if not job.done:
        show_job(service, migration_id, job, key="design")
        return
    st.session_state.pop(job_key, None)
    if job.status == "succeeded":
        version = job.result["design_version"]
        if job.kind == "design_gold":
            st.session_state["design_flash"] = (
                f"Designed gold for v{version:03d}: {job.result['gold']} table(s), "
                f"{job.result['rejected']} rejected, {job.result['unanswered']} unanswered."
            )
        else:
            froze = "Checked" if job.kind == "check_design" else "Froze"
            outcome = job.result["checks"]
            coverage = job.result.get("coverage", "complete")
            if outcome == "passed" and coverage == "none":
                outcome = "not assessed (none could be measured; unverified)"
                st.session_state["design_flash_unverified"] = True
            elif coverage == "partial":
                outcome += " (some checks not assessed)"
            st.session_state["design_flash"] = (
                f"{froze} design v{version:03d}: data checks {outcome}."
            )
        st.session_state[version_key] = version  # show the new design, not the last pick
    st.rerun()


running = job_key in st.session_state
if running:
    _poll(migration_id, st.session_state[job_key])
elif (previous := last_job(service, migration_id, DESIGN_JOBS)) is not None:
    with st.expander("Last design job", icon=":material/history:"):
        show_job(service, migration_id, previous, key="design_last", history=True)


def _last_failure(migration_id: str, designs: list[DesignVersion]) -> Job | None:
    """The newest design job, if it failed after the newest design was frozen: shown until a
    design succeeds, so a failure that ended unwatched is still seen."""
    runs = [j for j in service.list_jobs(migration_id) if j.kind in DESIGN_JOBS and j.done]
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
_show(service.design_state(migration_id, version), migration_id)
