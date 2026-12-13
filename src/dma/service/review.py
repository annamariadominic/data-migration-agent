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

import re
from collections.abc import Sequence
from dataclasses import dataclass

from dma.service import agent_spec
from dma.service.routing import QueueItem
from dma.spec.contract import ContractPath
from dma.spec.models import ChangeLogEntry, Mapping, MigrationSpec, Review, TargetDesign
from dma.spec.review import ApprovalEntry


def revision(spec: MigrationSpec, unsaved: Sequence[ApprovalEntry]) -> str:
    """What a reviewer looked at: the spec version and how many review actions were pending
    on it (they only grow until a save makes a new version), as `<version>.<pending>`."""
    return f"{spec.spec_version}.{len(unsaved)}"


def parse_revision(text: str) -> tuple[int, int]:
    match = _REVISION.fullmatch(text.strip())
    if match is None:
        raise ValueError(f"{text!r} is not a review revision such as 3.0")
    return int(match[1]), int(match[2])


_REVISION = re.compile(r"(\d+)\.(\d+)")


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

    @property
    def revision(self) -> str:
        """Pass it back with a review action, Save review or final approval: an operation on
        a state the reviewer did not see is refused."""
        return revision(self.spec, self.pending)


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


def flagged(m: Mapping) -> bool:
    """Whether the mapping's target quality needs an explicit acknowledgement before it is
    approved (ADR-0025): measured `issues` or `not_assessed`, unless the design decision
    accepted the column raw. Mappings with no evidence, or evidence from before ADR-0025,
    have no target-quality reading and are not flagged."""
    quality = m.evidence.representation if m.evidence is not None else None
    if quality is None or quality.level == "clean":
        return False
    return not (quality.level == "issues" and quality.accepted is not None)


def unacknowledged(m: Mapping) -> bool:
    """An approved or provisionally accepted mapping whose target-quality issues nobody
    acknowledged, through the design's accept_raw or accept_representation."""
    quality = m.evidence.representation if m.evidence is not None else None
    return (
        m.review.status in ("approved", "provisionally_accepted", "edited")
        and quality is not None
        and quality.level == "issues"
        and quality.accepted is None
        and m.review.representation_accepted is None
    )


def apply(spec: MigrationSpec, entries: Sequence[ApprovalEntry]) -> tuple[Mapping, ...]:
    """The spec's mappings with `entries` applied in order. Approve-all-provisional approves
    only the mappings it lists that are still provisionally accepted when it applies; a plain
    approval skips a mapping whose target quality is flagged (accept_representation approves
    those, with a justification); no approval applies to a mapping spec validity blocked."""
    by_id = {m.mapping_id: m for m in spec.mappings}
    for entry in entries:
        for mapping_id in entry.mapping_ids:
            mapping = by_id[mapping_id]
            if entry.action != "reject" and mapping.invalid is not None:
                continue  # spec validity blocks it: no review action makes it executable
            accepted = None
            if entry.action == "approve_all_provisional":
                if mapping.review.status != "provisionally_accepted" or flagged(mapping):
                    continue
                status = "approved"
            elif entry.action == "approve":
                if flagged(mapping):
                    continue
                status = "approved"
            elif entry.action == "accept_representation":
                status, accepted = "approved", entry.note
            else:
                status = "rejected"
            review = Review(
                status=status,
                reviewer=entry.who,
                note=entry.note,
                representation_accepted=accepted,
            )
            by_id[mapping_id] = mapping.model_copy(update={"review": review})
    return tuple(by_id[m.mapping_id] for m in spec.mappings)


def mapped_design(specs: Sequence[MigrationSpec], spec: MigrationSpec) -> TargetDesign:
    """The design `spec` descends from as mapping wrote it: its gold as L3 gave it, less only
    what L4 could not map. Found up the parent chain: the first version no review wrote (it
    has no change-log entry of its own)."""
    by_version = {s.spec_version: s for s in specs}
    current = spec
    while any(e.spec_version == current.spec_version for e in current.change_log):
        parent = by_version.get(current.parent_version or 0)
        if parent is None:
            break
        current = parent
    return current.design


def saved_version(
    spec: MigrationSpec,
    entries: Sequence[ApprovalEntry],
    fields: Sequence[ContractPath],
    version: int,
    *,
    who: str,
    base: TargetDesign,
) -> MigrationSpec:
    """The spec version Save review writes: the pending actions applied, rejected columns'
    leaves excluded and gold reconciled again from the `base` design mapping wrote (a mapping
    approved after an earlier rejection brings back the gold that read it), with one
    change-log entry."""
    mappings = apply(spec, entries)
    design = agent_spec.reconcile_gold(
        spec.design.model_copy(
            update={
                "gold": base.gold,
                "rejected_gold": base.rejected_gold,
                "unanswered_questions": base.unanswered_questions,
            }
        ),
        mappings,
    )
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


def approval_findings(
    spec: MigrationSpec, unsaved: Sequence[ApprovalEntry], mode: str
) -> list[str]:
    """The review preconditions of final approval; validation is checked by the service. In
    strict mode a mapping only provisionally accepted (routed in assisted mode, before the
    mode changed) still needs a person's approval: a stale status never bypasses it."""
    findings = []
    if spec.status == "approved":
        findings.append(f"spec v{spec.spec_version:03d} is already approved")
    if unsaved:
        findings.append(f"{len(unsaved)} review action(s) are not saved yet: Save review first")
    waiting = [m.mapping_id for m in spec.mappings if m.review.status == "needs_review"]
    if waiting:
        findings.append(f"{len(waiting)} mapping(s) with status needs review: {', '.join(waiting)}")
    provisional = [
        m.mapping_id for m in spec.mappings if m.review.status == "provisionally_accepted"
    ]
    if mode == "strict" and provisional:
        findings.append(
            f"strict review mode: {len(provisional)} mapping(s) only provisionally accepted "
            f"(routed {spec.review_mode or 'without a mode'}) need explicit approval: "
            + ", ".join(provisional)
        )
    unaccepted = [m.mapping_id for m in spec.mappings if unacknowledged(m)]
    if unaccepted:
        findings.append(
            f"{len(unaccepted)} mapping(s) with target-quality issues nobody acknowledged "
            "(accept_representation with a justification, or the design's accept_raw): "
            + ", ".join(unaccepted)
        )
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


def status_text(m: Mapping) -> str:
    """A mapping's review status as a reader should take it: an unsupported mapping has
    nothing to run, so its column is null whatever its review says."""
    if m.unsupported is not None:
        return f"unsupported ({m.review.status}; its column is null)"
    if m.invalid is not None and m.review.status != "blocked":
        return f"blocked by spec validity ({m.review.status})"
    return m.review.status


def target_quality_text(m: Mapping) -> str:
    """Target quality (ADR-0025), shown beside the score and never part of it: `clean`,
    `issues`, `issues (accepted: <reason> (<who>))` or `not assessed`, with no evidence or
    evidence from before ADR-0025 read as not assessed."""
    quality = m.evidence.representation if m.evidence is not None else None
    if quality is None:
        return "not assessed"
    if quality.level == "issues" and quality.accepted is not None:
        return f"issues (accepted: {quality.accepted})"
    if m.review.representation_accepted is not None:
        return f"{quality.level.replace('_', ' ')} (accepted: {m.review.representation_accepted})"
    return quality.level.replace("_", " ")


def evidence_lines(m: Mapping) -> list[str]:
    source = ", ".join(str(p) for p in m.source_paths) or "-"
    lines = [f"{m.mapping_id}  {m.target} <- {source}  {status_text(m)}"]
    evidence = m.evidence
    if evidence is None:
        return [*lines, "  no evidence"]
    lines.append(f"  score {evidence.score} (a heuristic, not a probability), {m.coverage_text}")
    quality = evidence.representation
    lines.append(
        f"  target quality: {target_quality_text(m)}"
        + ("" if quality is None else f": {quality.detail}")
    )
    if quality is not None:
        lines.extend(f"    {finding}" for finding in quality.findings)
    for name, signal in evidence.signals.items():
        level = signal.level or "not assessed"
        lines.append(f"  {name}: {level}, {signal.points} points: {signal.detail}")
    if evidence.sample is not None:
        st = evidence.sample
        lines.append(
            f"  sample: {st.rows} rows, {st.non_null_inputs} with input, {st.failed} failed, "
            f"{st.non_null_outputs} outputs, {st.nulls_introduced} nulls introduced"
        )
    for pair in evidence.pairs:
        lines.append(f"  pair [{pair.kind}] x {pair.count}: {list(pair.input)} -> {pair.output!r}")
    for c in evidence.candidates:
        paths = ", ".join(str(p) for p in c.source_paths)
        verdict = "plausible" if c.plausible else "not plausible"
        lines.append(f"  candidate {paths} ({c.origin}): {verdict}; {c.why}")
    return lines
