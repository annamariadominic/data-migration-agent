"""Service: mapping a design gathers each mapping's evidence (T20, ADR-0018).

Outside the spark tier the mapping sample_execute is the `mapping_measurements` stub (every
mapping runs cleanly on 40 rows) and L5 answers through `WithVerifier`."""

from __future__ import annotations

import pytest
from design_helpers import mapping_answer, mapping_measurements

from dma.llm import MissingAPIKey

pytestmark = pytest.mark.unit

ANSWERS = [mapping_answer(e) for e in ("order", "order_item", "order_tag")]


def _by_target(spec):
    return {m.target: m for m in spec.mappings}


def test_every_runnable_mapping_carries_its_five_signals(designed_migration):
    service, mid, transport = designed_migration(ANSWERS)
    spec = service.map_design(mid)
    for mapping in spec.mappings:
        evidence = mapping.evidence
        assert evidence is not None
        assert evidence.signals.verifier.level == "agree"
        assert evidence.signals.transform.level == "strong"
        assert evidence.signals.proposer.level == mapping.proposer_confidence
        assert evidence.sample is not None and evidence.sample.rows == 40
        assert len(evidence.pairs) == 20
    assert len(transport.l5) == 3  # one L5 call per entity
    assert len(transport.requests) == 4  # L2, then one L4 call per entity: L5 is apart


def test_the_verifier_never_sees_the_proposers_rationale(designed_migration):
    service, mid, transport = designed_migration(ANSWERS)
    service.map_design(mid)
    prompts = "\n".join(r.prompt for r in transport.l5)
    assert "customer_name from customer.name" not in prompts  # mapping_answer's rationale
    assert '<mapping column="customer_name">' in prompts


def test_a_disagreeing_verifier_is_recorded_with_its_issue(designed_migration):
    service, mid, _ = designed_migration(
        ANSWERS, verdicts={"customer_name": ("disagree", "wrong_source")}
    )
    spec = service.map_design(mid)
    evidence = _by_target(spec)["order.customer_name"].evidence
    assert evidence is not None and evidence.verification is not None
    assert evidence.verification.verdict == "disagree"
    assert evidence.verification.issue == "wrong_source"
    assert (evidence.signals.verifier.state, evidence.signals.verifier.points) == ("negative", 0)


def test_a_failed_l5_call_leaves_the_verifier_not_assessed(designed_migration):
    service, mid, _ = designed_migration(
        ANSWERS, verdicts={"__raise__": MissingAPIKey("OPENAI_API_KEY is not set")}
    )
    spec = service.map_design(mid)
    signal = spec.mappings[0].evidence.signals.verifier  # type: ignore[union-attr]
    assert signal.state == "not_assessed" and "OPENAI_API_KEY" in signal.detail


def test_a_failed_sample_execution_leaves_execution_signals_not_assessed(
    designed_migration, monkeypatch
):
    from dma.service.evidence import SampleExecuteFailed

    def fail(*_):
        raise SampleExecuteFailed("the JVM did not start")

    monkeypatch.setattr("dma.service.evidence.run_sample_execute", fail)
    service, mid, transport = designed_migration(ANSWERS)
    spec = service.map_design(mid)
    signals = spec.mappings[0].evidence.signals  # type: ignore[union-attr]
    for signal in (signals.transform, signals.signature, signals.competitors, signals.verifier):
        assert signal.state == "not_assessed"
    assert "the JVM did not start" in signals.transform.detail
    assert signals.proposer.state == "positive"
    assert transport.l5 == []  # L5 is not asked without pairs


def test_l5_is_not_asked_about_a_mapping_the_sample_gave_no_pairs(designed_migration, monkeypatch):
    def measure(raws, edges, schema, spec, requests, scoring):
        return mapping_measurements(spec, requests, **{"m-002": {"error": "boom", "groups": []}})

    monkeypatch.setattr("dma.service.evidence.run_sample_execute", measure)
    service, mid, transport = designed_migration(ANSWERS)
    spec = service.map_design(mid)
    name = next(m for m in spec.mappings if m.mapping_id == "m-002")
    signal = name.evidence.signals.verifier  # type: ignore[union-attr]
    assert signal.state == "not_assessed" and "no pairs" in signal.detail
    prompts = "\n".join(r.prompt for r in transport.l5)
    assert name.target == "order.customer_name" and "customer_name" not in prompts


def test_a_wrong_mapping_shows_in_its_evidence(designed_migration, monkeypatch):
    """qty read from the order id: every value fails the cast, and L5 disagrees."""
    wrong = mapping_answer("order_item")
    wrong["mappings"][2] = {
        **wrong["mappings"][2],
        "source_paths": ["order_id"],
        "transform": [{"op": "cast", "to": "bigint"}],
    }

    def measure(raws, edges, schema, spec, requests, scoring):
        qty = next(m.mapping_id for m in spec.mappings if m.target == "order_item.qty")
        failed = {"failed": 40, "non_null_outputs": 0, "nulls_introduced": 40}
        return mapping_measurements(spec, requests, **{qty: failed})

    monkeypatch.setattr("dma.service.evidence.run_sample_execute", measure)
    service, mid, _ = designed_migration(
        [ANSWERS[0], wrong, ANSWERS[2]], verdicts={"qty": ("disagree", "wrong_source")}
    )
    spec = service.map_design(mid)
    evidence = _by_target(spec)["order_item.qty"].evidence
    assert evidence is not None
    assert evidence.signals.transform.level == "poor"
    assert evidence.signals.verifier.level == "disagree"
    assert all(p.kind == "frequent" for p in evidence.pairs)


def test_blocked_mappings_get_no_evidence(designed_migration):
    bad = mapping_answer("order")
    bad["mappings"][3]["transform"] = [{"op": "trim"}]
    service, mid, _ = designed_migration([bad, bad, bad, *ANSWERS[1:]])
    spec = service.map_design(mid)
    blocked = [m for m in spec.mappings if m.review.status == "blocked"]
    assert blocked and all(m.evidence is None for m in blocked)


def test_replaying_the_mapping_reproduces_its_evidence(designed_migration):
    service, mid, _ = designed_migration(ANSWERS)
    first = service.map_design(mid)
    again = service.map_design(mid)
    assert [m.evidence for m in again.mappings] == [m.evidence for m in first.mappings]
