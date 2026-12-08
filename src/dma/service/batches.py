"""Batch registration (ADR-0005, ADR-0015).

A batch is a set of input files. Uploads (and picked files with copy=True) are copied into the
batch's raw/ folder; other picked files are referenced where they lie and fully hashed. The
batch_id is a hash of the manifest's identity (record format plus each file's relative path, size
and sha256), so registering the same files twice returns the existing batch. A new batch is built
in a hidden staging folder and renamed into place, so a half-registered batch is never visible.

Registration also infers the batch's source contract: `infer_schema` runs as a Spark subprocess
over the landing (ADR-0003) and writes `contract.json` before the batch becomes visible.

Later reads go through `verify`: size and mtime must still match the manifest (or, with
full_rehash, the content hash), otherwise it fails loudly.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from dma.runtime.reader import SourceFile, read_jsonl
from dma.service.errors import (
    BatchFilesChanged,
    BatchIncomplete,
    BatchNotFound,
    ContractInferenceFailed,
    ContractNotFound,
    InvalidBatch,
)
from dma.service.models import Batch, BatchFile, SourceContract, Upload
from dma.workspace import CONTRACT_FILE, LANDING_DIR, Workspace, sha256_file

RECORD_FORMAT = "jsonl"
DATASET_SUFFIXES = (".jsonl", ".ndjson")


@dataclass(frozen=True)
class _Input:
    relative: str
    source: Path | None  # a file on disk to hash, read and maybe copy
    data: bytes | None  # an upload's bytes
    copy: bool


def batch_id_for(files: list[tuple[str, int, str]]) -> str:
    """16 hex chars of the sha256 of the manifest identity: format plus (path, size, sha256)."""
    identity = {
        "record_format": RECORD_FORMAT,
        "files": [{"path": p, "size": size, "sha256": sha} for p, size, sha in files],
    }
    canonical = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def uploads_to_inputs(uploads: Sequence[Upload]) -> list[_Input]:
    inputs = []
    for upload in uploads:
        name = Path(upload.name.replace("\\", "/")).name
        if not name or name.startswith("."):
            raise InvalidBatch(f"cannot use upload name {upload.name!r}")
        inputs.append(_Input(relative=name, source=None, data=upload.data, copy=True))
    return _checked(inputs)


def paths_to_inputs(paths: Sequence[Path | str], copy: bool) -> list[_Input]:
    resolved = [Path(p).expanduser().resolve() for p in paths]
    for path in resolved:
        if not path.is_file():
            raise InvalidBatch(f"no such file: {path}")
    if not resolved:
        raise InvalidBatch("a batch needs at least one file")
    root = Path(os.path.commonpath([p.parent for p in resolved]))
    return _checked(
        [
            _Input(relative=p.relative_to(root).as_posix(), source=p, data=None, copy=copy)
            for p in resolved
        ]
    )


def _checked(inputs: list[_Input]) -> list[_Input]:
    if not inputs:
        raise InvalidBatch("a batch needs at least one file")
    names = [i.relative for i in inputs]
    odd = sorted(n for n in names if "\\" in n)
    if odd:
        raise InvalidBatch(f"file names cannot contain a backslash: {', '.join(odd)}")
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise InvalidBatch(f"the same file name appears twice: {', '.join(duplicates)}")
    return sorted(inputs, key=lambda i: i.relative)


def register(
    workspace: Workspace, migration_id: str, source_id: str, inputs: list[_Input]
) -> Batch:
    hashed = [(i, *_fingerprint(workspace, i)) for i in inputs]
    _refuse_identical_content([(i.relative, sha) for i, _, sha in hashed])
    batch_id = batch_id_for([(i.relative, stat[0], sha) for i, stat, sha in hashed])
    if workspace.batch_exists(migration_id, batch_id):
        return _reusable(workspace, migration_id, batch_id, inputs)

    staging = workspace.staging_batch_dir(migration_id)
    try:
        files, sources = [], []
        for item, (size, mtime_ns), sha in hashed:
            if item.copy:
                target = staging / "raw" / item.relative
                if item.data is not None:
                    workspace.write_bytes(target, item.data)
                else:
                    assert item.source is not None
                    workspace.copy_file(item.source, target)
                    _require_unchanged(workspace, item, (size, mtime_ns))
                read_from, location = target, None
                mtime_ns = workspace.stat(target).st_mtime_ns
            else:
                assert item.source is not None
                read_from, location = item.source, str(item.source)
            files.append(
                BatchFile(
                    path=item.relative,
                    size=size,
                    sha256=sha,
                    mtime_ns=mtime_ns,
                    origin="copied" if item.copy else "referenced",
                    location=location,
                )
            )
            sources.append(SourceFile(path=read_from, relative=item.relative, sha256=sha))

        counts = {"records": 0, "errors": 0}

        def rows():
            for row in read_jsonl(sources, source_id=source_id):
                counts["records"] += 1
                counts["errors"] += row["_parse_error"] is not None
                yield row

        workspace.write_landing(rows(), staging / LANDING_DIR)
        for item, stat, _ in hashed:
            if not item.copy:
                _require_unchanged(workspace, item, stat)
        run_infer_schema(staging / LANDING_DIR, staging / CONTRACT_FILE, batch_id=batch_id)
        batch = Batch(
            migration_id=migration_id,
            batch_id=batch_id,
            record_format=RECORD_FORMAT,
            files=tuple(files),
            record_count=counts["records"],
            parse_error_count=counts["errors"],
            created_at=datetime.now(UTC),
        )
        workspace.write_manifest(staging, batch.model_dump(mode="json", exclude={"created"}))
    except BaseException:
        workspace.discard(staging)
        raise

    if not workspace.publish_batch_dir(staging, migration_id, batch_id):
        # a concurrent registration won: its batch gets the same checks as any existing one
        return _reusable(workspace, migration_id, batch_id, inputs)
    return batch.model_copy(update={"created": True})


def _reusable(
    workspace: Workspace, migration_id: str, batch_id: str, inputs: list[_Input]
) -> Batch:
    """The already registered batch with these files' content, if it can serve this request.

    Its id comes from content alone, so the same files registered again (moved, or asked for
    as a copy) find it. It is returned only when its artifacts and files are still in place
    and its storage serves the request: a copied file serves a reference, not the reverse.
    """
    again = "register the files in a new migration"
    missing = workspace.missing_batch_artifacts(migration_id, batch_id)
    if missing:
        raise BatchIncomplete(
            f"batch {batch_id} is already registered but its {' and '.join(missing)} is "
            f"missing; {again}"
        )
    batch = load(workspace, migration_id, batch_id)
    by_path = {f.path: f for f in batch.files}
    referenced = sorted(i.relative for i in inputs if i.copy and by_path[i.relative].location)
    if referenced:
        raise InvalidBatch(
            f"batch {batch_id} already holds these files referenced where they lie "
            f"({', '.join(referenced)}), so it cannot also hold them as copies; "
            f"use the existing batch, or {again} to copy them"
        )
    return verify(workspace, migration_id, batch_id)  # moved or edited files: an error


def load(workspace: Workspace, migration_id: str, batch_id: str) -> Batch:
    if not workspace.batch_exists(migration_id, batch_id):
        raise BatchNotFound(f"migration {migration_id!r} has no batch {batch_id!r}")
    return Batch.model_validate(workspace.read_manifest(migration_id, batch_id))


def load_contract(workspace: Workspace, migration_id: str, batch_id: str) -> SourceContract:
    load(workspace, migration_id, batch_id)  # BatchNotFound for an unknown batch
    try:
        contract = workspace.read_contract(migration_id, batch_id)
    except FileNotFoundError:
        raise ContractNotFound(
            f"batch {batch_id} has no source contract; register its files in a new migration"
        ) from None
    return SourceContract.model_validate(contract)


def run_infer_schema(landing: Path, out: Path, batch_id: str) -> None:
    """Run the infer_schema job in its own process; raise ContractInferenceFailed if it fails.

    PYSPARK_PYTHON pins Spark's Python workers to this interpreter, whatever is on PATH.
    """
    command = [sys.executable, "-m", "dma.jobs.infer_schema"]
    command += ["--landing", str(landing), "--out", str(out), "--batch-id", batch_id]
    env = {**os.environ, "PYSPARK_PYTHON": sys.executable}
    proc = subprocess.run(command, env=env, capture_output=True, text=True)
    if proc.returncode != 0 or not out.is_file():
        raise ContractInferenceFailed(
            f"inferring the source contract failed (exit {proc.returncode}):\n"
            + proc.stderr[-2000:]
        )


def verify(
    workspace: Workspace, migration_id: str, batch_id: str, full_rehash: bool = False
) -> Batch:
    """Check every input file still matches the manifest; raise BatchFilesChanged if not."""
    batch = load(workspace, migration_id, batch_id)
    problems = []
    for f in batch.files:
        path = file_path(workspace, batch, f)
        try:
            stat = workspace.stat(path)
        except FileNotFoundError:
            problems.append(f"{f.path}: missing ({path})")
            continue
        if stat.st_size != f.size or stat.st_mtime_ns != f.mtime_ns:
            problems.append(f"{f.path}: size or modification time changed ({path})")
        elif full_rehash and sha256_file(path) != f.sha256:
            problems.append(f"{f.path}: content changed ({path})")
    if problems:
        raise BatchFilesChanged(
            f"batch {batch_id} no longer matches its files; put them back as they were, "
            "or register them in a new migration:\n" + "\n".join(f"  {p}" for p in problems)
        )
    return batch


def file_path(workspace: Workspace, batch: Batch, f: BatchFile) -> Path:
    if f.location is not None:
        return Path(f.location)
    return workspace.batch_dir(batch.migration_id, batch.batch_id) / "raw" / f.path


def _refuse_identical_content(files: list[tuple[str, str]]) -> None:
    """_ingest_id hashes each file's content and position, so two files with the same bytes
    would give their records the same ids."""
    by_hash: dict[str, list[str]] = {}
    for relative, sha in files:
        by_hash.setdefault(sha, []).append(relative)
    clashes = [", ".join(names) for names in by_hash.values() if len(names) > 1]
    if clashes:
        raise InvalidBatch(
            f"files with the same content cannot share a batch: {' / '.join(clashes)}"
        )


def _fingerprint(workspace: Workspace, item: _Input) -> tuple[tuple[int, int], str]:
    """((size, mtime_ns), sha256). A file's stat is taken before hashing, so a later
    `_require_unchanged` catches an edit made while it was being read."""
    if item.data is not None:
        return (len(item.data), 0), hashlib.sha256(item.data).hexdigest()
    assert item.source is not None
    stat = workspace.stat(item.source)
    return (stat.st_size, stat.st_mtime_ns), sha256_file(item.source)


def _require_unchanged(workspace: Workspace, item: _Input, stat: tuple[int, int]) -> None:
    assert item.source is not None
    now = workspace.stat(item.source)
    if (now.st_size, now.st_mtime_ns) != stat:
        raise BatchFilesChanged(f"{item.relative} changed while it was being registered")
