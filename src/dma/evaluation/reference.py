"""The reference suite's file formats (ADR-0021, contract §21).

Hand-written labels, frozen before prompt tuning:

- `reference_design.json`: a `TargetDesign` with `origin: reference`, fed to L4 in fixed-target
  mode. `TargetDesign` itself carries no origin (the spec does), so the file wraps it.
- `reference_mappings.yaml`: per target column, the source paths or `no_match`, a coarse
  transform class, and acceptable alternatives.
- `faults.yaml`: data-quality faults, in four categories, for a seeded script to inject.
- `drift_scenarios.yaml`: perturbed batches with their expected verdicts and blocked tables.
- golden records: source records with hand-written expected silver rows, each referenced by
  occurrence (the frozen file's sha256 plus `_source_position`), never by `_ingest_id`.

These models only check structure and references within the suite; scoring is the harness's.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Annotated, Literal, Self

import yaml
from pydantic import Field, JsonValue, StringConstraints, model_validator

from dma.spec.base import StrictModel
from dma.spec.models import TargetDesign
from dma.spec.names import ColumnRef, Name
from dma.spec.paths import SpecPath

FORMAT_VERSION: Literal[1] = 1

Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
SourcePosition = Annotated[str, StringConstraints(pattern=r"^L\d{6,}$")]
"""A JSONL record's position as the reader writes it: `L` and the 1-based line number."""


# --- Reference design -------------------------------------------------------------------------


class ReferenceDesign(StrictModel):
    model_version: Literal[1] = FORMAT_VERSION
    origin: Literal["reference"] = "reference"
    notes: str = ""
    design: TargetDesign

    def columns(self) -> dict[str, str]:
        """Every `entity.column` with its type."""
        return {f"{e.name}.{c.name}": c.type for e in self.design.entities for c in e.columns}

    def table_names(self) -> set[str]:
        return {e.name for e in self.design.entities} | {g.name for g in self.design.gold}

    def to_json(self) -> str:
        data = self.model_dump(mode="json", by_alias=True)
        return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


# --- Reference mappings -----------------------------------------------------------------------

TransformClass = Literal[
    "identity",
    "cast",
    "trim",
    "null_if",
    "to_boolean",
    "split_to_array",
    "parse_embedded",
    "get_field",
    "parse_timestamp",
    "map_values",
    "regex_extract",
    "coalesce",
]

REQUIRED_OPS: dict[str, frozenset[str]] = {
    "identity": frozenset(),
    **{
        name: frozenset({name})
        for name in (
            "cast",
            "trim",
            "null_if",
            "to_boolean",
            "split_to_array",
            "parse_embedded",
            "get_field",
            "parse_timestamp",
            "map_values",
            "regex_extract",
            "coalesce",
        )
    },
}
"""The operators a mapping's chain must contain to count as each class. `identity` requires
none: an empty chain or `identity` alone. A mapping may name several classes; its chain must
then contain the union of their operators."""


def required_ops(classes: Iterable[str]) -> frozenset[str]:
    return frozenset().union(*(REQUIRED_OPS[c] for c in classes))


class AlternativeLabel(StrictModel):
    """Another answer that also counts as correct."""

    source_paths: tuple[SpecPath, ...] = Field(min_length=1)
    transform_class: tuple[TransformClass, ...] = ("identity",)
    note: str = ""


class ReferenceMapping(StrictModel):
    id: Annotated[str, StringConstraints(pattern=r"^rm-\d{3,}$")]
    target: ColumnRef
    no_match: bool = False
    """True when no source path holds this column: the correct answer is no mapping."""
    source_paths: tuple[SpecPath, ...] = ()
    transform_class: tuple[TransformClass, ...] = ()
    alternatives: tuple[AlternativeLabel, ...] = ()
    note: str = ""

    @model_validator(mode="after")
    def _paths_unless_no_match(self) -> Self:
        if self.no_match:
            if self.source_paths or self.transform_class or self.alternatives:
                raise ValueError(
                    f"{self.id}: a no_match label takes no paths, class or alternatives"
                )
        else:
            if not self.source_paths:
                raise ValueError(f"{self.id}: needs source paths, or no_match")
            if not self.transform_class:
                raise ValueError(f"{self.id}: needs a transform class")
        return self


class ReferenceMappings(StrictModel):
    version: Literal[1] = FORMAT_VERSION
    design_version: int = Field(ge=1)
    mappings: tuple[ReferenceMapping, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique(self) -> Self:
        _refuse_duplicates("reference mapping id", (m.id for m in self.mappings))
        _refuse_duplicates("reference mapping target", (m.target for m in self.mappings))
        return self


# --- Record occurrences and golden records ----------------------------------------------------


class RecordOccurrence(StrictModel):
    """One record of a frozen source file, independent of any migration (ADR-0021)."""

    file_sha256: Sha256
    position: SourcePosition


Disposition = Literal["loaded", "quarantined", "deduplicated", "excluded"]
DONT_CARE = "*"


class ExpectedRow(StrictModel):
    """One silver row the record should give. In `values`, `"*"` means don't care and `null` is
    an explicit null; columns left out are not scored."""

    disposition: Disposition
    values: dict[Name, JsonValue] = {}
    note: str = ""


class GoldenRecord(StrictModel):
    occurrence: RecordOccurrence
    record_hash: Sha256 | None = None
    """The landing `_record_hash`, a cross-check only: identical records share it."""
    case: str = Field(min_length=1)
    """Why this record was chosen: the edge case it covers."""
    expected: dict[Name, tuple[ExpectedRow, ...]]
    """Per silver entity, the rows this record gives; an empty list means none."""


class GoldenRecords(StrictModel):
    version: Literal[1] = FORMAT_VERSION
    design_version: int = Field(ge=1)
    source_file: str
    source_file_sha256: Sha256
    records: tuple[GoldenRecord, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _one_file_and_unique(self) -> Self:
        other = sorted({r.occurrence.file_sha256 for r in self.records} - {self.source_file_sha256})
        if other:
            raise ValueError(f"golden records reference another file: {', '.join(other)}")
        _refuse_duplicates("golden record position", (r.occurrence.position for r in self.records))
        return self


# --- Faults -----------------------------------------------------------------------------------

FaultCategory = Literal["out_of_range", "null_required", "duplicate_key", "unparseable"]
FAULT_CATEGORIES: tuple[str, ...] = FaultCategory.__args__  # type: ignore[attr-defined]


class Injection(StrictModel):
    kind: Literal["set_value", "set_null", "remove_field", "duplicate_record"]
    value: JsonValue = None
    """The value written by `set_value`."""

    @model_validator(mode="after")
    def _value_only_when_set(self) -> Self:
        if self.kind != "set_value" and self.value is not None:
            raise ValueError(f"injection {self.kind} takes no value")
        return self


class Fault(StrictModel):
    id: Annotated[str, StringConstraints(pattern=r"^f-\d{3,}$")]
    category: FaultCategory
    source_path: SpecPath
    injection: Injection
    records: int = Field(ge=1)
    """How many records the seeded script perturbs."""
    target: ColumnRef
    expected_rule: Literal["not_null", "unique", "range", "accepted_values", "regex", "parse"]
    """The check that should catch it; `parse` is the parse gate or a failed transform."""
    expected_outcome: Literal["quarantined", "deduplicated", "table_failed", "warned"]
    expected_blocked_tables: tuple[Name, ...] = ()
    note: str = ""


class Faults(StrictModel):
    version: Literal[1] = FORMAT_VERSION
    seed: int
    faults: tuple[Fault, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _all_categories(self) -> Self:
        _refuse_duplicates("fault id", (f.id for f in self.faults))
        missing = sorted(set(FAULT_CATEGORIES) - {f.category for f in self.faults})
        if missing:
            raise ValueError(f"fault categories missing: {', '.join(missing)}")
        return self


# --- Drift scenarios --------------------------------------------------------------------------

DriftKind = Literal["added_field", "renamed_field", "number_as_string"]
DRIFT_KINDS: tuple[str, ...] = DriftKind.__args__  # type: ignore[attr-defined]


class Perturbation(StrictModel):
    op: Literal["add_field", "rename_field", "stringify"]
    path: SpecPath
    to: SpecPath | None = None
    """The new path, for `rename_field`."""
    value: JsonValue = None
    """The value written, for `add_field`."""

    @model_validator(mode="after")
    def _args_match_op(self) -> Self:
        if (self.op == "rename_field") != (self.to is not None):
            raise ValueError("`to` is given for rename_field and only for it")
        if self.op != "add_field" and self.value is not None:
            raise ValueError(f"perturbation {self.op} takes no value")
        return self


class ExpectedChange(StrictModel):
    path: SpecPath
    change: Literal["added", "removed", "widened", "type_changed"]


class ExpectedRename(StrictModel):
    removed: SpecPath
    added: SpecPath


class DriftScenario(StrictModel):
    id: Annotated[str, StringConstraints(pattern=r"^d-\d{3,}$")]
    kind: DriftKind
    description: str = ""
    perturbation: Perturbation
    share: float = Field(default=1.0, gt=0, le=1)
    """The share of records perturbed."""
    expected_verdict: Literal[
        "compatible", "compatible_with_warnings", "requires_remap", "incompatible"
    ]
    expected_changes: tuple[ExpectedChange, ...] = ()
    expected_rename_candidates: tuple[ExpectedRename, ...] = ()
    expected_blocked_tables: tuple[Name, ...] = ()
    note: str = ""


class DriftScenarios(StrictModel):
    version: Literal[1] = FORMAT_VERSION
    scenarios: tuple[DriftScenario, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _all_kinds(self) -> Self:
        _refuse_duplicates("drift scenario id", (s.id for s in self.scenarios))
        missing = sorted(set(DRIFT_KINDS) - {s.kind for s in self.scenarios})
        if missing:
            raise ValueError(f"drift scenario kinds missing: {', '.join(missing)}")
        return self


# --- The suite as a whole ---------------------------------------------------------------------

SUITE_FILES = {
    "design": "reference_design.json",
    "mappings": "reference_mappings.yaml",
    "faults": "faults.yaml",
    "drift": "drift_scenarios.yaml",
}


class ReferenceSuite(StrictModel):
    design: ReferenceDesign
    mappings: ReferenceMappings
    faults: Faults
    drift: DriftScenarios

    def findings(self, golden: Iterable[GoldenRecords] = ()) -> list[str]:
        """Cross-file problems: references to columns or tables the design does not have."""
        columns = self.design.columns()
        tables = self.design.table_names()
        entities = {e.name: e for e in self.design.design.entities}
        out: list[str] = []
        if self.mappings.design_version != self.design.design.design_version:
            out.append("reference mappings name another design_version")
        out += [
            f"{m.id}: target {m.target} is not in the reference design"
            for m in self.mappings.mappings
            if m.target not in columns
        ]
        for f in self.faults.faults:
            if f.target not in columns:
                out.append(f"{f.id}: target {f.target} is not in the reference design")
            out += [
                f"{f.id}: blocked table {t} is unknown"
                for t in f.expected_blocked_tables
                if t not in tables
            ]
        for s in self.drift.scenarios:
            out += [
                f"{s.id}: blocked table {t} is unknown"
                for t in s.expected_blocked_tables
                if t not in tables
            ]
        for g in golden:
            if g.design_version != self.design.design.design_version:
                out.append(f"golden records for {g.source_file} name another design_version")
            for r in g.records:
                where = f"golden record {r.occurrence.position}"
                for entity, rows in r.expected.items():
                    if entity not in entities:
                        out.append(f"{where}: entity {entity} is not in the reference design")
                        continue
                    names = {c.name for c in entities[entity].columns}
                    for row in rows:
                        out += [
                            f"{where}: {entity}.{c} is not in the reference design"
                            for c in row.values
                            if c not in names
                        ]
        return out


def load_suite(directory: Path) -> ReferenceSuite:
    return ReferenceSuite(
        design=ReferenceDesign.model_validate_json(
            (directory / SUITE_FILES["design"]).read_text(encoding="utf-8")
        ),
        mappings=ReferenceMappings.model_validate(_yaml(directory / SUITE_FILES["mappings"])),
        faults=Faults.model_validate(_yaml(directory / SUITE_FILES["faults"])),
        drift=DriftScenarios.model_validate(_yaml(directory / SUITE_FILES["drift"])),
    )


def load_golden(path: Path) -> GoldenRecords:
    return GoldenRecords.model_validate(_yaml(path))


def dump_yaml(model: StrictModel) -> str:
    data = model.model_dump(mode="json", by_alias=True, exclude_defaults=False)
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100)


def _yaml(path: Path) -> object:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _refuse_duplicates(field: str, values: Iterable[str]) -> None:
    repeated = sorted(v for v, n in Counter(values).items() if n > 1)
    if repeated:
        raise ValueError(f"duplicate {field}: {', '.join(repeated)}")
