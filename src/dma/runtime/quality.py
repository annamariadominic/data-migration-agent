"""Silver quality: rules, quarantine, dedup and the disposition ledger (ADR-0004, ADR-0009).

Generated `silver.py` describes each entity with literal rules and step columns, then calls
`build_entity`, which runs the fixed silver order:

1. parse gate: a record `json.loads` refused is quarantined as `parse_error`
2. row source: root entities, one row per record
3. mappings as step columns; a failed step is `transform_failed:<mapping_id>:<op>`
4. row rules, each compiled to an expression that is always true or false
5. severity split: a quarantine- or fail-severity failure (or a failed step) quarantines the
   row with every rule it failed; warn failures are counted and the row stays
6. dedup on the surviving rows, `first_by_src_ordinal`
7. table rules, with a non-null, unique primary key as a fail-severity post-condition
8. counts and the ledger: one row per (run, ingest id, table)

A fail-severity failure, at row or table level, fails the table. Nothing here raises for bad
data; only a broken plan or Spark itself raises.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from pyspark.sql import Column, DataFrame, Window
from pyspark.sql import functions as F

PARSE_ERROR = "parse_error"
METADATA = ("_ingest_id", "_src_ordinal", "_batch_id", "_run_id")
PRIMARY_KEY_RULE = "primary_key_unique"
SEVERITIES = ("warn", "quarantine", "fail")
LEDGER_COLUMNS = (
    "run_id",
    "ingest_id",
    "target_table",
    "expected_rows",
    "loaded_rows",
    "quarantined_rows",
    "deduplicated_rows",
    "excluded_rows",
    "outcome",
)


# --- rule expressions: valid = (value IS NULL AND allow_null) OR coalesce(condition, false) ---


def valid(value: Column, condition: Column, allow_null: bool) -> Column:
    """The one null-safe shape every rule takes; never null itself."""
    return (value.isNull() & F.lit(allow_null)) | F.coalesce(condition, F.lit(False))


def not_null(value: Column, allow_null: bool = False) -> Column:
    return valid(value, value.isNotNull(), allow_null)


def in_range(
    value: Column, min: float | None = None, max: float | None = None, allow_null: bool = False
) -> Column:
    """Inclusive bounds; either may be left open."""
    condition = F.lit(True)
    if min is not None:
        condition = condition & (value >= F.lit(min))
    if max is not None:
        condition = condition & (value <= F.lit(max))
    return valid(value, condition, allow_null)


def unique(columns: Sequence[str], allow_null: bool = False) -> Column:
    """True for a row whose key no other row of the table holds. A key with any null part is
    a null value: it passes only when `allow_null`. Window functions make this a table rule."""
    key = F.struct(*[F.col(c) for c in columns])
    has_null = F.lit(False)
    for c in columns:
        has_null = has_null | F.col(c).isNull()
    holders = F.count(F.lit(1)).over(Window.partitionBy(*[F.col(c) for c in columns]))
    value = F.when(~has_null, key)
    return valid(value, F.when(~has_null, holders == 1), allow_null)


# --- an entity's plan, as generated silver.py writes it --------------------------------------


@dataclass(frozen=True)
class Rule:
    rule_id: str
    kind: str
    column: str  # the target column, or the key columns joined by ", " for a table rule
    severity: str  # warn | quarantine | fail
    valid: Column

    @property
    def reason(self) -> str:
        return f"{self.rule_id}: {self.kind} failed on {self.column}"


@dataclass(frozen=True)
class StepCheck:
    reason: str  # transform_failed:<mapping_id>:<op>
    column: str  # the target column whose chain failed
    failed: Column  # input not null and output null


@dataclass(frozen=True)
class OutputColumn:
    name: str
    type: str
    value: Column | None  # the last step column; None when no mapping fills it


@dataclass(frozen=True)
class EntityPlan:
    name: str
    steps: Callable[[DataFrame], DataFrame]
    columns: tuple[OutputColumn, ...]
    checks: tuple[StepCheck, ...]
    row_rules: tuple[Rule, ...]
    table_rules: tuple[Rule, ...]
    primary_key: tuple[str, ...]
    dedup_keys: tuple[str, ...] | None


@dataclass
class EntityResult:
    silver: DataFrame
    quarantine: DataFrame
    ledger: DataFrame
    counts: dict[str, int]
    rules: list[dict]  # one result per rule: id, kind, column, severity, failed rows
    failures: list[str]  # why the table fails; empty when it may publish
    cached: tuple[DataFrame, ...] = ()

    def release(self) -> None:
        """Unpersist the frames the build cached, once its outputs are written."""
        for df in self.cached:
            df.unpersist()


# --- the build -------------------------------------------------------------------------------


def build_entity(plan: EntityPlan, parsed: DataFrame) -> EntityResult:
    """Run the silver order for one root entity over the parsed bronze rows."""
    for rule in (*plan.row_rules, *plan.table_rules):
        if rule.severity not in SEVERITIES:
            raise ValueError(f"rule {rule.rule_id} has unknown severity {rule.severity!r}")
    names = [c.name for c in plan.columns]

    # 1-2. parse gate and row source
    gate = parsed.where(F.col("_parse_error").isNotNull())
    rows = plan.steps(parsed.where(F.col("_parse_error").isNull()))

    # 3. mappings: typed columns, with every failed step named
    step_failures = _named(
        [(F.lit(c.reason), c.failed) for c in plan.checks],
        [(F.lit(f"{c.reason}: {c.column} did not convert"), c.failed) for c in plan.checks],
    )
    typed = rows.select(
        *[_typed(c) for c in plan.columns],
        *METADATA,
        "_raw",
        step_failures[0].alias("_step_rule_ids"),
        step_failures[1].alias("_step_reasons"),
    )

    # 4-5. row rules and the severity split
    blocking = [r for r in plan.row_rules if r.severity != "warn"]
    rule_failures = _named(
        [(F.lit(r.rule_id), ~r.valid) for r in blocking],
        [(F.lit(r.reason), ~r.valid) for r in blocking],
    )
    judged = (
        typed.withColumn("_rule_ids", F.concat("_step_rule_ids", rule_failures[0]))
        .withColumn("_reasons", F.concat("_step_reasons", rule_failures[1]))
        .withColumn("_quarantined", F.size("_rule_ids") > 0)
    )
    for rule in plan.row_rules:
        judged = judged.withColumn(_flag(rule), ~rule.valid)
    judged = judged.cache()

    rule_counts = _row_rule_counts(judged, plan)
    quarantine = _quarantine(judged.where("_quarantined"), gate, plan)
    survivors = judged.where(~F.col("_quarantined")).select(*names, *METADATA)

    # 6. dedup on survivors
    losers = survivors.limit(0).select("_ingest_id")
    if plan.dedup_keys is not None:
        survivors, losers = _dedup(survivors, plan.dedup_keys)
    survivors = survivors.cache()

    # 7. table rules, the primary key's uniqueness first
    table_rules = list(plan.table_rules)
    if plan.primary_key:
        key_valid = unique(plan.primary_key, allow_null=False)  # a null key fails too
        pk = Rule(PRIMARY_KEY_RULE, "unique", ", ".join(plan.primary_key), "fail", key_valid)
        table_rules.insert(0, pk)
    # window functions may not sit in a WHERE: evaluate each rule as a column first
    table_counts = {
        r.rule_id: survivors.withColumn("_valid", r.valid).where(~F.col("_valid")).count()
        for r in table_rules
    }

    # 8. counts and the ledger
    gate_count = gate.count()
    transform_failed = judged.where(F.size("_step_rule_ids") > 0).count()
    quarantined = judged.where("_quarantined").count() + gate_count
    deduplicated = losers.count()
    loaded = survivors.count()
    results = [_result(r, "row", rule_counts[r.rule_id]) for r in plan.row_rules] + [
        _result(r, "table", table_counts[r.rule_id]) for r in table_rules
    ]
    failures = [
        f"{r['rule_id']} ({r['kind']} on {r['column']}) failed for {r['failed']} rows"
        for r in results
        if r["severity"] == "fail" and r["failed"]
    ]
    counts = {
        "input": gate_count + judged.count(),
        "parse_errors": gate_count,
        "transform_failed": transform_failed,
        "quarantined": quarantined,
        "deduplicated": deduplicated,
        "loaded": loaded,
    }
    ledger = _ledger(plan.name, parsed, survivors, quarantine, losers)
    silver = survivors.select(
        *names, *METADATA, *(["_merged_ingest_ids"] if plan.dedup_keys is not None else [])
    )
    return EntityResult(
        silver, quarantine, ledger, counts, results, failures, cached=(judged, survivors)
    )


def check_ledger(ledger: DataFrame, bronze: DataFrame, table: str) -> list[str]:
    """Invariant 1, parent completeness: every bronze `_ingest_id` has exactly one ledger row
    for the table. Returns the breaches; empty when it holds."""
    ids = bronze.select(F.col("_ingest_id").alias("ingest_id")).distinct()
    rows = ledger.where(F.col("target_table") == table).groupBy("ingest_id").count()
    missing = ids.join(rows, "ingest_id", "left_anti").count()
    repeated = rows.where(F.col("count") > 1).count()
    unknown = rows.join(ids, "ingest_id", "left_anti").count()
    breaches = []
    if missing:
        breaches.append(f"{missing} bronze records have no ledger row for {table}")
    if repeated:
        breaches.append(f"{repeated} bronze records have more than one ledger row for {table}")
    if unknown:
        breaches.append(f"{unknown} ledger rows for {table} name no bronze record")
    return breaches


# --- helpers ---------------------------------------------------------------------------------


def _typed(column: OutputColumn) -> Column:
    """The mapped value (readiness proved it has the column's type), or a typed null."""
    if column.value is None:
        return F.lit(None).cast(column.type).alias(column.name)
    return column.value.alias(column.name)


def _named(ids: list[tuple[Column, Column]], reasons: list[tuple[Column, Column]]):
    """Two string arrays, the ids and the reasons of the checks that failed, in plan order."""

    def failed(pairs: list[tuple[Column, Column]]) -> Column:
        if not pairs:
            return F.array().cast("array<string>")
        marks = F.array(*[F.when(flag, label) for label, flag in pairs])
        return F.filter(marks, lambda x: x.isNotNull())

    return failed(ids), failed(reasons)


def _flag(rule: Rule) -> str:
    return f"_failed_{rule.rule_id}"


def _row_rule_counts(judged: DataFrame, plan: EntityPlan) -> dict[str, int]:
    if not plan.row_rules:
        return {}
    sums = [F.sum(F.col(_flag(r)).cast("long")).alias(r.rule_id) for r in plan.row_rules]
    row = judged.agg(*sums).first()
    assert row is not None
    return {r.rule_id: int(row[r.rule_id] or 0) for r in plan.row_rules}


def _quarantine(bad: DataFrame, gate: DataFrame, plan: EntityPlan) -> DataFrame:
    """Every quarantined row: its rule ids, its reason, its typed values and its raw text."""
    names = [c.name for c in plan.columns]
    rejected = bad.select(
        *METADATA,
        "_rule_ids",
        F.concat_ws("; ", "_reasons").alias("_reason"),
        *names,
        "_raw",
    )
    unparsed = gate.select(
        *METADATA,
        F.array(F.lit(PARSE_ERROR)).alias("_rule_ids"),
        F.concat(F.lit(f"{PARSE_ERROR}: "), F.col("_parse_error")).alias("_reason"),
        *[F.lit(None).cast(c.type).alias(c.name) for c in plan.columns],
        "_raw",
    )
    return rejected.unionByName(unparsed)


def _dedup(df: DataFrame, keys: Sequence[str]) -> tuple[DataFrame, DataFrame]:
    """Keep the first row per key by `_src_ordinal`; the survivor lists the others in
    `_merged_ingest_ids`. Rows with a null key part are never merged. Returns the survivors
    and the losers' ingest ids."""
    complete = F.lit(True)
    for key in keys:
        complete = complete & F.col(key).isNotNull()
    # typed keys group as Spark compares them (-0.0 = 0.0); a row with a null key part is
    # its own group, told apart by its ingest id
    group = Window.partitionBy(
        *[F.col(k) for k in keys], F.when(~complete, F.col("_ingest_id")).alias("_alone")
    )
    ranked = df.withColumn("_rank", F.row_number().over(group.orderBy("_src_ordinal"))).withColumn(
        "_group_ids", F.array_sort(F.collect_list("_ingest_id").over(group))
    )
    survivors = (
        ranked.where(F.col("_rank") == 1)
        .withColumn("_merged_ingest_ids", F.array_remove("_group_ids", F.col("_ingest_id")))
        .drop("_rank", "_group_ids")
    )
    losers = ranked.where(F.col("_rank") > 1).select("_ingest_id")
    return survivors, losers


def _result(rule: Rule, level: str, failed: int) -> dict:
    return {
        "rule_id": rule.rule_id,
        "kind": rule.kind,
        "column": rule.column,
        "severity": rule.severity,
        "level": level,
        "failed": failed,
    }


def _ledger(
    table: str,
    parsed: DataFrame,
    survivors: DataFrame,
    quarantine: DataFrame,
    losers: DataFrame,
) -> DataFrame:
    """One row per bronze record for this table, with its rows by outcome. Root entities
    expect one row per record."""
    outcomes = (
        survivors.select("_ingest_id", F.lit("loaded").alias("_outcome"))
        .unionByName(quarantine.select("_ingest_id", F.lit("quarantined").alias("_outcome")))
        .unionByName(losers.select("_ingest_id", F.lit("deduplicated").alias("_outcome")))
    )
    counted = outcomes.groupBy("_ingest_id").agg(
        *[
            F.sum((F.col("_outcome") == kind).cast("long")).alias(f"{kind}_rows")
            for kind in ("loaded", "quarantined", "deduplicated")
        ]
    )
    ledger = (
        parsed.select("_ingest_id", "_run_id")
        .join(counted, "_ingest_id", "full_outer")
        .fillna(0, subset=["loaded_rows", "quarantined_rows", "deduplicated_rows"])
        .select(
            F.col("_run_id").alias("run_id"),
            F.col("_ingest_id").alias("ingest_id"),
            F.lit(table).alias("target_table"),
            F.lit(1).cast("long").alias("expected_rows"),
            "loaded_rows",
            "quarantined_rows",
            "deduplicated_rows",
            F.lit(0).cast("long").alias("excluded_rows"),
        )
    )
    expected = F.col("expected_rows")
    outcome = (
        F.when(expected == 0, F.lit("none_expected"))
        .when(F.col("loaded_rows") == expected, F.lit("all_loaded"))
        .when(F.col("quarantined_rows") == expected, F.lit("all_quarantined"))
        .when(F.col("deduplicated_rows") == expected, F.lit("all_deduplicated"))
        .otherwise(F.lit("mixed"))
    )
    return ledger.withColumn("outcome", outcome).select(*LEDGER_COLUMNS)
