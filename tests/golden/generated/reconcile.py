"""Reconcile: per-table status, report.json and published.json. Generated; do not edit.

Each table is `published` when it was written and read back with every fail-severity rule and
the ledger invariant passing, `failed` when one tripped or building it raised, and `blocked`
when a table it depends on did not publish. A content hash covers its rows, whatever their order, leaving out volatile columns, so a
rerun of the same spec on the same batch gives the same hash. The run's status follows from
its tables (ADR-0010): exit code 0 when every table published, 2 when some did, 1 when none
did or bronze failed.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

from pyspark.sql import SparkSession
from pyspark.sql import functions as F

from dma_runtime.io import read_table

VOLATILE = ("_run_id", "_ingested_at")
PREVIEW_ROWS = 20
EXIT_CODES = {"published": 0, "partially_published": 2, "failed": 1}


def summarize(spark: SparkSession, path: Path, table_format: str) -> dict:
    """Row count, content hash and a preview of a written table, read back from disk."""
    df = read_table(spark, path, table_format)
    columns = [c for c in df.columns if c not in VOLATILE]
    row = F.to_json(F.struct(*[df[c] for c in sorted(columns)]))
    hashed = df.select(F.sha2(row, 256).alias("h"))
    # Order-independent and computed by plain sums, so no task ever holds the whole table:
    # four 60-bit slices of each row's sha256, summed exactly as decimal(38,0).
    slices = [
        F.sum(F.conv(F.substring("h", 1 + 16 * i, 15), 16, 10).cast("decimal(38,0)"))
        for i in range(4)
    ]
    count, *sums = hashed.agg(F.count(F.lit(1)), *slices).first()
    digest = hashlib.sha256(":".join(str(v) for v in (count, *sums)).encode()).hexdigest()
    ordered = df.orderBy("_src_ordinal") if "_src_ordinal" in df.columns else df
    preview = [
        json.loads(r) for r in ordered.select(*columns).limit(PREVIEW_ROWS).toJSON().collect()
    ]
    return {"row_count": count, "content_hash": digest, "preview": preview}


def run_status(tables: dict[str, dict], ledger: dict) -> str:
    """ADR-0010: failed when bronze failed, the ledger could not be written or no target
    table (silver or gold) published; published when every table did; partially published
    otherwise. Bronze is the source, not a target: alone it never makes a run published."""
    if tables.get("bronze", {}).get("status") != "published" or ledger.get("status") == "failed":
        return "failed"
    statuses = [t["status"] for name, t in tables.items() if name != "bronze"]
    if all(s == "published" for s in statuses):
        return "published"
    return "partially_published" if "published" in statuses else "failed"


def write_reports(config: dict, run_dir: Path, tables: dict[str, dict], ledger: dict) -> int:
    """Write report.json and published.json into the run folder; return the exit code."""
    status = run_status(tables, ledger)
    report = {
        "run_id": config["run_id"],
        "batch_id": config["batch_id"],
        "spec_version": config["spec_version"],
        "status": status,
        "exit_code": EXIT_CODES[status],
        "tables": tables,
        "ledger": ledger,
    }
    published = {
        name: {k: t.get(k) for k in ("status", "row_count", "content_hash", "path")}
        for name, t in tables.items()
    }
    _write_json(run_dir / "report.json", report)
    _write_json(run_dir / "published.json", published)
    return EXIT_CODES[status]


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False)  # keep column order
        handle.write("\n")
    os.replace(tmp, path)
