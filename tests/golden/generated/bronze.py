"""Bronze: the batch's records as raw text plus metadata. Generated; do not edit.

Bronze reads the batch's landing when the config names one for this batch. Otherwise it
checks each source file's full content hash against the manifest and re-runs the record
reader, which gives the same ids, positions and record hashes as registration did. Bronze
never stores a parsed struct (ADR-0005).
"""

from __future__ import annotations

from pathlib import Path

from pyspark.sql import DataFrame, SparkSession
from pyspark.sql import functions as F

from dma_runtime.reader import LANDING_COLUMNS, SourceFile, read_jsonl, verified

LANDING_DDL = (
    "_source_file string, _source_position string, _src_ordinal bigint, _ingest_id string, "
    "_raw string, _record_hash string, _parse_error string"
)


def build_bronze(spark: SparkSession, config: dict, base: Path) -> DataFrame:
    landing = config.get("landing")
    if landing and (base / landing).is_dir():
        records = spark.read.parquet(str(base / landing)).select(*LANDING_COLUMNS)
    else:
        records = _from_sources(spark, config, base)
    return (
        records.withColumn("_batch_id", F.lit(config["batch_id"]))
        .withColumn("_run_id", F.lit(config["run_id"]))
        .withColumn("_ingested_at", F.current_timestamp())
    )


def _from_sources(spark: SparkSession, config: dict, base: Path) -> DataFrame:
    sources = verified(
        [
            SourceFile(path=base / s["path"], relative=s["relative"], sha256=s["sha256"])
            for s in config["sources"]
        ]
    )
    rows = [
        tuple(row[c] for c in LANDING_COLUMNS)
        for row in read_jsonl(sources, source_id=config["source_id"])
    ]
    return spark.createDataFrame(rows, LANDING_DDL)
