"""E2E (M2/M3, T22): with no hand-written spec, an approved agent spec generates and publishes.

The migration on the Yelp-like fixture replays L2, L3, L4 and L5 from their cassettes (no API
key, no network), runs the real design data checks (the planted duplicate keys are overridden
with a recorded reason), designs gold, maps the design, and is reviewed through the service:
every mapping that can be approved is approved, the rest rejected, the review saved and the
spec given final approval. Execution is refused until then; afterwards the generated package
publishes silver (an entity and its exploded child) and a gold table citing the objective's
questions.
"""

from __future__ import annotations

import pytest
from test_gold_cassettes import CASSETTES as L3
from test_mapping_cassettes import CASSETTES as L4
from test_mapping_cassettes import L2, L5, _designed, _service

from dma.config import Secrets
from dma.service import SpecNotReady

pytestmark = pytest.mark.e2e


def test_an_approved_agent_spec_generates_and_publishes(config_path):
    service = _service(config_path, "replay_only", Secrets(), [L2, L3, L4, L5])
    mid = _designed(service)
    service.design_gold(mid)
    draft = service.map_design(mid)
    (batch,) = service.list_batches(mid)

    with pytest.raises(SpecNotReady, match="no final approval"):
        service.run_pipeline(mid, batch.batch_id)

    blocked = [m.mapping_id for m in draft.mappings if m.review.status == "blocked"]
    approvable = [m.mapping_id for m in draft.mappings if m.mapping_id not in blocked]
    service.approve_mappings(
        mid, approvable, who="e2e", expected=service.review_state(mid).revision
    )
    if blocked:
        service.reject_mappings(
            mid,
            blocked,
            who="e2e",
            note="blocked by validity",
            expected=service.review_state(mid).revision,
        )
    saved = service.save_review(mid, who="e2e", expected=service.review_state(mid).revision)
    assert saved.status == "in_review" and saved.parent_version == draft.spec_version

    approved = service.approve_spec(mid, who="e2e", expected=service.review_state(mid).revision)
    assert approved.status == "approved" and approved.origin == "agent"
    assert service.get_spec(mid) == approved

    run = service.run_pipeline(mid, batch.batch_id)
    report = service.get_report(mid, run.run_id)
    assert report is not None, run
    entities = approved.design.entities
    assert len(entities) >= 2
    exploded = [e.name for e in entities if e.row_source.kind == "explode"]
    assert exploded, [e.name for e in entities]
    for name in [e.name for e in entities]:
        assert report.tables[name].status == "published", (name, report.tables[name])
    questions = set(service.get_objective(mid).key_question_ids)
    gold = [t for t in approved.design.gold if set(t.serves_questions) <= questions]
    assert gold and all(t.serves_questions for t in gold)
    assert any(report.tables[t.name].status == "published" for t in gold)
