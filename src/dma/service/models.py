"""What service functions return. The UI and CLI see only these models (ADR-0013)."""

from __future__ import annotations

from datetime import datetime
from pathlib import PureWindowsPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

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
