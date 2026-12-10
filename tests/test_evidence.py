"""The five evidence signals, the competitor search and the verifier's pairs (T20, ADR-0018).

Thresholds and points come from `dma.yaml`'s `scoring` section (starting priors)."""

from __future__ import annotations

import pytest
from design_helpers import FIELDS

from dma.config import load_config
from dma.profile.models import PathProfile, SampleProfile, ValueCount
from dma.service import evidence
from dma.spec.evidence import SampleStats
from dma.spec.models import Column, ExpectedDomain, MigrationSpec

pytestmark = pytest.mark.unit


@pytest.fixture
def scoring(config_path):
    return load_config(config_path, env_file=None).config.scoring


# --- transform ------------------------------------------------------------------------------


def _stats(inputs, failed, nulls=None):
    return SampleStats(
        rows=inputs + 2,
        non_null_inputs=inputs,
        failed=failed,
        non_null_outputs=inputs - (failed if nulls is None else nulls),
        nulls_introduced=failed if nulls is None else nulls,
    )


@pytest.mark.parametrize(
    ("inputs", "failed", "state", "level", "points"),
    [
        (100, 2, "positive", "strong", 10),  # 98% succeed
        (100, 3, "partial", "partial", 5),
        (100, 10, "partial", "partial", 5),  # 90% exactly
        (100, 11, "negative", "poor", 0),
    ],
)
def test_transform_evidence_bands_the_success_rate(scoring, inputs, failed, state, level, points):
    signal = evidence.transform_signal(_stats(inputs, failed), scoring)
    assert (signal.state, signal.level, signal.points) == (state, level, points)


def test_transform_evidence_is_not_assessed_without_sample_execution(scoring):
    signal = evidence.transform_signal(None, scoring, why="the job failed")
    assert signal.state == "not_assessed" and signal.points == 0
    assert "the job failed" in signal.detail
    none = evidence.transform_signal(_stats(0, 0), scoring)
    assert none.state == "not_assessed" and "no non-null input" in none.detail


# --- value signature ------------------------------------------------------------------------

STARS = Column(name="stars", type="double", domain=ExpectedDomain(min=1, max=5))


@pytest.mark.parametrize(
    ("facets", "level", "points"),
    [
        ({"range": 1.0}, "consistent", 20),
        ({"range": 0.98}, "consistent", 20),
        ({"range": 0.97}, "partly", 10),
        ({"range": 0.79}, "contradicts", 0),
    ],
)
def test_the_value_signature_scores_every_declared_facet(scoring, facets, level, points):
    signal = evidence.signature_signal(STARS, facets, outputs=30, scoring=scoring)
    assert (signal.level, signal.points) == (level, points)


def test_one_contradicting_facet_contradicts_the_signature(scoring):
    column = Column(
        name="state", type="string", domain=ExpectedDomain(pattern="[A-Z]{2}", cardinality="low")
    )
    signal = evidence.signature_signal(
        column, {"pattern": 0.5, "cardinality": 1.0}, outputs=40, scoring=scoring
    )
    assert signal.level == "contradicts" and "pattern" in signal.detail


def test_the_value_signature_needs_30_outputs_and_a_domain(scoring):
    few = evidence.signature_signal(STARS, {"range": 1.0}, outputs=29, scoring=scoring)
    assert few.state == "not_assessed" and "29" in few.detail
    plain = Column(name="stars", type="double")
    none = evidence.signature_signal(plain, {}, outputs=100, scoring=scoring)
    assert none.state == "not_assessed" and "no expected domain" in none.detail


# --- proposer -------------------------------------------------------------------------------


def test_the_proposers_confidence_earns_its_points(scoring):
    assert evidence.proposer_signal("high", scoring).points == 15
    assert evidence.proposer_signal("medium", scoring).state == "partial"
    assert evidence.proposer_signal("low", scoring).state == "negative"
    assert evidence.proposer_signal(None, scoring).state == "not_assessed"


# --- verifier -------------------------------------------------------------------------------


def test_the_verifiers_verdict_earns_its_points(scoring):
    from dma.spec.evidence import Verification

    agree = evidence.verifier_signal(Verification(verdict="agree"), scoring)
    assert (agree.state, agree.points) == ("positive", 40)
    unsure = evidence.verifier_signal(Verification(verdict="uncertain"), scoring)
    assert (unsure.state, unsure.points) == ("partial", 15)
    no = evidence.verifier_signal(Verification(verdict="disagree", issue="unit"), scoring)
    assert (no.state, no.points) == ("negative", 0) and "unit" in no.detail
    skipped = evidence.verifier_signal(None, scoring, why="the call failed")
    assert skipped.state == "not_assessed" and "the call failed" in skipped.detail


# --- competing candidates -------------------------------------------------------------------

DOMAIN = {"min": 0, "max": 1000}


def _spec(*, alternatives=(), column="qty", path="@elem.qty", domain=DOMAIN, entity="order_item"):
    from design_helpers import frozen_design

    design, _ = frozen_design()
    data = design.model_dump(mode="json")
    for e in data["entities"]:
        for c in e["columns"]:
            if c["name"] == column and e["name"] == entity:
                c["domain"] = domain
    return MigrationSpec.model_validate(
        {
            "spec_version": 1,
            "origin": "agent",
            "source": {"source_id": "s", "contract_id": "c", "schema_fingerprint": "f"},
            "design": data,
            "mappings": [
                {
                    "mapping_id": "m-001",
                    "target": f"{entity}.{column}",
                    "design_version": 1,
                    "source_paths": [path],
                    "alternatives": [{"source_paths": list(alternatives)}],
                }
            ],
        }
    )


def _profile(*paths):
    return SampleProfile(
        record_count=10,
        candidate_keys=(),
        paths=tuple(
            PathProfile(
                path=p,
                type=t,
                all_null=False,
                count=10,
                null_count=0,
                null_rate=0.0,
                distinct_count=3,
                top_values=tuple(ValueCount(value=v, count=1) for v in top),
                patterns=(),
                embedded=None,
                element_paths=(),
            )
            for p, t, top in paths
        ),
    )


def test_candidates_are_leaves_one_registry_operator_from_the_column_type(scoring):
    spec = _spec()
    found, why = evidence.candidates(spec, spec.mappings[0], FIELDS, _profile(), scoring)
    assert why is None
    by_path = {c["path"]: c["transform"] for c in found}
    assert "@elem.qty" not in by_path  # the chosen path itself
    assert by_path["order_id"] == [{"op": "cast", "to": "bigint"}]
    assert by_path["@elem.sku"] == [{"op": "cast", "to": "bigint"}]
    assert "items[].qty" not in by_path and "customer" not in by_path  # unreadable, container


def test_the_profile_prefilters_candidates_whose_values_cannot_fit(scoring):
    spec = _spec()
    profile = _profile(
        ("order_id", "string", ["o1", "o2"]),  # no number in range
        ("tags", "string", ["5", "x"]),
    )
    found, _ = evidence.candidates(spec, spec.mappings[0], FIELDS, profile, scoring)
    paths = {c["path"] for c in found}
    assert "order_id" not in paths and "tags" in paths
    assert "customer.tier" not in paths  # all null in the contract


def test_the_prefilter_never_judges_raw_values_a_transform_would_change(scoring):
    flags = {"min": None, "max": None, "accepted_values": ["true", "false"], "pattern": None}
    spec = _spec(entity="order", column="meta_flag", path="`Meta`", domain=flags)
    profile = _profile(("tags", "string", ["Y", "N"]))  # to_boolean or a cast reads these
    found, why = evidence.candidates(spec, spec.mappings[0], FIELDS, profile, scoring)
    assert why is None and "tags" in {c["path"] for c in found}


def test_competitors_are_not_assessed_for_an_element_a_pre_transform_gives(scoring):
    tags = {"min": None, "max": None, "accepted_values": None, "pattern": "[a-z]+"}
    spec = _spec(entity="order_tag", column="tag", path="@elem", domain=tags)
    found, why = evidence.candidates(spec, spec.mappings[0], FIELDS, _profile(), scoring)
    assert found == [] and why is not None and "pre-transform" in why


def test_more_candidates_than_the_cap_are_not_assessed(scoring):
    spec = _spec()
    capped = scoring.model_copy(update={"competitor_cap": 2})
    found, why = evidence.candidates(spec, spec.mappings[0], FIELDS, _profile(), capped)
    assert found == [] and why is not None and "cap of 2" in why


def _measured(*candidates):
    return [{"path": p, "outputs": n, "facets": {"range": share}} for p, n, share in candidates]


def test_value_consistent_candidates_whose_names_overlap_are_plausible(scoring):
    spec = _spec(column="qty", path="`Meta`")  # an opaque chosen path
    column = spec.design.entities[1].columns[2]
    signal, kept = evidence.competitors_signal(
        spec.mappings[0],
        spec.design.entities[1],
        column,
        _measured(("@elem.qty", 50, 1.0), ("tags", 50, 0.5)),
        scoring,
    )
    assert [(c.path.segments[-1], c.plausible) for c in kept] == [("qty", True), ("tags", False)]
    assert (signal.level, signal.points) == ("one", 5)


def test_a_named_chosen_path_admits_only_overlapping_or_listed_competitors(scoring):
    spec = _spec(alternatives=["order_id"])
    column = spec.design.entities[1].columns[2]
    signal, kept = evidence.competitors_signal(
        spec.mappings[0],
        spec.design.entities[1],
        column,
        _measured(("order_id", 50, 1.0), ("tags", 50, 1.0), ("`Meta`", 40, 1.0)),
        scoring,
    )
    assert [c.plausible for c in kept] == [True, False, False]
    assert "alternative" in kept[0].why
    assert signal.level == "one"
    none, _ = evidence.competitors_signal(
        spec.mappings[0], spec.design.entities[1], column, [], scoring
    )
    assert (none.state, none.level, none.points) == ("positive", "none", 15)


def test_several_plausible_competitors_earn_nothing(scoring):
    spec = _spec(path="`Meta`")
    column = spec.design.entities[1].columns[2]
    signal, _ = evidence.competitors_signal(
        spec.mappings[0],
        spec.design.entities[1],
        column,
        _measured(("tags", 40, 1.0), ("order_id", 40, 1.0)),
        scoring,
    )
    assert (signal.state, signal.level, signal.points) == ("negative", "several", 0)


def test_competitors_are_not_assessed_when_a_candidate_did_not_run(scoring):
    spec = _spec()
    column = spec.design.entities[1].columns[2]
    measured = [*_measured(("tags", 40, 1.0)), {"path": "order_id", "error": "boom"}]
    signal, _ = evidence.competitors_signal(
        spec.mappings[0], spec.design.entities[1], column, measured, scoring
    )
    assert signal.state == "not_assessed" and "order_id" in signal.detail


def test_competitors_are_not_assessed_when_a_candidate_gave_too_few_outputs(scoring):
    spec = _spec()
    column = spec.design.entities[1].columns[2]
    signal, _ = evidence.competitors_signal(
        spec.mappings[0],
        spec.design.entities[1],
        column,
        _measured(("tags", 40, 1.0), ("order_id", 12, 1.0)),
        scoring,
    )
    assert signal.state == "not_assessed" and "order_id" in signal.detail


def test_competitors_are_not_assessed_without_a_domain_to_judge_them(scoring):
    spec = _spec(domain=None)
    found, why = evidence.candidates(spec, spec.mappings[0], FIELDS, _profile(), scoring)
    assert found == [] and why is not None and "expected domain" in why


# --- the verifier's pairs -------------------------------------------------------------------


def _group(value, count=1, failed=False, edge=False):
    return {
        "input": [value],
        "output": None if failed else value,
        "failed": failed,
        "edge": edge,
        "count": count,
    }


def test_pairs_take_failures_and_edge_rows_first_then_frequent_values(scoring):
    groups = (
        [_group(f"f{n}", failed=True) for n in range(8)]
        + [_group(f"e{n}", edge=True) for n in range(8)]
        + [_group(f"v{n}", count=n + 1) for n in range(30)]
    )
    pairs = evidence.select_pairs(groups, scoring, seed="42:m-001")
    kinds = [p.kind for p in pairs]
    assert len(pairs) == 20
    assert kinds.count("failure") == 5 and kinds.count("edge") == 5
    assert kinds.count("frequent") == 10
    assert pairs == evidence.select_pairs(groups, scoring, seed="42:m-001")  # seeded
    assert pairs != evidence.select_pairs(groups, scoring, seed="7:m-001")


def test_pairs_merge_a_value_seen_in_the_design_sample_and_as_an_edge(scoring):
    groups = [_group("a", count=3), _group("a", count=1, edge=True), _group("b")]
    pairs = evidence.select_pairs(groups, scoring, seed="s")
    assert [(p.input, p.kind, p.count) for p in pairs] == [
        (("a",), "edge", 4),
        (("b",), "frequent", 1),
    ]


def test_the_entitys_own_name_never_counts_as_overlap(scoring):
    """order_item.qty described as "the quantity of this order item": `order_id` shares
    "order" with the entity, which tells no column of it apart."""
    spec = _spec()
    data = spec.model_dump(mode="json")
    data["design"]["entities"][1]["columns"][2]["description"] = "quantity of the order item"
    spec = MigrationSpec.model_validate(data)
    entity = spec.design.entities[1]
    signal, kept = evidence.competitors_signal(
        spec.mappings[0], entity, entity.columns[2], _measured(("order_id", 40, 1.0)), scoring
    )
    assert kept[0].plausible is False and signal.level == "none"
