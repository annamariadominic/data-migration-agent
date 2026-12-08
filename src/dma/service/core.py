"""The service layer: the only entry point for the CLI and the UI (ADR-0002, ADR-0013).

Functions are synchronous, take ids and return models from `dma.service.models`.
"""

from __future__ import annotations

import re
import secrets
from datetime import UTC, datetime
from pathlib import Path

from dma.config import Settings, load_config
from dma.service.errors import MigrationNotFound
from dma.service.models import Migration, MigrationSummary, RunSummary
from dma.workspace import Workspace


def slugify(name: str, max_length: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:max_length].strip("-")
    return slug or "migration"


class Service:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.workspace = Workspace(settings.config.workspace)

    # --- migrations ---------------------------------------------------------------------------

    def create_migration(self, name: str, objective: str | None = None) -> Migration:
        """Create a migration folder. Its source_id (used in every _ingest_id) is its id."""
        while True:
            migration_id = f"{slugify(name)}-{secrets.token_hex(3)}"
            if not self.workspace.migration_exists(migration_id):
                break
        migration = Migration(
            migration_id=migration_id,
            name=name,
            source_id=migration_id,
            objective_text=(objective or "").strip() or None,
            created_at=datetime.now(UTC),
        )
        self.workspace.create_migration(migration_id, migration.model_dump(mode="json"))
        return migration

    def get_migration(self, migration_id: str) -> Migration:
        self._require(migration_id)
        return Migration.model_validate(self.workspace.read_migration(migration_id))

    def list_migrations(self) -> list[MigrationSummary]:
        """Every migration, newest first, with batch and run counts."""
        summaries = [
            MigrationSummary(
                **self.get_migration(mid).model_dump(),
                batch_count=len(self.workspace.list_batch_ids(mid)),
                run_count=len(self.workspace.list_run_records(mid)),
            )
            for mid in self.workspace.list_migration_ids()
        ]
        return sorted(summaries, key=lambda m: m.created_at, reverse=True)

    def list_runs(self, migration_id: str) -> list[RunSummary]:
        """The migration's runs, newest first (run ids start with a UTC timestamp)."""
        self._require(migration_id)
        runs = [RunSummary.model_validate(r) for r in self.workspace.list_run_records(migration_id)]
        return sorted(runs, key=lambda r: r.run_id, reverse=True)

    def _require(self, migration_id: str) -> None:
        if not self.workspace.migration_exists(migration_id):
            raise MigrationNotFound(f"no migration {migration_id!r}")


def open_service(
    config_path: Path | str = "dma.yaml", env_file: Path | str | None = ".env"
) -> Service:
    return Service(load_config(config_path, env_file=env_file))
