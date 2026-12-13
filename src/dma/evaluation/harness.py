"""The evaluation harness (plan T25, §Evaluation, ADR-0021): the agent measured against the
frozen reference suite and a non-LLM baseline, through the service like any migration.

One evaluation makes four migrations in the workspace, named `eval <profile> ...`, and
keeps five experiments apart, because they measure different things:

1. Fixed target, structural (`fixed_target.*`, `review.*`): the source batch, an objective
   written for the evaluation, the reference design frozen in L2's place
   (`fix_target_design`), its data checks (overridden when they fail: the target is not under
   test), then L4 and L5 as in any migration. Its draft spec is scored against the reference
   mappings (path and operator names, not parameters), and so is the name baseline on the
   same contract; in assisted mode its routing gives error recall and flag precision
   (simulated, oracle review). This is not end-to-end design generation: L2 and L3 do not run.
2. Fixed target, executed (`agent_spec.*`, `golden_agent.*`): that same draft spec put
   through `AGENT_REVIEW_POLICY` (an automated approval, no human, no oracle, no reference
   chain), approved, and run on the batch. Golden records are scored on its rows. A spec that
   cannot be approved or run is reported as not executable, with why.
3. Reference pipeline (`golden.*`, `gold.*`, `drift.*`): the benchmark's executable spec
   (reference chains, declared rules) run on the source. Golden records are scored on its rows,
   every gold table against its definition recomputed from its silver, and each drift scenario
   is registered as a batch of it and its drift report checked.
4. Faults (`faults.*`): the source with the seeded faults injected into records the clean run
   loaded, run with the same spec; each injected record's outcome checked, and every record no
   fault touched compared with its clean-run rows.
5. Agent design, end to end (`design.*`, `coverage.*`, `e2e.*`; ADR-0025): L2 designs the
   silver layer itself from the source and an evaluation objective that names no reference
   decision (L2 never sees the reference design), its data checks run (a failure is recorded,
   then overridden so the rest can be measured), L4 and L5 map it, and the draft goes through
   `AGENT_REVIEW_POLICY` and runs. L3 does not run: gold is not under test. Reference columns
   are matched to the agent's by semantic identity (`scoring.correspond`): design quality
   counts the matches and their types over the reference columns the profile can fill, source
   coverage reports reads and dispositions (exclusions included), and golden records are
   scored on the agent's rows renamed to reference names, a column with no match missing
   every cell it names. Experiments 1 and 2 fix the design; this one does not.

Inputs: the suite always verifies against its freeze record, inside `run_evaluation`, whoever
calls it. Frozen inputs (`default_inputs` without overrides) must also be the frozen sample
and golden records, byte for byte. Custom inputs are allowed, labelled custom, and their
results never land in the committed results folder; nor do results whose LLM outputs are not
all from a real provider (scripted, or replayed without a recorded origin).

Execution: a reference run must publish every table with its ledger, or the evaluation fails
(the benchmark could not run: never scored). A faults run may fail or block the tables its
faults expect; any other table it does not publish leaves its records' rows missing, scored
as misses. The row-reading Spark job has a time limit. Every attempt is recorded, failed ones
included, beside the failing-example detail in the data directory.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import uuid
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path

from dma import __version__
from dma import runtime as dma_runtime
from dma.agent.mapping import PROFILE_SLICE_BUDGET, candidate_count, slice_paths
from dma.evaluation import scoring
from dma.evaluation.benchmark import (
    BenchmarkPrerequisites,
    executable_spec,
    load_prerequisites,
)
from dma.evaluation.faults import apply_drift, inject_faults
from dma.evaluation.freeze import (
    DATA_DIR_PREFIX,
    FREEZE_FILE,
    FreezeError,
    FreezeRecord,
    verify_freeze,
)
from dma.evaluation.occurrences import resolve_in_batch
from dma.evaluation.reference import (
    GoldenRecords,
    RecordOccurrence,
    ReferenceMapping,
    ReferenceSuite,
    load_golden,
    load_suite,
)
from dma.evaluation.results import (
    Attempt,
    CallOrigin,
    EvaluationResults,
    Metric,
    StageModel,
    Written,
    provenance_of,
    record_attempt,
    write_results,
)
from dma.evaluation.scoring import (
    Correspondence,
    Observed,
    ObservedRow,
    Score,
    name_baseline,
    score_design,
    score_drift,
    score_faults,
    score_gold,
    score_golden,
    score_predictions,
    score_spec,
    score_unaffected,
    simulated_review,
    source_coverage,
    translate_observed,
    without_columns,
)
from dma.evaluation.scoring import correspond as correspond_design
from dma.llm.client import LLMOutputInvalid
from dma.service import Service
from dma.service.errors import DesignInvalid, ServiceError
from dma.service.models import DriftReport, RunReport, RunSummary
from dma.service.review import flagged
from dma.spec.contract import ContractPath, ContractTypes
from dma.spec.gold import RejectedGold
from dma.spec.models import ExplodeRowSource, MigrationSpec, Source, TargetDesign
from dma.spec.objective import ObjectiveDraft
from dma.spec.paths import from_record_root

PREREQUISITES = "benchmark_prerequisites.yaml"
OVERRIDE_REASON = "fixed-target evaluation: the reference design is the target, not under test"
WHO = "evaluation"
AGENT_REVIEW_POLICY = (
    "automated-v1: every mapping validity allows is approved as L4 proposed it, every blocked "
    "mapping rejected; no edits, no human or oracle review, no reference chain substituted"
)
ROWS_TIMEOUT_SECONDS = 900
OBJECTIVE = ObjectiveDraft(
    statement=(
        "Fixed-target evaluation: describe businesses, their ratings, reviews, openness and "
        "categories by state and city."
    ),
    inferred=False,
    key_questions=(
        "How many businesses are there per state, and what is their average rating?",
        "How many businesses and reviews are there per city and state?",
        "How many open businesses are there per state?",
        "How many businesses are there per category?",
    ),
)
"""Written for the evaluation, after the reference design's gold (D8); it names no critical
field, so mandatory review condition 2 never fires in the fixed-target run."""
E2E_OBJECTIVE = OBJECTIVE.model_copy(
    update={
        "statement": (
            "End-to-end evaluation: describe businesses, their ratings, reviews, openness and "
            "categories by state and city."
        )
    }
)
"""The end-to-end experiment's objective: the same questions, no reference decision in it."""
E2E_OVERRIDE_REASON = (
    "end-to-end evaluation: failed data checks are recorded (e2e.design_checks) and overridden "
    "so the agent's design can still be mapped, run and scored"
)


class EvaluationError(RuntimeError):
    """The evaluation cannot run as asked: never a partial result."""


@dataclass(frozen=True)
class EvaluationInputs:
    suite_dir: Path
    profile: str
    source: Path
    golden: Path
    results_dir: Path
    """Where canonical results go (the committed folder)."""
    detail_dir: Path
    """The data directory's results folder: failing examples, attempts, non-canonical
    results."""
    frozen: bool = True
    """False for custom inputs (another source or golden records): never canonical."""

    @property
    def repo(self) -> Path:
        """The checkout the suite is frozen in (`<repo>/eval/<suite>`)."""
        return self.suite_dir.resolve().parents[1]

    @property
    def data_dir(self) -> Path:
        return self.detail_dir.parents[1]

    @property
    def noncanonical_dir(self) -> Path:
        return self.detail_dir / "noncanonical"


FIXTURES = Path("examples") / "fixtures"
FIXTURE_GOLDEN = Path("eval") / "fixtures" / "golden_records.yaml"


def default_inputs(
    suite_dir: Path,
    profile: str,
    data_dir: Path,
    *,
    source: Path | None = None,
    golden: Path | None = None,
    results_dir: Path,
) -> EvaluationInputs:
    """The inputs for a profile once the suite verifies against its freeze record. `fixture`:
    the committed golden records and the fixture they name. Any other profile: the frozen
    sample and the golden records in the data directory. Passing `source` or `golden` makes
    the inputs custom: allowed, but unfrozen, labelled so, and never canonical."""
    record = _verify_suite(suite_dir, profile, data_dir)
    repo = suite_dir.resolve().parents[1]
    if profile == "fixture":
        frozen_golden = repo / FIXTURE_GOLDEN
        frozen_source = repo / FIXTURES / load_golden(frozen_golden).source_file
    else:
        frozen_source = data_dir / "samples" / record.source_sample.file
        frozen_golden = data_dir / record.golden_records.path.removeprefix(DATA_DIR_PREFIX)
    return EvaluationInputs(
        suite_dir=suite_dir,
        profile=profile,
        source=source or frozen_source,
        golden=golden or frozen_golden,
        results_dir=results_dir,
        detail_dir=data_dir / "eval" / "results",
        frozen=source is None and golden is None,
    )


def _verify_suite(suite_dir: Path, profile: str, data_dir: Path) -> FreezeRecord:
    """The freeze record, once the suite, the prerequisites, the fixture's golden records and,
    for any profile but the fixture, the data directory's golden records and sample verify."""
    repo = suite_dir.resolve().parents[1]
    freeze = suite_dir / FREEZE_FILE
    also = [str(FIXTURE_GOLDEN), str((suite_dir / PREREQUISITES).resolve().relative_to(repo))]
    try:
        if profile == "fixture":
            return verify_freeze(repo, freeze, also_required=also)
        return verify_freeze(
            repo, freeze, also_required=also, data_dir=data_dir, sample_dir=data_dir / "samples"
        )
    except FreezeError as exc:
        raise EvaluationError(str(exc)) from None


@dataclass(frozen=True)
class _Checked:
    record: FreezeRecord
    freeze_sha256: str
    golden: GoldenRecords
    golden_sha256: str
    source_sha256: str


def check_inputs(inputs: EvaluationInputs) -> _Checked:
    """Verify, at the moment of use, what this evaluation will read. The suite always; for
    frozen inputs, that the source and golden records are the frozen ones, byte for byte (a
    replacement after `default_inputs` is caught here); for every input, that the source is
    the file the golden records were written for."""
    record = _verify_suite(inputs.suite_dir, inputs.profile, inputs.data_dir)
    freeze_sha = _sha256(inputs.suite_dir / FREEZE_FILE)
    for path, what in ((inputs.source, "source"), (inputs.golden, "golden records")):
        if not path.is_file():
            raise EvaluationError(f"no {what} at {path}")
    golden_sha = _sha256(inputs.golden)
    golden = load_golden(inputs.golden)
    if _sha256(inputs.golden) != golden_sha:
        raise EvaluationError(f"{inputs.golden} changed while it was read")
    source_sha = _sha256(inputs.source)
    if inputs.frozen:
        if inputs.profile == "fixture":
            want_golden = record.committed_files.get(str(FIXTURE_GOLDEN))
            if inputs.golden.resolve() != (inputs.repo / FIXTURE_GOLDEN).resolve():
                raise EvaluationError(
                    f"frozen fixture inputs read {inputs.golden}, not {FIXTURE_GOLDEN}"
                )
        else:
            want_golden = record.golden_records.sha256
            if source_sha != record.source_sample.sha256:
                raise EvaluationError(
                    f"{inputs.source} is not the frozen sample {record.source_sample.file}"
                )
        if golden_sha != want_golden:
            raise EvaluationError(f"{inputs.golden} is not the frozen golden records")
    if source_sha != golden.source_file_sha256:
        raise EvaluationError(
            f"{inputs.source} is not the file the golden records were written for "
            f"({golden.source_file}, sha256 {golden.source_file_sha256[:12]}…)"
        )
    return _Checked(record, freeze_sha, golden, golden_sha, source_sha)


@dataclass
class _Run:
    """What one evaluation collects as it goes."""

    metrics: list[Metric] = field(default_factory=list)
    failures: dict[str, list[str]] = field(default_factory=dict)
    specs: dict[str, str] = field(default_factory=dict)
    code_hashes: dict[str, str] = field(default_factory=dict)

    def add(
        self,
        metric_id: str,
        title: str,
        score: Score,
        *,
        calls: Mapping[CallOrigin, int] | None = None,
        note: str = "",
    ) -> None:
        self.metrics.append(
            Metric(
                id=metric_id,
                title=title,
                numerator=score.numerator,
                denominator=score.denominator,
                calls=dict(calls or {}),
                note=note,
            )
        )
        if score.failures:
            self.failures[metric_id] = list(score.failures)

    def not_executable(self, metric_id: str, title: str, reason: str, note: str = "") -> None:
        self.metrics.append(
            Metric(
                id=metric_id,
                title=title,
                numerator=0,
                denominator=0,
                status="not_executable",
                reason=reason,
                note=note,
            )
        )
        self.failures[metric_id] = [reason]


def run_evaluation(
    service: Service, inputs: EvaluationInputs, *, rows_timeout: float = ROWS_TIMEOUT_SECONDS
) -> Written:
    """Run every experiment and publish the results; on any failure, record the failed
    attempt and raise EvaluationError (nothing is published)."""
    started = datetime.now(UTC)
    run_id = f"{started:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"
    attempt = Attempt(
        run_id=run_id,
        profile=inputs.profile,
        kind="canonical" if inputs.frozen else "noncanonical",
        status="running",
        started_at=started,
    )
    record_attempt(attempt, inputs.detail_dir)
    try:
        written = _evaluate(service, inputs, run_id, started, rows_timeout)
    except BaseException as exc:
        error = f"{type(exc).__name__}: {exc}"
        record_attempt(
            attempt.model_copy(
                update={
                    "status": "failed",
                    "finished_at": datetime.now(UTC),
                    "error": error[-2000:],
                }
            ),
            inputs.detail_dir,
        )
        if isinstance(exc, EvaluationError | KeyboardInterrupt):
            raise
        raise EvaluationError(error) from exc
    record_attempt(
        attempt.model_copy(
            update={
                "kind": written.results.kind,
                "status": "complete",
                "finished_at": written.results.finished_at,
            }
        ),
        inputs.detail_dir,
    )
    return written


def _evaluate(
    service: Service, inputs: EvaluationInputs, run_id: str, started: datetime, rows_timeout: float
) -> Written:
    checked = check_inputs(inputs)
    commit, dirty = _commit(inputs.repo)  # the code that runs, before anything is written
    suite = load_suite(inputs.suite_dir)
    pre = load_prerequisites((inputs.suite_dir / PREREQUISITES).read_text(encoding="utf-8"))
    golden = checked.golden
    if inputs.profile not in pre.profiles:
        raise EvaluationError(
            f"no benchmark profile {inputs.profile!r}; known: {', '.join(sorted(pre.profiles))}"
        )
    findings = suite.findings([golden])
    if findings:
        raise EvaluationError("the reference suite has findings: " + "; ".join(findings))
    unsupported = set(pre.profiles[inputs.profile].unsupported)
    work = inputs.detail_dir / "work" / f"{run_id}-{inputs.profile}"
    work.mkdir(parents=True, exist_ok=True)
    run = _Run()

    # 1. fixed target, structural: the agent and the name baseline on the reference design
    fixed = _migration(service, f"eval {inputs.profile} fixed target", inputs.source)
    service.confirm_objective(fixed, OBJECTIVE, confirmed_by=WHO)
    target = service.fix_target_design(fixed, suite.design.design)
    if service.check_design(fixed, target.design_version).status == "failed":
        service.override_design(fixed, target.design_version, reason=OVERRIDE_REASON, who=WHO)
    draft = service.map_design(fixed)
    run.specs["agent_draft"] = _spec_sha(draft)
    contract = service.get_contract(fixed, draft.source.contract_id)
    fields = [(f.path, f.type) for f in contract.fields]
    types = dict(fields)
    log = service.workspace.read_llm_calls(fixed)
    _require_answers(log)
    l4 = _calls(log, {"L4"})
    run.add(
        "fixed_target.agent",
        "Fixed-target mapping accuracy (structural), agent",
        score_spec(suite.mappings, draft, types, unsupported=unsupported),
        calls=l4,
        note="L4 draft spec: path and operator names, not parameters; blocked counts as none; "
        + _tokens_note(log, "L4"),
    )
    coverage, coverage_note = candidate_coverage(
        suite.design.design, suite.mappings.mappings, contract.fields
    )
    run.add(
        "fixed_target.candidate_coverage",
        "Fixed-target candidate coverage: labels whose source paths L4 was shown, of those "
        "the source contract holds",
        coverage,
        note=coverage_note,
    )
    run.add(
        "fixed_target.baseline",
        "Fixed-target mapping accuracy (structural), name baseline",
        score_predictions(
            suite.mappings,
            name_baseline(suite.design.design, fields),
            types,
            unsupported=unsupported,
        ),
        note="name similarity and type compatibility, fixed threshold 0.5; same scorer",
    )
    review_mode = service.settings.config.review_mode
    if review_mode == "assisted":
        recall, precision = simulated_review(suite.mappings, draft, types, unsupported=unsupported)
        note = "simulated (oracle review), assisted mode; a missing mapping is an unflagged error"
        both = _calls(log, {"L4", "L5"})
        run.add("review.error_recall", "Error recall", recall, calls=both, note=note)
        run.add("review.flag_precision", "Flag precision", precision, calls=both, note=note)

    # 2. fixed target, executed: the agent's own spec, automated approval, run
    batch_fixed = service.list_batches(fixed)[0].batch_id
    _agent_spec(
        service, run, fixed, batch_fixed, draft, suite, golden, unsupported, l4, work, rows_timeout
    )

    # 5. the agent's own design, end to end (ADR-0025); numbered as in the docstring
    design_log = _agent_design(service, run, inputs, suite, pre, golden, work, rows_timeout)

    # 3. reference pipeline: golden records, gold aggregates, drift
    pipeline = _migration(service, f"eval {inputs.profile} pipeline", inputs.source)
    (batch,) = service.list_batches(pipeline)
    reference = executable_spec(suite, pre, inputs.profile, source=_PLACEHOLDER)
    saved = service.use_reference_spec(pipeline, batch.batch_id, reference)
    run.specs["reference"] = _spec_sha(saved)
    summary, report = _run(service, pipeline, batch.batch_id)
    report = _require_report(summary, report, "reference run")
    run.code_hashes["reference"] = summary.code_hash or ""
    run.add(
        "reference.tables",
        "Tables the reference pipeline published",
        _publication(report),
        note=f"run {report.status}; a table it did not publish leaves its rows unscored as misses",
    )
    lines = inputs.source.read_text(encoding="utf-8").splitlines()
    clean_ids = _positions(service, pipeline, batch.batch_id, checked.source_sha256, len(lines))
    clean, gold_rows = _observed(service, report, None, work / "reference", rows_timeout)
    golden_ids = {r.occurrence: clean_ids[r.occurrence.position] for r in golden.records}
    scored = score_golden(golden, suite.design.design, golden_ids, clean)
    note = "reference spec through the generated pipeline"
    run.add("golden.cells", "Golden-record cells, reference pipeline", scored.cells, note=note)
    run.add(
        "golden.rows",
        "Golden-record rows accounted for, reference pipeline",
        scored.rows,
        note=note,
    )
    run.add(
        "gold.tables",
        "Gold tables matching their definition, reference pipeline",
        score_gold(suite.design.design.gold, _loaded(clean), gold_rows),
        note="recomputed in Python from the run's own silver; joins are not recomputed",
    )

    reports: dict[str, DriftReport | None] = {}
    perturbed: list[str] = []
    for scenario in suite.drift.scenarios:
        path = work / f"{inputs.source.stem}.{scenario.id}.jsonl"
        drifted = apply_drift(lines, scenario)
        perturbed.append(f"{scenario.id} {drifted.changed}")
        _write_lines(path, drifted.lines)
        registered = service.register_files(pipeline, [path], copy=True)
        reports[scenario.id] = service.get_drift_report(pipeline, registered.batch_id)
    verdicts, full = score_drift(suite.drift, reports)
    changed = f"records perturbed: {', '.join(perturbed)}"
    run.add("drift.verdicts", "Drift verdicts", verdicts, note=changed)
    run.add(
        "drift.full",
        "Drift scenarios fully right",
        full,
        note="verdict, path changes, blocked tables and rename candidates",
    )

    # 4. injected faults, into records the clean run loaded
    eligible = {int(position[1:]) for position, iid in clean_ids.items() if _all_loaded(clean, iid)}
    injection = inject_faults(lines, suite.faults, eligible=eligible)
    faulted = work / f"{inputs.source.stem}.faults.jsonl"
    _write_lines(faulted, injection.lines)
    faults = _migration(service, f"eval {inputs.profile} faults", faulted)
    (fault_batch,) = service.list_batches(faults)
    saved_faults = service.use_reference_spec(faults, fault_batch.batch_id, reference)
    fault_summary, fault_report = _run(service, faults, fault_batch.batch_id)
    fault_report = _require_report(fault_summary, fault_report, "faults run")
    run.add(
        "faults.tables",
        "Tables the faults run published",
        _publication(fault_report),
        note=f"run {fault_report.status}",
    )
    run.code_hashes["faults"] = fault_summary.code_hash or ""
    fault_ids = _positions(
        service, faults, fault_batch.batch_id, _sha256(faulted), len(injection.lines)
    )
    observed_faults, _ = _observed(service, fault_report, None, work / "faults", rows_timeout)
    status = {name: t.status for name, t in fault_report.tables.items()}
    mapping_ids = {m.target: m.mapping_id for m in saved_faults.mappings}
    per_category = score_faults(
        suite.faults, injection.injected, fault_ids, observed_faults, status, pre.rules, mapping_ids
    )
    for category, score in per_category.items():
        run.add(f"faults.{category}", f"Injected-fault recall, {category}", score)
    run.add(
        "faults.all",
        "Injected-fault recall, all categories",
        Score(
            sum(s.numerator for s in per_category.values()),
            sum(s.denominator for s in per_category.values()),
        ),
        note=f"{len(injection.injected)} records perturbed, each one fault",
    )
    touched = {i.position for i in injection.injected} | {i.original for i in injection.injected}
    run.add(
        "faults.unaffected",
        "Records no fault touched with their clean-run rows",
        score_unaffected(clean, clean_ids, observed_faults, fault_ids, touched),
        note=_unaffected_note(clean, observed_faults),
    )

    finished = datetime.now(UTC)
    metrics = tuple(run.metrics)
    provenance = provenance_of(metrics)
    canonical = inputs.frozen and provenance == "provider"
    config = service.settings.config
    results = EvaluationResults(
        run_id=run_id,
        kind="canonical" if canonical else "noncanonical",
        provenance=provenance,
        suite=str(_relative(inputs.suite_dir, inputs.repo)),
        freeze_sha256=checked.freeze_sha256 if inputs.frozen else None,
        profile=inputs.profile if inputs.frozen else f"custom-{inputs.profile}",
        source_file=inputs.source.name,
        source_sha256=checked.source_sha256,
        golden_file=inputs.golden.name,
        golden_sha256=checked.golden_sha256,
        commit=commit,
        dirty=dirty,
        started_at=started,
        finished_at=finished,
        review_mode=review_mode,
        review_policy=AGENT_REVIEW_POLICY,
        scoring_sha256=_sha256(Path(scoring.__file__)),
        cache_mode=config.cache_mode,
        models=_models(config, log + design_log),
        prompt_versions=_prompts(log + design_log),
        table_format=config.table_format,
        runtime=_runtime(),
        specs=run.specs,
        code_hashes=run.code_hashes,
        metrics=metrics,
    )
    target_dir = inputs.results_dir if canonical else inputs.noncanonical_dir
    return write_results(results, run.failures, target_dir, inputs.detail_dir)


def _agent_spec(
    service: Service,
    run: _Run,
    migration_id: str,
    batch_id: str,
    draft: MigrationSpec,
    suite: ReferenceSuite,
    golden: GoldenRecords,
    unsupported: set[str],
    calls: Mapping[CallOrigin, int],
    work: Path,
    rows_timeout: float,
) -> None:
    """The draft through `AGENT_REVIEW_POLICY`, approved and run; golden records on its rows.
    A spec the service will not approve, or a run that publishes no silver, is reported as not
    executable, with the reason, never as a score."""
    blocked = [m.mapping_id for m in draft.mappings if m.review.status == "blocked"]
    approvable = [m.mapping_id for m in draft.mappings if m.mapping_id not in blocked]
    targets = {m.target for m in draft.mappings}
    missing = [
        label.target
        for label in suite.mappings.mappings
        if label.target not in targets and not (label.no_match or label.id in unsupported)
    ]
    marked = sum(1 for m in draft.mappings if m.unsupported is not None)
    runnable = len(approvable) - marked
    counts = (
        f"{runnable} approved as proposed, {len(blocked)} blocked and rejected, "
        f"{marked} marked unsupported by L4, {len(missing)} labelled columns with no mapping"
    )
    run.add(
        "agent_spec.mappings",
        "Agent spec: mappings approved as proposed, of all its mappings",
        Score(runnable, len(draft.mappings), tuple(f"missing: {t}" for t in missing)),
        calls=calls,
        note=f"{counts}; automated approval, not human review",
    )
    title = "Golden-record cells, agent spec (automated approval)"
    rows_title = "Golden-record rows accounted for, agent spec (automated approval)"
    executed = _approve_and_run(
        service, migration_id, batch_id, draft, golden, work / "agent", rows_timeout
    )
    if isinstance(executed, str):
        run.not_executable("golden_agent.cells", title, executed)
        run.not_executable("golden_agent.rows", rows_title, executed)
        return
    run.specs["agent_approved"] = _spec_sha(executed.approved)
    run.code_hashes["agent"] = executed.code_hash
    scored = score_golden(golden, suite.design.design, executed.ids, executed.observed)
    # the denominator is the tables the agent's spec generated: name the intended gold it did
    # not, so publication is never read as full coverage of the design
    omitted = omitted_gold_note(executed.approved.design.rejected_gold)
    run.add(
        "agent_spec.tables",
        "Tables the agent spec's run published",
        _publication(executed.report),
        calls=calls,
        note=executed.note + omitted,
    )
    run.add("golden_agent.cells", title, scored.cells, calls=calls, note=executed.note)
    run.add("golden_agent.rows", rows_title, scored.rows, calls=calls, note=executed.note)


@dataclass(frozen=True)
class _Executed:
    """A draft approved under `AGENT_REVIEW_POLICY` and run, with the rows it gave the golden
    records."""

    approved: MigrationSpec
    report: RunReport
    code_hash: str
    ids: Mapping[RecordOccurrence, str]
    observed: Observed
    note: str


def _approve_and_run(
    service: Service,
    migration_id: str,
    batch_id: str,
    draft: MigrationSpec,
    golden: GoldenRecords,
    work: Path,
    rows_timeout: float,
) -> _Executed | str:
    """The draft through `AGENT_REVIEW_POLICY` (every mapping validity allows approved as
    proposed, every blocked one rejected), approved and run; the golden records' rows read
    from what it published. The reason instead, when the service refuses approval or the run,
    or the run publishes no silver: never a score."""
    blocked = [m.mapping_id for m in draft.mappings if m.review.status == "blocked"]
    approvable = [m.mapping_id for m in draft.mappings if m.mapping_id not in blocked]
    # target quality that is not clean, and a deferred design check neither resolved nor
    # acknowledged, need an explicit acknowledgement (ADR-0025): the policy gives one, so the
    # agent's output is measured as proposed, never skipped; the note counts both
    deferred = [
        d.mapping_id
        for d in service.deferred_checks(migration_id, draft)
        if d.status != "resolved" and d.acknowledged is None and d.mapping_id in approvable
    ]
    flagged_ids = [
        m.mapping_id
        for m in draft.mappings
        if m.mapping_id in approvable and (flagged(m) or m.mapping_id in deferred)
    ]
    plain = [i for i in approvable if i not in flagged_ids]
    try:
        if plain:
            service.approve_mappings(
                migration_id, plain, who=WHO, expected=service.review_state(migration_id).revision
            )
        if flagged_ids:
            service.accept_representation(
                migration_id,
                flagged_ids,
                who=WHO,
                justification="approved as proposed (evaluation policy): target quality and "
                "deferred checks are measured, not corrected",
                expected=service.review_state(migration_id).revision,
            )
        if blocked:
            service.reject_mappings(
                migration_id,
                blocked,
                who=WHO,
                note="blocked by validity (evaluation policy)",
                expected=service.review_state(migration_id).revision,
            )
        service.save_review(
            migration_id, who=WHO, expected=service.review_state(migration_id).revision
        )
        approved = service.approve_spec(
            migration_id,
            who=WHO,
            expected=service.review_state(migration_id).revision,
            note=AGENT_REVIEW_POLICY,
        )
    except ServiceError as exc:
        return f"the service refused approval: {exc}"
    try:
        summary, report = _run(service, migration_id, batch_id)
    except ServiceError as exc:
        return f"the run was refused: {exc}"
    problems = _infrastructure_problems(summary, report)
    published = report is not None and any(
        t.layer == "silver" and t.status == "published" for t in report.tables.values()
    )
    if report is None or problems or not published:
        return "the generated pipeline did not run: " + "; ".join(
            problems or ["it published no silver table"]
        )
    ids = resolve_in_batch(
        [r.occurrence for r in golden.records], service.workspace.batch_dir(migration_id, batch_id)
    )
    observed, _ = _observed(service, report, sorted(set(ids.values())), work, rows_timeout)
    unpublished = _table_problems(report)
    note = f"run {report.status}" + (f" ({'; '.join(unpublished)})" if unpublished else "")
    if flagged_ids:
        note += (
            f"; the policy acknowledged {len(flagged_ids)} mapping(s) with target quality not "
            f"clean or a deferred check unresolved ({len(set(deferred))} deferred)"
        )
    return _Executed(approved, report, summary.code_hash or "", ids, observed, note)


DESIGN_METRICS = (
    ("design.columns", "Agent design: reference columns with a corresponding column"),
    ("design.types_exact", "Agent design: reference columns matched with the reference type"),
    (
        "design.types_family",
        "Agent design: reference columns matched with the reference type family",
    ),
)
COVERAGE_METRICS = (
    ("coverage.leaves_read", "Agent spec: source leaves a mapping reads"),
    ("coverage.leaves_unmapped", "Agent spec: source leaves left unmapped"),
    ("coverage.leaves_excluded", "Agent spec: source leaves excluded"),
    ("coverage.leaves_unsupported", "Agent spec: source leaves marked unsupported"),
    ("coverage.embedded_extracted", "Agent spec: embedded-structure paths whose keys it extracts"),
    ("coverage.embedded_opaque", "Agent spec: embedded-structure paths read whole as one value"),
    ("coverage.embedded_disposed", "Agent spec: embedded-structure paths disposed of"),
)
E2E_METRICS = (
    ("e2e.design_checks", "Agent design: data checks passed, of those assessed"),
    ("e2e.mappings", "Agent design spec: mappings approved as proposed, of all its mappings"),
    ("e2e.tables", "Tables the agent design spec's run published"),
    ("e2e.cells", "Golden-record cells, agent design end to end (automated approval)"),
    ("e2e.rows", "Golden-record rows accounted for, agent design end to end"),
)


def design_metrics(
    service: Service,
    migration_id: str,
    spec: MigrationSpec,
    suite: ReferenceSuite,
    pre: BenchmarkPrerequisites,
    profile: str,
) -> tuple[Correspondence, list[tuple[str, str, Score, str]]]:
    """Design quality (`design.*`) and source coverage (`coverage.*`) of a spec on a
    benchmark source, against the reference for `profile`: no LLM call, nothing written.
    Experiment 5 uses it on the agent's draft; `dma eval design` on any saved spec."""
    reference = executable_spec(suite, pre, profile, source=_PLACEHOLDER)
    correspondence = correspond_design(suite.mappings, reference, spec)
    design = score_design(correspondence)
    skipped = len(correspondence.not_applicable)
    denominator = (
        "of the reference columns this source can fill"
        + (f" ({skipped} it cannot left out)" if skipped else "")
        + "; matched by entity, source path (L2's hints) and extracted key (L4's get_field); "
        "a reference column with no match misses"
    )
    out = [
        (metric_id, title, score, denominator)
        for (metric_id, title), score in zip(
            DESIGN_METRICS, (design.columns, design.types_exact, design.types_family), strict=True
        )
    ]
    contract = service.get_contract(migration_id, spec.source.contract_id)
    profiled = service.get_profile(migration_id, spec.source.contract_id)
    embedded = {p.path for p in profiled.paths if p.embedded is not None}
    coverage = source_coverage(spec, contract.fields, embedded)
    for metric_id, title in COVERAGE_METRICS:
        key = metric_id.removeprefix("coverage.")
        what = "embedded-structure paths in the profile" if "embedded" in key else "contract leaves"
        note = f"of the {what}; reported, not scored right or wrong (detail lists each)"
        out.append((metric_id, title, coverage[key], note))
    return correspondence, out


def _agent_design(
    service: Service,
    run: _Run,
    inputs: EvaluationInputs,
    suite: ReferenceSuite,
    pre: BenchmarkPrerequisites,
    golden: GoldenRecords,
    work: Path,
    rows_timeout: float,
) -> list[dict]:
    """Experiment 5: the agent designs, maps and runs; its design, coverage and output are
    scored against the reference by semantic identity. Returns the migration's call log.

    A design L2 cannot make valid (`DesignInvalid`, its own behaviour) leaves every metric
    here not executable, with the findings; a provider failure fails the evaluation, as in
    experiment 1. Each metric's note says what its denominator is."""
    migration = _migration(service, f"eval {inputs.profile} agent design", inputs.source)
    service.confirm_objective(migration, E2E_OBJECTIVE, confirmed_by=WHO)

    def nothing(reason: str, metrics=DESIGN_METRICS + COVERAGE_METRICS + E2E_METRICS) -> None:
        for metric_id, title in metrics:
            run.not_executable(metric_id, title, reason)

    try:
        version = service.design_silver(migration)
    except DesignInvalid as exc:
        log = service.workspace.read_llm_calls(migration)
        _require_answers(log)
        nothing(f"L2 gave no valid design: {exc}")
        return log
    checks = service.check_design(migration, version.design_version)
    assessed = [c for c in checks.checks if c.status != "not_assessed"]
    passed = [c for c in assessed if c.status == "passed"]
    run.add(
        "e2e.design_checks",
        E2E_METRICS[0][1],
        Score(
            len(passed),
            len(assessed),
            tuple(f"{c.entity} {c.check} {c.target}: {c.detail}" for c in checks.failures),
        ),
        note=f"{len(checks.checks) - len(assessed)} not assessed; "
        + f"{len(checks.advisories)} advisory (assessed, not passed, never blocking); "
        + ("failed, overridden under the evaluation policy" if checks.status == "failed" else "")
        + ("passed" if checks.status == "passed" else ""),
    )
    if checks.status == "failed":
        service.override_design(
            migration, version.design_version, reason=E2E_OVERRIDE_REASON, who=WHO
        )
    draft = service.map_design(migration)
    run.specs["agent_design_draft"] = _spec_sha(draft)
    log = service.workspace.read_llm_calls(migration)
    _require_answers(log)
    l2, l4, both = _calls(log, {"L2"}), _calls(log, {"L4"}), _calls(log, {"L2", "L4", "L5"})
    mapped = _calls(log, {"L2", "L4"})

    correspondence, measured = design_metrics(service, migration, draft, suite, pre, inputs.profile)
    for metric_id, title, score, note in measured:
        calls = l2 if metric_id.startswith("coverage.leaves") else mapped
        run.add(metric_id, title, score, calls=calls, note=note)
    (batch,) = service.list_batches(migration)

    blocked = sum(1 for m in draft.mappings if m.review.status == "blocked")
    marked = sum(1 for m in draft.mappings if m.unsupported is not None)
    runnable = len(draft.mappings) - blocked - marked
    run.add(
        "e2e.mappings",
        E2E_METRICS[1][1],
        Score(runnable, len(draft.mappings)),
        calls=l4,
        note=f"{blocked} blocked and rejected, {marked} marked unsupported by L4; "
        "automated approval, not human review",
    )
    executed = _approve_and_run(
        service, migration, batch.batch_id, draft, golden, work / "agent_design", rows_timeout
    )
    if isinstance(executed, str):
        nothing(executed, E2E_METRICS[2:])
        return log
    run.specs["agent_design_approved"] = _spec_sha(executed.approved)
    run.code_hashes["agent_design"] = executed.code_hash
    translated = translate_observed(executed.observed, correspondence)
    applicable, removed = without_columns(golden, correspondence.not_applicable)
    scored = score_golden(applicable, suite.design.design, executed.ids, translated)
    extra = correspondence.unmatched_agent_entities
    note = executed.note + (
        f"; agent entities with no reference counterpart, not scored: {', '.join(extra)}"
        if extra
        else ""
    )
    if removed:
        note += f"; {removed} cells of columns this source cannot fill not scored"
    run.add("e2e.tables", E2E_METRICS[2][1], _publication(executed.report), calls=both, note=note)
    run.add(
        "e2e.cells",
        E2E_METRICS[3][1],
        scored.cells,
        calls=both,
        note=note + "; agent rows renamed to reference names, compared in reference types",
    )
    run.add("e2e.rows", E2E_METRICS[4][1], scored.rows, calls=both, note=note)
    return log


_PLACEHOLDER = Source(source_id="evaluation", contract_id="evaluation", schema_fingerprint="-")
"""`use_reference_spec` pins the spec to the batch it is saved for."""


def _migration(service: Service, name: str, source: Path) -> str:
    migration = service.create_migration(name)
    service.register_files(migration.migration_id, [source], copy=True)
    return migration.migration_id


def _run(service: Service, migration_id: str, batch_id: str) -> tuple[RunSummary, RunReport | None]:
    run = service.run_pipeline(migration_id, batch_id)
    return service.get_run(migration_id, run.run_id), service.get_report(migration_id, run.run_id)


def _report_problems(summary: RunSummary, report: RunReport | None) -> list[str]:
    """Why a run is not a clean, complete publication; empty when it is."""
    return _infrastructure_problems(summary, report) + (
        _table_problems(report) if report is not None else []
    )


def _infrastructure_problems(summary: RunSummary, report: RunReport | None) -> list[str]:
    """Why a run's own record cannot be trusted: no report, no ledger, a status or exit code
    that disagree, a table published without a path. Never a data outcome."""
    if report is None:
        return [f"no report ({summary.error or 'no error recorded'})"]
    problems = []
    if summary.error:
        problems.append(summary.error)
    if summary.status != report.status:
        problems.append(f"run.json says {summary.status}, report.json {report.status}")
    if (report.status == "published") != (report.exit_code == 0):
        problems.append(f"status {report.status} with exit code {report.exit_code}")
    problems += [
        f"{name} published without a path"
        for name, t in report.tables.items()
        if t.status == "published" and not t.path
    ]
    if report.ledger is None or report.ledger.status != "written" or not report.ledger.path:
        problems.append("ledger not written")
    return problems


def _table_problems(report: RunReport) -> list[str]:
    """Tables the run did not publish, with why: a data outcome (a failed rule, a blocked
    dependency), reported and scored, not an infrastructure failure."""
    problems = []
    if report.status != "published" or report.exit_code != 0:
        problems.append(f"status {report.status}, exit code {report.exit_code}")
    problems += [
        f"{name} {t.status}" + (f": {t.reason}" if t.reason else "")
        for name, t in report.tables.items()
        if t.status != "published"
    ]
    return problems


def _require_report(summary: RunSummary, report: RunReport | None, what: str) -> RunReport:
    """A run whose record can be trusted (`_infrastructure_problems`); its tables may still
    have failed or been blocked, which the caller reports."""
    problems = _infrastructure_problems(summary, report)
    if problems:
        raise EvaluationError(f"{what} {summary.run_id} cannot be read: " + "; ".join(problems))
    assert report is not None
    return report


def _publication(report: RunReport) -> Score:
    """Tables published of all the run's tables, each one it did not publish with why."""
    failed = tuple(
        f"{n} {t.status}: {t.reason or 'no reason'}"
        for n, t in report.tables.items()
        if t.status != "published"
    )
    return Score(len(report.tables) - len(failed), len(report.tables), failed)


def _positions(
    service: Service, migration_id: str, batch_id: str, file_sha: str, count: int
) -> dict[str, str]:
    """Every line's ingest id, by position."""
    occurrences = [
        RecordOccurrence(file_sha256=file_sha, position=f"L{n:06d}") for n in range(1, count + 1)
    ]
    ids = resolve_in_batch(occurrences, service.workspace.batch_dir(migration_id, batch_id))
    return {o.position: i for o, i in ids.items()}


def _all_loaded(observed: Observed, ingest_id: str) -> bool:
    rows = [r for by_id in observed.values() for r in by_id.get(ingest_id, ())]
    return bool(rows) and all(r.disposition == "loaded" for r in rows)


def _loaded(observed: Observed) -> dict[str, list[Mapping]]:
    return {
        entity: [r.values for rows in by_id.values() for r in rows if r.disposition == "loaded"]
        for entity, by_id in observed.items()
    }


def _observed(
    service: Service,
    report: RunReport,
    ingest_ids: Iterable[str] | None,
    work: Path,
    timeout: float,
) -> tuple[Observed, dict[str, list[dict]]]:
    """The rows the run gave these records (None: every record) and its gold tables, read by
    the eval_rows Spark job from the tables the run published only: a silver table that failed
    gives no rows, and the ledger's deduplicated rows count only for published entities. The
    job runs in its own process
    group, killed whole (the JVM with it) when it overruns `timeout`."""
    entities = {
        name: {
            "silver": table.path,
            "quarantine": table.quarantine.path if table.quarantine else None,
        }
        for name, table in report.tables.items()
        if table.layer == "silver" and table.status == "published"
    }
    gold = {
        name: table.path
        for name, table in report.tables.items()
        if table.layer == "gold" and table.status == "published" and table.path
    }
    work.mkdir(parents=True, exist_ok=True)
    spec = {
        "table_format": service.settings.config.table_format,
        "entities": entities,
        "gold": gold,
        "ledger": report.ledger.path if report.ledger else None,
        "ingest_ids": None if ingest_ids is None else sorted(set(ingest_ids)),
    }
    (work / "input.json").write_text(json.dumps(spec, indent=2), encoding="utf-8")
    out = work / "rows.json"
    out.unlink(missing_ok=True)
    command = [sys.executable, "-m", "dma.jobs.eval_rows"]
    command += ["--input", str(work / "input.json"), "--out", str(out)]
    env = {**os.environ, "PYSPARK_PYTHON": sys.executable}
    proc = subprocess.Popen(
        command,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        _, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        _, stderr = proc.communicate()
        raise EvaluationError(
            f"reading the run's rows took over {timeout:.0f} s and was stopped; "
            f"input {work / 'input.json'}\n{(stderr or '')[-2000:]}"
        ) from None
    except BaseException:
        _kill_group(proc)
        raise
    if proc.returncode != 0 or not out.is_file():
        raise EvaluationError(
            f"reading the run's rows failed (exit {proc.returncode}); input "
            f"{work / 'input.json'}:\n{(stderr or '')[-2000:]}"
        )
    data = json.loads(out.read_text(encoding="utf-8"))
    observed = {
        entity: {
            ingest_id: [
                ObservedRow(r["disposition"], r["values"], tuple(r["rule_ids"])) for r in rows
            ]
            for ingest_id, rows in by_id.items()
        }
        for entity, by_id in data["rows"].items()
    }
    return observed, data["gold"]


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        if sys.platform == "win32":
            proc.kill()
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def unshown_labels(
    design: TargetDesign, labels: Sequence[ReferenceMapping], fields: Sequence[ContractPath]
) -> list[str]:
    """The labels whose source paths L4 was never shown, recomputed with `slice_paths` exactly
    as L4's prompt was built: every hinted path, then every other eligible leaf when they fit
    in `PROFILE_SLICE_BUDGET`, else the leaves ranked against the columns. The reference
    design carries no hints, so on a source wider than the budget the ranking decides. A path
    the source contract does not hold at all is marked so: no slice could have shown it."""
    types = ContractTypes(fields)
    entities = {e.name: e for e in design.entities}
    shown = {e.name: [p.segments for p in slice_paths(e, types)] for e in design.entities}
    out = []
    for label in labels:
        name = label.target.split(".")[0]
        source = entities[name].row_source if name in entities else None
        explode = source.path if isinstance(source, ExplodeRowSource) else None
        hidden = []
        for path in label.source_paths:
            segments = from_record_root(path, explode).segments
            if any(_related(segments, seen) for seen in shown.get(name, [])):
                continue
            absent = not any(known[: len(segments)] == segments for known in types.flat)
            hidden.append(f"{path} {ABSENT}" if absent else str(path))
        if hidden:
            out.append(f"{label.id} ({label.target}): {', '.join(hidden)}")
    return out


ABSENT = "(not in the source contract)"
"""Marks a label path no contract path is, or sits under: no slice could have shown it."""


def _related(a: tuple, b: tuple) -> bool:
    return a[: len(b)] == b or b[: len(a)] == a


def candidate_coverage(
    design: TargetDesign, labels: Sequence[ReferenceMapping], fields: Sequence[ContractPath]
) -> tuple[Score, str]:
    """Of the labels whose source paths the contract holds, those L4's slice showed. A label
    reading a path the contract lacks is left out of the count (no slice could show it) and
    named in the note."""
    hidden = unshown_labels(design, labels, fields)
    absent = [h for h in hidden if ABSENT in h]
    unshown = [h for h in hidden if ABSENT not in h]
    reachable = len(labels) - len(absent)
    score = Score(reachable - len(unshown), reachable, tuple(unshown))
    return score, _coverage_note(design, fields, unshown, absent)


def _coverage_note(
    design: TargetDesign,
    fields: Sequence[ContractPath],
    unshown: Sequence[str],
    absent: Sequence[str],
) -> str:
    """What L4's profile slice held per entity (all its candidate paths, or a ranked selection
    past the budget), the labels it left out, and the labels left out of the count because
    the source contract does not hold their paths (ids and paths are the suite's)."""
    types = ContractTypes(fields)
    sizes = []
    for e in design.entities:
        shown, total = len(slice_paths(e, types)), candidate_count(e, types)
        how = "all shown" if shown == total else f"ranked past the budget of {PROFILE_SLICE_BUDGET}"
        sizes.append(f"{e.name} {shown} of {total} ({how})")
    note = f"no design hints; candidate paths per entity: {', '.join(sizes)}"
    if unshown:
        note += f"; not shown: {'; '.join(unshown)}"
    if absent:
        note += (
            f"; not counted, {len(absent)} label(s) whose paths the source contract does not "
            f"hold: {'; '.join(absent)}"
        )
    return note


def omitted_gold_note(rejected_gold: Sequence[RejectedGold]) -> str:
    """The design's gold tables the agent's spec did not generate, each with the findings it
    was rejected for (L3's validation, or a silver column no runnable mapping fills)."""
    if not rejected_gold:
        return ""
    named = sorted((r.name, "; ".join(r.findings) or "no finding recorded") for r in rejected_gold)
    return "; of the design's gold, not generated: " + ", ".join(
        f"{name} ({why})" for name, why in named
    )


def _tokens_note(log: list[dict], stage: str) -> str:
    """Input and output tokens of the stage's answered calls, as the call log recorded them
    (a replayed call carries the tokens of its recording)."""
    answered = [r for r in log if r.get("stage") == stage and not r.get("error")]
    known = [r for r in answered if r.get("input_tokens") is not None]
    if not answered:
        return f"{stage} tokens: no answered call"
    tokens = (
        f"{stage} tokens: {sum(r['input_tokens'] for r in known)} in, "
        f"{sum(r.get('output_tokens') or 0 for r in known)} out over {len(answered)} calls"
    )
    if len(known) < len(answered):
        tokens += f" ({len(answered) - len(known)} with tokens unknown)"
    return tokens


def _unaffected_note(clean: Observed, faulted: Observed) -> str:
    compared = sorted(set(clean) & set(faulted))
    skipped = sorted(set(clean) ^ set(faulted))
    note = f"unintended effects of the faults on other records, in {', '.join(compared)}"
    if skipped:
        note += f"; not compared, published by one run only: {', '.join(skipped)}"
    return note


def _invalid_answer(record: dict) -> bool:
    return str(record["error"]).startswith(f"{LLMOutputInvalid.__name__}:")


def _require_answers(log: list[dict]) -> None:
    """An LLM call that got no answer (a provider error, a cache miss in replay) leaves a stage
    that degraded rather than one that answered: the agent was not measured, so neither is it.
    An answer that did not match the output schema is the agent's own behaviour, which its
    repairs handle and the evaluation measures."""
    failed = [r for r in log if r.get("error") and not _invalid_answer(r)]
    if failed:
        first = failed[0]
        raise EvaluationError(
            f"{len(failed)} LLM call(s) failed, so the agent was not measured; first: "
            f"{first.get('stage')} {first.get('provider')}/{first.get('requested_model')}: "
            f"{first['error']}"
        )


def _calls(log: list[dict], stages: set[str]) -> dict[CallOrigin, int]:
    """Successful calls of these stages by where their output came from."""
    counted = Counter(
        f"{r.get('source')} {r.get('origin') or 'unrecorded'}"
        for r in log
        if r.get("stage") in stages and not r.get("error")
    )
    return dict(counted)  # type: ignore[return-value]


def _prompts(log: list[dict]) -> dict[str, str]:
    return {
        r["stage"]: f"{r['prompt_name']}/v{r['prompt_version']}"
        for r in log
        if r.get("prompt_name") and r.get("prompt_version") is not None
    }


def _models(config, log: list[dict]) -> dict[str, StageModel]:
    resolved: dict[str, set[str]] = {}
    for r in log:
        if r.get("resolved_model") and not r.get("error"):
            resolved.setdefault(r["stage"], set()).add(r["resolved_model"])
    return {
        stage: StageModel(
            provider=config.llm[stage].provider,
            model=config.llm[stage].model,
            resolved=tuple(sorted(resolved[stage])),
        )
        for stage in sorted(resolved)
    }


def _runtime() -> dict[str, str]:
    out = {"dma": __version__, "runtime": dma_runtime.VERSION, "python": sys.version.split()[0]}
    for package in ("pyspark", "delta-spark"):
        try:
            out[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            out[package] = "not installed"
    return out


def _commit(repo: Path) -> tuple[str, bool]:
    """The full commit and whether the tree has uncommitted changes; `unknown` outside git."""
    try:
        head = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        status = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return "unknown", True
    return head, bool(status.strip())


def _spec_sha(spec: MigrationSpec) -> str:
    return hashlib.sha256(spec.model_dump_json().encode("utf-8")).hexdigest()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_lines(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _relative(path: Path, repo: Path) -> Path:
    try:
        return path.resolve().relative_to(repo.resolve())
    except ValueError:
        return path
