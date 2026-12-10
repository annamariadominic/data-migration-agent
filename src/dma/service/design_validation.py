"""Design data checks and the human choice when they fail (contract E, ADR-0020).

A frozen design is checked against the data in a design-validation `sample_execute` (a Spark
subprocess) on the validation sample: the design sample plus edge cases. The subprocess
returns counts; `evaluate` applies the configured thresholds:

- primary key unique: distinct complete keys / entity rows, at least
  `pk_unique_min_with_dedup` when the entity deduplicates, else 1.0 (a missing key counts
  against it);
- foreign key containment: child keys found among the parent's keys / child rows with a
  complete key, at least `fk_containment_min`;
- type consistent: hinted values the column type refuses / non-null hinted values, below
  `type_contradiction_max`. Not assessed for embedded-string hints (their type is checked at
  mapping time through `parse_embedded` and `get_field`), container hints, and casts Spark
  does not support from the source type (the mapping must convert those);
- row source complete: for an exploded array read through a pre-transform, records the
  pre-transform could not read / records holding a value there, at most
  `pre_transform_failure_max`. Their elements never become rows, so without this check the
  other checks would silently measure fewer records.

Not-assessed checks never fail a design (the gate is unchanged), but the report says how much
was assessed (`coverage`), so a pass over unmeasured checks is never shown as a plain pass.
The validation sample is drawn with the frozen design's own profile (its seed and design
sample size), and the report records that provenance with a digest of the records measured.

When a check fails, L3 and L4 do not run until the user decides, once per design version:
re-run the design with the findings (one scoped L2 call, design v+1, checked in turn),
abandon it, or proceed with a recorded reason (`validation: overridden`).
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dma.config import DesignChecks
from dma.profile.models import Profile
from dma.service.errors import DesignNotReady, ServiceError
from dma.service.models import SourceContract
from dma.spec.design import (
    DesignCheck,
    DesignCheckReport,
    DesignDecision,
    DesignVersion,
    GoldDesign,
    ValidationProvenance,
)
from dma.spec.models import DesignValidation, ExplodeRowSource, TargetDesign
from dma.spec.paths import EXPLODED, SpecPath
from dma.workspace import Workspace


class SampleExecuteFailed(ServiceError):
    """The design-validation sample_execute subprocess failed."""


# --- What the subprocess may not assess -------------------------------------------------------


def not_assessed(profile: Profile, contract: SourceContract) -> dict[str, str]:
    """Hint root paths whose raw values say nothing about the column type, with why."""
    reasons = {
        p.path: f"embedded {p.embedded.format} string: its type is checked at mapping time"
        for p in profile.paths
        if p.embedded is not None
    }
    for field in contract.fields:
        if field.type in ("struct", "array") and field.path not in reasons:
            kind = "an array" if field.type == "array" else "a struct"
            reasons[field.path] = f"{kind}: read through an operator at mapping time"
    return reasons


def key_and_value_paths(design: TargetDesign) -> tuple[list[SpecPath], list[SpecPath]]:
    """Root hint paths of key columns (for missing-key edge cases) and of every column (for
    smallest and largest values)."""
    keys: list[SpecPath] = []
    values: list[SpecPath] = []
    for entity in design.entities:
        source = entity.row_source
        if isinstance(source, ExplodeRowSource):
            continue  # element values are not reachable from the record root
        key_columns = set(entity.primary_key) | {
            c for fk in entity.foreign_keys for c in fk.columns
        }
        for column in entity.columns:
            for hint in column.source_hints:
                if hint.segments[0] is EXPLODED:
                    continue
                values.append(hint)
                if column.name in key_columns:
                    keys.append(hint)
    return _unique(keys), _unique(values)


def _unique(paths: list[SpecPath]) -> list[SpecPath]:
    return list(dict.fromkeys(paths))


# --- The subprocess ---------------------------------------------------------------------------


def run_sample_execute(
    raws: list[str], contract: SourceContract, design: TargetDesign, skip: dict[str, str]
) -> dict[str, Any]:
    """`python -m dma.jobs.sample_execute design` on `raws`; its measurements."""
    with tempfile.TemporaryDirectory(prefix="dma-sample-execute-") as tmp:
        folder = Path(tmp)
        sample = folder / "sample.jsonl"
        sample.write_text("\n".join(raws) + "\n", encoding="utf-8")
        request = {
            "sample": str(sample),
            "spark_schema": contract.spark_schema,
            "design": design.model_dump(mode="json", by_alias=True),
            "not_assessed": skip,
        }
        (folder / "input.json").write_text(json.dumps(request), encoding="utf-8")
        out = folder / "measurements.json"
        command = [sys.executable, "-m", "dma.jobs.sample_execute", "design"]
        command += ["--input", str(folder / "input.json"), "--out", str(out)]
        env = {**os.environ, "PYSPARK_PYTHON": sys.executable}
        proc = subprocess.run(command, env=env, capture_output=True, text=True)
        if proc.returncode != 0 or not out.is_file():
            raise SampleExecuteFailed(
                f"the design data checks could not run (exit {proc.returncode}):\n"
                + proc.stderr[-2000:]
            )
        return json.loads(out.read_text(encoding="utf-8"))


# --- Thresholds -------------------------------------------------------------------------------


def evaluate(
    design: TargetDesign, measured: dict[str, Any], thresholds: DesignChecks
) -> tuple[DesignCheck, ...]:
    """Every check of every entity, pass, fail or not assessed, in design order."""
    checks: list[DesignCheck] = []
    for entity in design.entities:
        counts = measured["entities"][entity.name]
        rows = counts["rows"]
        source = counts.get("row_source")
        if source is not None:
            checks.append(_row_source(entity.name, source, thresholds))
        key = ", ".join(entity.primary_key)
        pk = counts["primary_key"]
        need = thresholds.pk_unique_min_with_dedup if entity.dedup is not None else 1.0
        if "not_assessed" in pk:
            checks.append(_skipped(entity.name, "primary_key_unique", key, pk["not_assessed"]))
        elif rows == 0:
            checks.append(_skipped(entity.name, "primary_key_unique", key, "no rows in the sample"))
        else:
            share = pk["distinct_keys"] / rows
            missing = rows - pk["complete_rows"]
            detail = (
                f"primary key ({key}) is unique on {_pct(share)} of {rows:,} sample rows "
                f"({pk['distinct_keys']:,} distinct keys"
                + (f", {missing:,} {_rows(missing)} without a complete key" if missing else "")
                + f"); needs {_pct(need)}"
                + (" with dedup" if entity.dedup is not None else " without dedup")
            )
            checks.append(
                DesignCheck(
                    entity=entity.name,
                    check="primary_key_unique",
                    target=key,
                    status="passed" if share >= need else "failed",
                    measured=share,
                    threshold=need,
                    detail=detail,
                )
            )
        for fk, fk_counts in zip(entity.foreign_keys, counts["foreign_keys"], strict=True):
            target = f"{fk.name}: ({', '.join(fk.columns)}) -> {fk.ref_entity}"
            if "not_assessed" in fk_counts:
                checks.append(
                    _skipped(
                        entity.name, "foreign_key_containment", target, fk_counts["not_assessed"]
                    )
                )
                continue
            child = fk_counts["child_rows"]
            if child == 0:
                checks.append(
                    _skipped(entity.name, "foreign_key_containment", target, "no child keys")
                )
                continue
            share = fk_counts["contained"] / child
            need = thresholds.fk_containment_min
            checks.append(
                DesignCheck(
                    entity=entity.name,
                    check="foreign_key_containment",
                    target=target,
                    status="passed" if share >= need else "failed",
                    measured=share,
                    threshold=need,
                    detail=(
                        f"foreign key {fk.name} finds {_pct(share)} of {child:,} child keys "
                        f"in {fk.ref_entity}; needs {_pct(need)}"
                    ),
                )
            )
        columns = {c.name: c for c in entity.columns}
        for item in counts["types"]:
            target = f"{item['column']} <- {item['hint']}"
            if "not_assessed" in item:
                checks.append(
                    _skipped(entity.name, "type_consistent", target, item["not_assessed"])
                )
                continue
            if item["values"] == 0:
                checks.append(
                    _skipped(entity.name, "type_consistent", target, "no non-null values")
                )
                continue
            share = item["contradicted"] / item["values"]
            limit = thresholds.type_contradiction_max
            kind = columns[item["column"]].type
            checks.append(
                DesignCheck(
                    entity=entity.name,
                    check="type_consistent",
                    target=target,
                    status="passed" if share < limit else "failed",
                    measured=share,
                    threshold=limit,
                    detail=(
                        f"column {item['column']} ({kind}) is contradicted by {_pct(share)} of "
                        f"{item['values']:,} values at {item['hint']}; must be below {_pct(limit)}"
                    ),
                )
            )
    return tuple(checks)


def _row_source(entity: str, counts: dict[str, Any], thresholds: DesignChecks) -> DesignCheck:
    target = "row source pre-transform"
    inputs, failed = counts["inputs"], counts["failed"]
    if inputs == 0:
        return _skipped(entity, "row_source_complete", target, "no record holds the array")
    share = failed / inputs
    limit = thresholds.pre_transform_failure_max
    return DesignCheck(
        entity=entity,
        check="row_source_complete",
        target=target,
        status="passed" if share <= limit else "failed",
        measured=share,
        threshold=limit,
        detail=(
            f"the row-source pre-transform cannot read {_pct(share)} of {inputs:,} records "
            f"({failed:,} {'record gives' if failed == 1 else 'records give'} no rows); "
            f"at most {_pct(limit)}"
        ),
    )


def _skipped(entity: str, check: Any, target: str, why: str) -> DesignCheck:
    return DesignCheck(
        entity=entity, check=check, target=target, status="not_assessed", detail=f"{target}: {why}"
    )


def _rows(n: int) -> str:
    return "row" if n == 1 else "rows"


def _pct(share: float) -> str:
    text = f"{share * 100:.1f}".rstrip("0").rstrip(".")
    return f"{text}%"


def sample_digest(raws: list[str]) -> str:
    return hashlib.sha256("\n".join(raws).encode("utf-8")).hexdigest()


def report(
    record: DesignVersion,
    checks: tuple[DesignCheck, ...],
    *,
    sample_records: int,
    edge_cases: int,
    provenance: ValidationProvenance,
) -> DesignCheckReport:
    assessed = sum(c.status != "not_assessed" for c in checks)
    return DesignCheckReport(
        design_version=record.design_version,
        batch_id=record.generation.batch_id,
        sample_records=sample_records,
        edge_cases=edge_cases,
        provenance=provenance,
        status="failed" if any(c.status == "failed" for c in checks) else "passed",
        coverage=(
            "complete" if assessed == len(checks) else "none" if assessed == 0 else "partial"
        ),
        checks=checks,
        created_at=datetime.now(UTC),
    )


# --- Storage, decisions and the gate ----------------------------------------------------------


def load_checks(workspace: Workspace, migration_id: str, version: int) -> DesignCheckReport | None:
    text = workspace.read_design_file(migration_id, version, "checks")
    return None if text is None else DesignCheckReport.model_validate_json(text)


def load_gold(workspace: Workspace, migration_id: str, version: int) -> GoldDesign | None:
    text = workspace.read_design_file(migration_id, version, "gold")
    return None if text is None else GoldDesign.from_json(text)


def load_decision(workspace: Workspace, migration_id: str, version: int) -> DesignDecision | None:
    text = workspace.read_design_file(migration_id, version, "decision")
    return None if text is None else DesignDecision.model_validate_json(text)


def affected_entities(design: TargetDesign, checks: DesignCheckReport) -> tuple[str, ...]:
    """The entities a scoped re-run may change: each failing check's entity and, for a
    foreign key, the parent it points at too (its key may be what is missing)."""
    names = set()
    for check in checks.failures:
        names.add(check.entity)
        if check.check == "foreign_key_containment":
            names.add(check.target.rsplit(" -> ", 1)[1])
    return tuple(e.name for e in design.entities if e.name in names)


def validation(
    checks: DesignCheckReport | None, decision: DesignDecision | None
) -> DesignValidation | None:
    """The `TargetDesign.validation` a spec built from this design carries: None until the
    data checks have run."""
    if checks is None:
        return None
    findings = tuple(c.finding for c in checks.failures)
    if decision is not None and decision.action == "override":
        return DesignValidation(
            status="overridden", findings=findings, reason=decision.reason, who=decision.who
        )
    return DesignValidation(status=checks.status, findings=findings)


def ready_findings(
    record: DesignVersion, checks: DesignCheckReport | None, decision: DesignDecision | None
) -> list[str]:
    """Why L3 and L4 may not run on this design version; empty when they may."""
    version = f"design v{record.design_version:03d}"
    if checks is None:
        return [f"{version} has not been checked against the data yet"]
    if decision is not None and decision.action == "abandon":
        return [f"{version} was abandoned by {decision.who}"]
    if decision is not None and decision.action == "rerun":
        return [
            f"{version} was re-designed as v{decision.rerun_design_version:03d}; use that version"
        ]
    if checks.status == "failed" and decision is None:
        return [
            f"{version} failed {len(checks.failures)} data check(s): re-run the design with the "
            "findings, abandon it, or proceed with a recorded reason"
        ]
    return []


def require_ready(
    record: DesignVersion, checks: DesignCheckReport | None, decision: DesignDecision | None
) -> None:
    findings = ready_findings(record, checks, decision)
    if findings:
        raise DesignNotReady("; ".join(findings))


def join_basis(design: TargetDesign, checks: DesignCheckReport) -> dict[str, str]:
    """The entities a gold join may reach, with why their primary key is unique. A passed
    check with every sampled key distinct is measured uniqueness; one that passed only at the
    dedup threshold is uniqueness after dedup, which the entity's dedup policy provides. A
    key whose check failed (even if the design was overridden) or was not assessed is never
    joinable."""
    entities = {e.name: e for e in design.entities}
    basis: dict[str, str] = {}
    for c in checks.checks:
        if c.check != "primary_key_unique" or c.status != "passed" or c.measured is None:
            continue
        entity = entities.get(c.entity)
        if entity is None:
            continue
        if c.measured >= 1.0:
            basis[c.entity] = "measured: every sampled key distinct"
        elif entity.dedup is not None:
            share = f"{c.measured * 100:.4f}".rstrip("0").rstrip(".")  # never rounds to 100
            basis[c.entity] = (
                f"after dedup: {share}% of sampled keys distinct, and dedup keeps one row per key"
            )
    return basis
