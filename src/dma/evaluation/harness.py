"""The evaluation harness (plan T25, §Evaluation, ADR-0021): the agent measured against the
frozen reference suite and a non-LLM baseline, through the service like any migration.

One evaluation makes three migrations in the workspace, named `eval <profile> ...`:

1. fixed target: the source batch, an objective written for the evaluation, the reference
   design frozen in L2's place (`fix_target_design`), its data checks (overridden when they
   fail: the target is not under test), then L4 and L5 as in any migration. Its draft spec is
   scored against the reference mappings, and so is the name baseline on the same contract;
   in assisted mode its routing gives error recall and flag precision (simulated review).
2. pipeline: the benchmark's executable spec (reference chains, declared rules) run on the
   source. Golden records are scored cell by cell on its rows; each drift scenario is
   registered as a batch of it and its drift report checked.
3. faults: the source with the seeded faults injected, run with the same spec; each injected
   record's outcome checked.

Live or replayed follows the configured cache mode. Results are written with counts only;
which examples failed goes to the data directory.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from dma.evaluation.benchmark import executable_spec, load_prerequisites
from dma.evaluation.faults import apply_drift, inject_faults
from dma.evaluation.freeze import DATA_DIR_PREFIX, FREEZE_FILE, FreezeError, verify_freeze
from dma.evaluation.occurrences import resolve_in_batch
from dma.evaluation.reference import RecordOccurrence, load_golden, load_suite
from dma.evaluation.results import EvaluationResults, Metric, Written, write_results
from dma.evaluation.scoring import (
    Observed,
    ObservedRow,
    Score,
    name_baseline,
    score_drift,
    score_faults,
    score_golden,
    score_predictions,
    score_spec,
    simulated_review,
)
from dma.service import Service
from dma.service.models import DriftReport, RunReport
from dma.spec.models import Source
from dma.spec.objective import ObjectiveDraft

PREREQUISITES = "benchmark_prerequisites.yaml"
OVERRIDE_REASON = "fixed-target evaluation: the reference design is the target, not under test"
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


class EvaluationError(RuntimeError):
    """The evaluation cannot run as asked: never a partial result."""


@dataclass(frozen=True)
class EvaluationInputs:
    suite_dir: Path
    profile: str
    source: Path
    golden: Path
    results_dir: Path
    detail_dir: Path

    @property
    def repo(self) -> Path:
        """The checkout the suite is frozen in (`<repo>/eval/<suite>`)."""
        return self.suite_dir.resolve().parents[1]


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
    the committed golden records and the fixture they name. Any other profile: the frozen sample and
    the golden records in the data directory, both checked against the freeze."""
    repo = suite_dir.resolve().parents[1]
    freeze = suite_dir / FREEZE_FILE
    also = [str(FIXTURE_GOLDEN), str((suite_dir / PREREQUISITES).resolve().relative_to(repo))]
    try:
        if profile == "fixture":
            verify_freeze(repo, freeze, also_required=also)
            golden = golden or repo / FIXTURE_GOLDEN
            source = source or repo / FIXTURES / load_golden(golden).source_file
        else:
            record = verify_freeze(
                repo,
                freeze,
                also_required=also,
                data_dir=data_dir,
                sample_dir=data_dir / "samples",
            )
            source = source or data_dir / "samples" / record.source_sample.file
            golden = golden or data_dir / record.golden_records.path.removeprefix(DATA_DIR_PREFIX)
    except FreezeError as exc:
        raise EvaluationError(str(exc)) from None
    return EvaluationInputs(
        suite_dir=suite_dir,
        profile=profile,
        source=source,
        golden=golden,
        results_dir=results_dir,
        detail_dir=data_dir / "eval" / "results",
    )


def run_evaluation(service: Service, inputs: EvaluationInputs) -> Written:
    suite = load_suite(inputs.suite_dir)
    pre = load_prerequisites((inputs.suite_dir / PREREQUISITES).read_text(encoding="utf-8"))
    golden = load_golden(inputs.golden)
    if inputs.profile not in pre.profiles:
        raise EvaluationError(
            f"no benchmark profile {inputs.profile!r}; known: {', '.join(sorted(pre.profiles))}"
        )
    source_sha = _sha256(inputs.source)
    if source_sha != golden.source_file_sha256:
        raise EvaluationError(
            f"{inputs.source} is not the file the golden records were written for "
            f"({golden.source_file}, sha256 {golden.source_file_sha256[:12]}…)"
        )
    findings = suite.findings([golden])
    if findings:
        raise EvaluationError("the reference suite has findings: " + "; ".join(findings))
    created = datetime.now(UTC)
    unsupported = set(pre.profiles[inputs.profile].unsupported)
    work = inputs.detail_dir / "work" / f"{created:%Y%m%dT%H%M%SZ}-{inputs.profile}"
    work.mkdir(parents=True, exist_ok=True)
    failures: dict[str, list[str]] = {}
    metrics: list[Metric] = []

    def add(metric_id: str, title: str, score: Score, *, calls=(0, 0), note: str = "") -> None:
        metrics.append(
            Metric(
                id=metric_id,
                title=title,
                numerator=score.numerator,
                denominator=score.denominator,
                live_calls=calls[0],
                replayed_calls=calls[1],
                note=note,
            )
        )
        if score.failures:
            failures[metric_id] = list(score.failures)

    # 1. fixed target: the agent and the name baseline on the reference design
    fixed = _migration(service, f"eval {inputs.profile} fixed target", inputs.source)
    service.confirm_objective(fixed, OBJECTIVE, confirmed_by="evaluation")
    target = service.fix_target_design(fixed, suite.design.design)
    if service.check_design(fixed, target.design_version).status == "failed":
        service.override_design(
            fixed, target.design_version, reason=OVERRIDE_REASON, who="evaluation"
        )
    spec = service.map_design(fixed)
    contract = service.get_contract(fixed, spec.source.contract_id)
    fields = [(f.path, f.type) for f in contract.fields]
    types = dict(fields)
    calls = service.workspace.read_llm_calls(fixed)
    add(
        "fixed_target.agent",
        "Fixed-target mapping accuracy, agent",
        score_spec(suite.mappings, spec, types, unsupported=unsupported),
        calls=_calls(calls, {"L4"}),
        note="L4 draft spec; a blocked mapping counts as no mapping",
    )
    add(
        "fixed_target.baseline",
        "Fixed-target mapping accuracy, name baseline",
        score_predictions(
            suite.mappings,
            name_baseline(suite.design.design, fields),
            types,
            unsupported=unsupported,
        ),
        note="name similarity and type compatibility, threshold 0.5",
    )
    review_mode = service.settings.config.review_mode
    if review_mode == "assisted":
        recall, precision = simulated_review(suite.mappings, spec, types, unsupported=unsupported)
        note = "simulated (oracle review), assisted mode"
        review_calls = _calls(calls, {"L4", "L5"})
        add("review.error_recall", "Error recall", recall, calls=review_calls, note=note)
        add("review.flag_precision", "Flag precision", precision, calls=review_calls, note=note)

    # 2. pipeline: golden records and drift on the reference spec
    pipeline = _migration(service, f"eval {inputs.profile} pipeline", inputs.source)
    (batch,) = service.list_batches(pipeline)
    reference = executable_spec(suite, pre, inputs.profile, source=_PLACEHOLDER)
    service.use_reference_spec(pipeline, batch.batch_id, reference)
    report = _run(service, pipeline, batch.batch_id)
    occurrences = [r.occurrence for r in golden.records]
    ids = resolve_in_batch(occurrences, service.workspace.batch_dir(pipeline, batch.batch_id))
    observed = _observed(service, report, ids.values(), work / "golden")
    add(
        "golden.cells",
        "Golden-record cell accuracy",
        score_golden(golden, suite.design.design, ids, observed),
        note="reference spec run through the generated pipeline",
    )

    lines = inputs.source.read_text(encoding="utf-8").splitlines()
    reports: dict[str, DriftReport | None] = {}
    for scenario in suite.drift.scenarios:
        path = work / f"{inputs.source.stem}.{scenario.id}.jsonl"
        _write_lines(path, apply_drift(lines, scenario))
        drifted = service.register_files(pipeline, [path], copy=True)
        reports[scenario.id] = service.get_drift_report(pipeline, drifted.batch_id)
    verdicts, full = score_drift(suite.drift, reports)
    add("drift.verdicts", "Drift verdicts", verdicts)
    add(
        "drift.full",
        "Drift scenarios fully right",
        full,
        note="verdict, path changes and blocked tables",
    )

    # 3. injected faults
    injection = inject_faults(lines, suite.faults)
    faulted = work / f"{inputs.source.stem}.faults.jsonl"
    _write_lines(faulted, injection.lines)
    faults = _migration(service, f"eval {inputs.profile} faults", faulted)
    (fault_batch,) = service.list_batches(faults)
    service.use_reference_spec(faults, fault_batch.batch_id, reference)
    fault_report = _run(service, faults, fault_batch.batch_id)
    sha = _sha256(faulted)
    fault_ids = resolve_in_batch(
        [RecordOccurrence(file_sha256=sha, position=i.position) for i in injection.injected],
        service.workspace.batch_dir(faults, fault_batch.batch_id),
    )
    by_position = {o.position: i for o, i in fault_ids.items()}
    observed_faults = _observed(service, fault_report, by_position.values(), work / "faults")
    status = {name: t.status for name, t in fault_report.tables.items()}
    per_category = score_faults(
        suite.faults, injection.injected, by_position, observed_faults, status, pre.rules
    )
    for category, score in per_category.items():
        add(f"faults.{category}", f"Injected-fault recall, {category}", score)
    add(
        "faults.all",
        "Injected-fault recall, all categories",
        Score(
            sum(s.numerator for s in per_category.values()),
            sum(s.denominator for s in per_category.values()),
        ),
    )

    commit, dirty = _commit(inputs.repo)
    results = EvaluationResults(
        suite=str(_relative(inputs.suite_dir, inputs.repo)),
        profile=inputs.profile,
        source_file=inputs.source.name,
        source_sha256=source_sha,
        commit=commit,
        dirty=dirty,
        created_at=created,
        review_mode=review_mode,
        prompt_versions=_prompts(calls),
        metrics=tuple(metrics),
    )
    return write_results(results, failures, inputs.results_dir, inputs.detail_dir)


_PLACEHOLDER = Source(source_id="evaluation", contract_id="evaluation", schema_fingerprint="-")
"""`use_reference_spec` pins the spec to the batch it is saved for."""


def _migration(service: Service, name: str, source: Path) -> str:
    migration = service.create_migration(name)
    service.register_files(migration.migration_id, [source], copy=True)
    return migration.migration_id


def _run(service: Service, migration_id: str, batch_id: str) -> RunReport:
    run = service.run_pipeline(migration_id, batch_id)
    report = service.get_report(migration_id, run.run_id)
    if report is None:
        raise EvaluationError(f"run {run.run_id} of {migration_id} wrote no report: {run.error}")
    return report


def _observed(
    service: Service, report: RunReport, ingest_ids: Iterable[str], work: Path
) -> Observed:
    """The rows the run gave these records, read by the eval_rows Spark job."""
    entities = {
        name: {
            "silver": table.path,
            "quarantine": table.quarantine.path if table.quarantine else None,
        }
        for name, table in report.tables.items()
        if table.layer == "silver"
    }
    work.mkdir(parents=True, exist_ok=True)
    spec = {
        "table_format": service.settings.config.table_format,
        "entities": entities,
        "ledger": report.ledger.path if report.ledger else None,
        "ingest_ids": sorted(set(ingest_ids)),
    }
    (work / "input.json").write_text(json.dumps(spec, indent=2), encoding="utf-8")
    out = work / "rows.json"
    command = [sys.executable, "-m", "dma.jobs.eval_rows"]
    command += ["--input", str(work / "input.json"), "--out", str(out)]
    env = {**os.environ, "PYSPARK_PYTHON": sys.executable}
    proc = subprocess.run(command, env=env, capture_output=True, text=True)
    if proc.returncode != 0 or not out.is_file():
        raise EvaluationError(f"reading the run's rows failed:\n{proc.stderr[-2000:]}")
    data = json.loads(out.read_text(encoding="utf-8"))
    return {
        entity: {
            ingest_id: [
                ObservedRow(r["disposition"], r["values"], tuple(r["rule_ids"])) for r in rows
            ]
            for ingest_id, rows in by_id.items()
        }
        for entity, by_id in data.items()
    }


def _calls(log: list[dict], stages: set[str]) -> tuple[int, int]:
    sources = Counter(r.get("source") for r in log if r.get("stage") in stages)
    return sources["live"], sources["replayed"]


def _prompts(log: list[dict]) -> dict[str, str]:
    return {
        r["stage"]: f"{r['prompt_name']}/v{r['prompt_version']}"
        for r in log
        if r.get("prompt_name") and r.get("prompt_version") is not None
    }


def _commit(repo: Path) -> tuple[str, bool]:
    """The short commit and whether the tree has uncommitted changes; `unknown` outside git."""
    try:
        head = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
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
