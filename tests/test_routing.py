"""Evidence score, mandatory review, routing and review priority (T21, plan "Confidence
scoring"). Points and thresholds come from `dma.yaml`'s `scoring` section."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from design_helpers import FIELDS, frozen_design

from dma.config import load_config
from dma.service import routing
from dma.spec.evidence import (
    Evidence,
    Representation,
    SamplePair,
    SampleStats,
    Signal,
    Signals,
)
from dma.spec.models import MigrationSpec
from dma.spec.objective import CriticalField, KeyQuestion, MigrationObjective

pytestmark = pytest.mark.unit

LEVELS = {
    "verifier": {"agree": 40, "uncertain": 15, "disagree": 0},
    "signature": {"consistent": 20, "partly": 10, "contradicts": 0},
    "competitors": {"none": 15, "one": 5, "several": 0},
    "proposer": {"high": 15, "medium": 8, "low": 0},
    "transform": {"strong": 10, "partial": 5, "poor": 0},
}
STATES = {
    "agree": "positive", "uncertain": "partial", "disagree": "negative",
    "consistent": "positive", "partly": "partial", "contradicts": "negative",
    "none": "positive", "one": "partial", "several": "negative",
    "high": "positive", "medium": "partial", "low": "negative",
    "strong": "positive", "partial": "partial", "poor": "negative",
}  # fmt: skip
BEST = {
    "verifier": "agree",
    "signature": "consistent",
    "competitors": "none",
    "proposer": "high",
    "transform": "strong",
}


@pytest.fixture
def scoring(config_path):
    return load_config(config_path, env_file=None).config.scoring


CLEAN = Representation(level="clean", detail="100 outputs measured")


def _evidence(failed=0, failures=(), nulls=None, representation=CLEAN, **levels) -> Evidence:
    """Evidence at the best level of every signal but those given; None is not assessed.
    Target quality is clean unless `representation` says otherwise."""
    signals = {}
    for name, best in BEST.items():
        level = levels.get(name, best)
        if level is None:
            signals[name] = Signal(state="not_assessed", points=0, detail="missing")
        else:
            points = LEVELS[name][level]
            signals[name] = Signal(state=STATES[level], level=level, points=points, detail=level)
    pairs = tuple(SamplePair(input=(v,), output=None, kind="failure", count=1) for v in failures)
    return Evidence(
        signals=Signals(**signals),
        sample=SampleStats(
            rows=100,
            non_null_inputs=100,
            failed=failed,
            non_null_outputs=100 - (failed if nulls is None else nulls),
            nulls_introduced=failed if nulls is None else nulls,
        ),
        pairs=pairs,
        representation=representation,
    )


def _spec(evidence=None, *, target="order.customer_name", paths=("customer.name",),
          transform=(), status="needs_review", unsupported=None, confidence="high"):  # fmt: skip
    design, _ = frozen_design()
    mapping = {
        "mapping_id": "m-001",
        "target": target,
        "design_version": 1,
        "source_paths": [] if unsupported else list(paths),
        "transform": list(transform),
        "unsupported": unsupported,
        "proposer_confidence": confidence,
        "evidence": None if evidence is None else evidence.model_dump(mode="json"),
        "review": {"status": status},
    }
    return MigrationSpec.model_validate(
        {
            "spec_version": 1,
            "origin": "agent",
            "source": {"source_id": "s", "contract_id": "c", "schema_fingerprint": "f"},
            "design": design.model_dump(mode="json"),
            "mappings": [mapping],
        }
    )


def _assess(spec, scoring, mode="assisted", objective=None):
    (mapping,) = routing.assess(spec, objective, mode, scoring, FIELDS).mappings
    return mapping


# --- score and coverage ---------------------------------------------------------------------


def test_the_score_adds_the_points_of_the_five_signals(scoring):
    mapping = _assess(_spec(_evidence(verifier="uncertain", proposer="medium")), scoring)
    assert mapping.score == 15 + 20 + 15 + 8 + 10
    assert mapping.coverage == 5


def test_a_signal_not_assessed_earns_nothing_and_lowers_coverage(scoring):
    mapping = _assess(_spec(_evidence(signature=None, competitors=None)), scoring)
    assert mapping.score == 40 + 15 + 10 and mapping.coverage == 3
    assert mapping.evidence is not None
    assert mapping.evidence.missing == ("signature", "competitors")


# --- routing in assisted mode, per signal state ---------------------------------------------


def test_strong_evidence_on_a_plain_column_is_provisionally_accepted(scoring):
    mapping = _assess(_spec(_evidence()), scoring)
    assert mapping.review.status == "provisionally_accepted"
    assert mapping.review.reviewer == "assisted_routing"
    assert mapping.mandatory_review == ()


@pytest.mark.parametrize(
    ("signal", "level", "condition"),
    [
        ("verifier", "uncertain", 3),
        ("verifier", "disagree", 3),
        ("verifier", None, 3),
        ("signature", "contradicts", 4),
        ("competitors", "one", 7),
        ("competitors", "several", 7),
    ],
)
def test_each_mandatory_signal_state_forces_review(scoring, signal, level, condition):
    mapping = _assess(_spec(_evidence(**{signal: level})), scoring)
    assert mapping.review.status == "needs_review"
    assert condition in [r.condition for r in mapping.mandatory_review]


@pytest.mark.parametrize("signal", ["signature", "transform"])
def test_provisional_acceptance_needs_signature_and_transform_assessed(scoring, signal):
    mapping = _assess(_spec(_evidence(**{signal: None})), scoring)
    assert mapping.review.status == "needs_review" and mapping.mandatory_review == ()
    assert signal in (mapping.review.note or "")


def test_a_score_below_75_needs_review(scoring):
    at_75 = _assess(_spec(_evidence(signature="partly", proposer="low")), scoring)
    assert at_75.score == 40 + 10 + 15 + 0 + 10
    assert at_75.review.status == "provisionally_accepted"
    below = _assess(_spec(_evidence(signature="partly", proposer="low", transform="partial")),
                    scoring)  # fmt: skip
    assert below.score == 70
    assert below.review.status == "needs_review" and below.mandatory_review == ()
    assert "below 75" in (below.review.note or "")


def test_poor_transform_evidence_is_lossy(scoring):
    mapping = _assess(_spec(_evidence(transform="partial", failed=6)), scoring)
    assert [r.condition for r in mapping.mandatory_review] == [6]
    assert "6%" in mapping.mandatory_review[0].reason


def test_conflicting_semantic_evidence_is_mandatory(scoring):
    high_but_disagree = _assess(_spec(_evidence(verifier="disagree")), scoring)
    assert 5 in [r.condition for r in high_but_disagree.mandatory_review]
    agree_but_contradicts = _assess(_spec(_evidence(signature="contradicts")), scoring)
    assert 5 in [r.condition for r in agree_but_contradicts.mandatory_review]


# --- conditions from the design, the objective and the transform -----------------------------


def test_keys_and_relationships_always_need_review(scoring):
    key = _assess(_spec(_evidence(), target="order.order_id", paths=("order_id",)), scoring)
    assert key.review.status == "needs_review"
    assert [r.condition for r in key.mandatory_review] == [1]
    fk = _assess(_spec(_evidence(), target="order_item.order_id", paths=("order_id",)), scoring)
    assert [r.condition for r in fk.mandatory_review] == [1]


def test_critical_fields_always_need_review(scoring):
    objective = MigrationObjective(
        objective_version=1,
        statement="Track orders",
        inferred=False,
        key_questions=(KeyQuestion(question_id="q-001", text="Who orders?"),),
        critical_fields=(CriticalField(path="customer.name", reason="who orders"),),
        confirmed_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    mapping = _assess(_spec(_evidence()), scoring, objective=objective)
    assert mapping.review.status == "needs_review"
    assert [r.condition for r in mapping.mandatory_review] == [2]


def test_a_narrowing_cast_is_materially_lossy(scoring):
    spec = _spec(
        _evidence(),
        target="order_item.qty",
        paths=("@elem.qty",),
        transform=[{"op": "cast", "to": "int"}, {"op": "cast", "to": "bigint"}],
    )
    mapping = _assess(spec, scoring)
    assert [r.condition for r in mapping.mandatory_review] == [6]
    assert "bigint to int" in mapping.mandatory_review[0].reason


def test_an_unsupported_mapping_needs_review_with_no_score(scoring):
    mapping = _assess(_spec(unsupported="no source holds it"), scoring)
    assert mapping.score is None and mapping.review.status == "needs_review"
    assert [r.condition for r in mapping.mandatory_review] == [6]


def test_a_blocked_mapping_stays_blocked_with_no_score(scoring):
    mapping = _assess(_spec(None, status="blocked"), scoring)
    assert mapping.review.status == "blocked" and mapping.score is None


def test_strict_mode_sends_every_mapping_that_is_not_blocked_to_review(scoring):
    mapping = _assess(_spec(_evidence()), scoring, mode="strict")
    assert mapping.review.status == "needs_review" and mapping.review.reviewer == "strict_mode"
    blocked = _assess(_spec(None, status="blocked"), scoring, mode="strict")
    assert blocked.review.status == "blocked"


# --- refinements for confident mappings on dirty data ---------------------------------------


def test_patterned_failures_suggest_a_refinement_without_lowering_the_score(scoring):
    clean = _assess(_spec(_evidence()), scoring)
    dirty = _assess(_spec(_evidence(failed=3, failures=("", "None", "  "))), scoring)
    assert dirty.score == clean.score
    assert dirty.refinement is not None and "null_if" in dirty.refinement
    assert "'None'" in dirty.refinement
    assert clean.refinement is None


def test_failures_with_no_pattern_suggest_nothing(scoring):
    mapping = _assess(_spec(_evidence(failed=2, failures=("abc", "4,5"))), scoring)
    assert mapping.refinement is None


def test_an_unread_date_format_suggests_adding_a_format(scoring):
    spec = _spec(
        _evidence(failed=2, failures=("01/02/2026", "03/04/2026")),
        target="order.placed_at",
        paths=("placed_at",),
        transform=[{"op": "parse_timestamp", "formats": ["yyyy-MM-dd"]}],
    )
    mapping = _assess(spec, scoring)
    assert mapping.refinement is not None and "format" in mapping.refinement
    assert "01/02/2026" in mapping.refinement


# --- review priority ------------------------------------------------------------------------


def test_the_queue_puts_blocked_then_mandatory_by_criticality_then_by_score_and_impact(
    scoring,
):
    design, _ = frozen_design()

    def mapping(n, target, paths, evidence=None, status="needs_review"):
        return {
            "mapping_id": f"m-00{n}",
            "target": target,
            "design_version": 1,
            "source_paths": paths,
            "proposer_confidence": "high",
            "evidence": None if evidence is None else evidence.model_dump(mode="json"),
            "review": {"status": status},
        }

    spec = MigrationSpec.model_validate(
        {
            "spec_version": 1,
            "origin": "agent",
            "source": {"source_id": "s", "contract_id": "c", "schema_fingerprint": "f"},
            "design": design.model_dump(mode="json"),
            "mappings": [
                mapping(1, "order.customer_name", ["customer.name"], _evidence(proposer="low")),
                mapping(2, "order.order_id", ["order_id"], _evidence()),
                mapping(3, "order.meta_flag", ["`Meta`"], None, status="blocked"),
                mapping(4, "order.placed_at", ["placed_at"], _evidence(verifier="disagree")),
                mapping(5, "order_item.qty", ["@elem.qty"], _evidence(signature="partly")),
            ],
        }
    )
    assessed = routing.assess(spec, None, "assisted", scoring, FIELDS)
    queue = routing.review_queue(assessed, None, scoring)
    assert [q.mapping_id for q in queue] == ["m-003", "m-002", "m-004", "m-001", "m-005"]
    assert [q.group for q in queue] == ["blocked", "mandatory", "mandatory", "score", "score"]
    assert queue[1].impact == 3 and queue[3].priority == (100 - 85) * 1


def test_a_deliberately_wrong_mapping_is_flagged(scoring):
    """customer_name read from the order id: L5 disagrees, the values contradict the domain
    and a better-named path competes. Whatever its proposer thought, it goes to review."""
    wrong = _evidence(verifier="disagree", signature="contradicts", competitors="one")
    mapping = _assess(_spec(wrong, paths=("order_id",)), scoring)
    assert mapping.review.status == "needs_review"
    assert {r.condition for r in mapping.mandatory_review} == {3, 4, 5, 7}
    assert mapping.score is not None and mapping.score < scoring.provisional_accept_min_score


# --- review findings (#22) ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "to", "lossy"),
    [
        ("bigint", "double", True),  # above 2^53
        ("int", "float", True),  # above 2^24
        ("bigint", "float", True),
        ("int", "double", False),
        ("smallint", "float", False),
        ("decimal(20,2)", "double", True),
        ("decimal(10,2)", "double", False),
        ("decimal(10,2)", "float", True),
        ("bigint", "decimal(10,0)", True),
        ("int", "decimal(12,2)", False),
        ("double", "decimal(38,10)", True),
        ("string", "double", False),  # failures are measured, not assumed
    ],
)
def test_lossy_conversions_follow_exact_representability(kind, to, lossy):
    assert routing.narrowing(kind, to) is lossy


def test_a_bigint_cast_to_double_is_materially_lossy(scoring):
    spec = _spec(
        _evidence(), target="order_item.qty", paths=("@elem.qty",),
        transform=[{"op": "cast", "to": "double"}, {"op": "cast", "to": "bigint"}],
    )  # fmt: skip
    mapping = _assess(spec, scoring)
    assert 6 in [r.condition for r in mapping.mandatory_review]
    assert "bigint to double" in str(mapping.mandatory_review[-1])


def test_unexpected_nulls_are_material_null_production(scoring):
    mapping = _assess(_spec(_evidence(nulls=10)), scoring)  # no failure check fired
    (reason,) = mapping.mandatory_review
    assert reason.condition == 6 and "become null without a failure" in reason.reason


def test_nulls_a_null_if_makes_on_purpose_are_not_lossy(scoring):
    spec = _spec(_evidence(nulls=10), transform=[{"op": "null_if", "values": ["n/a"]}])
    mapping = _assess(spec, scoring)
    assert mapping.mandatory_review == ()


def test_a_mapping_with_no_evidence_records_the_missing_verifier(scoring):
    mapping = _assess(_spec(None), scoring)
    assert [r.condition for r in mapping.mandatory_review] == [3]
    assert "no evidence" in mapping.mandatory_review[0].reason


def _with_dedup_key(spec_dict_spec):
    data = spec_dict_spec.model_dump(mode="json")
    data["design"]["entities"][0]["dedup"] = {"keys": ["customer_name"]}
    return MigrationSpec.model_validate(data)


def test_a_dedup_key_needs_review_and_ranks_as_a_key(scoring):
    spec = _with_dedup_key(_spec(_evidence()))
    (mapping,) = routing.assess(spec, None, "assisted", scoring, FIELDS).mappings
    assert [r.condition for r in mapping.mandatory_review] == [1]
    assessed = routing.assess(spec, None, "assisted", scoring, FIELDS)
    (item,) = routing.review_queue(assessed, None, scoring)
    assert item.impact == scoring.impact_key


def test_no_refinement_for_a_mapping_the_evidence_does_not_back(scoring):
    mapping = _assess(
        _spec(_evidence(failed=3, failures=("", "None", " "), verifier="disagree")), scoring
    )
    assert mapping.refinement is None


def test_a_refinement_from_a_sample_of_the_failures_says_so(scoring):
    mapping = _assess(_spec(_evidence(failed=8, failures=("", "None"))), scoring)
    assert mapping.refinement is not None
    assert "2 of 8 failed rows shown" in mapping.refinement


def test_no_null_if_for_a_column_that_cannot_hold_nulls(scoring):
    spec = _spec(
        _evidence(failed=2, failures=("", "None")), target="order.order_id", paths=("order_id",)
    )
    mapping = _assess(spec, scoring)
    assert mapping.refinement is not None and "null_if" not in mapping.refinement
    assert "not nullable" in mapping.refinement


def test_the_queue_keeps_decided_mappings_apart_from_unresolved_work(scoring):
    spec = _spec(_evidence(proposer="low"), status="needs_review")
    assessed = routing.assess(spec, None, "assisted", scoring, FIELDS)
    data = assessed.model_dump(mode="json")
    second = dict(data["mappings"][0], mapping_id="m-002", target="order.placed_at")
    second["source_paths"] = ["placed_at"]
    second["review"] = {"status": "approved", "reviewer": "ana"}
    third = dict(second, mapping_id="m-003", target="order.meta_flag", source_paths=["`Meta`"])
    third["review"] = {"status": "rejected", "reviewer": "ana"}
    data["mappings"] += [second, third]
    queue = routing.review_queue(MigrationSpec.model_validate(data), None, scoring)
    assert [(q.mapping_id, q.group) for q in queue] == [
        ("m-001", "score"),
        ("m-002", "decided"),
        ("m-003", "decided"),
    ]


def test_the_spec_records_the_review_mode_it_was_routed_under(scoring):
    assessed = routing.assess(_spec(_evidence()), None, "strict", scoring, FIELDS)
    assert assessed.review_mode == "strict"


@pytest.mark.parametrize(
    "change",
    [
        {"signature_consistent_min": 1.5},
        {"transform_partial_min": 0.99, "transform_strong_min": 0.9},
        {"signature_contradicts_below": 0.99},
        {"provisional_accept_min_score": 101},
        {"impact_key": 0},
        {"competitor_cap": 0},
        {"lossy_nulls_introduced_max": -0.1},
    ],
)
def test_an_inconsistent_scoring_policy_is_refused(scoring, change):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        type(scoring).model_validate(scoring.model_dump() | change)


def test_points_that_rise_as_evidence_weakens_or_exceed_100_are_refused(scoring):
    from pydantic import ValidationError

    data = scoring.model_dump()
    rising = dict(
        data, points=dict(data["points"], verifier={"agree": 15, "uncertain": 40, "disagree": 0})
    )
    with pytest.raises(ValidationError, match="must not rise"):
        type(scoring).model_validate(rising)
    over = dict(
        data, points=dict(data["points"], verifier={"agree": 60, "uncertain": 15, "disagree": 0})
    )
    with pytest.raises(ValidationError, match="above 100"):
        type(scoring).model_validate(over)


# --- target quality (ADR-0025) -----------------------------------------------------------------


QUOTED = ("40% of outputs are still quoted literals (u'x', 'x'): parse_embedded ...",)


def test_target_quality_issues_never_provisionally_accept_and_suggest_a_fix(scoring):
    issues = Representation(level="issues", detail="100 outputs measured", findings=QUOTED)
    mapping = _assess(_spec(_evidence(representation=issues)), scoring)
    assert mapping.score == 100, "target quality never enters the score"
    assert mapping.review.status == "needs_review"
    assert "target quality issues" in (mapping.review.note or "")
    assert mapping.refinement == "target quality: " + QUOTED[0]


def test_unassessed_target_quality_is_never_read_as_clean(scoring):
    for quality in (
        None,
        Representation(level="not_assessed", detail="12 non-null outputs, fewer than 30"),
    ):
        mapping = _assess(_spec(_evidence(representation=quality)), scoring)
        assert mapping.review.status == "needs_review"
        assert "target quality not assessed" in (mapping.review.note or "")


def test_accepted_raw_is_shown_and_suggests_nothing(scoring):
    accepted = Representation(
        level="issues", detail="100 outputs measured", findings=QUOTED, accepted="as sent (anna)"
    )
    mapping = _assess(_spec(_evidence(representation=accepted)), scoring)
    assert mapping.review.status == "needs_review"
    assert "accepted raw: as sent (anna)" in (mapping.review.note or "")
    assert mapping.refinement is None
