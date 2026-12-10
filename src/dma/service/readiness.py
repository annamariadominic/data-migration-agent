"""Execution readiness: what must hold before a spec version runs on a batch (issue #8).

A minimal boundary, not the full design and mapping validator (#16, #19 widen it). It checks
that the batch's contract is its own and agrees with the manifest, that the spec is pinned to
that contract, and that every executable mapping can run: a known target filled once, source
paths in the contract and an operator chain that type-checks to the column's type, and every
key or non-nullable column filled; quality rules of a kind that runs, with valid parameters;
foreign keys between known entities, without cycles; gold tables that pass the gold
validator (`dma.spec.gold_checks`), with distinct normalised names, reading only columns an
executable mapping fills (approval must move any other to `rejected_gold`). An exploded
entity explodes one array reached through structs (its path ends in `[]`), directly or
through a pre-transform that makes the array; its mappings reach the element as `@elem`.
Features that later tickets build (nested explodes, other rule kinds) are refused rather
than ignored.
`nullable: false` is enforced on values only by a declared `not_null` rule.
"""

from __future__ import annotations

from collections import Counter, defaultdict

from dma.service.models import Batch, SourceContract
from dma.spec.contract import ContractTypes
from dma.spec.fingerprint import schema_fingerprint
from dma.spec.gold_checks import dependency_findings, gold_findings, gold_name_findings
from dma.spec.models import (
    ExplodeRowSource,
    MigrationSpec,
    executable_mappings,
)
from dma.spec.operators import chain_type
from dma.spec.rules import foreign_key_findings, rule_findings


def readiness_findings(
    spec: MigrationSpec,
    *,
    batch: Batch,
    contract: SourceContract,
    source_id: str,
    baseline: SourceContract | None = None,
    baseline_batch: Batch | None = None,
) -> list[str]:
    """Every reason `spec` cannot run on `batch`; empty when it can.

    For a drift run `baseline` is the contract the spec is pinned to, which its code is
    generated from: the spec is checked against it, and the batch's own `contract` only for
    agreeing with the batch. What the batch's drift does to each table is the drift report's
    to say (ADR-0019). The pinned contract is checked against its own batch's manifest and
    fingerprint as the batch's contract is: the code is generated from it."""
    pinned = baseline or contract
    types = ContractTypes(pinned.fields)
    baseline_findings = []
    if baseline is not None:
        if baseline_batch is None:
            baseline_findings.append(f"the pinned contract's batch {baseline.batch_id} is missing")
        else:
            baseline_findings = [
                f"the pinned contract: {f}" for f in _contract_findings(baseline_batch, baseline)
            ]
    return (
        _contract_findings(batch, contract)
        + baseline_findings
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
        findings += [f"gold table {table.name}: {f}" for f in gold_findings(table, design.entities)]
    collisions = gold_name_findings([t.name for t in design.gold])
    findings += sorted({f for group in collisions.values() for f in group})
    if spec.status == "approved":  # unapproved, nothing runs: the approval finding says so
        filled = {m.target for m in executable_mappings(spec)}
        for table in design.gold:
            findings += [
                f"gold table {table.name}: {f}; approval moves such a table to rejected_gold"
                for f in dependency_findings(table, filled)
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
