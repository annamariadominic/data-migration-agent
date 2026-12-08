"""The service layer: the only entry point for the CLI and the UI (ADR-0002, ADR-0013).

Functions are synchronous, take ids and return models from `dma.service.models`.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from dma import profile as profiler
from dma.config import Settings, load_config
from dma.service import batches
from dma.service.errors import InvalidBatch, MigrationNotFound
from dma.service.models import (
    Batch,
    Dataset,
    Migration,
    MigrationSummary,
    Profile,
    RunSummary,
    SourceContract,
    Upload,
)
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

    def start_migration(
        self,
        name: str,
        objective: str | None = None,
        *,
        uploads: Sequence[Upload] = (),
        paths: Sequence[Path | str] = (),
    ) -> tuple[Migration, Batch | None]:
        """Create a migration and register its first batch from uploads or paths (not both).

        The files are checked before the migration exists, and the migration is removed again
        if registering them fails, so a failed attempt leaves nothing behind.
        """
        if uploads and paths:
            raise InvalidBatch("give uploads or paths, not both")
        inputs = (
            batches.uploads_to_inputs(uploads)
            if uploads
            else batches.paths_to_inputs(paths, copy=False)
            if paths
            else None
        )
        migration = self.create_migration(name, objective=objective)
        if inputs is None:
            return migration, None
        try:
            batch = batches.register(
                self.workspace, migration.migration_id, migration.source_id, inputs
            )
        except BaseException:
            self.workspace.remove_migration(migration.migration_id)
            raise
        return migration, batch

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

    # --- batches ------------------------------------------------------------------------------

    def list_datasets(self) -> list[Dataset]:
        """JSON Lines files under the configured data directory, for the batch picker."""
        data_dir = self.settings.config.data_dir.resolve()
        return [
            Dataset(
                path=str(p.resolve()),
                relative=p.relative_to(data_dir).as_posix(),
                size=self.workspace.stat(p).st_size,
            )
            for p in self.workspace.list_data_files(data_dir, batches.DATASET_SUFFIXES)
        ]

    def register_uploads(self, migration_id: str, uploads: Sequence[Upload]) -> Batch:
        """Register uploaded files as a batch; their bytes are copied into the batch's raw/."""
        migration = self.get_migration(migration_id)
        inputs = batches.uploads_to_inputs(uploads)
        return batches.register(self.workspace, migration_id, migration.source_id, inputs)

    def register_files(
        self, migration_id: str, paths: Sequence[Path | str], copy: bool = False
    ) -> Batch:
        """Register files on disk as a batch: referenced and fully hashed, or copied if asked.

        Paths in the manifest are relative to the files' common parent folder.
        """
        migration = self.get_migration(migration_id)
        inputs = batches.paths_to_inputs(paths, copy=copy)
        return batches.register(self.workspace, migration_id, migration.source_id, inputs)

    def list_batches(self, migration_id: str) -> list[Batch]:
        self._require(migration_id)
        return [
            batches.load(self.workspace, migration_id, batch_id)
            for batch_id in self.workspace.list_batch_ids(migration_id)
        ]

    def get_batch(self, migration_id: str, batch_id: str) -> Batch:
        self._require(migration_id)
        return batches.load(self.workspace, migration_id, batch_id)

    def get_contract(self, migration_id: str, batch_id: str) -> SourceContract:
        """The batch's source contract, inferred when it was registered."""
        self._require(migration_id)
        return batches.load_contract(self.workspace, migration_id, batch_id)

    # --- profiles -----------------------------------------------------------------------------

    def get_profile(self, migration_id: str, batch_id: str) -> Profile:
        """The batch's profile: its contract's paths, profiled on the seeded design sample.

        Cached in `profiles/<profile_id>.json`; the id covers the batch, the profiler version
        and the sampling config, so a change to any of them profiles again.
        """
        contract = self.get_contract(migration_id, batch_id)
        sampling = self.settings.config.sampling
        size, seed, top_k = sampling.design_sample_size, sampling.seed, sampling.top_k
        profile_id = profiler.profile_id(batch_id, size, seed, top_k)
        cached = self.workspace.read_profile(migration_id, profile_id)
        if cached is not None:
            return Profile.model_validate(cached)
        raws = self.workspace.iter_parseable_raws(migration_id, batch_id)
        sample = profiler.design_sample(raws, size=size, seed=seed)
        stats = profiler.profile_records(sample, contract.fields, top_k=top_k)
        profile = Profile(
            **stats.model_dump(),
            profile_id=profile_id,
            batch_id=batch_id,
            profiler_version=profiler.PROFILER_VERSION,
            sample_size=size,
            seed=seed,
            top_k=top_k,
            schema_fingerprint=contract.schema_fingerprint,
        )
        self.workspace.write_profile(migration_id, profile_id, profile.model_dump(mode="json"))
        return profile

    def profile_summary(self, migration_id: str, batch_id: str) -> str:
        """The profile as one line per path, for LLM prompts."""
        return self.get_profile(migration_id, batch_id).summary()

    def verify_batch(self, migration_id: str, batch_id: str, full_rehash: bool = False) -> Batch:
        """Check the batch's files still match its manifest (size and mtime, or full re-hash).

        Raises BatchFilesChanged, naming each file that differs.
        """
        self._require(migration_id)
        return batches.verify(self.workspace, migration_id, batch_id, full_rehash=full_rehash)

    def _require(self, migration_id: str) -> None:
        if not self.workspace.migration_exists(migration_id):
            raise MigrationNotFound(f"no migration {migration_id!r}")


def open_service(
    config_path: Path | str = "dma.yaml", env_file: Path | str | None = ".env"
) -> Service:
    return Service(load_config(config_path, env_file=env_file))
