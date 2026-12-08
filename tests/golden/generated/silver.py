"""Silver: one build_<entity>() per entity. Generated from spec v1; do not edit.

Each mapping becomes step columns (`_<mapping_id>_s<N>`). A step fails when its input is not
null, its output is null and its operator is not intentionally null-producing; a row with a
failed step is held back from the table and counted as `transform_failed`.
"""

from __future__ import annotations

from pyspark.sql import DataFrame, Window
from pyspark.sql import functions as F

from dma_runtime import ops

ENTITIES = ("business",)
METADATA = ("_ingest_id", "_src_ordinal", "_batch_id", "_run_id")


def parse(bronze: DataFrame, parse_schema) -> DataFrame:
    """Parse `_raw` once per run: parseable rows only, PERMISSIVE from_json, cached."""
    parsed = bronze.where(F.col("_parse_error").isNull()).withColumn(
        "_parsed", F.from_json(F.col("_raw"), parse_schema, {"mode": "PERMISSIVE"})
    )
    return parsed.cache()


def _hold_back_failures(df: DataFrame, checks: list) -> tuple[DataFrame, int]:
    """Drop rows where any step failed; return the rest and how many were dropped."""
    if not checks:
        return df, 0
    failed = F.filter(F.array(*checks), lambda reason: reason.isNotNull())
    df = df.withColumn("_failed_steps", failed)
    kept = df.where(F.size("_failed_steps") == 0).drop("_failed_steps")
    return kept, df.count() - kept.count()


def _dedup(df: DataFrame, keys: list[str]) -> tuple[DataFrame, int]:
    """Keep the first row per key by `_src_ordinal`; the survivor lists the others in
    `_merged_ingest_ids`. Rows with a null key are never merged."""
    complete = F.lit(True)
    for key in keys:
        complete = complete & F.col(key).isNotNull()
    group = F.when(complete, F.to_json(F.struct(*[F.col(k) for k in keys]))).otherwise(
        F.concat(F.lit("\u0000"), F.col("_ingest_id"))
    )
    ordered = Window.partitionBy(group).orderBy("_src_ordinal")
    everyone = Window.partitionBy(group)
    ranked = df.withColumn("_rank", F.row_number().over(ordered)).withColumn(
        "_group_ids", F.array_sort(F.collect_list("_ingest_id").over(everyone))
    )
    survivors = (
        ranked.where(F.col("_rank") == 1)
        .withColumn("_merged_ingest_ids", F.array_remove("_group_ids", F.col("_ingest_id")))
        .drop("_rank", "_group_ids")
    )
    return survivors, df.count() - survivors.count()


def build_business(parsed: DataFrame) -> tuple[DataFrame, dict]:
    """Entity business: root rows, 12 executable mappings."""
    df = parsed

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

    checks = [
        F.when(
            F.col("_m-001_s0").isNotNull() & F.col("_m-001_s1").isNull(),
            F.lit("transform_failed:m-001:trim"),
        ),
        F.when(
            F.col("_m-002_s0").isNotNull() & F.col("_m-002_s1").isNull(),
            F.lit("transform_failed:m-002:trim"),
        ),
        F.when(
            F.col("_m-003_s0").isNotNull() & F.col("_m-003_s1").isNull(),
            F.lit("transform_failed:m-003:trim"),
        ),
        F.when(
            F.col("_m-004_s0").isNotNull() & F.col("_m-004_s1").isNull(),
            F.lit("transform_failed:m-004:trim"),
        ),
        F.when(
            F.col("_m-005_s0").isNotNull() & F.col("_m-005_s1").isNull(),
            F.lit("transform_failed:m-005:trim"),
        ),
        F.when(
            F.col("_m-006_s0").isNotNull() & F.col("_m-006_s1").isNull(),
            F.lit("transform_failed:m-006:trim"),
        ),
        F.when(
            F.col("_m-011_s0").isNotNull() & F.col("_m-011_s1").isNull(),
            F.lit("transform_failed:m-011:cast"),
        ),
        F.when(
            F.col("_m-011_s1").isNotNull() & F.col("_m-011_s2").isNull(),
            F.lit("transform_failed:m-011:to_boolean"),
        ),
        F.when(
            F.col("_m-012_s0").isNotNull() & F.col("_m-012_s1").isNull(),
            F.lit("transform_failed:m-012:trim"),
        ),
    ]
    df, transform_failed = _hold_back_failures(df, checks)
    table = df.select(
        F.col("_m-001_s1").alias("business_id"),
        F.col("_m-002_s2").alias("name"),
        F.col("_m-003_s2").alias("address"),
        F.col("_m-004_s1").alias("city"),
        F.col("_m-005_s1").alias("state"),
        F.col("_m-006_s2").alias("postal_code"),
        F.col("_m-007_s0").alias("latitude"),
        F.col("_m-008_s0").alias("longitude"),
        F.col("_m-009_s0").alias("stars"),
        F.col("_m-010_s0").alias("review_count"),
        F.col("_m-011_s2").alias("is_open"),
        F.col("_m-012_s2").alias("categories"),
        *METADATA,
    )
    table, deduplicated = _dedup(table, list(("business_id",)))
    return table, {"transform_failed": transform_failed, "deduplicated": deduplicated}


BUILDERS = {
    "business": build_business,
}
