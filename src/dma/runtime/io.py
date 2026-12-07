"""Table I/O behind one writer, so `table_format: parquet` is a config switch, not a redesign."""

from __future__ import annotations

from pathlib import Path

from pyspark.sql import DataFrame, SparkSession

_FORMATS = ("delta", "parquet")


def write_table(df: DataFrame, path: Path | str, table_format: str) -> None:
    """Write `df` to `path`, replacing any previous content (each run writes its own staging)."""
    _check(table_format)
    df.write.format(table_format).mode("overwrite").save(str(path))


def read_table(spark: SparkSession, path: Path | str, table_format: str) -> DataFrame:
    _check(table_format)
    return spark.read.format(table_format).load(str(path))


def _check(table_format: str) -> None:
    if table_format not in _FORMATS:
        raise ValueError(f"table_format must be one of {_FORMATS}, not {table_format!r}")
