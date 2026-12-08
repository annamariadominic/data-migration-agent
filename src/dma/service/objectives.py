"""The objective gate (ADR-0017): L1 frames, the user confirms an immutable version."""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import ValidationError

from dma.service.errors import InvalidObjective, ObjectiveNotFound
from dma.service.models import SourceContract
from dma.spec.objective import KeyQuestion, MigrationObjective, ObjectiveDraft, question_id
from dma.workspace import Workspace


def confirm(
    workspace: Workspace,
    migration_id: str,
    draft: ObjectiveDraft,
    contract: SourceContract | None,
    *,
    edited: bool,
    confirmed_by: str,
) -> MigrationObjective:
    """Write `draft` as the next objective version, its questions numbered in order."""
    if contract is not None:
        known = {f.path for f in contract.fields}
        unknown = [str(f.path) for f in draft.critical_fields if str(f.path) not in known]
        if unknown:
            raise InvalidObjective(
                "; ".join(
                    f"critical field {p!r} is not a path of batch {contract.batch_id}"
                    for p in unknown
                )
            )
    versions = workspace.list_objective_versions(migration_id)
    try:
        objective = MigrationObjective(
            objective_version=(versions[-1] + 1) if versions else 1,
            parent_version=versions[-1] if versions else None,
            statement=draft.statement,
            inferred=draft.inferred,
            objective_text=draft.objective_text,
            use_cases=draft.use_cases,
            key_questions=tuple(
                KeyQuestion(question_id=question_id(n), text=text)
                for n, text in enumerate(draft.key_questions, start=1)
            ),
            critical_fields=draft.critical_fields,
            assumptions=draft.assumptions,
            framing=draft.framing,
            edited=edited,
            confirmed_by=confirmed_by,
            confirmed_at=datetime.now(UTC),
        )
    except ValidationError as exc:
        raise InvalidObjective(f"the objective does not validate: {exc}") from None
    try:
        workspace.write_objective(migration_id, objective.objective_version, objective.to_json())
    except FileExistsError:
        raise InvalidObjective(
            f"objective v{objective.objective_version:03d} was confirmed meanwhile; "
            "reload and confirm again"
        ) from None
    return objective


def load(workspace: Workspace, migration_id: str, version: int | None) -> MigrationObjective:
    """An objective version; the latest when `version` is None."""
    versions = workspace.list_objective_versions(migration_id)
    if version is None and versions:
        version = versions[-1]
    if version is None or version not in versions:
        what = "no confirmed objective" if version is None else f"no objective version {version}"
        raise ObjectiveNotFound(f"migration {migration_id!r} has {what}")
    return MigrationObjective.from_json(workspace.read_objective(migration_id, version))
