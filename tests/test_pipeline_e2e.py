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


def _with_status_child(spec: dict) -> dict:
    """Add business_status, one row per business with a foreign key to business, and a gold
    table that joins it to business (many-to-one)."""
    business = spec["design"]["entities"][0]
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
    rule = {**spec["rules"][0], "rule_id": "r-101", "target": "business_status.business_id"}
    spec["rules"].append(rule)  # the planted null id is quarantined here too
    spec["design"]["gold"].append(JOINED_GOLD)
    return spec


JOINED_GOLD = {
    "name": "status_by_state",
    "serves_questions": ["q-001"],
    "source": "business_status",
    "join": {
        "to": "business",
        "on": [["business_id", "business_id"]],
        "relationship_ref": "business_status.fk_business",
    },
    "filters": [
        {"column": "business_status.is_open", "op": "is_not_null"},
        {"column": "business.state", "op": "in", "value": ["AZ", "NV", "PA"]},
    ],
    "group_by": [{"column": "business.state", "as": "state"}],
    "measures": [
        {"name": "businesses", "agg": "count"},
        {"name": "distinct_ids", "agg": "count_distinct", "column": "business.business_id"},
        {"name": "lowest_stars", "agg": "min", "column": "business.stars"},
        {"name": "highest_stars", "agg": "max", "column": "business.stars"},
    ],
}


def test_a_joined_gold_table_publishes_with_its_join_row_count_rule(tmp_path, spark):
    from pyspark.sql import functions as F

    from dma.runtime.io import read_table
    from dma.service import open_service

    spec_path = tmp_path / "joined.json"
    spec_path.write_text(json.dumps(_with_status_child(json.loads(DEV_SPEC.read_text()))))
    service = open_service(_config(tmp_path / "svc", dev_spec=spec_path), env_file=None)
    migration, _, run = _run(service, FIXTURE)

    assert run.status == "published", run.error
    report = service.get_report(migration.migration_id, run.run_id)
    assert report is not None
    gold = report.tables["status_by_state"]
    assert (gold.layer, gold.status) == ("gold", "published"), gold.reason
    assert {r.rule_id: r.failed for r in gold.rules} == {
        "join_row_count": 0,
        "grain_unique": 0,
        "control_total": 0,
    }
    business = read_table(spark, report.tables["business"].path, "delta")
    expected = {
        r["state"]: r["n"]
        for r in business.where("state in ('AZ', 'NV', 'PA') and is_open is not null")
        .groupBy("state")
        .agg(F.count("*").alias("n"))
        .collect()
    }
    rows = read_table(spark, gold.path, "delta").collect()
    assert {r["state"]: r["businesses"] for r in rows} == expected
    assert all(r["distinct_ids"] == r["businesses"] for r in rows)
    assert all(r["lowest_stars"] <= r["highest_stars"] for r in rows if r["lowest_stars"])


def test_without_dedup_a_duplicate_key_fails_the_table_and_blocks_its_dependants(tmp_path):
    from dma.service import open_service

    spec = _with_status_child(json.loads(DEV_SPEC.read_text()))
    spec["design"]["entities"][0]["dedup"] = None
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
    joined = report.tables["status_by_state"]
    assert (joined.layer, joined.status) == ("gold", "blocked")
    assert joined.reason == ("business_status, business did not publish; not processed: 50 records")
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


# --- nested and embedded data (#18) ------------------------------------------------------------

ORDERS = REPO / "examples" / "fixtures" / "generic_nested_20.jsonl"
ORDERS_SPEC = REPO / "examples" / "specs" / "orders_nested_dev.json"
ATTRIBUTES_SPEC = REPO / "examples" / "specs" / "business_attributes_dev.json"


@pytest.fixture(scope="module")
def orders(tmp_path_factory):
    from dma.service import open_service

    root = tmp_path_factory.mktemp("orders")
    service = open_service(_config(root, dev_spec=ORDERS_SPEC), env_file=None)
    migration, _, run = _run(service, ORDERS)
    assert run.status == "published", run.error
    report = service.get_report(migration.migration_id, run.run_id)
    assert report is not None
    return report


def _rows(spark, path: str | None) -> list:
    from dma.runtime.io import read_table

    assert path is not None
    return read_table(spark, path, "delta").collect()


def test_orders_publish_one_item_row_per_array_element(orders, spark):
    item = orders.tables["order_item"]
    assert orders.tables["order"].status == item.status == "published"
    # 18 items in 12 orders; the 7 lines above three units are quarantined by r-004
    assert item.quarantine is not None
    assert (item.row_count, item.quarantine.row_count) == (11, 7)
    assert item.quarantine.reasons == {"r-004": 7}

    rows = {(r["order_id"], r["sku"]): r for r in _rows(spark, item.path)}
    first = rows[("gen_0006", "SKU-897")]
    assert (first["sku_number"], first["qty"], first["unit_price"]) == (897, 3, 57.5)
    assert (first["_src_pos"], rows[("gen_0006", "SKU-466")]["_src_pos"]) == (0, 2)


def test_order_columns_come_from_nested_and_mixed_case_fields(orders, spark):
    rows = {r["order_id"]: r for r in _rows(spark, orders.tables["order"].path)}
    assert len(rows) == 20
    assert {r["status"] for r in rows.values()} == {"active", "paused"}  # mapped from Status
    seven = rows["gen_0007"]
    assert seven["ship_line"] == "9 Elm Rd"  # line2 is null, so coalesce falls back to line1
    assert rows["gen_0001"]["ship_line"] == "Unit 4"
    assert (seven["post_code"], seven["source_system"]) == ("79775", "pos")
    assert seven["created_at"].strftime("%Y-%m-%d") == "2026-08-15"


def test_the_item_ledger_expects_nothing_from_null_and_empty_arrays(orders, spark):
    assert orders.ledger is not None
    ledger = [r for r in _rows(spark, orders.ledger.path) if r["target_table"] == "order_item"]
    order_of = {
        r["_ingest_id"]: json.loads(r["_raw"])["id"]
        for r in _rows(spark, orders.tables["bronze"].path)
    }
    by_order = {order_of[r["ingest_id"]]: r for r in ledger}
    assert len(by_order) == 20

    for order in ("gen_0001", "gen_0007", "gen_0014"):  # [], null, null
        assert (by_order[order]["expected_rows"], by_order[order]["outcome"]) == (
            0,
            "none_expected",
        ), order
    mixed = by_order["gen_0006"]
    assert (mixed["expected_rows"], mixed["loaded_rows"], mixed["quarantined_rows"]) == (3, 2, 1)
    assert mixed["outcome"] == "mixed"
    assert by_order["gen_0015"]["outcome"] == "all_quarantined"
    assert by_order["gen_0003"]["outcome"] == "all_loaded"


def test_a_child_is_blocked_when_its_parent_does_not_publish(tmp_path):
    from dma.service import open_service

    spec = json.loads(ORDERS_SPEC.read_text())
    status = next(r for r in spec["rules"] if r["rule_id"] == "r-002")
    status.update(params={"values": ["active"]}, severity="fail")
    spec_path = tmp_path / "strict_status.json"
    spec_path.write_text(json.dumps(spec))

    service = open_service(_config(tmp_path / "svc", dev_spec=spec_path), env_file=None)
    migration, _, run = _run(service, ORDERS)

    assert run.status == "failed", run.error
    report = service.get_report(migration.migration_id, run.run_id)
    assert report is not None
    parent, child = report.tables["order"], report.tables["order_item"]
    assert parent.status == "failed" and parent.reason is not None and "r-002" in parent.reason
    assert child.status == "blocked"
    assert child.reason == "order did not publish; not processed: 20 records"


def test_python_literal_attributes_run_standalone_from_another_folder(tmp_path, spark):
    from dma.service import open_service

    service = open_service(_config(tmp_path / "svc", dev_spec=ATTRIBUTES_SPEC), env_file=None)
    migration, _, run = _run(service, FIXTURE)
    assert run.status == "published", run.error
    first = service.get_report(migration.migration_id, run.run_id)
    assert first is not None

    rows = {r["business_id"]: r for r in _rows(spark, first.tables["business"].path)}
    parked = rows["fx_biz_0006"]  # WiFi u'no'; {'garage': True, ..., 'lot': False}
    assert (parked["wifi"], parked["parking_garage"], parked["parking_lot"]) == ("no", True, False)
    assert parked["_unknown_keys"] == [
        "m-004:street",
        "m-004:validated",
        "m-005:street",
        "m-005:validated",
    ]
    assert rows["fx_biz_0040"]["wifi"] is None  # the literal None
    assert (first.tables["business_category"].row_count or 0) > 0

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    package = service.workspace.run_dir(migration.migration_id, run.run_id) / "generated"
    code, report, stderr = _rerun(package, tmp_path / "again", cwd=elsewhere)

    assert code == 0, stderr
    for name in ("bronze", "business", "business_category"):
        assert report["tables"][name]["content_hash"] == first.tables[name].content_hash


# --- parent-disposition propagation (#45 G1, #46 G2) -------------------------------------------

CATEGORIES_SPEC = REPO / "examples" / "specs" / "business_categories_dev.json"


def test_gold_counts_no_category_whose_business_occurrence_was_not_loaded(tmp_path, spark):
    from collections import Counter

    from dma.service import open_service

    service = open_service(_config(tmp_path / "svc", dev_spec=CATEGORIES_SPEC), env_file=None)
    migration, _, run = _run(service, FIXTURE)
    assert run.status == "published", run.error
    report = service.get_report(migration.migration_id, run.run_id)
    assert report is not None
    business, category = report.tables["business"], report.tables["business_category"]

    loaded = {r["_ingest_id"] for r in _rows(spark, business.path)}
    rows = _rows(spark, category.path)
    # every loaded category row belongs to a loaded business occurrence
    assert {r["_ingest_id"] for r in rows} <= loaded
    # G2: the duplicate fx_biz_0007 occurrence's Sandwiches, which the kept one lacks, is gone
    assert {r["category"] for r in rows if r["business_id"] == "fx_biz_0007"} == {"Coffee & Tea"}
    # G1: the out-of-range business is quarantined, and its categories are quarantined with it
    raw_of = {r["_ingest_id"]: r["_raw"] for r in _rows(spark, report.tables["bronze"].path)}
    assert category.quarantine is not None
    cascaded = [
        r
        for r in _rows(spark, category.quarantine.path)
        if "fx_biz_stars_high" in (raw_of[r["_ingest_id"]] or "")
    ]
    assert cascaded and all(r["_rule_ids"] == ["parent_quarantined:business"] for r in cascaded)
    assert category.parent_quarantined and category.parent_deduplicated

    # G2's audit trail: each discarded category row of the duplicate occurrence is logged with
    # its position and the business occurrence kept instead, apart from ordinary duplicates
    (kept,) = [r for r in _rows(spark, business.path) if r["business_id"] == "fx_biz_0007"]
    (repeat,) = kept["_merged_ingest_ids"]
    assert category.dedup_log is not None
    logged = [r for r in _rows(spark, category.dedup_log.path) if r["_ingest_id"] == repeat]
    assert {r["category"] for r in logged} >= {"Sandwiches"}
    for r in logged:
        assert r["_disposition"] == "parent_deduplicated:business"
        assert r["_retained_ingest_id"] == kept["_ingest_id"]
        assert r["_src_pos"] is not None
    assert category.dedup_log.reasons.get("parent_deduplicated:business") == len(
        [r for r in _rows(spark, category.dedup_log.path) if r["_disposition"] != "duplicate"]
    )
    assert category.dedup_log.row_count == category.deduplicated
    # the business duplicates themselves are ordinary ones, kept against their first occurrence
    assert business.dedup_log is not None
    assert set(business.dedup_log.reasons) == {"duplicate"}
    business_log = {r["_ingest_id"]: r for r in _rows(spark, business.dedup_log.path)}
    assert business_log[repeat]["_retained_ingest_id"] == kept["_ingest_id"]

    # gold counts exactly the loaded rows: nothing a parent's disposition removed
    gold = {
        r["category"]: r["businesses"]
        for r in _rows(spark, report.tables["business_by_category"].path)
    }
    assert gold == dict(Counter(r["category"] for r in rows))


def _orders_with_customers(tmp_path: Path, item_refs_customer: bool) -> Path:
    """The nested orders spec with a `customer` root entity, keyed on the order's source
    system, which every record repeats: most records' customer rows are duplicates. `order`
    references it root to root; with `item_refs_customer`, so does `order_item`."""
    spec = json.loads(ORDERS_SPEC.read_text())
    entities = spec["design"]["entities"]
    entities.append(
        {
            "name": "customer",
            "description": "One row per source system.",
            "row_source": {"kind": "root"},
            "grain": "one row per source system",
            "primary_key": ["customer_id"],
            "dedup": {"keep": "first_by_src_ordinal", "keys": None},
            "foreign_keys": [],
            "columns": [{"name": "customer_id", "type": "string", "nullable": False}],
        }
    )
    by_name = {e["name"]: e for e in entities}
    by_name["order"]["foreign_keys"] = [
        {
            "name": "fk_order_customer",
            "columns": ["source_system"],
            "ref_entity": "customer",
            "ref_columns": ["customer_id"],
        }
    ]
    m006 = next(m for m in spec["mappings"] if m["mapping_id"] == "m-006")
    spec["mappings"].append({**m006, "mapping_id": "m-013", "target": "customer.customer_id"})
    if item_refs_customer:
        by_name["order_item"]["columns"].append({"name": "customer_id", "type": "string"})
        by_name["order_item"]["foreign_keys"].append(
            {
                "name": "fk_item_customer",
                "columns": ["customer_id"],
                "ref_entity": "customer",
                "ref_columns": ["customer_id"],
            }
        )
        spec["mappings"].append({**m006, "mapping_id": "m-014", "target": "order_item.customer_id"})
    path = tmp_path / f"orders_customers_{item_refs_customer}.json"
    path.write_text(json.dumps(spec))
    return path


def test_a_new_orders_items_never_follow_a_deduplicated_customer_it_references(tmp_path, spark):
    """A foreign key is not ownership (ADR-0022): `order` references `customer` root to
    root, so a repeat customer changes no order and no order item."""
    from dma.service import open_service

    def items(spec: Path, where: Path):
        service = open_service(_config(where, dev_spec=spec), env_file=None)
        migration, _, run = _run(service, ORDERS)
        assert run.status == "published", run.error
        report = service.get_report(migration.migration_id, run.run_id)
        assert report is not None
        return report, sorted(
            (r["order_id"], r["sku"], r["_src_pos"])
            for r in _rows(spark, report.tables["order_item"].path)
        )

    _, alone = items(ORDERS_SPEC, tmp_path / "alone")
    report, with_customers = items(_orders_with_customers(tmp_path, False), tmp_path / "with")

    customer = report.tables["customer"]
    assert customer.status == "published" and customer.deduplicated == 18  # 20 records, 2 systems
    assert report.tables["order"].deduplicated == 0
    assert with_customers == alone and alone
    item = report.tables["order_item"]
    assert item.dedup_log is not None and "parent_deduplicated:order" not in item.dedup_log.reasons


def test_an_exploded_entity_whose_foreign_keys_reach_two_roots_is_refused(tmp_path):
    """Before ADR-0022 was narrowed, `order_item` would have followed both `order` and
    `customer`, and a repeat customer discarded a new order's items. Now readiness refuses
    the spec instead of guessing which root the record is an occurrence of."""
    from dma.service import SpecNotReady, open_service

    spec = _orders_with_customers(tmp_path, True)
    service = open_service(_config(tmp_path / "svc", dev_spec=spec), env_file=None)
    migration, batch = service.start_migration("e2e", paths=[ORDERS])
    assert batch is not None
    service.use_dev_spec(migration.migration_id, batch.batch_id)
    with pytest.raises(SpecNotReady) as refused:
        service.run_pipeline(migration.migration_id, batch.batch_id)
    assert any(
        f.startswith(
            "entity order_item: its foreign keys reach more than one root entity (customer, order)"
        )
        for f in refused.value.findings
    )
