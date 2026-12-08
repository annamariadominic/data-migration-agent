"""`dma migration`, `dma batch` and `dma run` call the service and print what it returns."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from dma.cli import app

pytestmark = pytest.mark.unit

runner = CliRunner()
LINES = b'{"a": 1}\n{"a": 2}\nbad\n'


def _run(config_path, *args):
    return runner.invoke(app, [*args, "--config", str(config_path)])


def test_migration_new_and_list(config_path, service):
    result = _run(config_path, "migration", "new", "Yelp businesses", "--objective", "one row")
    assert result.exit_code == 0, result.output
    (migration,) = service.list_migrations()
    assert migration.migration_id in result.output
    assert migration.objective_text == "one row"

    listed = _run(config_path, "migration", "list")
    assert listed.exit_code == 0
    assert migration.migration_id in listed.output and "Yelp businesses" in listed.output


def test_migration_list_when_empty(config_path):
    result = _run(config_path, "migration", "list")
    assert result.exit_code == 0 and "no migrations" in result.output


def test_batch_add_references_files_and_is_idempotent(config_path, service, tmp_path):
    m = service.create_migration("cli")
    path = tmp_path / "datadir" / "one.jsonl"
    path.write_bytes(LINES)

    first = _run(config_path, "batch", "add", m.migration_id, str(path))
    assert first.exit_code == 0, first.output
    (batch,) = service.list_batches(m.migration_id)
    assert batch.batch_id in first.output
    assert "3 records" in first.output and "1 parse error" in first.output
    assert batch.files[0].origin == "referenced"

    again = _run(config_path, "batch", "add", m.migration_id, str(path))
    assert again.exit_code == 0 and "already registered" in again.output


def test_batch_add_copy(config_path, service, tmp_path):
    m = service.create_migration("cli")
    path = tmp_path / "datadir" / "one.jsonl"
    path.write_bytes(LINES)
    result = _run(config_path, "batch", "add", m.migration_id, str(path), "--copy")
    assert result.exit_code == 0, result.output
    assert service.list_batches(m.migration_id)[0].files[0].origin == "copied"


def test_errors_are_messages_not_tracebacks(config_path, tmp_path):
    result = _run(config_path, "batch", "add", "nope", str(tmp_path / "x.jsonl"))
    assert result.exit_code == 1
    assert "nope" in result.output and "Traceback" not in result.output

    result = _run(config_path, "run", "list", "nope")
    assert result.exit_code == 1 and "nope" in result.output


def test_run_list(config_path, service, tmp_path):
    m = service.create_migration("runs")
    empty = _run(config_path, "run", "list", m.migration_id)
    assert empty.exit_code == 0 and "no runs" in empty.output

    run_dir = tmp_path / "ws" / "migrations" / m.migration_id / "runs" / "20261208T100000Z-aaaaaa"
    run_dir.mkdir()
    (run_dir / "run.json").write_text(
        json.dumps({"run_id": "20261208T100000Z-aaaaaa", "status": "published"})
    )
    listed = _run(config_path, "run", "list", m.migration_id)
    assert listed.exit_code == 0
    assert "20261208T100000Z-aaaaaa" in listed.output and "published" in listed.output


def test_ui_starts_streamlit_with_the_config(config_path, monkeypatch):
    calls = []

    def fake_call(command, env):
        calls.append((command, env))
        return 0

    monkeypatch.setattr("subprocess.call", fake_call)
    result = runner.invoke(app, ["ui", "--config", str(config_path), "--port", "8600"])
    assert result.exit_code == 0, result.output
    ((command, env),) = calls
    assert command[1:4] == ["-m", "streamlit", "run"]
    assert command[4].endswith("dma/ui/app.py") and command[-2:] == ["--server.port", "8600"]
    assert env["DMA_CONFIG"] == str(config_path.resolve())


def test_batch_verify(config_path, service, tmp_path):
    import os

    m = service.create_migration("verify")
    path = tmp_path / "datadir" / "one.jsonl"
    path.write_bytes(LINES)
    batch = service.register_files(m.migration_id, [path])

    ok = _run(config_path, "batch", "verify", m.migration_id, batch.batch_id)
    assert ok.exit_code == 0, ok.output
    assert f"batch {batch.batch_id}: 1 file unchanged" in ok.output

    stat = path.stat()
    path.write_bytes(LINES.replace(b"1", b"9"))
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert _run(config_path, "batch", "verify", m.migration_id, batch.batch_id).exit_code == 0
    changed = _run(config_path, "batch", "verify", m.migration_id, batch.batch_id, "--full-rehash")
    assert changed.exit_code == 1 and "one.jsonl" in changed.output

    missing = _run(config_path, "batch", "verify", m.migration_id, "0" * 16)
    assert missing.exit_code == 1 and "0" * 16 in missing.output


def test_a_bad_config_is_a_message_not_a_traceback(tmp_path):
    missing = runner.invoke(app, ["migration", "list", "--config", str(tmp_path / "nope.yaml")])
    assert missing.exit_code == 1 and "nope.yaml" in missing.output
    assert isinstance(missing.exception, SystemExit)

    broken = tmp_path / "broken.yaml"
    broken.write_text("workspace: [unclosed\n")
    result = runner.invoke(app, ["migration", "list", "--config", str(broken)])
    assert result.exit_code == 1 and "broken.yaml" in result.output
    assert isinstance(result.exception, SystemExit)


@pytest.mark.usefixtures("flat_contracts")
def test_batch_add_shows_the_drift_from_the_approved_spec(config_path, service, tmp_path):
    m = service.create_migration("cli")
    record = {"business_id": "a", "name": "A", "city": "Reno", "stars": 4.5, "is_open": 1}
    first = tmp_path / "datadir" / "one.jsonl"
    first.write_text(json.dumps(record) + "\n")
    batch = service.register_files(m.migration_id, [first])
    service.use_dev_spec(m.migration_id, batch.batch_id)

    renamed = {**record, "rating_value": record["stars"]}
    del renamed["stars"]
    second = tmp_path / "datadir" / "two.jsonl"
    second.write_text(json.dumps(renamed) + "\n")
    result = _run(config_path, "batch", "add", m.migration_id, str(second))
    assert result.exit_code == 0, result.output
    assert "drift: incompatible" in result.output
    assert "stars -> rating_value" in result.output
    assert "blocked: business" in result.output
    assert "drift_report.json" in result.output
