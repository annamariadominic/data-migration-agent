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


def test_evidence_records_its_provenance(designed_migration):
    from dma.agent.verify import PROMPT

    service, mid, _ = designed_migration(ANSWERS)
    spec = service.map_design(mid)
    checks = service.design_state(mid).checks
    provenance = spec.evidence_provenance
    assert provenance is not None and checks is not None
    assert provenance.sample_sha256 == checks.provenance.sample_sha256
    assert provenance.profile_id == checks.provenance.profile_id
    assert provenance.max_edge_cases == checks.provenance.max_edge_cases
    assert provenance.scoring_sha256 == service.settings.config.scoring.fingerprint()
    assert provenance.verification_prompt == PROMPT
    assert provenance.algorithms["sample_execute"].startswith("mappings/")


def test_evidence_redraws_the_sample_with_the_checks_recorded_edge_cap(
    designed_migration, monkeypatch
):
    from dma import profile as profiler

    service, mid, _ = designed_migration(ANSWERS)  # checked with the cap of 50
    caps = []
    real = profiler.validation_sample

    def spy(*args, **kwargs):
        caps.append(args[5])
        return real(*args, **kwargs)

    monkeypatch.setattr(profiler, "VALIDATION_EDGE_CASES", 3)
    monkeypatch.setattr(profiler, "validation_sample", spy)
    service.map_design(mid)
    assert caps[-1] == 50  # the recorded cap, not today's


def test_a_sample_that_no_longer_matches_the_checks_digest_is_not_measured(
    designed_migration, monkeypatch
):
    service, mid, transport = designed_migration(ANSWERS)
    monkeypatch.setattr(
        "dma.service.design_validation.sample_digest", lambda raws: "0" * 64
    )  # the batch's records changed under the frozen checks
    spec = service.map_design(mid)
    signals = spec.mappings[0].evidence.signals  # type: ignore[union-attr]
    assert signals.transform.state == "not_assessed"
    assert "is not the one the design's data checks measured" in signals.transform.detail
    assert signals.verifier.state == "not_assessed" and transport.l5 == []


def test_a_hung_sample_execution_is_stopped_at_its_timeout():
    import os
    import sys
    import time

    from dma.service import evidence

    started = time.monotonic()
    command = [sys.executable, "-c", "import time; time.sleep(60)"]
    with pytest.raises(evidence.SampleExecuteFailed, match="timed out"):
        evidence.run_bounded(command, dict(os.environ), timeout=0.5)
    assert time.monotonic() - started < 10


# --- routing (T21) ------------------------------------------------------------------------


def test_mapping_routes_every_mapping_by_its_evidence(designed_migration):
    service, mid, _ = designed_migration(ANSWERS)
    spec = service.map_design(mid)
    by = _by_target(spec)
    key = by["order.order_id"]
    assert key.review.status == "needs_review"
    assert [r.condition for r in key.mandatory_review] == [1]
    plain = by["order.customer_name"]  # no domain: no signature, no competitor search
    assert plain.score == 40 + 15 + 10 and plain.coverage == 3  # no competitors either
    assert plain.review.status == "needs_review" and plain.mandatory_review == ()
    assert all(m.score is not None for m in spec.mappings if m.review.status != "blocked")


def test_a_wrong_mapping_with_a_disagreeing_verifier_is_flagged(designed_migration, monkeypatch):
    wrong = mapping_answer("order_item")
    wrong["mappings"][2] = {
        **wrong["mappings"][2],
        "source_paths": ["order_id"],
        "transform": [{"op": "cast", "to": "bigint"}],
    }

    def measure(raws, edges, schema, spec, requests, scoring):
        qty = next(m.mapping_id for m in spec.mappings if m.target == "order_item.qty")
        return mapping_measurements(
            spec, requests, **{qty: {"failed": 40, "non_null_outputs": 0, "nulls_introduced": 40}}
        )

    monkeypatch.setattr("dma.service.evidence.run_sample_execute", measure)
    service, mid, _ = designed_migration(
        [ANSWERS[0], wrong, ANSWERS[2]], verdicts={"qty": ("disagree", "wrong_source")}
    )
    qty = _by_target(service.map_design(mid))["order_item.qty"]
    assert qty.review.status == "needs_review"
    assert {r.condition for r in qty.mandatory_review} == {3, 5, 6}


def test_strict_mode_sends_every_mapping_to_review(designed_migration, config_path):
    import re

    text = config_path.read_text()
    config_path.write_text(re.sub(r"^review_mode:.*$", "review_mode: strict", text, flags=re.M))
    service, mid, _ = designed_migration(ANSWERS)
    spec = service.map_design(mid)
    assert {m.review.reviewer for m in spec.mappings} == {"strict_mode"}


def test_assisted_mode_provisionally_accepts_strong_evidence_on_a_plain_column(
    designed_migration,
):
    """customer_name with a pattern facet its outputs all fit: every signal assessed and
    positive, and nothing mandatory."""
    from design_helpers import proposal

    answer = proposal()
    answer["entities"][0]["columns"][1]["domain"] = {
        "min": None,
        "max": None,
        "accepted_values": None,
        "pattern": "[A-Z].*",
        "cardinality": None,
    }
    service, mid, _ = designed_migration(ANSWERS, design=answer)
    spec = service.map_design(mid)
    name = _by_target(spec)["order.customer_name"]
    assert name.review.status == "provisionally_accepted", name.review.note
    assert name.score == 100 and name.coverage == 5
