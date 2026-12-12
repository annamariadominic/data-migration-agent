"""Silver: one plan per entity. Generated from spec v1; do not edit.

Each entity's plan holds its mappings as step columns (`_<mapping_id>_s<N>`), its rules as
literal expressions and its keys; `dma_runtime.quality.build_entity` runs the fixed order:
parse gate, row source, mappings, row rules, severity split, dedup, table rules, counts and
ledger. A step fails when its input is not null, its output is null and its operator is not
intentionally null-producing. An exploded entity's `owner` is the one root entity its foreign
keys reach: its rows from a record are quarantined or discarded with the owner's row in that
record. No other foreign key propagates a disposition, and none is enforced (ADR-0022).
"""

from __future__ import annotations

from pyspark.sql import DataFrame
from pyspark.sql import functions as F

from dma_runtime import ops, quality

ORDER = ("business",)  # parents first
PARENTS = {
    "business": (),
}
OWNER = {  # the root entity whose row disposition each entity's rows follow (ADR-0022)
    "business": None,
}


def parse(bronze: DataFrame, parse_schema) -> DataFrame:
    """Parse `_raw` once per run with PERMISSIVE from_json, cached. Every bronze row stays:
    the parse gate quarantines the ones `json.loads` refused (their `_parsed` is null)."""
    parsed = bronze.withColumn(
        "_parsed",
        F.when(
            F.col("_parse_error").isNull(),
            F.from_json(F.col("_raw"), parse_schema, {"mode": "PERMISSIVE"}),
        ),
    )
    return parsed.cache()


def _steps_business(df: DataFrame) -> DataFrame:
    """Entity business: 12 executable mappings."""

    # m-001  business_id -> business.business_id  [approved by hand_written, spec v1]
    df = df.withColumn("_m-001_s0", F.col("_parsed")["business_id"])
    df = df.withColumn("_m-001_s1", ops.trim(F.col("_m-001_s0")))

    # m-002  name -> business.name  [approved by hand_written, spec v1]
    df = df.withColumn("_m-002_s0", F.col("_parsed")["name"])
    df = df.withColumn("_m-002_s1", ops.trim(F.col("_m-002_s0")))
    df = df.withColumn("_m-002_s2", ops.null_if(F.col("_m-002_s1"), values=("",)))

    # m-003  address -> business.address  [approved by hand_written, spec v1]
    df = df.withColumn("_m-003_s0", F.col("_parsed")["address"])
    df = df.withColumn("_m-003_s1", ops.trim(F.col("_m-003_s0")))
    df = df.withColumn("_m-003_s2", ops.null_if(F.col("_m-003_s1"), values=("",)))

    # m-004  city -> business.city  [approved by hand_written, spec v1]
    df = df.withColumn("_m-004_s0", F.col("_parsed")["city"])
    df = df.withColumn("_m-004_s1", ops.trim(F.col("_m-004_s0")))

    # m-005  state -> business.state  [approved by hand_written, spec v1]
    df = df.withColumn("_m-005_s0", F.col("_parsed")["state"])
    df = df.withColumn("_m-005_s1", ops.trim(F.col("_m-005_s0")))

    # m-006  postal_code -> business.postal_code  [approved by hand_written, spec v1]
    df = df.withColumn("_m-006_s0", F.col("_parsed")["postal_code"])
    df = df.withColumn("_m-006_s1", ops.trim(F.col("_m-006_s0")))
    df = df.withColumn("_m-006_s2", ops.null_if(F.col("_m-006_s1"), values=("",)))

    # m-007  latitude -> business.latitude  [approved by hand_written, spec v1]
    df = df.withColumn("_m-007_s0", F.col("_parsed")["latitude"])

    # m-008  longitude -> business.longitude  [approved by hand_written, spec v1]
    df = df.withColumn("_m-008_s0", F.col("_parsed")["longitude"])

    # m-009  stars -> business.stars  [approved by hand_written, spec v1]
    df = df.withColumn("_m-009_s0", F.col("_parsed")["stars"])

    # m-010  review_count -> business.review_count  [approved by hand_written, spec v1]
    df = df.withColumn("_m-010_s0", F.col("_parsed")["review_count"])
    df = df.withColumn("_m-010_s1", ops.cast(F.col("_m-010_s0"), to="bigint"))

    # m-011  is_open -> business.is_open  [approved by hand_written, spec v1]
    df = df.withColumn("_m-011_s0", F.col("_parsed")["is_open"])
    df = df.withColumn("_m-011_s1", ops.cast(F.col("_m-011_s0"), to="string"))
    df = df.withColumn(
        "_m-011_s2", ops.to_boolean(F.col("_m-011_s1"), true_values=("1",), false_values=("0",))
    )

    # m-012  categories -> business.categories  [approved by hand_written, spec v1]
    df = df.withColumn("_m-012_s0", F.col("_parsed")["categories"])
    df = df.withColumn("_m-012_s1", ops.trim(F.col("_m-012_s0")))
    df = df.withColumn("_m-012_s2", ops.null_if(F.col("_m-012_s1"), values=("",)))
    return df


def plan_business() -> quality.EntityPlan:
    return quality.EntityPlan(
        name="business",
        steps=_steps_business,
        columns=(
            quality.OutputColumn("business_id", "string", F.col("_m-001_s1")),
            quality.OutputColumn("name", "string", F.col("_m-002_s2")),
            quality.OutputColumn("address", "string", F.col("_m-003_s2")),
            quality.OutputColumn("city", "string", F.col("_m-004_s1")),
            quality.OutputColumn("state", "string", F.col("_m-005_s1")),
            quality.OutputColumn("postal_code", "string", F.col("_m-006_s2")),
            quality.OutputColumn("latitude", "double", F.col("_m-007_s0")),
            quality.OutputColumn("longitude", "double", F.col("_m-008_s0")),
            quality.OutputColumn("stars", "double", F.col("_m-009_s0")),
            quality.OutputColumn("review_count", "bigint", F.col("_m-010_s1")),
            quality.OutputColumn("is_open", "boolean", F.col("_m-011_s2")),
            quality.OutputColumn("categories", "string", F.col("_m-012_s2")),
        ),
        checks=(
            quality.StepCheck(
                "transform_failed:m-001:trim",
                "business_id",
                F.col("_m-001_s0").isNotNull() & F.col("_m-001_s1").isNull(),
            ),
            quality.StepCheck(
                "transform_failed:m-002:trim",
                "name",
                F.col("_m-002_s0").isNotNull() & F.col("_m-002_s1").isNull(),
            ),
            quality.StepCheck(
                "transform_failed:m-003:trim",
                "address",
                F.col("_m-003_s0").isNotNull() & F.col("_m-003_s1").isNull(),
            ),
            quality.StepCheck(
                "transform_failed:m-004:trim",
                "city",
                F.col("_m-004_s0").isNotNull() & F.col("_m-004_s1").isNull(),
            ),
            quality.StepCheck(
                "transform_failed:m-005:trim",
                "state",
                F.col("_m-005_s0").isNotNull() & F.col("_m-005_s1").isNull(),
            ),
            quality.StepCheck(
                "transform_failed:m-006:trim",
                "postal_code",
                F.col("_m-006_s0").isNotNull() & F.col("_m-006_s1").isNull(),
            ),
            quality.StepCheck(
                "transform_failed:m-010:cast",
                "review_count",
                F.col("_m-010_s0").isNotNull() & F.col("_m-010_s1").isNull(),
            ),
            quality.StepCheck(
                "transform_failed:m-011:cast",
                "is_open",
                F.col("_m-011_s0").isNotNull() & F.col("_m-011_s1").isNull(),
            ),
            quality.StepCheck(
                "transform_failed:m-011:to_boolean",
                "is_open",
                F.col("_m-011_s1").isNotNull() & F.col("_m-011_s2").isNull(),
            ),
            quality.StepCheck(
                "transform_failed:m-012:trim",
                "categories",
                F.col("_m-012_s0").isNotNull() & F.col("_m-012_s1").isNull(),
            ),
        ),
        row_rules=(
            # r-001  not_null on business.business_id  [quarantine, hand_written]
            quality.Rule(
                "r-001",
                "not_null",
                "business_id",
                "quarantine",
                quality.not_null(F.col("business_id"), allow_null=False),
            ),
            # r-002  range on business.stars  [quarantine, hand_written]
            quality.Rule(
                "r-002",
                "range",
                "stars",
                "quarantine",
                quality.in_range(F.col("stars"), min=1.0, max=5.0, allow_null=True),
            ),
        ),
        table_rules=(),
        primary_key=("business_id",),
        dedup_keys=("business_id",),
    )


PLANS = {
    "business": plan_business,
}
