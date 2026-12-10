"""Service: review actions, Save review and final spec approval (T22, ADR-0017)."""

from __future__ import annotations

import pytest
from design_helpers import mapping_answer

from dma.service import ReviewRefused
from dma.spec.models import executable_mappings

pytestmark = pytest.mark.unit

ANSWERS = [mapping_answer(e) for e in ("order", "order_item", "order_tag")]


@pytest.fixture
def mapped(designed_migration):
    """A migration with a draft agent spec v1 (every key needs review; the rest too, since the
    design declares no domain)."""
    service, mid, _ = designed_migration(ANSWERS)
    spec = service.map_design(mid)
    return service, mid, spec


def _ids(spec, *targets):
    by = {m.target: m.mapping_id for m in spec.mappings}
    return [by[t] for t in targets]


# --- the approvals log ----------------------------------------------------------------------


def test_each_action_appends_to_the_approvals_log_at_once(mapped):
    service, mid, spec = mapped
    (name,) = _ids(spec, "order.customer_name")
    first = service.approve_mappings(mid, [name], who="ana")
    second = service.reject_mappings(mid, [name], who="ana", note="wrong field")
    log = service.list_approvals(mid)
    assert [e.approval_id for e in log] == [first.approval_id, second.approval_id]
    assert [e.action for e in log] == ["approve", "reject"]
    assert log[1].note == "wrong field" and log[1].spec_version == 1
    assert service.get_spec(mid).spec_version == 1  # nothing is committed yet


def test_approve_all_provisional_records_the_mappings_it_approves(designed_migration):
    from design_helpers import proposal

    design = proposal()
    design["entities"][0]["columns"][1]["domain"] = {
        "min": None, "max": None, "accepted_values": None, "pattern": "[A-Z].*",
        "cardinality": None,
    }  # fmt: skip
    service, mid, _ = designed_migration(ANSWERS, design=design)
    spec = service.map_design(mid)
    provisional = [
        m.mapping_id for m in spec.mappings if m.review.status == "provisionally_accepted"
    ]
    assert provisional
    entry = service.approve_all_provisional(mid, who="ana")
    assert entry.action == "approve_all_provisional" and list(entry.mapping_ids) == provisional
    with pytest.raises(ReviewRefused, match="no provisionally accepted"):
        service.approve_all_provisional(mid, who="ana")  # the pending approval took them all


def test_unknown_or_blocked_mappings_are_refused(designed_migration):
    bad = mapping_answer("order")
    bad["mappings"][3]["transform"] = [{"op": "trim"}]
    service, mid, _ = designed_migration([bad, bad, bad, *ANSWERS[1:]])
    spec = service.map_design(mid)
    blocked = next(m.mapping_id for m in spec.mappings if m.review.status == "blocked")
    with pytest.raises(ReviewRefused, match="blocked"):
        service.approve_mappings(mid, [blocked], who="ana")
    with pytest.raises(ReviewRefused, match="m-999"):
        service.reject_mappings(mid, ["m-999"], who="ana")
    assert service.list_approvals(mid) == []
    service.reject_mappings(mid, [blocked], who="ana")  # rejecting a blocked one is fine


# --- Save review ----------------------------------------------------------------------------


def test_save_review_writes_one_version_listing_the_approval_ids(mapped):
    service, mid, spec = mapped
    name, qty = _ids(spec, "order.customer_name", "order_item.qty")
    a = service.approve_mappings(mid, [name], who="ana")
    b = service.approve_mappings(mid, [qty], who="ben", note="checked the pairs")
    saved = service.save_review(mid, who="ana")
    assert saved.spec_version == 2 and saved.parent_version == 1
    assert saved.status == "in_review"
    assert service.workspace.list_spec_versions(mid) == [1, 2]
    (entry,) = saved.change_log
    assert entry.spec_version == 2 and entry.approval_ids == (a.approval_id, b.approval_id)
    assert "saved by ana" in entry.summary
    by = {m.mapping_id: m for m in saved.mappings}
    assert (by[name].review.status, by[name].review.reviewer) == ("approved", "ana")
    assert by[qty].review.note == "checked the pairs"
    assert service.review_state(mid).pending == ()
    with pytest.raises(ReviewRefused, match="nothing to save"):
        service.save_review(mid, who="ana")


def test_a_later_action_on_the_same_mapping_wins(mapped):
    service, mid, spec = mapped
    (name,) = _ids(spec, "order.customer_name")
    service.approve_mappings(mid, [name], who="ana")
    service.reject_mappings(mid, [name], who="ana")
    saved = service.save_review(mid, who="ana")
    assert next(m for m in saved.mappings if m.mapping_id == name).review.status == "rejected"


def test_a_rejected_mapping_is_excluded_and_never_runs(mapped):
    service, mid, spec = mapped
    (name,) = _ids(spec, "order.customer_name")
    service.reject_mappings(mid, [name], who="ana", note="not the customer")
    saved = service.save_review(mid, who="ana")
    dispositions = {str(d.path): (d.status, d.reason) for d in saved.source_dispositions}
    assert dispositions["customer.name"] == ("excluded", "rejected_in_review")
    approved = saved.model_copy(update={"status": "approved"})
    assert name not in {m.mapping_id for m in executable_mappings(approved)}


# --- final approval -------------------------------------------------------------------------


def _review_everything(service, mid, spec, reject=()):
    rejected = set(_ids(spec, *reject))
    others = [m.mapping_id for m in spec.mappings if m.review.status != "blocked"]
    others = [i for i in others if i not in rejected]
    if others:
        service.approve_mappings(mid, others, who="ana")
    if rejected:
        service.reject_mappings(mid, sorted(rejected), who="ana")
    return service.save_review(mid, who="ana")


def test_final_approval_is_its_own_entry_and_the_approved_version(mapped):
    service, mid, spec = mapped
    _review_everything(service, mid, spec)
    assert service.review_state(mid).final_approval_findings == ()
    approved = service.approve_spec(mid, who="ana")
    assert approved.status == "approved" and approved.spec_version == 3
    assert approved.parent_version == 2
    final = service.list_approvals(mid)[-1]
    assert final.action == "final_approval" and final.spec_version == 2
    assert approved.change_log[-1].approval_ids == (final.approval_id,)
    assert service.approved_spec(mid) == approved


def test_final_approval_is_refused_while_a_mapping_needs_review(mapped):
    service, mid, _ = mapped
    findings = service.review_state(mid).final_approval_findings
    assert any("needs review" in f for f in findings)
    with pytest.raises(ReviewRefused, match="needs review"):
        service.approve_spec(mid, who="ana")
    assert all(e.action != "final_approval" for e in service.list_approvals(mid))


def test_final_approval_is_refused_while_review_actions_are_unsaved(mapped):
    service, mid, spec = mapped
    _review_everything(service, mid, spec)
    (name,) = _ids(spec, "order.customer_name")
    service.reject_mappings(mid, [name], who="ana")
    with pytest.raises(ReviewRefused, match="Save review"):
        service.approve_spec(mid, who="ana")


def test_final_approval_is_refused_when_a_key_has_no_executable_mapping(mapped):
    service, mid, spec = mapped
    _review_everything(service, mid, spec, reject=["order.order_id"])
    with pytest.raises(ReviewRefused, match=r"order\.order_id: a key column"):
        service.approve_spec(mid, who="ana")


def test_final_approval_lists_every_failing_precondition_at_once(mapped, monkeypatch):
    service, mid, _ = mapped
    monkeypatch.setattr(
        "dma.service.core.readiness_findings", lambda *a, **k: ["the spec fails readiness"]
    )
    findings = service.review_state(mid).final_approval_findings
    assert any("needs review" in f for f in findings)
    assert "the spec fails readiness" in findings


def test_review_actions_are_refused_on_an_approved_spec(mapped):
    service, mid, spec = mapped
    _review_everything(service, mid, spec)
    service.approve_spec(mid, who="ana")
    with pytest.raises(ReviewRefused, match="approved"):
        service.approve_mappings(mid, [spec.mappings[0].mapping_id], who="ana")


def test_execution_refuses_to_start_without_final_approval(mapped):
    from dma.service import SpecNotReady

    service, mid, spec = mapped
    batch = service.latest_batch(mid)
    with pytest.raises(SpecNotReady, match="no final approval"):
        service.run_pipeline(mid, batch.batch_id)


# --- the review queue -----------------------------------------------------------------------


def test_the_review_state_lists_mappings_in_priority_order_with_pending_actions(mapped):
    service, mid, spec = mapped
    (name,) = _ids(spec, "order.customer_name")
    service.reject_mappings(mid, [name], who="ana")
    state = service.review_state(mid)
    assert state.spec.spec_version == 1
    assert [e.action for e in state.pending] == ["reject"]
    queue = [q.mapping_id for q in state.queue]
    assert sorted(queue) == sorted(m.mapping_id for m in spec.mappings)
    keys = _ids(
        spec,
        "order.order_id",
        "order_item.order_id",
        "order_item.sku",
        "order_tag.order_id",
        "order_tag.tag",
    )
    assert set(queue[:5]) == set(keys)  # keys and relationships: mandatory, impact 3
    assert [q.group for q in state.queue[:5]] == ["mandatory"] * 5
    preview = {m.mapping_id: m for m in state.preview.mappings}
    assert preview[name].review.status == "rejected"
