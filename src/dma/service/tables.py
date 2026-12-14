"""Reading a run's written tables for the report, without Spark.

A Delta table is its `_delta_log`: the data files are those added and not removed, replayed
in commit order from the last checkpoint. A Parquet table (table_format: parquet) is every
`*.parquet` file in its folder. Either way the files are read with pyarrow, so the report can
show a whole gold table, not only the preview the pipeline wrote into report.json.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pyarrow as pa
import pyarrow.parquet as pq


class TableUnreadable(Exception):
    """The folder holds no readable table."""


def data_files(folder: Path) -> list[Path]:
    """The files that make up the table now, in a stable order."""
    log = folder / "_delta_log"
    if not log.is_dir():
        files = sorted(folder.glob("*.parquet"))
        if not files:
            raise TableUnreadable(f"{folder.name}: no Delta log and no Parquet file")
        return files
    live: dict[str, None] = {}
    start = -1
    last = log / "_last_checkpoint"
    if last.is_file():
        version = int(json.loads(last.read_text())["version"])
        for part in sorted(log.glob(f"{version:020d}.checkpoint*.parquet")):
            for row in pq.read_table(part, columns=["add", "remove"]).to_pylist():
                if row.get("add"):
                    live[row["add"]["path"]] = None
                if row.get("remove"):
                    live.pop(row["remove"]["path"], None)
        start = version
    for commit in sorted(log.glob("*.json")):
        if int(commit.stem) <= start:
            continue
        for line in commit.read_text().splitlines():
            if not line.strip():
                continue
            action = json.loads(line)
            if "add" in action:
                live[action["add"]["path"]] = None
            elif "remove" in action:
                live.pop(action["remove"]["path"], None)
    return [folder / unquote(p) for p in live]


def read_table(
    folder: Path, *, columns: Sequence[str] | None = None, limit: int | None = None
) -> pa.Table:
    """The table's rows (the first `limit`, if given), its columns as written."""
    files = data_files(folder)
    if not files:
        if not (folder / "_delta_log").is_dir():
            raise TableUnreadable(f"{folder.name}: no data file")
        return pa.table({})
    parts: list[pa.Table] = []
    rows = 0
    for path in files:
        part = pq.read_table(path, columns=list(columns) if columns else None)
        parts.append(part)
        rows += part.num_rows
        if limit is not None and rows >= limit:
            break
    table = pa.concat_tables(parts, promote_options="default")
    return table.slice(0, limit) if limit is not None else table


@dataclass(frozen=True)
class DedupPair:
    """A row dedup discarded, beside the row of its key that was kept (None if not found)."""

    discarded: dict[str, Any]
    kept: dict[str, Any] | None
    reason: str


def dedup_pairs(
    discarded: Iterable[dict[str, Any]], silver: pa.Table, keys: Sequence[str]
) -> list[DedupPair]:
    """Pair each discarded row with the published row holding its dedup key. Only the key
    decides: a kept row may differ from the discarded one in any other column."""
    kept: dict[tuple[Any, ...], dict[str, Any]] = {}
    if keys and all(k in silver.column_names for k in keys):
        for row in silver.to_pylist():
            kept.setdefault(tuple(row[k] for k in keys), row)
    pairs = []
    for row in discarded:
        key = tuple(row.get(k) for k in keys)
        pairs.append(
            DedupPair(
                discarded=row,
                kept=kept.get(key) if keys else None,
                reason=str(row.get("_reason") or row.get("_disposition") or ""),
            )
        )
    return pairs
