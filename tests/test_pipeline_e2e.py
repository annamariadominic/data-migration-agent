"""E2E: a hand-written spec becomes a standalone package that publishes bronze, silver and gold.

One service run on the Yelp-like fixture is shared by the module; the other tests run its
generated package again by hand, as a user would, with a changed config.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.e2e

REPO = Path(__file__).resolve().parents[1]
FIXTURE = REPO / "examples" / "fixtures" / "yelp_like_50.jsonl"
DEV_SPEC = REPO / "examples" / "specs" / "business_dev.json"


def _config(root: Path, dev_spec: Path = DEV_SPEC) -> Path:
    text = (REPO / "dma.yaml").read_text()
    for key, value in (
        ("workspace", root / "ws"),
        ("data_dir", root / "data"),
        ("dev_spec", dev_spec),
    ):
        text, swaps = re.subn(
            rf"^{key}:.*$", lambda _, line=f"{key}: {value}": line, text, flags=re.M
        )
        assert swaps == 1
    (root / "data").mkdir(parents=True, exist_ok=True)
    path = root / "dma.yaml"
    path.write_text(text)
    return path


def _run(service, data: Path):
    migration, batch = service.start_migration("e2e", paths=[data])
    assert batch is not None
    service.use_dev_spec(migration.migration_id, batch.batch_id)
    return migration, batch, service.run_pipeline(migration.migration_id, batch.batch_id)


@pytest.fixture(scope="module")
def published(tmp_path_factory):
    from dma.service import open_service

    root = tmp_path_factory.mktemp("e2e")
    service = open_service(_config(root), env_file=None)
    migration, batch, run = _run(service, FIXTURE)
    return service, migration, batch, run


def _package(published) -> Path:
    service, migration, _, run = published
    return service.workspace.run_dir(migration.migration_id, run.run_id) / "generated"


def _rerun(package: Path, out: Path, cwd: Path, **changes) -> tuple[int, dict, str]:
    """Run the package standalone with a copy of its config, writing into `out`."""
    config = yaml.safe_load((package / "config.yaml").read_text())
    config.update(run_dir=str(out), staging=str(out / "staging"), **changes)
    out.mkdir(parents=True)
    (out / "config.yaml").write_text(yaml.safe_dump(config))
    env = {**os.environ, "PYSPARK_PYTHON": sys.executable, "PYTHONPATH": ""}
    command = [
        sys.executable,
        str(package / "run_pipeline.py"),
        "--config",
        str(out / "config.yaml"),
    ]
    proc = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True)
    report = (
        json.loads((out / "report.json").read_text()) if (out / "report.json").is_file() else {}
    )
    return proc.returncode, report, proc.stderr


SIDECAR = REPO / "examples" / "fixtures" / "yelp_like_50.cases.yaml"

# planted case -> the rule its record is quarantined under (asserted through the sidecar)
QUARANTINED = {
    "malformed_json": "parse_error",
    "null_business_id": "r-001",
    "out_of_range_stars": "r-002",
    "malformed_value": "transform_failed:m-010:cast",
}


def test_the_dev_spec_publishes_bronze_and_the_business_entity(published):
    service, migration, batch, run = published

    assert run.status == "published" and run.exit_code == 0, run.error
    report = service.get_report(migration.migration_id, run.run_id)
    assert report is not None
    bronze, business = report.tables["bronze"], report.tables["business"]
    assert (bronze.row_count, bronze.parse_errors) == (batch.record_count, batch.parse_error_count)
    assert business.status == "published"
    # 50 records: 4 planted bad ones quarantined, 2 duplicates merged into their originals
    assert (business.quarantined, business.deduplicated, business.row_count) == (4, 2, 44)
    assert business.transform_failed == 1 and business.parse_errors == 1
    assert business.quarantine is not None
    assert business.quarantine.reasons == {rule: 1 for rule in QUARANTINED.values()}
    assert {r.rule_id: r.failed for r in business.rules}["primary_key_unique"] == 0
    assert report.ledger is not None and report.ledger.status == "written"
    assert report.ledger.outcomes == {
        "all_deduplicated": 2,
        "all_loaded": 44,
        "all_quarantined": 4,
    }
    assert 0 < len(business.preview) <= 20
    row = business.preview[0]
    assert isinstance(row["is_open"], bool) and "_ingest_id" in row and "_run_id" not in row
    published_json = json.loads(
        (
            service.workspace.run_dir(migration.migration_id, run.run_id) / "published.json"
        ).read_text()
    )
    assert published_json["business"]["content_hash"] == business.content_hash
    files = service.list_generated_files(migration.migration_id, run.run_id)
    assert "silver.py" in files and "config.yaml" in files


def test_the_planted_cases_end_where_the_sidecar_says(published, spark):
    from dma.runtime.io import read_table

    service, migration, _, run = published
    report = service.get_report(migration.migration_id, run.run_id)
    assert report is not None and report.ledger is not None
    business = report.tables["business"]
    assert business.quarantine is not None and business.quarantine.path is not None
    quarantine = read_table(spark, business.quarantine.path, "delta").collect()
    silver = read_table(spark, business.path, "delta").collect()
    ledger = read_table(spark, report.ledger.path, "delta").collect()
    cases = {c["case"]: c for c in yaml.safe_load(SIDECAR.read_text())["cases"]}

    for case, rule in QUARANTINED.items():
        (row,) = [q for q in quarantine if cases[case]["raw_contains"] in q["_raw"]]
        assert row["_rule_ids"] == [rule], case
        assert row["_reason"], case
    for case in ("exact_duplicate_line", "duplicate_key_different_content"):
        survivors = [r for r in silver if r["business_id"] == cases[case]["business_id"]]
        assert len(survivors) == 1 and len(survivors[0]["_merged_ingest_ids"]) == 1, case
        (loser,) = survivors[0]["_merged_ingest_ids"]
        (entry,) = [r for r in ledger if r["ingest_id"] == loser]
        assert entry["outcome"] == "all_deduplicated" and entry["deduplicated_rows"] == 1
    original = [r for r in silver if r["business_id"] == "fx_biz_0007"]
    assert original[0]["name"] != "Planted Duplicate Key Bistro"  # first by source ordinal
    assert len(ledger) == 50 and len({r["ingest_id"] for r in ledger}) == 50


def test_gold_aggregates_the_published_silver_and_passes_its_fail_rules(published, spark):
    from dma.runtime.io import read_table

    service, migration, _, run = published
    report = service.get_report(migration.migration_id, run.run_id)
    assert report is not None
    gold = report.tables["open_business_by_state"]
    assert (gold.layer, gold.status) == ("gold", "published"), gold.reason
    assert {r.rule_id: r.failed for r in gold.rules} == {"grain_unique": 0, "control_total": 0}

    # recomputed by hand from the published silver rows
    silver = read_table(spark, report.tables["business"].path, "delta").collect()
    open_rows = [r for r in silver if r["is_open"] is True]
    expected = {}
    for r in open_rows:
        e = expected.setdefault(r["state"], {"businesses": 0, "reviews": [], "stars": []})
        e["businesses"] += 1
        e["reviews"].append(r["review_count"])
        e["stars"].append(r["stars"])
    rows = read_table(spark, gold.path, "delta").collect()
    assert (gold.input, gold.filtered, gold.loaded) == (44, len(open_rows), len(expected))
    assert gold.row_count == len(expected) and len(rows) == len(expected)
    assert sum(r["businesses"] for r in rows) == len(open_rows)  # the control total
    for r in rows:
        e = expected[r["state"]]
        reviews = [v for v in e["reviews"] if v is not None]
        stars = [v for v in e["stars"] if v is not None]
        assert r["businesses"] == e["businesses"]
        assert r["total_reviews"] == (sum(reviews) if reviews else None)
        assert r["avg_stars"] == pytest.approx(sum(stars) / len(stars) if stars else None)
        assert r["_run_id"] == run.run_id
    assert set(rows[0].asDict()) == {"state", "businesses", "total_reviews", "avg_stars", "_run_id"}


def test_without_dedup_a_duplicate_key_fails_the_table_and_blocks_its_dependants(tmp_path):
    from dma.service import open_service

    spec = json.loads(DEV_SPEC.read_text())
    business = spec["design"]["entities"][0]
    business["dedup"] = None
    child = json.loads(json.dumps(business))
    child.update(name="business_status", primary_key=["business_id"], dedup={})
    child["columns"] = [c for c in child["columns"] if c["name"] in ("business_id", "is_open")]
    child["foreign_keys"] = [
        {
            "name": "fk_business",
            "columns": ["business_id"],
            "ref_entity": "business",
            "ref_columns": ["business_id"],
        }
    ]
    spec["design"]["entities"].append(child)
    for n, source in ((1, "m-001"), (11, "m-011")):
        m = json.loads(json.dumps(next(x for x in spec["mappings"] if x["mapping_id"] == source)))
        m.update(
            mapping_id=f"m-{100 + n}", target=m["target"].replace("business.", "business_status.")
        )
        spec["mappings"].append(m)
    spec_path = tmp_path / "no_dedup.json"
    spec_path.write_text(json.dumps(spec))

    service = open_service(_config(tmp_path / "svc", dev_spec=spec_path), env_file=None)
    migration, _, run = _run(service, FIXTURE)

    # bronze published, but no target table did: the run fails (ADR-0010)
    assert run.status == "failed" and run.exit_code == 1, run.error
    report = service.get_report(migration.migration_id, run.run_id)
    assert report is not None
    failed, blocked = report.tables["business"], report.tables["business_status"]
    assert failed.status == "failed" and failed.path is None
    assert failed.reason is not None and "primary_key_unique" in failed.reason
    assert blocked.status == "blocked"
    assert blocked.reason == "business did not publish; not processed: 50 records"
    gold = report.tables["open_business_by_state"]
    assert (gold.layer, gold.status) == ("gold", "blocked")
    assert gold.reason == "business did not publish; not processed: 50 records"
    assert report.tables["bronze"].status == "published"


def test_the_package_runs_standalone_from_another_folder_with_the_same_result(published, tmp_path):
    service, migration, _, run = published
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    code, report, stderr = _rerun(_package(published), tmp_path / "again", cwd=elsewhere)

    assert code == 0, stderr
    first = service.get_report(migration.migration_id, run.run_id)
    assert first is not None
    for name in ("bronze", "business"):
        assert report["tables"][name]["content_hash"] == first.tables[name].content_hash


def test_bronze_rebuilt_from_the_source_files_matches_the_landing(published, tmp_path):
    service, migration, _, run = published

    code, report, stderr = _rerun(
        _package(published), tmp_path / "fallback", tmp_path, landing=None
    )

    assert code == 0, stderr
    first = service.get_report(migration.migration_id, run.run_id)
    assert first is not None
    # the hash covers _ingest_id, _source_position and _record_hash of every row
    assert report["tables"]["bronze"]["content_hash"] == first.tables["bronze"].content_hash


def test_a_changed_source_file_stops_the_rebuild(published, tmp_path):
    changed = tmp_path / "changed.jsonl"
    changed.write_bytes(FIXTURE.read_bytes() + b'{"business_id": "new"}\n')
    package = _package(published)
    sources = yaml.safe_load((package / "config.yaml").read_text())["sources"]
    moved = [{**s, "path": str(changed)} for s in sources]

    code, report, _ = _rerun(package, tmp_path / "out", tmp_path, landing=None, sources=moved)

    assert code == 1 and report["status"] == "failed"
    assert "source files changed since registration" in report["tables"]["bronze"]["reason"]


ODD_KEYS = {
    # source key -> target column
    "Name": "name",
    "name": "address",  # differs from the one above only by case
    'we"ird': "city",
    "back`tick": "state",
    "dot.ted": "postal_code",
    "sp ace": "categories",
    "_ingest_id": "c_ingest_id",
    "_raw": "c_raw",
    "_m-001_s0": "c_step",
}


def _quoted(key: str) -> str:
    return "`" + key.replace("`", "``") + "`"


def test_unusual_field_names_reach_the_right_columns(tmp_path):
    from dma.service import open_service

    spec = json.loads(DEV_SPEC.read_text())
    entity = spec["design"]["entities"][0]
    template = entity["columns"][1]
    names = ["business_id", *ODD_KEYS.values()]
    entity["columns"] = [{**template, "name": n, "nullable": n != "business_id"} for n in names]
    m001 = spec["mappings"][0]
    spec["mappings"] = [m001] + [
        {
            **m001,
            "mapping_id": f"m-{n:03d}",
            "source_paths": [_quoted(k)],
            "target": f"business.{c}",
        }
        for n, (k, c) in enumerate(ODD_KEYS.items(), start=2)
    ]
    spec["source_dispositions"] = []
    spec["rules"] = []
    spec["design"]["gold"] = []
    spec_path = tmp_path / "odd_spec.json"
    spec_path.write_text(json.dumps(spec))
    record = {"business_id": "b1", **{k: f"v:{k}" for k in ODD_KEYS}}
    data = tmp_path / "odd.jsonl"
    data.write_text(json.dumps(record) + "\n")

    service = open_service(_config(tmp_path / "svc", dev_spec=spec_path), env_file=None)
    migration, _, run = _run(service, data)

    assert run.status == "published", run.error
    report = service.get_report(migration.migration_id, run.run_id)
    assert report is not None
    (row,) = report.tables["business"].preview
    assert {c: row[c] for c in ODD_KEYS.values()} == {c: f"v:{k}" for k, c in ODD_KEYS.items()}
    assert row["business_id"] == "b1" and row["_ingest_id"] != "v:_ingest_id"
