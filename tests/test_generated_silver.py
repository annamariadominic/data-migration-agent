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


def test_a_failed_step_holds_the_row_back_but_null_and_intentional_null_do_not(spark, silver):
    records = [
        {"business_id": "ok", "is_open": 1, "name": "  Cafe  "},
        {"business_id": "null-input", "is_open": None},
        {"business_id": "blank-name", "is_open": 0, "name": "   "},  # trim, then null_if ""
        {"business_id": "bad-flag", "is_open": 7},  # "7" is neither true nor false
    ]
    table, counts = silver.build_business(_parsed(spark, silver, records))

    rows = {r["business_id"]: r for r in table.collect()}
    assert counts == {"transform_failed": 1, "deduplicated": 0}
    assert set(rows) == {"ok", "null-input", "blank-name"}  # the unparseable row never arrives
    assert (rows["ok"]["is_open"], rows["ok"]["name"]) == (True, "Cafe")
    assert rows["null-input"]["is_open"] is None
    assert (rows["blank-name"]["is_open"], rows["blank-name"]["name"]) == (False, None)
    assert not [c for c in table.columns if c.startswith("_m-")]


def test_duplicates_keep_the_first_row_and_list_the_rest_but_null_keys_never_merge(spark, silver):
    records = [
        {"business_id": "a", "name": "first"},
        {"business_id": "a", "name": "second"},
        {"business_id": None, "name": "x"},
        {"business_id": None, "name": "y"},
    ]
    table, counts = silver.build_business(_parsed(spark, silver, records))

    rows = sorted(table.collect(), key=lambda r: r["_src_ordinal"])
    assert counts["deduplicated"] == 1
    assert [(r["business_id"], r["name"]) for r in rows] == [
        ("a", "first"),
        (None, "x"),
        (None, "y"),
    ]
    assert rows[0]["_merged_ingest_ids"] == ["id1"] and rows[1]["_merged_ingest_ids"] == []
