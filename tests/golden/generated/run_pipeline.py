"""Run the pipeline: bronze, silver, gold, reconcile. Generated from spec v1; do not edit.

    python run_pipeline.py --config config.yaml

Runs from any working directory and never imports the app. Paths in the config are taken
relative to the config file's folder; every table is written under the run folder's staging.
Exit code 0 when every table published, 2 when some did, 1 when bronze or every table failed.
"""

from __future__ import annotations

import argparse
import json
import sys
import traceback
from pathlib import Path

import yaml
from pyspark.sql import DataFrame, SparkSession
from pyspark.sql import functions as F
from pyspark.sql.types import StructType

from dma_runtime.io import read_table, write_table
from dma_runtime.session import build_session

# the package's own modules, importable because Python puts this script's folder on sys.path
import bronze
import gold
import reconcile
import silver

HERE = Path(__file__).resolve().parent


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args(argv)
    config_path = args.config.resolve()
    base = config_path.parent
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    run_dir = (base / config["run_dir"]).resolve()
    staging = (base / config["staging"]).resolve()
    if not staging.is_relative_to(run_dir):
        raise SystemExit(f"staging {staging} must sit inside the run folder {run_dir}")
    table_format = config["table_format"]
    parse_schema = StructType.fromJson(
        json.loads((HERE / config["parse_schema"]).read_text(encoding="utf-8"))
    )

    spark = build_session(app_name=f"dma-{config['run_id']}", table_format=table_format)
    try:
        tables = _run(spark, config, base, staging, table_format, parse_schema)
    finally:
        spark.stop()
    return reconcile.write_reports(config, run_dir, tables)


def _run(
    spark: SparkSession,
    config: dict,
    base: Path,
    staging: Path,
    table_format: str,
    parse_schema: StructType,
) -> dict[str, dict]:
    tables: dict[str, dict] = {}

    def publish(name: str, layer: str, df: DataFrame, **counts: int) -> DataFrame:
        path = staging / layer / name
        write_table(df, path, table_format)
        summary = reconcile.summarize(spark, path, table_format)
        tables[name] = {
            "layer": layer,
            "status": "published",
            "path": str(path),
            **summary,
            **counts,
        }
        return read_table(spark, path, table_format)

    def fail(name: str, layer: str, exc: BaseException) -> None:
        traceback.print_exc()
        tables[name] = {"layer": layer, "status": "failed", "error": f"{type(exc).__name__}: {exc}"}

    try:
        records = bronze.build_bronze(spark, config, base)
        written = publish("bronze", "bronze", records)
        tables["bronze"]["parse_errors"] = written.where(F.col("_parse_error").isNotNull()).count()
    except Exception as exc:
        fail("bronze", "bronze", exc)
        return tables

    parsed = silver.parse(written, parse_schema)
    published: dict[str, DataFrame] = {}
    try:
        for name, build in silver.BUILDERS.items():
            try:
                table, counts = build(parsed)
                published[name] = publish(name, "silver", table, **counts)
            except Exception as exc:
                fail(name, "silver", exc)
        for name, table in gold.build_gold(published).items():
            try:
                publish(name, "gold", table)
            except Exception as exc:
                fail(name, "gold", exc)
    finally:
        parsed.unpersist()
    return tables


if __name__ == "__main__":
    sys.exit(main())
