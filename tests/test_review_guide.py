"""The review guide: piles, suggested justifications and blockers by root cause. Read-only:
it never approves anything and never loosens a precondition."""

from __future__ import annotations

import pytest
from design_helpers import mapping_answer
from pydantic import TypeAdapter

from dma.service import review_guide as guide
from dma.spec.design import DeferredCheck
from dma.spec.evidence import MandatoryReason, Representation, SamplePair, SampleStats
from dma.spec.models import Review
from dma.spec.operators import OperatorCall

_OP = TypeAdapter(OperatorCall)

pytestmark = pytest.mark.unit

ANSWERS = [mapping_answer(e) for e in ("order", "order_item", "order_tag")]


@pytest.fixture
def spec(designed_migration):
    service, mid, _ = designed_migration(ANSWERS)
    return service.map_design(mid)


def _with(m, **evidence):
    return m.model_copy(update={"evidence": m.evidence.model_copy(update=evidence)})


def _clean(m):
    """The mapping as a clean, low-risk candidate: no mandatory reason, clean target quality,
    nothing for screening to find."""
    clean = Representation(level="clean", detail="40 outputs measured")
    return _with(m, representation=clean, verification=None).model_copy(
        update={"mandatory_review": (), "refinement": None}
    )


def _deferred(m, status="unresolved"):
    return DeferredCheck(
        entity=m.target.split(".")[0],
        check="type_consistent",
        target=m.target,
        column=m.target,
        status=status,
        detail="parse_embedded parsed only 97.5% of 40 non-null inputs, under 98%",
        mapping_id=m.mapping_id,
    )


def test_each_pile_has_its_own_rule(spec):
    m = _clean(spec.mappings[1])
    assert guide.place(m, {}).category == "bulk"

    keyed = m.model_copy(
        update={"mandatory_review": (MandatoryReason(condition=1, reason="a key"),)}
    )
    assert guide.place(keyed, {}) == guide.Placement(m.mapping_id, "individual", ("a key",))

    thin = _with(m, representation=Representation(level="not_assessed", detail="2 outputs"))
    assert guide.place(thin, {}).category == "quality"

    pending = guide.unresolved_deferred([_deferred(m)])
    assert guide.place(m, pending).reasons == ("deferred type consistent unresolved",)
    assert guide.unresolved_deferred([_deferred(m, "resolved")]) == {}

    blocked = m.model_copy(update={"invalid": "the chain produces string"})
    assert guide.place(blocked, {}).category == "blocked"

    done = m.model_copy(update={"review": Review(status="approved", reviewer="ana")})
    assert guide.place(done, {}).category == "decided"


def test_accepted_raw_quality_is_not_an_exception(spec):
    accepted = Representation(
        level="issues", detail="d", findings=("quoted",), accepted="raw (ana)"
    )
    assert guide.place(_with(_clean(spec.mappings[1]), representation=accepted), {}).category == (
        "bulk"
    )


def test_evidence_screening_moves_a_clean_mapping_to_individual_review(spec):
    m = _clean(spec.mappings[1])
    failing = _with(m, sample=SampleStats(rows=10, non_null_inputs=10, failed=2,
                                          non_null_outputs=8, nulls_introduced=2))  # fmt: skip
    placed = guide.place(failing, {})
    assert placed.category == "individual" and placed.reasons == (
        "2 failed transformation(s) on the sample",
    )
    refined = m.model_copy(update={"refinement": "trim the sentinel"})
    assert guide.place(refined, {}).reasons == ("a refinement is suggested",)


def test_placements_follow_the_queue_order(spec):
    order = [m.mapping_id for m in reversed(spec.mappings)]
    assert [p.mapping_id for p in guide.placements(spec, [], order)] == order


def test_a_suggested_justification_states_the_evidence_and_claims_no_inspection(spec):
    m = _clean(spec.mappings[1])
    m = _with(
        m,
        sample=SampleStats(rows=2000, non_null_inputs=2, failed=0, non_null_outputs=2,
                           nulls_introduced=0),
        representation=Representation(
            level="not_assessed", detail="2 non-null outputs, fewer than 30"
        ),
    )  # fmt: skip
    text = guide.suggested_justification(m)
    assert text.startswith(
        "On the 2,000-row validation sample the mapping produced 2 non-null value(s) from 2 "
        "non-null input(s), with 0 failed transformation(s)."
    )
    assert "could not be assessed automatically: 2 non-null outputs, fewer than 30." in text
    assert text.endswith("Accepted as proposed on this recorded evidence for the current batch.")
    for claim in ("inspected", "reviewed", "verified by", "checked by", "looked at", "I "):
        assert claim not in text
    assert guide.suggested_justification(m) == text  # deterministic


def test_intentional_nulls_and_missing_signals_and_deferred_checks_are_named(spec):
    m = _clean(spec.mappings[1]).model_copy(
        update={"transform": (_OP.validate_python({"op": "null_if", "values": ["None"]}),)}
    )
    m = _with(
        m,
        sample=SampleStats(rows=50, non_null_inputs=40, failed=0, non_null_outputs=31,
                           nulls_introduced=9),
        pairs=(SamplePair(input=("None",), output=None, kind="frequent", count=8),),
    )  # fmt: skip
    text = guide.suggested_justification(m, [_deferred(m)])
    assert "9 non-null input(s) became null through null_if, with no failed step " in text
    assert "(for example 'None')" in text
    assert "Deferred check type consistent on " in text and "under 98%." in text
    missing = m.evidence.missing
    if missing:
        assert "Evidence signals not assessed: " + ", ".join(missing) in text


def test_a_failing_chain_is_never_described_as_intentional_nulls(spec):
    m = _clean(spec.mappings[1]).model_copy(
        update={"transform": (_OP.validate_python({"op": "null_if", "values": ["None"]}),)}
    )
    m = _with(m, sample=SampleStats(rows=50, non_null_inputs=40, failed=3, non_null_outputs=31,
                                    nulls_introduced=9))  # fmt: skip
    assert "became null" not in guide.suggested_justification(m)


def test_blockers_group_by_root_cause_with_their_consequences(spec):
    by = {m.target: m.mapping_id for m in spec.mappings}
    city = by["order.customer_name"]
    findings = [
        "1 review action(s) are not saved yet: Save review first",
        f"2 mapping(s) with status needs review: {city}, {by['order.order_id']}",
        "deferred check type_consistent on order.placed_at is unresolved: parsed 97.5%",
        "gold table by_name: it reads order.customer_name, which no runnable mapping fills, so "
        "it would be all null; approval moves such a table to rejected_gold",
        "entity order has no executable mapping",
        "the generated package does not compile: boom",
    ]
    groups = guide.group_blockers(findings, spec)
    assert [g.kind for g in groups] == ["unsaved", "undecided", "deferred", "validation"]
    undecided = groups[1]
    assert undecided.mapping_ids == [city, by["order.order_id"]]
    assert undecided.consequences == findings[3:5]
    assert groups[-1].findings == ["the generated package does not compile: boom"]
    assert sum(len(g.findings) + len(g.consequences) for g in groups) == len(findings)


def test_a_column_name_inside_another_is_not_a_consequence(spec):
    by = {m.target: m.mapping_id for m in spec.mappings}
    findings = [
        f"1 mapping(s) with status needs review: {by['order.order_id']}",
        "gold table t: it reads order.order_id_hash, which no runnable mapping fills",
    ]
    groups = guide.group_blockers(findings, spec)
    assert [g.kind for g in groups] == ["undecided", "validation"]
