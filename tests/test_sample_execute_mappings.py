"""The mapping sample_execute: each mapping's generated steps run on the validation sample,
with its competing candidates, in one Spark job (T20, ADR-0018)."""

from __future__ import annotations

import json

import pytest

from dma.jobs.sample_execute import Cardinality, MappingRequest, measure_mappings
from dma.spec.models import MigrationSpec

pytestmark = pytest.mark.spark

RECORDS = [
    {"id": "a", "stars": "4.5", "rating": "4", "tags": "x,y", "alt": "4"},
    {"id": "b", "stars": " 3 ", "rating": "9", "tags": "x", "alt": "2"},
    {"id": "c", "stars": "oops", "rating": "2", "tags": None, "alt": "1"},
    {"id": "d", "stars": None, "rating": "1", "tags": "", "alt": "bad"},
    {"id": "e", "stars": "4.5", "rating": "5", "tags": "z", "alt": None},  # an edge case
]
SCHEMA = {
    "type": "struct",
    "fields": [
        {"name": n, "type": "string", "nullable": True, "metadata": {}}
        for n in ("id", "stars", "rating", "tags", "alt")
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
                mapping(
                    4,
                    "thing.stars",
                    ["stars", "alt"],
                    [{"op": "coalesce"}, {"op": "cast", "to": "double"}],
                ),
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


def test_a_coalesce_counts_a_failure_of_its_fallback_when_the_first_input_is_null(spark):
    """d: stars is null, alt "bad" fills the coalesce and fails the cast. The generated code
    quarantines that row as transform_failed; the measurement must count it."""
    out = _measure(spark, [MappingRequest("m-004")])["m-004"]
    assert out["non_null_inputs"] == 5  # every row holds stars or alt
    assert out["failed"] == 2  # c ("oops") and d (null, then "bad")
    assert (out["non_null_outputs"], out["nulls_introduced"]) == (3, 2)


def test_value_groups_say_which_rows_failed_and_which_are_edge_cases(spark):
    groups = _measure(spark, [MappingRequest("m-002")])["m-002"]["groups"]
    by_input = {(tuple(g["input"]), g["edge"]): g for g in groups}
    assert by_input[(("oops",), False)]["failed"] is True
    assert by_input[(("oops",), False)]["output"] is None
    assert {k: v for k, v in by_input[(("4.5",), False)].items() if k not in ("pool", "rank")} == {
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
            {"source_paths": ["rating"], "transform": [{"op": "cast", "to": "double"}]},
            {"source_paths": ["id"], "transform": [{"op": "cast", "to": "double"}]},
        ),
    )
    rating, ident = _measure(spark, [request])["m-002"]["candidates"]
    assert rating["source_paths"] == ["rating"] and rating["outputs"] == 5
    assert rating["transform"] == [{"op": "cast", "to": "double"}]  # the chain that ran
    assert rating["facets"]["range"] == pytest.approx(4 / 5)  # 9 is out of range
    assert ident["outputs"] == 0 and ident["facets"] == {}


def test_a_candidate_spark_cannot_analyse_is_reported_not_raised(spark):
    request = MappingRequest(
        "m-002",
        candidates=({"source_paths": ["no_such"], "transform": [{"op": "cast", "to": "double"}]},),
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


def test_a_multi_path_alternative_runs_its_own_chain(spark):
    request = MappingRequest(
        "m-002",
        candidates=(
            {
                "source_paths": ["stars", "alt"],
                "transform": [{"op": "coalesce"}, {"op": "cast", "to": "double"}],
            },
        ),
    )
    (alt,) = _measure(spark, [request])["m-002"]["candidates"]
    assert alt["outputs"] == 3 and alt["facets"]["range"] == 1.0


def test_one_mappings_runtime_failure_leaves_the_others_measured(spark, monkeypatch):
    """A failure at execution time (not analysis) in one mapping is that mapping's error."""
    from pyspark.sql import functions as F

    from dma.jobs import sample_execute

    real = sample_execute._code

    def failing(expr):
        column = real(expr)
        if "'alt'" in expr:
            return F.when(F.lit(True), F.raise_error(F.lit("boom"))).otherwise(column)
        return column

    monkeypatch.setattr(sample_execute, "_code", failing)
    out = _measure(spark, [MappingRequest("m-004"), MappingRequest("m-002")])
    assert "boom" in out["m-004"]["error"]
    assert out["m-002"]["non_null_outputs"] == 3


def test_a_candidate_failing_at_run_time_is_isolated_from_its_chunk(spark, monkeypatch):
    from pyspark.sql import functions as F

    from dma.jobs import sample_execute

    real = sample_execute._code

    def failing(expr):
        column = real(expr)
        if "'alt'" in expr:
            return F.when(F.lit(True), F.raise_error(F.lit("boom"))).otherwise(column)
        return column

    monkeypatch.setattr(sample_execute, "_code", failing)
    request = MappingRequest(
        "m-002",
        candidates=(
            {"source_paths": ["alt"], "transform": [{"op": "cast", "to": "double"}]},
            {"source_paths": ["rating"], "transform": [{"op": "cast", "to": "double"}]},
        ),
    )
    alt, rating = _measure(spark, [request])["m-002"]["candidates"]
    assert "boom" in alt["error"] and "outputs" not in alt
    assert rating["outputs"] == 5


def test_frequency_weighted_groups_reach_beyond_the_most_frequent(spark):
    """600 rows: one value 300 times, one 100 times, and 200 rare values once each. The
    seeded draw is weighted by count over every group, rare ones included, and repeats."""
    rows = (
        [{"id": "x", "stars": "4"}] * 300
        + [{"id": "y", "stars": "3"}] * 100
        + [{"id": f"r{n}", "stars": f"{1 + n % 4}.{n:03d}"} for n in range(200)]
    )
    raws = [json.dumps(r) for r in rows]

    def draw(seed):
        out = measure_mappings(spark, raws, SCHEMA, _spec(), [MappingRequest("m-002", seed=seed)])[
            "m-002"
        ]["groups"]
        return [g["input"][0] for g in out if g["pool"] == "sampled"]

    first = draw("42:m-002")
    assert first == draw("42:m-002")  # deterministic for a seed
    assert len(first) == 200  # bounded; 202 groups
    assert "4" in first[:5] and "3" in first[:20]  # frequent values come early
    assert sum(1 for v in first if v not in ("4", "3")) >= 190  # rare values are reachable
    assert draw("7:m-002") != first


@pytest.mark.spark
def test_representation_counts_how_string_outputs_spell_their_source(spark):
    from dma.jobs.sample_execute import _representation

    values = ["u'free'", "'no'", "None", "True", "False", "042", "17", "4.5", "plain", None]
    frame = spark.createDataFrame([(v,) for v in values], "_out string")
    assert _representation(frame, "_out") == {
        "strings": 9,
        "quoted": 2,
        "null_literal": 1,
        "boolean_literal": 2,
        "number": 3,
        "leading_zero": 1,
    }
    assert _representation(spark.createDataFrame([(1,)], "_out bigint"), "_out") is None
