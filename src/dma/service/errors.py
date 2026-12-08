"""Errors the service raises; the CLI and UI show their messages to the user."""


class ServiceError(Exception):
    """Base class for every expected service failure."""


class MigrationNotFound(ServiceError):
    pass


class BatchNotFound(ServiceError):
    pass


class BatchFilesChanged(ServiceError):
    """A referenced input file no longer matches its manifest entry."""


class BatchIncomplete(ServiceError):
    """A registered batch is missing an artifact (landing or contract), so it cannot be reused."""


class ContractNotFound(ServiceError):
    """A batch has no contract.json (registered before contracts were inferred)."""


class ContractInferenceFailed(ServiceError):
    """The infer_schema subprocess failed, so the batch was not registered."""


class InvalidBatch(ServiceError):
    """The files given cannot form a batch (none, missing, duplicate names, ...)."""
