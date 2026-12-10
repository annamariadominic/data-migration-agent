"""The mapping sample_execute: each mapping's generated steps run on the validation sample,
with its competing candidates, in one Spark job (T20, ADR-0018)."""

from __future__ import annotations

import json

import pytest

from dma.jobs.sample_execute import Cardinality, MappingRequest, measure_mappings
from dma.spec.models import MigrationSpec

pytestmark = pytest.mark.spark

RECORDS = [
    {"id": "a", "stars": "4.5", "rating": "4", "tags": "x,y"},
    {"id": "b", "stars": " 3 ", "rating": "9", "tags": "x"},
    {"id": "c", "stars": "oops", "rating": "2", "tags": None},
    {"id": "d", "stars": None, "rating": "1", "tags": ""},
    {"id": "e", "stars": "4.5", "rating": "5", "tags": "z"},  # an edge case
]
SCHEMA = {
    "type": "struct",
    "fields": [
        {"name": n, "type": "string", "nullable": True, "metadata": {}}
        for n in ("id", "stars", "rating", "tags")
    ],
}


def _spec() -> MigrationSpec:
    def mapping(n, target, paths, transform=()):
        return {
            "mapping_id": f"m-00{n}",
            "target": target,
            "design_version": 1,
            "source_paths": paths,
            "transform": list(transform),
        }

    return MigrationSpec.model_validate(
        {
            "spec_version": 1,
            "origin": "agent",
            "source": {"source_id": "s", "contract_id": "c", "schema_fingerprint": "f"},
            "design": {
                "design_version": 1,
                "entities": [
                    {
                        "name": "thing",
                        "row_source": {"kind": "root"},
                        "primary_key": ["thing_id"],
                        "columns": [
                            {"name": "thing_id", "type": "string", "nullable": False},
                            {
                                "name": "stars",
                                "type": "double",
                                "domain": {"min": 1, "max": 5, "cardinality": "low"},
                            },
                        ],
                    },
                    {
                        "name": "tag",
                        "row_source": {
                            "kind": "explode",
                            "path": "tags[]",
                            "pre_transform": {"op": "split_to_array", "delimiter": ","},
                        },
                        "primary_key": ["thing_id", "tag"],
                        "columns": [
                            {"name": "thing_id", "type": "string", "nullable": False},
                            {"name": "tag", "type": "string", "nullable": False},
                        ],
                    },
                ],
            },
            "mappings": [
                mapping(1, "thing.thing_id", ["id"]),
                mapping(
                    2, "thing.stars", ["stars"], [{"op": "trim"}, {"op": "cast", "to": "double"}]
                ),
                mapping(3, "tag.tag", ["@elem"]),
            ],
        }
    )


def _measure(spark, requests):
    raws = [json.dumps(r) for r in RECORDS]
    return measure_mappings(
        spark,
        raws,
        SCHEMA,
        _spec(),
        requests,
        edge_positions=[4],
        cardinality=Cardinality(low_top_values=2, low_top_share=1.0),
    )


def test_a_mapping_is_counted_on_the_sample_with_its_failed_steps(spark):
    out = _measure(spark, [MappingRequest("m-002")])["m-002"]
    assert (out["rows"], out["non_null_inputs"], out["failed"]) == (5, 4, 1)
    assert (out["non_null_outputs"], out["nulls_introduced"]) == (3, 1)
    assert out["facets"]["range"] == 1.0
    assert out["facets"]["cardinality"] == 1.0  # 4.5 and 3.0: two values cover every output


def test_value_groups_say_which_rows_failed_and_which_are_edge_cases(spark):
    groups = _measure(spark, [MappingRequest("m-002")])["m-002"]["groups"]
    by_input = {(tuple(g["input"]), g["edge"]): g for g in groups}
    assert by_input[(("oops",), False)]["failed"] is True
    assert by_input[(("oops",), False)]["output"] is None
    assert by_input[(("4.5",), False)] | {} == {
        "input": ["4.5"],
        "output": 4.5,
        "failed": False,
        "edge": False,
        "count": 1,
    }
    assert by_input[(("4.5",), True)]["count"] == 1
    assert by_input[((None,), False)]["failed"] is False


def test_an_exploded_mapping_counts_the_entitys_rows(spark):
    out = _measure(spark, [MappingRequest("m-003")])["m-003"]
    assert out["rows"] == 4  # x, y, x, z: the empty and null strings give no rows
    assert out["failed"] == 0 and out["non_null_outputs"] == 4


def test_candidates_run_to_the_column_type_and_are_scored_on_the_same_facets(spark):
    request = MappingRequest(
        "m-002",
        candidates=(
            {"path": "rating", "transform": [{"op": "cast", "to": "double"}]},
            {"path": "id", "transform": [{"op": "cast", "to": "double"}]},
        ),
    )
    rating, ident = _measure(spark, [request])["m-002"]["candidates"]
    assert rating["path"] == "rating" and rating["outputs"] == 5
    assert rating["facets"]["range"] == pytest.approx(4 / 5)  # 9 is out of range
    assert ident["outputs"] == 0 and ident["facets"] == {}


def test_a_candidate_spark_cannot_analyse_is_reported_not_raised(spark):
    request = MappingRequest(
        "m-002", candidates=({"path": "no_such", "transform": [{"op": "cast", "to": "double"}]},)
    )
    (candidate,) = _measure(spark, [request])["m-002"]["candidates"]
    assert "error" in candidate


def test_low_cardinality_is_judged_on_a_tenth_of_the_outputs_at_most(spark):
    """Two outputs (4.5, 3.0) over three rows: one value may cover them, not both."""
    raws = [json.dumps(r) for r in RECORDS]
    out = measure_mappings(
        spark,
        raws,
        SCHEMA,
        _spec(),
        [MappingRequest("m-002")],
        cardinality=Cardinality(low_top_values=50, low_top_share=0.1),
    )
    assert out["m-002"]["facets"]["cardinality"] == pytest.approx(2 / 3)
