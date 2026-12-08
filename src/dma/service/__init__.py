"""Service layer: the only entry point for the CLI and the UI (ADR-0002, ADR-0013)."""

from dma.service.core import Service, open_service
from dma.service.errors import (
    BatchFilesChanged,
    BatchIncomplete,
    BatchNotFound,
    ContractInferenceFailed,
    ContractNotFound,
    InvalidBatch,
    InvalidSpec,
    MigrationNotFound,
    ServiceError,
    SpecNotFound,
    SpecNotReady,
)
from dma.service.models import (
    Batch,
    BatchFile,
    ContractField,
    Dataset,
    Migration,
    MigrationSummary,
    RunSummary,
    SourceContract,
    Upload,
)

__all__ = [
    "Batch",
    "BatchFile",
    "BatchFilesChanged",
    "BatchIncomplete",
    "BatchNotFound",
    "ContractField",
    "ContractInferenceFailed",
    "ContractNotFound",
    "Dataset",
    "InvalidBatch",
    "InvalidSpec",
    "Migration",
    "MigrationNotFound",
    "MigrationSummary",
    "RunSummary",
    "Service",
    "ServiceError",
    "SourceContract",
    "SpecNotFound",
    "SpecNotReady",
    "Upload",
    "open_service",
]
