"""Reading a run's written tables without Spark: Delta replay, Parquet, dedup pairs, the zip."""

from __future__ import annotations

import io
import json
import zipfile
from urllib.parse import unquote

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from dma.service import RunNotFound
from dma.service import tables as t

pytestmark = pytest.mark.unit

RUN_ID = "20261208T100000Z-abcdef"


def _delta(folder, commits):
    """A Delta table: one parquet file per name, and commits of add/remove actions."""
    log = folder / "_delta_log"
    log.mkdir(parents=True)
    for version, actions in enumerate(commits):
        lines = []
        for kind, name, rows in actions:
            if kind == "add":
                pq.write_table(pa.table(rows), folder / unquote(name))
            lines.append(json.dumps({kind: {"path": name}}))
        (log / f"{version:020d}.json").write_text("\n".join(lines) + "\n")


def test_delta_replay_reads_only_files_still_in_the_table(tmp_path):
    _delta(
        tmp_path,
        [
            [("add", "a.parquet", {"x": [1, 2]}), ("add", "b.parquet", {"x": [3]})],
            [("remove", "a.parquet", None), ("add", "c%20d.parquet", {"x": [4]})],  # URL-encoded
        ],
    )
    assert [p.name for p in t.data_files(tmp_path)] == ["b.parquet", "c d.parquet"]
    assert sorted(t.read_table(tmp_path)["x"].to_pylist()) == [3, 4]
    assert t.read_table(tmp_path, limit=1).num_rows == 1


def test_plain_parquet_is_read_and_an_empty_folder_refused(tmp_path):
    pq.write_table(pa.table({"x": [1]}), tmp_path / "part-0.parquet")
    pq.write_table(pa.table({"x": [2]}), tmp_path / "part-1.parquet")
    assert t.read_table(tmp_path)["x"].to_pylist() == [1, 2]
    with pytest.raises(t.TableUnreadable):
        t.read_table(tmp_path / "nothing")


def test_each_discarded_row_is_paired_with_the_row_that_kept_its_key():
    silver = pa.table({"id": ["a", "b"], "tag": ["x", "x"], "_src_pos": [1, 3]})
    discarded = [
        {"id": "b", "tag": "x", "_src_pos": 6, "_reason": "duplicate: key held"},
        {"id": "z", "tag": "x", "_src_pos": 9, "_disposition": "duplicate"},
    ]
    first, second = t.dedup_pairs(discarded, silver, ("id", "tag"))
    assert first.kept == {"id": "b", "tag": "x", "_src_pos": 3}
    assert first.reason == "duplicate: key held"
    assert second.kept is None and second.reason == "duplicate"  # never guessed


@pytest.fixture
def run(service):
    """A run with a published gold table, a silver table and its dedup log."""
    m = service.create_migration("tables")
    mid = m.migration_id
    run_dir = service.workspace.migration_dir(mid) / "runs" / RUN_ID
    staging = run_dir / "staging"
    _delta(
        staging / "gold" / "summary", [[("add", "p.parquet", {"city": ["A", "B"], "n": [2, 5]})]]
    )
    _delta(staging / "silver" / "item", [[("add", "p.parquet", {"id": ["k"], "v": [1]})]])
    (run_dir / "generated" / "__pycache__").mkdir(parents=True)
    (run_dir / "generated" / "__pycache__" / "silver.cpython-311.pyc").write_bytes(b"\0")
    (run_dir / "generated" / "silver.py").write_text("x = 1\n")
    (run_dir / "generated" / "dma_runtime").mkdir()
    (run_dir / "generated" / "dma_runtime" / "ops.py").write_text("y = 2\n")
    ledger = {
        "target_table": ["item", "item", "item", "tag"],
        "outcome": ["all_loaded", "all_loaded", "mixed", "all_loaded"],
    }
    _delta(staging / "ledger", [[("add", "p.parquet", ledger)]])
    (run_dir / "run.json").write_text(json.dumps({"run_id": RUN_ID, "status": "published"}))
    tables = {
        "summary": {"layer": "gold", "status": "published", "row_count": 2},
        "item": {"layer": "silver", "status": "published", "row_count": 1},
        "broken": {"layer": "gold", "status": "failed", "reason": "boom"},
    }
    report = {"run_id": RUN_ID, "batch_id": "b", "spec_version": 1, "status": "published"}
    report |= {"exit_code": 0, "ledger": {"status": "written", "row_count": 4}}
    (run_dir / "report.json").write_text(json.dumps(report | {"tables": tables}))
    return service, mid


def test_a_published_table_is_read_whole_and_others_are_refused(run):
    service, mid = run
    table = service.read_run_table(mid, RUN_ID, "summary")
    assert table.to_pylist() == [{"city": "A", "n": 2}, {"city": "B", "n": 5}]
    for name in ("broken", "absent", "../silver/item"):
        with pytest.raises(RunNotFound):
            service.read_run_table(mid, RUN_ID, name)


def test_the_package_zip_holds_every_generated_file_but_bytecode(run):
    service, mid = run
    names = zipfile.ZipFile(io.BytesIO(service.generated_package_zip(mid, RUN_ID))).namelist()
    assert sorted(names) == [f"{mid}-{RUN_ID}/dma_runtime/ops.py", f"{mid}-{RUN_ID}/silver.py"]


def test_the_ledger_is_counted_by_table_and_outcome(run):
    service, mid = run
    assert service.ledger_outcomes(mid, RUN_ID) == [
        {"table": "item", "outcome": "all_loaded", "records": 2},
        {"table": "item", "outcome": "mixed", "records": 1},
        {"table": "tag", "outcome": "all_loaded", "records": 1},
    ]
