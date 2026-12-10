"""Gold aggregates on real silver rows (ADR-0011, contract F, issue #10)."""

from __future__ import annotations

import pytest

from dma.runtime import aggregate

pytestmark = pytest.mark.spark

ROWS = [
    ("b1", "AZ", 4.0, 10, True, "i1"),
    ("b2", "AZ", 2.0, 5, True, "i2"),
    ("b3", "NV", 5.0, None, True, "i3"),
    ("b4", "NV", 3.0, 7, False, "i4"),
    ("b5", None, None, 1, True, "i5"),
]
SCHEMA = (
    "business_id string, state string, stars double, review_count bigint, is_open boolean, "
    "_ingest_id string"
)


def _silver(spark):
    return spark.createDataFrame(ROWS, SCHEMA)


def _plan(**overrides):
    plan = {
        "name": "business_by_state",
        "source": "business",
        "filters": (aggregate.Filter("is_open", "eq", True),),
        "group_by": (("state", "state"),),
        "measures": (
            aggregate.Measure("businesses", "count", None),
            aggregate.Measure("reviews", "sum", "review_count"),
            aggregate.Measure("avg_stars", "avg", "stars"),
        ),
    }
    return aggregate.GoldPlan(**{**plan, **overrides})


def _rows(df):
    return sorted((r.asDict() for r in df.collect()), key=lambda r: str(r.get("state")))


def test_gold_filters_groups_and_measures_with_spark_null_semantics(spark):
    result = aggregate.build_table(_plan(), _silver(spark), "run-1")

    assert result.table.columns == ["state", "businesses", "reviews", "avg_stars", "_run_id"]
    assert _rows(result.table) == [
        {"state": "AZ", "businesses": 2, "reviews": 15, "avg_stars": 3.0, "_run_id": "run-1"},
        {"state": "NV", "businesses": 1, "reviews": None, "avg_stars": 5.0, "_run_id": "run-1"},
        {"state": None, "businesses": 1, "reviews": 1, "avg_stars": None, "_run_id": "run-1"},
    ]
    assert result.counts == {"input": 5, "filtered": 4, "loaded": 3}
    assert result.failures == []


def test_group_by_takes_an_output_name(spark):
    plan = _plan(group_by=(("state", "region"),), measures=(_plan().measures[0],))

    result = aggregate.build_table(plan, _silver(spark), "r")

    assert result.table.columns == ["region", "businesses", "_run_id"]


def test_an_empty_group_by_gives_one_row_even_with_no_input(spark):
    plan = _plan(group_by=(), filters=(aggregate.Filter("stars", "gt", 10.0),))

    result = aggregate.build_table(plan, _silver(spark), "r")

    assert [r.asDict() for r in result.table.collect()] == [
        {"businesses": 0, "reviews": None, "avg_stars": None, "_run_id": "r"}
    ]
    assert result.failures == []


@pytest.mark.parametrize(
    ("op", "value", "kept"),
    [
        ("eq", 4.0, {"b1"}),
        ("ne", 4.0, {"b2", "b3", "b4"}),
        ("lt", 3.0, {"b2"}),
        ("le", 3.0, {"b2", "b4"}),
        ("gt", 3.0, {"b1", "b3"}),
        ("ge", 3.0, {"b1", "b3", "b4"}),
    ],
)
def test_each_comparison_drops_null_values(spark, op, value, kept):
    silver = _silver(spark)
    plan = _plan(filters=(aggregate.Filter("stars", op, value),))

    filtered = silver.where(aggregate.filter_condition(plan))

    assert {r["business_id"] for r in filtered.collect()} == kept


def test_the_grain_and_control_total_are_fail_rules_reported_like_silver_rules(spark):
    result = aggregate.build_table(_plan(), _silver(spark), "r")

    assert result.rules == [
        {
            "rule_id": "grain_unique",
            "kind": "unique",
            "column": "state",
            "severity": "fail",
            "level": "table",
            "failed": 0,
        },
        {
            "rule_id": "control_total",
            "kind": "control_total",
            "column": "businesses",
            "severity": "fail",
            "level": "table",
            "failed": 0,
        },
    ]


def test_without_a_row_count_measure_there_is_no_control_total(spark):
    plan = _plan(measures=(aggregate.Measure("reviews", "sum", "review_count"),))

    result = aggregate.build_table(plan, _silver(spark), "r")

    assert [r["rule_id"] for r in result.rules] == ["grain_unique"]


def test_a_broken_grain_or_control_total_fails_the_table(spark):
    silver = _silver(spark)
    table = aggregate.build_table(_plan(), silver, "r").table
    doubled = table.unionByName(table.where("state = 'AZ'"))

    judged = aggregate.judge(_plan(), doubled, filtered_rows=4)

    assert judged.failures == [
        "grain_unique (unique on state) failed for 2 rows",
        "control_total (businesses sums to 6, filtered silver has 4 rows) failed",
    ]


def test_release_unpersists_the_gold_table(spark):
    result = aggregate.build_table(_plan(), _silver(spark), "r")
    assert result.table.is_cached

    result.release()

    assert not result.table.is_cached


def test_an_empty_grain_with_no_row_at_all_fails(spark):
    plan = _plan(group_by=())
    empty = aggregate.build_table(plan, _silver(spark), "r").table.limit(0)

    judged = aggregate.judge(plan, empty, filtered_rows=0)

    assert judged.failures[0] == "grain_unique (unique on (one row)) failed for 1 rows"


# --- P0-core: one many-to-one join, count_distinct/min/max, in/is_null/is_not_null ---------

CITIES = [("AZ", "Arizona", "west"), ("NV", "Nevada", "west")]
CITY_SCHEMA = "state string, name string, region string, _ingest_id string"


def _cities(spark, rows=CITIES):
    return spark.createDataFrame([(*r, f"c{n}") for n, r in enumerate(rows)], CITY_SCHEMA)


def _joined_plan(**overrides):
    return _plan(
        join=aggregate.Join("state_dim", (("state", "state"),)),
        filters=(aggregate.Filter("business.is_open", "eq", True),),
        group_by=(("state_dim.region", "region"),),
        measures=(
            aggregate.Measure("businesses", "count", None),
            aggregate.Measure("states", "count_distinct", "state_dim.name"),
            aggregate.Measure("lowest", "min", "business.stars"),
            aggregate.Measure("highest", "max", "business.stars"),
        ),
        **overrides,
    )


def test_a_many_to_one_join_reads_dimension_columns(spark):
    result = aggregate.build_table(_joined_plan(), _silver(spark), "r", dimension=_cities(spark))

    rows = sorted((r.asDict() for r in result.table.collect()), key=lambda r: str(r["region"]))
    # b5 has no state: the left join keeps it, with a null region
    assert rows == [
        {
            "region": None,
            "businesses": 1,
            "states": 0,
            "lowest": None,
            "highest": None,
            "_run_id": "r",
        },
        {
            "region": "west",
            "businesses": 3,
            "states": 2,
            "lowest": 2.0,
            "highest": 5.0,
            "_run_id": "r",
        },
    ]
    assert result.rules[0] == {
        "rule_id": "join_row_count",
        "kind": "row_count",
        "column": "state_dim",
        "severity": "fail",
        "level": "table",
        "failed": 0,
    }
    assert result.failures == []


def test_a_dimension_key_that_repeats_fails_the_join_row_count(spark):
    doubled = _cities(spark, [*CITIES, ("AZ", "Arizona again", "west")])

    result = aggregate.build_table(_joined_plan(), _silver(spark), "r", dimension=doubled)

    assert result.failures[0] == (
        "join_row_count (joining state_dim made 7 rows from 5 business rows) failed"
    )
    assert result.rules[0]["failed"] == 2


def test_a_join_needs_the_dimension_silver(spark):
    with pytest.raises(ValueError, match="joins state_dim"):
        aggregate.build_table(_joined_plan(), _silver(spark), "r")


@pytest.mark.parametrize(
    ("flt", "kept"),
    [
        (aggregate.Filter("state", "in", ("AZ", "XX")), {"b1", "b2"}),
        (aggregate.Filter("state", "is_null"), {"b5"}),
        (aggregate.Filter("stars", "is_not_null"), {"b1", "b2", "b3", "b4"}),
    ],
)
def test_in_and_the_null_tests(spark, flt, kept):
    filtered = _silver(spark).where(aggregate.filter_condition(_plan(filters=(flt,))))
    assert {r["business_id"] for r in filtered.collect()} == kept


def test_filters_are_anded(spark):
    plan = _plan(
        filters=(
            aggregate.Filter("state", "in", ("AZ", "NV")),
            aggregate.Filter("is_open", "eq", True),
            aggregate.Filter("review_count", "is_not_null"),
        )
    )
    filtered = _silver(spark).where(aggregate.filter_condition(plan))
    assert {r["business_id"] for r in filtered.collect()} == {"b1", "b2"}
