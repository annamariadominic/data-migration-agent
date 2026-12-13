"""The MigrationSpec: a versioned, immutable JSON document (ADR-0006).

The design (`TargetDesign`, frozen per `design_version`) and the mappings are separate
collections; mappings are a flat list linked to the design by `target` + `design_version`.
There is no bronze section: bronze is derived from `source` and the contract. Fields that
P0-core stages fill in are optional with defaults, so a hand-written spec validates.

JSON is the canonical serialisation: `to_json` writes sorted keys, two-space indentation and a
trailing newline, so a spec read back and written again is byte-identical.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable
from typing import Annotated, Any, Literal, Self

from pydantic import Field, JsonValue, model_validator

from dma.spec.base import StrictModel
from dma.spec.evidence import SIGNALS, Evidence, EvidenceProvenance, MandatoryReason
from dma.spec.gold import GoldTable, RejectedGold, UnansweredQuestion, validate_gold
from dma.spec.names import ColumnRef, ColumnType, MappingId, Name, RuleId, TableOrColumnRef
from dma.spec.operators import _NUMERIC, OperatorCall, compile_pattern
from dma.spec.paths import RootPath, SpecPath

MODEL_VERSION: Literal[1] = 1


# --- Source -----------------------------------------------------------------------------------


class Source(StrictModel):
    source_id: str
    record_format: Literal["jsonl"] = "jsonl"
    contract_id: str
    schema_fingerprint: str


# --- Design -----------------------------------------------------------------------------------


class RootRowSource(StrictModel):
    kind: Literal["root"] = "root"


class ExplodeRowSource(StrictModel):
    kind: Literal["explode"] = "explode"
    path: RootPath
    pre_transform: OperatorCall | None = None


RowSource = Annotated[RootRowSource | ExplodeRowSource, Field(discriminator="kind")]


class Dedup(StrictModel):
    keys: tuple[Name, ...] | None = None
    """None means the primary key."""
    keep: Literal["first_by_src_ordinal"] = "first_by_src_ordinal"


class ForeignKey(StrictModel):
    name: Name
    columns: tuple[Name, ...] = Field(min_length=1)
    ref_entity: Name
    ref_columns: tuple[Name, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _columns_pair_up(self) -> Self:
        if len(self.columns) != len(self.ref_columns):
            raise ValueError(f"foreign key {self.name}: columns and ref_columns differ in length")
        return self


MAX_ACCEPTED_VALUES = 50


class ExpectedDomain(StrictModel):
    """The values a column should hold, as facets the value signature checks on sample
    outputs (ADR-0018). Every facet is optional; a domain with none declares nothing.

    - `min` / `max`: a numeric range, inclusive, for numeric columns;
    - `accepted_values`: at most 50 values, compared with the output written as a string;
    - `pattern`: a (Java) regular expression the whole value matches, for string columns;
    - `cardinality`: `unique` (every value distinct), `low` (a few values cover nearly every
      row) or `high` (most values distinct)."""

    min: float | None = None
    max: float | None = None
    accepted_values: tuple[str, ...] | None = Field(default=None, max_length=MAX_ACCEPTED_VALUES)
    pattern: str | None = None
    cardinality: Literal["unique", "low", "high"] | None = None

    @model_validator(mode="after")
    def _facets_are_sound(self) -> Self:
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError(f"domain min {self.min} is above its max {self.max}")
        if self.pattern is not None:
            try:
                compile_pattern(self.pattern)
            except re.error as exc:
                raise ValueError(f"domain pattern {self.pattern!r} does not parse: {exc}") from None
        return self

    def facets(self) -> tuple[str, ...]:
        """The declared facets, in a fixed order: range, accepted_values, pattern,
        cardinality."""
        declared = {
            "range": self.min is not None or self.max is not None,
            "accepted_values": bool(self.accepted_values),
            "pattern": self.pattern is not None,
            "cardinality": self.cardinality is not None,
        }
        return tuple(name for name, on in declared.items() if on)


class Column(StrictModel):
    name: Name
    type: ColumnType
    nullable: bool = True
    description: str = ""
    semantic_role: str | None = None
    expected_domain: str | None = None
    """The domain in words, for people and prompts."""
    domain: ExpectedDomain | None = None
    """The domain as facets the value signature can check; None declares none."""
    source_hints: tuple[SpecPath, ...] = ()

    @model_validator(mode="after")
    def _domain_fits_the_type(self) -> Self:
        domain = self.domain
        if domain is None:
            return self
        if "range" in domain.facets() and not _NUMERIC.fullmatch(self.type):
            raise ValueError(
                f"column {self.name} ({self.type}): a domain range (min/max) needs a numeric column"
            )
        if domain.pattern is not None and self.type != "string":
            raise ValueError(
                f"column {self.name} ({self.type}): a domain pattern needs a string column"
            )
        return self


class Entity(StrictModel):
    name: Name
    description: str = ""
    row_source: RowSource
    grain: str = ""
    primary_key: tuple[Name, ...] = Field(min_length=1)
    dedup: Dedup | None = None
    foreign_keys: tuple[ForeignKey, ...] = ()
    columns: tuple[Column, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _column_names_are_unique(self) -> Self:
        _refuse_duplicates(f"column in entity {self.name}", (c.name for c in self.columns))
        return self


class DesignValidation(StrictModel):
    status: Literal["passed", "failed", "overridden"]
    findings: tuple[str, ...] = ()
    reason: str | None = None
    who: str | None = None

    @model_validator(mode="after")
    def _override_has_reason(self) -> Self:
        if self.status == "overridden" and not self.reason:
            raise ValueError("an overridden design validation needs a reason")
        return self


class TargetDesign(StrictModel):
    design_version: int = Field(ge=1)
    validation: DesignValidation | None = None
    entities: tuple[Entity, ...] = Field(min_length=1)
    gold: tuple[GoldTable, ...] = ()
    rejected_gold: tuple[RejectedGold, ...] = ()
    unanswered_questions: tuple[UnansweredQuestion, ...] = ()

    @model_validator(mode="after")
    def _names_are_unique(self) -> Self:
        _refuse_duplicates("entity name", (e.name for e in self.entities))
        _refuse_duplicates("gold table name", (g.name for g in self.gold))
        return self

    @model_validator(mode="after")
    def _gold_within_feature_gate(self) -> Self:
        findings = [f for table in self.gold for f in validate_gold(table)]
        if findings:
            raise ValueError("; ".join(findings))
        return self


# --- Mappings ---------------------------------------------------------------------------------

ReviewStatus = Literal[
    "needs_review", "provisionally_accepted", "approved", "edited", "rejected", "blocked"
]


class Review(StrictModel):
    status: ReviewStatus = "needs_review"
    reviewer: str | None = None
    """Who set the status; `hand_written` for hand-written specs."""
    note: str | None = None
    representation_accepted: str | None = None
    """The justification with which a person approved the mapping despite its target-quality
    level (`accept_representation`, ADR-0025)."""


class Alternative(StrictModel):
    source_paths: tuple[SpecPath, ...] = ()
    transform: tuple[OperatorCall, ...] = ()
    rationale: str | None = None


class Mapping(StrictModel):
    mapping_id: MappingId
    target: ColumnRef
    design_version: int = Field(ge=1)
    source_paths: tuple[SpecPath, ...] = ()
    transform: tuple[OperatorCall, ...] = ()
    """Applied in order to `source_paths[0]`; empty means identity (ADR-0008)."""
    unsupported: str | None = None
    """Why no executable transform exists, when that is the case."""
    rationale: str | None = None
    alternatives: tuple[Alternative, ...] = ()
    proposer_confidence: Literal["high", "medium", "low"] | None = None
    evidence: Evidence | None = None
    """Sample-execution and verifier evidence (T20); None until gathered, and for mappings
    that cannot run (blocked or unsupported)."""
    score: int | None = Field(default=None, ge=0, le=100)
    """The evidence score (T21): the evidence's points; None without evidence."""
    mandatory_review: tuple[MandatoryReason, ...] = ()
    """The conditions that force explicit review, whatever the score."""
    refinement: str | None = None
    """A suggested change when a confident mapping fails on a small, patterned subset of the
    data (an empty string, a sentinel, another date format). The score is not lowered."""
    review: Review = Review()
    invalid: str | None = None
    """Why spec validity blocks the mapping, kept apart from its review status: a person may
    reject a blocked mapping, but no review action makes it executable."""

    @model_validator(mode="before")
    @classmethod
    def _blocked_is_invalid(cls, data: Any) -> Any:
        if not isinstance(data, dict) or data.get("invalid") is not None:
            return data
        review = data.get("review")
        if isinstance(review, Review):
            review = review.model_dump()
        if isinstance(review, dict) and review.get("status") == "blocked":
            return {**data, "invalid": review.get("note") or "blocked by spec validity"}
        return data

    @property
    def coverage(self) -> int | None:
        """Evidence coverage: how many of the five signals were assessed."""
        return None if self.evidence is None else len(self.evidence.assessed)

    @property
    def coverage_text(self) -> str:
        n = self.coverage
        return "no evidence" if n is None else f"{n} of {len(SIGNALS)} signals assessed"

    @model_validator(mode="after")
    def _input_unless_unsupported(self) -> Self:
        if self.unsupported is None and not self.source_paths:
            raise ValueError(
                f"mapping {self.mapping_id} needs a source path or an unsupported reason"
            )
        if self.unsupported is not None and self.transform:
            raise ValueError(f"mapping {self.mapping_id} is unsupported, so it takes no transform")
        return self


# --- Rules, dispositions, change log ----------------------------------------------------------

RuleKind = Literal[
    "not_null", "unique", "range", "accepted_values", "regex", "grain", "join_row_count"
]


class QualityRule(StrictModel):
    rule_id: RuleId
    target: TableOrColumnRef
    kind: RuleKind
    params: dict[str, JsonValue] = {}
    severity: Literal["warn", "quarantine", "fail"]
    allow_null: bool = False
    """Whether a null value passes; missing values are judged by `not_null` rules alone."""
    origin: Literal["hand_written", "agent", "generated"] = "hand_written"
    rationale: str | None = None


class SourceDisposition(StrictModel):
    path: RootPath
    status: Literal["unmapped", "excluded", "unsupported"]
    reason: str


class ChangeLogEntry(StrictModel):
    spec_version: int = Field(ge=1)
    summary: str
    approval_ids: tuple[str, ...] = ()


# --- The spec ---------------------------------------------------------------------------------


class MigrationSpec(StrictModel):
    model_version: Literal[1] = MODEL_VERSION
    spec_version: int = Field(ge=1)
    parent_version: int | None = Field(default=None, ge=1)
    status: Literal["draft", "in_review", "approved", "superseded"] = "draft"
    origin: Literal["hand_written", "agent", "reference"]
    source: Source
    objective_ref: int | None = Field(default=None, ge=1)
    """The objective version (`objectives/v<NNN>.json`) the spec was designed for."""
    design: TargetDesign
    mappings: tuple[Mapping, ...] = ()
    rules: tuple[QualityRule, ...] = ()
    source_dispositions: tuple[SourceDisposition, ...] = ()
    change_log: tuple[ChangeLogEntry, ...] = ()
    review_mode: Literal["assisted", "strict"] | None = None
    """The review mode the mappings were routed under; None for a hand-written spec."""
    evidence_provenance: EvidenceProvenance | None = None
    """What the mappings' evidence was gathered from (agent specs); None otherwise."""

    @model_validator(mode="after")
    def _ids_are_unique(self) -> Self:
        _refuse_duplicates("mapping_id", (m.mapping_id for m in self.mappings))
        _refuse_duplicates("rule_id", (r.rule_id for r in self.rules))
        return self

    @classmethod
    def from_json(cls, text: str | bytes) -> MigrationSpec:
        # Pydantic's JSON parser lets NaN and Infinity into free-form JSON fields; refuse them.
        json.loads(text, parse_constant=_refuse_non_finite)
        return cls.model_validate_json(text)

    def to_json(self) -> str:
        data = self.model_dump(mode="json", by_alias=True)
        return (
            json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
        )


def _refuse_non_finite(token: str) -> float:
    raise ValueError(f"spec JSON holds {token}, which is not valid JSON")


def _refuse_duplicates(field: str, values: Iterable[str]) -> None:
    repeated = sorted(v for v, n in Counter(values).items() if n > 1)
    if repeated:
        raise ValueError(f"duplicate {field}: {', '.join(repeated)}")


EXECUTABLE_REVIEW_STATUSES: frozenset[ReviewStatus] = frozenset(
    {"approved", "provisionally_accepted", "edited"}
)


def eligible_to_execute(spec: MigrationSpec, mapping: Mapping) -> bool:
    """The one rule for whether a mapping runs (ADR-0006): a supported mapping with an
    executable review status AND final approval of the spec version holding it. There is no
    other path to execution; an unsupported mapping has nothing to run and one spec validity
    blocked never runs, whatever its review."""
    return (
        mapping.unsupported is None
        and mapping.invalid is None
        and mapping.review.status in EXECUTABLE_REVIEW_STATUSES
        and spec.status == "approved"
    )


def executable_mappings(spec: MigrationSpec) -> list[Mapping]:
    """The mappings that run, in mapping_id order."""
    return sorted(
        (m for m in spec.mappings if eligible_to_execute(spec, m)), key=lambda m: m.mapping_id
    )
