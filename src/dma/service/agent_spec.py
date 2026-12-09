"""The agent spec L4 produces (T18): the checked design, its mappings, generated rules and the
source dispositions, assembled deterministically so a replay gives the same spec byte for
byte.

- Mapping ids (`m-001`, ...) follow entity, then column order; rule ids (`r-001`, ...) too.
- Rules are generated from the design: `not_null` (quarantine) on every key and
  non-nullable column, and `unique` (fail) on a one-column primary key.
- Source dispositions: the design's, less any path a mapping reads, plus `unmapped` for
  every source leaf no mapping reads and no disposition covers.
- The generated package is checked to compile with every mapping that is not blocked
  treated as accepted; that preview is never stored and nothing runs from it.
"""

from __future__ import annotations

from collections.abc import Sequence

from dma.agent.mapping import EntityResult
from dma.codegen import generate_package
from dma.spec.contract import ContractPath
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
    mappings = _mappings(design, results)
    return MigrationSpec(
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


def spec_dispositions(
    design: TargetDesign,
    mappings: Sequence[Mapping],
    dispositions: Sequence[SourceDisposition],
    fields: Sequence[ContractPath],
) -> tuple[SourceDisposition, ...]:
    """Every source leaf is read by a mapping or covered by a disposition, with a reason."""
    kinds: dict[tuple[Segment, ...], str] = {}
    for f in fields:
        try:
            kinds[SpecPath.parse(f.path).segments] = f.type
        except ValueError:
            continue
    entities = {e.name: e for e in design.entities}
    exact: set[tuple[Segment, ...]] = set()
    below: set[tuple[Segment, ...]] = set()
    for entity in design.entities:
        source = entity.row_source
        if isinstance(source, ExplodeRowSource) and source.pre_transform is not None:
            exact.add(source.path.segments[:-1])  # the string the array is made from
    for mapping in mappings:
        entity = entities[mapping.target.split(".")[0]]
        source = entity.row_source
        explode = source.path if isinstance(source, ExplodeRowSource) else None
        for path in mapping.source_paths:
            root = from_record_root(path, explode).segments
            (below if kinds.get(root) in _CONTAINERS else exact).add(root)
    kept = [d for d in dispositions if d.path.segments not in exact]
    covered = below | {d.path.segments for d in kept}
    hinted = {
        from_record_root(
            h, e.row_source.path if isinstance(e.row_source, ExplodeRowSource) else None
        ).segments
        for e in design.entities
        for c in e.columns
        for h in c.source_hints
    }
    added = []
    for segments, kind in kinds.items():
        if kind in _CONTAINERS or segments in exact:
            continue
        if any(segments[: len(p)] == p for p in covered):
            continue
        reason = (
            f"design v{design.design_version:03d} hints at it, but no mapping reads it"
            if segments in hinted
            else "no mapping reads it"
        )
        added.append(SourceDisposition(path=SpecPath(segments), status="unmapped", reason=reason))
    return tuple(kept) + tuple(added)


def package_findings(spec: MigrationSpec, contract_schema: dict) -> list[str]:
    """Why the package generated from the spec would not compile, with every mapping that is
    not blocked or unsupported treated as accepted; empty when it compiles."""
    accepted = tuple(
        m.model_copy(update={"review": Review(status="provisionally_accepted")})
        if m.review.status != "blocked" and m.unsupported is None
        else m
        for m in spec.mappings
    )
    preview = spec.model_copy(update={"status": "approved", "mappings": accepted})
    findings = []
    for name, data in generate_package(preview, contract_schema).items():
        if not name.endswith(".py"):
            continue
        try:
            compile(data, name, "exec")
        except SyntaxError as exc:
            findings.append(f"{name}:{exc.lineno}: {exc.msg}")
    return findings
