"""Silver quality: rules, quarantine, dedup and the disposition ledger (ADR-0004, ADR-0009).

Generated `silver.py` describes each entity with literal rules and step columns, then calls
`build_entity`, which runs the fixed silver order:

1. parse gate: a record `json.loads` refused is quarantined as `parse_error`
2. row source: one row per record for a root entity; for an exploded entity, one row per
   element (`posexplode_outer`, then a filter), so a null or empty array expects no rows. A
   pre-transform that cannot make the array quarantines the record as one row,
   `transform_failed:row_source:<op>`
3. mappings as step columns; a failed step is `transform_failed:<mapping_id>:<op>`
4. row rules, each compiled to an expression that is always true or false
5. severity split: a quarantine- or fail-severity failure (or a failed step) quarantines the
   row with every rule it failed; warn failures are counted and the row stays. An exploded
   row whose owner's row in the same record is quarantined is quarantined with it,
   `parent_quarantined:<owner>`; one whose owner left no valid disposition for the record is
   quarantined as `parent_unknown:<owner>` and fails the table (ADR-0022)
6. dedup on the surviving rows, `first_by_src_ordinal`; an exploded row whose owner's row in
   the same record was deduplicated is discarded with it, outside any key group. Every
   discarded row goes to the dedup log with its disposition and the occurrence kept instead
7. table rules, with a non-null, unique primary key as a fail-severity post-condition
8. counts and the ledger: one row per (run, ingest id, table), expecting 1 row for a root
   entity and the array's length for an exploded one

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
SRC_POS = "_src_pos"  # an exploded row's position in its array
UNKNOWN_KEYS = "_unknown_keys"  # `<mapping_id>:<key>` for keys parse_embedded did not read
PRIMARY_KEY_RULE = "primary_key_unique"
PARENT_QUARANTINED = "parent_quarantined"  # parent_quarantined:<owner>
PARENT_UNKNOWN = "parent_unknown"  # parent_unknown:<owner>: its disposition is missing or invalid
PARENT_DEDUPLICATED = "parent_deduplicated"  # parent_deduplicated:<owner>, in the dedup log
DUPLICATE = "duplicate"  # an ordinary dedup loser, in the dedup log
ROOT_OUTCOMES = ("all_loaded", "all_quarantined", "all_deduplicated")  # a root's one row
DEDUP_LOG = ("_disposition", "_reason", "_retained_ingest_id")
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


def accepted_values(value: Column, values: Sequence[object], allow_null: bool = False) -> Column:
    """The value is one of `values`."""
    return valid(value, value.isin(*values), allow_null)


def matches(value: Column, pattern: str, allow_null: bool = False) -> Column:
    """The whole value matches `pattern` (a Java regular expression)."""
    return valid(value, value.rlike(f"\\A(?:{pattern})\\z"), allow_null)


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
class ExplodeSource:
    """An exploded entity's rows: one per element of `array`. With a pre-transform, `input`
    is its input and `reason` names the failure when it gives no array for a value."""

    array: Column
    input: Column | None = None
    reason: str | None = None  # transform_failed:row_source:<op>


@dataclass(frozen=True)
class Diagnostic:
    """Keys a mapping's parse_embedded left out: an array of strings per row."""

    mapping_id: str
    keys: Column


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
    row_source: ExplodeSource | None = None  # None: one row per record
    diagnostics: tuple[Diagnostic, ...] = ()
    owner: str | None = None
    """The root entity whose row in a record decides this entity's rows from it: for an
    exploded entity, the one root its foreign keys reach (`dma.spec.rules.owner`). None for
    a root entity (ADR-0022)."""

    @property
    def metadata(self) -> tuple[str, ...]:
        """The metadata columns its silver and quarantine rows carry."""
        extra = (SRC_POS,) if self.row_source is not None else ()
        return (*METADATA, *extra, *((UNKNOWN_KEYS,) if self.diagnostics else ()))


@dataclass(frozen=True)
class OwnerDispositions:
    """What the owner's own build left, as the runner validated and published it: its ledger
    (each record's outcome) and its silver rows (`_merged_ingest_ids` names, for each
    deduplicated record, the occurrence kept instead)."""

    entity: str
    ledger: DataFrame
    silver: DataFrame


@dataclass
class EntityResult:
    silver: DataFrame
    quarantine: DataFrame
    ledger: DataFrame
    counts: dict[str, int]
    rules: list[dict]  # one result per rule: id, kind, column, severity, failed rows
    failures: list[str]  # why the table fails; empty when it may publish
    dedup_log: DataFrame | None = None
    """Every row dedup discarded: its metadata, `_disposition` (`duplicate` or
    `parent_deduplicated:<owner>`), `_reason`, `_retained_ingest_id` and its values."""
    cached: tuple[DataFrame, ...] = ()

    def release(self) -> None:
        """Unpersist the frames the build cached, once its outputs are written."""
        for df in self.cached:
            df.unpersist()


# --- the build -------------------------------------------------------------------------------


def build_entity(
    plan: EntityPlan, parsed: DataFrame, owner: OwnerDispositions | None = None
) -> EntityResult:
    """Run the silver order for one entity over the parsed bronze rows. An exploded entity's
    `owner` is its owner's build, done first (ADR-0022). Each of its records must have exactly
    one ledger row for the owner, from this run, with a root's outcome; a row whose record
    has none is quarantined as `parent_unknown:<owner>` and fails the table, never loaded as
    if its owner's row were."""
    for rule in (*plan.row_rules, *plan.table_rules):
        if rule.severity not in SEVERITIES:
            raise ValueError(f"rule {rule.rule_id} has unknown severity {rule.severity!r}")
    if plan.owner is not None and owner is None:
        raise ValueError(f"{plan.name} needs the dispositions of its owner {plan.owner}")
    if owner is not None and owner.entity != plan.owner:
        raise ValueError(f"{plan.name} is owned by {plan.owner or 'no entity'}, not {owner.entity}")
    names = [c.name for c in plan.columns]
    meta = plan.metadata

    # 1-2. parse gate and row source
    gate = parsed.where(F.col("_parse_error").isNotNull())
    records, expected, base = _row_source(plan, parsed.where(F.col("_parse_error").isNull()))
    rows = plan.steps(records)
    if owner is not None:
        rows = rows.join(_owner_dispositions(owner), "_ingest_id", "left")
        # computed once, as a column: the cascade's columns below all read it
        rows = rows.withColumn("_parent_problem", _owner_problem())

    # 3. mappings: typed columns, with every failed step named
    checks = [(c.reason, f"{c.reason}: {c.column} did not convert", c.failed) for c in plan.checks]
    if plan.row_source is not None and plan.row_source.reason is not None:
        reason = plan.row_source.reason
        checks.insert(0, (reason, f"{reason}: no array to explode", F.col("_rs_failed")))
    step_failures = _named(
        [(F.lit(rule_id), failed) for rule_id, _, failed in checks],
        [(F.lit(text), failed) for _, text, failed in checks],
    )
    extra = [_unknown_keys(plan.diagnostics).alias(UNKNOWN_KEYS)] if plan.diagnostics else []
    typed = rows.select(
        *[_typed(c) for c in plan.columns],
        *[m for m in meta if m != UNKNOWN_KEYS],
        *extra,
        "_raw",
        (F.col("_rs_failed") if plan.row_source is not None else F.lit(False)).alias("_no_row"),
        step_failures[0].alias("_step_rule_ids"),
        step_failures[1].alias("_step_reasons"),
        *_parent_columns(plan, owner is not None),
    )

    # 4-5. row rules and the severity split; a record with no array to explode has no row to judge
    def broken(rule: Rule) -> Column:
        return ~F.col("_no_row") & ~rule.valid

    blocking = [r for r in plan.row_rules if r.severity != "warn"]
    rule_failures = _named(
        [(F.lit(r.rule_id), broken(r)) for r in blocking],
        [(F.lit(r.reason), broken(r)) for r in blocking],
    )
    # the cascade comes last: a row keeps its own reasons, in order, before its parent's
    judged = (
        typed.withColumn(
            "_rule_ids", F.concat("_step_rule_ids", rule_failures[0], "_parent_rule_ids")
        )
        .withColumn("_reasons", F.concat("_step_reasons", rule_failures[1], "_parent_reasons"))
        .withColumn("_quarantined", F.size("_rule_ids") > 0)
    )
    for rule in plan.row_rules:
        judged = judged.withColumn(_flag(rule), broken(rule))
    judged = judged.cache()

    rule_counts = _row_rule_counts(judged, plan)
    quarantine = _quarantine(judged.where("_quarantined"), gate, plan)
    kept = judged.where(~F.col("_quarantined"))

    # 6. dedup on survivors. A row whose owner's occurrence was discarded goes with it, before
    # and outside any key group: a survivor with its key may belong to another occurrence
    survivors = kept.where(~F.col("_discarded")).select(*names, *meta)
    with_parent = kept.where("_discarded").select(
        *meta,
        F.lit(f"{PARENT_DEDUPLICATED}:{plan.owner}").alias("_disposition"),
        F.concat(
            F.lit(
                f"{PARENT_DEDUPLICATED}:{plan.owner}: its {plan.owner} row in this record is a "
                "duplicate of the one kept from ingest id "
            ),
            F.col("_parent_retained"),
        ).alias("_reason"),
        F.col("_parent_retained").alias("_retained_ingest_id"),
        *names,
    )
    if plan.dedup_keys is not None:
        order = ["_src_ordinal", *([SRC_POS] if plan.row_source is not None else [])]
        survivors, duplicates = _dedup(survivors, plan.dedup_keys, order)
        dedup_log = duplicates.select(*meta, *DEDUP_LOG, *names).unionByName(with_parent)
    else:
        dedup_log = with_parent
    survivors = survivors.cache()
    # the ledger, its checks, the log's write and its count all read it: derive it once
    dedup_log = dedup_log.cache()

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
    deduplicated = dedup_log.count()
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
    if plan.diagnostics:
        counts["unknown_keys"] = judged.where(F.size(UNKNOWN_KEYS) > 0).count()
    if plan.owner is not None:
        parent = judged.agg(
            F.sum(F.col("_parent_quarantined").cast("long")).alias("quarantined"),
            F.sum((~F.col("_quarantined") & F.col("_discarded")).cast("long")).alias("discarded"),
            F.sum(F.col("_parent_problem").isNotNull().cast("long")).alias("unknown"),
        ).first()
        assert parent is not None
        counts["parent_quarantined"] = int(parent["quarantined"] or 0)
        counts["parent_deduplicated"] = int(parent["discarded"] or 0)
        unknown = int(parent["unknown"] or 0)
        if unknown:
            failures.append(
                f"{PARENT_UNKNOWN}:{plan.owner}: {unknown} rows' records have no valid "
                f"disposition from their owner {plan.owner}; its ledger or silver does not "
                "match this run's records"
            )
    # cached: the ledger checks take several jobs, and an owned entity joins it again
    ledger = _ledger(plan.name, parsed, expected, survivors, quarantine, dedup_log).cache()
    silver = survivors.select(
        *names, *meta, *(["_merged_ingest_ids"] if plan.dedup_keys is not None else [])
    )
    cached = (judged, survivors, dedup_log, ledger, *([base] if base is not None else []))
    return EntityResult(
        silver, quarantine, ledger, counts, results, failures, dedup_log=dedup_log, cached=cached
    )


def check_ledger(
    ledger: DataFrame,
    bronze: DataFrame,
    table: str,
    silver_rows: int | None = None,
    quarantine_rows: int | None = None,
    dedup_log_rows: int | None = None,
) -> list[str]:
    """The ledger invariants for one table (contract A); empty when they hold.

    1. parent completeness: every bronze `_ingest_id` has exactly one ledger row
    2. count closure: each row's expected rows = loaded + quarantined + deduplicated + excluded
    3. child reconciliation: the loaded, quarantined and deduplicated rows add up to the
       silver, quarantine and dedup log tables' row counts (checked when those are given)"""
    ids = bronze.select(F.col("_ingest_id").alias("ingest_id")).distinct()
    mine = ledger.where(F.col("target_table") == table)
    rows = mine.groupBy("ingest_id").count()
    missing = ids.join(rows, "ingest_id", "left_anti").count()
    repeated = rows.where(F.col("count") > 1).count()
    unknown = rows.join(ids, "ingest_id", "left_anti").count()
    breaches = []
    if missing:
        breaches.append(
            f"ledger invariant 1: {missing} bronze records have no ledger row for {table}"
        )
    if repeated:
        breaches.append(
            f"ledger invariant 1: {repeated} bronze records have more than one ledger row "
            f"for {table}"
        )
    if unknown:
        breaches.append(
            f"ledger invariant 1: {unknown} ledger rows for {table} name no bronze record"
        )
    accounted = (
        F.col("loaded_rows")
        + F.col("quarantined_rows")
        + F.col("deduplicated_rows")
        + F.col("excluded_rows")
    )
    # a null count accounts for nothing: it never closes
    unclosed = mine.where(~F.coalesce(F.col("expected_rows") == accounted, F.lit(False))).count()
    if unclosed:
        breaches.append(
            f"ledger invariant 2: {unclosed} ledger rows for {table} do not account for their "
            "expected rows"
        )
    totals = mine.agg(
        F.coalesce(F.sum("loaded_rows"), F.lit(0)).alias("loaded"),
        F.coalesce(F.sum("quarantined_rows"), F.lit(0)).alias("quarantined"),
        F.coalesce(F.sum("deduplicated_rows"), F.lit(0)).alias("deduplicated"),
    ).first()
    assert totals is not None
    for kind, actual, where in (
        ("loaded", silver_rows, "silver"),
        ("quarantined", quarantine_rows, "quarantine"),
        ("deduplicated", dedup_log_rows, "dedup log"),
    ):
        if actual is not None and totals[kind] != actual:
            breaches.append(
                f"ledger invariant 3: the ledger counts {totals[kind]} {kind} rows for {table}, "
                f"but its {where} table has {actual}"
            )
    return breaches


# --- helpers ---------------------------------------------------------------------------------


def _row_source(
    plan: EntityPlan, records: DataFrame
) -> tuple[DataFrame, DataFrame | None, DataFrame | None]:
    """The rows mappings run on, each record's expected row count (None: one each) and the
    frame cached to compute them (None: nothing cached)."""
    source = plan.row_source
    if source is None:
        return records, None, None
    failed = F.lit(False)
    if source.input is not None:
        failed = source.input.isNotNull() & F.col("_array").isNull()
    base = (
        records.withColumn("_array", source.array)
        .withColumn("_rs_failed", failed)
        .withColumn(
            "_expected",
            F.when(F.col("_rs_failed"), F.lit(1))
            .when(F.col("_array").isNull(), F.lit(0))
            .otherwise(F.size("_array"))
            .cast("long"),
        )
        .cache()
    )
    exploded = base.select("*", F.posexplode_outer("_array").alias(SRC_POS, "_elem"))
    rows = exploded.where(F.col(SRC_POS).isNotNull() | F.col("_rs_failed"))
    return rows, base.select("_ingest_id", "_expected"), base


def _owner_dispositions(owner: OwnerDispositions) -> DataFrame:
    """Per record, the owner's ledger rows for it (their number, outcome and run) and, for a
    deduplicated one, the ingest id of the occurrence kept instead. Computed in the join the
    rows take anyway: validating the owner adds no Spark job of its own."""
    ledger = owner.ledger.where(F.col("target_table") == owner.entity)
    per_record = ledger.groupBy(F.col("ingest_id").alias("_ingest_id")).agg(
        F.count(F.lit(1)).alias("_owner_rows"),
        F.min("outcome").alias("_owner_outcome"),
        F.max("outcome").alias("_owner_outcome_max"),
        F.min("run_id").alias("_owner_run_id"),
        F.max("run_id").alias("_owner_run_id_max"),
    )
    if "_merged_ingest_ids" not in owner.silver.columns:  # no dedup: nothing is ever merged
        return per_record.withColumn("_parent_retained", F.lit(None).cast("string")).withColumn(
            "_owner_kept_by", F.lit(None).cast("long")
        )
    retained = owner.silver.select(
        F.explode("_merged_ingest_ids").alias("_ingest_id"),
        F.col("_ingest_id").alias("_kept_by"),
    )
    retained = retained.groupBy("_ingest_id").agg(
        F.min("_kept_by").alias("_parent_retained"),
        F.count(F.lit(1)).alias("_owner_kept_by"),
    )
    return per_record.join(retained, "_ingest_id", "left")


def _parent_columns(plan: EntityPlan, owned: bool) -> list[Column]:
    """The cascade's rule ids and reasons (empty arrays when nothing cascades), whether the
    owner's row was quarantined, whether the row is discarded with its owner's duplicate
    occurrence (and which occurrence was kept), and what is wrong with the owner's
    disposition for the record (null when it is valid)."""
    empty = F.array().cast("array<string>")
    if not owned:
        return [
            empty.alias("_parent_rule_ids"),
            empty.alias("_parent_reasons"),
            F.lit(False).alias("_parent_quarantined"),
            F.lit(False).alias("_discarded"),
            F.lit(None).cast("string").alias("_parent_retained"),
            F.lit(None).cast("string").alias("_parent_problem"),
        ]
    name = plan.owner
    outcome = F.col("_owner_outcome")
    unknown = F.col("_parent_problem").isNotNull()
    quarantined = ~unknown & (outcome == "all_quarantined")
    rule_id = F.when(quarantined, F.lit(f"{PARENT_QUARANTINED}:{name}")).when(
        unknown, F.lit(f"{PARENT_UNKNOWN}:{name}")
    )
    reason = F.when(
        quarantined,
        F.lit(f"{PARENT_QUARANTINED}:{name}: its {name} row in this record is quarantined"),
    ).when(
        unknown,
        F.concat(
            F.lit(
                f"{PARENT_UNKNOWN}:{name}: no valid disposition for its {name} row in this record: "
            ),
            F.col("_parent_problem"),
        ),
    )
    return [
        F.when(rule_id.isNotNull(), F.array(rule_id)).otherwise(empty).alias("_parent_rule_ids"),
        F.when(reason.isNotNull(), F.array(reason)).otherwise(empty).alias("_parent_reasons"),
        quarantined.alias("_parent_quarantined"),
        (~unknown & (outcome == "all_deduplicated")).alias("_discarded"),
        F.when(~unknown, F.col("_parent_retained")).alias("_parent_retained"),
        F.col("_parent_problem"),
    ]


def _owner_problem() -> Column:
    """What is wrong with the owner's disposition for the row's record; null when valid."""
    outcome = F.col("_owner_outcome")
    return (
        F.when(F.col("_owner_rows").isNull(), F.lit("it has no ledger row"))
        .when(
            F.col("_owner_rows") > 1,
            F.concat(F.lit("it has "), F.col("_owner_rows").cast("string"), F.lit(" ledger rows")),
        )
        .when(
            ~F.col("_owner_run_id").eqNullSafe(F.col("_run_id"))
            | ~F.col("_owner_run_id_max").eqNullSafe(F.col("_run_id")),
            F.concat(
                F.lit("its ledger row is from run "),
                F.coalesce(F.col("_owner_run_id").cast("string"), F.lit("<null>")),
            ),
        )
        .when(
            ~F.coalesce(outcome.isin(*ROOT_OUTCOMES), F.lit(False))
            | ~outcome.eqNullSafe(F.col("_owner_outcome_max")),
            F.concat(
                F.lit("its ledger outcome is "),
                F.coalesce(outcome.cast("string"), F.lit("<null>")),
                F.lit(", not a root row's"),
            ),
        )
        .when(
            (outcome == "all_deduplicated") & F.col("_parent_retained").isNull(),
            F.lit("it was deduplicated, but no kept row merges it"),
        )
        .when(
            (outcome == "all_deduplicated") & (F.col("_owner_kept_by") > 1),
            F.lit("it was deduplicated, and more than one kept row merges it"),
        )
        .when(
            (outcome != "all_deduplicated") & F.col("_parent_retained").isNotNull(),
            F.concat(F.lit("it was "), outcome, F.lit(", yet a kept row merges it")),
        )
    )


def _prefixed(mapping_id: str) -> Callable[[Column], Column]:
    return lambda key: F.concat(F.lit(f"{mapping_id}:"), key)


def _unknown_keys(diagnostics: Sequence[Diagnostic]) -> Column:
    empty = F.array().cast("array<string>")
    return F.concat(
        *[F.coalesce(F.transform(d.keys, _prefixed(d.mapping_id)), empty) for d in diagnostics]
    )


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
        *plan.metadata,
        "_rule_ids",
        F.concat_ws("; ", "_reasons").alias("_reason"),
        *names,
        "_raw",
    )
    no_row = {
        SRC_POS: F.lit(None).cast("int").alias(SRC_POS),
        UNKNOWN_KEYS: F.array().cast("array<string>").alias(UNKNOWN_KEYS),
    }
    unparsed = gate.select(
        *[no_row.get(m, F.col(m)) for m in plan.metadata],
        F.array(F.lit(PARSE_ERROR)).alias("_rule_ids"),
        F.concat(F.lit(f"{PARSE_ERROR}: "), F.col("_parse_error")).alias("_reason"),
        *[F.lit(None).cast(c.type).alias(c.name) for c in plan.columns],
        "_raw",
    )
    return rejected.unionByName(unparsed)


def _dedup(
    df: DataFrame, keys: Sequence[str], order: Sequence[str] = ("_src_ordinal",)
) -> tuple[DataFrame, DataFrame]:
    """Keep the first row per key by `order` (`_src_ordinal`, then `_src_pos` for exploded
    rows); the survivor lists the others in `_merged_ingest_ids`. Rows with a null key part
    are never merged. Returns the survivors and the losers, each with its dedup log columns:
    `duplicate`, and the ingest id of the row kept instead."""
    complete = F.lit(True)
    for key in keys:
        complete = complete & F.col(key).isNotNull()
    # typed keys group as Spark compares them (-0.0 = 0.0); a row with a null key part is
    # its own group, told apart by its ingest id
    # (with its position too: an exploded record's elements are rows of one ingest id)
    alone = F.when(~complete, F.struct(*["_ingest_id", *order]))
    group = Window.partitionBy(*[F.col(k) for k in keys], alone.alias("_alone"))
    ordered = group.orderBy(*order)
    ranked = (
        df.withColumn("_rank", F.row_number().over(ordered))
        .withColumn("_group_ids", F.array_sort(F.collect_list("_ingest_id").over(group)))
        .withColumn("_retained_ingest_id", F.first("_ingest_id").over(ordered))
    )
    kept = F.col("_rank") == 1
    survivors = (
        ranked.where(kept)
        .withColumn("_merged_ingest_ids", F.array_remove("_group_ids", F.col("_ingest_id")))
        .drop("_rank", "_group_ids", "_retained_ingest_id")
    )
    losers = ranked.where(~kept).select(
        *[c for c in df.columns],
        F.lit(DUPLICATE).alias("_disposition"),
        F.concat(
            F.lit(
                f"{DUPLICATE}: its key ({', '.join(keys)}) is held by the row kept from ingest id "
            ),
            F.col("_retained_ingest_id"),
        ).alias("_reason"),
        "_retained_ingest_id",
    )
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
    expected: DataFrame | None,
    survivors: DataFrame,
    quarantine: DataFrame,
    dedup_log: DataFrame,
) -> DataFrame:
    """One row per bronze record for this table, with its rows by outcome. A root entity
    expects one row per record; an exploded one, `expected` (its array's length). A record
    `json.loads` refused expects the one quarantined row it gets."""
    outcomes = (
        survivors.select("_ingest_id", F.lit("loaded").alias("_outcome"))
        .unionByName(quarantine.select("_ingest_id", F.lit("quarantined").alias("_outcome")))
        .unionByName(dedup_log.select("_ingest_id", F.lit("deduplicated").alias("_outcome")))
    )
    counted = outcomes.groupBy("_ingest_id").agg(
        *[
            F.sum((F.col("_outcome") == kind).cast("long")).alias(f"{kind}_rows")
            for kind in ("loaded", "quarantined", "deduplicated")
        ]
    )
    records = parsed.select("_ingest_id", "_run_id")
    if expected is None:
        records = records.withColumn("_expected", F.lit(1).cast("long"))
    else:
        records = records.join(expected, "_ingest_id", "left").withColumn(
            "_expected", F.coalesce("_expected", F.lit(1).cast("long"))
        )
    ledger = (
        records.join(counted, "_ingest_id", "full_outer")
        .fillna(0, subset=["loaded_rows", "quarantined_rows", "deduplicated_rows"])
        .select(
            F.col("_run_id").alias("run_id"),
            F.col("_ingest_id").alias("ingest_id"),
            F.lit(table).alias("target_table"),
            F.col("_expected").alias("expected_rows"),
            "loaded_rows",
            "quarantined_rows",
            "deduplicated_rows",
            F.lit(0).cast("long").alias("excluded_rows"),
        )
    )
    expected_rows = F.col("expected_rows")
    outcome = (
        F.when(expected_rows == 0, F.lit("none_expected"))
        .when(F.col("loaded_rows") == expected_rows, F.lit("all_loaded"))
        .when(F.col("quarantined_rows") == expected_rows, F.lit("all_quarantined"))
        .when(F.col("deduplicated_rows") == expected_rows, F.lit("all_deduplicated"))
        .otherwise(F.lit("mixed"))
    )
    return ledger.withColumn("outcome", outcome).select(*LEDGER_COLUMNS)
