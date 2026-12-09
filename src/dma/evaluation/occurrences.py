"""Resolve record occurrences to the current migration's `_ingest_id` (ADR-0021 amendment).

An occurrence is (frozen file sha256, `_source_position`). The batch manifest maps the sha256
to the file's `_source_file`; the landing maps (`_source_file`, `_source_position`) to the
`_ingest_id`. An occurrence that resolves to no landing row is an evaluation error.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from pathlib import Path

import pyarrow.parquet as pq

from dma.evaluation.reference import RecordOccurrence
from dma.workspace import LANDING_DIR, LANDING_FILE, read_json


class UnresolvedOccurrence(ValueError):
    """A reference that names no record of the batch: an evaluation error, never skipped."""


def resolve(
    occurrences: Sequence[RecordOccurrence],
    manifest_files: Iterable[dict],
    landing_rows: Iterable[dict],
) -> dict[RecordOccurrence, str]:
    """Each occurrence's `_ingest_id`. `manifest_files` are the manifest's `files` entries
    (`path`, `sha256`); `landing_rows` carry `_source_file`, `_source_position`, `_ingest_id`.

    Raises `UnresolvedOccurrence` listing every occurrence that does not resolve to exactly one
    landing row: its sha256 names no file of the batch, or several (the same file registered
    twice), or no landing row sits at its position, or several do. Ambiguity is never settled
    by picking one."""
    files_by_sha: dict[str, list[str]] = defaultdict(list)
    for f in manifest_files:
        files_by_sha[f["sha256"]].append(f["path"])
    problems: dict[RecordOccurrence, str] = {}
    wanted: dict[tuple[str, str], RecordOccurrence] = {}
    for o in occurrences:
        files = files_by_sha.get(o.file_sha256, [])
        if not files:
            problems[o] = "no file of the batch has this sha256"
        elif len(files) > 1:
            problems[o] = f"{len(files)} files of the batch have this sha256: {', '.join(files)}"
        else:
            wanted[(files[0], o.position)] = o
    found: dict[RecordOccurrence, list[str]] = defaultdict(list)
    for row in landing_rows:
        occurrence = wanted.get((row["_source_file"], row["_source_position"]))
        if occurrence is not None:
            found[occurrence].append(row["_ingest_id"])
    for o in wanted.values():
        ids = found.get(o, [])
        if not ids:
            problems[o] = "no landing row at this position"
        elif len(ids) > 1:
            problems[o] = f"{len(ids)} landing rows at this position"
    if problems:
        raise UnresolvedOccurrence(
            "unresolved record occurrences: "
            + "; ".join(f"{o.file_sha256[:12]}…:{o.position}: {why}" for o, why in problems.items())
        )
    return {o: found[o][0] for o in occurrences}


def resolve_in_batch(
    occurrences: Sequence[RecordOccurrence], batch_dir: Path
) -> dict[RecordOccurrence, str]:
    """`resolve` against a registered batch folder (its manifest and landing)."""
    manifest = read_json(batch_dir / "manifest.json")
    table = pq.read_table(
        batch_dir / LANDING_DIR / LANDING_FILE,
        columns=["_source_file", "_source_position", "_ingest_id"],
    )
    return resolve(occurrences, manifest["files"], table.to_pylist())
