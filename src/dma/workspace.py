"""The workspace on disk: the only module that reads and writes workspace files (ADR-0001).

    workspace/
      llm_cache/                                  # the only folder shared across migrations
      migrations/<migration_id>/
        migration.json  llm_calls.jsonl  approvals.jsonl  lock
        batches/<batch_id>/{manifest.json, raw/, landing/, contract.json, drift_report.json}
        profiles/<profile_id>.json  objectives/ specs/ jobs/
        runs/<run_id>/{run.json, spec.json, generated/, staging/, report.json, published.json}

JSON is written atomically (temp file + rename), so a reader never sees half a file.
Folders are built only from identifiers in their established formats, so no id can lead
outside the workspace: an id in another shape has no folder.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any

import pyarrow as pa
import pyarrow.parquet as pq

from dma.runtime.reader import LANDING_COLUMNS, file_sha256

LANDING_SCHEMA = pa.schema(
    [
        ("_source_file", pa.string()),
        ("_source_position", pa.string()),
        ("_src_ordinal", pa.int64()),
        ("_ingest_id", pa.string()),
        ("_raw", pa.string()),
        ("_record_hash", pa.string()),
        ("_parse_error", pa.string()),
    ]
)
assert tuple(LANDING_SCHEMA.names) == LANDING_COLUMNS

# `<slug>-<6 hex>` (service.create_migration, the slug as slugify makes it: dash-separated
# runs of [a-z0-9], at most 40 chars) and 16 hex chars (batches.batch_id_for).
MIGRATION_ID = re.compile(r"(?=[a-z0-9-]{1,40}-[0-9a-f]{6}\Z)[a-z0-9]+(?:-[a-z0-9]+)*-[0-9a-f]{6}")
BATCH_ID = re.compile(r"[0-9a-f]{16}")
VERSION_FILE = re.compile(r"v([0-9]{3,})\.json")  # spec and objective versions
RUN_ID = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}")  # UTC timestamp + short hash
PROFILE_ID = re.compile(r"[0-9a-f]{16}")  # profile.profile_id
JOB_ID = RUN_ID  # UTC timestamp + short hash, as service.jobs makes them

CONTRACT_FILE = "contract.json"
DRIFT_REPORT_FILE = "drift_report.json"
LANDING_DIR = "landing"
LANDING_FILE = "part-00000.parquet"
PROFILES_DIR = "profiles"
OBJECTIVES_DIR = "objectives"
DESIGNS_DIR = "designs"
JOBS_DIR = "jobs"
LOCK_FILE = "lock"
LOCK_GUARD_FILE = "lock.guard"
LLM_CACHE_DIR = "llm_cache"
LLM_CALLS_FILE = "llm_calls.jsonl"
APPROVALS_FILE = "approvals.jsonl"


class ApprovalsLogCorrupt(Exception):
    """The approvals log is damaged beyond a crash's half-written last line."""


CACHE_KEY = re.compile(r"[0-9a-f]{64}")  # llm.cache_key: a full sha256


def write_json(path: Path, data: Any) -> None:
    """Write JSON atomically: a temp file in the same folder, then rename over the target."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True, ensure_ascii=False)
            handle.write("\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_text_atomic(path: Path, text: str) -> None:
    """Write text atomically: a temp file in the same folder, then rename over the target."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """An exclusive OS file lock on `path` (created if missing) for the block: another
    process waits; the OS releases it if the holder dies, so it is never left stale."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        _os_lock(handle.fileno())
        try:
            yield
        finally:
            _os_unlock(handle.fileno())


def write_new(path: Path, text: str) -> None:
    """Write a file that must not exist yet: complete before it appears, never replaced.
    Raises FileExistsError when it exists (immutable versions)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.link(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


sha256_file = file_sha256  # one implementation, shared with the vendored runtime


class Workspace:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    # --- migrations ---------------------------------------------------------------------------

    @property
    def migrations_dir(self) -> Path:
        return self.root / "migrations"

    def migration_dir(self, migration_id: str) -> Path:
        return self.migrations_dir / _require_id("migration", migration_id, MIGRATION_ID)

    def migration_exists(self, migration_id: str) -> bool:
        return (
            _is_id(migration_id, MIGRATION_ID)
            and (self.migration_dir(migration_id) / "migration.json").is_file()
        )

    def create_migration(self, migration_id: str, record: dict) -> None:
        folder = self.migration_dir(migration_id)
        (folder / "batches").mkdir(parents=True)
        (folder / "runs").mkdir()
        write_json(folder / "migration.json", record)

    def remove_migration(self, migration_id: str) -> None:
        """Delete a migration folder; used only to undo a migration that failed to start."""
        shutil.rmtree(self.migration_dir(migration_id))

    def read_migration(self, migration_id: str) -> dict:
        return read_json(self.migration_dir(migration_id) / "migration.json")

    def list_migration_ids(self) -> list[str]:
        if not self.migrations_dir.is_dir():
            return []
        return sorted(
            p.name
            for p in self.migrations_dir.iterdir()
            if _is_id(p.name, MIGRATION_ID) and (p / "migration.json").is_file()
        )

    # --- specs --------------------------------------------------------------------------------

    def list_spec_versions(self, migration_id: str) -> list[int]:
        specs = self.migration_dir(migration_id) / "specs"
        names = (VERSION_FILE.fullmatch(p.name) for p in specs.glob("v*.json"))
        return sorted(int(m.group(1)) for m in names if m)

    def read_spec(self, migration_id: str, version: int) -> str:
        return (self.migration_dir(migration_id) / "specs" / f"v{version:03d}.json").read_text(
            encoding="utf-8"
        )

    def write_spec(self, migration_id: str, version: int, text: str) -> None:
        """Write a new spec version; versions are immutable, so an existing one is refused."""
        write_new(self.migration_dir(migration_id) / "specs" / f"v{version:03d}.json", text)

    # --- objectives ---------------------------------------------------------------------------

    def list_objective_versions(self, migration_id: str) -> list[int]:
        folder = self.migration_dir(migration_id) / OBJECTIVES_DIR
        names = (VERSION_FILE.fullmatch(p.name) for p in folder.glob("v*.json"))
        return sorted(int(m.group(1)) for m in names if m)

    def read_objective(self, migration_id: str, version: int) -> str:
        path = self.migration_dir(migration_id) / OBJECTIVES_DIR / f"v{version:03d}.json"
        return path.read_text(encoding="utf-8")

    def write_objective(self, migration_id: str, version: int, text: str) -> None:
        """Write a new objective version; an existing one is refused (FileExistsError)."""
        write_new(self.migration_dir(migration_id) / OBJECTIVES_DIR / f"v{version:03d}.json", text)

    # --- designs ------------------------------------------------------------------------------

    def list_design_versions(self, migration_id: str) -> list[int]:
        folder = self.migration_dir(migration_id) / DESIGNS_DIR
        names = (VERSION_FILE.fullmatch(p.name) for p in folder.glob("v*.json"))
        return sorted(int(m.group(1)) for m in names if m)

    def read_design(self, migration_id: str, version: int) -> str:
        path = self.migration_dir(migration_id) / DESIGNS_DIR / f"v{version:03d}.json"
        return path.read_text(encoding="utf-8")

    def write_design(self, migration_id: str, version: int, text: str) -> None:
        """Write a new design version; an existing one is refused (FileExistsError)."""
        write_new(self.migration_dir(migration_id) / DESIGNS_DIR / f"v{version:03d}.json", text)

    def read_design_file(self, migration_id: str, version: int, kind: str) -> str | None:
        """A design version's `checks`, `decision`, `claim` or `gold` file; None when it is not
        written."""
        path = self._design_file(migration_id, version, kind)
        return path.read_text(encoding="utf-8") if path.is_file() else None

    def write_design_file(self, migration_id: str, version: int, kind: str, text: str) -> None:
        """Write a design version's `checks`, `decision`, `claim` or `gold` once
        (FileExistsError after)."""
        write_new(self._design_file(migration_id, version, kind), text)

    def remove_design_claim(self, migration_id: str, version: int) -> None:
        """Remove a design version's `claim`: the only design file that is ever removed, since
        it marks a decision in progress, not a decision."""
        self._design_file(migration_id, version, "claim").unlink(missing_ok=True)

    def _design_file(self, migration_id: str, version: int, kind: str) -> Path:
        if kind not in ("checks", "decision", "claim", "gold"):
            raise ValueError(f"unknown design file {kind!r}")
        return self.migration_dir(migration_id) / DESIGNS_DIR / f"v{version:03d}.{kind}.json"

    # --- jobs and the migration lock -----------------------------------------------------------

    def job_path(self, migration_id: str, job_id: str) -> Path:
        jobs = self.migration_dir(migration_id) / JOBS_DIR
        return jobs / f"{_require_id('job', job_id, JOB_ID)}.json"

    def job_log_path(self, migration_id: str, job_id: str) -> Path:
        return self.job_path(migration_id, job_id).with_suffix(".log")

    def write_job(self, migration_id: str, job_id: str, record: dict) -> None:
        write_json(self.job_path(migration_id, job_id), record)

    def read_job(self, migration_id: str, job_id: str) -> dict | None:
        """The job's status record, or None when there is no such job."""
        if not _is_id(job_id, JOB_ID):
            return None
        try:
            return read_json(self.job_path(migration_id, job_id))
        except FileNotFoundError:
            return None

    def list_job_ids(self, migration_id: str) -> list[str]:
        jobs = self.migration_dir(migration_id) / JOBS_DIR
        return sorted(p.stem for p in jobs.glob("*.json") if _is_id(p.stem, JOB_ID))

    def append_job_log(self, migration_id: str, job_id: str, text: str) -> None:
        path = self.job_log_path(migration_id, job_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(text if text.endswith("\n") else text + "\n")

    def open_job_log(self, migration_id: str, job_id: str) -> IO[bytes]:
        """The job's log, opened for appending: a detached runner's stdout and stderr."""
        path = self.job_log_path(migration_id, job_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        return path.open("ab")

    def read_job_log(self, migration_id: str, job_id: str) -> str:
        path = self.job_log_path(migration_id, job_id)
        return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""

    def job_events_path(self, migration_id: str, job_id: str) -> Path:
        return self.job_path(migration_id, job_id).with_suffix(".events.jsonl")

    def append_job_event(self, migration_id: str, job_id: str, record: dict) -> None:
        """Append one progress event (dma.progress) to the job's event log: one ASCII JSON
        object per line, appended from any of the runner's threads."""
        path = self.job_events_path(migration_id, job_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(record, sort_keys=True) + "\n").encode("ascii")
        with _LOG_LOCK, path.open("ab") as handle:
            handle.write(line)

    def read_job_events(self, migration_id: str, job_id: str) -> list[dict]:
        """The job's progress events in order; a job from before events has none. A line a
        crash cut off is skipped."""
        path = self.job_events_path(migration_id, job_id)
        if not path.is_file():
            return []
        records = []
        for line in path.read_bytes().split(b"\n"):
            try:
                records.append(json.loads(line.decode("ascii")))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
        return records

    def remove_job(self, migration_id: str, job_id: str) -> None:
        """Delete a job that never took the lock (its start was refused)."""
        for path in (self.job_path(migration_id, job_id), self.job_pid_path(migration_id, job_id)):
            path.unlink(missing_ok=True)

    def job_pid_path(self, migration_id: str, job_id: str) -> Path:
        return self.job_path(migration_id, job_id).with_suffix(".pid")

    def write_job_pid(self, migration_id: str, job_id: str, pid: int, role: str = "runner") -> None:
        """The PID of the process that owns the job, and its role: the `starter` that queued
        it, until the `runner` that runs it takes over. Only ever about this one job."""
        write_json(self.job_pid_path(migration_id, job_id), {"pid": pid, "role": role})

    def read_job_pid(self, migration_id: str, job_id: str) -> tuple[int, str] | None:
        """The owner's PID and role; None when there is no readable record."""
        try:
            record = read_json(self.job_pid_path(migration_id, job_id))
        except (FileNotFoundError, ValueError):
            return None
        if not isinstance(record, dict):
            return None
        pid, role = record.get("pid"), record.get("role")
        if not isinstance(pid, int) or isinstance(pid, bool) or role not in ("starter", "runner"):
            return None
        return pid, role

    def create_lock(self, migration_id: str, job_id: str) -> bool:
        """Take the migration's lock for `job_id`: written whole, and only if no lock exists
        (False)."""
        with self.lock_guard(migration_id):
            try:
                write_new(self.migration_dir(migration_id) / LOCK_FILE, job_id + "\n")
            except FileExistsError:
                return False
        return True

    def read_lock(self, migration_id: str) -> str | None:
        """The job id the lock holds ("" for a lock that names no job); None when unlocked."""
        try:
            text = (self.migration_dir(migration_id) / LOCK_FILE).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        job_id = text.strip()
        return job_id if _is_id(job_id, JOB_ID) else ""

    def remove_lock(self, migration_id: str, job_id: str) -> None:
        """Release the lock if it still holds `job_id` ("" for a lock that names no job).
        Checked and removed under the guard, so a lock another job took meanwhile stays."""
        with self.lock_guard(migration_id):
            if self.read_lock(migration_id) == job_id:
                (self.migration_dir(migration_id) / LOCK_FILE).unlink(missing_ok=True)

    @contextmanager
    def lock_guard(self, migration_id: str) -> Iterator[None]:
        """Serialise changes to the lock and to a job's ownership across processes: an OS file
        lock on `lock.guard`, held for a moment and released by the OS even if its holder dies.
        Re-entrant within a thread, so a guarded step may call another."""
        path = self.migration_dir(migration_id) / LOCK_GUARD_FILE
        held = _GUARDS_HELD.__dict__.setdefault("paths", set())
        if path in held:
            yield
            return
        with path.open("a+b") as handle:
            _os_lock(handle.fileno())
            held.add(path)
            try:
                yield
            finally:
                held.discard(path)
                _os_unlock(handle.fileno())

    # --- runs ---------------------------------------------------------------------------------

    def list_run_records(self, migration_id: str) -> list[dict]:
        runs = self.migration_dir(migration_id) / "runs"
        return [
            read_json(p) for p in sorted(runs.glob("*/run.json")) if _is_id(p.parent.name, RUN_ID)
        ]

    def run_dir(self, migration_id: str, run_id: str) -> Path:
        return self.migration_dir(migration_id) / "runs" / _require_id("run", run_id, RUN_ID)

    def create_run_dir(self, migration_id: str, run_id: str) -> Path | None:
        """A new, empty run folder; None when a run with this id already exists."""
        folder = self.run_dir(migration_id, run_id)
        folder.parent.mkdir(parents=True, exist_ok=True)
        try:
            folder.mkdir()
        except FileExistsError:
            return None
        return folder

    def run_exists(self, migration_id: str, run_id: str) -> bool:
        return (
            _is_id(migration_id, MIGRATION_ID)
            and _is_id(run_id, RUN_ID)
            and (self.run_dir(migration_id, run_id) / "run.json").is_file()
        )

    def read_run_file(self, migration_id: str, run_id: str, name: str) -> dict | None:
        """A JSON file of the run folder (`run.json`, `report.json`, ...); None if absent."""
        path = self.run_dir(migration_id, run_id) / name
        return read_json(path) if path.is_file() else None

    def list_generated_files(self, migration_id: str, run_id: str) -> list[str]:
        folder = self.run_dir(migration_id, run_id) / "generated"
        return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())

    def read_generated_file(self, migration_id: str, run_id: str, name: str) -> str:
        """A file of the run's generated package, by its path in the package."""
        if name not in self.list_generated_files(migration_id, run_id):
            raise FileNotFoundError(f"run {run_id} generated no file {name!r}")
        folder = self.run_dir(migration_id, run_id) / "generated"
        return (folder / name).read_text(encoding="utf-8", errors="replace")

    # --- batches ------------------------------------------------------------------------------

    def batch_dir(self, migration_id: str, batch_id: str) -> Path:
        batches = self.migration_dir(migration_id) / "batches"
        return batches / _require_id("batch", batch_id, BATCH_ID)

    def batch_exists(self, migration_id: str, batch_id: str) -> bool:
        return (
            _is_id(migration_id, MIGRATION_ID)
            and _is_id(batch_id, BATCH_ID)
            and (self.batch_dir(migration_id, batch_id) / "manifest.json").is_file()
        )

    def read_manifest(self, migration_id: str, batch_id: str) -> dict:
        return read_json(self.batch_dir(migration_id, batch_id) / "manifest.json")

    def list_batch_ids(self, migration_id: str) -> list[str]:
        batches = self.migration_dir(migration_id) / "batches"
        return sorted(
            p.parent.name
            for p in batches.glob("*/manifest.json")
            if _is_id(p.parent.name, BATCH_ID)  # not a hidden staging folder
        )

    def missing_batch_artifacts(self, migration_id: str, batch_id: str) -> list[str]:
        """Which of a registered batch's landing and contract are not on disk."""
        folder = self.batch_dir(migration_id, batch_id)
        return [
            name
            for name, present in (
                (LANDING_DIR, (folder / LANDING_DIR / LANDING_FILE).is_file()),
                (CONTRACT_FILE, (folder / CONTRACT_FILE).is_file()),
            )
            if not present
        ]

    def read_contract(self, migration_id: str, batch_id: str) -> dict:
        return read_json(self.batch_dir(migration_id, batch_id) / CONTRACT_FILE)

    def drift_report_path(self, migration_id: str, batch_id: str) -> Path:
        return self.batch_dir(migration_id, batch_id) / DRIFT_REPORT_FILE

    def read_drift_report(self, migration_id: str, batch_id: str) -> dict | None:
        """The batch's drift report, or None if none was written."""
        try:
            return read_json(self.drift_report_path(migration_id, batch_id))
        except FileNotFoundError:
            return None

    def write_drift_report(self, migration_id: str, batch_id: str, report: dict) -> None:
        write_json(self.drift_report_path(migration_id, batch_id), report)

    def iter_parseable_raws(self, migration_id: str, batch_id: str) -> Iterator[str]:
        """The raw text of the batch's parseable landing rows, in batch order."""
        landing = self.batch_dir(migration_id, batch_id) / LANDING_DIR / LANDING_FILE
        parquet = pq.ParquetFile(landing)
        for chunk in parquet.iter_batches(columns=["_raw", "_parse_error"]):
            for raw, error in zip(
                chunk.column("_raw").to_pylist(),
                chunk.column("_parse_error").to_pylist(),
                strict=True,
            ):
                if error is None:
                    yield raw

    # --- profiles -----------------------------------------------------------------------------

    def profile_path(self, migration_id: str, profile_id: str) -> Path:
        profiles = self.migration_dir(migration_id) / PROFILES_DIR
        return profiles / f"{_require_id('profile', profile_id, PROFILE_ID)}.json"

    def read_profile(self, migration_id: str, profile_id: str) -> dict | None:
        """The cached profile, or None if it has not been computed."""
        try:
            return read_json(self.profile_path(migration_id, profile_id))
        except FileNotFoundError:
            return None

    def write_profile(self, migration_id: str, profile_id: str, profile: dict) -> None:
        write_json(self.profile_path(migration_id, profile_id), profile)

    # --- LLM cache and call log ---------------------------------------------------------------

    @property
    def llm_cache(self) -> LLMCache:
        return LLMCache(self.root / LLM_CACHE_DIR)

    def append_llm_call(self, migration_id: str, record: dict) -> None:
        """Append one call record to the migration's call log: one ASCII JSON object per line.

        An append is not atomic like `write_json`. If a crash left a half line, the new record
        starts on a fresh line, so only the half line is lost (`read_llm_calls` skips it)."""
        path = self.migration_dir(migration_id) / LLM_CALLS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(record, sort_keys=True) + "\n").encode("ascii")
        with _LOG_LOCK, path.open("ab+") as handle:
            if handle.tell() > 0:
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) != b"\n":
                    line = b"\n" + line
            handle.write(line)

    def read_llm_calls(self, migration_id: str) -> list[dict]:
        """The call log in append order, skipping any half line a crashed append left."""
        path = self.migration_dir(migration_id) / LLM_CALLS_FILE
        if not path.is_file():
            return []
        records = []
        for line in path.read_bytes().split(b"\n"):
            try:
                records.append(json.loads(line.decode("ascii")))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue  # empty, or cut off by a crash
        return records

    # --- the approvals log ----------------------------------------------------------------------

    def append_approval(self, migration_id: str, make: Callable[[int], dict]) -> dict:
        """Append the review action `make(n)` builds, `n` being its 1-based place in the log,
        under the migration's guard so two writers never take the same place. A half line a
        crash left at the end is cut first, so it never ends up inside the log. Returns it."""
        path = self.migration_dir(migration_id) / APPROVALS_FILE
        with self.lock_guard(migration_id):
            record = make(len(self.read_approvals(migration_id)) + 1)
            line = (json.dumps(record, sort_keys=True, ensure_ascii=True) + "\n").encode("ascii")
            with path.open("ab+") as handle:
                handle.seek(0)
                data = handle.read()
                end = data.rfind(b"\n") + 1
                if end < len(data):
                    handle.truncate(end)
                handle.seek(0, os.SEEK_END)
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
        return record

    def read_approvals(self, migration_id: str) -> list[dict]:
        """The approvals log in append order. Only a crash's leftover is tolerated: a last
        line with no newline that does not parse. Any other damage (a line inside the log that
        is not an entry, an id repeated or out of sequence) raises ApprovalsLogCorrupt: review
        decisions are never silently dropped."""
        path = self.migration_dir(migration_id) / APPROVALS_FILE
        if not path.is_file():
            return []
        data = path.read_bytes()
        lines = data.split(b"\n")
        tail = lines.pop()  # after the last newline: empty, or a line still being written
        records = []
        for n, line in enumerate(lines, start=1):
            try:
                record = json.loads(line.decode("ascii"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise ApprovalsLogCorrupt(f"{path}: line {n} is not a log entry") from None
            if not isinstance(record, dict):
                raise ApprovalsLogCorrupt(f"{path}: line {n} is not a log entry")
            expected = f"a-{n:04d}"
            if record.get("approval_id") != expected:
                raise ApprovalsLogCorrupt(
                    f"{path}: line {n} has id {record.get('approval_id')}, expected {expected}"
                )
            records.append(record)
        if tail:
            try:
                json.loads(tail.decode("ascii"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return records  # a crash mid-append: the action was never recorded
            raise ApprovalsLogCorrupt(f"{path}: the last entry has no line end")
        return records

    @staticmethod
    def write_manifest(batch_folder: Path, manifest: dict) -> None:
        write_json(batch_folder / "manifest.json", manifest)

    def staging_batch_dir(self, migration_id: str) -> Path:
        """A fresh hidden folder for a batch being registered; renamed into place when done."""
        batches = self.migration_dir(migration_id) / "batches"
        return Path(tempfile.mkdtemp(dir=batches, prefix=".registering-"))

    def publish_batch_dir(self, staging: Path, migration_id: str, batch_id: str) -> bool:
        """Move a finished batch into place. False if another registration got there first."""
        final = self.batch_dir(migration_id, batch_id)
        if final.exists():
            shutil.rmtree(staging)
            return False
        try:
            staging.rename(final)
        except OSError:  # lost a race: renaming onto a non-empty folder fails
            if not (final / "manifest.json").is_file():
                raise
            shutil.rmtree(staging)
            return False
        return True

    @staticmethod
    def discard(staging: Path) -> None:
        shutil.rmtree(staging, ignore_errors=True)

    @staticmethod
    def write_bytes(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    @staticmethod
    def copy_file(source: Path, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)

    @staticmethod
    def stat(path: Path) -> os.stat_result:
        return path.stat()

    @staticmethod
    def write_landing(rows: Iterable[dict], folder: Path, chunk_rows: int = 10_000) -> int:
        """Write landing rows to one Parquet file, a row group per chunk. Returns the row count."""
        folder.mkdir(parents=True, exist_ok=True)
        count = 0
        with pq.ParquetWriter(folder / LANDING_FILE, LANDING_SCHEMA) as writer:
            for chunk in _chunks(rows, chunk_rows):
                writer.write_table(pa.Table.from_pylist(chunk, schema=LANDING_SCHEMA))
                count += len(chunk)
        return count

    # --- data directory -----------------------------------------------------------------------

    @staticmethod
    def list_data_files(data_dir: Path, suffixes: tuple[str, ...]) -> list[Path]:
        if not data_dir.is_dir():
            return []
        return sorted(
            p
            for p in data_dir.rglob("*")
            if p.is_file() and p.suffix in suffixes and not p.name.startswith(".")
        )


_GUARDS_HELD = threading.local()  # the guard files this thread holds (lock_guard)
_LOG_LOCK = threading.Lock()  # parallel calls append whole lines, never interleaved


class LLMCache:
    """Replayable LLM answers, one `<cache_key>.json` per call. The workspace's `llm_cache/`
    is one; a folder of committed cassettes is another (docs/cassettes.md)."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def path(self, key: str) -> Path:
        return self.root / f"{_require_id('cache', key, CACHE_KEY)}.json"

    def read(self, key: str) -> dict | None:
        try:
            return read_json(self.path(key))
        except FileNotFoundError:
            return None

    def write(self, key: str, entry: dict) -> None:
        write_json(self.path(key), entry)

    def entries(self) -> Iterator[tuple[str, dict]]:
        if not self.root.is_dir():
            return
        for path in sorted(self.root.glob("*.json")):
            if _is_id(path.stem, CACHE_KEY):
                yield path.stem, read_json(path)


if sys.platform == "win32":
    import msvcrt

    def _os_lock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)  # retries for 10 s, then raises

    def _os_unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _os_lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX)

    def _os_unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


def _is_id(value: object, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _require_id(kind: str, value: str, pattern: re.Pattern[str]) -> str:
    if not _is_id(value, pattern):
        raise ValueError(f"invalid {kind} id {value!r}")
    return value


def _chunks(rows: Iterable[dict], size: int) -> Iterator[list[dict]]:
    chunk: list[dict] = []
    for row in rows:
        chunk.append(row)
        if len(chunk) == size:
            yield chunk
            chunk = []
    if chunk:
        yield chunk
