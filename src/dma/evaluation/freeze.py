"""The freeze record of a reference suite, and its verification (ADR-0021).

`freeze.json` sits beside the suite files it freezes. It records the sha256 of every committed
reference artifact (by repo-relative path), of the golden records kept outside the repo (by a
`<data_dir>/...` path) and of the frozen source sample. Evaluation must not run on labels or a
sample that differ from what was frozen: `verify_freeze` checks every hash and raises
`FreezeError` listing each missing, changed or unlisted artifact.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from dma.evaluation.reference import SUITE_FILES, Sha256
from dma.spec.base import StrictModel

FREEZE_FILE = "freeze.json"
DATA_DIR_PREFIX = "<data_dir>/"


class FreezeError(ValueError):
    """The frozen suite cannot be trusted: an evaluation error, never a warning."""


class FrozenSample(StrictModel):
    file: str
    sha256: Sha256
    records: int


class FrozenLocalFile(StrictModel):
    path: str
    """`<data_dir>/...`: kept outside the repo."""
    sha256: Sha256
    records: int


class FreezeRecord(StrictModel):
    version: Literal[1] = 1
    exported_at: str
    source_sample: FrozenSample
    golden_records: FrozenLocalFile
    committed_files: dict[str, Sha256]
    """Repo-relative path -> sha256 of the file's bytes."""
    corrects: str | None = None
    """For a corrective freeze: the commit of the freeze it replaces."""
    corrections: tuple[str, ...] = ()
    """What a corrective freeze changed, and why."""

    def to_json(self) -> str:
        return json.dumps(self.model_dump(mode="json", exclude_defaults=True), indent=2) + "\n"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def load_freeze(path: Path) -> FreezeRecord:
    if not path.is_file():
        raise FreezeError(f"no freeze record at {path}")
    try:
        return FreezeRecord.model_validate_json(path.read_text(encoding="utf-8"))
    except ValidationError as e:
        raise FreezeError(f"{path} is not a freeze record: {e}") from e


def verify_freeze(
    repo: Path,
    freeze_path: Path,
    *,
    also_required: Iterable[str] = (),
    data_dir: Path | None = None,
    sample_dir: Path | None = None,
) -> FreezeRecord:
    """The freeze record at `freeze_path`, once every artifact it names matches its hash.

    Checked: each committed file it lists exists under `repo` with that sha256; the suite files
    beside it and `also_required` (repo-relative) are among them; no other file sits in a
    frozen folder unlisted. With `data_dir`, the golden records kept there; with `sample_dir`,
    the frozen sample. Leaving either out skips that check, for a checkout without the data.
    Raises `FreezeError` listing every problem."""
    record = load_freeze(freeze_path)
    problems: list[str] = []
    suite_dir = freeze_path.parent.resolve().relative_to(repo.resolve())
    required = {str(suite_dir / name) for name in SUITE_FILES.values()} | set(also_required)
    problems += [
        f"{p}: required but not in the freeze record"
        for p in sorted(required)
        if p not in record.committed_files
    ]
    for rel, expected in sorted(record.committed_files.items()):
        problems += _hash_problem(repo / rel, rel, expected)
    frozen_dirs = {(repo / rel).parent for rel in record.committed_files}
    for folder in sorted(frozen_dirs):
        for path in sorted(p for p in folder.iterdir() if p.is_file()):
            rel = str(path.relative_to(repo))
            if path.name != FREEZE_FILE and rel not in record.committed_files:
                problems.append(f"{rel}: in a frozen folder but not in the freeze record")
    if data_dir is not None:
        local = record.golden_records
        if not local.path.startswith(DATA_DIR_PREFIX):
            problems.append(f"golden records path {local.path} is not under {DATA_DIR_PREFIX}")
        else:
            rel = local.path.removeprefix(DATA_DIR_PREFIX)
            problems += _hash_problem(data_dir / rel, local.path, local.sha256)
    if sample_dir is not None:
        sample = record.source_sample
        problems += _hash_problem(sample_dir / sample.file, sample.file, sample.sha256)
    if problems:
        raise FreezeError(
            f"the frozen suite at {freeze_path} does not verify: " + "; ".join(problems)
        )
    return record


def _hash_problem(path: Path, name: str, expected: str) -> list[str]:
    if not path.is_file():
        return [f"{name}: missing"]
    actual = sha256_file(path)
    if actual != expected:
        return [f"{name}: sha256 {actual[:12]}… differs from the frozen {expected[:12]}…"]
    return []
