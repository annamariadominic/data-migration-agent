"""Mappings & Review: L4 maps the checked design into an agent spec, as a job the page polls;
each spec version lists its mappings with their source paths, operator chain, confidence and
status, blocked ones with why (T18). The review (T22, ADR-0017) lists the latest version's
mappings in priority order with status, evidence score, coverage and mandatory-review reasons;
approve, reject and approve-all-provisional are logged at once and show as pending until "Save
review" commits them as one spec version; final approval shows its preconditions and is
refused while any fails. The latest run's ledger summary and quarantine counts sit beside it."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from typing import TypeVar, cast

import streamlit as st

from dma.service import ServiceError, review
from dma.service import review_guide as guide
from dma.service.agent_spec import execution_blockers
from dma.spec.models import Mapping, MigrationSpec
from dma.spec.review import ApprovalEntry
from dma.ui import evidence_card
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
            alt="Blocked mappings, the column each targets and why it is blocked",
        )
    blockers = execution_blockers(spec)
    if blockers:
        st.warning(
            f"Not ready to run: {len(blockers)} required column(s) have no mapping that could "
            "run. The generated package compiles, but these tables cannot be built until "
            "review fixes them."
        )
        st.dataframe(
            [{"blocker": b} for b in blockers],
            hide_index=True,
            alt="Execution blockers that keep tables from being built",
        )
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
                alt="This entity's mappings with their status and evidence",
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
            alt="Source fields no mapping reads, with why each is left in bronze",
        )
    else:
        st.caption("None: every source leaf is read by a mapping.")


review_tab, spec_tab = st.tabs(
    [":material/fact_check: Review", ":material/description: Spec versions"]
)

# The spec explorer is written first: the review below reads the same latest version.
with spec_tab:
    version = st.selectbox(
        "Spec version",
        [s.spec_version for s in specs],
        key=spec_key,
        format_func=lambda v: f"v{v:03d}" + (" (latest)" if v == specs[0].spec_version else ""),
    )
    if version != specs[0].spec_version:
        st.info(
            f"Inspecting v{version:03d}, read-only. The review acts on the latest version, "
            f"v{specs[0].spec_version:03d}."
        )
    _show(next(s for s in specs if s.spec_version == version))


# --- review (T22, ADR-0017, ADR-0025) ---------------------------------------------------------


def _score(m: Mapping) -> int | None:
    return m.evidence.score if m.evidence is not None else None


def _missing(m: Mapping) -> str:
    return ", ".join(m.evidence.missing) if m.evidence is not None else ""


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
        st.dataframe(rows, hide_index=True, alt="The latest run's rows per table and layer")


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


with review_tab:
    reviewed: str = migration_id  # narrowed once for the callbacks below
    try:
        state = service.review_state(migration_id)
    except ServiceError as error:
        st.error(str(error))
        st.stop()
    if error := st.session_state.pop("review_error", None):
        st.error(error)

    latest, preview = state.spec, state.preview
    # The revision the reviewer saw is the one the previous render showed: a click reruns the
    # page, which reads the state afresh, so acting on that would accept whatever changed since.
    seen_key = f"review_seen:{migration_id}"
    seen: str = st.session_state.get(seen_key, state.revision)
    scope = f"{migration_id}:v{latest.spec_version}"  # widget state never leaks across them
    if latest.status == "approved":
        st.success(f"Spec v{latest.spec_version:03d} has final approval: it can run.")
        with st.expander("Latest run", icon=":material/play_circle:"):
            _latest_run(migration_id)
        st.stop()

    by_id = {m.mapping_id: m for m in preview.mappings}
    deferred = service.deferred_checks(reviewed, preview)
    order = [item.mapping_id for item in state.queue]
    placed = {p.mapping_id: p for p in guide.placements(preview, deferred, order)}
    piles: dict[guide.Category, list[str]] = {c: [] for c in guide.CATEGORIES}
    for mapping_id in order:
        piles[placed[mapping_id].category].append(mapping_id)
    open_deferred = guide.unresolved_deferred(deferred)
    resolved = sum(1 for d in deferred if d.status == "resolved" or d.acknowledged)

    st.subheader(f"Review spec v{latest.spec_version:03d}")
    st.caption(
        f"{len(preview.mappings)} mappings · {len(piles['blocked'])} blocked · "
        f"{resolved} of {len(deferred)} deferred checks resolved or acknowledged · "
        f"{len(state.pending)} unsaved action(s) · status {latest.status.replace('_', ' ')}"
    )
    tiles: tuple[guide.Category, ...] = ("bulk", "individual", "quality", "blocked")
    for column, category in zip(st.columns(4), tiles, strict=True):
        with column:
            st.metric(
                guide.CATEGORY_TITLES[category],
                len(piles[category]),
                help=guide.CATEGORY_HELP[category],
                border=True,
                height="stretch",
            )
    if piles["decided"]:
        st.caption(f"{len(piles['decided'])} mapping(s) already decided in this review.")

    attention = [i for i in order if placed[i].category in ("individual", "quality", "blocked")]
    if attention:
        st.markdown("**Requires your attention**")
        st.dataframe(
            [
                {
                    "mapping": i,
                    "target": by_id[i].target,
                    "pile": guide.CATEGORY_TITLES[placed[i].category],
                    "score": _score(by_id[i]),
                    "why": "; ".join(placed[i].reasons),
                }
                for i in attention
            ],
            hide_index=True,
            key=f"attention:{scope}",
            column_config={
                "score": st.column_config.ProgressColumn(
                    "score", min_value=0, max_value=100, format="%d"
                )
            },
            alt="Mappings that need your attention, with their pile and why",
        )

    # --- inspect and decide one mapping ---------------------------------------------------
    with st.container(border=True):
        st.markdown("**Inspect and decide**")
        inspect_key = f"review_inspect:{scope}"
        if inspect_key not in st.session_state and order:
            st.session_state[inspect_key] = (attention or order)[0]
        who = st.text_input("Reviewer", value="user", key="review_who")
        inspected = st.selectbox(
            "Mapping",
            order,
            key=inspect_key,
            format_func=lambda i: (
                f"{i} {by_id[i].target} · {guide.CATEGORY_TITLES[placed[i].category]}"
            ),
        )
        if inspected is not None:
            m = by_id[inspected]
            placement = placed[inspected]
            evidence_card.show_card(
                m,
                placement,
                deferred_detail=[
                    f"{d.check.replace('_', ' ')} on {d.column}: {d.detail}"
                    for d in open_deferred.get(inspected, [])
                ],
            )
            st.divider()
            one = [inspected]
            if placement.category == "quality":
                st.markdown("**Required justification**")
                justification_key = f"card_justification:{scope}:{inspected}"
                if justification_key not in st.session_state:
                    st.session_state[justification_key] = guide.suggested_justification(m, deferred)
                text = st.text_area(
                    "Justification (recorded with the approval)",
                    key=justification_key,
                    height=120,
                )
                st.caption(
                    "Drafted from the recorded evidence only. Edit it to say what you checked: "
                    "it is recorded under your name."
                )
                with st.container(horizontal=True):
                    if st.button(
                        "Accept with justification",
                        key="card_accept",
                        type="primary",
                        icon=":material/verified:",
                        disabled=not text.strip(),
                    ):
                        _submit(
                            lambda: service.accept_representation(
                                reviewed, one, who=who, justification=text, expected=seen
                            ),
                            _logged,
                        )
                    if st.button("Reject mapping", key="card_reject", icon=":material/block:"):
                        _submit(
                            lambda: service.reject_mappings(
                                reviewed, one, who=who, note=None, expected=seen
                            ),
                            _logged,
                        )
            else:
                card_note = st.text_input(
                    "Approval note (optional)",
                    key=f"card_note:{scope}:{inspected}",
                    help="Recorded with the action if given; never required.",
                )
                with st.container(horizontal=True):
                    if placement.category != "blocked" and st.button(
                        "Approve",
                        key="card_approve",
                        type="primary",
                        icon=":material/check:",
                        disabled=placement.category == "decided" and m.review.status == "approved",
                    ):
                        _submit(
                            lambda: service.approve_mappings(
                                reviewed, one, who=who, note=card_note or None, expected=seen
                            ),
                            _logged,
                        )
                    if st.button("Reject", key="card_reject", icon=":material/block:"):
                        _submit(
                            lambda: service.reject_mappings(
                                reviewed, one, who=who, note=card_note or None, expected=seen
                            ),
                            _logged,
                        )
                if placement.category == "blocked":
                    st.caption("Spec validity blocks it: no approval makes it run.")

    # --- filtered bulk selection ----------------------------------------------------------
    with st.container(border=True):
        st.markdown("**Bulk actions**")
        counts = {c: len(piles[c]) for c in guide.CATEGORIES}
        nonempty = [c for c in guide.CATEGORIES if counts[c]]
        default_pile = cast("guide.Category", nonempty[0] if nonempty else "decided")
        pile = cast(
            "guide.Category",
            st.segmented_control(
                "Pile",
                list(guide.CATEGORIES),
                default=default_pile,
                key=f"review_pile:{scope}",
                format_func=lambda c: f"{guide.CATEGORY_TITLES[c]} ({counts[c]})",
            )
            or default_pile,
        )
        st.caption(guide.CATEGORY_HELP[pile])
        entities = sorted({by_id[i].target.split(".")[0] for i in order})
        with st.container(horizontal=True, vertical_alignment="bottom"):
            picked_entities = st.multiselect(
                "Entities", entities, key=f"review_entities:{scope}", placeholder="All entities"
            )
            search = st.text_input(
                "Column contains", key=f"review_search:{scope}", placeholder="Any column"
            )
        shown = [
            i
            for i in piles[pile]
            if (not picked_entities or by_id[i].target.split(".")[0] in picked_entities)
            and search.strip().lower() in by_id[i].target.split(".")[1].lower()
        ]
        st.dataframe(
            [
                {
                    "mapping": i,
                    "target": by_id[i].target,
                    "transform": evidence_card.chain_text(by_id[i]),
                    "score": _score(by_id[i]),
                    "target quality": review.target_quality_text(by_id[i]),
                    "status": review.status_text(by_id[i]).replace("_", " "),
                    "why": "; ".join(placed[i].reasons),
                }
                for i in shown
            ],
            hide_index=True,
            key=f"pile_table:{scope}",
            column_config={
                "score": st.column_config.ProgressColumn(
                    "score", min_value=0, max_value=100, format="%d"
                )
            },
            alt="Mappings in the chosen pile matching the filters; select rows to act on",
        )
        ids_key = f"review_ids:{scope}"

        def _select(ids: list[str]) -> None:
            st.session_state[ids_key] = ids

        with st.container(horizontal=True):
            st.button(
                f"Select the {len(shown)} shown",
                key="review_select_shown",
                on_click=_select,
                args=(shown,),
                disabled=not shown,
                icon=":material/select_all:",
            )
            st.button(
                "Clear selection",
                key="review_clear",
                on_click=_select,
                args=([],),
                icon=":material/deselect:",
            )
        ids = st.multiselect(
            "Selected mappings",
            order,
            key=ids_key,
            format_func=lambda i: f"{i} {by_id[i].target}",
        )
        needs_reason = [i for i in ids if placed[i].category == "quality"]
        note = st.text_input(
            "Approval note (optional)",
            key=f"review_note:{scope}",
            help="Recorded with approve or reject if given; never required.",
        )
        with st.container(horizontal=True):
            if st.button(
                f"Approve {len(ids)} selected" if ids else "Approve",
                key="review_approve",
                type="primary",
                disabled=not ids,
            ):
                _submit(
                    lambda: service.approve_mappings(
                        reviewed, ids, who=who, note=note or None, expected=seen
                    ),
                    _logged,
                )
            if st.button(
                f"Reject {len(ids)} selected" if ids else "Reject",
                key="review_reject",
                disabled=not ids,
            ):
                _submit(
                    lambda: service.reject_mappings(
                        reviewed, ids, who=who, note=note or None, expected=seen
                    ),
                    _logged,
                )
            if st.button("Approve all provisional", key="review_approve_provisional"):
                _submit(
                    lambda: service.approve_all_provisional(
                        reviewed, who=who, note=note or None, expected=seen
                    ),
                    _logged,
                )
        if needs_reason:
            st.warning(
                f"{len(needs_reason)} selected mapping(s) are quality exceptions: Approve skips "
                "them. Accept them below with a justification, or reject them.",
                icon=":material/priority_high:",
            )
        st.markdown("**Accept target quality with a justification**")
        justification = st.text_area(
            "Required justification (recorded with each mapping it accepts)",
            key=f"review_justification:{scope}",
            height=90,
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

    # --- pending actions and Save review --------------------------------------------------
    with st.container(border=True):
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
                alt="Review actions waiting to be saved",
            )
        else:
            st.caption("None: every action so far is saved in a spec version.")
        if st.button("Save review", key="save_review", type="primary", disabled=not state.pending):
            _submit(lambda: service.save_review(reviewed, who=who, expected=seen), _saved)

    # --- final approval ---------------------------------------------------------------------
    with st.container(border=True):
        st.markdown("**Final approval**")
        st.caption(
            "Only an approved spec executes. Refused while a review action is unsaved, a "
            "mapping needs review, target-quality issues or deferred checks are "
            "unacknowledged, a key or non-nullable column has no executable mapping, or the "
            "spec fails validation."
        )
        findings = state.final_approval_findings
        if findings:
            groups = guide.group_blockers(findings, preview)
            st.warning(
                f"Final approval is refused: {len(findings)} precondition(s) fail, from "
                f"{len(groups)} root cause(s)."
            )
            for group in groups:
                with st.container(border=True):
                    st.markdown(f"**{group.title}** · {len(group.findings)} finding(s)")
                    st.caption(group.action)
                    if group.mapping_ids:
                        by_pile = Counter(
                            placed[i].category for i in group.mapping_ids if i in placed
                        )
                        st.text(
                            f"{len(group.mapping_ids)} mapping(s): "
                            + " · ".join(
                                f"{by_pile[c]} {guide.CATEGORY_TITLES[c].lower()}"
                                for c in guide.CATEGORIES
                                if by_pile[c]
                            )
                        )
                        with st.expander("Mapping ids"):
                            st.text(", ".join(group.mapping_ids))
                    elif group.findings:
                        st.text("\n".join(group.findings))
                    if group.consequences:
                        with st.expander(
                            f"Resolving this also clears {len(group.consequences)} downstream "
                            "finding(s)"
                        ):
                            st.text("\n".join(group.consequences))
            with st.expander(f"Every precondition ({len(findings)})"):
                st.dataframe(
                    [{"precondition": f} for f in findings],
                    hide_index=True,
                    alt="Every precondition final approval checks, with its finding",
                )
        else:
            st.info("Every precondition holds.")
        if st.button("Approve spec", key="approve_spec", disabled=bool(findings)):
            _submit(lambda: service.approve_spec(reviewed, who=who, expected=seen), _approved)

    # --- reference: the full queue, deferred checks and the latest run ----------------------
    with st.expander("Full review queue (priority order)"):
        group_label = {
            "blocked": "blocked",
            "mandatory": "mandatory review",
            "score": "by score",
            "decided": "decided",
        }
        st.caption(
            "Order: blocked, then mandatory review by criticality, then (100 - score) x impact."
        )
        st.dataframe(
            [
                {
                    "mapping": item.mapping_id,
                    "target": by_id[item.mapping_id].target,
                    "status": review.status_text(by_id[item.mapping_id]).replace("_", " "),
                    "score": _score(by_id[item.mapping_id]),
                    "target quality": review.target_quality_text(by_id[item.mapping_id]),
                    "evidence": by_id[item.mapping_id].coverage_text,
                    "missing": _missing(by_id[item.mapping_id]),
                    "mandatory review": "; ".join(
                        str(r)
                        for r in sorted(
                            by_id[item.mapping_id].mandatory_review, key=lambda r: r.condition
                        )
                    ),
                    "refinement": by_id[item.mapping_id].refinement or "",
                    "queue": group_label[item.group],
                }
                for item in state.queue
            ],
            hide_index=True,
            alt="The review queue in priority order, with each mapping's status and score",
        )
    if deferred:
        title = (
            f"Deferred design checks ({len(deferred)}, "
            f"{len(deferred) - resolved} not resolved or acknowledged)"
        )
        with st.expander(title):
            st.caption(
                "Checks the design left to mapping time. Only a chain that parses the embedded "
                "string resolves one; identity never does. Final approval waits for the rest "
                "to be acknowledged (accept target quality, reject, or the design's accept_raw)."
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
                alt="Deferred design checks awaiting a decision at mapping time",
            )
    with st.expander("Latest run", icon=":material/play_circle:", expanded=True):
        _latest_run(migration_id)

st.session_state[seen_key] = state.revision  # what this render showed
