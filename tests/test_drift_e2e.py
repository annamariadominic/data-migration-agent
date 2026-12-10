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


@pytest.mark.parametrize("scenario", ["renamed_categories", "categories_as_array", "mixed"])
def test_a_remap_batch_blocks_its_tables_and_publishes_the_rest(migration, scenario):
    service, migration_id, baseline, batches = migration
    batch_id = batches[scenario]
    drift = service.get_drift_report(migration_id, batch_id)
    assert drift is not None
    run = service.run_pipeline(migration_id, batch_id)

    assert (run.status, run.exit_code) == ("partially_published", 2), run.error
    assert run.code_hash == baseline.code_hash
    assert service.get_run_drift_report(migration_id, run.run_id) == drift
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


def test_a_type_change_is_named_as_the_reason_its_tables_are_blocked(migration):
    service, migration_id, _, batches = migration
    drift = service.get_drift_report(migration_id, batches["categories_as_array"])
    assert drift is not None
    assert drift.blocked_tables["business_category"] == (
        "categories changed type from string to array"
    )
    assert drift.blocked_tables["business_by_category"] == "built on blocked business_category"


def _batch_from_fixture(service, migration_id, tmp_path, name, lines):
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n")
    return service.register_files(migration_id, [path], copy=True).batch_id


def test_a_type_change_on_the_root_entity_is_refused(migration, tmp_path):
    from dma.service import SpecNotReady

    service, migration_id, _, _ = migration
    lines = []
    for line in FIXTURE.read_text().splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            lines.append(line)
            continue
        if isinstance(record.get("stars"), float):
            record["stars"] = str(record["stars"])
        lines.append(json.dumps(record))
    batch_id = _batch_from_fixture(service, migration_id, tmp_path, "stars_as_string.jsonl", lines)
    drift = service.get_drift_report(migration_id, batch_id)
    assert drift is not None and drift.verdict == "incompatible"
    assert drift.blocked_tables["business"] == "stars changed type from double to string"

    runs_before = len(service.list_runs(migration_id))
    with pytest.raises(SpecNotReady, match="root entity business is blocked"):
        service.run_pipeline(migration_id, batch_id)
    assert len(service.list_runs(migration_id)) == runs_before


def test_an_identical_schema_batch_with_mostly_parse_failures_is_refused(migration, tmp_path):
    from dma.service import SpecNotReady

    service, migration_id, baseline, _ = migration
    good = FIXTURE.read_text().splitlines()
    lines = good + [f'{{"business_id": "broken_{i}", ' for i in range(len(good) + 1)]
    batch_id = _batch_from_fixture(service, migration_id, tmp_path, "mostly_broken.jsonl", lines)
    contract = service.get_contract(migration_id, batch_id)
    assert (
        contract.schema_fingerprint
        == service.get_contract(migration_id, baseline.batch_id).schema_fingerprint
    )

    runs_before = len(service.list_runs(migration_id))
    with pytest.raises(SpecNotReady, match="of the records failed to parse"):
        service.run_pipeline(migration_id, batch_id)
    assert len(service.list_runs(migration_id)) == runs_before


_RUN_SPECIFIC = {"_ingest_id", "_batch_id", "_run_id"}  # differ by batch and run, not by row
_LEDGER_VALUES = (
    "expected_rows",
    "loaded_rows",
    "quarantined_rows",
    "deduplicated_rows",
    "excluded_rows",
    "outcome",
)


def _rows(spark, path: str) -> list[dict]:
    return [r.asDict(recursive=True) for r in spark.read.format("delta").load(path).collect()]


def _ordinals(spark, report) -> dict[str, int]:
    """Each ingest id of the run's batch to its source occurrence, through bronze."""
    bronze = report.tables["bronze"].path
    return {r["_ingest_id"]: r["_src_ordinal"] for r in _rows(spark, bronze)}


def _by_occurrence(rows: list[dict], ordinals: dict[str, int]) -> dict[int, dict]:
    """Rows keyed by their source occurrence (`_src_ordinal`), never by business_id, which
    the fixture repeats; each occurrence appears once. Ingest ids hash the batch's file, so
    the records a dedup winner merged are compared as occurrences too."""
    keyed: dict[int, dict] = {}
    for row in rows:
        assert row["_src_ordinal"] not in keyed
        values = {k: v for k, v in row.items() if k not in _RUN_SPECIFIC}
        if values.get("_merged_ingest_ids") is not None:
            values["_merged_ingest_ids"] = sorted(ordinals[i] for i in values["_merged_ingest_ids"])
        keyed[row["_src_ordinal"]] = values
    return keyed


def _gold_rows(spark, path: str | None) -> list[dict]:
    assert path
    rows = [{k: v for k, v in r.items() if k not in _RUN_SPECIFIC} for r in _rows(spark, path)]
    return sorted(rows, key=lambda r: json.dumps(r, sort_keys=True, default=str))


def _dispositions(spark, report) -> dict[tuple[int, str], tuple]:
    """The ledger's rows keyed by (source occurrence, table), through bronze's ingest ids."""
    assert report.ledger is not None and report.ledger.path
    ordinal = _ordinals(spark, report)
    return {
        (ordinal[r["ingest_id"]], r["target_table"]): tuple(r[c] for c in _LEDGER_VALUES)
        for r in _rows(spark, report.ledger.path)
    }


def _quarantined(spark, table) -> dict[int, tuple[str, ...]]:
    if table.quarantine is None or not table.quarantine.path:
        return {}
    return {
        r["_src_ordinal"]: tuple(sorted(r["_rule_ids"]))
        for r in _rows(spark, table.quarantine.path)
    }


@pytest.mark.parametrize("scenario", ["widened_is_open", "mixed"])
def test_a_widened_batch_loses_nothing_against_the_baseline(migration, spark, tmp_path, scenario):
    """Every source occurrence gets the disposition and the values it got on the baseline
    batch: no new nulls, no extra quarantine, the same deduplication."""
    service, migration_id, baseline, batches = migration
    run = service.run_pipeline(migration_id, batches[scenario])

    assert run.exit_code in (0, 2), run.error
    assert run.code_hash == baseline.code_hash
    package = _package(service, migration_id, run.run_id)
    widened = json.loads((package / "parse_schema.json").read_text())
    assert next(f["type"] for f in widened["fields"] if f["name"] == "is_open") == "double"

    report = _report(service, migration_id, run.run_id)
    before = _report(service, migration_id, baseline.run_id)
    now_ordinals, then_ordinals = _ordinals(spark, report), _ordinals(spark, before)
    business = _by_occurrence(_rows(spark, report.tables["business"].path or ""), now_ordinals)
    assert business == _by_occurrence(
        _rows(spark, before.tables["business"].path or ""), then_ordinals
    )
    assert any(r.get("_merged_ingest_ids") for r in business.values())  # dedup did merge
    assert _quarantined(spark, report.tables["business"]) == _quarantined(
        spark, before.tables["business"]
    )
    gold = "open_business_by_state"
    assert _gold_rows(spark, report.tables[gold].path) == _gold_rows(
        spark, before.tables[gold].path
    )
    published = {n for n, t in report.tables.items() if t.status == "published" and n != "bronze"}
    now = _dispositions(spark, report)
    then = _dispositions(spark, before)
    assert {k: v for k, v in now.items() if k[1] in published} == {
        k: v for k, v in then.items() if k[1] in published
    }

    # each source occurrence's is_open, as written in the batch, reads as it did
    source = {
        r["_src_ordinal"]: json.loads(r["_raw"])
        for r in _rows(spark, report.tables["bronze"].path or "")
        if r["_parse_error"] is None
    }
    checked = 0
    for ordinal, row in business.items():
        value = source[ordinal].get("is_open")
        if value is not None:
            assert isinstance(value, float), ordinal  # the batch really holds doubles
            assert row["is_open"] is (value != 0), ordinal
            checked += 1
    assert checked > 0

    # the same code with the approved contract's schema nulls every widened value
    code, unwidened, stderr = _rerun(
        package, tmp_path / "unwidened", cwd=package, parse_schema="contract_schema.json"
    )
    assert code in (0, 2), stderr
    rows = _by_occurrence(_rows(spark, unwidened["tables"]["business"]["path"]), now_ordinals)
    assert sum(r["is_open"] is None for r in rows.values()) > sum(
        r["is_open"] is None for r in business.values()
    )


def test_drift_blocking_comes_before_source_and_join_dependencies(tmp_path):
    """#51 with #50: a table the drift report blocks is blocked for that reason first; a gold
    table drift leaves alone is still blocked when its source or join dimension did not
    publish."""
    from test_pipeline_e2e import DEV_SPEC, _run, _with_status_child

    from dma.service import open_service

    spec_path = tmp_path / "joined.json"
    spec_path.write_text(json.dumps(_with_status_child(json.loads(DEV_SPEC.read_text()))))
    service = open_service(_config(tmp_path / "svc", dev_spec=spec_path), env_file=None)
    migration, _, run = _run(service, FIXTURE)
    assert run.status == "published", run.error
    package = service.workspace.run_dir(migration.migration_id, run.run_id) / "generated"

    # drift blocks the join's source entity only: its gold is blocked through the dependency
    code, report, stderr = _rerun(
        package, tmp_path / "child", cwd=package, blocked_tables={"business_status": "drifted"}
    )
    assert code == 2, stderr
    tables = report["tables"]
    assert tables["business_status"]["reason"] == "drifted; not processed: 50 records"
    assert tables["status_by_state"]["status"] == "blocked"
    assert tables["status_by_state"]["reason"] == (
        "business_status did not publish; not processed: 50 records"
    )
    assert tables["business"]["status"] == "published"
    assert tables["open_business_by_state"]["status"] == "published"

    # drift names the joined gold table itself: its own reason wins, though both inputs publish
    code, report, stderr = _rerun(
        package, tmp_path / "gold", cwd=package, blocked_tables={"status_by_state": "drifted"}
    )
    assert code == 2, stderr
    tables = report["tables"]
    assert tables["status_by_state"]["reason"] == "drifted; not processed: 50 records"
    assert tables["business_status"]["status"] == "published"
    assert tables["business"]["status"] == "published"

    # drift blocks the join dimension and the gold table: drift's reason, not the dependency's
    code, report, stderr = _rerun(
        package,
        tmp_path / "dimension",
        cwd=package,
        blocked_tables={"business": "dimension drifted", "status_by_state": "built on business"},
    )
    assert code in (1, 2), stderr
    tables = report["tables"]
    assert tables["business"]["reason"] == "dimension drifted; not processed: 50 records"
    assert tables["status_by_state"]["reason"] == "built on business; not processed: 50 records"
    assert tables["business_status"]["reason"] == (
        "business did not publish; not processed: 50 records"
    )
