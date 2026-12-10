"""The static design validator (ADR-0020): pure Python, no data, run on every L2 answer.

It blocks a design whose names collide, whose hints or explodes do not reach the contract,
whose keys do not hold together, or that leaves a source leaf unaccounted for. The design data
checks (key uniqueness, containment, type contradiction on the sample) are a separate stage.

Coverage: every contract leaf (a path that is not a struct or array container) must be read
by a column hint or given a source disposition. A hint covers the leaf it names; a hint on an
array path (an `array<...>` column) covers the array's element paths too. An exploded entity
covers its array: through `@elem` hints, or as a whole when its pre-transform makes the array
out of a string leaf and a column reads `@elem`. A disposition on a container covers everything
under it, so it may not overlap a path a column reads.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence

from dma.spec.contract import ContractPath, ContractTypes
from dma.spec.models import Entity, ExplodeRowSource, SourceDisposition, TargetDesign
from dma.spec.paths import EXPLODED, Segment, SpecPath, from_record_root
from dma.spec.rules import foreign_key_findings

RESERVED_TABLES = ("bronze", "ledger", "quarantine")
"""Table names the generated package uses itself."""

RESERVED_COLUMNS = (
    "_ingest_id",
    "_record_hash",
    "_batch_id",
    "_run_id",
    "_source_file",
    "_source_position",
    "_src_ordinal",
    "_src_pos",
    "_raw",
    "_parse_error",
    "_ingested_at",
    "_merged_ingest_ids",
    "_rule_ids",
    "_reason",
    "_unknown_keys",
)
"""Metadata columns every silver table may carry; step columns `_<mapping_id>_s<N>` too."""

_CONTAINERS = ("struct", "array")


def normalised(name: str) -> str:
    """The form two names must not share: lower case, underscores dropped, so `postal_code`,
    `postalcode` and `_postal_code` collide."""
    return name.lower().replace("_", "")


def design_findings(
    design: TargetDesign,
    dispositions: Sequence[SourceDisposition],
    fields: Iterable[ContractPath],
) -> list[str]:
    """Every reason the design cannot be frozen against this contract; empty when it can."""
    fields = list(fields)
    types = ContractTypes(fields)
    return (
        _name_findings(design)
        + _entity_findings(design.entities, types)
        + _key_findings(design.entities)
        + _coverage_findings(design.entities, dispositions, fields, types)
    )


def _collisions(where: str, names: Iterable[str]) -> list[str]:
    groups: dict[str, list[str]] = defaultdict(list)
    for name in names:
        groups[normalised(name)].append(name)
    return [
        f"{where} {' and '.join(sorted(group))} collide once normalised ({key})"
        for key, group in sorted(groups.items())
        if len(group) > 1
    ]


def _name_findings(design: TargetDesign) -> list[str]:
    findings = _collisions(
        "table names", [e.name for e in design.entities] + [g.name for g in design.gold]
    )
    reserved = {normalised(t): t for t in RESERVED_TABLES}
    for name in [e.name for e in design.entities] + [g.name for g in design.gold]:
        if normalised(name) in reserved:
            findings.append(
                f"table {name} clashes with the reserved table name {reserved[normalised(name)]}"
            )
    reserved_columns = {normalised(c): c for c in RESERVED_COLUMNS}
    for entity in design.entities:
        names = [c.name for c in entity.columns]
        findings += _collisions(f"entity {entity.name}: columns", names)
        for name in names:
            if name.startswith("_"):
                findings.append(
                    f"column {entity.name}.{name} starts with '_', which is reserved for "
                    "metadata and step columns"
                )
            elif normalised(name) in reserved_columns:
                findings.append(
                    f"column {entity.name}.{name} clashes with the reserved column "
                    f"{reserved_columns[normalised(name)]}"
                )
    return findings


def _entity_findings(entities: Sequence[Entity], types: ContractTypes) -> list[str]:
    findings = []
    for entity in entities:
        where = f"entity {entity.name}"
        if not entity.grain.strip():
            findings.append(f"{where} states no grain")
        if isinstance(entity.row_source, ExplodeRowSource):
            findings += [f"{where}: {f}" for f in types.explode_findings(entity)]
        for column in entity.columns:
            for hint in column.source_hints:
                _, problem = types.path_type(hint, entity)
                if problem is not None:
                    findings.append(f"{where}: column {column.name} hint {hint}: {problem}")
    return findings


def _key_findings(entities: Sequence[Entity]) -> list[str]:
    findings = foreign_key_findings(entities)
    by_name = {e.name: e for e in entities}
    for entity in entities:
        columns = {c.name: c for c in entity.columns}
        if isinstance(entity.row_source, ExplodeRowSource) and not entity.foreign_keys:
            findings.append(
                f"entity {entity.name} explodes {entity.row_source.path} but declares no "
                "foreign key to the entity it belongs to"
            )
        dedup = entity.dedup.keys if entity.dedup is not None else None
        for what, keys in (
            ("primary key", entity.primary_key),
            ("dedup keys", dedup or ()),
            *((f"foreign key {fk.name}", fk.columns) for fk in entity.foreign_keys),
            *((f"foreign key {fk.name}", fk.ref_columns) for fk in entity.foreign_keys),
        ):
            for key, count in sorted(Counter(keys).items()):
                if count > 1:
                    verb = "name" if what == "dedup keys" else "names"
                    finding = f"entity {entity.name}: {what} {verb} {key} more than once"
                    if finding not in findings:
                        findings.append(finding)
        for key in entity.primary_key:
            column = columns.get(key)
            if column is None:
                findings.append(
                    f"entity {entity.name}: primary key {key} is not one of its columns"
                )
            elif column.nullable:
                findings.append(
                    f"entity {entity.name}: primary key column {key} must be nullable: false"
                )
        dedup_keys = entity.dedup.keys if entity.dedup is not None else None
        for key in dedup_keys or ():
            if key not in columns:
                findings.append(f"entity {entity.name}: dedup key {key} is not one of its columns")
        for fk in entity.foreign_keys:
            parent = by_name.get(fk.ref_entity)
            if parent is None or parent is entity:
                continue  # foreign_key_findings reported it
            where = f"entity {entity.name}: foreign key {fk.name}"
            if set(fk.ref_columns) != set(parent.primary_key) or len(fk.ref_columns) != len(
                parent.primary_key
            ):
                findings.append(
                    f"{where} must reference {parent.name}'s primary key "
                    f"({', '.join(parent.primary_key)}), not {', '.join(fk.ref_columns)}"
                )
            theirs = {c.name: c for c in parent.columns}
            for own, ref in zip(fk.columns, fk.ref_columns, strict=True):
                if own in columns and ref in theirs and columns[own].type != theirs[ref].type:
                    findings.append(
                        f"{where}: {entity.name}.{own} is {columns[own].type} but "
                        f"{parent.name}.{ref} is {theirs[ref].type}"
                    )
    return findings


def _coverage_findings(
    entities: Sequence[Entity],
    dispositions: Sequence[SourceDisposition],
    fields: Sequence[ContractPath],
    types: ContractTypes,
) -> list[str]:
    findings = []
    exact: set[tuple[Segment, ...]] = set()
    below: set[tuple[Segment, ...]] = set()  # covers every path under it
    hinted: set[tuple[Segment, ...]] = set()

    def contract_type(segments: tuple[Segment, ...]) -> str | None:
        return types.flat.get(segments)

    for entity in entities:
        explode = None
        if isinstance(entity.row_source, ExplodeRowSource):
            explode = entity.row_source.path
            array = explode.segments[:-1]
            kind = contract_type(array)
            reads_element = any(
                hint.segments[0] is EXPLODED for c in entity.columns for hint in c.source_hints
            )
            if kind is not None and kind not in _CONTAINERS and reads_element:
                exact.add(array)  # a pre-transform makes the array out of this leaf
                hinted.add(array)
        for column in entity.columns:
            for hint in column.source_hints:
                root = from_record_root(hint, explode).segments
                kind = contract_type(root)
                if kind is None:
                    continue  # not a contract path: reported as a hint finding
                hinted.add(root)
                (below if kind == "array" else exact).add(root)

    seen: set[tuple[Segment, ...]] = set()
    for disposition in dispositions:
        segments = disposition.path.segments
        if segments in seen:
            findings.append(f"source path {disposition.path} has more than one disposition")
            continue
        seen.add(segments)
        if contract_type(segments) is None:
            findings.append(f"disposition path {disposition.path} is not in the contract")
            continue
        if segments in hinted:
            findings.append(
                f"source path {disposition.path} is read by a column and also marked "
                f"{disposition.status}; give it one or the other"
            )
            continue
        overlapping = sorted(
            str(SpecPath(h))
            for h in hinted
            if h[: len(segments)] == segments or segments[: len(h)] == h
        )
        if overlapping:
            findings.append(
                f"source path {disposition.path} is read by a column "
                f"({', '.join(overlapping)}) and also marked {disposition.status}; give it "
                "one or the other"
            )
            continue
        below.add(segments)

    for field in fields:
        if field.type in _CONTAINERS:
            continue
        try:
            segments = SpecPath.parse(field.path).segments
        except ValueError:
            continue
        if segments in exact or any(segments[: len(p)] == p for p in below):
            continue
        findings.append(
            f"source leaf {field.path} is neither read by a column hint nor given a "
            "disposition (unmapped, excluded or unsupported, with a reason)"
        )
    return findings
