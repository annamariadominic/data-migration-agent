"""Mappings & Review: L4 maps the checked design into an agent spec, as a job the page polls;
each spec version lists its mappings with their source paths, operator chain, confidence and
status, blocked ones with why (T18). The review (T22, ADR-0017) lists the latest version's
mappings in priority order with status, evidence score, coverage and mandatory-review reasons;
approve, reject and approve-all-provisional are logged at once and show as pending until "Save
review" commits them as one spec version; final approval shows its preconditions and is
refused while any fails. The latest run's ledger summary and quarantine counts sit beside it."""

from __future__ import annotations

from collections.abc import Callable
from typing import TypeVar

import streamlit as st

from dma.service import ServiceError, review
from dma.service.agent_spec import execution_blockers
from dma.spec.models import MigrationSpec
from dma.spec.review import ApprovalEntry
from dma.ui.common import get_service, pick_migration
from dma.ui.jobs import last_job, show_job

T = TypeVar("T")

service = get_service()

st.title("Mappings & Review")
for flash_key in ("mapping_flash", "review_flash"):
    if flash := st.session_state.pop(flash_key, None):
        st.success(flash)

migration_id = pick_migration(service, key="migration")
if migration_id is None:
    st.stop()
assert migration_id is not None

job_key = f"mapping_job:{migration_id}"
spec_key = f"mapping_spec:{migration_id}"
active = service.active_job(migration_id)
if active is not None and active.kind == "map_design":
    st.session_state[job_key] = active.job_id

try:
    design = service.design_state(migration_id)
except ServiceError:
    design = None

with st.container(border=True):
    st.subheader("Map the design (L4)")
    if design is None:
        st.caption("Design silver on the Design page first: L4 maps a checked design.")
    elif not design.ready:
        st.warning("L4 waits for the design: " + "; ".join(design.blocked))
    else:
        v = design.record.design_version
        status = design.validation.status if design.validation else "passed"
        st.caption(
            f"Maps design v{v:03d} (data checks {status}): one L4 call per entity, at most two "
            "repairs; a mapping still invalid after that is blocked. The result is the next "
            "spec version, a draft."
        )
    running = job_key in st.session_state
    if st.button(
        "Propose mappings",
        key="map_design",
        type="primary",
        disabled=design is None or not design.ready or running,
    ):
        try:
            job = service.start_map_design(migration_id)
        except ServiceError as error:
            st.error(str(error))
        else:
            st.session_state[job_key] = job.job_id
            st.rerun()

    @st.fragment(run_every=2)
    def _poll(migration_id: str, job_id: str) -> None:
        job = service.get_job(migration_id, job_id)
        if not job.done:
            show_job(service, migration_id, job, key="mapping")
            return
        st.session_state.pop(job_key, None)
        if job.status == "succeeded":
            r = job.result
            st.session_state["mapping_flash"] = (
                f"Saved spec v{r['spec_version']:03d}: {r['mappings']} mappings, "
                f"{r['blocked']} blocked, {r.get('execution_blockers', 0)} execution "
                "blocker(s)."
            )
            st.session_state[spec_key] = r["spec_version"]
        else:
            st.session_state["mapping_error"] = job.error or "no error recorded"
        st.rerun()

    if job_key in st.session_state:
        _poll(migration_id, st.session_state[job_key])
    elif (previous := last_job(service, migration_id, ("map_design",))) is not None:
        with st.expander("Last mapping job", icon=":material/history:"):
            show_job(service, migration_id, previous, key="mapping_last", history=True)

if error := st.session_state.pop("mapping_error", None):
    st.error("The last mapping attempt failed:")
    st.code(error, language=None)

specs = [s for s in reversed(service.list_specs(migration_id)) if s.origin == "agent"]
if not specs:
    st.caption("No agent spec yet.")
    st.stop()


def _chain(spec: MigrationSpec, mapping_id: str) -> str:
    mapping = next(m for m in spec.mappings if m.mapping_id == mapping_id)
    return " | ".join(c.op for c in mapping.transform) or "identity"


# LLM text (rationales, paths, notes) echoes source data: st.dataframe and st.text only.
def _show(spec: MigrationSpec) -> None:
    blocked = [m for m in spec.mappings if m.review.status == "blocked"]
    st.caption(
        f"spec v{spec.spec_version:03d} · {spec.status} · design v{spec.design.design_version:03d}"
        f" · objective v{spec.objective_ref or 0:03d} · {len(spec.mappings)} mappings, "
        f"{len(blocked)} blocked · {len(spec.rules)} generated rules"
    )
    validation = spec.design.validation
    if validation is not None and validation.status == "overridden":
        st.warning(
            f"The design failed its data checks; {validation.who or 'someone'} chose to proceed:"
        )
        st.text(validation.reason)
    if blocked:
        st.error(f"{len(blocked)} mapping(s) are blocked: they never run until fixed in review.")
        st.dataframe(
            [{"mapping": m.mapping_id, "target": m.target, "why": m.review.note} for m in blocked],
            hide_index=True,
        )
    blockers = execution_blockers(spec)
    if blockers:
        st.warning(
            f"Not ready to run: {len(blockers)} required column(s) have no mapping that could "
            "run. The generated package compiles, but these tables cannot be built until "
            "review fixes them."
        )
        st.dataframe([{"blocker": b} for b in blockers], hide_index=True)
    for entity in spec.design.entities:
        mine = [m for m in spec.mappings if m.target.split(".")[0] == entity.name]
        with st.expander(f"{entity.name}: {len(mine)} mappings", expanded=True):
            st.dataframe(
                [
                    {
                        "mapping": m.mapping_id,
                        "column": m.target.split(".")[1],
                        "source": ", ".join(str(p) for p in m.source_paths) or "-",
                        "transform": "-" if m.unsupported else _chain(spec, m.mapping_id),
                        "confidence": m.proposer_confidence or "",
                        "status": review.status_text(m).replace("_", " "),
                        "rationale": m.unsupported or m.rationale or "",
                    }
                    for m in mine
                ],
                hide_index=True,
            )
    st.subheader("Source dispositions")
    st.caption("Every source leaf no mapping reads, with why; it stays recoverable in bronze.")
    if spec.source_dispositions:
        st.dataframe(
            [
                {"path": str(d.path), "status": d.status, "reason": d.reason}
                for d in spec.source_dispositions
            ],
            hide_index=True,
        )
    else:
        st.caption("None: every source leaf is read by a mapping.")


version = st.selectbox(
    "Spec version",
    [s.spec_version for s in specs],
    key=spec_key,
    format_func=lambda v: f"v{v:03d}" + (" (latest)" if v == specs[0].spec_version else ""),
)
if version != specs[0].spec_version:
    st.info(
        f"Inspecting v{version:03d}, read-only. The review below acts on the latest version, "
        f"v{specs[0].spec_version:03d}."
    )
_show(next(s for s in specs if s.spec_version == version))


# --- review (T22) -----------------------------------------------------------------------------


def _latest_run(migration_id: str) -> None:
    runs = service.list_runs(migration_id)
    if not runs:
        st.caption("No run yet: the ledger and quarantine counts show after the first run.")
        return
    run = runs[0]
    report = service.get_report(migration_id, run.run_id)
    st.caption(f"Latest run {run.run_id} (spec v{run.spec_version or 0:03d}, {run.status or '-'})")
    if report is None:
        st.caption("It wrote no report.")
        return
    ledger = report.ledger
    if ledger is not None and ledger.status == "written":
        outcomes = ", ".join(f"{k} {v:,}" for k, v in ledger.outcomes.items())
        st.caption(f"disposition ledger: {ledger.row_count or 0:,} rows ({outcomes})")
    elif ledger is not None and ledger.status == "failed":
        st.error(f"The disposition ledger could not be written: {ledger.reason}")
    rows = [
        {
            "table": name,
            "quarantined": t.quarantined or 0,
            "reasons": ", ".join(
                f"{k} {v:,}" for k, v in (t.quarantine.reasons if t.quarantine else {}).items()
            ),
        }
        for name, t in report.tables.items()
        if t.layer == "silver"
    ]
    if rows:
        st.dataframe(rows, hide_index=True)


def _submit(call: Callable[[], T], flash: Callable[[T], str]) -> None:
    """Run a review call; flash what it did, or show why the service refused it."""
    try:
        result = call()
    except ServiceError as error:  # refused, stale, or a conflicting writer
        st.session_state["review_error"] = str(error)
    else:
        st.session_state["review_flash"] = flash(result)
    st.rerun()


def _logged(entry: ApprovalEntry) -> str:
    return (
        f"{entry.approval_id}: {entry.action.replace('_', ' ')} "
        f"{', '.join(entry.mapping_ids)} (pending until Save review)."
    )


def _saved(saved: MigrationSpec) -> str:
    st.session_state.pop(spec_key, None)
    ids = ", ".join(saved.change_log[-1].approval_ids)
    return f"Saved the review as spec v{saved.spec_version:03d} ({ids})."


def _approved(approved: MigrationSpec) -> str:
    st.session_state.pop(spec_key, None)
    (entry,) = approved.change_log[-1].approval_ids
    return f"Spec v{approved.spec_version:03d} approved ({entry}): it can run."


st.header("Review")
reviewed: str = migration_id  # narrowed once for the callbacks below
try:
    state = service.review_state(migration_id)
except ServiceError as error:
    st.error(str(error))
    st.stop()
if error := st.session_state.pop("review_error", None):
    st.error(error)
_latest_run(migration_id)

latest, preview = state.spec, state.preview
# The revision the reviewer saw is the one the previous render showed: a click reruns the
# page, which reads the state afresh, so acting on that would accept whatever changed since.
seen_key = f"review_seen:{migration_id}"
seen: str = st.session_state.get(seen_key, state.revision)
scope = f"{migration_id}:v{latest.spec_version}"  # widget state never leaks across them
if latest.status == "approved":
    st.success(f"Spec v{latest.spec_version:03d} has final approval: it can run.")
    st.stop()

by_id = {m.mapping_id: m for m in preview.mappings}
group_label = {
    "blocked": "blocked",
    "mandatory": "mandatory review",
    "score": "by score",
    "decided": "decided",
}
st.caption(
    f"spec v{latest.spec_version:03d} ({latest.status}), with pending actions applied. Order: "
    "blocked, then mandatory review by criticality, then (100 - score) x impact."
)


def _queue_row(item) -> dict:
    m = by_id[item.mapping_id]
    evidence = m.evidence
    reasons = sorted(m.mandatory_review, key=lambda r: r.condition)
    return {
        "mapping": m.mapping_id,
        "target": m.target,
        "status": review.status_text(m).replace("_", " "),
        "score": None if evidence is None else evidence.score,
        "target quality": review.target_quality_text(m),
        "evidence": m.coverage_text,
        "missing": "" if evidence is None else ", ".join(evidence.missing),
        "mandatory review": "; ".join(str(r) for r in reasons),
        "refinement": m.refinement or "",
        "queue": group_label[item.group],
    }


# LLM text (reasons, refinements) echoes source data: st.dataframe only.
st.dataframe([_queue_row(item) for item in state.queue], hide_index=True)

deferred = service.deferred_checks(reviewed, state.preview)
if deferred:
    open_ = [d for d in deferred if d.status != "resolved" and d.acknowledged is None]
    title = f"Deferred design checks ({len(deferred)}, {len(open_)} not resolved or acknowledged)"
    with st.expander(title, expanded=bool(open_)):
        st.caption(
            "Checks the design left to mapping time. Only a chain that parses the embedded "
            "string resolves one; identity never does. Final approval waits for the rest to "
            "be acknowledged (accept target quality, reject, or the design's accept_raw)."
        )
        st.dataframe(
            [
                {
                    "column": d.column,
                    "check": d.check,
                    "status": d.status,
                    "acknowledged": d.acknowledged or "",
                    "detail": d.detail,
                }
                for d in deferred
            ],
            hide_index=True,
        )

with st.expander("Inspect a mapping's evidence (read-only)"):
    inspected = st.selectbox(
        "Mapping",
        [item.mapping_id for item in state.queue],
        key=f"review_inspect:{scope}",
        format_func=lambda i: f"{i} {by_id[i].target}",
    )
    if inspected is not None:
        st.text("\n".join(review.evidence_lines(by_id[inspected])))

with st.container(border=True):
    st.subheader("Review actions")
    who = st.text_input("Reviewer", value="user", key="review_who")
    ids = st.multiselect(
        "Mappings",
        [item.mapping_id for item in state.queue],
        key=f"review_ids:{scope}",
        format_func=lambda i: f"{i} {by_id[i].target}",
    )
    note = st.text_input("Note (optional)", key=f"review_note:{scope}")
    left, middle, right = st.columns(3)
    if left.button("Approve", key="review_approve", disabled=not ids):
        _submit(
            lambda: service.approve_mappings(
                reviewed, ids, who=who, note=note or None, expected=seen
            ),
            _logged,
        )
    if middle.button("Reject", key="review_reject", disabled=not ids):
        _submit(
            lambda: service.reject_mappings(
                reviewed, ids, who=who, note=note or None, expected=seen
            ),
            _logged,
        )
    if right.button("Approve all provisional", key="review_approve_provisional"):
        _submit(
            lambda: service.approve_all_provisional(
                reviewed, who=who, note=note or None, expected=seen
            ),
            _logged,
        )

    st.caption(
        "Approve skips mappings whose target quality is not clean. To approve those, select "
        "them and accept their target quality with a justification: it is recorded."
    )
    justification = st.text_input(
        "Justification for accepting target quality", key=f"review_justification:{scope}"
    )
    if st.button(
        "Accept target quality",
        key="review_accept_representation",
        disabled=not ids or not justification.strip(),
    ):
        _submit(
            lambda: service.accept_representation(
                reviewed, ids, who=who, justification=justification, expected=seen
            ),
            _logged,
        )

    st.markdown("**Pending actions**")
    if state.pending:
        st.dataframe(
            [
                {
                    "approval": e.approval_id,
                    "action": e.action,
                    "mappings": ", ".join(e.mapping_ids),
                    "who": e.who,
                    "note": e.note or "",
                }
                for e in state.pending
            ],
            hide_index=True,
        )
    else:
        st.caption("None: every action so far is saved in a spec version.")
    if st.button("Save review", key="save_review", type="primary", disabled=not state.pending):
        _submit(lambda: service.save_review(reviewed, who=who, expected=seen), _saved)

with st.container(border=True):
    st.subheader("Final approval")
    st.caption(
        "Only an approved spec executes. Refused while a review action is unsaved, a mapping "
        "needs review, a mapping's target-quality issues are unacknowledged, a key or "
        "non-nullable column has no executable mapping, or the spec fails validation."
    )
    findings = state.final_approval_findings
    if findings:
        st.warning(f"Final approval is refused ({len(findings)} precondition(s) fail):")
        st.dataframe([{"precondition": f} for f in findings], hide_index=True)
    else:
        st.info("Every precondition holds.")
    if st.button("Approve spec", key="approve_spec", disabled=bool(findings)):
        _submit(lambda: service.approve_spec(reviewed, who=who, expected=seen), _approved)

st.session_state[seen_key] = state.revision  # what this render showed
