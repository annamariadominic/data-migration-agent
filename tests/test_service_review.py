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
    first = service.approve_mappings(
        mid, [name], who="ana", expected=service.review_state(mid).revision
    )
    second = service.reject_mappings(
        mid, [name], who="ana", note="wrong field", expected=service.review_state(mid).revision
    )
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
    entry = service.approve_all_provisional(
        mid, who="ana", expected=service.review_state(mid).revision
    )
    assert entry.action == "approve_all_provisional" and list(entry.mapping_ids) == provisional
    with pytest.raises(ReviewRefused, match="no provisionally accepted"):
        service.approve_all_provisional(
            mid, who="ana", expected=service.review_state(mid).revision
        )  # the pending approval took them all


def test_unknown_or_blocked_mappings_are_refused(designed_migration):
    bad = mapping_answer("order")
    bad["mappings"][3]["transform"] = [{"op": "trim"}]
    service, mid, _ = designed_migration([bad, bad, bad, *ANSWERS[1:]])
    spec = service.map_design(mid)
    blocked = next(m.mapping_id for m in spec.mappings if m.review.status == "blocked")
    with pytest.raises(ReviewRefused, match="blocked"):
        service.approve_mappings(
            mid, [blocked], who="ana", expected=service.review_state(mid).revision
        )
    with pytest.raises(ReviewRefused, match="m-999"):
        service.reject_mappings(
            mid, ["m-999"], who="ana", expected=service.review_state(mid).revision
        )
    assert service.list_approvals(mid) == []
    service.reject_mappings(
        mid, [blocked], who="ana", expected=service.review_state(mid).revision
    )  # rejecting a blocked one is fine


# --- Save review ----------------------------------------------------------------------------


def test_save_review_writes_one_version_listing_the_approval_ids(mapped):
    service, mid, spec = mapped
    name, qty = _ids(spec, "order.customer_name", "order_item.qty")
    a = service.approve_mappings(
        mid, [name], who="ana", expected=service.review_state(mid).revision
    )
    b = service.approve_mappings(
        mid, [qty], who="ben", note="checked the pairs", expected=service.review_state(mid).revision
    )
    saved = service.save_review(mid, who="ana", expected=service.review_state(mid).revision)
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
        service.save_review(mid, who="ana", expected=service.review_state(mid).revision)


def test_a_later_action_on_the_same_mapping_wins(mapped):
    service, mid, spec = mapped
    (name,) = _ids(spec, "order.customer_name")
    service.approve_mappings(mid, [name], who="ana", expected=service.review_state(mid).revision)
    service.reject_mappings(mid, [name], who="ana", expected=service.review_state(mid).revision)
    saved = service.save_review(mid, who="ana", expected=service.review_state(mid).revision)
    assert next(m for m in saved.mappings if m.mapping_id == name).review.status == "rejected"


def test_a_rejected_mapping_is_excluded_and_never_runs(mapped):
    service, mid, spec = mapped
    (name,) = _ids(spec, "order.customer_name")
    service.reject_mappings(
        mid, [name], who="ana", note="not the customer", expected=service.review_state(mid).revision
    )
    saved = service.save_review(mid, who="ana", expected=service.review_state(mid).revision)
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
        service.approve_mappings(
            mid, others, who="ana", expected=service.review_state(mid).revision
        )
    if rejected:
        service.reject_mappings(
            mid, sorted(rejected), who="ana", expected=service.review_state(mid).revision
        )
    return service.save_review(mid, who="ana", expected=service.review_state(mid).revision)


def test_final_approval_is_its_own_entry_and_the_approved_version(mapped):
    service, mid, spec = mapped
    _review_everything(service, mid, spec)
    assert service.review_state(mid).final_approval_findings == ()
    approved = service.approve_spec(mid, who="ana", expected=service.review_state(mid).revision)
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
        service.approve_spec(mid, who="ana", expected=service.review_state(mid).revision)
    assert all(e.action != "final_approval" for e in service.list_approvals(mid))


def test_final_approval_is_refused_while_review_actions_are_unsaved(mapped):
    service, mid, spec = mapped
    _review_everything(service, mid, spec)
    (name,) = _ids(spec, "order.customer_name")
    service.reject_mappings(mid, [name], who="ana", expected=service.review_state(mid).revision)
    with pytest.raises(ReviewRefused, match="Save review"):
        service.approve_spec(mid, who="ana", expected=service.review_state(mid).revision)


def test_final_approval_is_refused_when_a_key_has_no_executable_mapping(mapped):
    service, mid, spec = mapped
    _review_everything(service, mid, spec, reject=["order.order_id"])
    with pytest.raises(ReviewRefused, match=r"order\.order_id: a key column"):
        service.approve_spec(mid, who="ana", expected=service.review_state(mid).revision)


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
    service.approve_spec(mid, who="ana", expected=service.review_state(mid).revision)
    with pytest.raises(ReviewRefused, match="approved"):
        service.approve_mappings(
            mid,
            [spec.mappings[0].mapping_id],
            who="ana",
            expected=service.review_state(mid).revision,
        )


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
    service.reject_mappings(mid, [name], who="ana", expected=service.review_state(mid).revision)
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


# --- review findings (#23) ------------------------------------------------------------------


def _rev(service, mid):
    return service.review_state(mid).revision


def test_an_action_on_a_superseded_version_is_refused(mapped):
    service, mid, spec = mapped
    (name,) = _ids(spec, "order.customer_name")
    seen = _rev(service, mid)
    service.reject_mappings(mid, [name], who="ana", expected=seen)
    service.save_review(mid, who="ana", expected=_rev(service, mid))
    with pytest.raises(ReviewRefused, match="stale review"):
        service.approve_mappings(mid, [name], who="ben", expected=seen)


def test_save_and_final_approval_refuse_actions_the_reviewer_did_not_see(mapped):
    service, mid, spec = mapped
    (name,) = _ids(spec, "order.customer_name")
    seen = _rev(service, mid)
    service.reject_mappings(mid, [name], who="ben", expected=seen)  # someone else, meanwhile
    with pytest.raises(ReviewRefused, match="stale review"):
        service.save_review(mid, who="ana", expected=seen)
    with pytest.raises(ReviewRefused, match="stale review"):
        service.approve_spec(mid, who="ana", expected=seen)
    with pytest.raises(ReviewRefused, match="not a review revision"):
        service.save_review(mid, who="ana", expected="latest")


def test_a_blocked_mapping_stays_blocked_through_reject_save_approve(designed_migration):
    bad = mapping_answer("order")
    bad["mappings"][3]["transform"] = [{"op": "trim"}]
    service, mid, _ = designed_migration([bad, bad, bad, *ANSWERS[1:]])
    spec = service.map_design(mid)
    blocked = next(m.mapping_id for m in spec.mappings if m.review.status == "blocked")
    service.reject_mappings(mid, [blocked], who="ana", expected=_rev(service, mid))
    saved = service.save_review(mid, who="ana", expected=_rev(service, mid))
    assert next(m for m in saved.mappings if m.mapping_id == blocked).invalid is not None
    with pytest.raises(ReviewRefused, match="blocked by spec validity"):
        service.approve_mappings(mid, [blocked], who="ana", expected=_rev(service, mid))
    approved = saved.model_copy(update={"status": "approved"})
    assert blocked not in {m.mapping_id for m in executable_mappings(approved)}


def test_final_approval_is_idempotent(mapped):
    service, mid, spec = mapped
    _review_everything(service, mid, spec)
    seen = _rev(service, mid)
    first = service.approve_spec(mid, who="ana", expected=seen)
    again = service.approve_spec(mid, who="ana", expected=seen)  # a retry or second click
    assert again == first and service.workspace.list_spec_versions(mid) == [1, 2, 3]
    assert [e.action for e in service.list_approvals(mid)].count("final_approval") == 1


def test_a_final_approval_a_crash_interrupted_is_completed_not_logged_again(mapped, monkeypatch):
    service, mid, spec = mapped
    _review_everything(service, mid, spec)
    seen = _rev(service, mid)
    real = service.workspace.write_spec

    def crash(*args, **kwargs):
        raise OSError("the disk went away")

    monkeypatch.setattr(service.workspace, "write_spec", crash)
    with pytest.raises(OSError):
        service.approve_spec(mid, who="ana", expected=seen)
    monkeypatch.setattr(service.workspace, "write_spec", real)
    approved = service.approve_spec(mid, who="ana", expected=seen)
    finals = [e for e in service.list_approvals(mid) if e.action == "final_approval"]
    assert len(finals) == 1 and approved.change_log[-1].approval_ids == (finals[0].approval_id,)


def test_gold_comes_back_when_a_rejected_mapping_is_approved_again(mapped):
    from dma.service import review
    from dma.spec.models import MigrationSpec

    service, mid, spec = mapped
    data = spec.model_dump(mode="json")
    data["design"]["gold"] = [
        {
            "name": "orders_by_customer",
            "source": "order",
            "group_by": [{"column": "order.customer_name"}],
            "measures": [{"name": "n", "agg": "count"}],
        }
    ]
    v1 = MigrationSpec.model_validate(data)
    fields = service.get_contract(mid, v1.source.contract_id).fields
    (name,) = _ids(v1, "order.customer_name")

    def entry(n, action):
        from datetime import UTC, datetime

        from dma.spec.review import ApprovalEntry

        return ApprovalEntry(
            approval_id=f"a-{n:04d}", spec_version=n, action=action, mapping_ids=(name,),
            who="ana", at=datetime.now(UTC),
        )  # fmt: skip

    v2 = review.saved_version(v1, [entry(1, "reject")], fields, 2, who="ana", base=v1.design)
    assert v2.design.gold == () and v2.design.rejected_gold[0].name == "orders_by_customer"
    base = review.mapped_design([v1, v2], v2)
    v3 = review.saved_version(v2, [entry(2, "approve")], fields, 3, who="ana", base=base)
    assert [g.name for g in v3.design.gold] == ["orders_by_customer"]
    assert v3.design.rejected_gold == ()


def test_a_nullable_dedup_key_needs_an_executable_mapping(mapped):
    from dma.service.agent_spec import execution_blockers
    from dma.spec.models import MigrationSpec

    _, _, spec = mapped
    data = spec.model_dump(mode="json")
    data["design"]["entities"][0]["dedup"] = {"keys": ["customer_name"]}  # nullable
    (name,) = _ids(spec, "order.customer_name")
    for m in data["mappings"]:
        if m["mapping_id"] == name:
            m["review"] = {"status": "rejected", "reviewer": "ana"}
    blockers = execution_blockers(MigrationSpec.model_validate(data))
    assert any(b.startswith("order.customer_name: a key column") for b in blockers)


def test_a_validation_check_that_crashes_is_a_finding(mapped, monkeypatch):
    service, mid, _ = mapped

    def boom(*args, **kwargs):
        raise RuntimeError("codegen exploded")

    monkeypatch.setattr("dma.service.agent_spec.package_findings", boom)
    findings = service.review_state(mid).final_approval_findings
    assert any("could not be generated: RuntimeError: codegen exploded" in f for f in findings)


def test_strict_mode_does_not_take_a_stale_provisional_status(designed_migration):
    from design_helpers import proposal

    design = proposal()
    design["entities"][0]["columns"][1]["domain"] = {
        "min": None, "max": None, "accepted_values": None, "pattern": "[A-Z].*",
        "cardinality": None,
    }  # fmt: skip
    service, mid, _ = designed_migration(ANSWERS, design=design)
    spec = service.map_design(mid)  # routed in assisted mode
    assert spec.review_mode == "assisted"
    others = [
        m.mapping_id
        for m in spec.mappings
        if m.review.status == "needs_review" and m.invalid is None
    ]
    service.approve_mappings(mid, others, who="ana", expected=_rev(service, mid))
    service.save_review(mid, who="ana", expected=_rev(service, mid))
    strict = service.settings.config.model_copy(update={"review_mode": "strict"})
    service.settings = service.settings.__class__(config=strict, secrets=service.settings.secrets)
    findings = service.review_state(mid).final_approval_findings
    assert any("strict review mode" in f and "routed assisted" in f for f in findings)


def test_a_new_spec_version_never_strands_unsaved_review_actions(mapped):
    from dma.service import SpecConflict

    service, mid, spec = mapped
    (name,) = _ids(spec, "order.customer_name")
    service.reject_mappings(mid, [name], who="ana", expected=_rev(service, mid))
    with pytest.raises(SpecConflict, match="not saved yet"):
        service.map_design(mid)
    batch = service.latest_batch(mid)
    with pytest.raises(SpecConflict, match="agent"):
        service.use_dev_spec(mid, batch.batch_id)


def test_mapping_refuses_to_write_over_a_version_written_meanwhile(mapped, monkeypatch):
    from dma.service import SpecConflict, routing

    service, mid, spec = mapped
    real = routing.assess

    def meanwhile(*args, **kwargs):
        service.workspace.write_spec(mid, 2, spec.model_copy(update={"spec_version": 2}).to_json())
        return real(*args, **kwargs)

    monkeypatch.setattr("dma.service.core.routing.assess", meanwhile)
    with pytest.raises(SpecConflict, match="written while"):
        service.map_design(mid)


def test_a_damaged_approvals_log_is_refused(mapped):
    from dma.service import ApprovalsLogDamaged

    service, mid, spec = mapped
    service.approve_mappings(mid, [spec.mappings[1].mapping_id], who="ana", expected="1.0")
    log = service.workspace.migration_dir(mid) / "approvals.jsonl"
    log.write_bytes(b"garbage\n" + log.read_bytes())
    with pytest.raises(ApprovalsLogDamaged):
        service.review_state(mid)


# --- target quality (ADR-0025) -----------------------------------------------------------------


@pytest.fixture
def quoted_name(designed_migration, monkeypatch):
    """Like `mapped`, but customer_name's outputs are still quoted literals: issues."""
    from design_helpers import mapping_measurements

    def measure(raws, edges, schema, spec, requests, scoring):
        out = mapping_measurements(spec, requests)
        for m in spec.mappings:
            if m.target == "order.customer_name" and m.mapping_id in out:
                out[m.mapping_id]["representation"] |= {"quoted": 30}
        return out

    monkeypatch.setattr("dma.service.evidence.run_sample_execute", measure)
    service, mid, _ = designed_migration(ANSWERS)
    spec = service.map_design(mid)
    return service, mid, spec


def test_approve_skips_flagged_target_quality_and_says_so(quoted_name):
    service, mid, spec = quoted_name
    (name,) = _ids(spec, "order.customer_name")
    by_id = {m.mapping_id: m for m in spec.mappings}
    assert by_id[name].evidence.representation.level == "issues"
    others = [m.mapping_id for m in spec.mappings if m.review.status != "blocked"]
    entry = service.approve_mappings(
        mid, others, who="ana", expected=service.review_state(mid).revision
    )
    assert name not in entry.mapping_ids
    assert f"skipped 1 with target quality not clean ({name})" in (entry.note or "")
    with pytest.raises(ReviewRefused, match="accept_representation"):
        service.approve_mappings(
            mid, [name], who="ana", expected=service.review_state(mid).revision
        )


def test_accepting_target_quality_needs_a_justification_and_is_logged(quoted_name):
    service, mid, spec = quoted_name
    (name,) = _ids(spec, "order.customer_name")
    with pytest.raises(ReviewRefused, match="justification"):
        service.accept_representation(
            mid, [name], who="ana", justification=" ", expected=service.review_state(mid).revision
        )
    others = [m.mapping_id for m in spec.mappings if m.review.status != "blocked"]
    service.approve_mappings(mid, others, who="ana", expected=service.review_state(mid).revision)
    service.accept_representation(
        mid,
        [name],
        who="ana",
        justification="the source quotes names; kept as sent",
        expected=service.review_state(mid).revision,
    )
    assert service.list_approvals(mid)[-1].action == "accept_representation"
    saved = service.save_review(mid, who="ana", expected=service.review_state(mid).revision)
    accepted = next(m for m in saved.mappings if m.mapping_id == name)
    assert accepted.review.status == "approved"
    assert accepted.review.representation_accepted == "the source quotes names; kept as sent"
    assert service.review_state(mid).final_approval_findings == ()


def test_final_approval_refuses_unacknowledged_target_quality_issues(quoted_name):
    from dma.service import review
    from dma.spec.models import Review

    _, _, spec = quoted_name
    approved = spec.model_copy(
        update={
            "mappings": tuple(
                m.model_copy(update={"review": Review(status="approved", reviewer="ana")})
                for m in spec.mappings
            )
        }
    )
    findings = review.approval_findings(approved, (), "assisted")
    assert any("target-quality issues nobody acknowledged" in f for f in findings)
