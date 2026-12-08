"""The generated silver module on real rows: null input, intentional null, failure, dedup (#8)."""

from __future__ import annotations

import importlib
import json
import sys

import pytest
from test_codegen import DEV_SPEC, SCHEMA  # tests/ is on sys.path (rootdir conftest)

from dma.codegen import generate_package, write_package
from dma.spec.models import MigrationSpec

pytestmark = pytest.mark.spark


@pytest.fixture
def silver(tmp_path):
    spec = MigrationSpec.model_validate(json.loads(DEV_SPEC.read_text()))
    write_package(generate_package(spec, SCHEMA), tmp_path)
    sys.path.insert(0, str(tmp_path))
    try:
        yield importlib.import_module("silver")
    finally:
        sys.path.remove(str(tmp_path))
        for name in [n for n in sys.modules if n == "silver" or n.startswith("dma_runtime")]:
            del sys.modules[name]


def _parsed(spark, silver, records):
    from pyspark.sql.types import StructType

    rows = [(json.dumps(r), None, f"id{n}", n, "batch", "run") for n, r in enumerate(records)] + [
        ("{bad", "not JSON", "id-bad", len(records), "batch", "run")
    ]
    columns = "_raw string, _parse_error string, _ingest_id string, _src_ordinal bigint, "
    columns += "_batch_id string, _run_id string"
    bronze = spark.createDataFrame(rows, columns)
    return silver.parse(bronze, StructType.fromJson(SCHEMA))


def _build(spark, silver, records):
    return silver.quality.build_entity(silver.plan_business(), _parsed(spark, silver, records))


def test_a_failed_step_is_quarantined_but_null_input_and_intentional_null_are_not(spark, silver):
    records = [
        {"business_id": "ok", "is_open": 1, "name": "  Cafe  "},
        {"business_id": "null-input", "is_open": None},
        {"business_id": "blank-name", "is_open": 0, "name": "   "},  # trim, then null_if ""
        {"business_id": "bad-flag", "is_open": 7},  # "7" is neither true nor false
        {"business_id": "too-good", "stars": 9.0},  # r-002 range
    ]
    result = _build(spark, silver, records)

    rows = {r["business_id"]: r for r in result.silver.collect()}
    assert set(rows) == {"ok", "null-input", "blank-name"}
    assert (rows["ok"]["is_open"], rows["ok"]["name"]) == (True, "Cafe")
    assert rows["null-input"]["is_open"] is None
    assert (rows["blank-name"]["is_open"], rows["blank-name"]["name"]) == (False, None)
    assert not [c for c in result.silver.columns if c.startswith("_m-")]
    reasons = {r["_ingest_id"]: r["_rule_ids"] for r in result.quarantine.collect()}
    assert reasons == {
        "id3": ["transform_failed:m-011:to_boolean"],
        "id4": ["r-002"],
        "id-bad": ["parse_error"],
    }
    assert result.counts["transform_failed"] == 1 and result.failures == []


def test_duplicates_keep_the_first_row_and_null_keys_are_quarantined(spark, silver):
    records = [
        {"business_id": "a", "name": "first"},
        {"business_id": "a", "name": "second"},
        {"business_id": None, "name": "x"},
    ]
    result = _build(spark, silver, records)

    (row,) = result.silver.collect()
    assert (row["business_id"], row["name"], row["_merged_ingest_ids"]) == ("a", "first", ["id1"])
    assert result.counts["deduplicated"] == 1
    reasons = {r["_ingest_id"]: r["_rule_ids"] for r in result.quarantine.collect()}
    assert reasons["id2"] == ["r-001"]
