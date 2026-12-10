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


class DesignNotFound(ServiceError):
    pass


class DesignFailed(ServiceError):
    """L2 could not design silver: no confirmed objective, no API key, the provider failed, or
    a replay_only cache miss."""


class DesignInvalid(DesignFailed):
    """`design_invalid`: L2's answers still failed the static design validator after every
    repair; nothing was frozen. `findings` are the last answer's."""

    def __init__(self, message: str, findings: tuple[str, ...]) -> None:
        self.findings = findings
        super().__init__(message)


class GoldDesignFailed(ServiceError):
    """L3 could not design gold: no API key, the provider failed or a replay_only cache miss.
    Gold tables that fail the gold validator are rejected, not a failure."""


class MappingFailed(ServiceError):
    """L4 could not map the design: no API key, the provider failed, a replay_only cache miss,
    or the package generated from the spec does not compile."""


class DesignNotReady(ServiceError):
    """L3 and L4 may not run on the design version: its data checks have not run, failed with
    no decision, or it was abandoned or re-designed."""


class DesignDecisionRefused(ServiceError):
    """A re-run, abandon or override that does not apply: the checks passed or have not run,
    a decision was already recorded, or an override has no reason."""


class ReviewRefused(ServiceError):
    """A review action, Save review or final approval that its preconditions refuse."""


class SpecConflict(ServiceError):
    """Another writer changed the migration's spec versions first, or writing a version now
    would strand review actions that are not saved yet."""


class ApprovalsLogDamaged(ServiceError):
    """The approvals log is damaged beyond a crash's half-written last line; no review
    decision is acted on until it is repaired."""
