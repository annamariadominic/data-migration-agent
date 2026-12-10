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


def test_a_column_without_hints_has_no_type_check(counts):
    orphan = counts["entities"]["orphan"]
    assert orphan["primary_key"] == {"complete_rows": 3, "distinct_keys": 3}
    assert [t["column"] for t in orphan["types"]] == ["n"]  # `derived` has no hint


def test_a_split_pre_transform_never_fails(counts):
    assert counts["entities"]["tag"]["row_source"] == {"inputs": 3, "failed": 0}
    assert "row_source" not in counts["entities"]["item"]  # no pre-transform


# --- Keys and types the raw values cannot settle -----------------------------------------------

EDGE_RECORDS = [
    {"a": "1", "b": "x", "when": 20260101, "emb": '["p", "q"]', "pair": {"x": "1", "y": "2"}},
    {"a": "2", "b": "y", "when": 20260102, "emb": "[oops", "pair": {"x": "3", "y": "4"}},
    {"a": "3", "b": "z", "when": 20260103, "emb": None, "pair": {"x": "5", "y": "6"}},
]


def _field(name, type_):
    return {"name": name, "type": type_, "nullable": True, "metadata": {}}


EDGE_SCHEMA = {
    "type": "struct",
    "fields": [
        _field("a", "string"),
        _field("b", "string"),
        _field("when", "long"),
        _field("emb", "string"),
        _field(
            "pair",
            {"type": "struct", "fields": [_field("x", "string"), _field("y", "string")]},
        ),
    ],
}


def _root(name, pk, columns, fks=()):
    return {
        "name": name,
        "row_source": {"kind": "root"},
        "grain": f"one per {name}",
        "primary_key": pk,
        "foreign_keys": list(fks),
        "columns": columns,
    }


EDGE_DESIGN = TargetDesign.model_validate(
    {
        "design_version": 1,
        "entities": [
            _root(
                "pair", ["x", "y"], [col("x", "string", ["pair.x"]), col("y", "string", ["pair.y"])]
            ),
            _root(
                "pair_ref",
                ["a"],
                [
                    col("a", "string", ["a"]),
                    col("ref_y", "string", ["pair.y"]),
                    col("ref_x", "string", ["pair.x"]),
                ],
                # a composite key referenced in the reverse of the parent's key order
                fks=[
                    {
                        "name": "fk_reversed",
                        "columns": ["ref_y", "ref_x"],
                        "ref_entity": "pair",
                        "ref_columns": ["y", "x"],
                    }
                ],
            ),
            _root("unhinted", ["k"], [col("k", "string", []), col("a", "string", ["a"])]),
            _root("multi", ["k"], [col("k", "string", ["a", "b"])]),
            _root("embedded_key", ["k"], [col("k", "string", ["emb"])]),
            _root(
                "dated",
                ["d"],
                [col("d", "date", ["when"]), col("words", "array<string>", ["b"])],
                fks=[
                    {
                        "name": "fk_dated_unhinted",
                        "columns": ["d"],
                        "ref_entity": "unhinted",
                        "ref_columns": ["k"],
                    }
                ],
            ),
            {
                "name": "emb_item",
                "row_source": {
                    "kind": "explode",
                    "path": "emb[]",
                    "pre_transform": {
                        "op": "parse_embedded",
                        "format": "json",
                        "ddl": "array<string>",
                    },
                },
                "grain": "one per element",
                "primary_key": ["a", "item"],
                "columns": [col("a", "string", ["a"]), col("item", "string", ["@elem"])],
            },
        ],
    }
)


@pytest.fixture(scope="module")
def edge_counts(spark):
    raws = [json.dumps(r) for r in EDGE_RECORDS]
    skip = {"emb": "embedded json string: its type is checked at mapping time"}
    return measure(spark, raws, EDGE_SCHEMA, EDGE_DESIGN, skip)


def test_a_key_column_without_hints_is_not_assessed(edge_counts):
    unhinted = edge_counts["entities"]["unhinted"]
    assert unhinted["primary_key"] == {"not_assessed": "key column k has no source hint"}
    (fk,) = edge_counts["entities"]["dated"]["foreign_keys"]
    assert fk["not_assessed"].startswith("key column d: Spark cannot cast")


def test_a_key_with_several_hints_is_not_read_from_the_first(edge_counts):
    pk = edge_counts["entities"]["multi"]["primary_key"]
    assert pk == {
        "not_assessed": "key column k has 2 source hints (a, b); the mapping decides how they "
        "combine"
    }


def test_a_key_read_from_an_embedded_string_is_not_assessed(edge_counts):
    pk = edge_counts["entities"]["embedded_key"]["primary_key"]
    assert pk == {
        "not_assessed": "key column k is read from emb, embedded json string: its type is "
        "checked at mapping time"
    }


def test_an_unsupported_cast_is_reported_not_crashed(edge_counts):
    dated = edge_counts["entities"]["dated"]
    assert dated["primary_key"] == {
        "not_assessed": "key column d: Spark cannot cast bigint to date; the mapping must "
        "convert it"
    }
    types = {t["column"]: t for t in dated["types"]}
    assert types["d"]["not_assessed"] == (
        "Spark cannot cast bigint to date; the mapping must convert it"
    )
    assert types["words"]["not_assessed"] == (
        "Spark cannot cast string to array<string>; the mapping must convert it"
    )


def test_a_reversed_composite_foreign_key_compares_matching_columns(edge_counts):
    (fk,) = edge_counts["entities"]["pair_ref"]["foreign_keys"]
    assert fk == {"name": "fk_reversed", "child_rows": 3, "contained": 3}


def test_records_a_pre_transform_cannot_read_are_counted_not_dropped(edge_counts):
    item = edge_counts["entities"]["emb_item"]
    assert item["rows"] == 2  # only the readable array gives rows
    assert item["row_source"] == {"inputs": 2, "failed": 1}  # "[oops" is not silently lost
