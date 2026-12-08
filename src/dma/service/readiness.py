"""Execution readiness: what must hold before a spec version runs on a batch (issue #8).

A minimal boundary, not the full design and mapping validator (#16, #19 widen it). It checks
that the batch's contract is its own and agrees with the manifest, that the spec is pinned to
that contract, and that every executable mapping can run: a known target filled once, source
paths in the contract and an operator chain that type-checks to the column's type, and every
key or non-nullable column filled. Features that later tickets build (explode entities, gold
tables, quality rules, foreign keys) are refused rather than ignored. `nullable: false` is not
yet enforced on values: the not_null rule arrives with the quality checks (#9).
"""

from __future__ import annotations

from collections import Counter, defaultdict

from dma.service.models import Batch, SourceContract
from dma.spec.fingerprint import schema_fingerprint
from dma.spec.models import MigrationSpec, RootRowSource, executable_mappings
from dma.spec.operators import chain_type
from dma.spec.paths import ELEMENT, EXPLODED


def readiness_findings(
    spec: MigrationSpec, *, batch: Batch, contract: SourceContract, source_id: str
) -> list[str]:
    """Every reason `spec` cannot run on `batch`; empty when it can."""
    return (
        _contract_findings(batch, contract)
        + _pinning_findings(spec, contract, source_id)
        + _design_findings(spec)
        + _mapping_findings(spec, contract)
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
            f"contract is {contract.schema_fingerprint}; drift runs come with #25"
        )
    if spec.status != "approved":
        findings.append(f"spec v{spec.spec_version} has no final approval (status {spec.status})")
    return findings


def _design_findings(spec: MigrationSpec) -> list[str]:
    findings = []
    design = spec.design
    if design.gold:
        findings.append("gold tables are built from #10 on; this spec declares some")
    if design.validation is not None and design.validation.status == "failed":
        findings.append(
            "the design failed its data checks; re-run them, or record an override (ADR-0020)"
        )
    if spec.rules:
        findings.append("quality rules are enforced from #9 on; this spec declares some")
    for entity in design.entities:
        if entity.name == "bronze":
            findings.append("entity bronze: that name is the bronze table's; rename the entity")
        if entity.foreign_keys:
            findings.append(f"entity {entity.name}: foreign keys are checked from #9 on")
        if not isinstance(entity.row_source, RootRowSource):
            findings.append(f"entity {entity.name}: explode entities are built from #18 on")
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


def _mapping_findings(spec: MigrationSpec, contract: SourceContract) -> list[str]:
    findings = []
    design = spec.design
    columns = {f"{e.name}.{c.name}": c.type for e in design.entities for c in e.columns}
    types = {f.path: f.type for f in contract.fields}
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
        if len(mapping.source_paths) != 1:
            findings.append(f"{where}: takes {len(mapping.source_paths)} source paths; one runs")
            continue
        path = mapping.source_paths[0]
        if path.segments[0] is EXPLODED:
            findings.append(f"{where}: {path} needs an explode entity (#18)")
            continue
        if ELEMENT in path.segments:
            findings.append(
                f"{where}: {path} reaches into an array; that needs an explode entity (#18)"
            )
            continue
        source_type = _source_type(str(path), types)
        if source_type is None:
            findings.append(f"{where}: source path {path} is not in the contract")
            continue
        output, chain_findings = chain_type(source_type, mapping.transform)
        findings += [f"{where}: {f}" for f in chain_findings]
        if output is not None and output != columns[mapping.target]:
            findings.append(
                f"{where} produces {output}, but {mapping.target} is "
                f"{columns[mapping.target]}; end the chain with a cast"
            )
    return findings


def _source_type(path: str, types: dict[str, str]) -> str | None:
    """A path's type as an operator sees it: `array<elem>` for an array of scalars."""
    kind = types.get(path)
    if kind == "array" and types.get(f"{path}[]") not in (None, "struct", "array"):
        return f"array<{types[f'{path}[]']}>"
    return kind
