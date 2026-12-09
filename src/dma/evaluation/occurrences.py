"""Resolve record occurrences to the current migration's `_ingest_id` (ADR-0021 amendment).

An occurrence is (frozen file sha256, `_source_position`). The batch manifest maps the sha256
to the file's `_source_file`; the landing maps (`_source_file`, `_source_position`) to the
`_ingest_id`. An occurrence that resolves to no landing row is an evaluation error.
"""

from __future__ import annotations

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
    Raises `UnresolvedOccurrence` listing every occurrence that does not resolve."""
    file_by_sha = {f["sha256"]: f["path"] for f in manifest_files}
    wanted = {
        (file_by_sha[o.file_sha256], o.position): o
        for o in occurrences
        if o.file_sha256 in file_by_sha
    }
    found: dict[RecordOccurrence, str] = {}
    for row in landing_rows:
        occurrence = wanted.get((row["_source_file"], row["_source_position"]))
        if occurrence is not None:
            found[occurrence] = row["_ingest_id"]
    problems = [
        f"{o.file_sha256[:12]}…:{o.position}: "
        + (
            "no file of the batch has this sha256"
            if o.file_sha256 not in file_by_sha
            else "no landing row at this position"
        )
        for o in occurrences
        if o not in found
    ]
    if problems:
        raise UnresolvedOccurrence("unresolved record occurrences: " + "; ".join(problems))
    return found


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
