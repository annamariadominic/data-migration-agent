"""The evaluation rows job (ADR-0003): what a run gave a set of records, read from its tables.

    python -m dma.jobs.eval_rows --input input.json --out rows.json

Input: the run's table format, per silver entity the paths of its silver and quarantine
tables (a table the run did not publish is left out), the ledger's path, the ingest ids to
read (`null`: every record), and per gold table its path. Output: `rows`, per entity and
ingest id, the rows in element order: `loaded` rows from silver, `quarantined` rows with their
rule ids, and one `deduplicated` row (no values kept) per row the ledger counts as
deduplicated; and `gold`, every row of each gold table. Values are the typed columns, metadata
(`_`-prefixed) dropped, written as JSON: decimals as strings, dates and timestamps in ISO 8601
(timestamps are UTC, the session time zone).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

SRC_POS = "_src_pos"


def jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dt.datetime | dt.date):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [jsonable(v) for v in value]
    return value


def read_rows(spark, spec: dict) -> dict[str, dict[str, list[dict]]]:
    from pyspark.sql import functions as F

    fmt = spec["table_format"]
    wanted = spec.get("ingest_ids")
    out: dict[str, dict[str, list[tuple[Any, dict]]]] = {}

    def read(path: str, column: str = "_ingest_id"):
        frame = spark.read.format(fmt).load(path)
        return frame if wanted is None else frame.where(F.col(column).isin(list(wanted)))

    for entity, paths in spec["entities"].items():
        rows = out.setdefault(entity, {})
        for kind, disposition in (("silver", "loaded"), ("quarantine", "quarantined")):
            if not paths.get(kind):
                continue
            for row in read(paths[kind]).collect():
                data = row.asDict(recursive=True)
                rows.setdefault(data["_ingest_id"], []).append(
                    (
                        data.get(SRC_POS),
                        {
                            "disposition": disposition,
                            "values": {
                                k: jsonable(v) for k, v in data.items() if not k.startswith("_")
                            },
                            "rule_ids": list(data.get("_rule_ids") or []),
                        },
                    )
                )
    if spec.get("ledger"):
        ledger = read(spec["ledger"], "ingest_id").where(F.col("deduplicated_rows") > 0)
        for row in ledger.collect():
            if row["target_table"] not in spec["entities"]:
                continue  # an entity the run did not publish gives no rows
            rows = out.setdefault(row["target_table"], {})
            for _ in range(row["deduplicated_rows"]):
                rows.setdefault(row["ingest_id"], []).append(
                    (None, {"disposition": "deduplicated", "values": {}, "rule_ids": []})
                )
    return {
        entity: {
            ingest_id: [r for _, r in sorted(found, key=lambda x: (x[0] is None, x[0] or 0))]
            for ingest_id, found in rows.items()
        }
        for entity, rows in out.items()
    }


def read_gold(spark, spec: dict) -> dict[str, list[dict]]:
    fmt = spec["table_format"]
    return {
        name: [
            {k: jsonable(v) for k, v in row.asDict(recursive=True).items() if not k.startswith("_")}
            for row in spark.read.format(fmt).load(path).collect()
        ]
        for name, path in (spec.get("gold") or {}).items()
    }


def main(argv: list[str] | None = None) -> None:
    from dma.runtime.session import build_session
    from dma.workspace import write_json

    parser = argparse.ArgumentParser(description="Read a run's rows for evaluation.")
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    spec = json.loads(args.input.read_text(encoding="utf-8"))
    spark = build_session(app_name="dma-eval-rows", table_format=spec["table_format"])
    try:
        out = {"rows": read_rows(spark, spec), "gold": read_gold(spark, spec)}
    finally:
        spark.stop()
    write_json(args.out, out)


if __name__ == "__main__":
    main()
