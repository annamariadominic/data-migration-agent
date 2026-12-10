"""Running a spec on a batch: generate the package, run it as a subprocess, record the run.

Each run gets its own folder, `runs/<run_id>/`, holding the spec it ran (`spec.json`), the
generated package with its `config.yaml` (`generated/`; a drift run's also holds its
`parse_schema.json`), every table (`staging/`), the package's `report.json` and
`published.json`, and `run.json`, which the app writes last with the exit code and timings.
Every path the run writes resolves inside that folder.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import secrets
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from dma.codegen import (
    DRIFT_PARSE_SCHEMA,
    RunConfig,
    code_hash,
    generate_package,
    render_config,
    write_package,
)
from dma.service import batches
from dma.service.models import (
    Batch,
    DriftReport,
    Migration,
    RunReport,
    RunSummary,
    SourceContract,
)
from dma.spec.models import MigrationSpec
from dma.workspace import LANDING_DIR, LANDING_FILE, Workspace, write_json

GENERATED = "generated"
DRIFT_REPORT = "drift_report.json"  # a drift run's report, as the run used it
TIMEOUT_SECONDS = 60 * 60  # a run that hangs fails instead of holding the UI forever
RunStatus = Literal["published", "partially_published", "failed"]
# mirrors EXIT_CODES in the generated reconcile.py, which cannot import the app (ADR-0010)
EXIT_STATUS: dict[int, RunStatus] = {0: "published", 2: "partially_published"}


def new_run_id(now: datetime) -> str:
    return f"{now.astimezone(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"


def execute(
    workspace: Workspace,
    migration: Migration,
    spec: MigrationSpec,
    batch: Batch,
    contract: SourceContract,
    table_format: str,
    *,
    blocked_tables: dict[str, str] | None = None,
    drift_parse_schema: dict | None = None,
    drift_report: DriftReport | None = None,
) -> RunSummary:
    """Run `spec` on `batch` and return the recorded run; a failed run is recorded, not raised.

    The code is generated from `contract`, the one the spec is pinned to. A drift run passes
    the tables its drift blocks and its own parse schema; neither changes the code. Its drift
    report is kept as the run folder's `drift_report.json`, the batch's own may change later."""
    started = datetime.now(UTC)
    run_id, run_dir = _new_run_dir(workspace, migration.migration_id, started)
    drift_sha = None
    if drift_report is not None:
        drift_bytes = (
            json.dumps(drift_report.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
        ).encode()
        (run_dir / DRIFT_REPORT).write_bytes(drift_bytes)
        drift_sha = hashlib.sha256(drift_bytes).hexdigest()

    files: dict[str, bytes] = {}
    clock = time.monotonic()
    try:
        files = generate_package(spec, contract.spark_schema)
        config = RunConfig(
            run_id=run_id,
            migration_id=migration.migration_id,
            source_id=migration.source_id,
            batch_id=batch.batch_id,
            spec_version=spec.spec_version,
            table_format=table_format,
            landing=_landing(workspace, batch),
            sources=tuple(
                (str(batches.file_path(workspace, batch, f).resolve()), f.path, f.sha256)
                for f in batch.files
            ),
            run_dir=str(run_dir),
            blocked_tables=tuple(sorted((blocked_tables or {}).items())),
        )
        if drift_parse_schema is not None:
            config = dataclasses.replace(config, parse_schema=DRIFT_PARSE_SCHEMA)
        run_files = {"config.yaml": render_config(config)}
        if drift_parse_schema is not None:
            run_files[DRIFT_PARSE_SCHEMA] = (
                json.dumps(drift_parse_schema, indent=2, sort_keys=True) + "\n"
            ).encode()
        package = run_dir / GENERATED
        write_package({**files, **run_files}, package)
        (run_dir / "spec.json").write_text(spec.to_json(), encoding="utf-8")
        clock = time.monotonic()
        proc = _run_package(package)
    except subprocess.TimeoutExpired as exc:
        proc = subprocess.CompletedProcess([], 1, _text(exc.output), _text(exc.stderr))
        failure = f"the pipeline did not finish within {TIMEOUT_SECONDS} s and was stopped"
    except Exception as exc:  # recorded, not raised: the run folder always gets its run.json
        proc = subprocess.CompletedProcess([], 1, "", "")
        failure = f"the run could not start: {type(exc).__name__}: {exc}"
    else:
        failure = None
    duration = round(time.monotonic() - clock, 3)
    (run_dir / "pipeline.log").write_text(proc.stdout + proc.stderr, encoding="utf-8")

    status: RunStatus = EXIT_STATUS.get(proc.returncode, "failed")
    error = failure
    if failure is not None:
        status = "failed"
    else:
        try:
            report = _report(run_dir)
        except ValueError as exc:  # unreadable, or a table outside the run folder
            status, error = "failed", f"the run's report.json cannot be trusted: {exc}"
        else:
            if report is None:
                status = "failed"
                error = (
                    proc.stderr[-4000:] or f"the pipeline exited {proc.returncode} with no report"
                )
    summary = RunSummary(
        run_id=run_id,
        status=status,
        migration_id=migration.migration_id,
        batch_id=batch.batch_id,
        spec_version=spec.spec_version,
        code_hash=code_hash(files) if files else None,
        exit_code=proc.returncode,
        started_at=started,
        finished_at=datetime.now(UTC),
        duration_seconds=duration,
        error=error,
        drift_report_sha256=drift_sha,
    )
    write_json(run_dir / "run.json", summary.model_dump(mode="json"))
    return summary


def _new_run_dir(workspace: Workspace, migration_id: str, now: datetime) -> tuple[str, Path]:
    while True:
        run_id = new_run_id(now)
        folder = workspace.create_run_dir(migration_id, run_id)
        if folder is not None:
            return run_id, folder.resolve()


def _landing(workspace: Workspace, batch: Batch) -> str | None:
    folder = workspace.batch_dir(batch.migration_id, batch.batch_id) / LANDING_DIR
    return str(folder.resolve()) if (folder / LANDING_FILE).is_file() else None


def _run_package(package: Path) -> subprocess.CompletedProcess[str]:
    """`python run_pipeline.py --config config.yaml` in the package folder, as a user would.

    PYSPARK_PYTHON pins Spark's workers to this interpreter; PYTHONPATH is cleared so the
    package finds only its own modules and the vendored runtime.
    """
    env = {**os.environ, "PYSPARK_PYTHON": sys.executable, "PYTHONPATH": ""}
    command = [sys.executable, "run_pipeline.py", "--config", "config.yaml"]
    # its own process group, so a timeout stops the Spark JVM along with the Python runner
    proc = subprocess.Popen(
        command,
        cwd=package,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
        out, err = proc.communicate()
        raise subprocess.TimeoutExpired(command, TIMEOUT_SECONDS, output=out, stderr=err) from None
    return subprocess.CompletedProcess(command, proc.returncode, out, err)


def _text(stream: str | bytes | None) -> str:
    if isinstance(stream, bytes):
        return stream.decode("utf-8", errors="replace")
    return stream or ""


def _report(run_dir: Path) -> RunReport | None:
    """The package's report, if it wrote one whose every table lies inside the run folder."""
    path = run_dir / "report.json"
    if not path.is_file():
        return None
    report = RunReport.model_validate_json(path.read_bytes())
    for name, table in report.tables.items():
        if table.path is not None and not Path(table.path).resolve().is_relative_to(run_dir):
            raise ValueError(f"table {name} was written outside the run folder: {table.path}")
    return report
