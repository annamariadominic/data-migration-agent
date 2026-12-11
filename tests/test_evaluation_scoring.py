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
    score_gold,
    score_golden,
    score_spec,
    score_unaffected,
    simulated_review,
)
from dma.service.models import DriftReport, PathChange, RenameCandidate
from dma.spec.models import Review, Source
from dma.spec.paths import SpecPath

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
    score = _score(expected, observed).cells
    # disposition, business_id, stars (4.50 is 4.5 as a decimal), wifi (null expected): 3 of 4
    assert (score.numerator, score.denominator) == (3, 4)
    assert len(score.failures) == 1 and "wifi" in score.failures[0]


def test_a_missing_row_misses_its_cells_and_an_extra_row_is_reported_apart():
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
    # cells: business 2 right; category row 1 right (2), row 2 missing (2 missed)
    assert (score.cells.numerator, score.cells.denominator) == (4, 6)
    # rows: 3 given, the second business row nobody expected
    assert (score.rows.numerator, score.rows.denominator) == (2, 3)
    assert score.rows.failures == ("L000001 business row 2: not expected (quarantined)",)


def test_a_quarantined_row_is_scored_on_its_disposition_and_values():
    expected = {
        "business": [{"disposition": "quarantined", "values": {"stars": "7.5"}}],
        "business_category": [],
    }
    observed = {"business": {"i1": [ObservedRow("quarantined", {"stars": "7.5"})]}}
    assert _score(expected, observed).cells.numerator == 2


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
    ids = {p: f"i{p}" for i in injected for p in (i.position, i.original)}
    return suite.faults, injected, ids, pre.rules


MAPPING_IDS = {"business.business_parking_lot": "m-017", "business.stars": "m-003"}


def _row(disposition, *rule_ids):
    return [ObservedRow(disposition, {}, tuple(rule_ids))]


def test_a_fault_is_caught_by_the_expected_outcome_and_rule():
    faults, injected, ids, rules = _faults_case()
    observed = {
        "business": {
            "iL000001": _row("quarantined", "r-001"),
            "iL000002": _row("quarantined", "r-002"),
            "iL000051": _row("deduplicated"),
            "iL000003": _row("loaded"),
            "iL000004": _row("quarantined", "transform_failed:m-017:parse_embedded"),
        }
    }
    scores = score_faults(faults, injected, ids, observed, {}, rules, MAPPING_IDS)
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
    scores = score_faults(faults, injected, ids, observed, {}, rules, MAPPING_IDS)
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
        score_faults(faults, injected, ids, {}, {}, rules, MAPPING_IDS)


# --- review metrics: missing mappings and undefined ratios -------------------------------------


def _reviewed(spec, statuses: dict[int, str], default="provisionally_accepted", drop=()):
    m = [
        x.model_copy(update={"review": Review(status=statuses.get(i, default))})
        for i, x in enumerate(spec.mappings)
        if i not in drop
    ]
    return spec.model_copy(update={"mappings": tuple(m)})


def _ratio(score):
    return (score.numerator, score.denominator, score.defined)


def test_a_missing_required_mapping_is_an_error_nobody_flagged():
    suite, _, spec = _reference_spec("sample")
    recall, precision = simulated_review(suite.mappings, _reviewed(spec, {}, drop={0}), {})
    assert _ratio(recall) == (0, 1, True)
    assert "no mapping" in recall.failures[0] and "never reviewed" in recall.failures[0]
    assert _ratio(precision) == (0, 0, False)


def test_a_missing_mapping_for_a_label_expecting_none_is_right():
    suite, pre, spec = _reference_spec("fixture")
    unsupported = set(pre.profiles["fixture"].unsupported)
    targets = {label.target for label in suite.mappings.mappings if label.id in unsupported}
    drop = {i for i, m in enumerate(spec.mappings) if m.target in targets}
    assert drop, "the fixture profile has unsupported labels"
    recall, _ = simulated_review(
        suite.mappings,
        _reviewed(spec, {}, drop=drop),
        {"review_count": "string"},
        unsupported=unsupported,
    )
    assert _ratio(recall) == (0, 0, False)


def test_all_right_and_nothing_flagged_leaves_both_ratios_undefined():
    suite, _, spec = _reference_spec("sample")
    recall, precision = simulated_review(suite.mappings, _reviewed(spec, {}), {})
    assert _ratio(recall) == (0, 0, False) and _ratio(precision) == (0, 0, False)


def test_every_proposal_wrong_and_flagged_gives_full_recall_and_precision():
    suite, _, spec = _reference_spec("sample")
    nowhere = (SpecPath.parse("no_such_field"),)
    wrong = [m.model_copy(update={"source_paths": nowhere}) for m in spec.mappings]
    spec = _reviewed(spec.model_copy(update={"mappings": tuple(wrong)}), {}, default="needs_review")
    recall, precision = simulated_review(suite.mappings, spec, {})
    n = len(suite.mappings.mappings)
    assert _ratio(recall) == (n, n, True) and _ratio(precision) == (n, n, True)


def test_errors_with_no_flags_give_zero_recall_and_undefined_precision():
    suite, _, spec = _reference_spec("sample")
    m = list(spec.mappings)
    m[3] = m[3].model_copy(update={"source_paths": m[2].source_paths})
    recall, precision = simulated_review(
        suite.mappings, _reviewed(spec.model_copy(update={"mappings": tuple(m)}), {}), {}
    )
    assert _ratio(recall) == (0, 1, True) and _ratio(precision) == (0, 0, False)


# --- structural mapping accuracy is not output correctness -------------------------------------


def test_structural_matching_ignores_operator_parameters():
    """ADR-0021's mapping contract: the path, and a chain holding the class's operators. A
    cast to the wrong type passes it; only the output (golden records on the agent's own spec,
    `golden_agent.cells`) can tell, which the e2e shows with a wrong `null_if` value."""
    label = _label(source_paths=["stars"], transform_class=["cast"])
    assert mapping_correct(label, Prediction(("stars",), ("cast",)), {})  # whatever it casts to
    expected = {
        "business": [{"disposition": "loaded", "values": {"stars": "4.5"}}],
        "business_category": [],
    }
    truncated = {"business": {"i1": [ObservedRow("loaded", {"stars": "4"})]}}
    assert _score(expected, truncated).cells.numerator == 1  # disposition only: 4 is not 4.5


# --- golden records: adversarial cases ---------------------------------------------------------


def test_a_column_missing_from_the_output_is_not_an_explicit_null():
    expected = {
        "business": [{"disposition": "loaded", "values": {"wifi": None}}],
        "business_category": [],
    }
    score = _score(expected, {"business": {"i1": [ObservedRow("loaded", {})]}}).cells
    assert (score.numerator, score.denominator) == (1, 2)
    assert "no such column" in score.failures[0]


def test_rows_in_an_entity_the_record_does_not_list_are_unexpected():
    golden = _golden({"business": [], "business_category": []})
    design = load_suite(SUITE).design.design
    observed = {"other": {"i1": [ObservedRow("loaded", {"x": 1})]}}
    score = score_golden(golden, design, {golden.records[0].occurrence: "i1"}, observed)
    assert (score.rows.numerator, score.rows.denominator) == (0, 1)
    assert "other row 1: not expected" in score.rows.failures[0]


def test_a_deduplicated_element_does_not_shift_the_rows_after_it():
    """[Bars, Pubs, Bars, Cafes]: the second Bars is deduplicated. The ledger gives no
    position for it, so it comes last in the observed rows; pairing by disposition keeps
    Cafes compared with Cafes."""
    expected = {
        "business": [],
        "business_category": [
            {"disposition": "loaded", "values": {"category": "Bars"}},
            {"disposition": "loaded", "values": {"category": "Pubs"}},
            {"disposition": "deduplicated"},
            {"disposition": "quarantined", "values": {"category": "Cafes"}},
        ],
    }
    observed = {
        "business_category": {
            "i1": [
                ObservedRow("loaded", {"category": "Bars"}),
                ObservedRow("loaded", {"category": "Pubs"}),
                ObservedRow("quarantined", {"category": "Cafes"}),
                ObservedRow("deduplicated", {}),
            ]
        }
    }
    score = _score(expected, observed)
    assert (score.cells.numerator, score.cells.denominator) == (7, 7)
    assert (score.rows.numerator, score.rows.denominator) == (4, 4)


def test_a_wrong_disposition_in_an_exploded_entity_is_caught():
    expected = {
        "business": [],
        "business_category": [
            {"disposition": "loaded", "values": {"category": "Bars"}},
            {"disposition": "deduplicated"},
        ],
    }
    observed = {
        "business_category": {
            "i1": [
                ObservedRow("loaded", {"category": "Bars"}),
                ObservedRow("loaded", {"category": "Bars"}),
            ]
        }
    }
    score = _score(expected, observed)
    assert (score.cells.numerator, score.cells.denominator) == (2, 3)  # the dedup row is missing
    assert (score.rows.numerator, score.rows.denominator) == (1, 2)  # and a loaded row is extra


@pytest.mark.parametrize(
    ("kind", "want", "got", "same"),
    [
        ("boolean", True, 1, False),
        ("boolean", False, False, True),
        ("bigint", 1, True, False),
        ("bigint", 3, 3, True),
        ("string", "3", 3, False),
        ("double", 4.0, 4, True),
        ("double", 1.0, True, False),
        ("decimal(3,1)", "4.5", "4.50", True),
        ("decimal(3,1)", "4.5", "4.4", False),
        ("array<string>", ["a", None], ["a", None], True),
        ("array<string>", ["a", "b"], ["b", "a"], False),
        ("timestamp", "2024-01-01T10:00:00Z", "2024-01-01T10:00:00", True),
        ("timestamp", "2024-01-01T10:00:00+02:00", "2024-01-01T10:00:00", False),
        ("timestamp", "2024-01-01T10:00:00+02:00", "2024-01-01T08:00:00", True),
        ("date", "2024-01-01", "2024-01-02", False),
    ],
)
def test_values_compare_as_their_column_type(kind, want, got, same):
    from dma.evaluation.scoring import _same

    assert _same(kind, want, got) is same


# --- gold aggregates, recomputed independently -------------------------------------------------


def _gold_tables():
    return load_suite(SUITE).design.design.gold


SILVER = {
    "business": [
        {"state": "PA", "city": "A", "stars": "4.0", "review_count": 10, "is_open": True},
        {"state": "PA", "city": "B", "stars": "3.0", "review_count": None, "is_open": False},
        {"state": "NV", "city": "C", "stars": "5.0", "review_count": 5, "is_open": True},
    ],
    "business_category": [{"category": "Bars"}, {"category": "Bars"}, {"category": "Pubs"}],
}


def _published_gold():
    return {
        "business_by_state": [
            {"state": "PA", "business_count": 2, "avg_stars": "3.500000"},
            {"state": "NV", "business_count": 1, "avg_stars": "5.000000"},
        ],
        "business_by_city_state": [
            {"city": "A", "state": "PA", "business_count": 1, "total_review_count": 10},
            {"city": "B", "state": "PA", "business_count": 1, "total_review_count": None},
            {"city": "C", "state": "NV", "business_count": 1, "total_review_count": 5},
        ],
        "open_business_by_state": [
            {"state": "PA", "business_count": 1},
            {"state": "NV", "business_count": 1},
        ],
        "business_by_category": [
            {"category": "Bars", "business_count": 2},
            {"category": "Pubs", "business_count": 1},
        ],
    }


def test_gold_tables_match_their_definition_recomputed_from_silver():
    score = score_gold(_gold_tables(), SILVER, _published_gold())
    assert (score.numerator, score.denominator) == (4, 4), score.failures


def test_a_wrong_aggregate_or_a_missing_table_is_caught():
    published = _published_gold()
    published["open_business_by_state"][0]["business_count"] = 2  # counted a closed one
    del published["business_by_category"]
    score = score_gold(_gold_tables(), SILVER, published)
    assert (score.numerator, score.denominator) == (2, 4)
    assert {f.split(":")[0] for f in score.failures} == {
        "open_business_by_state",
        "business_by_category",
    }


# --- injected faults: evidence tied to the fault -----------------------------------------------


def test_a_failed_transform_of_another_column_is_not_parse_evidence():
    faults, injected, ids, rules = _faults_case()
    observed = {"business": {"iL000004": _row("quarantined", "transform_failed:m-003:cast")}}
    scores = score_faults(faults, injected, ids, observed, {}, rules, MAPPING_IDS)
    assert scores["unparseable"].numerator == 0


def test_one_matching_row_does_not_credit_a_mixed_outcome():
    faults, injected, ids, rules = _faults_case()
    mixed = [ObservedRow("quarantined", {}, ("r-002",)), ObservedRow("loaded", {})]
    scores = score_faults(
        faults, injected, ids, {"business": {"iL000002": mixed}}, {}, rules, MAPPING_IDS
    )
    assert scores["out_of_range"].numerator == 0


def test_a_duplicate_counts_only_when_the_copy_alone_is_dropped_and_the_original_kept():
    faults, injected, ids, rules = _faults_case()
    cases = [
        ({"iL000051": _row("deduplicated")}, "was not kept"),  # original gave nothing
        (
            {
                "iL000051": [ObservedRow("deduplicated", {}), ObservedRow("loaded", {})],
                "iL000003": _row("loaded"),
            },
            "not only deduplicated",
        ),
    ]
    for observed, why in cases:
        scores = score_faults(faults, injected, ids, {"business": observed}, {}, rules, MAPPING_IDS)
        assert scores["duplicate_key"].numerator == 0
        assert why in scores["duplicate_key"].failures[0]


def test_records_no_fault_touched_keep_their_clean_rows():
    clean = {
        "business": {
            "c1": [ObservedRow("loaded", {"a": 1})],
            "c2": [ObservedRow("loaded", {"a": 2})],
        }
    }
    faulted = {
        "business": {
            "f1": [ObservedRow("loaded", {"a": 1})],
            "f2": [ObservedRow("quarantined", {"a": 2}, ("r-9",))],
        }
    }
    score = score_unaffected(
        clean,
        {"L000001": "c1", "L000002": "c2", "L000003": "c3"},
        faulted,
        {"L000001": "f1", "L000002": "f2", "L000003": "f3"},
        touched={"L000003"},
    )
    assert (score.numerator, score.denominator) == (1, 2)
    assert score.failures == ("L000002: rows changed in business",)


def test_a_table_one_run_did_not_publish_is_not_compared_record_by_record():
    rows = {"c1": [ObservedRow("loaded", {"a": 1})]}
    clean = {"business": rows, "business_category": {"c1": [ObservedRow("loaded", {"c": 1})]}}
    faulted = {"business": {"f1": rows["c1"]}}  # business_category failed in the faulted run
    score = score_unaffected(clean, {"L000001": "c1"}, faulted, {"L000001": "f1"}, touched=())
    assert (score.numerator, score.denominator) == (1, 1)


def test_a_deduplicated_row_is_scored_on_its_disposition_alone():
    """The ledger counts dropped rows and keeps none of their values: the golden records'
    values on such a row identify it and cannot be compared."""
    expected = {
        "business": [{"disposition": "deduplicated", "values": {"business_id": "b1"}}],
        "business_category": [],
    }
    score = _score(expected, {"business": {"i1": [ObservedRow("deduplicated", {})]}})
    assert (score.cells.numerator, score.cells.denominator) == (1, 1)


def test_a_published_decimal_is_compared_at_the_scale_spark_rounded_it_to():
    silver = {"business": [{"state": "FL", "stars": s} for s in ("3.0", "2.5", "3.0")]}
    by_state = next(g for g in _gold_tables() if g.name == "business_by_state")
    right = {"business_by_state": [{"state": "FL", "business_count": 3, "avg_stars": "2.83333"}]}
    wrong = {"business_by_state": [{"state": "FL", "business_count": 3, "avg_stars": "2.83334"}]}
    assert score_gold([by_state], silver, right).numerator == 1  # 2.8333… rounds to 2.83333
    assert score_gold([by_state], silver, wrong).numerator == 0
