"""What service functions return. The UI and CLI see only these models (ADR-0013)."""

from __future__ import annotations

from datetime import datetime
from pathlib import PureWindowsPath
from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from dma.profile.models import (  # re-exported: the UI sees profiles through the service
    CandidateKey,
    Embedded,
    PathProfile,
    PatternCount,
    Profile,
    ValueCount,
)

__all__ = [
    "Batch",
    "BatchFile",
    "CandidateKey",
    "ContractField",
    "Dataset",
    "Embedded",
    "Job",
    "Migration",
    "MigrationSummary",
    "PathProfile",
    "PatternCount",
    "Profile",
    "RunSummary",
    "SourceContract",
    "Upload",
    "ValueCount",
]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True)


class Migration(_Model):
    migration_id: str
    name: str
    source_id: str
    objective_text: str | None = None
    created_at: datetime


class MigrationSummary(Migration):
    batch_count: int
    run_count: int


class RunSummary(_Model):
    """A run as `run.json` records it. Later tickets add fields; unknown ones are ignored."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    run_id: str
    status: Literal["published", "partially_published", "failed"] | None = None
    migration_id: str | None = None
    batch_id: str | None = None
    spec_version: int | None = None
    code_hash: str | None = None
    exit_code: int | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_seconds: float | None = None
    error: str | None = None  # why a run failed outside its report: no or untrusted report,
    # a timeout, or a package that could not be generated


class RuleResult(_Model):
    """How many rows failed one rule; a warn failure keeps the row, the others do not."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    rule_id: str
    kind: str
    column: str
    severity: Literal["warn", "quarantine", "fail"]
    level: Literal["row", "table"]
    failed: int


class QuarantineReport(_Model):
    model_config = ConfigDict(frozen=True, extra="ignore")

    path: str | None = None
    row_count: int = 0
    reasons: dict[str, int] = {}  # rows per rule id; a row failing two rules counts twice


class TableReport(_Model):
    """One table of a run, as the generated package's `report.json` describes it."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    layer: Literal["bronze", "silver", "gold"]
    status: Literal["published", "failed", "blocked"]
    # why a table failed or was blocked; reports written before #9 called it `error`
    reason: str | None = Field(default=None, validation_alias=AliasChoices("reason", "error"))
    path: str | None = None
    row_count: int | None = None
    content_hash: str | None = None
    preview: tuple[dict, ...] = ()
    parse_errors: int | None = None
    input: int | None = None
    transform_failed: int | None = None
    quarantined: int | None = None
    deduplicated: int | None = None
    filtered: int | None = None  # gold: source rows left after its filters
    loaded: int | None = None
    rules: tuple[RuleResult, ...] = ()
    quarantine: QuarantineReport | None = None


class LedgerReport(_Model):
    """The disposition ledger: one row per (run, ingest id, silver table)."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    status: Literal["written", "failed", "not_written"]
    reason: str | None = None
    path: str | None = None
    row_count: int | None = None
    outcomes: dict[str, int] = {}


class RunReport(_Model):
    """A run's `report.json`: its status and every table's."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    run_id: str
    batch_id: str
    spec_version: int
    status: Literal["published", "partially_published", "failed"]
    exit_code: int
    tables: dict[str, TableReport]
    ledger: LedgerReport | None = None


class BatchFile(_Model):
    path: str  # relative to the manifest root; becomes _source_file
    size: int
    sha256: str
    mtime_ns: int
    origin: Literal["copied", "referenced"]  # copied into raw/, or read where it lies
    location: str | None = None  # absolute path of a referenced file; None when copied

    @field_validator("path")
    @classmethod
    def _inside_the_batch(cls, path: str) -> str:
        """A copied file lives at raw/<path>, so the path must not climb out of raw/."""
        parts = path.split("/")
        drive = PureWindowsPath(path).drive  # `C:/x` or `c:x` would leave raw/ on Windows
        if (
            "\\" in path
            or path.startswith("/")
            or drive
            or any(p in ("", ".", "..") for p in parts)
        ):
            raise ValueError(f"file path {path!r} must be a relative path inside the batch")
        return path


class Batch(_Model):
    migration_id: str
    batch_id: str
    record_format: Literal["jsonl"]
    files: tuple[BatchFile, ...]
    record_count: int
    parse_error_count: int
    created_at: datetime
    created: bool = False  # True only for the call that registered it


class ContractField(_Model):
    path: str  # display form of the shared path notation (ADR-0007)
    type: str  # Spark simple type; `struct` / `array` for containers
    all_null: bool  # never holds a value in the batch


class SourceContract(_Model):
    """A batch's `contract.json`: the Spark schema of its parseable records and fingerprint."""

    batch_id: str
    spark_schema: dict
    fields: tuple[ContractField, ...]
    schema_fingerprint: str
    parseable_records: int
    parse_error_records: int  # landing rows json.loads refused, left out of inference


class Dataset(_Model):
    """A file in the data directory that can be picked as a batch."""

    path: str  # absolute
    relative: str  # relative to data_dir, for display
    size: int


class Upload(_Model):
    """An uploaded file: its name and bytes (Streamlit already holds them in memory)."""

    name: str
    data: bytes


JobStatus = Literal["queued", "running", "succeeded", "failed"]
JobKind = Literal["frame_objective"]  # one per entry of service.jobs.KINDS


class Job(_Model):
    """A long stage run as a job (ADR-0013): `jobs/<job_id>.json`, written atomically.

    `queued` until its runner starts, then `running`, then `succeeded` with a `result` or
    `failed` with an `error`. `pid` is the runner's process once it has started."""

    job_id: str
    migration_id: str
    kind: JobKind
    params: dict[str, Any]
    status: JobStatus
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    pid: int | None = None
    error: str | None = None
    result: Any = None

    @property
    def done(self) -> bool:
        return self.status in ("succeeded", "failed")
