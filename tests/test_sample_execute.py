"""The design-validation sample_execute: counts measured with Spark on raw records (T16)."""

from __future__ import annotations

import json

import pytest

from dma.jobs.sample_execute import measure
from dma.spec.models import TargetDesign

pytestmark = pytest.mark.spark

RECORDS = [
    {"id": "a", "n": "1", "tags": "x, y", "items": [{"sku": "s1"}, {"sku": "s2"}], "lit": "{}"},
    {"id": "a", "n": "two", "tags": "x", "items": [{"sku": "s1"}], "lit": "{'k': 1}"},
    {"id": None, "n": "3", "tags": None, "items": [], "lit": None},
    {"id": "b", "n": None, "tags": "", "items": None, "lit": "[]"},
]
SCHEMA = {
    "type": "struct",
    "fields": [
        {"name": "id", "type": "string", "nullable": True, "metadata": {}},
        {"name": "n", "type": "string", "nullable": True, "metadata": {}},
        {"name": "tags", "type": "string", "nullable": True, "metadata": {}},
        {
            "name": "items",
            "type": {
                "type": "array",
                "elementType": {
                    "type": "struct",
                    "fields": [{"name": "sku", "type": "string", "nullable": True, "metadata": {}}],
                },
                "containsNull": True,
            },
            "nullable": True,
            "metadata": {},
        },
        {"name": "lit", "type": "string", "nullable": True, "metadata": {}},
    ],
}


def col(name, type_, hints, nullable=True):
    return {"name": name, "type": type_, "nullable": nullable, "source_hints": hints}


DESIGN = TargetDesign.model_validate(
    {
        "design_version": 1,
        "entities": [
            {
                "name": "thing",
                "row_source": {"kind": "root"},
                "grain": "one per thing",
                "primary_key": ["thing_id"],
                "columns": [
                    col("thing_id", "string", ["id"], nullable=False),
                    col("n", "int", ["n"]),
                    col("lit_flag", "boolean", ["lit"]),
                ],
            },
            {
                "name": "item",
                "row_source": {"kind": "explode", "path": "items[]"},
                "grain": "one per item",
                "primary_key": ["thing_id", "sku"],
                "foreign_keys": [
                    {
                        "name": "fk_item_thing",
                        "columns": ["thing_id"],
                        "ref_entity": "thing",
                        "ref_columns": ["thing_id"],
                    }
                ],
                "columns": [
                    col("thing_id", "string", ["id"], nullable=False),
                    col("sku", "string", ["@elem.sku"], nullable=False),
                ],
            },
            {
                "name": "tag",
                "row_source": {
                    "kind": "explode",
                    "path": "tags[]",
                    "pre_transform": {"op": "split_to_array", "delimiter": ","},
                },
                "grain": "one per tag",
                "primary_key": ["thing_id", "tag"],
                "columns": [
                    col("thing_id", "string", ["id"], nullable=False),
                    col("tag", "string", ["@elem"], nullable=False),
                ],
            },
            {
                "name": "orphan",
                "row_source": {"kind": "root"},
                "grain": "one per n",
                "primary_key": ["n"],
                "foreign_keys": [
                    {
                        "name": "fk_orphan_thing",
                        "columns": ["n"],
                        "ref_entity": "thing",
                        "ref_columns": ["thing_id"],
                    }
                ],
                "columns": [col("n", "string", ["n"], nullable=False), col("derived", "int", [])],
            },
        ],
    }
)


@pytest.fixture(scope="module")
def counts(spark):
    raws = [json.dumps(r) for r in RECORDS]
    return measure(spark, raws, SCHEMA, DESIGN, {"lit": "embedded python_literal string"})


def test_root_key_counts_duplicates_and_missing_keys(counts):
    thing = counts["entities"]["thing"]
    assert counts["records"] == 4 and thing["rows"] == 4
    assert thing["primary_key"] == {"complete_rows": 3, "distinct_keys": 2}


def test_exploded_rows_follow_the_array_and_the_pre_transform(counts):
    item = counts["entities"]["item"]
    assert item["rows"] == 3  # null and empty arrays give no rows
    assert item["primary_key"] == {"complete_rows": 3, "distinct_keys": 2}  # (a, s1) twice
    tag = counts["entities"]["tag"]
    assert tag["rows"] == 3  # "x, y" -> x, y; "x" -> x; "" -> nothing
    assert tag["primary_key"] == {"complete_rows": 3, "distinct_keys": 2}


def test_foreign_keys_are_checked_against_the_parent_keys(counts):
    (fk,) = counts["entities"]["item"]["foreign_keys"]
    assert fk == {"name": "fk_item_thing", "child_rows": 3, "contained": 3}
    (orphan,) = counts["entities"]["orphan"]["foreign_keys"]
    assert orphan == {"name": "fk_orphan_thing", "child_rows": 3, "contained": 0}


def test_types_count_values_the_column_type_refuses(counts):
    types = {t["column"]: t for t in counts["entities"]["thing"]["types"]}
    assert types["n"] == {"column": "n", "hint": "n", "values": 3, "contradicted": 1}
    assert types["lit_flag"] == {
        "column": "lit_flag",
        "hint": "lit",
        "not_assessed": "embedded python_literal string",
    }
    assert types["thing_id"]["contradicted"] == 0


def test_a_key_without_hints_is_not_assessed(counts):
    orphan = counts["entities"]["orphan"]
    assert orphan["primary_key"] == {"complete_rows": 3, "distinct_keys": 3}
    assert [t["column"] for t in orphan["types"]] == ["n"]  # `derived` has no hint
