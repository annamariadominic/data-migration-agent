"""How the review page sorts and explains mappings: a read-only guide over the review state.

Nothing here approves, rejects or relaxes a precondition; every action still goes through the
service (`approve_mappings`, `accept_representation`, ...) with its safeguards. The guide
only answers three questions from evidence the spec already holds:

- **Which pile is each mapping in?** `blocked` (spec validity: no review action runs it),
  `quality` (target quality flagged or a deferred design check unresolved: approving it needs
  a justification), `individual` (a mandatory-review condition, or evidence screening found
  something a person should look at), `bulk` (nothing found: clean, low-risk candidates that
  may be approved together), and `decided` (approved or rejected already).
- **What could a justification say?** A deterministic draft built only from recorded
  evidence (sample counts, target-quality detail, signals not assessed, deferred checks). It
  states what the evidence shows and never claims the reviewer inspected anything.
- **Why is final approval refused?** Findings grouped by root cause, with the findings that
  only follow from it (a gold table reading a column whose mapping is undecided) attached as
  consequences instead of listed as separate problems.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Literal

from dma.service.review import flagged
from dma.spec.design import DeferredCheck
from dma.spec.models import Mapping, MigrationSpec

Category = Literal["blocked", "quality", "individual", "bulk", "decided"]
CATEGORIES: tuple[Category, ...] = ("bulk", "individual", "quality", "blocked", "decided")
CATEGORY_TITLES: dict[Category, str] = {
    "bulk": "Bulk-approvable",
    "individual": "Individual review",
    "quality": "Quality exceptions",
    "blocked": "Blocked",
    "decided": "Decided",
}
CATEGORY_HELP: dict[Category, str] = {
    "bulk": "No mandatory condition, clean target quality and nothing found by evidence "
    "screening: may be approved together.",
    "individual": "Keys, critical fields and mappings evidence screening flagged: decide each one.",
    "quality": "Target quality flagged or a deferred design check unresolved: approving needs "
    "an explicit, recorded justification.",
    "blocked": "Spec validity blocks them: no review action makes them run; reject them or re-map.",
    "decided": "Approved or rejected in this review.",
}


@dataclass(frozen=True)
class Placement:
    mapping_id: str
    category: Category
    reasons: tuple[str, ...]
    """Why the mapping is in its pile (empty for bulk)."""


def unresolved_deferred(deferred: Iterable[DeferredCheck]) -> dict[str, list[DeferredCheck]]:
    """Mapping id -> its deferred checks that are neither resolved nor acknowledged."""
    out: dict[str, list[DeferredCheck]] = {}
    for d in deferred:
        if d.mapping_id and d.status != "resolved" and d.acknowledged is None:
            out.setdefault(d.mapping_id, []).append(d)
    return out


def screening(m: Mapping) -> list[str]:
    """What the recorded evidence says a person should look at, beyond mandatory review:
    no evidence, failed rows, a verifier that did not agree, a suggested refinement, an
    unsupported column."""
    found: list[str] = []
    if m.unsupported is not None:
        found.append("unsupported: its column would be null")
    evidence = m.evidence
    if evidence is None:
        if m.unsupported is None:
            found.append("no evidence was gathered")
        return found
    sample = evidence.sample
    if sample is not None and sample.failed:
        found.append(f"{sample.failed:,} failed transformation(s) on the sample")
    verification = evidence.verification
    if verification is not None and verification.verdict != "agree":
        found.append(f"verifier {verification.verdict}")
    if m.refinement:
        found.append("a refinement is suggested")
    return found


def place(m: Mapping, deferred: dict[str, list[DeferredCheck]]) -> Placement:
    status = m.review.status
    if status in ("approved", "rejected"):
        return Placement(m.mapping_id, "decided", (status,))
    if m.invalid is not None or status == "blocked":
        return Placement(m.mapping_id, "blocked", (m.invalid or "blocked by spec validity",))
    quality: list[str] = []
    if flagged(m):
        representation = m.evidence.representation if m.evidence else None
        if representation is None:
            quality.append("target quality not assessed")
        else:
            level = representation.level.replace("_", " ")
            quality.append(f"target quality {level}: {representation.detail}")
    quality += [
        f"deferred {d.check.replace('_', ' ')} unresolved" for d in deferred.get(m.mapping_id, [])
    ]
    if quality:
        return Placement(m.mapping_id, "quality", tuple(quality))
    individual = [r.reason for r in sorted(m.mandatory_review, key=lambda r: r.condition)]
    said = " ".join(individual).lower()
    individual += [f for f in screening(m) if f.split()[0].lower() not in said]
    if individual:
        return Placement(m.mapping_id, "individual", tuple(individual))
    return Placement(m.mapping_id, "bulk", ())


def placements(
    spec: MigrationSpec, deferred: Iterable[DeferredCheck], order: Sequence[str] = ()
) -> list[Placement]:
    """Every mapping's pile, in `order` (the review queue's priority order) when given."""
    pending = unresolved_deferred(deferred)
    by_id = {m.mapping_id: m for m in spec.mappings}
    ids = [i for i in order if i in by_id] or list(by_id)
    return [place(by_id[i], pending) for i in ids]


# --- suggested justifications -----------------------------------------------------------------


def suggested_justification(m: Mapping, deferred: Iterable[DeferredCheck] = ()) -> str:
    """A draft justification for accepting `m` as proposed, from its recorded evidence only.
    It says what the evidence shows and that the acceptance rests on it; it never says the
    reviewer looked at values. Editable: the reviewer owns the final text."""
    parts: list[str] = []
    evidence = m.evidence
    sample = evidence.sample if evidence is not None else None
    if sample is not None:
        parts.append(
            f"On the {sample.rows:,}-row validation sample the mapping produced "
            f"{sample.non_null_outputs:,} non-null value(s) from {sample.non_null_inputs:,} "
            f"non-null input(s), with {sample.failed:,} failed transformation(s)."
        )
    else:
        parts.append("Sample execution recorded no counts for this mapping.")
    representation = evidence.representation if evidence is not None else None
    if representation is None:
        parts.append("Target quality was not assessed (no measurement was recorded).")
    elif representation.level == "not_assessed":
        parts.append(
            f"Target quality could not be assessed automatically: {representation.detail}."
        )
    elif representation.level == "issues":
        parts.append(
            f"Target quality found {len(representation.findings)} issue(s): "
            + "; ".join(representation.findings)
            + "."
        )
    intentional = _intentional_nulls(m)
    if intentional:
        parts.append(intentional)
    if evidence is not None and evidence.missing:
        parts.append(
            "Evidence signals not assessed: "
            + ", ".join(evidence.missing)
            + " (they add nothing to the score)."
        )
    for d in deferred:
        if d.mapping_id == m.mapping_id and d.status != "resolved" and d.acknowledged is None:
            parts.append(
                f"Deferred check {d.check.replace('_', ' ')} on {d.column} is {d.status}: "
                f"{d.detail}."
            )
    parts.append("Accepted as proposed on this recorded evidence for the current batch.")
    return " ".join(p.replace("..", ".") for p in parts)


NULLING_OPS = frozenset({"null_if", "map_values", "parse_embedded", "regex_extract"})


def _intentional_nulls(m: Mapping) -> str:
    """Nulls the chain introduced on purpose: inputs that became null with no failed step,
    through an operator that maps values to null, with the most frequent such inputs."""
    evidence = m.evidence
    sample = evidence.sample if evidence is not None else None
    if evidence is None or sample is None or not sample.nulls_introduced or sample.failed:
        return ""
    ops = [c.op for c in m.transform if c.op in NULLING_OPS]
    if not ops:
        return ""
    examples = [
        p.input[0]
        for p in evidence.pairs
        if p.output is None and p.input and p.input[0] is not None
    ]
    shown = ", ".join(repr(v) for v in list(dict.fromkeys(examples))[:3])
    return (
        f"{sample.nulls_introduced:,} non-null input(s) became null through "
        f"{', '.join(dict.fromkeys(ops))}, with no failed step"
        + (f" (for example {shown})" if shown else "")
        + "."
    )


# --- final-approval blockers by root cause ----------------------------------------------------

BlockerKind = Literal[
    "approved", "unsaved", "undecided", "quality", "deferred", "strict", "required", "validation"
]
BLOCKER_TITLES: dict[BlockerKind, str] = {
    "approved": "Already approved",
    "unsaved": "Review actions not saved",
    "undecided": "Mappings still awaiting a decision",
    "quality": "Target quality not acknowledged",
    "deferred": "Deferred design checks unresolved",
    "strict": "Strict mode needs explicit approvals",
    "required": "Required columns with nothing that runs",
    "validation": "Validation of the spec",
}
BLOCKER_ACTIONS: dict[BlockerKind, str] = {
    "approved": "Nothing to do: it can run.",
    "unsaved": "Save review.",
    "undecided": "Approve or reject each one.",
    "quality": "Accept with a justification, or reject.",
    "deferred": "Accept the mapping with a justification, or reject it.",
    "strict": "Approve them explicitly.",
    "required": "Re-map or fix the blocked mapping; a rejected key column stops its table.",
    "validation": "Fix what the finding names.",
}
_ORDER: tuple[BlockerKind, ...] = (
    "approved", "unsaved", "undecided", "quality", "deferred", "strict", "required", "validation"
)  # fmt: skip
_ID = re.compile(r"\bm-\d{3,}\b")


@dataclass
class BlockerGroup:
    kind: BlockerKind
    findings: list[str] = field(default_factory=list)
    mapping_ids: list[str] = field(default_factory=list)
    consequences: list[str] = field(default_factory=list)
    """Findings that follow from this root cause and clear with it."""

    @property
    def title(self) -> str:
        return BLOCKER_TITLES[self.kind]

    @property
    def action(self) -> str:
        return BLOCKER_ACTIONS[self.kind]


def _kind(finding: str) -> BlockerKind:
    if finding.endswith("is already approved"):
        return "approved"
    if "review action(s) are not saved" in finding:
        return "unsaved"
    if "with status needs review:" in finding:
        return "undecided"
    if "target-quality issues nobody acknowledged" in finding:
        return "quality"
    if finding.startswith("deferred check "):
        return "deferred"
    if finding.startswith("strict review mode"):
        return "strict"
    if re.search(r": a (key|non-nullable) column with ", finding):
        return "required"
    return "validation"


def group_blockers(findings: Sequence[str], spec: MigrationSpec) -> list[BlockerGroup]:
    """The final-approval findings by root cause, in the order to act on them. A validation
    finding that names a column whose mapping is the subject of an earlier group (undecided,
    flagged, deferred, or blocked and required) is that group's consequence, not a group of
    its own: deciding the mapping clears it."""
    groups: dict[BlockerKind, BlockerGroup] = {}
    rest: list[str] = []
    for finding in findings:
        kind = _kind(finding)
        if kind == "validation":
            rest.append(finding)
            continue
        group = groups.setdefault(kind, BlockerGroup(kind))
        group.findings.append(finding)
        ids = _ID.findall(finding)
        group.mapping_ids += [i for i in dict.fromkeys(ids) if i not in group.mapping_ids]
    target_of = {m.mapping_id: m.target for m in spec.mappings}
    for finding in rest:
        root = next(
            (
                g
                for kind in _ORDER
                if (g := groups.get(kind)) is not None
                and any(_names(finding, target_of.get(i, "")) for i in g.mapping_ids)
            ),
            None,
        )
        if root is None:
            groups.setdefault("validation", BlockerGroup("validation")).findings.append(finding)
        else:
            root.consequences.append(finding)
    return [groups[k] for k in _ORDER if k in groups]


def _names(finding: str, target: str) -> bool:
    """Whether the finding is about the mapping's column, or about its whole entity having
    nothing that runs (`entity order has no executable mapping`)."""
    if not target:
        return False
    if re.search(rf"(?<![\w.]){re.escape(target)}(?!\w)", finding):
        return True
    entity = target.split(".")[0]
    return (
        re.search(rf"\bentity {re.escape(entity)} has no executable mapping", finding) is not None
    )
