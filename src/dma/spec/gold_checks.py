"""The gold validator (contract F at P0-core, ADR-0011): what a gold table must satisfy to run.

Readiness checks every gold table of a spec with it; L3 (#20) also gives it the confirmed
questions and the entities whose primary key was unique on the validation sample, so a table
must cite at least one confirmed question and may join only to such an entity.

Names follow L2's policy (`dma.spec.design_checks`): a gold table may not share a normalised
name with an entity, another gold table or a reserved table, and its output columns may not
share one with each other or a reserved metadata column. `gold_name_findings` checks a set of
tables against each other; `gold_findings` checks one.

`dependency_findings` checks a table against the silver columns that will be filled: a column
no runnable mapping fills is all null, so a table reading it would answer its question from
nulls. L4 rejects such tables; readiness refuses an approved spec that still holds one.

A table reads one source (fact) entity and, through an optional join, one dimension entity.
The join is many-to-one: it names a foreign key the source declares to the dimension, and pairs
that key's columns with the dimension's whole primary key. Columns are `entity.column` of either.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Collection, Iterable, Sequence
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from dma.spec.design_checks import RESERVED_COLUMNS, RESERVED_TABLES, normalised
from dma.spec.gold import GoldTable
from dma.spec.models import Entity
from dma.spec.operators import _NUMERIC

_INTEGER_BOUNDS = {
    "tinyint": (-(2**7), 2**7 - 1),
    "smallint": (-(2**15), 2**15 - 1),
    "int": (-(2**31), 2**31 - 1),
    "bigint": (-(2**63), 2**63 - 1),
}
_DECIMAL = re.compile(r"decimal\((\d+),(\d+)\)")
_ORDERABLE = frozenset({"string", "boolean", "date", "timestamp"})


def gold_findings(
    table: GoldTable,
    entities: Sequence[Entity],
    *,
    questions: Collection[str] | None = None,
    unique_on_sample: Collection[str] | None = None,
) -> list[str]:
    """Why `table` cannot run (or, with `questions`, does not serve the objective); empty
    when it is sound. `unique_on_sample`, when given, names the entities a join may reach."""
    by_name = {e.name: e for e in entities}
    findings = _table_name_findings(table.name, [e.name for e in entities])
    if questions is not None:
        if not table.serves_questions:
            findings.append("it cites no question; serves_questions names the ones it answers")
        findings += [
            f"{q} is not a confirmed question" for q in table.serves_questions if q not in questions
        ]
    source = by_name.get(table.source)
    if source is None:
        return [*findings, f"source {table.source} is not an entity"]
    readable = [source]
    if table.join is not None:
        problems = _join_findings(table, source, by_name, unique_on_sample)
        findings += problems
        if table.join.to in by_name and table.join.to != source.name:
            readable.append(by_name[table.join.to])
    types = {f"{e.name}.{c.name}": c.type for e in readable for c in e.columns}
    names = " or ".join(e.name for e in readable)

    def known(ref: str) -> bool:
        if ref not in types:
            findings.append(f"{ref} is not a column of {names}")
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
        problem = _aggregation_problem(measure.agg, types[measure.column])
        if problem:
            findings.append(
                f"measure {measure.name}: {problem}; {measure.column} is {types[measure.column]}"
            )
    for flt in table.filters:
        if not known(flt.column):
            continue
        values = flt.value if isinstance(flt.value, tuple) else (flt.value,)
        if flt.op in ("is_null", "is_not_null"):
            continue
        for value in values:
            problem = value_problem(types[flt.column], value)
            if problem:
                findings.append(f"filter on {flt.column}: {problem}")
    for name, n in sorted(Counter(outputs).items()):
        if n > 1:
            findings.append(f"output column {name} appears twice")
    groups: dict[str, list[str]] = {}
    for name in sorted(set(outputs)):
        groups.setdefault(normalised(name), []).append(name)
    for key, group in sorted(groups.items()):
        if len(group) > 1:
            findings.append(f"output columns {' and '.join(group)} collide once normalised ({key})")
    reserved = {normalised(c): c for c in RESERVED_COLUMNS}
    for name in sorted(set(outputs)):
        if name.startswith("_"):
            findings.append(f"output column {name} starts with '_', which is reserved for _run_id")
        elif normalised(name) in reserved:
            findings.append(
                f"output column {name} clashes with the reserved column "
                f"{reserved[normalised(name)]}"
            )
    return findings


def _table_name_findings(name: str, entity_names: Iterable[str]) -> list[str]:
    """A gold table's name against the entities' and the reserved tables', once normalised."""
    taken = {normalised(e): e for e in entity_names}
    reserved = {normalised(t): t for t in RESERVED_TABLES}
    if normalised(name) in reserved:
        return [f"{name} clashes with the reserved table name {reserved[normalised(name)]}"]
    if normalised(name) in taken:
        return [
            f"{name} collides with entity {taken[normalised(name)]} once normalised; rename "
            "the gold table"
        ]
    return []


def gold_name_findings(names: Sequence[str]) -> dict[str, list[str]]:
    """For each gold table name another table of the same set shares once normalised, why;
    every table of a colliding group gets the finding, so none of them is kept by accident."""
    groups: dict[str, list[str]] = {}
    for name in names:
        groups.setdefault(normalised(name), []).append(name)
    out: dict[str, list[str]] = {}
    for key, group in groups.items():
        if len(group) > 1:
            finding = (
                f"gold table names {' and '.join(sorted(group))} collide once normalised "
                f"({key}); give each table its own name"
            )
            for name in group:
                out.setdefault(name, []).append(finding)
    return out


def table_columns(table: GoldTable) -> list[str]:
    """Every `entity.column` the table reads: group, measure and filter columns and both
    sides of the join, in a fixed order."""
    refs = [g.column for g in table.group_by]
    refs += [m.column for m in table.measures if m.column is not None]
    refs += [f.column for f in table.filters]
    if table.join is not None:
        refs += [f"{table.source}.{fact}" for fact, _ in table.join.on]
        refs += [f"{table.join.to}.{dim}" for _, dim in table.join.on]
    return list(dict.fromkeys(refs))


def dependency_findings(table: GoldTable, filled: Collection[str]) -> list[str]:
    """The silver columns the table reads that no runnable mapping fills (`filled` holds
    `entity.column` of those that are)."""
    return [
        f"it reads {ref}, which no runnable mapping fills, so it would be all null"
        for ref in table_columns(table)
        if ref not in filled
    ]


def _join_findings(
    table: GoldTable,
    source: Entity,
    by_name: dict[str, Entity],
    unique_on_sample: Collection[str] | None,
) -> list[str]:
    join = table.join
    assert join is not None
    dimension = by_name.get(join.to)
    if dimension is None:
        return [f"join: {join.to} is not an entity"]
    if dimension.name == source.name:
        return [f"join: {source.name} cannot join to itself"]
    findings = []
    keys = {f"{source.name}.{fk.name}": fk for fk in source.foreign_keys}
    fk = keys.get(join.relationship_ref)  # exactly `source.fk`, never a bare key name
    pairs = set(join.on)
    if fk is None or fk.ref_entity != dimension.name:
        declared = ", ".join(
            f"{source.name}.{k.name}" for k in source.foreign_keys if k.ref_entity == dimension.name
        )
        findings.append(
            f"join: relationship_ref {join.relationship_ref} is not a foreign key from "
            f"{source.name} to {dimension.name}"
            + (f"; declared: {declared}" if declared else "; none is declared")
        )
    elif pairs != set(zip(fk.columns, fk.ref_columns, strict=True)):
        findings.append(
            f"join: on must pair {', '.join(fk.columns)} with {', '.join(fk.ref_columns)}, "
            f"as foreign key {join.relationship_ref} does"
        )
    if {d for _, d in pairs} != set(dimension.primary_key):
        findings.append(
            f"join: it is many-to-one only on {dimension.name}'s whole primary key "
            f"({', '.join(dimension.primary_key)})"
        )
    if unique_on_sample is not None and dimension.name not in unique_on_sample:
        findings.append(
            f"join: {dimension.name}'s primary key was not unique on the validation sample, so "
            "the join could multiply rows"
        )
    columns = {c.name: c.type for c in source.columns}
    dim_columns = {c.name: c.type for c in dimension.columns}
    for fact, dim in sorted(pairs):
        if fact not in columns:
            findings.append(f"join: {fact} is not a column of {source.name}")
        elif dim not in dim_columns:
            findings.append(f"join: {dim} is not a column of {dimension.name}")
        elif columns[fact] != dim_columns[dim]:
            findings.append(
                f"join: {source.name}.{fact} is {columns[fact]} but {dimension.name}.{dim} is "
                f"{dim_columns[dim]}"
            )
    return findings


def _aggregation_problem(agg: str, column_type: str) -> str | None:
    if agg in ("sum", "avg") and not _NUMERIC.fullmatch(column_type):
        return f"{agg} needs a numeric column"
    if agg in ("min", "max") and not (_NUMERIC.fullmatch(column_type) or column_type in _ORDERABLE):
        return f"{agg} needs a number, text, boolean, date or timestamp column"
    if agg in ("count", "count_distinct") and column_type.startswith("array<"):
        return f"{agg} needs a column that is not an array"
    return None


def value_problem(column_type: str, value: object) -> str | None:
    """Why a comparison value does not fit its column; None when it does."""
    if _NUMERIC.fullmatch(column_type):
        if isinstance(value, bool) or not isinstance(value, int | float):
            return f"a {column_type} column compares with a number"
        return _number_problem(column_type, value)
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


def _number_problem(column_type: str, value: int | float) -> str | None:
    """Why a number cannot stand for a value of the column, as a Spark literal compared with
    it under ANSI; None when it can. Integer columns take integers in their range, decimal
    columns numbers their precision and scale hold exactly, float and double any finite
    number (JSON holds no other)."""
    if column_type in _INTEGER_BOUNDS:
        low, high = _INTEGER_BOUNDS[column_type]
        if not isinstance(value, int):
            return f"a {column_type} column compares with a whole number, not {value!r}"
        if not low <= value <= high:
            return f"{value} is outside the {column_type} range {low} to {high}"
        return None
    if (match := _DECIMAL.fullmatch(column_type)) is not None:
        precision, scale = int(match[1]), int(match[2])
        try:
            exact = Decimal(str(value))
        except InvalidOperation:
            return f"{value!r} is not a decimal number"
        sign, digits, exponent = exact.normalize().as_tuple()
        assert isinstance(exponent, int)
        fraction = max(0, -exponent)
        whole = max(0, len(digits) + exponent) if exact != 0 else 0
        if fraction > scale or whole > precision - scale:
            return f"{value!r} does not fit {column_type} exactly"
        return None
    if isinstance(value, int) and abs(value) > 2**63 - 1:
        return f"{value} is too large for a Spark literal"
    return None
