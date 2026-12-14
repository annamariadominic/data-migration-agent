"""What service functions return. The UI and CLI see only these models (ADR-0013)."""

from __future__ import annotations

from datetime import datetime
from pathlib import PureWindowsPath
from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from dma.evaluation.results import (  # re-exported: the UI reads benchmark results here
    EvaluationResults,
    Metric,
)
from dma.profile.models import (  # re-exported: the UI sees profiles through the service
    CandidateKey,
    Embedded,
    PathProfile,
    PatternCount,
    Profile,
    ScalarEncoding,
    ValueCount,
)
from dma.progress import JOB_STAGES  # re-exported: the stages each job kind records
from dma.spec.design import DesignCheckReport, DesignDecision, DesignVersion, GoldDesign
from dma.spec.models import DesignValidation

__all__ = [
    "Batch",
    "BatchFile",
    "CandidateKey",
    "ContractField",
    "Dataset",
    "DriftReport",
    "Embedded",
    "EvaluationResults",
    "JOB_STAGES",
    "Job",
    "Metric",
    "Migration",
    "MigrationSummary",
    "PathProfile",
    "PathChange",
    "PatternCount",
    "Profile",
    "RenameCandidate",
    "RunSummary",
    "ScalarEncoding",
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
    drift_report_sha256: str | None = None  # a drift run's: its run folder's drift_report.json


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


class DedupLogReport(_Model):
    """Every row dedup discarded (ADR-0022). Reports written before it have none."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    path: str | None = None
    row_count: int = 0
    reasons: dict[str, int] = {}  # rows per disposition: duplicate, parent_deduplicated:<owner>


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
    # of those, rows that followed their owner's row (ADR-0022); owned entities only.
    # parent_quarantined is part of quarantined, parent_deduplicated part of deduplicated
    parent_quarantined: int | None = None
    parent_deduplicated: int | None = None
    filtered: int | None = None  # gold: source rows left after its filters
    loaded: int | None = None
    rules: tuple[RuleResult, ...] = ()
    quarantine: QuarantineReport | None = None
    dedup_log: DedupLogReport | None = None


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
# One per entry of service.jobs.KINDS.
JobKind = Literal[
    "frame_objective", "design_silver", "check_design", "rerun_design", "design_gold", "map_design"
]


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


DriftImpact = Literal["none", "unmapped", "warning", "blocked"]
DriftVerdict = Literal["compatible", "compatible_with_warnings", "requires_remap", "incompatible"]


class PathChange(_Model):
    """One path whose type or presence differs between the approved contract and a batch's."""

    path: str
    change: Literal["added", "removed", "widened", "type_changed"]
    old_type: str | None  # None when added
    new_type: str | None  # None when absent from the batch's contract; kept when newly_all_null
    newly_all_null: bool = False  # removed because no record holds a value there any more
    was_all_null: bool = False  # widened from a path no C1 record held a value at
    mappings: tuple[str, ...] = ()  # executable mappings that read the path or inside it
    row_source_of: tuple[str, ...] = ()  # entities exploding the path
    impact: DriftImpact
    detail: str = ""


class RenameCandidate(_Model):
    """A removed and an added path with compatible types. Reported only; remapping is T35."""

    removed: str
    added: str
    old_type: str
    new_type: str
    similarity: float | None  # 0 to 1 between their profiles; None when not assessed


class DriftReport(_Model):
    """A batch's `drift_report.json`: its contract diffed against the approved spec's
    (ADR-0019, contract J)."""

    batch_id: str
    baseline_batch_id: str  # the batch whose contract the approved spec is pinned to
    spec_version: int
    schema_fingerprint: str
    baseline_fingerprint: str
    verdict: DriftVerdict
    reasons: tuple[str, ...] = ()  # why the verdict is incompatible
    changes: tuple[PathChange, ...] = ()
    rename_candidates: tuple[RenameCandidate, ...] = ()
    blocked_tables: dict[str, str] = {}  # table -> why it is blocked
    warnings: tuple[str, ...] = ()
    parse_failure_rate: float = 0.0
    baseline_profile_id: str | None = None  # the profiles that ranked rename candidates; a
    profile_id: str | None = None  # change of profiler or sampling makes the report again
    spec_sha256: str | None = None  # the exact spec the report assessed; a run checks it
    rules_version: int = 0  # the drift rules that made it; a newer version makes it again


class DesignState(_Model):
    """A frozen design version with its data checks and the user's decision, if any; `ready`
    when L3 and L4 may run on it, otherwise `blocked` says why."""

    record: DesignVersion
    checks: DesignCheckReport | None
    decision: DesignDecision | None
    validation: DesignValidation | None
    blocked: tuple[str, ...]
    gold: GoldDesign | None = None
    """L3's gold tables for this version, once designed."""

    @property
    def ready(self) -> bool:
        return not self.blocked

    @property
    def awaiting_decision(self) -> bool:
        return self.checks is not None and self.checks.status == "failed" and self.decision is None
