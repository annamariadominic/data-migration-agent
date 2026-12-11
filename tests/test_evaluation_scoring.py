"""Scoring the agent against the frozen reference suite (issue #26, plan §Evaluation, ADR-0021).

Pure functions: what counts as a correct mapping, the name baseline, golden-record cells,
injected-fault recall, drift verdicts, and error recall and flag precision (simulated review).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dma.evaluation.benchmark import executable_spec, load_prerequisites
from dma.evaluation.reference import GoldenRecords, ReferenceMapping, load_suite
from dma.evaluation.scoring import (
    ObservedRow,
    Prediction,
    mapping_correct,
    name_baseline,
    score_golden,
    score_spec,
)
from dma.spec.models import Source

pytestmark = pytest.mark.unit


def _label(**kw) -> ReferenceMapping:
    return ReferenceMapping.model_validate({"id": "rm-001", "target": "business.stars", **kw})


def test_a_mapping_is_correct_when_its_path_matches_and_its_chain_holds_the_class():
    label = _label(source_paths=["stars"], transform_class=["cast"])
    assert mapping_correct(label, Prediction(("stars",), ("trim", "cast")), {})
    assert not mapping_correct(label, Prediction(("stars",), ("trim",)), {})
    assert not mapping_correct(label, Prediction(("review_count",), ("cast",)), {})
    assert not mapping_correct(label, None, {})


def test_no_match_is_correct_only_when_nothing_was_mapped():
    label = _label(no_match=True)
    assert mapping_correct(label, None, {})
    assert not mapping_correct(label, Prediction(("stars",), ()), {})


def test_an_alternative_counts_only_for_the_source_types_it_names():
    label = _label(
        source_paths=["review_count"],
        transform_class=["identity"],
        alternatives=[
            {
                "source_paths": ["review_count"],
                "transform_class": ["cast"],
                "when_source_types": ["string"],
            }
        ],
    )
    cast = Prediction(("review_count",), ("cast",))
    assert mapping_correct(label, cast, {"review_count": "string"})
    assert not mapping_correct(label, cast, {"review_count": "bigint"})


def test_a_label_the_source_cannot_fill_expects_no_mapping():
    label = _label(source_paths=["attributes.`Alcohol`"], transform_class=["identity"])
    assert mapping_correct(label, None, {}, unsupported=True)
    assert not mapping_correct(
        label, Prediction(("attributes.`Alcohol`",), ()), {}, unsupported=True
    )


# --- fixed-target accuracy over a whole spec ---------------------------------------------------


SUITE = Path(__file__).resolve().parents[1] / "eval" / "yelp"
SOURCE = Source(source_id="s", contract_id="b", schema_fingerprint="f")


def _reference_spec(profile: str):
    suite = load_suite(SUITE)
    pre = load_prerequisites((SUITE / "benchmark_prerequisites.yaml").read_text())
    return suite, pre, executable_spec(suite, pre, profile, source=SOURCE)


def test_the_reference_chains_score_every_label_correct():
    suite, pre, spec = _reference_spec("sample")
    score = score_spec(suite.mappings, spec, {})
    assert (score.numerator, score.denominator) == (20, 20)
    assert score.failures == ()


def test_on_the_fixture_its_unsupported_labels_expect_no_mapping():
    suite, pre, spec = _reference_spec("fixture")
    unsupported = set(pre.profiles["fixture"].unsupported)
    score = score_spec(suite.mappings, spec, {"review_count": "string"}, unsupported=unsupported)
    assert (score.numerator, score.denominator) == (20, 20)


def test_a_wrong_path_and_a_missing_mapping_are_failures_with_their_label_ids():
    suite, _, spec = _reference_spec("sample")
    first, second, *rest = spec.mappings
    moved = first.model_copy(update={"source_paths": second.source_paths})
    score = score_spec(suite.mappings, spec.model_copy(update={"mappings": (moved, *rest)}), {})
    assert (score.numerator, score.denominator) == (18, 20)
    assert [f.split(":")[0] for f in score.failures] == ["rm-001", "rm-002"]


# --- the name baseline -------------------------------------------------------------------------


FIELDS = [
    ("business_id", "string"),
    ("name", "string"),
    ("stars", "double"),
    ("star_rating_text", "string"),
    ("review_count", "bigint"),
    ("is_open", "bigint"),
    ("attributes", "struct"),
    ("attributes.`WiFi`", "string"),
    ("attributes.`BusinessParking`", "string"),
    ("categories", "string"),
    ("hours", "array"),
    ("hours[]", "string"),
]


def _baseline():
    return name_baseline(load_suite(SUITE).design.design, FIELDS)


def test_the_baseline_takes_the_most_similar_path_and_casts_when_types_differ():
    got = _baseline()
    assert got["business.name"] == Prediction(("name",), ())
    assert got["business.stars"] == Prediction(("stars",), ("cast",))
    assert got["business.review_count"] == Prediction(("review_count",), ())
    assert got["business.is_open"] == Prediction(("is_open",), ("cast",))


def test_names_are_compared_normalised_case_and_separators_aside():
    got = _baseline()
    assert got["business.wifi"] == Prediction(("attributes.`WiFi`",), ())
    # business, parking of business, parking, lot: 2 of 3 tokens shared, above 0.5
    assert got["business.business_parking_lot"] == Prediction(
        ("attributes.`BusinessParking`",), ("cast",)
    )


def test_below_the_fixed_threshold_the_baseline_maps_nothing():
    got = _baseline()
    assert got["business.city"] is None  # no path shares a token
    assert got["business_category.category"] is None  # categories is not category


def test_the_baseline_reads_root_paths_for_an_exploded_entity():
    assert _baseline()["business_category.business_id"] == Prediction(("business_id",), ())


# --- golden records, cell by cell ----------------------------------------------------------------


SHA = "a" * 64


def _golden(expected: dict) -> GoldenRecords:
    return GoldenRecords.model_validate(
        {
            "design_version": 1,
            "source_file": "f.jsonl",
            "source_file_sha256": SHA,
            "records": [
                {
                    "occurrence": {"file_sha256": SHA, "position": "L000001"},
                    "case": "one",
                    "expected": expected,
                }
            ],
        }
    )


def _score(expected: dict, observed: dict):
    golden = _golden(expected)
    ids = {golden.records[0].occurrence: "i1"}
    design = load_suite(SUITE).design.design
    return score_golden(golden, design, ids, observed)


def test_every_scored_cell_and_each_rows_disposition_count():
    expected = {
        "business": [
            {
                "disposition": "loaded",
                "values": {"business_id": "b1", "stars": "4.5", "wifi": None, "city": "*"},
            }
        ],
        "business_category": [],
    }
    observed = {
        "business": {
            "i1": [ObservedRow("loaded", {"business_id": "b1", "stars": "4.50", "wifi": "free"})]
        }
    }
    score = _score(expected, observed)
    # disposition, business_id, stars (4.50 is 4.5 as a decimal), wifi (null expected): 3 of 4
    assert (score.numerator, score.denominator) == (3, 4)
    assert len(score.failures) == 1 and "wifi" in score.failures[0]


def test_a_missing_row_misses_its_cells_and_an_extra_row_costs_one():
    expected = {
        "business": [{"disposition": "loaded", "values": {"business_id": "b1"}}],
        "business_category": [
            {"disposition": "loaded", "values": {"category": "Bars"}},
            {"disposition": "loaded", "values": {"category": "Pubs"}},
        ],
    }
    observed = {
        "business": {
            "i1": [
                ObservedRow("loaded", {"business_id": "b1"}),
                ObservedRow("quarantined", {"business_id": "b1"}),
            ]
        },
        "business_category": {"i1": [ObservedRow("loaded", {"category": "Bars"})]},
    }
    score = _score(expected, observed)
    # business: 2 cells right, 1 extra row; category: row 1 right (2), row 2 missing (2)
    assert (score.numerator, score.denominator) == (4, 7)


def test_a_quarantined_row_is_scored_on_its_disposition_and_values():
    expected = {
        "business": [{"disposition": "quarantined", "values": {"stars": "7.5"}}],
        "business_category": [],
    }
    observed = {"business": {"i1": [ObservedRow("quarantined", {"stars": "7.5"})]}}
    assert _score(expected, observed).numerator == 2
