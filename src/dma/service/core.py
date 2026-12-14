"""The service layer: the only entry point for the CLI and the UI (ADR-0002, ADR-0013).

Functions are synchronous, take ids and return models from `dma.service.models`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

import pyarrow as pa

from dma import profile as profiler
from dma import progress
from dma.agent.design import DesignInvalid as L2DesignInvalid
from dma.agent.design import DesignRerun, design_silver
from dma.agent.gold import design_gold
from dma.agent.mapping import map_entity
from dma.agent.objective import frame_objective
from dma.agent.verify import PROMPT as VERIFICATION_PROMPT
from dma.agent.verify import ToVerify, verify_entity
from dma.config import Settings, load_config
from dma.evaluation import scoring
from dma.evaluation.results import (
    Attempt,
    EvaluationResults,
    archived_results,
    last_attempts,
    latest_results,
    not_comparable,
)
from dma.llm import PROVIDER_ERRORS, LLMClient, LLMError, Transport, default_transports
from dma.service import (
    agent_spec,
    batches,
    deferred,
    design_validation,
    designs,
    evidence,
    jobs,
    objectives,
    review,
    routing,
    runs,
    tables,
)
from dma.service.drift import RULES_VERSION, drift_report, parse_schema, spec_sha256
from dma.service.errors import (
    ApprovalsLogDamaged,
    BatchNotFound,
    DesignDecisionRefused,
    DesignFailed,
    DesignInvalid,
    GoldDesignFailed,
    InvalidBatch,
    InvalidSpec,
    MappingFailed,
    MigrationNotFound,
    ObjectiveFramingFailed,
    ObjectiveNotFound,
    ReviewRefused,
    RunNotFound,
    ServiceError,
    SpecConflict,
    SpecNotFound,
    SpecNotReady,
)
from dma.service.models import (
    Batch,
    Dataset,
    DesignState,
    DriftReport,
    Job,
    JobKind,
    Migration,
    MigrationSummary,
    Profile,
    RunReport,
    RunSummary,
    SourceContract,
    Upload,
)
from dma.service.readiness import readiness_findings
from dma.service.representation_fit import representation_fit
from dma.spec.design import (
    AcceptRaw,
    DeferredCheck,
    DesignAttempt,
    DesignCheckReport,
    DesignDecision,
    DesignGeneration,
    DesignVersion,
    GoldDesign,
    ValidationProvenance,
)
from dma.spec.evidence import EVIDENCE_ALGORITHMS, EvidenceProvenance
from dma.spec.models import MigrationSpec, Source, TargetDesign
from dma.spec.objective import MigrationObjective, ObjectiveDraft
from dma.spec.review import ApprovalEntry, ReviewAction
from dma.workspace import ApprovalsLogCorrupt, Workspace


def slugify(name: str, max_length: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:max_length].strip("-")
    return slug or "migration"


class Service:
    def __init__(
        self, settings: Settings, transports: Mapping[str, Transport] | None = None
    ) -> None:
        """`transports` replaces the real provider SDKs (tests use a scripted fake)."""
        self.settings = settings
        self.workspace = Workspace(settings.config.workspace)
        self._transports = transports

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

    def list_migration_names(self) -> dict[str, str]:
        """Migration id -> name, newest first; reads only each migration.json."""
        migrations = [self.get_migration(mid) for mid in self.workspace.list_migration_ids()]
        migrations.sort(key=lambda m: m.created_at, reverse=True)
        return {m.migration_id: m.name for m in migrations}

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
        batch = batches.register(self.workspace, migration_id, migration.source_id, inputs)
        self.get_drift_report(migration_id, batch.batch_id)
        return batch

    def register_files(
        self, migration_id: str, paths: Sequence[Path | str], copy: bool = False
    ) -> Batch:
        """Register files on disk as a batch: referenced and fully hashed, or copied if asked.

        Paths in the manifest are relative to the files' common parent folder.
        """
        migration = self.get_migration(migration_id)
        inputs = batches.paths_to_inputs(paths, copy=copy)
        batch = batches.register(self.workspace, migration_id, migration.source_id, inputs)
        self.get_drift_report(migration_id, batch.batch_id)
        return batch

    def list_batches(self, migration_id: str) -> list[Batch]:
        self._require(migration_id)
        return [
            batches.load(self.workspace, migration_id, batch_id)
            for batch_id in self.workspace.list_batch_ids(migration_id)
        ]

    def get_batch(self, migration_id: str, batch_id: str) -> Batch:
        self._require(migration_id)
        return batches.load(self.workspace, migration_id, batch_id)

    def latest_batch(self, migration_id: str) -> Batch:
        """The most recently registered batch."""
        registered = self.list_batches(migration_id)
        if not registered:
            raise BatchNotFound(f"migration {migration_id!r} has no batches yet")
        return max(registered, key=lambda b: b.created_at)

    def get_contract(self, migration_id: str, batch_id: str) -> SourceContract:
        """The batch's source contract, inferred when it was registered."""
        self._require(migration_id)
        return batches.load_contract(self.workspace, migration_id, batch_id)

    def get_drift_report(self, migration_id: str, batch_id: str) -> DriftReport | None:
        """The batch's drift from the approved spec's contract (ADR-0019), written to its
        `drift_report.json`; registering a batch writes it. None when the migration has no
        approved spec yet, or when the spec is pinned to this batch's own contract. A stored
        report is made again when the approved spec version or either profile id (profiler
        version, sampling config) differs from the ones it was made from."""
        spec = self.approved_spec(migration_id)
        if spec is None or spec.source.contract_id == batch_id:
            return None
        return self._drift_report_for(migration_id, batch_id, spec, store=True)

    def _drift_report_for(
        self, migration_id: str, batch_id: str, spec: MigrationSpec, *, store: bool
    ) -> DriftReport:
        """The batch's drift from exactly `spec` and the contract it is pinned to. The stored
        report is reused only when it was made from this spec, both contracts, both profiles
        and the current drift rules; `store` writes a fresh one as the batch's report."""
        baseline_id = spec.source.contract_id
        baseline = self.get_contract(migration_id, baseline_id)
        contract = self.get_contract(migration_id, batch_id)
        stored = self.workspace.read_drift_report(migration_id, batch_id)
        if stored is not None:
            report = DriftReport.model_validate(stored)
            made_from = (
                report.spec_version,
                report.spec_sha256,
                report.rules_version,
                report.baseline_fingerprint,
                report.schema_fingerprint,
                report.baseline_profile_id,
                report.profile_id,
            )
            if made_from == (
                spec.spec_version,
                spec_sha256(spec),
                RULES_VERSION,
                baseline.schema_fingerprint,
                contract.schema_fingerprint,
                self._profile_id(baseline_id),
                self._profile_id(batch_id),
            ):
                return report
        batch = batches.load(self.workspace, migration_id, batch_id)
        baseline_profile = self.get_profile(migration_id, baseline_id)
        profile = self.get_profile(migration_id, batch_id)
        report = drift_report(
            spec,
            baseline=baseline,
            contract=contract,
            record_format=batch.record_format,
            baseline_profile=baseline_profile,
            profile=profile,
        ).model_copy(
            update={
                "baseline_profile_id": baseline_profile.profile_id,
                "profile_id": profile.profile_id,
            }
        )
        if store:
            self.workspace.write_drift_report(
                migration_id, batch_id, report.model_dump(mode="json")
            )
        return report

    def drift_report_path(self, migration_id: str, batch_id: str) -> Path:
        """Where the batch's drift report is (or would be) written."""
        self._require(migration_id)
        return self.workspace.drift_report_path(migration_id, batch_id)

    # --- profiles -----------------------------------------------------------------------------

    def get_profile(self, migration_id: str, batch_id: str) -> Profile:
        """The batch's profile: its contract's paths, profiled on the seeded design sample.

        Cached in `profiles/<profile_id>.json`; the id covers the batch, the profiler version
        and the sampling config, so a change to any of them profiles again.
        """
        contract = self.get_contract(migration_id, batch_id)
        sampling = self.settings.config.sampling
        size, seed, top_k = sampling.design_sample_size, sampling.seed, sampling.top_k
        profile_id = self._profile_id(batch_id)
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

    def _profile_id(self, batch_id: str) -> str:
        """The id the batch's profile has under the current profiler and sampling config."""
        sampling = self.settings.config.sampling
        return profiler.profile_id(
            batch_id, sampling.design_sample_size, sampling.seed, sampling.top_k
        )

    def profile_summary(self, migration_id: str, batch_id: str) -> str:
        """The profile as one line per path, for LLM prompts."""
        return self.get_profile(migration_id, batch_id).summary()

    def verify_batch(self, migration_id: str, batch_id: str, full_rehash: bool = False) -> Batch:
        """Check the batch's files still match its manifest (size and mtime, or full re-hash).

        Raises BatchFilesChanged, naming each file that differs.
        """
        self._require(migration_id)
        return batches.verify(self.workspace, migration_id, batch_id, full_rehash=full_rehash)

    # --- objectives -----------------------------------------------------------------------------

    def frame_objective(
        self, migration_id: str, batch_id: str, objective_text: str | None
    ) -> tuple[ObjectiveDraft, ...]:
        """L1 on the batch's profile: one draft for objective text, three inferred candidates
        when the text is blank. Nothing is written but the call log and the LLM cache."""
        profile = self.get_profile(migration_id, batch_id)
        progress.started(progress.OBJECTIVE, f"framing on {profile.record_count:,} records")
        try:
            drafts = frame_objective(
                self._llm(migration_id),
                profile_summary=profile.summary(),
                known_paths=[p.path for p in profile.paths],
                objective_text=objective_text,
                batch_id=batch_id,
                profile_id=profile.profile_id,
            )
        except (LLMError, *PROVIDER_ERRORS) as exc:
            raise ObjectiveFramingFailed(f"objective framing failed: {exc}") from exc
        progress.finished(progress.OBJECTIVE, f"{len(drafts)} draft(s)")
        return drafts

    def confirm_objective(
        self,
        migration_id: str,
        draft: ObjectiveDraft,
        *,
        edited: bool = False,
        confirmed_by: str = "user",
    ) -> MigrationObjective:
        """The objective gate: write `draft` as the next immutable objective version. Its
        critical fields must be paths of the batch it was framed on."""
        self._require(migration_id)
        contract = (
            batches.load_contract(self.workspace, migration_id, draft.framing.batch_id)
            if draft.framing is not None
            else None
        )
        return objectives.confirm(
            self.workspace,
            migration_id,
            draft,
            contract,
            edited=edited,
            confirmed_by=confirmed_by,
        )

    def get_objective(self, migration_id: str, version: int | None = None) -> MigrationObjective:
        """A confirmed objective version; the latest when `version` is None."""
        self._require(migration_id)
        return objectives.load(self.workspace, migration_id, version)

    def list_objectives(self, migration_id: str) -> list[MigrationObjective]:
        self._require(migration_id)
        return [
            objectives.load(self.workspace, migration_id, v)
            for v in self.workspace.list_objective_versions(migration_id)
        ]

    def start_frame_objective(
        self, migration_id: str, batch_id: str, objective_text: str | None
    ) -> Job:
        """`frame_objective` as a detached job; its drafts are read with `objective_drafts`
        once it has succeeded. Raises JobRunning while the migration has a job running."""
        self.get_batch(migration_id, batch_id)  # fail now, not in the job, for a bad id
        params = {
            "migration_id": migration_id,
            "batch_id": batch_id,
            "objective_text": objective_text,
        }
        return self.start_job(migration_id, "frame_objective", params)

    def objective_drafts(self, job: Job) -> tuple[ObjectiveDraft, ...]:
        """The drafts a succeeded frame_objective job proposed."""
        if job.kind != "frame_objective" or job.status != "succeeded":
            raise ServiceError(f"job {job.job_id} is a {job.status} {job.kind} job")
        return tuple(ObjectiveDraft.model_validate(d) for d in job.result)

    def unconfirmed_framing(self, migration_id: str) -> Job | None:
        """The latest frame_objective job if it succeeded and no objective was confirmed after
        it ended: its drafts still wait for a decision, and `objective_drafts` reads them back
        without another L1 call. None otherwise, so confirmed drafts never come back."""
        framings = [j for j in self.list_jobs(migration_id) if j.kind == "frame_objective"]
        if not framings or framings[0].status != "succeeded":
            return None
        job = framings[0]
        confirmed = [o.confirmed_at for o in self.list_objectives(migration_id)]
        if confirmed and job.finished_at is not None and max(confirmed) >= job.finished_at:
            return None
        return job

    # --- designs ------------------------------------------------------------------------------

    def design_silver(
        self, migration_id: str, objective_version: int | None = None
    ) -> DesignVersion:
        """L2 on a confirmed objective (the latest by default) and the profile of the batch it
        was framed on (the newest batch for an objective written by hand). The design is
        frozen as the next design version once it passes the static validator; raises
        DesignInvalid (`design_invalid`) when it still fails after every repair."""
        try:
            objective = self.get_objective(migration_id, objective_version)
        except ObjectiveNotFound as exc:
            raise DesignFailed(f"design needs a confirmed objective: {exc}") from None
        batch_id = (
            objective.framing.batch_id
            if objective.framing is not None
            else self.latest_batch(migration_id).batch_id
        )
        contract = self.get_contract(migration_id, batch_id)
        profile = self.get_profile(migration_id, batch_id)
        progress.started(progress.SILVER, f"designing from {len(profile.paths)} profiled paths")
        try:
            result = design_silver(
                self._llm(migration_id),
                objective=objective,
                profile=profile,
                fields=contract.fields,
                batch_id=batch_id,
                profile_id=profile.profile_id,
                design_version=designs.next_version(self.workspace, migration_id),
            )
        except L2DesignInvalid as exc:
            raise DesignInvalid(str(exc), exc.findings) from exc
        except (LLMError, *PROVIDER_ERRORS) as exc:
            raise DesignFailed(f"silver design (L2) failed: {exc}") from exc
        frozen = designs.freeze(
            self.workspace,
            migration_id,
            result,
            objective_ref=objective.objective_version,
            schema_fingerprint=contract.schema_fingerprint,
        )
        progress.finished(progress.SILVER, _design_outcome(frozen))
        return frozen

    def rerun_design(self, migration_id: str, version: int, *, who: str = "user") -> DesignVersion:
        """Re-run a design whose data checks failed: one scoped L2 call (repaired at most
        twice if it breaks a static rule) given the findings, changing only the affected
        entities. The result is frozen as the next design version and checked in turn; the
        `rerun` decision is recorded on the old version once the new one exists."""
        state, token = self._claim_decision(migration_id, version, "rerun", who)
        try:
            new = self._rerun(migration_id, state, who)
        finally:
            self._release_decision(migration_id, version, token)
        self.check_design(migration_id, new.design_version)
        return new

    def _rerun(self, migration_id: str, state: DesignState, who: str) -> DesignVersion:
        """The scoped L2 call, the next design version and the `rerun` decision, while this
        process holds the version's decision claim."""
        assert state.checks is not None
        record = state.record
        objective = self.get_objective(migration_id, record.objective_ref)
        batch_id = record.generation.batch_id
        contract = self.get_contract(migration_id, batch_id)
        profile = self._design_profile(migration_id, record)
        findings = tuple(c.finding for c in state.checks.failures)
        rerun = DesignRerun(
            design_version=record.design_version,
            design=record.design,
            dispositions=record.source_dispositions,
            findings=findings,
            entities=design_validation.affected_entities(record.design, state.checks),
        )
        progress.started(
            progress.SILVER,
            f"re-running v{record.design_version:03d} with {len(findings)} finding(s)",
        )
        try:
            result = design_silver(
                self._llm(migration_id),
                objective=objective,
                profile=profile,
                fields=contract.fields,
                batch_id=batch_id,
                profile_id=profile.profile_id,
                design_version=designs.next_version(self.workspace, migration_id),
                rerun=rerun,
            )
        except L2DesignInvalid as exc:
            raise DesignInvalid(str(exc), exc.findings) from exc
        except (LLMError, *PROVIDER_ERRORS) as exc:
            raise DesignFailed(f"silver design re-run (L2) failed: {exc}") from exc
        new = designs.freeze(
            self.workspace,
            migration_id,
            result,
            objective_ref=objective.objective_version,
            schema_fingerprint=contract.schema_fingerprint,
            revises=record.design_version,
            revision_findings=findings,
        )
        progress.finished(progress.SILVER, _design_outcome(new))
        self._decide(
            DesignDecision(
                design_version=record.design_version,
                action="rerun",
                who=who,
                decided_at=datetime.now(UTC),
                rerun_design_version=new.design_version,
            ),
            migration_id,
        )
        return new

    def fix_target_design(
        self, migration_id: str, design: TargetDesign, objective_version: int | None = None
    ) -> DesignVersion:
        """Fixed-target mode (evaluation, ADR-0021): freeze a given design, the reference
        design, as the next design version in place of L2's, against a confirmed objective and
        the batch it was framed on. No LLM call is made and the static validator does not run:
        the target is hand-written and frozen. Its data checks, decision, L4 and L5 then run as
        for any design."""
        try:
            objective = self.get_objective(migration_id, objective_version)
        except ObjectiveNotFound as exc:
            raise DesignFailed(f"a fixed target needs a confirmed objective: {exc}") from None
        batch_id = (
            objective.framing.batch_id
            if objective.framing is not None
            else self.latest_batch(migration_id).batch_id
        )
        contract = self.get_contract(migration_id, batch_id)
        profile = self.get_profile(migration_id, batch_id)
        version = designs.next_version(self.workspace, migration_id)
        versions = self.workspace.list_design_versions(migration_id)
        record = DesignVersion(
            design_version=version,
            parent_version=versions[-1] if versions else None,
            objective_ref=objective.objective_version,
            schema_fingerprint=contract.schema_fingerprint,
            design=design.model_copy(update={"design_version": version}),
            generation=DesignGeneration(
                stage="reference",
                prompt="reference",
                batch_id=batch_id,
                profile_id=profile.profile_id,
                attempts=(DesignAttempt(),),
            ),
            created_at=datetime.now(UTC),
        )
        try:
            self.workspace.write_design(migration_id, version, record.to_json())
        except FileExistsError:
            raise DesignFailed(f"design v{version:03d} was written meanwhile") from None
        return record

    def check_design(self, migration_id: str, version: int | None = None) -> DesignCheckReport:
        """The design version's data checks on the validation sample (a Spark subprocess),
        written once as `designs/v<NNN>.checks.json`; a checked version returns its report."""
        record = self.get_design(migration_id, version)
        stored = design_validation.load_checks(self.workspace, migration_id, record.design_version)
        if stored is not None:
            return stored
        batch_id = record.generation.batch_id
        contract = self.get_contract(migration_id, batch_id)
        if contract.schema_fingerprint != record.schema_fingerprint:
            raise design_validation.SampleExecuteFailed(
                f"design v{record.design_version:03d} was designed on schema "
                f"{record.schema_fingerprint}, but batch {batch_id} now has "
                f"{contract.schema_fingerprint}; its checks cannot be reproduced"
            )
        # the design's own profile, seed and sample size: never the current sampling config,
        # which may have changed since the design was frozen
        profile = self._design_profile(migration_id, record)
        max_edge_cases = profiler.VALIDATION_EDGE_CASES
        progress.started(
            progress.DATA_CHECKS, f"checking design v{record.design_version:03d} on the sample"
        )
        raws, edges = self._validation_sample(migration_id, record, profile)
        edge_cases = len(edges)
        thresholds = self.settings.config.design_checks
        measured = design_validation.run_sample_execute(
            raws, contract, record.design, design_validation.not_assessed(profile, contract)
        )
        checks = design_validation.evaluate(record.design, measured, thresholds)
        checks += representation_fit(record.design, profile, thresholds)
        provenance = ValidationProvenance(
            profile_id=profile.profile_id,
            seed=profile.seed,
            design_sample_size=profile.sample_size,
            max_edge_cases=max_edge_cases,
            schema_fingerprint=contract.schema_fingerprint,
            sample_sha256=design_validation.sample_digest(raws),
            thresholds=thresholds.model_dump(),
        )
        report = design_validation.report(
            record, checks, sample_records=len(raws), edge_cases=edge_cases, provenance=provenance
        )
        try:
            self.workspace.write_design_file(
                migration_id, record.design_version, "checks", report.to_json()
            )
        except FileExistsError:  # checked meanwhile: the first report stands
            stored = design_validation.load_checks(
                self.workspace, migration_id, record.design_version
            )
            assert stored is not None
            return stored
        failed = len(report.failures)
        progress.finished(
            progress.DATA_CHECKS,
            f"{report.status}: {report.assessed} assessed, {failed} failed, "
            f"{len(report.not_assessed)} not assessed, {len(report.advisories)} advisory",
        )
        if failed:
            progress.warn(f"{failed} data check(s) failed", stage=progress.DATA_CHECKS)
        return report

    def _design_profile(self, migration_id: str, record: DesignVersion) -> Profile:
        """The profile the design version was made from (`generation.profile_id`)."""
        profile_id = record.generation.profile_id
        cached = self.workspace.read_profile(migration_id, profile_id)
        if cached is None:
            raise design_validation.SampleExecuteFailed(
                f"profile {profile_id} that design v{record.design_version:03d} was made from "
                "is missing; its data checks cannot be reproduced"
            )
        return Profile.model_validate(cached)

    def design_state(self, migration_id: str, version: int | None = None) -> DesignState:
        """A design version with its checks, decision, spec validation and readiness."""
        record = self.get_design(migration_id, version)
        v = record.design_version
        checks = design_validation.load_checks(self.workspace, migration_id, v)
        decision = design_validation.load_decision(self.workspace, migration_id, v)
        return DesignState(
            record=record,
            checks=checks,
            decision=decision,
            validation=design_validation.validation(checks, decision),
            blocked=tuple(design_validation.ready_findings(record, checks, decision)),
            gold=design_validation.load_gold(self.workspace, migration_id, v),
        )

    def require_ready_design(self, migration_id: str, version: int | None = None) -> DesignState:
        """The design version L3 and L4 may run on (the latest by default); DesignNotReady
        while its data checks have not run, failed with no decision, or it was abandoned or
        re-designed."""
        state = self.design_state(migration_id, version)
        design_validation.require_ready(state.record, state.checks, state.decision)
        return state

    def abandon_design(
        self, migration_id: str, version: int, *, reason: str | None = None, who: str = "user"
    ) -> DesignDecision:
        """Abandon a design whose data checks failed: L3 and L4 never run on it."""
        _, token = self._claim_decision(migration_id, version, "abandon", who)
        try:
            return self._decide(
                DesignDecision(
                    design_version=version,
                    action="abandon",
                    reason=(reason or "").strip() or None,
                    who=who,
                    decided_at=datetime.now(UTC),
                ),
                migration_id,
            )
        finally:
            self._release_decision(migration_id, version, token)

    def override_design(
        self,
        migration_id: str,
        version: int,
        *,
        reason: str,
        who: str = "user",
        accept_raw: Sequence[AcceptRaw] = (),
    ) -> DesignDecision:
        """Proceed past failed data checks with a recorded reason: the spec carries
        `validation: overridden` with the reason and who, and the run report shows it.
        `accept_raw` names columns accepted with their source representation, each with why
        (ADR-0025); they must be columns of the design."""
        state = self.design_state(migration_id, version)
        self._refuse_unless_awaiting(state)
        if not reason.strip():
            raise DesignDecisionRefused("proceeding past failed data checks needs a reason")
        columns = {(e.name, c.name) for e in state.record.design.entities for c in e.columns}
        unknown = [
            f"{a.entity}.{a.column}" for a in accept_raw if (a.entity, a.column) not in columns
        ]
        if unknown:
            raise DesignDecisionRefused(
                f"accept_raw names no column of the design: {', '.join(unknown)}"
            )
        _, token = self._claim_decision(migration_id, version, "override", who)
        try:
            return self._decide(
                DesignDecision(
                    design_version=version,
                    action="override",
                    reason=reason.strip(),
                    who=who,
                    accept_raw=tuple(accept_raw),
                    decided_at=datetime.now(UTC),
                ),
                migration_id,
            )
        finally:
            self._release_decision(migration_id, version, token)

    def start_check_design(self, migration_id: str, version: int | None = None) -> Job:
        """`check_design` as a detached job."""
        record = self.get_design(migration_id, version)
        params = {"migration_id": migration_id, "version": record.design_version}
        return self.start_job(migration_id, "check_design", params)

    def start_rerun_design(self, migration_id: str, version: int, *, who: str = "user") -> Job:
        """`rerun_design` as a detached job; refused now, not in the job, when the version
        is not waiting for a decision."""
        self._refuse_unless_awaiting(self.design_state(migration_id, version))
        self._refuse_while_claimed(version, self._read_claim(migration_id, version))
        params = {"migration_id": migration_id, "version": version, "who": who}
        return self.start_job(migration_id, "rerun_design", params)

    def _refuse_unless_awaiting(self, state: DesignState) -> None:
        version = f"design v{state.record.design_version:03d}"
        if state.checks is None:
            raise DesignDecisionRefused(f"{version} has not been checked against the data yet")
        if state.decision is not None:
            raise DesignDecisionRefused(
                f"{version} already has a decision: {state.decision.action} by {state.decision.who}"
            )
        if state.checks.status != "failed":
            raise DesignDecisionRefused(f"{version} passed its data checks; nothing to decide")

    def _claim_decision(
        self, migration_id: str, version: int, action: str, who: str
    ) -> tuple[DesignState, str]:
        """Take the version's decision claim (`designs/v<NNN>.claim.json`) for one re-run,
        abandon or override; DesignDecisionRefused when it is not waiting for a decision or
        another decision is in progress.

        Checked and taken under the migration's lock guard, so two decisions never both see
        the version as undecided: an override cannot land while a re-run's L2 call is in
        flight, and two re-runs never freeze two successors. A claim whose process died is
        stale: it is cleared, and a successor that process already froze is recorded as the
        `rerun` decision instead of being designed again."""
        with self.workspace.lock_guard(migration_id):
            state = self.design_state(migration_id, version)
            held = self._read_claim(migration_id, version)
            if held is not None:
                self._refuse_while_claimed(version, held)
                self.workspace.remove_design_claim(migration_id, version)
                self._recover_rerun(migration_id, state)
                state = self.design_state(migration_id, version)
            self._refuse_unless_awaiting(state)
            token = secrets.token_hex(8)
            claim = {"pid": os.getpid(), "token": token, "action": action, "who": who}
            self.workspace.write_design_file(migration_id, version, "claim", json.dumps(claim))
        return state, token

    @staticmethod
    def _refuse_while_claimed(version: int, held: dict | None) -> None:
        pid = held.get("pid") if held is not None else None
        if held is not None and isinstance(pid, int) and jobs.pid_alive(pid):
            raise DesignDecisionRefused(
                f"design v{version:03d}: a {held.get('action')} by {held.get('who')} "
                "is in progress; wait for it and reload"
            )

    def _read_claim(self, migration_id: str, version: int) -> dict | None:
        text = self.workspace.read_design_file(migration_id, version, "claim")
        if text is None:
            return None
        try:
            held = json.loads(text)
        except ValueError:
            return {}
        return held if isinstance(held, dict) else {}

    def _release_decision(self, migration_id: str, version: int, token: str) -> None:
        with self.workspace.lock_guard(migration_id):
            held = self._read_claim(migration_id, version)
            if held is not None and held.get("token") == token:
                self.workspace.remove_design_claim(migration_id, version)

    def _recover_rerun(self, migration_id: str, state: DesignState) -> None:
        """After a stale claim: a design version that already revises this one means the
        re-run froze its successor but died before recording the decision. Record it now."""
        if state.decision is not None:
            return
        version = state.record.design_version
        for successor in self.workspace.list_design_versions(migration_id):
            if successor <= version:
                continue
            record = designs.load(self.workspace, migration_id, successor)
            if record.revises == version:
                self._decide(
                    DesignDecision(
                        design_version=version,
                        action="rerun",
                        who="recovered",
                        decided_at=datetime.now(UTC),
                        rerun_design_version=successor,
                    ),
                    migration_id,
                )
                return

    def _decide(self, decision: DesignDecision, migration_id: str) -> DesignDecision:
        try:
            self.workspace.write_design_file(
                migration_id, decision.design_version, "decision", decision.to_json()
            )
        except FileExistsError:
            raise DesignDecisionRefused(
                f"design v{decision.design_version:03d} was decided meanwhile; reload"
            ) from None
        return decision

    def start_design_silver(self, migration_id: str, objective_version: int | None = None) -> Job:
        """`design_silver` as a detached job; raises JobRunning while the migration has a job
        running, and DesignFailed now, not in the job, without a confirmed objective."""
        try:
            objective = self.get_objective(migration_id, objective_version)
        except ObjectiveNotFound as exc:
            raise DesignFailed(f"design needs a confirmed objective: {exc}") from None
        # pinned now: an objective confirmed while the job waits must not change its input
        params = {"migration_id": migration_id, "objective_version": objective.objective_version}
        return self.start_job(migration_id, "design_silver", params)

    def get_design(self, migration_id: str, version: int | None = None) -> DesignVersion:
        """A frozen design version; the latest when `version` is None."""
        self._require(migration_id)
        return designs.load(self.workspace, migration_id, version)

    def list_designs(self, migration_id: str) -> list[DesignVersion]:
        self._require(migration_id)
        return [
            designs.load(self.workspace, migration_id, v)
            for v in self.workspace.list_design_versions(migration_id)
        ]

    def _llm(self, migration_id: str) -> LLMClient:
        transports = self._transports
        if transports is None:  # an injected mapping, even an empty one, is never replaced
            secrets_ = self.settings.secrets
            transports = default_transports(
                secrets_.anthropic_api_key.get_secret_value()
                if secrets_.anthropic_api_key
                else None,
                secrets_.openai_api_key.get_secret_value() if secrets_.openai_api_key else None,
            )
        return LLMClient(
            self.settings.config,
            workspace=self.workspace,
            migration_id=migration_id,
            transports=transports,
        )

    # --- jobs ---------------------------------------------------------------------------------

    def start_job(self, migration_id: str, kind: JobKind, params: dict[str, Any]) -> Job:
        """Start a long stage as a detached job of the migration (ADR-0013): one at a time,
        so this raises JobRunning while another job of the migration is alive."""
        self._require(migration_id)
        return jobs.start(self, migration_id, kind, params)

    def get_job(self, migration_id: str, job_id: str) -> Job:
        """A job's status. A job whose process died is reported failed ("process died")."""
        self._require(migration_id)
        return jobs.load(self.workspace, migration_id, job_id)

    def list_jobs(self, migration_id: str) -> list[Job]:
        """The migration's jobs, newest first."""
        self._require(migration_id)
        return jobs.list_jobs(self.workspace, migration_id)

    def active_job(self, migration_id: str) -> Job | None:
        """The migration's running job, if any: one job per migration."""
        self._require(migration_id)
        return jobs.active(self.workspace, migration_id)

    def wait_job(
        self, migration_id: str, job_id: str, *, poll: float = 0.5, timeout: float | None = None
    ) -> Job:
        """Block until the job has ended; TimeoutError after `timeout` seconds."""
        self._require(migration_id)
        return jobs.wait(self.workspace, migration_id, job_id, poll=poll, timeout=timeout)

    def job_log(self, migration_id: str, job_id: str) -> str:
        """The job's log: its status lines and the runner's output."""
        self.get_job(migration_id, job_id)
        return self.workspace.read_job_log(migration_id, job_id)

    def job_events(self, migration_id: str, job_id: str) -> list[dict]:
        """The job's progress events (dma.progress), in order: stages started, finished and
        failed, repair attempts, LLM calls and warnings. A job from before them has none."""
        self.get_job(migration_id, job_id)
        return self.workspace.read_job_events(migration_id, job_id)

    def run_job(self, migration_id: str, job_id: str) -> Job:
        """Run a queued job in this process: what the detached runner does."""
        self._require(migration_id)
        return jobs.run(self, migration_id, job_id)

    # --- gold design (L3) -----------------------------------------------------------------------

    def design_gold(self, migration_id: str, design_version: int | None = None) -> GoldDesign:
        """L3 on a design version L3 and L4 may run on (the latest by default): one to three
        gold tables for the confirmed questions, written once as `designs/v<NNN>.gold.json`.
        Tables that fail the gold validator after two repairs are rejected; silver goes on
        without them. A version with gold returns it. Raises DesignNotReady like `map_design`."""
        state = self.require_ready_design(migration_id, design_version)
        record = state.record
        if state.gold is not None:
            return state.gold
        objective = self.get_objective(migration_id, record.objective_ref)
        assert state.checks is not None  # a ready design has been checked
        basis = design_validation.join_basis(record.design, state.checks)
        inputs = [
            record.generation.batch_id,
            f"design:v{record.design_version:03d}",
            f"objective:v{record.objective_ref:03d}",
        ]
        progress.started(progress.GOLD, f"designing gold for design v{record.design_version:03d}")
        try:
            result = design_gold(
                self._llm(migration_id),
                objective=objective,
                entities=record.design.entities,
                unique_on_sample=set(basis),
                inputs=inputs,
            )
        except (LLMError, *PROVIDER_ERRORS) as exc:
            raise GoldDesignFailed(f"gold design (L3) failed: {exc}") from exc
        gold = GoldDesign(
            design_version=record.design_version,
            objective_ref=record.objective_ref,
            gold=result.gold,
            rejected_gold=result.rejected,
            unanswered_questions=result.unanswered,
            join_basis=basis,
            generation=result.generation,
            created_at=datetime.now(UTC),
        )
        progress.finished(
            progress.GOLD,
            f"{len(gold.gold)} table(s), {len(gold.rejected_gold)} rejected, "
            f"{len(gold.unanswered_questions)} question(s) unanswered",
        )
        try:
            self.workspace.write_design_file(
                migration_id, record.design_version, "gold", gold.to_json()
            )
        except FileExistsError:  # designed meanwhile: the first one stands
            stored = design_validation.load_gold(
                self.workspace, migration_id, record.design_version
            )
            assert stored is not None
            return stored
        return gold

    def start_design_gold(self, migration_id: str, design_version: int | None = None) -> Job:
        """`design_gold` as a detached job; DesignNotReady now, not in the job."""
        state = self.require_ready_design(migration_id, design_version)
        params = {"migration_id": migration_id, "design_version": state.record.design_version}
        return self.start_job(migration_id, "design_gold", params)

    # --- mappings (L4) --------------------------------------------------------------------------

    def map_design(self, migration_id: str, design_version: int | None = None) -> MigrationSpec:
        """L4 on a design version L3 and L4 may run on (the latest by default): one call per
        entity, in parallel, results in entity order. The mappings, rules generated from the
        design and the source dispositions are saved as the next spec version, a draft whose
        design carries the data-check validation and L3's gold, when it has run. Raises
        DesignNotReady for a design whose checks have not run, failed with no decision, or that
        was abandoned or re-designed."""
        state = self.require_ready_design(migration_id, design_version)
        record = state.record
        batch_id = record.generation.batch_id
        base = self._spec_writable(migration_id)  # fail before the LLM calls, re-checked after
        contract, profile = self._pinned_inputs(migration_id, state)
        client = self._llm(migration_id)
        inputs = [
            batch_id,
            profile.profile_id,
            f"design:v{record.design_version:03d}",
            f"objective:v{record.objective_ref:03d}",
        ]
        progress.started(
            progress.MAPPING, f"one L4 call per entity: {len(record.design.entities)} entities"
        )
        try:
            results = client.parallel_map(
                lambda entity: map_entity(
                    client, entity=entity, profile=profile, fields=contract.fields, inputs=inputs
                ),
                record.design.entities,
            )
        except (LLMError, *PROVIDER_ERRORS) as exc:
            raise MappingFailed(f"mapping (L4) failed: {exc}") from exc
        migration = self.get_migration(migration_id)
        spec = agent_spec.build_spec(
            spec_version=(base or 0) + 1,
            parent_version=base,
            source=Source(
                source_id=migration.source_id,
                record_format="jsonl",
                contract_id=batch_id,
                schema_fingerprint=contract.schema_fingerprint,
            ),
            objective_ref=record.objective_ref,
            design=TargetDesign.model_validate(
                {**record.design.model_dump(), **_design_update(state)}
            ),
            results=results,
            dispositions=record.source_dispositions,
            fields=contract.fields,
        )
        blocked = sum(m.review.status == "blocked" for m in spec.mappings)
        progress.finished(
            progress.MAPPING, f"{len(spec.mappings)} mappings proposed, {blocked} blocked"
        )
        progress.started(progress.VALIDATION, "generating and compiling the package")
        problems = agent_spec.package_findings(spec, contract.spark_schema)
        if problems:
            raise MappingFailed(
                "the package generated from the agent spec does not compile:\n"
                + "\n".join(f"  - {p}" for p in problems)
            )
        progress.finished(progress.VALIDATION, "the package compiles")
        assert state.checks is not None  # a ready design has been checked
        spec = self._gather_evidence(
            migration_id, record, spec, contract, profile, client, state.checks.provenance
        )
        progress.started(progress.SCORING, "scoring evidence and routing each mapping")
        spec = routing.assess(
            spec,
            self.get_objective(migration_id, record.objective_ref),
            self.settings.config.review_mode,
            self.settings.config.scoring,
            contract.fields,
        )
        statuses = Counter(m.review.status for m in spec.mappings)
        progress.finished(
            progress.SCORING,
            ", ".join(f"{n} {status.replace('_', ' ')}" for status, n in sorted(statuses.items())),
        )
        with self.workspace.lock_guard(migration_id):  # held only for the check and the write
            if self._spec_writable(migration_id) != base:
                raise SpecConflict(
                    "another spec version was written while this design was being mapped; "
                    "map it again on the latest version"
                )
            self.workspace.write_spec(migration_id, spec.spec_version, spec.to_json())
        return spec

    def _spec_writable(self, migration_id: str) -> int | None:
        """The latest spec version (None for none), when a new version may follow it: never
        while it has review actions no version has saved, which a new version would strand."""
        specs = self.list_specs(migration_id)
        if not specs:
            return None
        latest = specs[-1]
        unsaved = review.pending(
            latest, self.list_approvals(migration_id), review.committed_ids(specs)
        )
        if unsaved:
            raise SpecConflict(
                f"spec v{latest.spec_version:03d} has {len(unsaved)} review action(s) not saved "
                "yet: Save review (or decide them) before a new spec version is written"
            )
        return latest.spec_version

    def _gather_evidence(
        self,
        migration_id: str,
        record: DesignVersion,
        spec: MigrationSpec,
        contract: SourceContract,
        profile: Profile,
        client: LLMClient,
        recorded: ValidationProvenance,
    ) -> MigrationSpec:
        """Every mapping that could run, executed on the validation sample (one Spark
        subprocess, with its competing candidates) and judged by L5 from seeded pairs; the
        spec with each one's evidence and its provenance. The sample is re-drawn exactly as the
        design's data checks recorded it (their seed, size and edge-case cap) and must match
        their digest; one that does not, or a job that fails, leaves the execution signals not
        assessed, with why, and L5 is never asked about a mapping without pairs."""
        scoring = self.settings.config.scoring
        runnable = [m for m in spec.mappings if agent_spec.proposes_coverage(m)]
        raws, edges = self._validation_sample(migration_id, record, profile, recorded)
        digest = design_validation.sample_digest(raws)
        provenance = EvidenceProvenance(
            profile_id=profile.profile_id,
            seed=recorded.seed,
            design_sample_size=recorded.design_sample_size,
            max_edge_cases=recorded.max_edge_cases,
            sample_sha256=recorded.sample_sha256,
            sample_records=len(raws),
            edge_cases=len(edges),
            scoring_sha256=scoring.fingerprint(),
            verification_prompt=VERIFICATION_PROMPT,
            algorithms=dict(EVIDENCE_ALGORITHMS),
        )
        spec = spec.model_copy(update={"evidence_provenance": provenance})
        if not runnable:
            for skipped in (progress.SAMPLE, progress.VERIFICATION):
                progress.event("stage_finished", "skipped: no mapping could run", stage=skipped)
            return MigrationSpec.from_json(spec.to_json())
        searched = {
            m.mapping_id: evidence.candidates(spec, m, contract.fields, scoring) for m in runnable
        }
        requests = [
            {
                "mapping_id": m.mapping_id,
                "candidates": searched[m.mapping_id][0],
                "seed": f"{recorded.seed}:{m.mapping_id}",
            }
            for m in runnable
        ]
        measured: dict[str, Any] | None
        not_run = ""
        progress.started(
            progress.SAMPLE, f"{len(runnable)} mappings on {len(raws):,} sample records"
        )
        if digest != recorded.sample_sha256:
            measured, not_run = (
                None,
                (
                    f"the validation sample re-drawn now (sha256 {digest[:12]}) is not the one the "
                    f"design's data checks measured ({recorded.sample_sha256[:12]})"
                ),
            )
        else:
            try:
                measured = evidence.run_sample_execute(
                    raws, edges, contract.spark_schema, spec, requests, scoring
                )
            except evidence.SampleExecuteFailed as exc:
                measured, not_run = None, str(exc)
        if measured is None:
            progress.warn(f"sample execution did not run: {not_run}", stage=progress.SAMPLE)
            progress.finished(progress.SAMPLE, "not run: execution signals not assessed")
        else:
            progress.finished(progress.SAMPLE, f"{len(measured)} mappings measured")
        pairs = {
            m.mapping_id: evidence.select_pairs(
                (measured or {}).get(m.mapping_id, {}).get("groups", []),
                scoring,
                seed=f"{recorded.seed}:{m.mapping_id}",
            )
            for m in runnable
        }
        verified: dict[str, Any] = {}
        unverified: dict[str, str] = {}
        if measured is None:
            unverified = {
                m.mapping_id: f"sample execution did not run: {not_run}" for m in runnable
            }
            progress.event(
                "stage_finished",
                "skipped: sample execution did not run",
                stage=progress.VERIFICATION,
            )
        else:
            inputs = [
                record.generation.batch_id,
                profile.profile_id,
                f"design:v{record.design_version:03d}",
                f"sample:{digest}",
            ]
            by_entity: dict[str, list[ToVerify]] = {}
            for m in runnable:
                if not pairs[m.mapping_id]:
                    unverified[m.mapping_id] = "no pairs from sample execution to judge"
                    continue
                entity, column = evidence.entity_and_column(spec, m)
                by_entity.setdefault(entity.name, []).append(
                    ToVerify(
                        m, column, evidence.profile_lines(spec, m, profile), pairs[m.mapping_id]
                    )
                )
            entities = {e.name: e for e in spec.design.entities}
            progress.started(
                progress.VERIFICATION,
                f"one L5 call per entity: {len(by_entity)} entities, "
                f"{sum(len(v) for v in by_entity.values())} mappings",
            )
            results = client.parallel_map(
                lambda item: verify_entity(
                    client, entity=entities[item[0]], items=item[1], inputs=inputs
                ),
                list(by_entity.items()),
            )
            for result in results:
                verified.update(result.verified)
                unverified.update(result.missing)
            progress.finished(
                progress.VERIFICATION,
                f"{len(verified)} verified, {len(unverified)} not verified",
            )
        embedded = frozenset(p.path for p in profile.paths if p.embedded is not None)
        accepted = self._accepted_raw(migration_id, record.design_version)
        mappings = []
        for m in spec.mappings:
            if m not in runnable:
                mappings.append(m)
                continue
            found, why = searched[m.mapping_id]
            gathered = evidence.mapping_evidence(
                spec,
                m,
                measured=None if measured is None else measured.get(m.mapping_id),
                not_run=not_run or "the job returned nothing for it",
                candidates_why=why,
                verification=verified.get(m.mapping_id),
                unverified=unverified.get(m.mapping_id, ""),
                pairs=pairs[m.mapping_id],
                scoring=scoring,
                embedded=embedded,
                accepted=accepted.get(m.target),
            )
            mappings.append(m.model_copy(update={"evidence": gathered}))
        return MigrationSpec.from_json(
            spec.model_copy(update={"mappings": tuple(mappings)}).to_json()
        )

    def _accepted_raw(self, migration_id: str, design_version: int) -> dict[str, str]:
        """`entity.column` -> "reason (who)" for each column the design decision accepted
        with its source representation (ADR-0025)."""
        decision = design_validation.load_decision(self.workspace, migration_id, design_version)
        if decision is None:
            return {}
        return {
            f"{a.entity}.{a.column}": f"{a.reason} ({decision.who})" for a in decision.accept_raw
        }

    def _validation_sample(
        self,
        migration_id: str,
        record: DesignVersion,
        profile: Profile,
        recorded: ValidationProvenance | None = None,
    ) -> tuple[list[str], list[int]]:
        """The design version's validation sample and the positions of its edge cases: drawn
        with the design's profile seed and size and the current edge-case cap for its data
        checks, and re-drawn exactly as those checks `recorded` it afterwards."""
        key_paths, value_paths = design_validation.key_and_value_paths(record.design)
        edges: list[int] = []
        size, seed, cap = profile.sample_size, profile.seed, profiler.VALIDATION_EDGE_CASES
        if recorded is not None:
            size, seed, cap = (
                recorded.design_sample_size,
                recorded.seed,
                recorded.max_edge_cases,
            )
        raws, _ = profiler.validation_sample(
            lambda: self.workspace.iter_parseable_raws(migration_id, record.generation.batch_id),
            size,
            seed,
            key_paths,
            value_paths,
            cap,
            positions=edges,
        )
        return raws, edges

    def _pinned_inputs(
        self, migration_id: str, state: DesignState
    ) -> tuple[SourceContract, Profile]:
        """The contract and profile a ready design was made and checked from: its own profile
        (`generation.profile_id`), never one the current sampling config would build, and its
        batch's contract only while it still has the fingerprint the design was frozen on."""
        record = state.record
        v = f"design v{record.design_version:03d}"
        contract = self.get_contract(migration_id, record.generation.batch_id)
        if contract.schema_fingerprint != record.schema_fingerprint:
            raise MappingFailed(
                f"{v} was designed on schema {record.schema_fingerprint}, but batch "
                f"{record.generation.batch_id} now has {contract.schema_fingerprint}"
            )
        try:
            profile = self._design_profile(migration_id, record)
        except design_validation.SampleExecuteFailed as exc:
            raise MappingFailed(str(exc)) from exc
        checks = state.checks
        if checks is not None and (
            checks.provenance.profile_id != profile.profile_id
            or checks.provenance.schema_fingerprint != record.schema_fingerprint
        ):
            raise MappingFailed(
                f"{v}'s data checks ran on profile {checks.provenance.profile_id} and schema "
                f"{checks.provenance.schema_fingerprint}, not the design's own"
            )
        return contract, profile

    def start_map_design(self, migration_id: str, design_version: int | None = None) -> Job:
        """`map_design` as a detached job; DesignNotReady now, not in the job."""
        state = self.require_ready_design(migration_id, design_version)
        params = {"migration_id": migration_id, "design_version": state.record.design_version}
        return self.start_job(migration_id, "map_design", params)

    # --- review (T22, ADR-0017) --------------------------------------------------------------

    def list_approvals(self, migration_id: str) -> list[ApprovalEntry]:
        """The approvals log; ApprovalsLogDamaged when it is damaged beyond a crash's last
        half line, or holds an entry that is not a review action."""
        self._require(migration_id)
        try:
            return [
                ApprovalEntry.model_validate(r) for r in self.workspace.read_approvals(migration_id)
            ]
        except (ApprovalsLogCorrupt, ValueError) as exc:
            raise ApprovalsLogDamaged(f"the approvals log is damaged: {exc}") from None

    def review_state(self, migration_id: str) -> review.ReviewState:
        """The latest spec version, its pending review actions, the preview they give, the
        review queue and why final approval would be refused now. The versions and the log
        are read together under the migration's guard, so they are one consistent snapshot;
        the slower checks run after it is released."""
        with self.workspace.lock_guard(migration_id):
            spec, unsaved, preview = self._pending_review(migration_id)
        objective = self._spec_objective(migration_id, spec)
        return review.ReviewState(
            spec=spec,
            pending=unsaved,
            preview=preview,
            queue=tuple(routing.review_queue(preview, objective, self.settings.config.scoring)),
            final_approval_findings=tuple(self._final_findings(migration_id, spec, unsaved)),
        )

    def _pending_review(
        self, migration_id: str
    ) -> tuple[MigrationSpec, tuple[ApprovalEntry, ...], MigrationSpec]:
        """The latest spec version, its pending review actions and the preview they give."""
        specs = self.list_specs(migration_id)
        if not specs:
            raise SpecNotFound(f"migration {migration_id!r} has no spec yet")
        spec = specs[-1]
        unsaved = review.pending(
            spec, self.list_approvals(migration_id), review.committed_ids(specs)
        )
        return spec, unsaved, spec.model_copy(update={"mappings": review.apply(spec, unsaved)})

    @staticmethod
    def _require_revision(
        spec: MigrationSpec,
        unsaved: Sequence[ApprovalEntry],
        expected: str,
        *,
        whole: bool,
    ) -> None:
        """Refuse an operation on a review state the reviewer did not see: another spec
        version, or (for operations on the whole review: approving every provisional mapping,
        Save review, final approval) other pending actions."""
        try:
            version, count = review.parse_revision(expected)
        except ValueError as exc:
            raise ReviewRefused(str(exc)) from None
        current = review.revision(spec, unsaved)
        if version != spec.spec_version or (whole and count != len(unsaved)):
            raise ReviewRefused(
                f"stale review: it was made on revision {expected}, but the spec is now at "
                f"revision {current}; reload the review and decide again"
            )

    def approve_mappings(
        self,
        migration_id: str,
        mapping_ids: Sequence[str],
        *,
        who: str,
        expected: str,
        note: str | None = None,
    ) -> ApprovalEntry:
        """Record approval of mappings of the latest spec version, as of the review
        revision `expected`; Save review commits it. Mappings whose target quality is flagged
        (issues or not assessed, ADR-0025) are skipped and named in the entry's note: they
        need accept_representation, with a justification. Refused when every one is."""
        with self.workspace.lock_guard(migration_id):
            _, _, preview = self._pending_review(migration_id)
        by_id = {m.mapping_id: m for m in preview.mappings}
        skipped = [i for i in mapping_ids if i in by_id and review.flagged(by_id[i])]
        kept = [i for i in mapping_ids if i not in skipped]
        if skipped and not kept:
            raise ReviewRefused(
                f"{len(skipped)} mapping(s) have target quality that is not clean "
                f"({', '.join(skipped)}): approve them with accept_representation and a "
                "justification"
            )
        if skipped:
            said = (
                f"skipped {len(skipped)} with target quality not clean "
                f"({', '.join(skipped)}): they need accept_representation"
            )
            note = f"{note}; {said}" if note else said
        return self._record_action(migration_id, "approve", kept, who, note, expected)

    def accept_representation(
        self,
        migration_id: str,
        mapping_ids: Sequence[str],
        *,
        who: str,
        justification: str,
        expected: str,
    ) -> ApprovalEntry:
        """Approve the named mappings despite their target quality, with the reviewer's
        justification, recorded in the approvals log like any action (ADR-0025). Only the
        mappings named: never all."""
        if not justification.strip():
            raise ReviewRefused("accepting target-quality findings needs a justification")
        return self._record_action(
            migration_id, "accept_representation", mapping_ids, who, justification, expected
        )

    def reject_mappings(
        self,
        migration_id: str,
        mapping_ids: Sequence[str],
        *,
        who: str,
        expected: str,
        note: str | None = None,
    ) -> ApprovalEntry:
        """Record rejection of mappings: once saved, they never run and their columns are
        null."""
        return self._record_action(migration_id, "reject", mapping_ids, who, note, expected)

    def approve_all_provisional(
        self, migration_id: str, *, who: str, expected: str, note: str | None = None
    ) -> ApprovalEntry:
        """Record approval of every mapping provisionally accepted in the pending preview the
        reviewer saw (revision `expected`, pending actions included)."""
        with self.workspace.lock_guard(migration_id):
            spec, unsaved, preview = self._pending_review(migration_id)
            self._require_revision(spec, unsaved, expected, whole=True)
            ids = [
                m.mapping_id
                for m in preview.mappings
                if m.review.status == "provisionally_accepted" and m.invalid is None
            ]
            if not ids:
                raise ReviewRefused(
                    f"spec v{spec.spec_version:03d} has no provisionally accepted mapping "
                    "left to approve"
                )
            return self._record_action_guarded(
                migration_id, "approve_all_provisional", ids, who, note
            )

    def _record_action(
        self,
        migration_id: str,
        action: ReviewAction,
        mapping_ids: Sequence[str],
        who: str,
        note: str | None,
        expected: str,
    ) -> ApprovalEntry:
        """Log one review action on the latest spec version. Under the migration's guard, so
        a Save review or final approval never writes a version between the check and the
        append (an action logged on a superseded version would never be committed)."""
        with self.workspace.lock_guard(migration_id):
            spec, unsaved, _ = self._pending_review(migration_id)
            self._require_revision(spec, unsaved, expected, whole=False)
            return self._record_action_guarded(migration_id, action, mapping_ids, who, note)

    def _record_action_guarded(
        self,
        migration_id: str,
        action: ReviewAction,
        mapping_ids: Sequence[str],
        who: str,
        note: str | None,
    ) -> ApprovalEntry:
        spec = self.get_spec(migration_id)
        if spec.status == "approved":
            raise ReviewRefused(
                f"spec v{spec.spec_version:03d} is approved; review actions apply to a draft"
            )
        if not mapping_ids:
            raise ReviewRefused("name at least one mapping")
        if len(set(mapping_ids)) != len(mapping_ids):
            raise ReviewRefused("name each mapping once")
        by_id = {m.mapping_id: m for m in spec.mappings}
        unknown = [i for i in mapping_ids if i not in by_id]
        if unknown:
            raise ReviewRefused(
                f"spec v{spec.spec_version:03d} has no mapping {', '.join(unknown)}"
            )
        if action != "reject":
            blocked = [i for i in mapping_ids if by_id[i].invalid is not None]
            if blocked:
                raise ReviewRefused(
                    f"{', '.join(blocked)} is blocked by spec validity and cannot be approved, "
                    "whatever its review status; reject it, or fix it in an edited mapping"
                )
        return self._log_approval(migration_id, spec, action, tuple(mapping_ids), who, note)

    def _log_approval(
        self,
        migration_id: str,
        spec: MigrationSpec,
        action: ReviewAction,
        mapping_ids: tuple[str, ...],
        who: str,
        note: str | None,
    ) -> ApprovalEntry:
        def make(n: int) -> dict:
            return ApprovalEntry(
                approval_id=f"a-{n:04d}",
                spec_version=spec.spec_version,
                action=action,
                mapping_ids=mapping_ids,
                who=who,
                note=(note or "").strip() or None,
                at=datetime.now(UTC),
            ).model_dump(mode="json")

        return ApprovalEntry.model_validate(self.workspace.append_approval(migration_id, make))

    def save_review(self, migration_id: str, *, who: str, expected: str) -> MigrationSpec:
        """Commit the pending review actions the reviewer saw (revision `expected`) as one new
        spec version (`in_review`) whose change log lists their approval ids and who saved
        them. Refused when nothing is pending or the review moved on."""
        with self.workspace.lock_guard(migration_id):
            spec, unsaved, _ = self._pending_review(migration_id)
            self._require_revision(spec, unsaved, expected, whole=True)
            if not unsaved:
                raise ReviewRefused(
                    f"nothing to save: spec v{spec.spec_version:03d} has no pending review action"
                )
            contract = self.get_contract(migration_id, spec.source.contract_id)
            saved = review.saved_version(
                spec,
                unsaved,
                contract.fields,
                self._next_spec_version(migration_id),
                who=who,
                base=review.mapped_design(self.list_specs(migration_id), spec),
            )
            self.workspace.write_spec(migration_id, saved.spec_version, saved.to_json())
            return saved

    def approve_spec(
        self, migration_id: str, *, who: str, expected: str, note: str | None = None
    ) -> MigrationSpec:
        """Final approval of the latest spec version, as the reviewer saw it (revision
        `expected`): its own approvals-log entry, then the `approved` version. Refused
        (ReviewRefused, every reason) while a review action is unsaved, a mapping needs
        review, a required column has no executable mapping, or the spec fails validation.

        Idempotent and crash-safe: asked again for a version already approved, it returns
        that approval; a final-approval entry a crash left without its version is completed,
        never logged twice."""
        with self.workspace.lock_guard(migration_id):
            spec, unsaved, _ = self._pending_review(migration_id)
            version, _ = self._parse(expected)
            if spec.status == "approved" and spec.parent_version == version:
                return spec  # already done: a retry, or a second click
            self._require_revision(spec, unsaved, expected, whole=True)
            orphan = self._uncommitted_final_approval(migration_id, spec)
            if orphan is None:
                findings = self._final_findings(migration_id, spec, unsaved)
                if findings:
                    raise ReviewRefused(
                        "final approval refused:\n" + "\n".join(f"  - {f}" for f in findings)
                    )
                orphan = self._log_approval(migration_id, spec, "final_approval", (), who, note)
            approved = review.approved_version(spec, orphan, self._next_spec_version(migration_id))
            self.workspace.write_spec(migration_id, approved.spec_version, approved.to_json())
            return approved

    @staticmethod
    def _parse(expected: str) -> tuple[int, int]:
        try:
            return review.parse_revision(expected)
        except ValueError as exc:
            raise ReviewRefused(str(exc)) from None

    def _uncommitted_final_approval(
        self, migration_id: str, spec: MigrationSpec
    ) -> ApprovalEntry | None:
        """A final approval logged on `spec` whose approved version was never written (the
        process stopped between the two): it was granted, so it is completed, not redone."""
        committed = review.committed_ids(self.list_specs(migration_id))
        for entry in reversed(self.list_approvals(migration_id)):
            if (
                entry.action == "final_approval"
                and entry.spec_version == spec.spec_version
                and entry.approval_id not in committed
            ):
                return entry
        return None

    def deferred_checks(
        self, migration_id: str, spec: MigrationSpec | None = None
    ) -> tuple[DeferredCheck, ...]:
        """The design checks left to mapping time, with their status against `spec` (the
        latest version by default): open, resolved by parse evidence, or unresolved, and who
        acknowledged an unresolved one (ADR-0025)."""
        spec = spec if spec is not None else self.get_spec(migration_id)
        version = spec.design.design_version
        return deferred.deferred_checks(
            spec,
            design_validation.load_checks(self.workspace, migration_id, version),
            self._accepted_raw(migration_id, version),
            self.settings.config.scoring,
        )

    def _final_findings(
        self, migration_id: str, spec: MigrationSpec, unsaved: Sequence[ApprovalEntry]
    ) -> list[str]:
        """Every reason final approval is refused: the review's own preconditions (in the
        configured review mode), then validation (readiness on the pinned batch as if
        approved, and a compiling package). A check that cannot run is itself a reason."""
        findings = review.approval_findings(spec, unsaved, self.settings.config.review_mode)
        findings += deferred.deferred_findings(self.deferred_checks(migration_id, spec))
        try:
            approved = MigrationSpec.model_validate({**spec.model_dump(), "status": "approved"})
            migration = self.get_migration(migration_id)
            batch = batches.load(self.workspace, migration_id, spec.source.contract_id)
            contract = batches.load_contract(self.workspace, migration_id, batch.batch_id)
        except (ServiceError, ValueError) as exc:
            return [*findings, f"the spec cannot be validated against its batch: {exc}"]
        try:
            findings += readiness_findings(
                approved, batch=batch, contract=contract, source_id=migration.source_id
            )
        except Exception as exc:  # a validation error is a finding, never a crash
            findings.append(f"readiness could not be checked: {type(exc).__name__}: {exc}")
        try:
            findings += [
                f"the generated package does not compile: {p}"
                for p in agent_spec.package_findings(approved, contract.spark_schema)
            ]
        except Exception as exc:
            findings.append(f"the package could not be generated: {type(exc).__name__}: {exc}")
        return list(dict.fromkeys(findings))

    def _spec_objective(self, migration_id: str, spec: MigrationSpec) -> MigrationObjective | None:
        if spec.objective_ref is None:
            return None
        return self.get_objective(migration_id, spec.objective_ref)

    def _next_spec_version(self, migration_id: str) -> int:
        versions = self.workspace.list_spec_versions(migration_id)
        return (versions[-1] + 1) if versions else 1

    # --- specs ----------------------------------------------------------------------------------

    def list_specs(self, migration_id: str) -> list[MigrationSpec]:
        self._require(migration_id)
        return [
            self.get_spec(migration_id, v) for v in self.workspace.list_spec_versions(migration_id)
        ]

    def get_spec(self, migration_id: str, version: int | None = None) -> MigrationSpec:
        """A spec version of the migration; the latest when `version` is None."""
        self._require(migration_id)
        versions = self.workspace.list_spec_versions(migration_id)
        if version is None and versions:
            version = versions[-1]
        if version not in versions:
            raise SpecNotFound(f"migration {migration_id!r} has no spec version {version}")
        assert version is not None
        return MigrationSpec.from_json(self.workspace.read_spec(migration_id, version))

    def approved_spec(self, migration_id: str) -> MigrationSpec | None:
        """The latest spec version with final approval, or None."""
        approved = [s for s in self.list_specs(migration_id) if s.status == "approved"]
        return approved[-1] if approved else None

    def use_dev_spec(self, migration_id: str, batch_id: str) -> MigrationSpec:
        """Save the hand-written development spec as the migration's next spec version, pinned
        to `batch_id`'s source contract (its source id, contract id and fingerprint). For a
        migration without agent specs only: it comes approved, so it would otherwise bypass
        the agent review workflow."""
        migration = self.get_migration(migration_id)
        contract = batches.load_contract(self.workspace, migration_id, batch_id)
        path = self.settings.config.dev_spec
        try:
            spec = MigrationSpec.from_json(path.read_bytes())
        except (OSError, ValueError) as exc:
            raise InvalidSpec(f"cannot use the development spec {path}: {exc}") from None
        with self.workspace.lock_guard(migration_id):
            specs = self.list_specs(migration_id)
            if any(s.origin == "agent" for s in specs):
                raise SpecConflict(
                    "this migration's specs come from the agent and go through its review; "
                    "the hand-written development spec is for migrations without one"
                )
            latest = specs[-1].spec_version if specs else None
            spec = spec.model_copy(
                update={
                    "spec_version": (latest or 0) + 1,
                    "parent_version": latest,
                    "source": Source(
                        source_id=migration.source_id,
                        record_format="jsonl",
                        contract_id=batch_id,
                        schema_fingerprint=contract.schema_fingerprint,
                    ),
                }
            )
            spec = MigrationSpec.model_validate(spec.model_dump())  # re-run the model checks
            self.workspace.write_spec(migration_id, spec.spec_version, spec.to_json())
        return spec

    def evaluation_results(self) -> list[EvaluationResults]:
        """The canonical evaluation results last published for each benchmark profile
        (`dma eval run`)."""
        return latest_results(self.settings.config.eval_results)

    def evaluation_fingerprints(self) -> dict[str, str | None]:
        """What a result's `freeze_sha256` and `scoring_sha256` are compared with to call it
        stale: the configured suite's freeze record and the scoring rules, as they are now."""
        suite = self.settings.config.eval_suite
        return {
            "freeze_sha256": _sha256_of(suite / "freeze.json") if suite else None,
            "scoring_sha256": _sha256_of(Path(scoring.__file__)),
        }

    def evaluation_archive(self) -> list[tuple[str, EvaluationResults]]:
        """Earlier results kept beside the latest ones, labelled by folder."""
        return archived_results(self.settings.config.eval_results)

    @staticmethod
    def why_not_comparable(a: EvaluationResults, b: EvaluationResults) -> list[str]:
        """Why two benchmark results cannot be compared; empty when they can."""
        return list(not_comparable(a, b))

    def evaluation_failures(self, result: EvaluationResults) -> dict[str, list[str]] | None:
        """Why each failing example of `result` failed, by metric id, from its detail file in
        the data directory; None when that file is not there (it is never committed)."""
        name = result.detail
        if not name or "/" in name or "\\" in name or name.startswith("."):
            return None
        path = self.settings.config.data_dir / "eval" / "results" / name
        if not path.is_file():
            return None
        try:
            failures = json.loads(path.read_text(encoding="utf-8")).get("failures", {})
        except (OSError, ValueError):
            return None
        return {str(k): [str(x) for x in v] for k, v in failures.items()}

    def evaluation_attempts(self) -> list[Attempt]:
        """The last `dma eval run` attempt per kind and profile, failed ones included."""
        return last_attempts(self.settings.config.data_dir / "eval" / "results")

    def use_reference_spec(
        self, migration_id: str, batch_id: str, spec: MigrationSpec
    ) -> MigrationSpec:
        """Save a reference spec (`origin: reference`, approved: the benchmark's executable
        spec, ADR-0021) as the migration's next spec version, pinned to `batch_id`'s source
        contract. For a migration without agent specs only, like the development spec."""
        if spec.origin != "reference" or spec.status != "approved":
            raise InvalidSpec("a reference spec has origin reference and comes approved")
        migration = self.get_migration(migration_id)
        contract = batches.load_contract(self.workspace, migration_id, batch_id)
        with self.workspace.lock_guard(migration_id):
            specs = self.list_specs(migration_id)
            if any(s.origin == "agent" for s in specs):
                raise SpecConflict(
                    "this migration's specs come from the agent and go through its review; "
                    "a reference spec is for migrations without one"
                )
            latest = specs[-1].spec_version if specs else None
            spec = MigrationSpec.model_validate(
                spec.model_copy(
                    update={
                        "spec_version": (latest or 0) + 1,
                        "parent_version": latest,
                        "source": Source(
                            source_id=migration.source_id,
                            record_format="jsonl",
                            contract_id=batch_id,
                            schema_fingerprint=contract.schema_fingerprint,
                        ),
                    }
                ).model_dump()
            )
            self.workspace.write_spec(migration_id, spec.spec_version, spec.to_json())
        return spec

    def check_readiness(
        self, migration_id: str, batch_id: str, spec_version: int | None = None
    ) -> list[str]:
        """Every reason the spec version (latest by default) cannot run on the batch."""
        spec = self.get_spec(migration_id, spec_version)
        return self._run_inputs(migration_id, batch_id, spec).findings

    def _run_inputs(self, migration_id: str, batch_id: str, spec: MigrationSpec) -> _RunInputs:
        """What gates and shapes a run of `spec` on the batch: every reason it cannot run, the
        contract its code is generated from, the batch's own contract and its drift report.

        Every batch but the one the spec is pinned to makes a drift run (ADR-0019), even one
        with an identical schema: its parse failures and record format are assessed too. The
        spec is checked against its pinned contract, which the code is generated from and which
        is checked against its own manifest; the drift report is the one for exactly this spec
        and these two contracts, and the run is refused when the batch is incompatible."""
        migration = self.get_migration(migration_id)
        batch = batches.load(self.workspace, migration_id, batch_id)
        contract = batches.load_contract(self.workspace, migration_id, batch_id)
        baseline: SourceContract | None = None
        baseline_batch: Batch | None = None
        drift: DriftReport | None = None
        findings: list[str] = []
        pinned = spec.source.contract_id
        if pinned != batch_id:
            try:
                baseline_batch = batches.load(self.workspace, migration_id, pinned)
                baseline = batches.load_contract(self.workspace, migration_id, pinned)
            except ServiceError:  # pinned to a contract this migration does not hold
                baseline, baseline_batch = None, None
            # otherwise it is no drift run, and readiness names what is wrong with the pinning
            if baseline is not None and spec.status == "approved":
                approved = self.approved_spec(migration_id)
                latest = approved is not None and approved.spec_version == spec.spec_version
                drift = self._drift_report_for(migration_id, batch_id, spec, store=latest)
                findings += _provenance_findings(drift, spec, baseline, contract, batch_id)
                if drift.verdict == "incompatible":
                    findings += [
                        f"batch {batch_id} is incompatible with spec v{spec.spec_version}: {r}"
                        for r in drift.reasons
                    ]
        findings = (
            readiness_findings(
                spec,
                batch=batch,
                contract=contract,
                source_id=migration.source_id,
                baseline=baseline,
                baseline_batch=baseline_batch,
            )
            + findings
        )
        return _RunInputs(findings, baseline or contract, contract, drift)

    # --- runs ---------------------------------------------------------------------------------

    def run_pipeline(
        self, migration_id: str, batch_id: str, spec_version: int | None = None
    ) -> RunSummary:
        """Generate the spec version's package (latest by default), run it on the batch in a
        subprocess and record the run. Raises SpecNotReady, listing every reason, when the spec
        cannot run on the batch; a run that starts and fails is recorded with status failed.

        On a drifted batch the code is the same as on the spec's own batch; the run's config
        lists the drift report's blocked tables, and its parse schema applies the batch's
        widened types (ADR-0019)."""
        spec = self.get_spec(migration_id, spec_version)  # resolved once: gate and run agree
        inputs = self._run_inputs(migration_id, batch_id, spec)
        if inputs.findings:
            raise SpecNotReady(inputs.findings)
        drift = inputs.drift
        return runs.execute(
            self.workspace,
            self.get_migration(migration_id),
            spec,
            batches.load(self.workspace, migration_id, batch_id),
            inputs.code_contract,
            self.settings.config.table_format,
            blocked_tables=drift.blocked_tables if drift else {},
            drift_parse_schema=(
                parse_schema(inputs.code_contract, inputs.contract, drift) if drift else None
            ),
            drift_report=drift,
        )

    def get_run(self, migration_id: str, run_id: str) -> RunSummary:
        self._require_run(migration_id, run_id)
        return RunSummary.model_validate(
            self.workspace.read_run_file(migration_id, run_id, "run.json")
        )

    def get_run_drift_report(self, migration_id: str, run_id: str) -> DriftReport | None:
        """The drift report a drift run used, as its run folder kept it; None for a run that
        was no drift run, or whose kept report does not match the hash its run.json records."""
        run = self.get_run(migration_id, run_id)
        if run.drift_report_sha256 is None:
            return None
        path = self.workspace.run_dir(migration_id, run_id) / runs.DRIFT_REPORT
        try:
            data = path.read_bytes()
        except OSError:
            return None
        if hashlib.sha256(data).hexdigest() != run.drift_report_sha256:
            return None
        return DriftReport.model_validate_json(data)

    def get_report(self, migration_id: str, run_id: str) -> RunReport | None:
        """The run's report.json, or None when the pipeline failed before writing one."""
        self._require_run(migration_id, run_id)
        try:
            report = self.workspace.read_run_file(migration_id, run_id, "report.json")
            return None if report is None else RunReport.model_validate(report)
        except ValueError:  # truncated or malformed: the run's own record says what happened
            return None

    def list_generated_files(self, migration_id: str, run_id: str) -> list[str]:
        """Paths of the run's generated package, `config.yaml` included."""
        self._require_run(migration_id, run_id)
        return self.workspace.list_generated_files(migration_id, run_id)

    def read_generated_file(self, migration_id: str, run_id: str, name: str) -> str:
        self._require_run(migration_id, run_id)
        return self.workspace.read_generated_file(migration_id, run_id, name)

    def read_run_table(
        self, migration_id: str, run_id: str, table: str, *, limit: int | None = None
    ) -> pa.Table:
        """A published table of the run, read from its files (Delta log replayed, or plain
        Parquet), the first `limit` rows if given. Only tables the report lists as published."""
        folder = self._run_table_folder(migration_id, run_id, table, None)
        try:
            return tables.read_table(folder, limit=limit)
        except (tables.TableUnreadable, OSError, ValueError) as error:
            raise RunNotFound(f"run {run_id}: table {table} cannot be read: {error}") from error

    def ledger_outcomes(self, migration_id: str, run_id: str) -> list[dict[str, Any]]:
        """The disposition ledger counted by silver table and outcome: one dict per pair,
        `{"table", "outcome", "records"}`. Empty when the run wrote no ledger."""
        report = self.get_report(migration_id, run_id)
        if report is None or report.ledger is None or report.ledger.status != "written":
            return []
        folder = self.workspace.run_dir(migration_id, run_id) / "staging" / "ledger"
        try:
            ledger = tables.read_table(folder, columns=["target_table", "outcome"])
        except (tables.TableUnreadable, OSError, ValueError) as error:
            raise RunNotFound(f"run {run_id}: the ledger cannot be read: {error}") from error
        counts = ledger.group_by(["target_table", "outcome"]).aggregate([("outcome", "count")])
        return [
            {"table": r["target_table"], "outcome": r["outcome"], "records": r["outcome_count"]}
            for r in sorted(counts.to_pylist(), key=lambda r: (r["target_table"], r["outcome"]))
        ]

    def dedup_examples(
        self, migration_id: str, run_id: str, table: str, *, limit: int = 50
    ) -> list[tables.DedupPair]:
        """Rows dedup discarded from a silver table, each beside the published row that kept
        its dedup key (from the spec the run ran: the dedup keys, else the primary key; with
        no such spec, every visible column both rows hold, which can miss but never mispair)."""
        log = self._run_table_folder(migration_id, run_id, table, "dedup_log")
        try:
            discarded = tables.read_table(log, limit=limit).to_pylist()
        except (tables.TableUnreadable, OSError, ValueError) as error:
            raise RunNotFound(
                f"run {run_id}: the dedup log of {table} cannot be read: {error}"
            ) from error
        silver = self.read_run_table(migration_id, run_id, table)
        keys: tuple[str, ...] = ()
        ran = self.workspace.read_run_file(migration_id, run_id, "spec.json")
        if ran is not None:
            try:
                spec = MigrationSpec.model_validate(ran)
            except ValueError:
                spec = None
            entity = spec and next((e for e in spec.design.entities if e.name == table), None)
            if entity:
                keys = (entity.dedup.keys if entity.dedup else None) or entity.primary_key
        if not keys:  # no spec to read the key from: match on every column both rows hold
            visible = [c for c in silver.column_names if not c.startswith("_")]
            keys = tuple(c for c in visible if discarded and c in discarded[0])
        return tables.dedup_pairs(discarded, silver, keys)

    def generated_package_zip(self, migration_id: str, run_id: str) -> bytes:
        """The run's whole generated package as a zip (no bytecode caches), to download."""
        import io
        import zipfile

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for name in self.list_generated_files(migration_id, run_id):
                if "__pycache__" in name.split("/") or name.endswith(".pyc"):
                    continue
                path = self.workspace.run_dir(migration_id, run_id) / "generated" / name
                archive.write(path, f"{migration_id}-{run_id}/{name}")
        return buffer.getvalue()

    def _run_table_folder(
        self, migration_id: str, run_id: str, table: str, kind: str | None
    ) -> Path:
        report = self.get_report(migration_id, run_id)
        entry = None if report is None else report.tables.get(table)
        if entry is None or entry.status != "published":
            raise RunNotFound(f"run {run_id} published no table {table!r}")
        staging = (self.workspace.run_dir(migration_id, run_id) / "staging").resolve()
        folder = (staging / (kind or entry.layer) / table).resolve()
        if not folder.is_relative_to(staging) or not folder.is_dir():
            raise RunNotFound(f"run {run_id} holds no files for {table!r}")
        return folder

    def _require_run(self, migration_id: str, run_id: str) -> None:
        self._require(migration_id)
        if not self.workspace.run_exists(migration_id, run_id):
            raise RunNotFound(f"migration {migration_id!r} has no run {run_id!r}")

    def _require(self, migration_id: str) -> None:
        if not self.workspace.migration_exists(migration_id):
            raise MigrationNotFound(f"no migration {migration_id!r}")


def _provenance_findings(
    drift: DriftReport,
    spec: MigrationSpec,
    baseline: SourceContract,
    contract: SourceContract,
    batch_id: str,
) -> list[str]:
    """Why `drift` is not the report of exactly this spec on these two contracts."""
    expected = {
        "batch": (drift.batch_id, batch_id),
        "baseline batch": (drift.baseline_batch_id, spec.source.contract_id),
        "spec version": (drift.spec_version, spec.spec_version),
        "spec": (drift.spec_sha256, spec_sha256(spec)),
        "baseline contract": (drift.baseline_fingerprint, baseline.schema_fingerprint),
        "pinned contract": (drift.baseline_fingerprint, spec.source.schema_fingerprint),
        "batch contract": (drift.schema_fingerprint, contract.schema_fingerprint),
    }
    return [
        f"the drift report's {what} is {got}, not {want}; register the batch again"
        for what, (got, want) in expected.items()
        if got != want
    ]


class _RunInputs(NamedTuple):
    findings: list[str]  # every reason the run cannot start
    code_contract: SourceContract  # the spec's pinned contract, which the code is generated from
    contract: SourceContract  # the batch's own
    drift: DriftReport | None  # set on a drift run


def _sha256_of(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def open_service(
    config_path: Path | str = "dma.yaml",
    env_file: Path | str | None = ".env",
    transports: Mapping[str, Transport] | None = None,
) -> Service:
    return Service(load_config(config_path, env_file=env_file), transports=transports)


def _design_update(state: DesignState) -> dict:
    """What a spec's design adds to the frozen one: the data-check validation and the gold."""
    update: dict = {"validation": state.validation}
    if state.gold is not None:
        update |= {
            "gold": state.gold.gold,
            "rejected_gold": state.gold.rejected_gold,
            "unanswered_questions": state.gold.unanswered_questions,
        }
    return update


def _design_outcome(design: DesignVersion) -> str:
    """What L2 produced, for the progress log: entities, columns and repairs."""
    entities = design.design.entities
    columns = sum(len(e.columns) for e in entities)
    repairs = design.generation.repairs
    return f"design v{design.design_version:03d}: {len(entities)} entities, {columns} columns" + (
        f", after {repairs} repair(s)" if repairs else ""
    )
