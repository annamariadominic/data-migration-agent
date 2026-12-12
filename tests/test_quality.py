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


def test_accepted_values_and_regex_follow_allow_null(spark):
    states = quality.accepted_values(F_col("v"), ["AZ", "NV"])
    assert _values(spark, ["AZ", "TX", None], "string", states) == [True, False, False]
    allowed = quality.accepted_values(F_col("v"), ["AZ"], allow_null=True)
    assert _values(spark, ["AZ", None], "string", allowed) == [True, True]
    codes = quality.matches(F_col("v"), r"\d{5}")
    assert _values(spark, ["85732", "857321", "x85732", None], "string", codes) == [
        True,
        False,
        False,
        False,
    ]
    lines = quality.matches(F_col("v"), r"\d+")
    assert _values(spark, ["12\n"], "string", lines) == [False]  # whole value, not one line


def F_col(name):  # noqa: N802
    from pyspark.sql import functions as F

    return F.col(name)


def test_no_rule_is_ever_null(spark):
    from pyspark.sql import functions as F

    v = F.col("v")
    for expr in (
        quality.not_null(v),
        quality.in_range(v, 0, 1),
        quality.unique(["v"]),
        quality.accepted_values(v, [0.5]),
    ):
        assert None not in _values(spark, [None, 0.5, None], "double", expr)
    assert None not in _values(spark, [None, "a"], "string", quality.matches(v, "a"))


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

    assert breaches[:3] == [
        "ledger invariant 1: 1 bronze records have no ledger row for business",
        "ledger invariant 1: 1 bronze records have more than one ledger row for business",
        "ledger invariant 1: 1 ledger rows for business name no bronze record",
    ]


def test_the_ledger_check_finds_unclosed_counts_and_unreconciled_totals(spark):
    parsed = _parsed(spark, RECORDS)
    result = quality.build_entity(_plan(), parsed)
    loaded, quarantined = result.counts["loaded"], result.quarantine.count()
    assert quality.check_ledger(result.ledger, parsed, "business", loaded, quarantined) == []

    unclosed = result.ledger.selectExpr(
        *[
            "IF(ingest_id = 'id0', 2, expected_rows) AS expected_rows"
            if c == "expected_rows"
            else c
            for c in quality.LEDGER_COLUMNS
        ]
    )
    assert quality.check_ledger(unclosed, parsed, "business") == [
        "ledger invariant 2: 1 ledger rows for business do not account for their expected rows"
    ]
    uncounted = result.ledger.selectExpr(
        *[
            "CAST(NULL AS BIGINT) AS loaded_rows" if c == "loaded_rows" else c
            for c in quality.LEDGER_COLUMNS
        ]
    )
    breaches = quality.check_ledger(uncounted, parsed, "business")
    assert breaches == [
        f"ledger invariant 2: {result.ledger.count()} ledger rows for business do not account "
        "for their expected rows"
    ]
    assert quality.check_ledger(result.ledger, parsed, "business", loaded + 1, quarantined - 1) == [
        f"ledger invariant 3: the ledger counts {loaded} loaded rows for business, "
        f"but its silver table has {loaded + 1}",
        f"ledger invariant 3: the ledger counts {quarantined} quarantined rows for business, "
        f"but its quarantine table has {quarantined - 1}",
    ]
    deduplicated = result.dedup_log.count()
    assert deduplicated == result.counts["deduplicated"] > 0
    assert quality.check_ledger(
        result.ledger, parsed, "business", loaded, quarantined, deduplicated - 1
    ) == [
        f"ledger invariant 3: the ledger counts {deduplicated} deduplicated rows for business, "
        f"but its dedup log table has {deduplicated - 1}",
    ]


# --- exploded entities --------------------------------------------------------------------------


def _parsed_orders(spark, records):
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
    parsed_schema = "id string, items array<struct<sku:string,qty:string>>, tags string, "
    parsed_schema += "region string, total string, labels array<string>"
    return bronze.withColumn(
        "_parsed",
        F.when(F.col("_parse_error").isNull(), F.from_json("_raw", parsed_schema)),
    )


def _item_plan(row_source=None):
    from pyspark.sql import functions as F

    def steps(df):
        return (
            df.withColumn("_m-001_s0", F.col("_parsed")["id"])
            .withColumn("_m-002_s0", F.col("_elem")["sku"])
            .withColumn("_m-003_s0", F.col("_elem")["qty"])
            .withColumn("_m-003_s1", ops.cast(F.col("_m-003_s0"), to="bigint"))
        )

    return quality.EntityPlan(
        name="order_item",
        steps=steps,
        columns=(
            quality.OutputColumn("order_id", "string", F.col("_m-001_s0")),
            quality.OutputColumn("sku", "string", F.col("_m-002_s0")),
            quality.OutputColumn("qty", "bigint", F.col("_m-003_s1")),
        ),
        checks=(
            quality.StepCheck(
                "transform_failed:m-003:cast",
                "qty",
                F.col("_m-003_s0").isNotNull() & F.col("_m-003_s1").isNull(),
            ),
        ),
        row_rules=(
            quality.Rule("r-001", "not_null", "sku", "quarantine", quality.not_null(F.col("sku"))),
        ),
        table_rules=(),
        primary_key=("order_id", "sku"),
        dedup_keys=("order_id", "sku"),
        row_source=row_source or quality.ExplodeSource(array=F.col("_parsed")["items"]),
    )


ORDERS = [
    {
        "id": "a",
        "items": [{"sku": "s1", "qty": "1"}, {"sku": "s2", "qty": "x"}, {"sku": "s1", "qty": "3"}],
    },
    {"id": "b", "items": []},
    {"id": "c", "items": None},
    "{truncated",
    {"id": "d", "items": [{"sku": None, "qty": "1"}]},
]


def test_an_exploded_entity_has_a_row_per_element_and_a_ledger_of_mixed_outcomes(spark):
    parsed = _parsed_orders(spark, ORDERS)
    result = quality.build_entity(_item_plan(), parsed)

    (row,) = result.silver.collect()
    assert (row["order_id"], row["sku"], row["qty"], row["_src_pos"]) == ("a", "s1", 1, 0)
    assert len(row["_merged_ingest_ids"]) == 0  # its duplicate came from the same record
    quarantine = sorted(
        (r["_ingest_id"], r["_src_pos"], r["_rule_ids"]) for r in result.quarantine.collect()
    )
    assert quarantine == [
        ("id0", 1, ["transform_failed:m-003:cast"]),
        ("id3", None, ["parse_error"]),
        ("id4", 0, ["r-001"]),
    ]
    ledger = {r["ingest_id"]: r.asDict() for r in result.ledger.collect()}
    expected = {i: ledger[i]["expected_rows"] for i in ledger}
    assert expected == {"id0": 3, "id1": 0, "id2": 0, "id3": 1, "id4": 1}
    assert ledger["id0"]["outcome"] == "mixed"
    assert (ledger["id0"]["loaded_rows"], ledger["id0"]["quarantined_rows"]) == (1, 1)
    assert ledger["id0"]["deduplicated_rows"] == 1
    assert ledger["id1"]["outcome"] == ledger["id2"]["outcome"] == "none_expected"
    assert ledger["id4"]["outcome"] == "all_quarantined"
    loaded, quarantined = result.counts["loaded"], result.quarantine.count()
    assert quality.check_ledger(result.ledger, parsed, "order_item", loaded, quarantined) == []
    result.release()


def test_a_pre_transform_that_gives_no_array_quarantines_the_record_once(spark):
    from pyspark.sql import functions as F

    tags = F.col("_parsed")["tags"]
    source = quality.ExplodeSource(
        array=ops.parse_embedded(tags, "json", "array<struct<sku:string,qty:string>>"),
        input=tags,
        reason="transform_failed:row_source:parse_embedded",
    )
    records = [
        {"id": "a", "tags": '[{"sku": "s1", "qty": "1"}]'},
        {"id": "b", "tags": "not json"},
        {"id": "c", "tags": None},
    ]
    parsed = _parsed_orders(spark, records)
    result = quality.build_entity(_item_plan(source), parsed)

    assert [r["sku"] for r in result.silver.collect()] == ["s1"]
    (bad,) = [r for r in result.quarantine.collect() if r["_ingest_id"] == "id1"]
    assert bad["_rule_ids"] == ["transform_failed:row_source:parse_embedded"]
    ledger = {r["ingest_id"]: (r["expected_rows"], r["outcome"]) for r in result.ledger.collect()}
    assert ledger["id1"] == (1, "all_quarantined") and ledger["id2"] == (0, "none_expected")
    loaded, quarantined = result.counts["loaded"], result.quarantine.count()
    assert quality.check_ledger(result.ledger, parsed, "order_item", loaded, quarantined) == []


def test_unknown_keys_are_reported_per_row_and_counted(spark):
    from pyspark.sql import functions as F

    plan = _plan()
    plan = quality.EntityPlan(
        **{
            **plan.__dict__,
            "diagnostics": (
                quality.Diagnostic("m-009", F.lit(None).cast("array<string>")),
                quality.Diagnostic("m-010", F.array(F.lit("valet"))),
            ),
        }
    )
    result = quality.build_entity(plan, _parsed(spark, RECORDS))
    assert {tuple(r["_unknown_keys"]) for r in result.silver.collect()} == {("m-010:valet",)}
    assert result.counts["unknown_keys"] == 5


def test_a_null_primary_key_fails_the_table_even_without_a_not_null_rule(spark):
    result = quality.build_entity(_plan(row_rules=()), _parsed(spark, RECORDS))

    assert any(f.startswith("primary_key_unique") for f in result.failures)


def test_dedup_groups_keys_as_spark_compares_them(spark):
    records = [{"id": "a", "stars": 0.0, "count": "1"}, {"id": "a", "stars": -0.0, "count": "2"}]
    plan = _plan(row_rules=())
    plan = dataclasses.replace(plan, dedup_keys=("id", "stars"))

    result = quality.build_entity(plan, _parsed(spark, records))

    assert result.counts["deduplicated"] == 1


def test_exploded_rows_with_a_null_key_part_are_never_merged(spark):
    from pyspark.sql import functions as F

    records = [{"id": "a", "items": [{"sku": None, "qty": "1"}, {"sku": None, "qty": "2"}]}]
    plan = dataclasses.replace(_item_plan(), row_rules=(), primary_key=())

    result = quality.build_entity(plan, _parsed_orders(spark, records))

    assert result.counts["deduplicated"] == 0
    assert sorted(r["qty"] for r in result.silver.where(F.col("sku").isNull()).collect()) == [1, 2]


def test_release_unpersists_what_the_build_cached(spark):
    result = quality.build_entity(_plan(), _parsed(spark, RECORDS))
    assert result.cached and all(df.is_cached for df in result.cached)

    result.release()

    assert not any(df.is_cached for df in result.cached)


# --- parent-disposition propagation (#45 G1, #46 G2, ADR-0022) -------------------------------
#
# `order` is a root entity (one row per record); `order_item` and `order_label` explode arrays
# of the same record and are owned by `order`: `order_label` through `order_item`.


def _order_plan(keys=("id",)):
    """The owner: deduplicated on `keys`, each not null; a `total` that is not a number fails
    its cast step and quarantines the record's order row."""
    from pyspark.sql import functions as F

    def steps(df):
        return (
            df.withColumn("_m-101_s0", F.col("_parsed")["id"])
            .withColumn("_m-102_s0", F.col("_parsed")["region"])
            .withColumn("_m-103_s0", F.col("_parsed")["total"])
            .withColumn("_m-103_s1", ops.cast(F.col("_m-103_s0"), to="bigint"))
        )

    return quality.EntityPlan(
        name="order",
        steps=steps,
        columns=(
            quality.OutputColumn("id", "string", F.col("_m-101_s0")),
            quality.OutputColumn("region", "string", F.col("_m-102_s0")),
            quality.OutputColumn("total", "bigint", F.col("_m-103_s1")),
        ),
        checks=(
            quality.StepCheck(
                "transform_failed:m-103:cast",
                "total",
                F.col("_m-103_s0").isNotNull() & F.col("_m-103_s1").isNull(),
            ),
        ),
        row_rules=tuple(
            quality.Rule(f"r-1{n}", "not_null", key, "quarantine", quality.not_null(F.col(key)))
            for n, key in enumerate(keys)
        ),
        table_rules=(),
        primary_key=keys,
        dedup_keys=keys,
    )


def _label_plan():
    """Exploded from `labels`, a sibling array; its foreign key is to `order_item`, an
    exploded entity, so its owner is `order`. No dedup policy."""
    from pyspark.sql import functions as F

    def steps(df):
        return df.withColumn("_m-201_s0", F.col("_parsed")["id"]).withColumn(
            "_m-202_s0", F.col("_elem")
        )

    return quality.EntityPlan(
        name="order_label",
        steps=steps,
        columns=(
            quality.OutputColumn("order_id", "string", F.col("_m-201_s0")),
            quality.OutputColumn("label", "string", F.col("_m-202_s0")),
        ),
        checks=(),
        row_rules=(),
        table_rules=(),
        primary_key=("order_id", "label"),
        dedup_keys=None,
        row_source=quality.ExplodeSource(array=F.col("_parsed")["labels"]),
        owner="order",
    )


OWNED = [
    {"id": "a", "items": [{"sku": "s1", "qty": "1"}, {"sku": "s2", "qty": "2"}]},
    {"id": None, "items": [{"sku": "s1", "qty": "1"}, {"sku": None, "qty": "1"}]},  # order bad
    {"id": "a", "items": [{"sku": "s1", "qty": "5"}, {"sku": "s3", "qty": "1"}]},  # repeat of a
    "{truncated",
    {"id": "e", "items": None},
    {"id": "a", "items": []},  # another repeat of a, with nothing to discard
]


def _owner(order: quality.EntityResult) -> quality.OwnerDispositions:
    return quality.OwnerDispositions("order", order.ledger, order.silver)


def _owned(spark, records=OWNED, order_keys=("id",), **changes):
    """`order_item` built after its owner `order`, as the generated pipeline orders them."""
    parsed = _parsed_orders(spark, records)
    order = quality.build_entity(_order_plan(order_keys), parsed)
    plan = dataclasses.replace(_item_plan(), owner="order", **changes)
    return parsed, order, quality.build_entity(plan, parsed, _owner(order))


def _closes(result, parsed, table="order_item"):
    """Every ledger invariant holds against the three tables the build gives."""
    log = result.dedup_log.count()
    assert result.counts["deduplicated"] == log
    counts = (result.silver.count(), result.quarantine.count(), log)
    assert quality.check_ledger(result.ledger, parsed, table, *counts) == []


def _log(result):
    return sorted(
        (r["_ingest_id"], r["_src_pos"], r["_disposition"], r["_retained_ingest_id"], r["sku"])
        for r in result.dedup_log.collect()
    )


def _outcomes(result):
    return {r["ingest_id"]: r["outcome"] for r in result.ledger.collect()}


def test_a_quarantined_owner_row_quarantines_its_records_child_rows(spark):
    parsed, _, result = _owned(spark)

    quarantine = sorted(
        (r["_ingest_id"], r["_src_pos"], r["_rule_ids"]) for r in result.quarantine.collect()
    )
    assert quarantine == [
        ("id1", 0, ["parent_quarantined:order"]),
        # already quarantined for its own reason: one row, its own ids first, the cascade added
        ("id1", 1, ["r-001", "parent_quarantined:order"]),
        ("id3", None, ["parse_error"]),  # a parse error stays one row per entity
    ]
    reason = next(r["_reason"] for r in result.quarantine.collect() if r["_src_pos"] == 0)
    assert reason == "parent_quarantined:order: its order row in this record is quarantined"
    ledger = {r["ingest_id"]: r.asDict() for r in result.ledger.collect()}
    assert (ledger["id1"]["quarantined_rows"], ledger["id1"]["outcome"]) == (2, "all_quarantined")
    # the null-keyed owner's children were quarantined, so no null key reaches silver
    assert result.failures == []
    # both counted once as quarantined; parent_quarantined is part of that count, not added
    assert (result.counts["quarantined"], result.counts["parent_quarantined"]) == (3, 2)
    _closes(result, parsed)


def test_child_rows_of_a_discarded_occurrence_are_logged_against_the_kept_one(spark):
    parsed, _, result = _owned(spark)

    silver = {(r["order_id"], r["sku"]): r for r in result.silver.collect()}
    # s3 only the repeat has: no key collision, yet it goes with its occurrence
    assert set(silver) == {("a", "s1"), ("a", "s2")}
    assert silver[("a", "s1")]["_ingest_id"] == "id0"
    # the repeat's s1 shares a key with id0's but is not merged into it: it never joined a
    # key group, so _merged_ingest_ids only ever names ordinary duplicates
    assert silver[("a", "s1")]["_merged_ingest_ids"] == []
    # the dedup log names each discarded row, its position, why, and the occurrence kept
    assert _log(result) == [
        ("id2", 0, "parent_deduplicated:order", "id0", "s1"),
        ("id2", 1, "parent_deduplicated:order", "id0", "s3"),
    ]
    reasons = {r["_reason"] for r in result.dedup_log.collect()}
    assert reasons == {
        "parent_deduplicated:order: its order row in this record is a duplicate of the one "
        "kept from ingest id id0"
    }
    outcomes = _outcomes(result)
    assert (outcomes["id0"], outcomes["id2"], outcomes["id4"]) == (
        "all_loaded",
        "all_deduplicated",
        "none_expected",
    )
    assert outcomes["id5"] == "none_expected"  # an empty array in a discarded occurrence
    assert (result.counts["deduplicated"], result.counts["parent_deduplicated"]) == (2, 2)
    _closes(result, parsed)


def test_a_child_entity_without_dedup_still_logs_what_follows_its_discarded_owner(spark):
    parsed, _, result = _owned(spark, dedup_keys=None)

    assert sorted((r["order_id"], r["sku"]) for r in result.silver.collect()) == [
        ("a", "s1"),
        ("a", "s2"),
    ]
    assert "_merged_ingest_ids" not in result.silver.columns
    assert result.failures == []  # the repeat's s1 no longer collides with the first
    assert _log(result) == [
        ("id2", 0, "parent_deduplicated:order", "id0", "s1"),
        ("id2", 1, "parent_deduplicated:order", "id0", "s3"),
    ]
    assert result.counts["deduplicated"] == result.counts["parent_deduplicated"] == 2
    _closes(result, parsed)


def test_duplicate_elements_of_one_kept_record_are_ordinary_duplicates(spark):
    records = [{"id": "a", "items": [{"sku": "s1", "qty": "1"}, {"sku": "s1", "qty": "2"}]}]
    parsed, _, result = _owned(spark, records)

    (row,) = result.silver.collect()
    assert (row["qty"], row["_merged_ingest_ids"]) == (1, [])
    assert _log(result) == [("id0", 1, "duplicate", "id0", "s1")]
    (logged,) = result.dedup_log.collect()
    assert logged["_reason"] == (
        "duplicate: its key (order_id, sku) is held by the row kept from ingest id id0"
    )
    assert (result.counts["deduplicated"], result.counts["parent_deduplicated"]) == (1, 0)
    _closes(result, parsed)


def test_an_ordinary_duplicate_is_told_apart_from_a_parent_induced_discard(spark):
    """Keyed on sku alone, a new order's item can duplicate another order's: that is child
    dedup, and the row kept is that other order's, not this record's owner's."""
    records = [
        {"id": "a", "items": [{"sku": "s1", "qty": "1"}]},
        {"id": "b", "items": [{"sku": "s1", "qty": "2"}]},  # a new order; s1 again
        {"id": "a", "items": [{"sku": "s1", "qty": "3"}]},  # a repeat of order a
    ]
    parsed, _, result = _owned(spark, records, primary_key=("sku",), dedup_keys=("sku",))

    (row,) = result.silver.collect()
    assert (row["_ingest_id"], row["_merged_ingest_ids"]) == ("id0", ["id1"])
    assert _log(result) == [
        ("id1", 0, "duplicate", "id0", "s1"),
        ("id2", 0, "parent_deduplicated:order", "id0", "s1"),
    ]
    assert (result.counts["deduplicated"], result.counts["parent_deduplicated"]) == (2, 1)
    _closes(result, parsed)


def test_a_valid_repeat_of_a_quarantined_first_occurrence_is_kept_with_its_children(spark):
    records = [
        {"id": "a", "total": "lots", "items": [{"sku": "s1", "qty": "1"}]},  # total fails
        {"id": "a", "total": "5", "items": [{"sku": "s1", "qty": "1"}, {"sku": "s2", "qty": "1"}]},
    ]
    parsed, order, result = _owned(spark, records)

    # dedup runs on survivors, so the valid repeat is the one occurrence kept, not a duplicate
    assert _outcomes(order) == {"id0": "all_quarantined", "id1": "all_loaded"}
    assert sorted((r["_ingest_id"], r["sku"]) for r in result.silver.collect()) == [
        ("id1", "s1"),
        ("id1", "s2"),
    ]
    assert [r["_rule_ids"] for r in result.quarantine.collect()] == [["parent_quarantined:order"]]
    assert result.dedup_log.count() == 0
    _closes(result, parsed)


def test_an_owner_with_a_composite_key_decides_by_record_not_by_key_values(spark):
    records = [
        {"id": "a", "region": "x", "items": [{"sku": "s1", "qty": "1"}]},
        {"id": "a", "region": "y", "items": [{"sku": "s2", "qty": "1"}]},  # another order
        {"id": "a", "region": None, "items": [{"sku": "s3", "qty": "1"}]},  # null key part
        {"id": "a", "region": "x", "items": [{"sku": "s4", "qty": "1"}]},  # repeat of the first
    ]
    parsed, order, result = _owned(spark, records, order_keys=("id", "region"))

    assert _outcomes(order) == {
        "id0": "all_loaded",
        "id1": "all_loaded",
        "id2": "all_quarantined",
        "id3": "all_deduplicated",
    }
    assert sorted(r["sku"] for r in result.silver.collect()) == ["s1", "s2"]
    assert [(r["sku"], r["_rule_ids"]) for r in result.quarantine.collect()] == [
        ("s3", ["parent_quarantined:order"])
    ]
    assert _log(result) == [("id3", 0, "parent_deduplicated:order", "id0", "s4")]
    _closes(result, parsed)


def test_an_exploded_siblings_own_quarantine_never_reaches_rows_its_owner_owns(spark):
    """`order_label` and `order_item` are both owned by `order`. The order's dispositions
    reach the labels; the item's own quarantine (a null sku) does not. The runtime takes the
    owner as given: resolving it through an exploded parent is `dma.spec.rules.owner`'s job,
    tested in test_codegen.py."""
    records = [
        {"id": "a", "items": [{"sku": None, "qty": "1"}], "labels": ["gift", "rush"]},
        {"id": "a", "items": [{"sku": "s1", "qty": "1"}], "labels": ["gift"]},  # repeat of a
        {"id": None, "items": [], "labels": ["rush"]},  # quarantined order
    ]
    parsed, order, items = _owned(spark, records)
    labels = quality.build_entity(_label_plan(), parsed, _owner(order))

    assert [r["_rule_ids"] for r in items.quarantine.collect() if r["_ingest_id"] == "id0"] == [
        ["r-001"]
    ]
    assert sorted((r["_ingest_id"], r["label"]) for r in labels.silver.collect()) == [
        ("id0", "gift"),
        ("id0", "rush"),
    ]
    assert [(r["_ingest_id"], r["_rule_ids"]) for r in labels.quarantine.collect()] == [
        ("id2", ["parent_quarantined:order"])
    ]
    logged = [
        (r["_ingest_id"], r["_disposition"], r["_retained_ingest_id"], r["label"])
        for r in labels.dedup_log.collect()
    ]
    assert logged == [("id1", "parent_deduplicated:order", "id0", "gift")]
    _closes(labels, parsed, "order_label")


def test_a_failed_pre_transform_row_follows_its_quarantined_owner_too(spark):
    from pyspark.sql import functions as F

    tags = F.col("_parsed")["tags"]
    source = quality.ExplodeSource(
        array=ops.parse_embedded(tags, "json", "array<struct<sku:string,qty:string>>"),
        input=tags,
        reason="transform_failed:row_source:parse_embedded",
    )
    parsed, _, result = _owned(spark, [{"id": None, "tags": "not json"}], row_source=source)

    (row,) = result.quarantine.collect()
    assert row["_rule_ids"] == [
        "transform_failed:row_source:parse_embedded",
        "parent_quarantined:order",
    ]
    _closes(result, parsed)


def _broken(order, spark, how):
    """The owner's build, with its ledger or silver broken one way."""
    from pyspark.sql import functions as F

    ledger, silver = order.ledger, order.silver
    first = F.col("ingest_id") == "id0"
    if how == "missing":
        ledger = ledger.where(~first)
    elif how == "wrong_table":
        ledger = ledger.withColumn("target_table", F.lit("customer"))
    elif how == "repeated":
        ledger = ledger.unionByName(ledger.where(first))
    elif how == "contradictory":
        ledger = ledger.unionByName(
            ledger.where(first).withColumn("outcome", F.lit("all_quarantined"))
        )
    elif how == "mixed":
        ledger = ledger.withColumn("outcome", F.when(first, "mixed").otherwise(F.col("outcome")))
    elif how == "null_outcome":
        ledger = ledger.withColumn("outcome", F.when(~first, F.col("outcome")))
    elif how == "null_run":
        ledger = ledger.withColumn("run_id", F.when(~first, F.col("run_id")))
    elif how == "other_run":
        ledger = ledger.withColumn("run_id", F.when(first, "run-2").otherwise(F.col("run_id")))
    elif how == "no_retained":
        silver = silver.withColumn("_merged_ingest_ids", F.array().cast("array<string>"))
    return quality.OwnerDispositions("order", ledger, silver)


@pytest.mark.parametrize(
    ("how", "record", "problem", "failing"),
    [
        ("missing", "id0", "it has no ledger row", 2),
        ("wrong_table", "id0", "it has no ledger row", 6),  # no record has a row for order
        ("repeated", "id0", "it has 2 ledger rows", 2),
        ("contradictory", "id0", "it has 2 ledger rows", 2),
        ("mixed", "id0", "its ledger outcome is mixed, not a root row's", 2),
        ("null_outcome", "id0", "its ledger outcome is <null>, not a root row's", 2),
        ("other_run", "id0", "its ledger row is from run run-2", 2),
        ("null_run", "id0", "its ledger row is from run <null>", 2),
        ("no_retained", "id2", "it was deduplicated, but no kept row merges it", 2),
    ],
)
def test_an_owner_disposition_that_is_missing_or_invalid_fails_the_table(
    spark, how, record, problem, failing
):
    parsed = _parsed_orders(spark, OWNED)
    order = quality.build_entity(_order_plan(), parsed)
    plan = dataclasses.replace(_item_plan(), owner="order")
    result = quality.build_entity(plan, parsed, _broken(order, spark, how))

    unknown = [r for r in result.quarantine.collect() if r["_ingest_id"] == record]
    assert len(unknown) == 2  # never loaded as if its owner's row were
    assert all(r["_rule_ids"][-1] == "parent_unknown:order" for r in unknown)
    assert unknown[0]["_reason"].endswith(
        f"parent_unknown:order: no valid disposition for its order row in this record: {problem}"
    )
    assert record not in {r["_ingest_id"] for r in result.silver.collect()}
    assert result.dedup_log.where(f"_ingest_id = '{record}'").count() == 0
    (failure,) = result.failures
    assert failure.startswith(
        f"parent_unknown:order: {failing} rows' records have no valid disposition"
    )
    _closes(result, parsed)


def test_an_entity_refuses_to_build_without_its_owners_build_or_with_another(spark):
    parsed = _parsed_orders(spark, OWNED)
    order = quality.build_entity(_order_plan(), parsed)

    with pytest.raises(ValueError, match="order_item needs the dispositions of its owner order"):
        quality.build_entity(dataclasses.replace(_item_plan(), owner="order"), parsed)
    with pytest.raises(ValueError, match="order_item is owned by no entity, not order"):
        quality.build_entity(_item_plan(), parsed, _owner(order))
