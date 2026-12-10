"""The gold validator (contract F at P0-core, ADR-0011): what a gold table must satisfy to run.

Readiness checks every gold table of a spec with it; L3 (#20) also gives it the confirmed
questions and the entities whose primary key was unique on the validation sample, so a table
must cite at least one confirmed question and may join only to such an entity.

A table reads one source (fact) entity and, through an optional join, one dimension entity.
The join is many-to-one: it names a foreign key the source declares to the dimension, and pairs
that key's columns with the dimension's whole primary key. Columns are `entity.column` of either.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Collection, Sequence
from datetime import date, datetime

from dma.spec.gold import GoldTable
from dma.spec.models import Entity
from dma.spec.operators import _NUMERIC

RESERVED_TABLES = frozenset({"bronze"})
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
    findings = []
    if table.name in RESERVED_TABLES or table.name in by_name:
        findings.append(f"{table.name} is already a table name; rename the gold table")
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
    for name in sorted(set(outputs)):
        if name.startswith("_"):
            findings.append(f"output column {name} starts with '_', which is reserved for _run_id")
    return findings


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
    keys = {fk.name: fk for fk in source.foreign_keys}
    fk_name = join.relationship_ref.removeprefix(f"{source.name}.")
    fk = keys.get(fk_name)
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
