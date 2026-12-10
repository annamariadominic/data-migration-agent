"""The agent spec L4 produces (T18): the checked design, its mappings, generated rules and the
source dispositions, assembled deterministically so a replay gives the same spec byte for
byte.

- Mapping ids (`m-001`, ...) follow entity, then column order; rule ids (`r-001`, ...) too.
- Gold is reconciled with the mappings (`reconcile_gold`): a table that reads a column no
  runnable mapping fills moves to `rejected_gold`, and its questions become unanswered.
- Rules are generated from the design: `not_null` (quarantine) on every key and
  non-nullable column, and `unique` (fail) on a one-column primary key.
- Source dispositions: one per source leaf that no runnable-candidate mapping reads (see
  `spec_dispositions`); blocked and unsupported mappings never count as reading a path.
- The generated package is checked to compile with every mapping that is not blocked
  treated as accepted; that preview is never stored and nothing runs from it. Compiling is
  not being ready to run: `execution_blockers` names the required columns no mapping can
  fill yet. A draft with blockers is still a valid draft; review must clear them before it
  can be approved.
"""

from __future__ import annotations

from collections.abc import Sequence

from dma.agent.mapping import EntityResult
from dma.codegen import generate_package
from dma.spec.contract import ContractPath
from dma.spec.gold import RejectedGold, UnansweredQuestion
from dma.spec.gold_checks import dependency_findings
from dma.spec.models import (
    ExplodeRowSource,
    Mapping,
    MigrationSpec,
    QualityRule,
    Review,
    Source,
    SourceDisposition,
    TargetDesign,
)
from dma.spec.objective import key_columns
from dma.spec.paths import Segment, SpecPath, from_record_root

_CONTAINERS = ("struct", "array")


def build_spec(
    *,
    spec_version: int,
    parent_version: int | None,
    source: Source,
    objective_ref: int,
    design: TargetDesign,
    results: Sequence[EntityResult],
    dispositions: Sequence[SourceDisposition],
    fields: Sequence[ContractPath],
) -> MigrationSpec:
    """The draft spec, validated as a whole from its stored form: parts built elsewhere with
    `model_copy` (which skips validation) are checked here, so nothing is saved that would not
    load."""
    mappings = _mappings(design, results)
    design = reconcile_gold(design, mappings)
    spec = MigrationSpec(
        spec_version=spec_version,
        parent_version=parent_version,
        status="draft",
        origin="agent",
        source=source,
        objective_ref=objective_ref,
        design=design,
        mappings=mappings,
        rules=generated_rules(design),
        source_dispositions=spec_dispositions(design, mappings, dispositions, fields),
    )
    return MigrationSpec.from_json(spec.to_json())


def _mappings(design: TargetDesign, results: Sequence[EntityResult]) -> tuple[Mapping, ...]:
    by_entity = {r.entity: r for r in results}
    mappings = []
    for entity in design.entities:
        for column in by_entity[entity.name].columns:
            mappings.append(
                Mapping(
                    mapping_id=f"m-{len(mappings) + 1:03d}",
                    target=f"{entity.name}.{column.column}",
                    design_version=design.design_version,
                    source_paths=column.source_paths,
                    transform=column.transform,
                    unsupported=column.unsupported,
                    rationale=column.rationale,
                    alternatives=column.alternatives,
                    proposer_confidence=column.confidence,
                    review=column.review,
                )
            )
    return tuple(mappings)


def generated_rules(design: TargetDesign) -> tuple[QualityRule, ...]:
    rules: list[QualityRule] = []

    def add(target: str, kind: str, severity: str, rationale: str) -> None:
        rules.append(
            QualityRule.model_validate(
                {
                    "rule_id": f"r-{len(rules) + 1:03d}",
                    "target": target,
                    "kind": kind,
                    "severity": severity,
                    "origin": "generated",
                    "rationale": rationale,
                }
            )
        )

    for entity in design.entities:
        keys = set(entity.primary_key)
        for column in entity.columns:
            if column.name in keys or not column.nullable:
                why = "a key column" if column.name in keys else "declared non-nullable"
                add(f"{entity.name}.{column.name}", "not_null", "quarantine", f"{why}")
        if len(entity.primary_key) == 1:
            (key,) = entity.primary_key
            policy = "after dedup" if entity.dedup is not None else "without a dedup policy"
            add(f"{entity.name}.{key}", "unique", "fail", f"the primary key, unique {policy}")
    return tuple(rules)


def proposes_coverage(mapping: Mapping) -> bool:
    """Whether a mapping counts as reading its source paths: a supported mapping that spec
    validity did not block and review did not reject. This is proposed coverage, what the
    draft would read once approved; what a run actually read is measured by the run itself."""
    return (
        mapping.unsupported is None
        and mapping.invalid is None
        and mapping.review.status not in ("blocked", "rejected")
    )


REJECTED_IN_REVIEW = "rejected_in_review"


def spec_dispositions(
    design: TargetDesign,
    mappings: Sequence[Mapping],
    dispositions: Sequence[SourceDisposition],
    fields: Sequence[ContractPath],
) -> tuple[SourceDisposition, ...]:
    """Every source leaf is read or covered by exactly one disposition, with a reason.

    A leaf is read when a mapping that `proposes_coverage` reads it or a path above it, or
    when it is the string a pre-transform turns into an exploded entity's rows. Blocked,
    unsupported and rejected mappings read nothing; a leaf only a rejected mapping read is
    `excluded` with reason `rejected_in_review` (ADR-0017). The design's dispositions are kept
    where nothing reads under them; one on a path that is read, or under one, is dropped; one on
    a container some of whose leaves are read is replaced by a disposition per leaf still
    unread, with the same status and reason. Every leaf left over is `unmapped`."""
    kinds: dict[tuple[Segment, ...], str] = {}
    for f in fields:
        try:
            kinds[SpecPath.parse(f.path).segments] = f.type
        except ValueError:
            continue
    leaves = [segments for segments, kind in kinds.items() if kind not in _CONTAINERS]
    entities = {e.name: e for e in design.entities}
    read: set[tuple[Segment, ...]] = set()
    blocked: set[tuple[Segment, ...]] = set()
    rejected: set[tuple[Segment, ...]] = set()
    for entity in design.entities:
        source = entity.row_source
        if isinstance(source, ExplodeRowSource) and source.pre_transform is not None:
            read.add(source.path.segments[:-1])  # the string the array is made from
    for mapping in mappings:
        entity = entities[mapping.target.split(".")[0]]
        source = entity.row_source
        explode = source.path if isinstance(source, ExplodeRowSource) else None
        if proposes_coverage(mapping):
            into = read
        elif mapping.review.status == "rejected" and mapping.unsupported is None:
            into = rejected
        else:
            into = blocked
        for path in mapping.source_paths:
            into.add(from_record_root(path, explode).segments)

    def is_read(segments: tuple[Segment, ...]) -> bool:
        return any(segments[: len(r)] == r for r in read)

    kept: list[SourceDisposition] = []
    for d in dispositions:
        path = d.path.segments
        if is_read(path):
            continue
        under = [leaf for leaf in leaves if leaf[: len(path)] == path and leaf != path]
        if not any(is_read(leaf) for leaf in under):
            kept.append(d)
            continue
        kept += [
            SourceDisposition(path=SpecPath(leaf), status=d.status, reason=d.reason)
            for leaf in under
            if not is_read(leaf)
        ]
    covered = {d.path.segments for d in kept}
    hinted = {
        from_record_root(
            h, e.row_source.path if isinstance(e.row_source, ExplodeRowSource) else None
        ).segments
        for e in design.entities
        for c in e.columns
        for h in c.source_hints
    }
    added = []
    for segments in leaves:
        if is_read(segments) or any(segments[: len(p)] == p for p in covered):
            continue
        if any(segments[: len(r)] == r for r in rejected):
            added.append(
                SourceDisposition(
                    path=SpecPath(segments), status="excluded", reason=REJECTED_IN_REVIEW
                )
            )
            continue
        if any(segments[: len(b)] == b for b in blocked):
            reason = "only a blocked or unsupported mapping reads it"
        elif segments in hinted:
            reason = f"design v{design.design_version:03d} hints at it, but no mapping reads it"
        else:
            reason = "no mapping reads it"
        added.append(SourceDisposition(path=SpecPath(segments), status="unmapped", reason=reason))
    return tuple(kept) + tuple(added)


def package_findings(spec: MigrationSpec, contract_schema: dict) -> list[str]:
    """Why the package generated from the spec would not compile, with every mapping that is
    not blocked or unsupported treated as accepted; empty when it compiles."""
    accepted = [
        {**m.model_dump(), "review": Review(status="provisionally_accepted")}
        if proposes_coverage(m)
        else m.model_dump()
        for m in spec.mappings
    ]
    preview = MigrationSpec.model_validate(
        {**spec.model_dump(), "status": "approved", "mappings": accepted}
    )
    findings = []
    for name, data in generate_package(preview, contract_schema).items():
        if not name.endswith(".py"):
            continue
        try:
            compile(data, name, "exec")
        except SyntaxError as exc:
            findings.append(f"{name}:{exc.lineno}: {exc.msg}")
    return findings


def execution_blockers(spec: MigrationSpec) -> list[str]:
    """The key (primary, dedup or foreign) and non-nullable columns with no mapping that could
    run (blocked, rejected, unsupported or missing): their tables cannot be built from this
    draft as it stands. Any other nullable column is filled with nulls and is not a blocker."""
    by_target = {m.target: m for m in spec.mappings}
    blockers = []
    for entity in spec.design.entities:
        keys = key_columns(entity)
        for column in entity.columns:
            if column.nullable and column.name not in keys:
                continue
            target = f"{entity.name}.{column.name}"
            mapping = by_target.get(target)
            if mapping is not None and proposes_coverage(mapping):
                continue
            if mapping is None:
                why = "no mapping"
            elif mapping.invalid is not None:
                why = f"{mapping.mapping_id} is blocked by spec validity"
            elif mapping.review.status == "rejected":
                why = f"{mapping.mapping_id} is rejected"
            else:
                why = f"{mapping.mapping_id} is unsupported"
            role = "a key column" if column.name in keys else "a non-nullable column"
            blockers.append(f"{target}: {role} with {why}, so {entity.name} cannot run")
    return blockers


def reconcile_gold(design: TargetDesign, mappings: Sequence[Mapping]) -> TargetDesign:
    """The design with each gold table that reads a column no runnable mapping fills moved to
    `rejected_gold` (a blocked, unsupported or missing mapping leaves the column all null, so
    the table would answer from nulls), and every confirmed question it alone served listed
    as unanswered with why. Silver is untouched: only gold that depends on it goes."""
    filled = {m.target for m in mappings if proposes_coverage(m)}
    kept, moved = [], []
    for table in design.gold:
        problems = dependency_findings(table, filled)
        if problems:
            findings = tuple(f"gold table {table.name} after L4: {p}" for p in problems)
            moved.append(RejectedGold(table=table, findings=findings))
        else:
            kept.append(table)
    if not moved:
        return design
    served = {q for t in kept for q in t.serves_questions}
    listed = {u.question_id for u in design.unanswered_questions}
    unanswered = list(design.unanswered_questions)
    for r in moved:
        for q in r.serves_questions:
            if q in served or q in listed:
                continue
            listed.add(q)
            unanswered.append(
                UnansweredQuestion(
                    question_id=q,
                    reason=f"its gold table {r.name} reads silver columns L4 could not map",
                )
            )
    return TargetDesign.model_validate(
        {
            **design.model_dump(),
            "gold": kept,
            "rejected_gold": (*design.rejected_gold, *moved),
            "unanswered_questions": sorted(unanswered, key=lambda u: u.question_id),
        }
    )
