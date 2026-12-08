"""Service layer: the only entry point for the CLI and the UI (ADR-0002, ADR-0013)."""

from dma.service.core import Service, open_service
from dma.service.errors import (
    BatchFilesChanged,
    BatchNotFound,
    InvalidBatch,
    MigrationNotFound,
    ServiceError,
)
from dma.service.models import (
    Batch,
    BatchFile,
    Dataset,
    Migration,
    MigrationSummary,
    RunSummary,
    Upload,
)

__all__ = [
    "Batch",
    "BatchFile",
    "BatchFilesChanged",
    "BatchNotFound",
    "Dataset",
    "InvalidBatch",
    "Migration",
    "MigrationNotFound",
    "MigrationSummary",
    "RunSummary",
    "Service",
    "ServiceError",
    "Upload",
    "open_service",
]
