"""Design versions (ADR-0020): L2's silver design, frozen as `designs/v<NNN>.json` once it
passes the static validator. Versions are immutable; a re-run writes the next one."""

from __future__ import annotations

from datetime import UTC, datetime

from dma.agent.design import DesignResult
from dma.service.errors import DesignFailed, DesignNotFound
from dma.spec.design import DesignVersion
from dma.workspace import Workspace


def next_version(workspace: Workspace, migration_id: str) -> int:
    versions = workspace.list_design_versions(migration_id)
    return (versions[-1] + 1) if versions else 1


def freeze(
    workspace: Workspace,
    migration_id: str,
    result: DesignResult,
    *,
    objective_ref: int,
    schema_fingerprint: str,
    revises: int | None = None,
    revision_findings: tuple[str, ...] = (),
) -> DesignVersion:
    """Write the design as its version, which L2 was told; refused if it exists meanwhile."""
    version = result.design.design_version
    versions = workspace.list_design_versions(migration_id)
    record = DesignVersion(
        design_version=version,
        parent_version=versions[-1] if versions else None,
        objective_ref=objective_ref,
        schema_fingerprint=schema_fingerprint,
        design=result.design,
        source_dispositions=result.dispositions,
        generation=result.generation,
        revises=revises,
        revision_findings=revision_findings,
        created_at=datetime.now(UTC),
    )
    try:
        workspace.write_design(migration_id, version, record.to_json())
    except FileExistsError:
        raise DesignFailed(f"design v{version:03d} was written meanwhile; design again") from None
    return record


def load(workspace: Workspace, migration_id: str, version: int | None) -> DesignVersion:
    """A design version; the latest when `version` is None."""
    versions = workspace.list_design_versions(migration_id)
    if version is None and versions:
        version = versions[-1]
    if version is None or version not in versions:
        what = "no design yet" if version is None else f"no design version {version}"
        raise DesignNotFound(f"migration {migration_id!r} has {what}")
    return DesignVersion.from_json(workspace.read_design(migration_id, version))
