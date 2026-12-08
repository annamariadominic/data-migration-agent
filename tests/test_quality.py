"""The silver quality runtime on real rows (ADR-0004, ADR-0009, contracts A and H, issue #9)."""

from __future__ import annotations

import dataclasses
import json

import pytest

from dma.runtime import ops, quality

pytestmark = pytest.mark.spark


def _values(spark, values, kind, expr):
    df = spark.createDataFrame([(v,) for v in values], f"v {kind}")
    return [r[0] for r in df.select(expr.alias("ok")).collect()]


# --- every rule kind, with null inputs -------------------------------------------------------


def test_not_null_judges_missing_values(spark):
    from pyspark.sql import functions as F

    v = F.col("v")
    assert _values(spark, ["a", None], "string", quality.not_null(v)) == [True, False]
    assert _values(spark, ["a", None], "string", quality.not_null(v, True)) == [True, True]


def test_range_is_inclusive_and_null_follows_allow_null(spark):
    from pyspark.sql import functions as F

    v = F.col("v")
    values = [1.0, 5.0, 7.5, 0.5, None]
    closed = quality.in_range(v, min=1.0, max=5.0)
    assert _values(spark, values, "double", closed) == [True, True, False, False, False]
    lenient = quality.in_range(v, min=1.0, max=5.0, allow_null=True)
    assert _values(spark, values, "double", lenient) == [True, True, False, False, True]
    open_top = quality.in_range(v, min=1.0)
    assert _values(spark, values, "double", open_top) == [True, True, True, False, False]


def test_unique_counts_holders_and_null_keys_follow_allow_null(spark):
    df = spark.createDataFrame(
        [("a", 1), ("a", 2), ("b", 3), (None, 4), (None, 5)], "k string, n int"
    )
    lone_null = spark.createDataFrame([("a", 1), (None, 2)], "k string, n int")
    lone = lone_null.select("n", quality.unique(["k"]).alias("ok")).collect()
    assert {r["n"]: r["ok"] for r in lone} == {1: True, 2: False}  # one null key still fails

    def judged(allow_null):
        rows = df.select("n", quality.unique(["k"], allow_null).alias("ok")).collect()
        return {r["n"]: r["ok"] for r in rows}

    assert judged(False) == {1: False, 2: False, 3: True, 4: False, 5: False}
    assert judged(True) == {1: False, 2: False, 3: True, 4: True, 5: True}


def test_no_rule_is_ever_null(spark):
    from pyspark.sql import functions as F

    v = F.col("v")
    for expr in (quality.not_null(v), quality.in_range(v, 0, 1), quality.unique(["v"])):
        assert None not in _values(spark, [None, 0.5, None], "double", expr)


# --- the whole entity order --------------------------------------------------------------------


def _parsed(spark, records):
    """Bronze-shaped rows, already parsed: a dict is a record, a str is an unparseable line."""
    from pyspark.sql import functions as F

    rows = []
    for n, r in enumerate(records):
        if isinstance(r, str):
            rows.append((r, "Expecting value", f"id{n}", n, "b", "run"))
        else:
            rows.append((json.dumps(r), None, f"id{n}", n, "b", "run"))
    schema = "_raw string, _parse_error string, _ingest_id string, _src_ordinal bigint, "
    schema += "_batch_id string, _run_id string"
    bronze = spark.createDataFrame(rows, schema)
    parsed_schema = "id string, stars double, count string"
    return bronze.withColumn(
        "_parsed",
        F.when(F.col("_parse_error").isNull(), F.from_json("_raw", parsed_schema)),
    )


def _plan(*, dedup=True, row_rules=None, table_rules=()):
    from pyspark.sql import functions as F

    def steps(df):
        return (
            df.withColumn("_m-001_s0", F.col("_parsed")["id"])
            .withColumn("_m-002_s0", F.col("_parsed")["stars"])
            .withColumn("_m-003_s0", F.col("_parsed")["count"])
            .withColumn("_m-003_s1", ops.cast(F.col("_m-003_s0"), to="bigint"))
        )

    if row_rules is None:
        row_rules = (
            quality.Rule("r-001", "not_null", "id", "quarantine", quality.not_null(F.col("id"))),
            quality.Rule(
                "r-002",
                "range",
                "stars",
                "quarantine",
                quality.in_range(F.col("stars"), 1.0, 5.0, allow_null=True),
            ),
            quality.Rule("r-003", "not_null", "count", "warn", quality.not_null(F.col("count"))),
        )
    return quality.EntityPlan(
        name="business",
        steps=steps,
        columns=(
            quality.OutputColumn("id", "string", F.col("_m-001_s0")),
            quality.OutputColumn("stars", "double", F.col("_m-002_s0")),
            quality.OutputColumn("count", "bigint", F.col("_m-003_s1")),
            quality.OutputColumn("note", "string", None),
        ),
        checks=(
            quality.StepCheck(
                "transform_failed:m-003:cast",
                "count",
                F.col("_m-003_s0").isNotNull() & F.col("_m-003_s1").isNull(),
            ),
        ),
        row_rules=tuple(row_rules),
        table_rules=tuple(table_rules),
        primary_key=("id",),
        dedup_keys=("id",) if dedup else None,
    )


RECORDS = [
    {"id": "a", "stars": 3.0, "count": "10"},
    {"id": "b", "stars": 7.5, "count": "1,204"},  # out of range AND a failed cast
    {"id": None, "stars": 2.0, "count": "3"},  # null key
    "{truncated",  # parse error
    {"id": "a", "stars": 4.0, "count": "11"},  # duplicate key, later
    {"id": "c", "stars": None, "count": None},  # nulls allowed by r-002; warned by r-003
]


def test_the_silver_order_quarantines_dedups_counts_and_ledgers(spark):
    result = quality.build_entity(_plan(), _parsed(spark, RECORDS))

    silver = {r["id"]: r.asDict() for r in result.silver.collect()}
    assert set(silver) == {"a", "c"}
    assert silver["a"]["stars"] == 3.0 and silver["a"]["_merged_ingest_ids"] == ["id4"]
    assert silver["c"]["note"] is None and silver["c"]["count"] is None

    quarantine = {r["_ingest_id"]: r.asDict() for r in result.quarantine.collect()}
    assert set(quarantine) == {"id1", "id2", "id3"}
    assert quarantine["id1"]["_rule_ids"] == ["transform_failed:m-003:cast", "r-002"]
    assert "r-002: range failed on stars" in quarantine["id1"]["_reason"]
    assert quarantine["id1"]["stars"] == 7.5 and quarantine["id1"]["count"] is None
    assert json.loads(quarantine["id1"]["_raw"])["count"] == "1,204"
    assert quarantine["id2"]["_rule_ids"] == ["r-001"]
    assert quarantine["id3"]["_rule_ids"] == ["parse_error"]
    assert quarantine["id3"]["_reason"].startswith("parse_error: ")

    assert result.counts == {
        "input": 6,
        "parse_errors": 1,
        "transform_failed": 1,
        "quarantined": 3,
        "deduplicated": 1,
        "loaded": 2,
    }
    by_id = {r["rule_id"]: r for r in result.rules}
    assert by_id["r-002"]["failed"] == 1 and by_id["r-003"]["failed"] == 2  # warn: counted
    assert by_id["primary_key_unique"]["failed"] == 0 and result.failures == []

    ledger = {r["ingest_id"]: r.asDict() for r in result.ledger.collect()}
    assert len(ledger) == 6
    assert ledger["id0"]["outcome"] == "all_loaded"
    assert ledger["id1"]["outcome"] == ledger["id3"]["outcome"] == "all_quarantined"
    assert ledger["id4"]["outcome"] == "all_deduplicated"
    assert all(r["run_id"] == "run" and r["target_table"] == "business" for r in ledger.values())
    assert quality.check_ledger(result.ledger, _parsed(spark, RECORDS), "business") == []


def test_without_dedup_a_duplicate_primary_key_fails_the_table(spark):
    result = quality.build_entity(_plan(dedup=False), _parsed(spark, RECORDS))

    assert result.counts["deduplicated"] == 0
    (failure,) = result.failures
    assert failure.startswith("primary_key_unique (unique on id) failed for 2 rows")


def test_a_fail_severity_row_rule_fails_the_table_and_quarantines_its_rows(spark):
    from pyspark.sql import functions as F

    strict = (quality.Rule("r-009", "not_null", "id", "fail", quality.not_null(F.col("id"))),)
    result = quality.build_entity(_plan(row_rules=strict), _parsed(spark, RECORDS))

    assert result.failures == ["r-009 (not_null on id) failed for 1 rows"]
    assert "id2" in {r["_ingest_id"] for r in result.quarantine.collect()}


def test_the_ledger_check_finds_missing_repeated_and_unknown_records(spark):
    parsed = _parsed(spark, RECORDS)
    ledger = quality.build_entity(_plan(), parsed).ledger
    broken = ledger.where("ingest_id != 'id0'").unionByName(ledger.where("ingest_id = 'id1'"))
    stranger = ledger.limit(1).selectExpr(
        *[f"'ghost' AS {c}" if c == "ingest_id" else c for c in quality.LEDGER_COLUMNS]
    )

    breaches = quality.check_ledger(broken.unionByName(stranger), parsed, "business")

    assert breaches == [
        "1 bronze records have no ledger row for business",
        "1 bronze records have more than one ledger row for business",
        "1 ledger rows for business name no bronze record",
    ]


def test_a_null_primary_key_fails_the_table_even_without_a_not_null_rule(spark):
    result = quality.build_entity(_plan(row_rules=()), _parsed(spark, RECORDS))

    assert any(f.startswith("primary_key_unique") for f in result.failures)


def test_dedup_groups_keys_as_spark_compares_them(spark):
    records = [{"id": "a", "stars": 0.0, "count": "1"}, {"id": "a", "stars": -0.0, "count": "2"}]
    plan = _plan(row_rules=())
    plan = dataclasses.replace(plan, dedup_keys=("id", "stars"))

    result = quality.build_entity(plan, _parsed(spark, records))

    assert result.counts["deduplicated"] == 1


def test_release_unpersists_what_the_build_cached(spark):
    result = quality.build_entity(_plan(), _parsed(spark, RECORDS))
    assert result.cached and all(df.is_cached for df in result.cached)

    result.release()

    assert not any(df.is_cached for df in result.cached)
