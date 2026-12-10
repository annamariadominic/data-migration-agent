"""Execution readiness: what must hold before a spec version runs on a batch (issue #8).

A minimal boundary, not the full design and mapping validator (#16, #19 widen it). It checks
that the batch's contract is its own and agrees with the manifest, that the spec is pinned to
that contract, and that every executable mapping can run: a known target filled once, source
paths in the contract and an operator chain that type-checks to the column's type, and every
key or non-nullable column filled; quality rules of a kind that runs, with valid parameters;
foreign keys between known entities, without cycles; gold tables over one entity's columns,
with numeric sums and averages, filters whose value fits the column, and distinct output
names. An exploded entity explodes one array reached through structs (its path ends in `[]`),
directly or through a pre-transform that makes the array; its mappings reach the element as
`@elem`. Features that later tickets build (nested explodes, other rule kinds, gold joins)
are refused rather than ignored.
`nullable: false` is enforced on values only by a declared `not_null` rule.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import date, datetime

from dma.service.models import Batch, SourceContract
from dma.spec.fingerprint import schema_fingerprint
from dma.spec.gold import GoldTable
from dma.spec.models import (
    Entity,
    ExplodeRowSource,
    MigrationSpec,
    executable_mappings,
)
from dma.spec.operators import _NUMERIC, chain_type
from dma.spec.paths import ELEMENT, EXPLODED, Segment, SpecPath
from dma.spec.rules import foreign_key_findings, rule_findings
from dma.spec.types import Array, Scalar, SparkType, Struct, parse_type


def readiness_findings(
    spec: MigrationSpec,
    *,
    batch: Batch,
    contract: SourceContract,
    source_id: str,
    baseline: SourceContract | None = None,
) -> list[str]:
    """Every reason `spec` cannot run on `batch`; empty when it can.

    For a drift run `baseline` is the contract the spec is pinned to, which its code is
    generated from: the spec is checked against it, and the batch's own `contract` only for
    agreeing with the batch. What the batch's drift does to each table is the drift report's
    to say (ADR-0019)."""
    pinned = baseline or contract
    types = ContractTypes(pinned)
    return (
        _contract_findings(batch, contract)
        + _pinning_findings(spec, pinned, source_id)
        + _design_findings(spec, types)
        + _mapping_findings(spec, types)
    )


def _contract_findings(batch: Batch, contract: SourceContract) -> list[str]:
    findings = []
    if contract.batch_id != batch.batch_id:
        findings.append(
            f"the contract belongs to batch {contract.batch_id}, not batch {batch.batch_id}"
        )
    if contract.parseable_records + contract.parse_error_records != batch.record_count:
        findings.append(
            f"the contract counts {contract.parseable_records} parseable and "
            f"{contract.parse_error_records} unparseable records, but the manifest's record "
            f"count is {batch.record_count}"
        )
    if contract.parse_error_records != batch.parse_error_count:
        findings.append(
            f"the contract's parse error count {contract.parse_error_records} differs from "
            f"the manifest's {batch.parse_error_count}"
        )
    repeated = sorted(p for p, n in Counter(f.path for f in contract.fields).items() if n > 1)
    if repeated:
        findings.append(f"duplicate contract paths: {', '.join(repeated)}")
    recomputed = schema_fingerprint((f.path, f.type, f.all_null) for f in contract.fields)
    if recomputed != contract.schema_fingerprint:
        findings.append(
            f"the contract's schema fingerprint {contract.schema_fingerprint} does not match "
            f"its fields ({recomputed})"
        )
    return findings


def _pinning_findings(spec: MigrationSpec, contract: SourceContract, source_id: str) -> list[str]:
    findings = []
    if spec.source.source_id != source_id:
        findings.append(
            f"the spec is for source {spec.source.source_id}, not this migration's {source_id}"
        )
    if spec.source.schema_fingerprint != contract.schema_fingerprint:
        findings.append(
            f"the spec is pinned to contract {spec.source.schema_fingerprint}, but this batch's "
            f"contract is {contract.schema_fingerprint}"
        )
    if spec.status != "approved":
        findings.append(f"spec v{spec.spec_version} has no final approval (status {spec.status})")
    return findings


def _design_findings(spec: MigrationSpec, types: ContractTypes) -> list[str]:
    findings = []
    design = spec.design
    if design.validation is not None and design.validation.status == "failed":
        findings.append(
            "the design failed its data checks; re-run them, or record an override (ADR-0020)"
        )
    findings += rule_findings(spec)
    findings += foreign_key_findings(design.entities)
    for table in design.gold:
        findings += [
            f"gold table {table.name}: {f}" for f in _gold_findings(table, design.entities)
        ]
    for entity in design.entities:
        if entity.name == "bronze":
            findings.append("entity bronze: that name is the bronze table's; rename the entity")
        if isinstance(entity.row_source, ExplodeRowSource):
            findings += [f"entity {entity.name}: {f}" for f in types.explode_findings(entity)]
        columns = {c.name for c in entity.columns}
        for column in sorted(columns):
            if column.startswith("_"):
                findings.append(
                    f"column {entity.name}.{column} starts with '_', which is reserved for "
                    "metadata columns such as _ingest_id and step columns"
                )
        keys = set(entity.primary_key) | set(entity.dedup.keys or () if entity.dedup else ())
        for key in sorted(keys - columns):
            findings.append(f"entity {entity.name}: key column {key} is not one of its columns")
    return findings


def _gold_findings(table: GoldTable, entities: tuple[Entity, ...]) -> list[str]:
    """Contract F at P0-thin (the spec model gates the vocabulary): one known source entity,
    every column one of its own, sums and averages over numbers, filter values that fit."""
    by_name = {e.name: e for e in entities}
    findings = []
    if table.name == "bronze" or table.name in by_name:
        findings.append(f"{table.name} is already a table name; rename the gold table")
    source = by_name.get(table.source)
    if source is None:
        return [*findings, f"source {table.source} is not an entity"]
    types = {f"{source.name}.{c.name}": c.type for c in source.columns}

    def known(ref: str) -> bool:
        if ref not in types:
            findings.append(f"{ref} is not a column of {source.name}")
            return False
        return True

    outputs = []
    for group in table.group_by:
        known(group.column)
        outputs.append(group.output)
    for measure in table.measures:
        outputs.append(measure.name)
        if measure.column is None or not known(measure.column):
            continue
        kind = types[measure.column]
        if measure.agg in ("sum", "avg") and not _NUMERIC.fullmatch(kind):
            findings.append(
                f"measure {measure.name}: {measure.agg} needs a numeric column; "
                f"{measure.column} is {kind}"
            )
    for flt in table.filters:
        if known(flt.column):
            problem = _value_problem(types[flt.column], flt.value)
            if problem:
                findings.append(f"filter on {flt.column}: {problem}")
    for name, n in sorted(Counter(outputs).items()):
        if n > 1:
            findings.append(f"output column {name} appears twice")
    for name in sorted(set(outputs)):
        if name.startswith("_"):
            findings.append(f"output column {name} starts with '_', which is reserved for _run_id")
    return findings


def _value_problem(column_type: str, value: object) -> str | None:
    """Why a comparison value does not fit its column; None when it does."""
    if _NUMERIC.fullmatch(column_type):
        if isinstance(value, bool) or not isinstance(value, int | float):
            return f"a {column_type} column compares with a number"
    elif column_type == "boolean":
        if not isinstance(value, bool):
            return "a boolean column compares with true or false"
    elif column_type in ("string", "date", "timestamp"):
        if not isinstance(value, str):
            return f"a {column_type} column compares with text"
        if column_type != "string" and not _iso(column_type, value):
            # ANSI casts a malformed value with an error at run time: refuse it here
            return f"{value!r} is not an ISO {column_type}"
    else:
        return f"a {column_type} column cannot be compared"
    return None


# The forms Spark's ANSI cast reads; Python's fromisoformat also takes week dates and compact
# forms such as 2026-W01-1 or 20260131, which Spark refuses.
_SPARK_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_SPARK_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?)?(?:Z|[+-]\d{2}:\d{2})?"
)


def _iso(column_type: str, value: str) -> bool:
    form = _SPARK_DATE if column_type == "date" else _SPARK_TIMESTAMP
    if not form.fullmatch(value):
        return False
    try:
        (date.fromisoformat if column_type == "date" else datetime.fromisoformat)(value)
    except ValueError:
        return False
    return True


def _mapping_findings(spec: MigrationSpec, types: ContractTypes) -> list[str]:
    findings = []
    design = spec.design
    columns = {f"{e.name}.{c.name}": c.type for e in design.entities for c in e.columns}
    entities = {e.name: e for e in design.entities}
    runs = executable_mappings(spec)

    by_target: dict[str, list[str]] = defaultdict(list)
    for mapping in runs:
        by_target[mapping.target].append(mapping.mapping_id)
    for target, ids in sorted(by_target.items()):
        if len(ids) > 1:
            findings.append(f"{target} is filled by {', '.join(ids)}; one mapping per column")
    for entity in design.entities:
        if not any(t.split(".")[0] == entity.name for t in by_target):
            findings.append(f"entity {entity.name} has no executable mapping")
            continue
        required = set(entity.primary_key) | {c.name for c in entity.columns if not c.nullable}
        for column in sorted(required):
            if f"{entity.name}.{column}" not in by_target:
                findings.append(
                    f"{entity.name}.{column} is a key or non-nullable column, but no "
                    "executable mapping fills it"
                )

    for mapping in runs:
        where = mapping.mapping_id
        if mapping.design_version != design.design_version:
            findings.append(
                f"{where} was made for design version {mapping.design_version}, but the spec's "
                f"design is version {design.design_version}"
            )
        if mapping.target not in columns:
            findings.append(f"{where}: {mapping.target} is not a column of the design")
            continue
        entity = entities[mapping.target.split(".")[0]]
        source_types, path_findings = [], []
        for path in mapping.source_paths:
            kind, problem = types.path_type(path, entity)
            if problem is not None:
                path_findings.append(f"{where}: {problem}")
            source_types.append(kind)
        if path_findings:
            findings += path_findings
            continue
        output, chain_findings = chain_type(source_types, mapping.transform)
        findings += [f"{where}: {f}" for f in chain_findings]
        if output is not None and output != columns[mapping.target]:
            findings.append(
                f"{where} produces {output}, but {mapping.target} is "
                f"{columns[mapping.target]}; end the chain with a cast"
            )
    return findings


class ContractTypes:
    """The contract's paths as Spark type strings, containers spelled out from their
    children: `struct<a:string,b:bigint>`, `array<string>`."""

    def __init__(self, contract: SourceContract) -> None:
        self.flat: dict[tuple[Segment, ...], str] = {}
        for field in contract.fields:
            try:
                self.flat[SpecPath.parse(field.path).segments] = field.type
            except ValueError:
                continue  # an unreadable contract path names nothing a spec can reach

    def at(self, segments: tuple[Segment, ...]) -> SparkType | None:
        kind = self.flat.get(segments)
        if kind is None:
            return None
        if kind == "struct":
            children = [
                (s[-1], self.at(s))
                for s in self.flat
                if len(s) == len(segments) + 1 and s[:-1] == segments and isinstance(s[-1], str)
            ]
            return Struct(tuple((str(name), t) for name, t in sorted(children) if t is not None))
        if kind == "array":
            element = self.at((*segments, ELEMENT))
            return Array(element)
        try:
            return parse_type(kind)
        except ValueError:
            return Scalar(kind)

    def explode_findings(self, entity: Entity) -> list[str]:
        source = entity.row_source
        assert isinstance(source, ExplodeRowSource)
        path = source.path
        if path.segments[-1] is not ELEMENT:
            return [f"the explode path {path} must end in [] (the element it explodes)"]
        if ELEMENT in path.segments[:-1]:
            return [f"{path} explodes an array inside an array; nested explodes come later"]
        _, problem = self._element(entity)
        return [problem] if problem else []

    def _element(self, entity: Entity) -> tuple[SparkType | None, str | None]:
        """The type of an exploded entity's element (`@elem`), or why there is none."""
        source = entity.row_source
        assert isinstance(source, ExplodeRowSource)
        if source.path.segments[-1] is not ELEMENT:
            return None, f"the explode path {source.path} must end in []"
        array_path = SpecPath(source.path.segments[:-1])
        kind = self.at(array_path.segments)
        if kind is None:
            return None, f"the explode path {array_path} is not in the contract"
        if source.pre_transform is not None:
            output, findings = chain_type(str(kind), [source.pre_transform])
            if output is None:
                return None, f"pre-transform: {'; '.join(findings)}"
            kind = parse_type(output)
        if not isinstance(kind, Array):
            return None, f"{array_path} is {kind}, not an array to explode"
        if kind.element is None:
            return None, f"the contract does not say what {array_path} holds"
        return kind.element, None

    def path_type(self, path: SpecPath, entity: Entity) -> tuple[str, str | None]:
        """A mapping source path's type, or why it cannot be read for `entity`'s rows."""
        if ELEMENT in path.segments:
            return "", f"{path} reaches into an array; explode it as an entity and use @elem"
        if path.segments[0] is not EXPLODED:
            kind = self.at(path.segments)
            if kind is None:
                return "", f"source path {path} is not in the contract"
            return str(kind), None
        if not isinstance(entity.row_source, ExplodeRowSource):
            return "", f"{path} reads an exploded element, but {entity.name} is not exploded"
        kind, problem = self._element(entity)
        if kind is None:
            return "", problem or f"{path} has no element to read"
        for key in path.segments[1:]:
            if not isinstance(kind, Struct) or kind.fields is None:
                return "", f"{path}: {kind} has no field {key}"
            found = kind.field(str(key))
            if found is None:
                return "", f"{path}: {key} is not a field of the element"
            kind = found
        return str(kind), None
