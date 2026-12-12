"""Run the pipeline: bronze, silver, gold, reconcile. Generated from spec v1; do not edit.

    python run_pipeline.py --config config.yaml

Runs from any working directory and never imports the app. Paths in the config are taken
relative to the config file's folder; every table is written under the run folder's staging.
The config's `blocked_tables` are tables a batch's drift excludes: they and their dependants
are reported blocked, and the rest run as usual.
Exit code 0 when every table published, 2 when some did, 1 when bronze or every table failed.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import traceback
from pathlib import Path

import yaml
from pyspark.sql import DataFrame, SparkSession
from pyspark.sql import functions as F
from pyspark.sql.types import StructType

from dma_runtime import aggregate, quality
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
        tables, ledger = _run(spark, config, base, staging, table_format, parse_schema)
    finally:
        spark.stop()
    return reconcile.write_reports(config, run_dir, tables, ledger)


def _run(
    spark: SparkSession,
    config: dict,
    base: Path,
    staging: Path,
    table_format: str,
    parse_schema: StructType,
) -> tuple[dict[str, dict], dict]:
    """Every table's entry for the report, and the ledger's."""
    tables: dict[str, dict] = {}

    def write(name: str, layer: str, df: DataFrame) -> tuple[DataFrame, dict]:
        path = staging / layer / name
        write_table(df, path, table_format)
        summary = reconcile.summarize(spark, path, table_format)
        return read_table(spark, path, table_format), {"path": str(path), **summary}

    def fail(name: str, layer: str, exc: BaseException) -> None:
        traceback.print_exc()
        tables[name] = {
            "layer": layer,
            "status": "failed",
            "reason": f"{type(exc).__name__}: {exc}",
        }

    try:
        written, summary = write("bronze", "bronze", bronze.build_bronze(spark, config, base))
        parse_errors = written.where(F.col("_parse_error").isNotNull()).count()
        tables["bronze"] = {"layer": "bronze", "status": "published", **summary}
        tables["bronze"]["parse_errors"] = parse_errors
    except Exception as exc:
        fail("bronze", "bronze", exc)
        return tables, {"status": "not_written", "reason": "bronze failed"}

    records = tables["bronze"]["row_count"]
    blocked_by_drift = config["blocked_tables"]

    def blocked(name: str, layer: str, why: str) -> None:
        tables[name] = {
            "layer": layer,
            "status": "blocked",
            "reason": f"{why}; not processed: {records} records",
        }

    parsed = silver.parse(written, parse_schema)
    published: dict[str, DataFrame] = {}
    ledgers: list[DataFrame] = []
    # each published entity's ledger and silver: an owned entity's rows follow them
    built: dict[str, quality.OwnerDispositions] = {}
    results: list[quality.EntityResult | aggregate.GoldResult] = []
    try:
        for name in silver.ORDER:
            owner = silver.OWNER[name]
            # an owner precedes its entity through its parents; it is named too, to be explicit
            needs = dict.fromkeys([*silver.PARENTS[name], *([owner] if owner else [])])
            missing = [p for p in needs if p not in published]
            if name in blocked_by_drift:
                blocked(name, "silver", blocked_by_drift[name])
                continue
            if missing:
                blocked(name, "silver", f"{', '.join(missing)} did not publish")
                continue
            try:
                # only a published owner's build is passed: its ledger passed every invariant
                result = quality.build_entity(
                    silver.PLANS[name](), parsed, built[owner] if owner else None
                )
                results.append(result)
                quarantine, q_summary = write(name, "quarantine", result.quarantine)
                dedup_log, d_summary = write(name, "dedup_log", result.dedup_log)
                # written before the ledger check so invariant 3 counts the tables as written
                silver_table, s_summary = write(name, "silver", result.silver)
                breaches = quality.check_ledger(
                    result.ledger,
                    written,
                    name,
                    silver_rows=s_summary["row_count"],
                    quarantine_rows=q_summary["row_count"],
                    dedup_log_rows=d_summary["row_count"],
                )
                ledgers.append(result.ledger)
                entry = {
                    "layer": "silver",
                    **result.counts,
                    "rules": result.rules,
                    "quarantine": {**q_summary, "reasons": _reason_counts(quarantine)},
                    "dedup_log": {**d_summary, "reasons": _disposition_counts(dedup_log)},
                }
                failures = result.failures + breaches
                if failures:
                    shutil.rmtree(staging / "silver" / name, ignore_errors=True)
                    tables[name] = {**entry, "status": "failed", "reason": "; ".join(failures)}
                    continue
                published[name] = silver_table
                built[name] = quality.OwnerDispositions(name, result.ledger, silver_table)
                tables[name] = {**entry, **s_summary, "status": "published"}
            except Exception as exc:
                fail(name, "silver", exc)
        ledger = _write_ledger(ledgers, staging, table_format, spark)
        for name in gold.TABLES:
            plan = gold.PLANS[name]
            if name in blocked_by_drift:  # a batch's drift excludes it first (ADR-0019)
                blocked(name, "gold", blocked_by_drift[name])
                continue
            reads = [plan.source] + ([plan.join.to] if plan.join else [])
            missing = [entity for entity in reads if entity not in published]
            if missing:
                blocked(name, "gold", f"{', '.join(missing)} did not publish")
                continue
            try:
                dimension = published[plan.join.to] if plan.join else None
                built = aggregate.build_table(
                    plan, published[plan.source], config["run_id"], dimension
                )
                results.append(built)
                entry = {"layer": "gold", **built.counts, "rules": built.rules}
                if built.failures:
                    tables[name] = {
                        **entry,
                        "status": "failed",
                        "reason": "; ".join(built.failures),
                    }
                    continue
                _, g_summary = write(name, "gold", built.table)
                tables[name] = {**entry, **g_summary, "status": "published"}
            except Exception as exc:
                fail(name, "gold", exc)
    finally:
        parsed.unpersist()
        for result in results:
            result.release()
    return tables, ledger


def _reason_counts(quarantine: DataFrame) -> dict[str, int]:
    """Quarantined rows per rule id; a row that failed two rules counts under both."""
    counted = quarantine.select(F.explode("_rule_ids").alias("rule")).groupBy("rule").count()
    return {r["rule"]: r["count"] for r in counted.orderBy("rule").collect()}


def _disposition_counts(dedup_log: DataFrame) -> dict[str, int]:
    """Discarded rows per disposition: `duplicate`, or `parent_deduplicated:<owner>`."""
    counted = dedup_log.groupBy("_disposition").count()
    return {r["_disposition"]: r["count"] for r in counted.orderBy("_disposition").collect()}


def _write_ledger(
    parts: list[DataFrame], staging: Path, table_format: str, spark: SparkSession
) -> dict:
    """The disposition ledger of every silver table that executed. Failing to write it fails
    the run (contract A)."""
    if not parts:
        return {"status": "not_written", "reason": "no silver table executed"}
    try:
        ledger = parts[0]
        for part in parts[1:]:
            ledger = ledger.unionByName(part)
        path = staging / "ledger"
        write_table(ledger, path, table_format)
        rows = read_table(spark, path, table_format)
        outcomes = {
            r["outcome"]: r["count"]
            for r in rows.groupBy("outcome").count().orderBy("outcome").collect()
        }
        return {
            "status": "written",
            "path": str(path),
            "row_count": rows.count(),
            "outcomes": outcomes,
        }
    except Exception as exc:
        traceback.print_exc()
        return {"status": "failed", "reason": f"{type(exc).__name__}: {exc}"}


if __name__ == "__main__":
    sys.exit(main())
