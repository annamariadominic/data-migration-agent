"""Review: approve, reject, approve-all-provisional, Save review and final approval (T22,
ADR-0017).

Every review action is appended to `approvals.jsonl` the moment it is taken, on the latest
spec version. The actions on that version that no later version has committed are
**pending**; applied in log order (a later action on a mapping wins), they give the preview
the review page shows. "Save review" commits them as one new spec version (`in_review`)
whose change log lists their approval ids: a rejected mapping never runs (its column is
null), the source leaves only it read become `excluded` with reason `rejected_in_review`, and
a gold table that read its column moves to `rejected_gold`.

Final approval is its own log entry and writes the `approved` version. The service refuses
it while a review action is unsaved, a mapping still needs review, a key or non-nullable
column has no executable mapping, or the spec fails validation: readiness on its pinned
batch, as if approved, and a package that compiles.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from dma.service import agent_spec
from dma.service.routing import QueueItem
from dma.spec.contract import ContractPath
from dma.spec.models import ChangeLogEntry, Mapping, MigrationSpec, Review
from dma.spec.review import ApprovalEntry


@dataclass(frozen=True)
class ReviewState:
    spec: MigrationSpec
    """The latest spec version, as saved."""
    pending: tuple[ApprovalEntry, ...]
    """Review actions on it that no spec version has committed yet, in log order."""
    preview: MigrationSpec
    """The latest version with the pending actions applied: what Save review would write."""
    queue: tuple[QueueItem, ...]
    """Every mapping in review-priority order."""
    final_approval_findings: tuple[str, ...]
    """Why final approval is refused now; empty when it would be given."""


def committed_ids(specs: Sequence[MigrationSpec]) -> set[str]:
    return {i for s in specs for entry in s.change_log for i in entry.approval_ids}


def pending(
    spec: MigrationSpec, log: Sequence[ApprovalEntry], committed: set[str]
) -> tuple[ApprovalEntry, ...]:
    return tuple(
        e
        for e in log
        if e.spec_version == spec.spec_version
        and e.action != "final_approval"
        and e.approval_id not in committed
    )


def apply(spec: MigrationSpec, entries: Sequence[ApprovalEntry]) -> tuple[Mapping, ...]:
    """The spec's mappings with `entries` applied in order. Approve-all-provisional approves
    only the mappings it lists that are still provisionally accepted when it applies."""
    by_id = {m.mapping_id: m for m in spec.mappings}
    for entry in entries:
        for mapping_id in entry.mapping_ids:
            mapping = by_id[mapping_id]
            if entry.action == "approve_all_provisional":
                if mapping.review.status != "provisionally_accepted":
                    continue
                status = "approved"
            elif entry.action == "approve":
                status = "approved"
            else:
                status = "rejected"
            by_id[mapping_id] = mapping.model_copy(
                update={"review": Review(status=status, reviewer=entry.who, note=entry.note)}
            )
    return tuple(by_id[m.mapping_id] for m in spec.mappings)


def saved_version(
    spec: MigrationSpec,
    entries: Sequence[ApprovalEntry],
    fields: Sequence[ContractPath],
    version: int,
    *,
    who: str,
) -> MigrationSpec:
    """The spec version Save review writes: the pending actions applied, rejected columns'
    leaves excluded and gold that read them rejected, with one change-log entry."""
    mappings = apply(spec, entries)
    design = agent_spec.reconcile_gold(spec.design, mappings)
    approved = sum(1 for m in mappings if m.review.status == "approved" and m not in spec.mappings)
    rejected = sum(1 for m in mappings if m.review.status == "rejected" and m not in spec.mappings)
    summary = (
        f"review of v{spec.spec_version:03d} saved by {who}: {len(entries)} action(s), "
        f"{approved} mapping(s) approved, {rejected} rejected"
    )
    saved = spec.model_copy(
        update={
            "spec_version": version,
            "parent_version": spec.spec_version,
            "status": "in_review",
            "design": design,
            "mappings": mappings,
            "source_dispositions": agent_spec.spec_dispositions(
                design, mappings, spec.source_dispositions, fields
            ),
            "change_log": (
                *spec.change_log,
                ChangeLogEntry(
                    spec_version=version,
                    summary=summary,
                    approval_ids=tuple(e.approval_id for e in entries),
                ),
            ),
        }
    )
    return MigrationSpec.from_json(saved.to_json())


def approval_findings(spec: MigrationSpec, unsaved: Sequence[ApprovalEntry]) -> list[str]:
    """The review preconditions of final approval; validation is checked by the service."""
    findings = []
    if spec.status == "approved":
        findings.append(f"spec v{spec.spec_version:03d} is already approved")
    if unsaved:
        findings.append(f"{len(unsaved)} review action(s) are not saved yet: Save review first")
    waiting = [m.mapping_id for m in spec.mappings if m.review.status == "needs_review"]
    if waiting:
        findings.append(f"{len(waiting)} mapping(s) with status needs review: {', '.join(waiting)}")
    findings += agent_spec.execution_blockers(spec)
    return findings


def approved_version(spec: MigrationSpec, entry: ApprovalEntry, version: int) -> MigrationSpec:
    approved = spec.model_copy(
        update={
            "spec_version": version,
            "parent_version": spec.spec_version,
            "status": "approved",
            "change_log": (
                *spec.change_log,
                ChangeLogEntry(
                    spec_version=version,
                    summary=f"final approval of v{spec.spec_version:03d} by {entry.who}",
                    approval_ids=(entry.approval_id,),
                ),
            ),
        }
    )
    return MigrationSpec.from_json(approved.to_json())
