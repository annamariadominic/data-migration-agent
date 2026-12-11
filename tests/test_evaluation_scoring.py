"""Scoring the agent against the frozen reference suite (issue #26, plan §Evaluation, ADR-0021).

Pure functions: what counts as a correct mapping, the name baseline, golden-record cells,
injected-fault recall, drift verdicts, and error recall and flag precision (simulated review).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dma.evaluation.benchmark import executable_spec, load_prerequisites
from dma.evaluation.faults import InjectedRecord
from dma.evaluation.reference import GoldenRecords, ReferenceMapping, load_suite
from dma.evaluation.scoring import (
    ObservedRow,
    Prediction,
    mapping_correct,
    name_baseline,
    score_drift,
    score_faults,
    score_golden,
    score_spec,
    simulated_review,
)
from dma.service.models import DriftReport, PathChange, RenameCandidate
from dma.spec.models import Review, Source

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


# --- injected-fault recall ---------------------------------------------------------------------


def _faults_case():
    suite = load_suite(SUITE)
    pre = load_prerequisites((SUITE / "benchmark_prerequisites.yaml").read_text())
    injected = [
        InjectedRecord("f-001", "L000001", "L000001"),
        InjectedRecord("f-002", "L000002", "L000002"),
        InjectedRecord("f-003", "L000051", "L000003"),
        InjectedRecord("f-004", "L000004", "L000004"),
    ]
    ids = {i.position: f"i{i.position}" for i in injected}
    return suite.faults, injected, ids, pre.rules


def _row(disposition, *rule_ids):
    return [ObservedRow(disposition, {}, tuple(rule_ids))]


def test_a_fault_is_caught_by_the_expected_outcome_and_rule():
    faults, injected, ids, rules = _faults_case()
    observed = {
        "business": {
            "iL000001": _row("quarantined", "r-001"),
            "iL000002": _row("quarantined", "r-002"),
            "iL000051": _row("deduplicated"),
            "iL000004": _row("quarantined", "transform_failed:m-017:parse_embedded"),
        }
    }
    scores = score_faults(faults, injected, ids, observed, {}, rules)
    assert {c: (s.numerator, s.denominator) for c, s in scores.items()} == {
        "out_of_range": (1, 1),
        "null_required": (1, 1),
        "duplicate_key": (1, 1),
        "unparseable": (1, 1),
    }


def test_the_wrong_rule_or_outcome_misses_the_fault():
    faults, injected, ids, rules = _faults_case()
    observed = {
        "business": {
            "iL000001": _row("quarantined", "r-002"),  # quarantined, but not by not_null
            "iL000002": _row("loaded"),
            "iL000051": _row("loaded"),
        }
    }
    scores = score_faults(faults, injected, ids, observed, {}, rules)
    assert all(s.numerator == 0 for s in scores.values())
    assert any("f-004" in f and "no row" in f for f in scores["unparseable"].failures)


# --- drift verdicts ----------------------------------------------------------------------------


def _drift(verdict, changes=(), blocked=(), renames=()):
    return DriftReport(
        batch_id="b2",
        baseline_batch_id="b1",
        spec_version=1,
        schema_fingerprint="x",
        baseline_fingerprint="y",
        verdict=verdict,
        changes=tuple(
            PathChange(path=p, change=c, old_type=None, new_type=None, impact="none")
            for p, c in changes
        ),
        blocked_tables={t: "drift" for t in blocked},
        rename_candidates=tuple(
            RenameCandidate(removed=a, added=b, old_type="string", new_type="string", similarity=1)
            for a, b in renames
        ),
    )


def test_a_drift_scenario_is_right_when_verdict_changes_and_blocked_tables_match():
    scenarios = load_suite(SUITE).drift
    reports = {
        "d-001": _drift("compatible", [("loyalty_tier", "added")]),
        "d-002": _drift(
            "requires_remap",
            [("categories", "removed"), ("category_list", "added")],
            ["business_category", "business_by_category"],
            [("categories", "category_list")],
        ),
        "d-003": _drift("incompatible", [("review_count", "type_changed")], ["business"]),
    }
    verdicts, full = score_drift(scenarios, reports)
    assert (verdicts.numerator, verdicts.denominator) == (3, 3)
    assert (full.numerator, full.denominator) == (2, 3)  # d-003 blocks too few tables
    assert [f.split(":")[0] for f in full.failures] == ["d-003"]


def test_a_scenario_without_a_report_is_wrong():
    verdicts, _ = score_drift(load_suite(SUITE).drift, {})
    assert verdicts.numerator == 0 and len(verdicts.failures) == 3


# --- error recall and flag precision (simulated, oracle review) --------------------------------


def test_errors_and_flags_are_judged_against_the_labels():
    suite, _, spec = _reference_spec("sample")
    m = list(spec.mappings)
    status = ["provisionally_accepted"] * len(m)
    status[0] = status[1] = "needs_review"  # flagged: m[0] wrong, m[1] right
    m[0] = m[0].model_copy(update={"source_paths": m[2].source_paths})  # wrong, flagged
    m[3] = m[3].model_copy(update={"source_paths": m[2].source_paths})  # wrong, not flagged
    m = [x.model_copy(update={"review": Review(status=s)}) for x, s in zip(m, status, strict=True)]
    recall, precision = simulated_review(
        suite.mappings, spec.model_copy(update={"mappings": tuple(m)}), {}
    )
    assert (recall.numerator, recall.denominator) == (1, 2)
    assert (precision.numerator, precision.denominator) == (1, 2)


def test_a_blocked_mapping_is_judged_on_what_l4_proposed():
    """Blocked mappings are flagged, so counting them wrong by default would inflate both
    error recall and flag precision: a right proposal blocked is a false flag."""
    suite, _, spec = _reference_spec("sample")
    m = [
        x.model_copy(update={"review": Review(status="provisionally_accepted")})
        for x in spec.mappings
    ]
    m[0] = m[0].model_copy(update={"review": Review(status="blocked")})  # right, but blocked
    recall, precision = simulated_review(
        suite.mappings, spec.model_copy(update={"mappings": tuple(m)}), {}
    )
    assert (recall.numerator, recall.denominator) == (0, 0)
    assert (precision.numerator, precision.denominator) == (0, 1)


def test_a_fault_expected_to_warn_is_refused_until_warnings_are_measured():
    faults, injected, ids, rules = _faults_case()
    warned = faults.faults[1].model_copy(update={"expected_outcome": "warned"})
    faults = faults.model_copy(update={"faults": (faults.faults[0], warned, *faults.faults[2:])})
    with pytest.raises(ValueError, match="warned"):
        score_faults(faults, injected, ids, {}, {}, rules)
