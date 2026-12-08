"""Gold: one aggregate over one published silver entity (ADR-0011, contract F).

Generated `gold.py` describes each gold table as a `GoldPlan` of plain values; `build_table`
reads the source entity's published silver (only loaded rows reach it), applies the filters
(ANDed, before aggregation), groups by the grain and computes the measures with Spark's null
semantics. Two fail rules guard the result:

- `grain_unique`: no two rows share the `group_by` values (null is a value here, as Spark
  groups it); an empty `group_by` must give exactly one row.
- `control_total`: when a measure counts rows, its sum equals the filtered silver row count.

The output carries the group columns, the measures and `_run_id`, nothing else.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import reduce
from typing import Literal

from pyspark.sql import Column, DataFrame, Window
from pyspark.sql import functions as F

GRAIN_RULE = "grain_unique"
CONTROL_TOTAL_RULE = "control_total"
COMPARISONS = {
    "eq": lambda c, v: c == v,
    "ne": lambda c, v: c != v,
    "lt": lambda c, v: c < v,
    "le": lambda c, v: c <= v,
    "gt": lambda c, v: c > v,
    "ge": lambda c, v: c >= v,
}
AGGREGATIONS = ("count", "sum", "avg")


@dataclass(frozen=True)
class Filter:
    column: str
    op: Literal["eq", "ne", "lt", "le", "gt", "ge"]
    value: bool | int | float | str


@dataclass(frozen=True)
class Measure:
    name: str
    agg: Literal["count", "sum", "avg"]
    column: str | None  # None only for count: count rows


@dataclass(frozen=True)
class GoldPlan:
    name: str
    source: str  # the silver entity it reads
    filters: tuple[Filter, ...]
    group_by: tuple[tuple[str, str], ...]  # (silver column, output column)
    measures: tuple[Measure, ...]

    @property
    def row_count_measure(self) -> Measure | None:
        """The first measure that counts rows: the control total's subject."""
        return next((m for m in self.measures if m.agg == "count" and m.column is None), None)


@dataclass
class Judged:
    rules: list[dict]  # one result per fail rule, shaped like silver's rule results
    failures: list[str]  # why the table fails; empty when it may publish


@dataclass
class GoldResult:
    table: DataFrame
    counts: dict[str, int]  # input silver rows, rows left after the filters, gold rows
    rules: list[dict]
    failures: list[str]

    def release(self) -> None:
        """Unpersist the cached gold table once it is written."""
        self.table.unpersist()


def filter_condition(plan: GoldPlan) -> Column:
    """The plan's filters ANDed; a comparison with a null value drops the row."""
    conditions = [_compare(f) for f in plan.filters]
    return reduce(lambda a, b: a & b, conditions, F.lit(True))


def build_table(plan: GoldPlan, silver: DataFrame, run_id: str) -> GoldResult:
    """Aggregate the published silver of `plan.source` and judge the result."""
    filtered = silver.where(filter_condition(plan)).cache()
    try:
        groups = [F.col(column).alias(output) for column, output in plan.group_by]
        measures = [_measure(m) for m in plan.measures]
        table = (
            filtered.groupBy(*groups).agg(*measures) if groups else filtered.agg(*measures)
        ).withColumn("_run_id", F.lit(run_id))
        input_rows, filtered_rows = silver.count(), filtered.count()
        table = table.cache()
        gold_rows = table.count()  # materialized while the filtered rows are still cached
    finally:
        filtered.unpersist()
    judged = judge(plan, table, filtered_rows)
    counts = {"input": input_rows, "filtered": filtered_rows, "loaded": gold_rows}
    return GoldResult(table, counts, judged.rules, judged.failures)


def judge(plan: GoldPlan, table: DataFrame, filtered_rows: int) -> Judged:
    """Run the grain and control-total fail rules over a built gold table."""
    outputs = [output for _, output in plan.group_by]
    if outputs:
        holders = F.count(F.lit(1)).over(Window.partitionBy(*[F.col(c) for c in outputs]))
        broken = table.withColumn("_holders", holders).where("_holders > 1").count()
    else:
        rows = table.count()
        broken = 0 if rows == 1 else max(rows, 1)  # none at all breaks it too
    grain = ", ".join(outputs) or "(one row)"
    rules = [_result(GRAIN_RULE, "unique", grain, broken)]
    failures = [f"{GRAIN_RULE} (unique on {grain}) failed for {broken} rows"] if broken else []

    counter = plan.row_count_measure
    if counter is not None:
        summed = table.agg(F.sum(counter.name)).first()
        total = (summed[0] if summed is not None else None) or 0
        rules.append(
            _result(
                CONTROL_TOTAL_RULE, CONTROL_TOTAL_RULE, counter.name, abs(total - filtered_rows)
            )
        )
        if total != filtered_rows:
            failures.append(
                f"{CONTROL_TOTAL_RULE} ({counter.name} sums to {total}, filtered silver has "
                f"{filtered_rows} rows) failed"
            )
    return Judged(rules, failures)


def _compare(f: Filter) -> Column:
    if f.op not in COMPARISONS:
        raise ValueError(f"filter op {f.op} is not a comparison")
    return F.coalesce(COMPARISONS[f.op](F.col(f.column), F.lit(f.value)), F.lit(False))


def _measure(m: Measure) -> Column:
    if m.agg not in AGGREGATIONS:
        raise ValueError(f"measure {m.name}: aggregation {m.agg} is not available")
    if m.agg == "count":
        counted = F.count(F.lit(1)) if m.column is None else F.count(F.col(m.column))
        return counted.alias(m.name)
    if m.column is None:
        raise ValueError(f"measure {m.name}: {m.agg} needs a column")
    return getattr(F, m.agg)(F.col(m.column)).alias(m.name)


def _result(rule_id: str, kind: str, column: str, failed: int) -> dict:
    return {
        "rule_id": rule_id,
        "kind": kind,
        "column": column,
        "severity": "fail",
        "level": "table",
        "failed": failed,
    }
