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


class SpecNotFound(ServiceError):
    pass


class InvalidSpec(ServiceError):
    """A spec file does not validate against the spec models."""


class SpecNotReady(ServiceError):
    """The spec cannot run on the batch; the message lists every reason."""

    def __init__(self, findings: list[str]) -> None:
        self.findings = findings
        super().__init__(
            "the spec cannot run on this batch:\n" + "\n".join(f"  - {f}" for f in findings)
        )


class InvalidBatch(ServiceError):
    """The files given cannot form a batch (none, missing, duplicate names, ...)."""


class RunNotFound(ServiceError):
    pass


class ObjectiveNotFound(ServiceError):
    pass


class ObjectiveFramingFailed(ServiceError):
    """L1 could not frame the objective: no API key, the provider failed, a replay_only cache
    miss, or answers that still broke the rules after every repair."""


class InvalidObjective(ServiceError):
    """An objective to confirm does not validate (for example a critical field that is not a
    path of the batch it was framed on)."""


class JobNotFound(ServiceError):
    pass


class JobRunning(ServiceError):
    """The migration already has a job running: one job per migration (ADR-0013)."""
