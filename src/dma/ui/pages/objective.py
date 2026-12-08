"""Objective: L1 frames the objective (three candidates when there is none), the user edits
and confirms it as an immutable version (ADR-0017)."""

from __future__ import annotations

import streamlit as st

from dma.service import ServiceError
from dma.spec.objective import Framing, MigrationObjective, ObjectiveDraft
from dma.ui.common import get_service, pick_migration

service = get_service()

st.title("Objective")
if flash := st.session_state.pop("objective_flash", None):
    st.success(flash)

migration_id = pick_migration(service, key="migration")
if migration_id is None:
    st.stop()
migration = service.get_migration(migration_id)


def _badge(framing: Framing | None) -> None:
    if framing is None:
        st.badge("Written by hand", color="gray")
    elif framing.source == "live":
        st.badge("Live", icon=":material/bolt:", color="green")
    else:
        st.badge("Replayed", icon=":material/replay:", color="blue")


def _lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


# LLM text is shown with st.text and in tables, never as Markdown: it echoes source data.
def _show_confirmed(objective: MigrationObjective) -> None:
    st.subheader(f"Confirmed objective v{objective.objective_version:03d}")
    _badge(objective.framing)
    marks = ["inferred by L1" if objective.inferred else "from your text"]
    marks += ["edited before confirming"] if objective.edited else []
    st.caption(
        f"{', '.join(marks)} · confirmed {objective.confirmed_at:%Y-%m-%d %H:%M} UTC"
        f" by {objective.confirmed_by}"
    )
    st.text(objective.statement)
    st.table([{"id": q.question_id, "key question": q.text} for q in objective.key_questions])
    if objective.critical_fields:
        st.table(
            [{"critical field": str(f.path), "reason": f.reason} for f in objective.critical_fields]
        )
    st.caption("Keys and foreign keys are always critical, listed or not.")
    st.table([{"assumption": a} for a in objective.assumptions] or [{"assumption": "none"}])


with st.container(border=True):
    try:
        confirmed = service.get_objective(migration_id)
    except ServiceError:
        st.caption("No objective confirmed yet. Frame one below and confirm it.")
    else:
        _show_confirmed(confirmed)

batches = sorted(service.list_batches(migration_id), key=lambda b: b.created_at, reverse=True)
if not batches:
    st.caption("This migration has no batches yet. L1 frames the objective from a profile.")
    st.stop()
by_id = {b.batch_id: b for b in batches}
batch_id = st.selectbox(
    "Batch to profile",
    list(by_id),
    key="batch",
    format_func=lambda i: f"{i} · {', '.join(f.path for f in by_id[i].files)}",
)

st.subheader("Frame the objective")
text = st.text_area(
    "Objective text",
    value=migration.objective_text or "",
    key=f"objective_text_{migration_id}",
    help="Leave empty and L1 proposes three candidates to pick from.",
)
drafts_key = f"objective_drafts:{migration_id}:{batch_id}"
generation_key = f"{drafts_key}:generation"
if st.button("Frame objective", key="frame", type="primary"):
    try:
        with st.spinner("Framing the objective (L1)..."):
            st.session_state[drafts_key] = service.frame_objective(migration_id, batch_id, text)
        # New editor widgets for every framing, so edits to the last proposal never carry over.
        st.session_state[generation_key] = st.session_state.get(generation_key, 0) + 1
    except ServiceError as error:
        st.session_state.pop(drafts_key, None)
        st.error(str(error))

drafts: tuple[ObjectiveDraft, ...] = st.session_state.get(drafts_key) or ()
if not drafts:
    st.stop()

index = 0
if len(drafts) > 1:
    index = st.radio(  # plain labels: radio labels render Markdown, and LLM text echoes data
        "Candidates",
        list(range(len(drafts))),
        key="candidate",
        format_func=lambda i: f"Candidate {i + 1}",
        horizontal=True,
    )
chosen = drafts[index]
_badge(chosen.framing)
if chosen.framing is not None and chosen.framing.repairs:
    st.caption(f"L1 needed {chosen.framing.repairs} repair(s) to meet the rules.")
editor = f"{drafts_key}:{st.session_state.get(generation_key, 0)}:{index}"

paths = [p.path for p in service.get_profile(migration_id, batch_id).paths]
proposed = [str(f.path) for f in chosen.critical_fields]
statement = st.text_area("Statement", value=chosen.statement, key=f"statement:{editor}")
use_cases = st.text_area(
    "Use cases (one per line)", value="\n".join(chosen.use_cases), key=f"use_cases:{editor}"
)
questions = st.text_area(
    "Key questions (one per line; numbered q-001, q-002, ... on confirmation)",
    value="\n".join(chosen.key_questions),
    key=f"questions:{editor}",
)
critical = st.multiselect(
    "Critical fields (keys and foreign keys are always critical)",
    sorted(set(paths) | set(proposed)),
    default=proposed,
    key=f"critical_fields:{editor}",
)
assumptions = st.text_area(
    "Assumptions (one per line)", value="\n".join(chosen.assumptions), key=f"assumptions:{editor}"
)

if st.button("Confirm objective", key="confirm"):
    reasons = {str(f.path): f.reason for f in chosen.critical_fields}
    try:
        draft = ObjectiveDraft.model_validate(
            chosen.model_dump(mode="json")
            | {
                "statement": statement,
                "use_cases": _lines(use_cases),
                "key_questions": _lines(questions),
                "critical_fields": [
                    {"path": p, "reason": reasons.get(p, "chosen by the reviewer")}
                    for p in critical
                ],
                "assumptions": _lines(assumptions),
            }
        )
        objective = service.confirm_objective(migration_id, draft, edited=draft != chosen)
    except ValueError as error:  # pydantic ValidationError: the edits do not validate
        st.error(f"The objective is not valid: {error}")
    except ServiceError as error:
        st.error(str(error))
    else:
        del st.session_state[drafts_key]
        st.session_state["objective_flash"] = (
            f"Confirmed objective v{objective.objective_version:03d}."
        )
        st.rerun()
