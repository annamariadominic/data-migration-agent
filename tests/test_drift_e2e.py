"""E2E: drift runs on the fixture's scenario batches (issue #25, ADR-0019).

One migration on the Yelp-like fixture with the hand-written categories spec approved and run;
each scenario batch from `examples/fixtures/drift/` is then registered in it and run with the
same generated code. The expected verdicts come from the scenarios' sidecar.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from test_pipeline_e2e import FIXTURE, REPO, _config, _rerun

pytestmark = pytest.mark.e2e

SPEC = REPO / "examples" / "specs" / "business_categories_dev.json"
DRIFT = REPO / "examples" / "fixtures" / "drift"
SIDECAR = yaml.safe_load((DRIFT / "yelp_like_50.drift.yaml").read_text())
SCENARIOS = {s["id"]: s for s in SIDECAR["scenarios"]}


@pytest.fixture(scope="module")
def migration(tmp_path_factory):
    from dma.service import open_service

    root = tmp_path_factory.mktemp("drift")
    service = open_service(_config(root, dev_spec=SPEC), env_file=None)
    migration, batch = service.start_migration("drift", paths=[FIXTURE])
    assert batch is not None
    service.use_dev_spec(migration.migration_id, batch.batch_id)
    baseline = service.run_pipeline(migration.migration_id, batch.batch_id)
    assert baseline.status == "published", baseline.error
    batches = {
        name: service.register_files(migration.migration_id, [DRIFT / s["file"]]).batch_id
        for name, s in SCENARIOS.items()
    }
    return service, migration.migration_id, baseline, batches


def _report(service, migration_id: str, run_id: str):
    report = service.get_report(migration_id, run_id)
    assert report is not None
    return report


def _package(service, migration_id: str, run_id: str) -> Path:
    return service.workspace.run_dir(migration_id, run_id) / "generated"


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_each_scenario_gets_the_drift_its_sidecar_expects(migration, scenario):
    service, migration_id, _, batches = migration
    expected = SCENARIOS[scenario]
    report = service.get_drift_report(migration_id, batches[scenario])
    assert report is not None

    assert report.verdict == expected["verdict"]
    assert [{"path": c.path, "change": c.change} for c in report.changes] == expected["changes"]
    assert [{"removed": c.removed, "added": c.added} for c in report.rename_candidates] == expected[
        "rename_candidates"
    ]
    assert sorted(report.blocked_tables) == expected["blocked_tables"]


def test_the_incompatible_batch_is_refused_and_leaves_no_run(migration):
    from dma.service import SpecNotReady

    service, migration_id, _, batches = migration
    runs_before = len(service.list_runs(migration_id))
    with pytest.raises(SpecNotReady, match="root entity business is blocked"):
        service.run_pipeline(migration_id, batches["renamed_stars"])
    assert len(service.list_runs(migration_id)) == runs_before


@pytest.mark.parametrize("scenario", ["added_field", "review_count_as_string"])
def test_a_compatible_batch_publishes_every_table_with_the_same_code(migration, scenario):
    service, migration_id, baseline, batches = migration
    run = service.run_pipeline(migration_id, batches[scenario])

    assert (run.status, run.exit_code) == ("published", 0), run.error
    assert run.code_hash == baseline.code_hash
    report = _report(service, migration_id, run.run_id)
    assert {t.status for t in report.tables.values()} == {"published"}


def test_the_renamed_categories_batch_blocks_its_tables_and_publishes_the_rest(migration):
    service, migration_id, baseline, batches = migration
    batch_id = batches["renamed_categories"]
    drift = service.get_drift_report(migration_id, batch_id)
    assert drift is not None
    run = service.run_pipeline(migration_id, batch_id)

    assert (run.status, run.exit_code) == ("partially_published", 2), run.error
    assert run.code_hash == baseline.code_hash
    package = _package(service, migration_id, run.run_id)
    config = yaml.safe_load((package / "config.yaml").read_text())
    assert config["blocked_tables"] == drift.blocked_tables
    assert config["parse_schema"] == "parse_schema.json"
    baseline_package = _package(service, migration_id, baseline.run_id)
    for name in ("silver.py", "gold.py", "run_pipeline.py", "contract_schema.json"):
        assert (package / name).read_bytes() == (baseline_package / name).read_bytes(), name

    report = _report(service, migration_id, run.run_id)
    statuses = {name: t.status for name, t in report.tables.items()}
    assert statuses == {
        "bronze": "published",
        "business": "published",
        "open_business_by_state": "published",
        "business_category": "blocked",
        "business_by_category": "blocked",
    }
    for name in ("business_category", "business_by_category"):
        table = report.tables[name]
        assert table.reason == f"{drift.blocked_tables[name]}; not processed: 50 records"
        assert table.path is None
    published = json.loads((package.parent / "published.json").read_text())
    assert sorted(n for n, t in published.items() if t["status"] == "published") == [
        "bronze",
        "business",
        "open_business_by_state",
    ]


def _is_open(spark, path: str) -> dict[str, object]:
    rows = spark.read.format("delta").load(path).select("business_id", "is_open").collect()
    return {r["business_id"]: r["is_open"] for r in rows}


def _source_is_open(file: Path) -> dict[str, object]:
    values = {}
    for line in file.read_text().splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        values[record["business_id"]] = record.get("is_open")
    return values


def test_a_widened_batch_publishes_with_no_new_nulls(migration, spark, tmp_path):
    service, migration_id, baseline, batches = migration
    run = service.run_pipeline(migration_id, batches["widened_is_open"])

    assert (run.status, run.exit_code) == ("published", 0), run.error
    assert run.code_hash == baseline.code_hash
    package = _package(service, migration_id, run.run_id)
    widened = json.loads((package / "parse_schema.json").read_text())
    assert next(f["type"] for f in widened["fields"] if f["name"] == "is_open") == "double"

    source = _source_is_open(DRIFT / SCENARIOS["widened_is_open"]["file"])
    report = _report(service, migration_id, run.run_id)
    loaded = _is_open(spark, report.tables["business"].path or "")
    baseline_loaded = _is_open(
        spark, _report(service, migration_id, baseline.run_id).tables["business"].path or ""
    )
    assert loaded == baseline_loaded  # the same rows, with the same values
    assert all(loaded[b] is not None for b in loaded if source[b] is not None)

    # the same code with the approved contract's schema nulls every widened value
    code, before, stderr = _rerun(
        package, tmp_path / "unwidened", cwd=package, parse_schema="contract_schema.json"
    )
    assert code in (0, 2), stderr
    unwidened = _is_open(spark, before["tables"]["business"]["path"])
    assert sum(v is None for v in unwidened.values()) > sum(v is None for v in loaded.values())
