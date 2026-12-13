"""Deferred design checks, tracked until mapping evidence settles them (ADR-0025).

A data check the design-validation run could not assess because it belongs to mapping time
(`type_consistent` on a column hinted at an embedded JSON or Python-literal string) becomes a
deferred check on that column. It is resolved only by evidence that assesses it: a mapping
whose chain starts with `parse_embedded` and parses at least `transform_strong_min` of its
non-null inputs on the validation sample. Identity, or any chain that does not parse the
string, leaves it unresolved, however cleanly it runs. Final approval is refused while one is
not resolved and nobody acknowledged it.
"""

from __future__ import annotations

from collections.abc import Mapping as MappingType
from typing import Literal

from dma.config import Scoring
from dma.spec.design import DeferredCheck, DesignCheckReport
from dma.spec.models import Mapping, MigrationSpec
from dma.spec.operators import ParseEmbedded

MAPPING_TIME = "checked at mapping time"
"""The not-assessed reason the data checks give a check that belongs to mapping time."""


def deferred_checks(
    spec: MigrationSpec,
    checks: DesignCheckReport | None,
    accepted_raw: MappingType[str, str],
    scoring: Scoring,
) -> tuple[DeferredCheck, ...]:
    """Every deferred check of the spec's design, with its status against the spec's
    mappings and evidence."""
    if checks is None:
        return ()
    by_target = {m.target: m for m in spec.mappings}
    out = []
    for check in checks.not_assessed:
        if MAPPING_TIME not in check.detail:
            continue
        column = f"{check.entity}.{check.target.split(' <- ')[0]}"
        mapping = by_target.get(column)
        status, detail = _status(mapping, scoring)
        out.append(
            DeferredCheck(
                entity=check.entity,
                check=check.check,
                target=check.target,
                column=column,
                status=status,
                detail=detail,
                mapping_id=None if mapping is None else mapping.mapping_id,
                acknowledged=_acknowledged(mapping, accepted_raw.get(column))
                if status != "resolved"
                else None,
            )
        )
    return tuple(out)


Status = Literal["open", "resolved", "unresolved"]


def _status(mapping: Mapping | None, scoring: Scoring) -> tuple[Status, str]:
    if mapping is None or mapping.unsupported is not None or not mapping.source_paths:
        why = "no mapping" if mapping is None else f"unsupported: {mapping.unsupported}"
        return "unresolved", f"no chain reads the embedded string ({why})"
    first = mapping.transform[0] if mapping.transform else None
    if not isinstance(first, ParseEmbedded):
        chain = " -> ".join(c.op for c in mapping.transform) or "identity"
        return (
            "unresolved",
            f"{mapping.mapping_id} reads the embedded string through {chain}, which does not "
            "parse it: an identity or pass-through chain never resolves a deferred check",
        )
    evidence = mapping.evidence
    sample = evidence.sample if evidence is not None else None
    if sample is None:
        return "open", f"{mapping.mapping_id} parses it, but has not been run on the sample"
    if not sample.non_null_inputs:
        return "open", f"{mapping.mapping_id} parses it, but saw no non-null input"
    parsed = 1 - sample.failed / sample.non_null_inputs
    shown = f"{parsed:.1%} of {sample.non_null_inputs:,} non-null inputs"
    if parsed >= scoring.transform_strong_min:
        return "resolved", f"{mapping.mapping_id}: parse_embedded parsed {shown}"
    return (
        "unresolved",
        f"{mapping.mapping_id}: parse_embedded parsed only {shown}, under "
        f"{scoring.transform_strong_min:.0%}",
    )


def _acknowledged(mapping: Mapping | None, raw: str | None) -> str | None:
    if raw is not None:
        return f"accepted raw: {raw}"
    if mapping is None:
        return None
    if mapping.review.representation_accepted is not None:
        return f"accepted by {mapping.review.reviewer}: {mapping.review.representation_accepted}"
    if mapping.review.status == "rejected":
        return f"mapping rejected by {mapping.review.reviewer}"
    return None


def deferred_findings(deferred: tuple[DeferredCheck, ...]) -> list[str]:
    """Final-approval findings: deferred checks neither resolved nor acknowledged."""
    pending = [d for d in deferred if d.status != "resolved" and d.acknowledged is None]
    return [f"deferred check {d.check} on {d.column} is {d.status}: {d.detail}" for d in pending]
