"""The `dma` command line. Thin: every command calls a library or service function."""

from __future__ import annotations

import shlex
from collections.abc import Iterator
from contextlib import contextmanager
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

from dma import __version__, runtime

if TYPE_CHECKING:
    from dma.service import DesignState, DriftReport, Job, Service
    from dma.spec.models import MigrationSpec
    from dma.spec.objective import CriticalField, Framing, MigrationObjective, ObjectiveDraft
    from dma.spec.review import ApprovalEntry

app = typer.Typer(help="Data migration agent.", no_args_is_help=True)
migration_app = typer.Typer(help="Create and list migrations.", no_args_is_help=True)
batch_app = typer.Typer(help="Register input batches.", no_args_is_help=True)
run_app = typer.Typer(help="List runs.", no_args_is_help=True)
objective_app = typer.Typer(help="Frame and confirm the objective.", no_args_is_help=True)
job_app = typer.Typer(help="Follow long stages run as jobs.", no_args_is_help=True)
design_app = typer.Typer(help="Design silver from the objective.", no_args_is_help=True)
mapping_app = typer.Typer(help="Map a checked design into an agent spec.", no_args_is_help=True)
review_app = typer.Typer(
    help="Review mappings, save the review and approve the spec.", no_args_is_help=True
)
app.add_typer(migration_app, name="migration")
app.add_typer(batch_app, name="batch")
app.add_typer(objective_app, name="objective")
app.add_typer(design_app, name="design")
app.add_typer(mapping_app, name="mapping")
app.add_typer(review_app, name="review")
app.add_typer(run_app, name="run")
app.add_typer(job_app, name="job")
eval_app = typer.Typer(help="Measure the agent against the reference suite.", no_args_is_help=True)
app.add_typer(eval_app, name="eval")

ConfigOption = Annotated[Path, typer.Option(help="Path to dma.yaml.")]


@app.callback()
def main() -> None:
    """Data migration agent."""


@app.command()
def version() -> None:
    """Show package, runtime, Spark and Delta versions."""
    typer.echo(f"dma {__version__}")
    typer.echo(f"runtime {runtime.VERSION}")
    typer.echo(f"pyspark {metadata.version('pyspark')}")
    typer.echo(f"delta-spark {metadata.version('delta-spark')}")


@app.command()
def doctor(
    config: Annotated[Path, typer.Option(help="Path to dma.yaml.")] = Path("dma.yaml"),
    env_file: Annotated[
        str, typer.Option(help="Secrets file; empty for environment only.")
    ] = ".env",
) -> None:
    """Check Python, Java, Spark, Delta, config and API keys."""
    from dma.doctor import run_checks

    checks = run_checks(config, env_file or None)
    for check in checks:
        typer.echo(check.line())
    if any(c.status == "FAIL" for c in checks):
        raise typer.Exit(1)


@app.command()
def smoke(
    out: Annotated[
        Path | None, typer.Option(help="Where to build the package (default: temp dir).")
    ] = None,
    table_format: Annotated[str, typer.Option(help="delta or parquet.")] = "delta",
    launcher: Annotated[
        list[str] | None,
        typer.Option(help="python (run_pipeline.py) and/or spark-submit (run.sh); default both."),
    ] = None,
) -> None:
    """Build the smoke package and run it through each launcher."""
    import tempfile

    from dma.smoke import build_smoke_package, run_smoke_package

    target = out or Path(tempfile.mkdtemp(prefix="dma_smoke_")) / "smoke"
    package = build_smoke_package(target, table_format=table_format)
    typer.echo(f"smoke package: {package}")
    failed = False
    for name in launcher or ["python", "spark-submit"]:
        outcome = run_smoke_package(package, launcher=name)
        if outcome.ok and outcome.result is not None:
            rows = outcome.result["rows_read_back"]
            typer.echo(f"ok    {name} launcher ({table_format}): {rows} rows read back")
        else:
            failed = True
            typer.echo(f"FAIL  {name} launcher ({table_format}): exit {outcome.returncode}")
            typer.echo(outcome.stderr_tail)
    if failed:
        raise typer.Exit(1)


@app.command()
def ui(
    config: ConfigOption = Path("dma.yaml"),
    port: Annotated[int, typer.Option(help="Port to serve the app on.")] = 8501,
) -> None:
    """Start the Streamlit app."""
    import os
    import subprocess
    import sys

    app_path = Path(__file__).parent / "ui" / "app.py"
    env = {**os.environ, "DMA_CONFIG": str(config.resolve())}
    command = [sys.executable, "-m", "streamlit", "run", str(app_path), "--server.port", str(port)]
    raise typer.Exit(subprocess.call(command, env=env))


# --- migrations, batches, runs: thin wrappers over dma.service ---------------------------------


@contextmanager
def _service(config: Path) -> Iterator[Service]:
    """Open the service; turn its expected errors into a message and exit code 1."""
    from dma.service import ServiceError, open_service

    try:
        service = open_service(config)
    except Exception as error:  # missing file, bad YAML, invalid settings: as doctor reports it
        typer.echo(f"error: cannot load {config}: {error}", err=True)
        raise typer.Exit(1) from None
    try:
        yield service
    except ServiceError as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(1) from None


@migration_app.command("new")
def migration_new(
    name: Annotated[str, typer.Argument(help="A name for the migration.")],
    objective: Annotated[
        str | None, typer.Option(help="What the target should look like, in plain words.")
    ] = None,
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Create a migration."""
    with _service(config) as service:
        migration = service.create_migration(name, objective=objective)
        typer.echo(f"created migration {migration.migration_id}")


@migration_app.command("list")
def migration_list(config: ConfigOption = Path("dma.yaml")) -> None:
    """List migrations, newest first."""
    with _service(config) as service:
        migrations = service.list_migrations()
        if not migrations:
            typer.echo("no migrations yet")
        for m in migrations:
            typer.echo(
                f"{m.migration_id}  {m.name}  "
                f"{_plural(m.batch_count, 'batch', 'batches')}  {_plural(m.run_count, 'run')}"
            )


@batch_app.command("add")
def batch_add(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    files: Annotated[list[Path], typer.Argument(help="JSON Lines files forming one batch.")],
    copy: Annotated[
        bool, typer.Option(help="Copy the files into the workspace instead of referencing them.")
    ] = False,
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Register files as a batch of a migration."""
    with _service(config) as service:
        batch = service.register_files(migration_id, list(files), copy=copy)
        verb = "registered" if batch.created else "already registered:"
        typer.echo(
            f"{verb} batch {batch.batch_id}: {_plural(len(batch.files), 'file')}, "
            f"{_plural(batch.record_count, 'record')}, "
            f"{_plural(batch.parse_error_count, 'parse error')}"
        )
        report = service.get_drift_report(migration_id, batch.batch_id)
        if report is not None:
            _echo_drift(report)
            typer.echo(f"  report: {service.drift_report_path(migration_id, batch.batch_id)}")


def _echo_drift(report: DriftReport) -> None:
    typer.echo(
        f"drift: {report.verdict} against spec v{report.spec_version} "
        f"(batch {report.baseline_batch_id}), "
        f"{_plural(len(report.changes), 'changed path')}"
    )
    for reason in report.reasons:
        typer.echo(f"  {reason}")
    for change in report.changes:
        typer.echo(f"  {change.change}: {change.path} ({change.old_type} -> {change.new_type})")
    for c in report.rename_candidates:
        similarity = "not assessed" if c.similarity is None else f"{c.similarity:.0%}"
        typer.echo(f"  rename candidate: {c.removed} -> {c.added} (similarity {similarity})")
    for table, why in report.blocked_tables.items():
        typer.echo(f"  blocked: {table}: {why}")
    for warning in report.warnings:
        typer.echo(f"  warning: {warning}")


@batch_app.command("verify")
def batch_verify(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    batch_id: Annotated[str, typer.Argument(metavar="BATCH")],
    full_rehash: Annotated[
        bool, typer.Option(help="Re-hash every file instead of checking size and mtime.")
    ] = False,
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Check a batch's files still match its manifest."""
    with _service(config) as service:
        batch = service.verify_batch(migration_id, batch_id, full_rehash=full_rehash)
        typer.echo(f"batch {batch.batch_id}: {_plural(len(batch.files), 'file')} unchanged")


@objective_app.command("frame")
def objective_frame(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    batch_id: Annotated[
        str | None, typer.Option("--batch", help="Batch to profile (default: the newest).")
    ] = None,
    text: Annotated[
        str | None,
        typer.Option(help="Objective text (default: the migration's; empty for candidates)."),
    ] = None,
    accept_objective: Annotated[
        bool, typer.Option("--accept-objective", help="Confirm the proposal as a new version.")
    ] = False,
    pick: Annotated[
        int | None, typer.Option(help="Which candidate to confirm when there is no text.")
    ] = None,
    wait: Annotated[
        bool, typer.Option("--wait/--detach", help="Wait for the job, or leave it running.")
    ] = True,
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Frame the objective with L1 (three candidates when there is no text); confirm with
    --accept-objective. Rerunning replays the answer from the LLM cache.

    Framing runs as a detached job of the migration; --wait (the default) waits for it,
    --detach returns at once. Follow a job with `dma job show`, then rerun without --detach
    to confirm from the cache."""
    if not wait and accept_objective:
        typer.echo("error: --detach cannot --accept-objective; confirm once it is done", err=True)
        raise typer.Exit(1)
    with _service(config) as service:
        migration = service.get_migration(migration_id)
        batch = batch_id or service.latest_batch(migration_id).batch_id
        job = service.start_frame_objective(
            migration_id, batch, migration.objective_text if text is None else text
        )
        follow = f"  dma job show {migration_id} {job.job_id} --config {shlex.quote(str(config))}"
        if not wait:
            typer.echo(f"started job {job.job_id}; follow it with:\n{follow}")
            return
        try:
            job = service.wait_job(migration_id, job.job_id)
        except KeyboardInterrupt:
            typer.echo(f"stopped waiting; job {job.job_id} runs on. Follow it with:\n{follow}")
            raise typer.Exit(130) from None
        if job.status != "succeeded":
            typer.echo(f"error: {job.error}", err=True)
            raise typer.Exit(1)
        drafts = service.objective_drafts(job)
        for n, draft in enumerate(drafts, start=1):
            _echo_draft(draft, f"candidate {n}" if len(drafts) > 1 else "proposal")
        if not accept_objective:
            typer.echo("not confirmed: rerun with --accept-objective to confirm it")
            return
        if pick is None and len(drafts) > 1 or pick is not None and not 1 <= pick <= len(drafts):
            typer.echo(f"error: pass --pick 1-{len(drafts)} to choose a candidate", err=True)
            raise typer.Exit(1)
        objective = service.confirm_objective(migration_id, drafts[(pick or 1) - 1])
        typer.echo(f"confirmed objective v{objective.objective_version:03d}")


@objective_app.command("show")
def objective_show(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    version: Annotated[int | None, typer.Option(help="Version (default: the latest).")] = None,
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Show a confirmed objective version."""
    with _service(config) as service:
        _echo_objective(service.get_objective(migration_id, version))


def _source(framing: Framing | None) -> str:
    return "written by hand" if framing is None else framing.source


def _echo_draft(draft: ObjectiveDraft, title: str) -> None:
    typer.echo(f"{title} ({_source(draft.framing)})")
    typer.echo(f"  {draft.statement}")
    _echo_parts(
        draft.use_cases,
        [f"{n}. {q}" for n, q in enumerate(draft.key_questions, start=1)],
        draft.critical_fields,
        draft.assumptions,
    )


def _echo_objective(objective: MigrationObjective) -> None:
    marks = [_source(objective.framing)]
    marks += ["inferred"] if objective.inferred else []
    marks += ["edited"] if objective.edited else []
    typer.echo(f"objective v{objective.objective_version:03d} ({', '.join(marks)})")
    typer.echo(f"  {objective.statement}")
    _echo_parts(
        objective.use_cases,
        [f"{q.question_id}  {q.text}" for q in objective.key_questions],
        objective.critical_fields,
        objective.assumptions,
    )


def _echo_parts(
    use_cases: tuple[str, ...],
    questions: list[str],
    critical_fields: tuple[CriticalField, ...],
    assumptions: tuple[str, ...],
) -> None:
    if use_cases:
        typer.echo(f"  use cases: {'; '.join(use_cases)}")
    typer.echo("  key questions:")
    for line in questions:
        typer.echo(f"    {line}")
    typer.echo("  critical fields (keys and foreign keys are always critical):")
    for field in critical_fields:
        typer.echo(f"    {field.path}: {field.reason}")
    typer.echo("  assumptions:")
    for assumption in assumptions or ("none stated",):
        typer.echo(f"    - {assumption}")


@design_app.command("run")
def design_run(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    objective: Annotated[
        int | None, typer.Option(help="Objective version (default: the latest).")
    ] = None,
    wait: Annotated[
        bool, typer.Option("--wait/--detach", help="Wait for the job, or leave it running.")
    ] = True,
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Design silver with L2 from a confirmed objective; the design is frozen as the next
    design version once it passes the static validator. Runs as a job of the migration."""
    with _service(config) as service:
        job = service.start_design_silver(migration_id, objective)
        _echo_design_job(service, migration_id, job, wait, config)


@design_app.command("check")
def design_check(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    version: Annotated[int | None, typer.Option(help="Version (default: the latest).")] = None,
    wait: Annotated[
        bool, typer.Option("--wait/--detach", help="Wait for the job, or leave it running.")
    ] = True,
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Check a design version against the data (Spark, on the validation sample). `dma design
    run` already does; a version is checked once and keeps its report."""
    with _service(config) as service:
        job = service.start_check_design(migration_id, version)
        _echo_design_job(service, migration_id, job, wait, config)


@design_app.command("rerun")
def design_rerun(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    version: Annotated[int, typer.Option(help="The design version whose data checks failed.")],
    who: Annotated[str, typer.Option(help="Who decides.")] = "user",
    wait: Annotated[
        bool, typer.Option("--wait/--detach", help="Wait for the job, or leave it running.")
    ] = True,
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Re-run a design whose data checks failed: one L2 call given the findings, changing
    only the affected entities, frozen as the next version and checked in turn."""
    with _service(config) as service:
        job = service.start_rerun_design(migration_id, version, who=who)
        _echo_design_job(service, migration_id, job, wait, config)


@design_app.command("abandon")
def design_abandon(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    version: Annotated[int, typer.Option(help="The design version whose data checks failed.")],
    reason: Annotated[str | None, typer.Option(help="Why, optionally.")] = None,
    who: Annotated[str, typer.Option(help="Who decides.")] = "user",
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Abandon a design whose data checks failed: L3 and L4 never run on it."""
    with _service(config) as service:
        service.abandon_design(migration_id, version, reason=reason, who=who)
        typer.echo(f"design v{version:03d}: abandoned")


@design_app.command("override")
def design_override(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    version: Annotated[int, typer.Option(help="The design version whose data checks failed.")],
    reason: Annotated[str, typer.Option(help="Why proceeding is right; recorded in the spec.")],
    who: Annotated[str, typer.Option(help="Who decides.")] = "user",
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Proceed past failed data checks with a recorded reason: the spec carries `validation:
    overridden` and the run report shows it."""
    with _service(config) as service:
        decision = service.override_design(migration_id, version, reason=reason, who=who)
        typer.echo(f"design v{version:03d}: proceeding past failed data checks ({decision.reason})")


@design_app.command("gold")
def design_gold(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    version: Annotated[int | None, typer.Option(help="Version (default: the latest).")] = None,
    wait: Annotated[
        bool, typer.Option("--wait/--detach", help="Wait for the job, or leave it running.")
    ] = True,
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Design gold for a version whose data checks passed or were overridden (L3): one to
    three tables answering the confirmed questions. A table still invalid after two repairs is
    rejected; silver goes on without it. A version is designed once and keeps its gold."""
    with _service(config) as service:
        job = service.start_design_gold(migration_id, version)
        _echo_design_job(service, migration_id, job, wait, config)


def _echo_design_job(
    service: Service, migration_id: str, job: Job, wait: bool, config: Path
) -> None:
    follow = f"  dma job show {migration_id} {job.job_id} --config {shlex.quote(str(config))}"
    if not wait:
        typer.echo(f"started job {job.job_id}; follow it with:\n{follow}")
        return
    try:
        job = service.wait_job(migration_id, job.job_id)
    except KeyboardInterrupt:
        typer.echo(f"stopped waiting; job {job.job_id} runs on. Follow it with:\n{follow}")
        raise typer.Exit(130) from None
    if job.status != "succeeded":
        typer.echo(f"error: {job.error}", err=True)
        raise typer.Exit(1)
    _echo_design(
        service.design_state(migration_id, job.result["design_version"]), migration_id, config
    )


@design_app.command("show")
def design_show(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    version: Annotated[int | None, typer.Option(help="Version (default: the latest).")] = None,
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Show a frozen design version."""
    with _service(config) as service:
        _echo_design(service.design_state(migration_id, version), migration_id, config)


def _echo_design(state: DesignState, migration_id: str, config: Path) -> None:
    record = state.record
    generation = record.generation
    revises = f"; revises v{record.revises:03d}" if record.revises else ""
    typer.echo(
        f"design v{record.design_version:03d} ({generation.source or generation.stage}, objective "
        f"v{record.objective_ref:03d}, {_plural(generation.repairs, 'repair')}{revises})"
    )
    for attempt in generation.attempts[:-1]:
        typer.echo("  repaired:")
        for finding in attempt.findings:
            typer.echo(f"    - {finding}")
    for entity in record.design.entities:
        source = entity.row_source
        row = "root" if source.kind == "root" else f"explode {source.path}"
        if source.kind == "explode" and source.pre_transform is not None:
            row += f" after {source.pre_transform.op}"
        dedup = ", dedup" if entity.dedup is not None else ""
        typer.echo(f"  {entity.name} ({row}; key {', '.join(entity.primary_key)}{dedup})")
        typer.echo(f"    grain: {entity.grain}")
        for fk in entity.foreign_keys:
            typer.echo(
                f"    {fk.name}: ({', '.join(fk.columns)}) -> "
                f"{fk.ref_entity}({', '.join(fk.ref_columns)})"
            )
        for column in entity.columns:
            hints = ", ".join(str(h) for h in column.source_hints) or "no hint"
            null = "" if column.nullable else " not null"
            typer.echo(f"    {column.name}: {column.type}{null} <- {hints}")
    typer.echo("  source dispositions:")
    for d in record.source_dispositions or ():
        typer.echo(f"    {d.path}: {d.status} ({d.reason})")
    if not record.source_dispositions:
        typer.echo("    none")
    _echo_checks(state, migration_id, config)


def _echo_checks(state: DesignState, migration_id: str, config: Path) -> None:
    checks = state.checks
    if checks is None:
        typer.echo("  data checks: not run yet (dma design check)")
        return
    counted = (
        f"{len(checks.failures)} of {checks.assessed} failed"
        if checks.failures
        else (f"{checks.assessed} checks")
    )
    typer.echo(
        f"  data checks: {checks.status} ({counted}; {checks.sample_records:,} sample records, "
        f"{_plural(checks.edge_cases, 'edge case')}; "
        f"{len(checks.not_assessed)} not assessed)"
    )
    if checks.coverage == "none":
        typer.echo("  coverage: none: no check could be assessed; the design is unverified")
    elif checks.coverage == "partial":
        typer.echo(
            f"  coverage: partial: {len(checks.not_assessed)} of {len(checks.checks)} checks "
            "unverified (they do not block L3/L4)"
        )
    for check in checks.failures:
        typer.echo(f"    FAILED {check.finding}")
    decision = state.decision
    if decision is not None:
        said = f": {decision.reason}" if decision.reason else ""
        rerun = f" as v{decision.rerun_design_version:03d}" if decision.rerun_design_version else ""
        typer.echo(f"  decision: {decision.action}{rerun} by {decision.who}{said}")
    if state.validation is not None and state.ready:
        typer.echo(f"  validation: {state.validation.status}")
    if state.awaiting_decision:
        where = f"{migration_id} --version {state.record.design_version}"
        where += f" --config {shlex.quote(str(config))}"
        typer.echo("  L3 and L4 wait for your decision:")
        for command in ("rerun", "abandon", 'override --reason "..."'):
            verb, *rest = command.split(" ", 1)
            typer.echo(f"    dma design {verb} {where}{' ' + rest[0] if rest else ''}")
    _echo_gold(state)


def _echo_gold(state: DesignState) -> None:
    gold = state.gold
    if gold is None:
        if state.ready:
            typer.echo("  gold: not designed yet (dma design gold)")
        return
    typer.echo(
        f"  gold ({gold.generation.stage}, {_plural(len(gold.generation.attempts) - 1, 'repair')}):"
        f" {_plural(len(gold.gold), 'table')}, {len(gold.rejected_gold)} rejected"
    )
    for table in gold.gold:
        typer.echo(f"    {table.name} [{', '.join(table.serves_questions)}]: {table.summary()}")
    for rejected in gold.rejected_gold:
        typer.echo(f"    REJECTED {rejected.name}: {rejected.summary()}")
        for finding in rejected.findings:
            typer.echo(f"      - {finding}")
    for question in gold.unanswered_questions:
        typer.echo(f"    unanswered {question.question_id}: {question.reason}")


@mapping_app.command("run")
def mapping_run(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    design: Annotated[
        int | None, typer.Option(help="Design version (default: the latest).")
    ] = None,
    wait: Annotated[
        bool, typer.Option("--wait/--detach", help="Wait for the job, or leave it running.")
    ] = True,
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Map a design version whose data checks passed or were overridden with L4: one call per
    entity, at most two repairs; a mapping still invalid is blocked. Saves the next spec
    version, a draft. Runs as a job of the migration."""
    with _service(config) as service:
        job = service.start_map_design(migration_id, design)
        follow = f"  dma job show {migration_id} {job.job_id} --config {shlex.quote(str(config))}"
        if not wait:
            typer.echo(f"started job {job.job_id}; follow it with:\n{follow}")
            return
        try:
            job = service.wait_job(migration_id, job.job_id)
        except KeyboardInterrupt:
            typer.echo(f"stopped waiting; job {job.job_id} runs on. Follow it with:\n{follow}")
            raise typer.Exit(130) from None
        if job.status != "succeeded":
            typer.echo(f"error: {job.error}", err=True)
            raise typer.Exit(1)
        _echo_spec(service.get_spec(migration_id, job.result["spec_version"]))


@mapping_app.command("show")
def mapping_show(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    version: Annotated[int | None, typer.Option(help="Spec version (default: the latest).")] = None,
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Show a spec version's mappings, blocked ones with why, and its source dispositions."""
    with _service(config) as service:
        _echo_spec(service.get_spec(migration_id, version))


def _echo_spec(spec: MigrationSpec) -> None:
    from dma.service.agent_spec import execution_blockers

    blocked = [m for m in spec.mappings if m.review.status == "blocked"]
    typer.echo(
        f"spec v{spec.spec_version:03d} ({spec.origin}, {spec.status}) from design "
        f"v{spec.design.design_version:03d}: {_plural(len(spec.mappings), 'mapping')}, "
        f"{len(blocked)} blocked"
    )
    validation = spec.design.validation
    if validation is not None and validation.status == "overridden":
        typer.echo(f"  design validation overridden by {validation.who}: {validation.reason}")
    for m in spec.mappings:
        source = ", ".join(str(p) for p in m.source_paths) or "-"
        if m.unsupported is not None:
            chain = f"unsupported: {m.unsupported}"
        else:
            chain = " | ".join(c.op for c in m.transform) or "identity"
        confidence = f" ({m.proposer_confidence})" if m.proposer_confidence else ""
        typer.echo(f"  {m.mapping_id}  {m.target} <- {source} | {chain}{confidence}")
        if m.review.status == "blocked":
            typer.echo(f"      BLOCKED {m.review.note}")
    typer.echo(f"  rules: {_plural(len(spec.rules), 'rule')} generated from the design")
    blockers = execution_blockers(spec)
    if blockers:
        typer.echo(
            f"  not ready to run: {_plural(len(blockers), 'execution blocker')} "
            "(the package compiles, but these tables cannot be built until review fixes them)"
        )
        for b in blockers:
            typer.echo(f"    {b}")
    design = spec.design
    typer.echo(
        f"  gold: {_plural(len(design.gold), 'table')}, {len(design.rejected_gold)} rejected, "
        f"{len(design.unanswered_questions)} unanswered"
    )
    for table in design.gold:
        typer.echo(f"    {table.name} [{', '.join(table.serves_questions)}]: {table.summary()}")
    typer.echo("  source dispositions:")
    for d in spec.source_dispositions:
        typer.echo(f"    {d.path}: {d.status} ({d.reason})")
    if not spec.source_dispositions:
        typer.echo("    none")


# --- review (T22, ADR-0017) ----------------------------------------------------------------

MappingIds = Annotated[list[str], typer.Argument(metavar="MAPPING...", help="Mapping ids.")]
WhoOption = Annotated[str, typer.Option(help="Who decides.")]
NoteOption = Annotated[str | None, typer.Option(help="Why, optionally.")]
RevisionOption = Annotated[
    str,
    typer.Option(
        "--revision",
        help="The review revision you decided on, as `dma review show` prints it; refused "
        "if the review moved on since.",
    ),
]


@review_app.command("show")
def review_show(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    version: Annotated[
        int | None,
        typer.Option(help="Inspect an earlier spec version, read-only (default: the review)."),
    ] = None,
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Show the latest spec's mappings in review-priority order, the pending review actions,
    the revision to decide on and whether final approval would be refused. With --version,
    an earlier spec version as it was saved, for inspection only."""
    from dma.service import review

    with _service(config) as service:
        if version is not None:
            spec = service.get_spec(migration_id, version)
            typer.echo(
                f"spec v{spec.spec_version:03d} ({spec.origin}, {spec.status}), read-only: "
                "review actions apply to the latest version"
            )
            for m in spec.mappings:
                typer.echo(f"  {m.mapping_id}  {m.target}  {review.status_text(m)}")
            return
        state = service.review_state(migration_id)
        spec, preview = state.spec, state.preview
        by_id = {m.mapping_id: m for m in preview.mappings}
        typer.echo(
            f"spec v{spec.spec_version:03d} ({spec.origin}, {spec.status}): "
            f"{_plural(len(spec.mappings), 'mapping')}; revision {state.revision}"
        )
        for item in state.queue:
            m = by_id[item.mapping_id]
            score = "-" if m.evidence is None else str(m.evidence.score)
            typer.echo(
                f"  {m.mapping_id}  {m.target}  {review.status_text(m)}  score {score}, "
                f"{m.coverage_text}"
            )
            for r in m.mandatory_review:
                typer.echo(f"      {r}")
            if m.refinement:
                typer.echo(f"      refinement: {m.refinement}")
        ids = [e.approval_id for e in state.pending]
        pending = f"{_plural(len(ids), 'action')} ({', '.join(ids)})" if ids else "none"
        typer.echo(f"pending: {pending}")
        if state.final_approval_findings:
            typer.echo("final approval refused:")
            for f in state.final_approval_findings:
                typer.echo(f"  - {f}")
        else:
            typer.echo("final approval: ready")


@review_app.command("evidence")
def review_evidence(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    mapping_id: Annotated[str, typer.Argument(metavar="MAPPING")],
    version: Annotated[int | None, typer.Option(help="Spec version (default: the latest).")] = None,
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Inspect a mapping's evidence, read-only: the five signals, the sample counts, the
    pairs L5 judged and the competing candidates that ran."""
    from dma.service import review

    with _service(config) as service:
        spec = service.get_spec(migration_id, version)
        m = next((x for x in spec.mappings if x.mapping_id == mapping_id), None)
        if m is None:
            typer.echo(
                f"error: spec v{spec.spec_version:03d} has no mapping {mapping_id}", err=True
            )
            raise typer.Exit(1)
        for line in review.evidence_lines(m):
            typer.echo(line)


def _echo_action(entry: ApprovalEntry) -> None:
    typer.echo(
        f"{entry.approval_id}: {entry.action} {', '.join(entry.mapping_ids)} "
        "(pending; Save review commits it)"
    )


@review_app.command("approve")
def review_approve(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    mapping_ids: MappingIds,
    revision: RevisionOption,
    who: WhoOption = "user",
    note: NoteOption = None,
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Approve mappings of the latest spec version; recorded at once, saved by `commit`."""
    with _service(config) as service:
        _echo_action(
            service.approve_mappings(
                migration_id, mapping_ids, who=who, note=note, expected=revision
            )
        )


@review_app.command("reject")
def review_reject(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    mapping_ids: MappingIds,
    revision: RevisionOption,
    who: WhoOption = "user",
    note: NoteOption = None,
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Reject mappings: once saved, they never run and their columns are null."""
    with _service(config) as service:
        _echo_action(
            service.reject_mappings(
                migration_id, mapping_ids, who=who, note=note, expected=revision
            )
        )


@review_app.command("accept-representation")
def review_accept_representation(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    mapping_ids: MappingIds,
    revision: RevisionOption,
    justification: Annotated[
        str, typer.Option(help="Why these mappings' target quality is acceptable as it is.")
    ],
    who: WhoOption = "user",
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Approve mappings whose target quality is not clean, with a justification (ADR-0025)."""
    with _service(config) as service:
        _echo_action(
            service.accept_representation(
                migration_id, mapping_ids, who=who, justification=justification, expected=revision
            )
        )


@review_app.command("approve-provisional")
def review_approve_provisional(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    revision: RevisionOption,
    who: WhoOption = "user",
    note: NoteOption = None,
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Approve every provisionally accepted mapping."""
    with _service(config) as service:
        _echo_action(
            service.approve_all_provisional(migration_id, who=who, note=note, expected=revision)
        )


@review_app.command("commit")
def review_commit(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    revision: RevisionOption,
    who: WhoOption = "user",
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Save review: commit the pending actions as one new spec version."""
    with _service(config) as service:
        saved = service.save_review(migration_id, who=who, expected=revision)
        ids = saved.change_log[-1].approval_ids
        typer.echo(f"spec v{saved.spec_version:03d} ({saved.status}) saved with {', '.join(ids)}")


@review_app.command("approve-spec")
def review_approve_spec(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    revision: RevisionOption,
    who: WhoOption = "user",
    note: NoteOption = None,
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Final approval of the latest spec version: only an approved spec executes."""
    with _service(config) as service:
        approved = service.approve_spec(migration_id, who=who, note=note, expected=revision)
        (entry,) = approved.change_log[-1].approval_ids
        typer.echo(f"spec v{approved.spec_version:03d} approved ({entry})")


@job_app.command("list")
def job_list(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """List a migration's jobs, newest first."""
    with _service(config) as service:
        jobs = service.list_jobs(migration_id)
        if not jobs:
            typer.echo("no jobs yet")
        for job in jobs:
            typer.echo(_job_line(job))


@job_app.command("show")
def job_show(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    job_id: Annotated[str, typer.Argument(metavar="JOB")],
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Show a job's status and its log."""
    with _service(config) as service:
        job = service.get_job(migration_id, job_id)
        typer.echo(_job_line(job))
        typer.echo(service.job_log(migration_id, job_id).rstrip())


def _job_line(job: Job) -> str:
    line = f"{job.job_id}  {job.kind}  {job.status}"
    return f"{line}: {job.error}" if job.error else line


@run_app.command("list")
def run_list(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """List a migration's runs, newest first."""
    with _service(config) as service:
        runs = service.list_runs(migration_id)
        if not runs:
            typer.echo("no runs yet")
        for run in runs:
            typer.echo(f"{run.run_id}  {run.status or '-'}")


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    return f"{count} {singular if count == 1 else (plural or singular + 's')}"


@eval_app.command("run")
def eval_run(
    profile: Annotated[
        str, typer.Option(help="Benchmark profile: fixture (committed), or sample (data dir).")
    ] = "fixture",
    suite: Annotated[
        Path | None, typer.Option(help="The frozen reference suite (default: eval_suite).")
    ] = None,
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Score the agent and the name baseline against the frozen reference suite: fixed-target
    mapping accuracy, golden-record cells, injected-fault recall, drift verdicts, and error
    recall and flag precision (simulated review, assisted mode). LLM stages follow the
    configured cache mode. Writes counts and metadata to the results folder and the failing
    examples to the data directory."""
    from dma.evaluation.harness import EvaluationError, default_inputs, run_evaluation

    with _service(config) as service:
        suite = suite or service.settings.config.eval_suite
        if suite is None:
            typer.echo("error: no suite: pass --suite or set eval_suite in dma.yaml", err=True)
            raise typer.Exit(1)
        try:
            inputs = default_inputs(
                suite.resolve(),
                profile,
                service.settings.config.data_dir,
                results_dir=service.settings.config.eval_results,
            )
            written = run_evaluation(service, inputs)
        except EvaluationError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(1) from None
        typer.echo(written.markdown.read_text(encoding="utf-8").rstrip())
        if written.results.kind != "canonical":
            typer.echo(
                f"\nnot a benchmark result ({written.results.provenance} LLM outputs"
                + (", custom inputs" if written.results.freeze_sha256 is None else "")
                + "): written apart from the committed results"
            )
        typer.echo(f"\nresults: {written.json}\nfailing examples: {written.detail}")


@eval_app.command("design")
def eval_design(
    migration_id: str,
    profile: Annotated[
        str, typer.Option(help="The benchmark profile the migration's source is.")
    ] = "sample",
    spec_version: Annotated[
        int | None, typer.Option(help="Spec version (default: the latest).")
    ] = None,
    suite: Annotated[
        Path | None, typer.Option(help="The frozen reference suite (default: eval_suite).")
    ] = None,
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Score a saved spec's design and source coverage against the reference suite, by
    semantic identity (ADR-0025): no LLM call, nothing written. For a migration whose source
    is a benchmark profile's source; not a benchmark result."""
    from dma.evaluation.benchmark import load_prerequisites
    from dma.evaluation.harness import PREREQUISITES, design_metrics
    from dma.evaluation.reference import load_suite

    with _service(config) as service:
        suite_dir = suite or service.settings.config.eval_suite
        if suite_dir is None:
            typer.echo("error: no suite: pass --suite or set eval_suite in dma.yaml", err=True)
            raise typer.Exit(1)
        pre = load_prerequisites((suite_dir / PREREQUISITES).read_text(encoding="utf-8"))
        if profile not in pre.profiles:
            known = ", ".join(sorted(pre.profiles))
            typer.echo(f"error: no benchmark profile {profile!r}; known: {known}", err=True)
            raise typer.Exit(1)
        spec = service.get_spec(migration_id, spec_version)
        _, measured = design_metrics(
            service, migration_id, spec, load_suite(suite_dir), pre, profile
        )
        typer.echo(
            f"{migration_id} spec v{spec.spec_version:03d} ({spec.status}), profile {profile}"
        )
        typer.echo("\n| Metric | Result | Note |\n| --- | --- | --- |")
        for _, title, score, note in measured:
            typer.echo(f"| {title} | {score.numerator} of {score.denominator} | {note} |")
        for metric_id, _, score, _ in measured:
            for failure in score.failures:
                typer.echo(f"{metric_id}: {failure}")
