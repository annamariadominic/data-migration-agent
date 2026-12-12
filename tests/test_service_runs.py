"""Running a spec on a batch: readiness gate, run folder and run record (issue #8).

The package itself runs in the e2e tier; here the subprocess is replaced at the process
boundary by a fake that writes what a finished package would.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from dma.service import RunNotFound, SpecNotReady, Upload
from dma.service import runs as runs_module
from dma.workspace import RUN_ID

pytestmark = pytest.mark.unit

LINES = b'{"business_id": "a"}\n{"business_id": "b"}\n'


def _ready(service):
    m = service.create_migration("dev")
    batch = service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=LINES)])
    spec = service.use_dev_spec(m.migration_id, batch.batch_id)
    return m, batch, spec


def _execute(service, fake):
    """Run through the executor directly: the unit-tier contract stub has no fields, so the
    readiness gate in Service.run_pipeline would refuse the dev spec."""
    m, batch, spec = _ready(service)
    original = runs_module._run_package
    runs_module._run_package = fake
    try:
        return m, runs_module.execute(
            service.workspace,
            service.get_migration(m.migration_id),
            spec,
            batch,
            service.get_contract(m.migration_id, batch.batch_id),
            "delta",
        )
    finally:
        runs_module._run_package = original


def _finished(exit_code: int, tables: dict):
    def fake(package):
        run_dir = package.parent
        report = {
            "run_id": run_dir.name,
            "batch_id": "x",
            "spec_version": 1,
            "status": {0: "published", 2: "partially_published"}.get(exit_code, "failed"),
            "exit_code": exit_code,
            "tables": {
                name: {"path": str(run_dir / "staging" / name), **t} if "path" not in t else t
                for name, t in tables.items()
            },
        }
        (run_dir / "report.json").write_text(json.dumps(report))
        return subprocess.CompletedProcess([], exit_code, "out\n", "err\n")

    return fake


def test_a_spec_that_cannot_run_is_refused_before_any_run_folder_exists(service):
    m, batch, _ = _ready(service)

    with pytest.raises(SpecNotReady, match="business_id is not in the contract"):
        service.run_pipeline(m.migration_id, batch.batch_id)
    assert service.list_runs(m.migration_id) == []
    assert not any((service.workspace.migration_dir(m.migration_id) / "runs").iterdir())


def test_a_run_is_recorded_with_its_exit_code_timings_and_package(service):
    tables = {
        "bronze": {"layer": "bronze", "status": "published", "row_count": 2},
        "business": {"layer": "silver", "status": "failed", "reason": "boom"},
    }
    m, run = _execute(service, _finished(2, tables))

    assert RUN_ID.fullmatch(run.run_id)
    assert run.status == "partially_published" and run.exit_code == 2
    assert run.spec_version == 1 and run.code_hash and run.duration_seconds is not None
    assert service.list_runs(m.migration_id) == [run]
    assert service.get_run(m.migration_id, run.run_id) == run
    report = service.get_report(m.migration_id, run.run_id)
    assert report is not None and report.tables["business"].reason == "boom"
    files = service.list_generated_files(m.migration_id, run.run_id)
    assert {"config.yaml", "run_pipeline.py", "silver.py", "dma_runtime/VERSION"} <= set(files)
    silver = service.read_generated_file(m.migration_id, run.run_id, "silver.py")
    assert "def plan_business(" in silver
    run_dir = service.workspace.run_dir(m.migration_id, run.run_id)
    config = service.read_generated_file(m.migration_id, run.run_id, "config.yaml")
    assert f"run_dir: {run_dir}" in config
    assert json.loads((run_dir / "spec.json").read_text())["spec_version"] == 1
    assert (run_dir / "pipeline.log").read_text() == "out\nerr\n"


def test_a_pipeline_that_dies_without_a_report_is_a_failed_run(service):
    def crash(package):
        return subprocess.CompletedProcess([], 1, "", "Traceback ...\nJava gateway exited\n")

    m, run = _execute(service, crash)

    assert run.status == "failed" and run.exit_code == 1
    assert run.error is not None and "Java gateway exited" in run.error
    assert service.get_report(m.migration_id, run.run_id) is None


def test_a_report_naming_a_table_outside_the_run_folder_fails_the_run(service, tmp_path):
    tables = {
        "bronze": {"layer": "bronze", "status": "published", "path": str(tmp_path / "elsewhere")}
    }
    _, run = _execute(service, _finished(0, tables))

    assert run.status == "failed"
    assert run.error is not None and "outside the run folder" in run.error


def test_unknown_or_malformed_run_ids_are_not_found(service):
    m, _, _ = _ready(service)
    for run_id in ("20261208T120000Z-abc123", "../../etc", "x"):
        with pytest.raises(RunNotFound):
            service.get_run(m.migration_id, run_id)
    other, run = _execute(service, _finished(0, {}))
    with pytest.raises(FileNotFoundError):
        service.read_generated_file(other.migration_id, run.run_id, "../run.json")


def test_a_run_that_cannot_start_is_still_recorded(service, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("ruff could not format generated silver.py")

    monkeypatch.setattr(runs_module, "generate_package", broken)
    m, run = _execute(service, _finished(0, {}))

    assert run.status == "failed" and run.code_hash is None
    assert run.error is not None and "ruff could not format" in run.error
    assert service.list_runs(m.migration_id) == [run]


def test_a_pipeline_that_hangs_is_stopped_and_recorded_as_failed(service):
    def hang(package):
        raise subprocess.TimeoutExpired("run_pipeline.py", runs_module.TIMEOUT_SECONDS)

    _, run = _execute(service, hang)

    assert run.status == "failed" and "did not finish" in (run.error or "")


def test_a_timeout_stops_the_whole_process_group_and_keeps_its_output(tmp_path, monkeypatch):
    """The runner and anything it started (Spark's JVM) stop together on a timeout."""
    import os
    import time

    pid_file = tmp_path / "child.pid"
    (tmp_path / "run_pipeline.py").write_text(
        "import subprocess, sys, time\n"
        f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "print('started', flush=True)\n"
        "time.sleep(60)\n"
    )
    monkeypatch.setattr(runs_module, "TIMEOUT_SECONDS", 2)

    with pytest.raises(subprocess.TimeoutExpired) as caught:
        runs_module._run_package(tmp_path)

    assert "started" in caught.value.output
    child = int(pid_file.read_text())
    time.sleep(0.5)
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)


def test_a_malformed_report_reads_as_no_report(service):
    tables = {"bronze": {"layer": "bronze", "status": "published"}}
    m, run = _execute(service, _finished(0, tables))
    run_dir = service.workspace.run_dir(m.migration_id, run.run_id)
    (run_dir / "report.json").write_text('{"run_id": ')

    assert service.get_report(m.migration_id, run.run_id) is None


def test_a_report_from_before_issue_9_keeps_its_failure_text():
    from dma.service import TableReport

    old = TableReport.model_validate({"layer": "silver", "status": "failed", "error": "boom"})
    assert old.reason == "boom"


def test_a_report_from_before_the_dedup_log_still_loads_and_a_new_one_reads_it():
    from dma.service import TableReport

    old = TableReport.model_validate(
        {"layer": "silver", "status": "published", "quarantined": 2, "deduplicated": 1}
    )
    assert (old.dedup_log, old.parent_quarantined, old.parent_deduplicated) == (None, None, None)
    new = TableReport.model_validate(
        {
            "layer": "silver",
            "status": "published",
            "deduplicated": 3,
            "parent_deduplicated": 2,
            "dedup_log": {
                "path": "staging/dedup_log/item",
                "row_count": 3,
                "reasons": {"duplicate": 1, "parent_deduplicated:order": 2},
            },
        }
    )
    assert new.dedup_log is not None
    assert (new.parent_deduplicated, new.dedup_log.path, new.dedup_log.row_count) == (
        2,
        "staging/dedup_log/item",
        3,
    )
    assert new.dedup_log.reasons == {"duplicate": 1, "parent_deduplicated:order": 2}
