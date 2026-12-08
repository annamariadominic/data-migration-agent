"""What service functions return. The UI and CLI see only these models (ADR-0013)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict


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
    status: str | None = None


class BatchFile(_Model):
    path: str  # relative to the manifest root; becomes _source_file
    size: int
    sha256: str
    mtime_ns: int
    origin: Literal["upload", "picked"]
    location: str  # absolute path read at registration (raw/ copy for uploads)


class Batch(_Model):
    migration_id: str
    batch_id: str
    record_format: Literal["jsonl"]
    files: tuple[BatchFile, ...]
    record_count: int
    parse_error_count: int
    created: bool  # False when the same files were already registered


class Dataset(_Model):
    """A file in the data directory that can be picked as a batch."""

    path: str  # absolute
    relative: str  # relative to data_dir, for display
    size: int


class Upload(_Model):
    """An uploaded file: its name and bytes (Streamlit already holds them in memory)."""

    name: str
    data: bytes
