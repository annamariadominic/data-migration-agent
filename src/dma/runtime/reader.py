"""The record reader: the only place records get their positions and ids (ADR-0005, contract B).

Pure Python and deterministic, so positions never depend on DataFrame ordering. It runs at batch
registration (the app writes its rows to the Parquet landing) and inside generated bronze as a
fallback when no matching landing exists. Both paths produce identical ids.

`json.loads` is the only authority for `_parse_error`: a line that fails to parse, or parses to
something other than a JSON object, keeps its raw text and gets an error message instead of a
record hash. So does a line Spark would read differently from Python: an object with a duplicate
key (Python keeps the last, Spark both), or a non-finite number (`NaN`, `Infinity`, or a float
such as `1e400` that overflows).
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

LANDING_COLUMNS = (
    "_source_file",
    "_source_position",
    "_src_ordinal",
    "_ingest_id",
    "_raw",
    "_record_hash",
    "_parse_error",
)
_LANDING_TYPES = ("string", "string", "bigint", "string", "string", "string", "string")
LANDING_DDL = ", ".join(f"{c} {t}" for c, t in zip(LANDING_COLUMNS, _LANDING_TYPES, strict=True))


@dataclass(frozen=True)
class SourceFile:
    """One input file of a batch, as its manifest describes it."""

    path: Path
    relative: str  # path relative to the manifest root; becomes _source_file
    sha256: str  # content hash of the whole file


def file_sha256(path: Path) -> str:
    """sha256 of a whole file, read in chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def verified(files: Sequence[SourceFile]) -> list[SourceFile]:
    """`files`, after checking each one's full content hash against the manifest's.

    Bronze rebuilds a landing from the manifest's files only when they are exactly the files
    registered, so the ids it gives are the ids registration gave; size and mtime are not
    enough. Raises ValueError naming every file that differs.
    """
    changed = [f"{f.relative} ({f.path})" for f in files if file_sha256(f.path) != f.sha256]
    if changed:
        raise ValueError("source files changed since registration: " + ", ".join(changed))
    return list(files)


def ingest_id(source_id: str, file_sha256: str, position: str) -> str:
    """sha256 of source id, file content hash and source position."""
    return hashlib.sha256(f"{source_id}\x1f{file_sha256}\x1f{position}".encode()).hexdigest()


def record_hash(record: dict) -> str:
    """sha256 of the record's canonical JSON (sorted keys, no whitespace)."""
    canonical = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    # surrogatepass: a "\ud800" escape parses to a lone surrogate, which strict UTF-8 refuses
    return hashlib.sha256(canonical.encode("utf-8", "surrogatepass")).hexdigest()


def read_jsonl(files: Sequence[SourceFile], source_id: str) -> Iterator[dict]:
    """Yield one landing row per non-blank line, files in the given order.

    Positions are 1-based line numbers (`L000123`); blank lines are not records but still count
    towards line numbers. `_src_ordinal` is a numeric sort key across the whole batch.
    """
    ordinal = 0
    for source in files:
        digest = hashlib.sha256()  # over the bytes read, so a file changed mid-read is caught
        with source.path.open("rb") as handle:
            for line_no, raw_bytes in enumerate(handle, start=1):
                digest.update(raw_bytes)
                raw_bytes = raw_bytes.rstrip(b"\r\n")
                if not raw_bytes.strip():
                    continue
                position = f"L{line_no:06d}"
                raw, record_digest, error = _parse(raw_bytes)
                yield {
                    "_source_file": source.relative,
                    "_source_position": position,
                    "_src_ordinal": ordinal,
                    "_ingest_id": ingest_id(source_id, source.sha256, position),
                    "_raw": raw,
                    "_record_hash": record_digest,
                    "_parse_error": error,
                }
                ordinal += 1
        if digest.hexdigest() != source.sha256:
            raise ValueError(
                f"source file {source.relative} ({source.path}) does not match its manifest hash"
            )


class _Rejected(ValueError):
    """Valid JSON syntax that this reader does not accept as a record."""


def _unique_keys(pairs: list[tuple[str, object]]) -> dict:
    keys: set[str] = set()
    for key, _ in pairs:
        if key in keys:
            raise _Rejected(f"duplicate key {key!r}")
        keys.add(key)
    return dict(pairs)


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise _Rejected(f"non-finite number {text}")
    return value


def _no_constant(name: str) -> float:
    raise _Rejected(f"non-finite number {name}")


def _parse(raw_bytes: bytes) -> tuple[str, str | None, str | None]:
    try:
        raw = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        return raw_bytes.decode("utf-8", errors="replace"), None, f"invalid UTF-8: {exc.reason}"
    try:
        value = json.loads(
            raw,
            object_pairs_hook=_unique_keys,
            parse_float=_finite_float,
            parse_constant=_no_constant,
        )
    except _Rejected as exc:
        return raw, None, str(exc)
    except json.JSONDecodeError as exc:
        return raw, None, f"invalid JSON: {exc.msg} at column {exc.colno}"
    if not isinstance(value, dict):
        return raw, None, f"not a JSON object: got {type(value).__name__}"
    return raw, record_hash(value), None
