"""Table I/O behind one writer, so `table_format: parquet` is a config switch, not a redesign."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Literal, get_args

if TYPE_CHECKING:  # config imports TableFormat; the UI process must not load pyspark (ADR-0003)
    from pyspark.sql import DataFrame, SparkSession

TableFormat = Literal["delta", "parquet"]
TABLE_FORMATS: tuple[str, ...] = get_args(TableFormat)


def write_table(df: DataFrame, path: Path | str, table_format: str) -> None:
    """Write `df` to `path`, replacing any previous content (each run writes its own staging)."""
    require_known_format(table_format)
    df.write.format(table_format).mode("overwrite").save(str(path))


def read_table(spark: SparkSession, path: Path | str, table_format: str) -> DataFrame:
    require_known_format(table_format)
    return spark.read.format(table_format).load(str(path))


def require_known_format(table_format: str) -> None:
    """The one check of `table_format`, shared by config, session factory and I/O."""
    if table_format not in TABLE_FORMATS:
        raise ValueError(f"table_format must be one of {TABLE_FORMATS}, not {table_format!r}")
