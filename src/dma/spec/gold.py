"""Gold tables: a declarative aggregate over published silver (ADR-0011, contract F)."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import Field, JsonValue, model_validator

from dma.spec.base import Scalar, StrictModel
from dma.spec.names import ColumnRef, Name

FilterOp = Literal["eq", "ne", "lt", "le", "gt", "ge", "in", "is_null", "is_not_null"]
Aggregation = Literal["count", "sum", "avg", "count_distinct", "min", "max"]


class GoldJoin(StrictModel):
    """One many-to-one join from the source (fact) entity to a dimension entity."""

    to: Name
    on: tuple[tuple[Name, Name], ...] = Field(min_length=1)
    """Pairs of (fact column, dimension column)."""
    relationship_ref: str


class GoldFilter(StrictModel):
    column: ColumnRef
    op: FilterOp
    value: Scalar | tuple[Scalar, ...] | None = None

    @model_validator(mode="after")
    def _value_matches_op(self) -> Self:
        if self.op in ("is_null", "is_not_null"):
            if self.value is not None:
                raise ValueError(f"filter op {self.op} takes no value")
        elif self.op == "in":
            if not isinstance(self.value, tuple) or not self.value:
                raise ValueError("filter op in needs a non-empty list value")
        elif self.value is None or isinstance(self.value, tuple):
            raise ValueError(f"filter op {self.op} needs a single value")
        return self


class GoldGroupBy(StrictModel):
    column: ColumnRef
    as_: Name | None = Field(default=None, alias="as")

    @property
    def output(self) -> str:
        """The gold column it becomes: `as`, else the source column's own name."""
        return self.as_ or self.column.split(".")[1]


class GoldMeasure(StrictModel):
    name: Name
    agg: Aggregation
    column: ColumnRef | None = None
    """Required for every aggregation except `count`, which counts rows when omitted."""

    @model_validator(mode="after")
    def _column_unless_count(self) -> Self:
        if self.column is None and self.agg != "count":
            raise ValueError(f"measure {self.name}: {self.agg} needs a column")
        return self


class GoldTable(StrictModel):
    name: Name
    description: str = ""
    serves_questions: tuple[str, ...] = ()
    source: Name
    join: GoldJoin | None = None
    filters: tuple[GoldFilter, ...] = ()
    """Combined with AND, applied before aggregation."""
    group_by: tuple[GoldGroupBy, ...] = ()
    """The grain; empty gives one row."""
    measures: tuple[GoldMeasure, ...] = Field(min_length=1)

    def summary(self) -> str:
        """One line: what it reads, keeps, groups by and computes."""
        reads = self.source + (f" join {self.join.to}" if self.join else "")
        parts = [reads]
        if self.filters:
            parts.append("where " + " and ".join(_filter_text(f) for f in self.filters))
        if self.group_by:
            parts.append("by " + ", ".join(g.column for g in self.group_by))
        measures = (f"{m.name}={m.agg}({m.column or '*'})" for m in self.measures)
        parts.append(", ".join(measures))
        return "; ".join(parts)


def _filter_text(f: GoldFilter) -> str:
    if f.value is None:
        return f"{f.column} {f.op}"
    if isinstance(f.value, tuple):
        return f"{f.column} in ({', '.join(repr(v) for v in f.value)})"
    return f"{f.column} {f.op} {f.value!r}"


class RejectedGold(StrictModel):
    """A gold table dropped after failing validation; it never blocks silver.

    `table` is the table as the spec would hold it, when the proposal converted into one;
    `proposal` is the proposal as L3 wrote it, when it did not (a malformed table, a filter
    value that is not JSON, a table past the third). One of the two is always kept, so every
    rejected proposal stays on record with its findings."""

    table: GoldTable | None = None
    proposal: dict[str, JsonValue] | None = None
    findings: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _table_or_proposal(self) -> Self:
        if self.table is None and self.proposal is None:
            raise ValueError("a rejected gold table keeps its table or its proposal")
        return self

    @property
    def name(self) -> str:
        if self.table is not None:
            return self.table.name
        assert self.proposal is not None
        return str(self.proposal.get("name") or "(unnamed)")

    @property
    def serves_questions(self) -> tuple[str, ...]:
        if self.table is not None:
            return self.table.serves_questions
        assert self.proposal is not None
        cited = self.proposal.get("serves_questions")
        return tuple(str(q) for q in cited) if isinstance(cited, list) else ()

    def summary(self) -> str:
        """The table's one-line plan, or the proposal's source when it never converted."""
        if self.table is not None:
            return self.table.summary()
        assert self.proposal is not None
        return f"{self.proposal.get('source', '?')} (did not convert into a gold table)"


class UnansweredQuestion(StrictModel):
    question_id: str
    reason: str = ""


# --- Feature gate -----------------------------------------------------------------------------

GoldTier = Literal["P0-thin", "P0-core"]

GOLD_FEATURE_TIER: GoldTier = "P0-core"
"""The gold vocabulary the code generator implements: P0-core since T19 (#20)."""

_COMPARISONS = frozenset({"eq", "ne", "lt", "le", "gt", "ge"})
_P0_THIN_AGGREGATIONS = frozenset({"count", "sum", "avg"})


def validate_gold(table: GoldTable, tier: GoldTier = GOLD_FEATURE_TIER) -> list[str]:
    """Findings for vocabulary `table` uses beyond `tier`; empty when it is within it."""
    if tier == "P0-core":
        return []
    where = f"gold table {table.name}"
    findings: list[str] = []
    if table.join is not None:
        findings.append(f"{where}: join is not available at {tier}")
    if len(table.filters) > 1:
        findings.append(f"{where}: only one filter is available at {tier}")
    findings += [
        f"{where}: filter op {f.op} is not available at {tier}"
        for f in table.filters
        if f.op not in _COMPARISONS
    ]
    findings += [
        f"{where}: aggregation {m.agg} is not available at {tier}"
        for m in table.measures
        if m.agg not in _P0_THIN_AGGREGATIONS
    ]
    return findings
