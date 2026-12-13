"""Design data checks, the gate before L3/L4 and the user's choice on failure (T17, ADR-0020)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading

import pytest
from design_helpers import FIELDS, measurements, proposal
from typer.testing import CliRunner

from dma.cli import app
from dma.config import DesignChecks, load_config
from dma.llm import ScriptedTransport
from dma.profile import validation_sample
from dma.service import DesignDecisionRefused, DesignNotReady, Service, Upload
from dma.service import design_validation as dv
from dma.spec.design import DesignDecision, ValidationProvenance
from dma.spec.objective import ObjectiveDraft
from dma.spec.paths import SpecPath

pytestmark = pytest.mark.unit

DATA = b"".join(
    json.dumps(
        {"order_id": f"o{i}", "customer": {"name": "A"}, "placed_at": "2026-01-01", "tags": "x"}
    ).encode()
    + b"\n"
    for i in range(5)
)
DRAFT = ObjectiveDraft(statement="Track orders", inferred=False, key_questions=("How many?",))
THRESHOLDS = DesignChecks(
    pk_unique_min_with_dedup=0.99, fk_containment_min=0.99, type_contradiction_max=0.5
)
DUPLICATES = {"order": {"rows": 10, "primary_key": {"complete_rows": 9, "distinct_keys": 8}}}
PROVENANCE = ValidationProvenance(
    profile_id="p",
    seed=42,
    design_sample_size=2000,
    max_edge_cases=50,
    schema_fingerprint="f" * 16,
    sample_sha256="0" * 64,
    thresholds=THRESHOLDS.model_dump(),
)


@pytest.fixture
def make(config_path, monkeypatch):
    """A migration with a confirmed objective whose L2 answers come from `script`, and whose
    sample_execute measures `counts(design, version)` (every check passes by default)."""

    def infer(landing, out, batch_id):
        contract = {
            "batch_id": batch_id,
            "spark_schema": {"type": "struct", "fields": []},
            "fields": [{"path": f.path, "type": f.type, "all_null": f.all_null} for f in FIELDS],
            "schema_fingerprint": "f" * 16,
            "parseable_records": 5,
            "parse_error_records": 0,
        }
        out.write_text(json.dumps(contract))

    monkeypatch.setattr("dma.service.batches.run_infer_schema", infer)

    def build(script, counts=None):
        transport = ScriptedTransport(script)
        transports = {"anthropic": transport, "openai": transport}
        service = Service(load_config(config_path, env_file=None), transports=transports)
        monkeypatch.setattr("dma.service.core.default_transports", lambda *_: transports)
        seen = []

        def run(raws, contract, design, skip):
            seen.append((raws, skip))
            return (counts or (lambda d, v: measurements(d)))(design, design.design_version)

        monkeypatch.setattr("dma.service.design_validation.run_sample_execute", run)
        m = service.create_migration("checks")
        service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=DATA)])
        service.confirm_objective(m.migration_id, DRAFT)
        return service, m.migration_id, transport, seen

    return build


def failing_first(design, version):
    """Duplicate order keys in design v001; v002 deduplicates and passes."""
    return measurements(design, **DUPLICATES) if version == 1 else measurements(design)


# --- Thresholds --------------------------------------------------------------------------------


def _design(service, mid):
    return service.get_design(mid).design


def test_every_check_passes_on_clean_counts(make):
    service, mid, _, _ = make([proposal()])
    service.design_silver(mid)
    report = service.check_design(mid)
    assert report.status == "passed" and report.failures == ()
    kinds = {(c.entity, c.check) for c in report.checks}
    assert ("order_item", "foreign_key_containment") in kinds
    assert ("order", "type_consistent") in kinds
    assert report.sample_records == 5 and report.edge_cases == 0


def test_a_primary_key_needs_the_dedup_threshold_only_with_dedup(make):
    service, mid, _, _ = make([proposal()])
    design = service.design_silver(mid).design
    near = {"rows": 100, "primary_key": {"complete_rows": 100, "distinct_keys": 99}}
    with_dedup = dv.evaluate(design, measurements(design, order=near), THRESHOLDS)
    order_pk = next(c for c in with_dedup if c.check == "primary_key_unique")
    assert order_pk.status == "passed" and order_pk.threshold == 0.99
    item_pk = dv.evaluate(design, measurements(design, order_item=near), THRESHOLDS)
    check = next(c for c in item_pk if c.entity == "order_item" and c.check == "primary_key_unique")
    assert check.status == "failed" and check.threshold == 1.0
    assert check.detail == (
        "primary key (order_id, sku) is unique on 99% of 100 sample rows (99 distinct keys); "
        "needs 100% without dedup"
    )


def test_missing_keys_count_against_uniqueness(make):
    service, mid, _, _ = make([proposal()])
    design = service.design_silver(mid).design
    (check, *_) = dv.evaluate(design, measurements(design, **DUPLICATES), THRESHOLDS)
    assert check.status == "failed" and check.measured == 0.8
    assert "1 row without a complete key" in check.detail
    assert check.finding.startswith("entity order: primary key (order_id) is unique on 80%")


def test_foreign_key_and_type_thresholds(make):
    service, mid, _, _ = make([proposal()])
    design = service.design_silver(mid).design
    counts = measurements(design)
    counts["entities"]["order_item"]["foreign_keys"][0]["contained"] = 9
    counts["entities"]["order"]["types"][2] |= {"values": 20, "contradicted": 10}
    checks = {(c.entity, c.check, c.status) for c in dv.evaluate(design, counts, THRESHOLDS)}
    assert ("order_item", "foreign_key_containment", "failed") in checks
    assert ("order_tag", "foreign_key_containment", "passed") in checks
    assert ("order", "type_consistent", "failed") in checks  # 50% is not below 50%
    failed = [c for c in dv.evaluate(design, counts, THRESHOLDS) if c.status == "failed"]
    assert failed[0].detail == (
        "column placed_at (timestamp) is contradicted by 50% of 20 values at placed_at; "
        "must be below 50%"
    )
    assert failed[1].detail == (
        "foreign key fk_order_item_order finds 90% of 10 child keys in order; needs 99%"
    )


def test_unassessable_checks_never_fail_a_design(make):
    service, mid, _, _ = make([proposal()])
    design = service.design_silver(mid).design
    counts = measurements(design)
    counts["entities"]["order"]["types"][3] = {
        "column": "meta_flag",
        "hint": "`Meta`",
        "not_assessed": "embedded json string: its type is checked at mapping time",
    }
    counts["entities"]["order_tag"] |= {"rows": 0}
    counts["entities"]["order_item"]["foreign_keys"][0] |= {"child_rows": 0, "contained": 0}
    checks = dv.evaluate(design, counts, THRESHOLDS)
    skipped = {(c.entity, c.check): c.detail for c in checks if c.status == "not_assessed"}
    assert skipped[("order", "type_consistent")].endswith("checked at mapping time")
    assert skipped[("order_tag", "primary_key_unique")].endswith("no rows in the sample")
    assert skipped[("order_item", "foreign_key_containment")].endswith("no child keys")
    assert all(c.status != "failed" for c in checks)


def test_embedded_strings_and_containers_are_not_assessed(make):
    service, mid, _, seen = make([proposal()])
    service.design_silver(mid)
    service.check_design(mid)
    (_, skip) = seen[0]
    assert skip["customer"].startswith("a struct") and skip["items"].startswith("an array")
    assert "order_id" not in skip


# --- The validation sample ---------------------------------------------------------------------


def test_the_validation_sample_adds_edge_cases_beyond_the_design_sample():
    rows = [{"id": f"k{i:02d}", "n": i} for i in range(20)]
    rows[13]["id"] = None
    rows[17]["n"] = 1000
    raws = [json.dumps(r) for r in rows]
    picked, edges = validation_sample(
        lambda: iter(raws), 5, 7, [SpecPath.parse("id")], [SpecPath.parse("n")]
    )
    records = [json.loads(r) for r in picked]
    assert len(picked) == 5 + edges and edges >= 2
    assert any(r["id"] is None for r in records) and any(r["n"] == 1000 for r in records)
    assert picked == [r for r in raws if r in picked]  # batch order, no duplicates
    again, _ = validation_sample(
        lambda: iter(raws), 5, 7, [SpecPath.parse("id")], [SpecPath.parse("n")]
    )
    assert again == picked
    capped, few = validation_sample(
        lambda: iter(raws), 5, 7, [SpecPath.parse("id")], [SpecPath.parse("n")], max_edge_cases=1
    )
    assert few == 1 and len(capped) == 6


def test_exploded_entities_give_no_root_edge_case_paths(make):
    service, mid, _, _ = make([proposal()])
    design = service.design_silver(mid).design
    keys, values = dv.key_and_value_paths(design)
    assert [str(p) for p in keys] == ["order_id"]
    assert [str(p) for p in values] == ["order_id", "customer.name", "placed_at", "`Meta`"]


# --- Stored once; the gate ---------------------------------------------------------------------


def test_checks_are_written_once_per_design_version(make):
    service, mid, _, seen = make([proposal()])
    service.design_silver(mid)
    first = service.check_design(mid, 1)
    assert service.check_design(mid, 1) == first and len(seen) == 1
    path = service.workspace.migration_dir(mid) / "designs" / "v001.checks.json"
    assert json.loads(path.read_text())["status"] == "passed"


def test_l3_and_l4_wait_for_the_checks(make):
    service, mid, _, _ = make([proposal()])
    service.design_silver(mid)
    with pytest.raises(DesignNotReady, match="has not been checked against the data yet"):
        service.require_ready_design(mid)
    service.check_design(mid)
    state = service.require_ready_design(mid)
    assert state.ready and state.validation is not None
    assert state.validation.status == "passed" and state.validation.findings == ()


def test_a_failed_design_blocks_until_the_user_decides(make):
    service, mid, _, _ = make([proposal()], counts=failing_first)
    service.design_silver(mid)
    report = service.check_design(mid)
    assert report.status == "failed" and len(report.failures) == 1
    state = service.design_state(mid)
    assert state.awaiting_decision and not state.ready
    with pytest.raises(DesignNotReady, match="failed 1 data check"):
        service.require_ready_design(mid)


def test_a_passing_or_unchecked_design_has_nothing_to_decide(make):
    service, mid, _, _ = make([proposal()])
    service.design_silver(mid)
    with pytest.raises(DesignDecisionRefused, match="not been checked"):
        service.abandon_design(mid, 1)
    service.check_design(mid)
    with pytest.raises(DesignDecisionRefused, match="passed its data checks"):
        service.override_design(mid, 1, reason="fine")
    with pytest.raises(DesignDecisionRefused, match="passed its data checks"):
        service.start_rerun_design(mid, 1)


# --- The three choices -------------------------------------------------------------------------


def test_proceeding_needs_a_reason_and_is_recorded_in_the_validation(make):
    service, mid, _, _ = make([proposal()], counts=failing_first)
    service.design_silver(mid)
    service.check_design(mid)
    with pytest.raises(DesignDecisionRefused, match="needs a reason"):
        service.override_design(mid, 1, reason="  ")
    service.override_design(mid, 1, reason="dedup lands in L4", who="anna")
    state = service.require_ready_design(mid)
    assert state.validation is not None
    assert state.validation.status == "overridden"
    assert state.validation.reason == "dedup lands in L4" and state.validation.who == "anna"
    assert state.validation.findings == tuple(c.finding for c in state.checks.failures)
    with pytest.raises(DesignDecisionRefused, match="already has a decision: override by anna"):
        service.abandon_design(mid, 1)


def test_an_abandoned_design_never_runs(make):
    service, mid, _, _ = make([proposal()], counts=failing_first)
    service.design_silver(mid)
    service.check_design(mid)
    decision = service.abandon_design(mid, 1, reason=" ", who="anna")
    assert decision.action == "abandon" and decision.reason is None
    with pytest.raises(DesignNotReady, match="design v001 was abandoned by anna"):
        service.require_ready_design(mid)


def one_duplicate(design, version):
    """The same data for every version: one duplicate order key in 100 rows, which fails
    without dedup (needs 100%) and passes with it (needs 99%)."""
    near = {"rows": 100, "primary_key": {"complete_rows": 100, "distinct_keys": 99}}
    return measurements(design, order=near)


def test_a_rerun_is_one_scoped_l2_call_frozen_and_checked_as_the_next_version(make):
    unfixed = proposal()
    unfixed["entities"][0]["dedup"] = False
    fixed = proposal()
    assert fixed["entities"][0]["dedup"]  # the re-run's answer adds dedup to order
    service, mid, transport, _ = make([unfixed, fixed], counts=one_duplicate)
    service.design_silver(mid)
    assert service.check_design(mid).status == "failed"
    new = service.rerun_design(mid, 1, who="anna")
    assert new.design_version == 2 and new.revises == 1 and new.parent_version == 1
    assert new.design.entities[0].dedup is not None
    assert service.design_state(mid, 2).checks.status == "passed"  # the correction fixed it
    assert new.revision_findings[0].startswith("entity order: primary key (order_id)")
    rerun_prompt = transport.requests[1].prompt
    assert "entity order: primary key (order_id) is unique on 99%" in rerun_prompt
    assert "Change only these entities: order, and only" in rerun_prompt
    assert len(transport.requests) == 2
    old = service.design_state(mid, 1)
    assert old.decision == DesignDecision.model_validate(
        old.decision.model_dump() | {"action": "rerun", "rerun_design_version": 2, "who": "anna"}
    )
    with pytest.raises(DesignNotReady, match="re-designed as v002; use that version"):
        service.require_ready_design(mid, 1)
    assert service.require_ready_design(mid).record.design_version == 2
    with pytest.raises(DesignDecisionRefused, match="already has a decision: rerun"):
        service.rerun_design(mid, 1)


def test_a_failed_rerun_records_no_decision(make):
    from dma.llm import MissingAPIKey
    from dma.service import DesignFailed

    service, mid, _, _ = make([proposal(), MissingAPIKey("no key")], counts=failing_first)
    service.design_silver(mid)
    service.check_design(mid)
    with pytest.raises(DesignFailed, match="re-run \\(L2\\) failed: no key"):
        service.rerun_design(mid, 1)
    state = service.design_state(mid, 1)
    assert state.decision is None and state.awaiting_decision
    assert [d.design_version for d in service.list_designs(mid)] == [1]


def test_the_affected_entities_include_a_foreign_keys_parent(make):
    service, mid, _, _ = make([proposal()])
    design = service.design_silver(mid).design
    counts = measurements(design)
    counts["entities"]["order_tag"]["foreign_keys"][0]["contained"] = 0
    report = dv.report(
        service.get_design(mid),
        dv.evaluate(design, counts, THRESHOLDS),
        sample_records=10,
        edge_cases=0,
        provenance=PROVENANCE,
    )
    assert dv.affected_entities(design, report) == ("order", "order_tag")


def test_a_decision_is_shaped_by_its_action():
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    with pytest.raises(ValueError, match="needs a reason"):
        DesignDecision(design_version=1, action="override", who="a", decided_at=now)
    with pytest.raises(ValueError, match="names its new design version"):
        DesignDecision(design_version=1, action="rerun", who="a", decided_at=now)
    with pytest.raises(ValueError, match="names its new design version"):
        DesignDecision(
            design_version=1, action="abandon", who="a", decided_at=now, rerun_design_version=2
        )


# --- Jobs and CLI ------------------------------------------------------------------------------


def test_l2_then_the_checks_run_as_one_job(make, inline_jobs):
    service, mid, _, _ = make([proposal()], counts=failing_first)
    job = service.start_design_silver(mid)
    assert job.status == "succeeded"
    assert job.result == {"design_version": 1, "checks": "failed", "coverage": "complete"}
    assert service.design_state(mid).awaiting_decision


def test_check_and_rerun_jobs(make, inline_jobs):
    service, mid, _, _ = make([proposal(), proposal()], counts=failing_first)
    service.design_silver(mid)
    checked = service.start_check_design(mid)
    assert checked.result == {"design_version": 1, "checks": "failed", "coverage": "complete"}
    rerun = service.start_rerun_design(mid, 1, who="anna")
    assert rerun.status == "succeeded"
    assert rerun.result == {"design_version": 2, "checks": "passed", "coverage": "complete"}


def test_a_rerun_job_is_refused_before_it_starts(make, monkeypatch):
    service, mid, _, _ = make([proposal()])
    monkeypatch.setattr("dma.service.jobs.spawn_runner", lambda *_: os.getpid())
    service.design_silver(mid)
    with pytest.raises(DesignDecisionRefused):
        service.start_rerun_design(mid, 1)


runner = CliRunner()


def _cli(config_path, *args):
    return runner.invoke(app, [*args, "--config", str(config_path)])


def test_cli_design_run_shows_the_checks_and_the_choices(make, config_path, inline_jobs):
    _, mid, _, _ = make([proposal()], counts=failing_first)
    result = _cli(config_path, "design", "run", mid)
    assert result.exit_code == 0, result.output
    assert "data checks: failed (1 of" in result.output
    assert "FAILED entity order: primary key (order_id) is unique on 80%" in result.output
    assert "dma design rerun" in result.output and "dma design override" in result.output


def test_cli_override_and_abandon(make, config_path, inline_jobs):
    service, mid, _, _ = make([proposal()], counts=failing_first)
    _cli(config_path, "design", "run", mid)
    refused = _cli(config_path, "design", "override", mid, "--version", "1", "--reason", " ")
    assert refused.exit_code == 1 and "needs a reason" in refused.output
    ok = _cli(config_path, "design", "override", mid, "--version", "1", "--reason", "known dupes")
    assert ok.exit_code == 0, ok.output
    assert "design v001: proceeding past failed data checks (known dupes)" in ok.output
    shown = _cli(config_path, "design", "show", mid)
    assert "validation: overridden" in shown.output
    again = _cli(config_path, "design", "abandon", mid, "--version", "1")
    assert again.exit_code == 1 and "already has a decision" in again.output


def test_cli_rerun_and_check(make, config_path, inline_jobs):
    service, mid, _, _ = make([proposal(), proposal()], counts=failing_first)
    _cli(config_path, "design", "run", mid)
    result = _cli(config_path, "design", "rerun", mid, "--version", "1")
    assert result.exit_code == 0, result.output
    assert "design v002 (live, objective v001, 0 repairs; revises v001)" in result.output
    assert "data checks: passed" in result.output
    checked = _cli(config_path, "design", "check", mid, "--version", "2")
    assert checked.exit_code == 0 and "data checks: passed" in checked.output


# --- Coverage: an unmeasured check is not a pass ---------------------------------------------


def _not_assessed(design, why="not assessable"):
    counts = measurements(design)
    for e in design.entities:
        c = counts["entities"][e.name]
        c["primary_key"] = {"not_assessed": why}
        c["foreign_keys"] = [{"name": fk.name, "not_assessed": why} for fk in e.foreign_keys]
        c["types"] = [t | {"not_assessed": why} for t in c["types"]]
    return counts


def test_a_design_with_nothing_assessed_is_unverified_not_validated(make, config_path):
    service, mid, _, _ = make([proposal()], counts=lambda d, v: _not_assessed(d))
    service.design_silver(mid)
    report = service.check_design(mid)
    assert report.status == "passed" and report.coverage == "none" and report.assessed == 0
    assert report.summary == "passed, but no check could be assessed"
    # the gate is unchanged: not-assessed checks never block L3 and L4
    assert service.require_ready_design(mid).ready
    shown = _cli(config_path, "design", "show", mid)
    assert "coverage: none: no check could be assessed; the design is unverified" in shown.output


def test_a_partly_assessed_design_says_how_much_was_measured(make):
    def counts(design, version):
        result = measurements(design)
        result["entities"]["order"]["primary_key"] = {
            "not_assessed": "key column order_id has 2 source hints (a, b); the mapping decides"
        }
        return result

    service, mid, _, _ = make([proposal()], counts=counts)
    service.design_silver(mid)
    report = service.check_design(mid)
    assert report.status == "passed" and report.coverage == "partial"
    assert report.summary == f"passed ({len(report.checks) - 1} of {len(report.checks)} assessed)"
    (skipped,) = report.not_assessed
    assert skipped.check == "primary_key_unique" and "2 source hints" in skipped.detail


def test_a_pre_transform_that_drops_records_fails_the_design(make):
    service, mid, _, _ = make([proposal()])
    design = service.design_silver(mid).design
    counts = measurements(design)
    counts["entities"]["order_tag"]["row_source"] = {"inputs": 10, "failed": 3}
    checks = dv.evaluate(design, counts, THRESHOLDS)
    (failed,) = [c for c in checks if c.status == "failed"]
    assert failed.entity == "order_tag" and failed.check == "row_source_complete"
    assert failed.detail == (
        "the row-source pre-transform cannot read 30% of 10 records (3 records give no rows); "
        "at most 1%"
    )
    counts["entities"]["order_tag"]["row_source"] = {"inputs": 0, "failed": 0}
    (row_source,) = [
        c for c in dv.evaluate(design, counts, THRESHOLDS) if c.target.startswith("row")
    ]
    assert row_source.status == "not_assessed"


# --- Reproducible: pinned to the design's own profile ------------------------------------------


def test_the_checks_use_the_designs_profile_not_the_current_sampling(make, config_path):
    service, mid, _, seen = make([proposal()])
    record = service.design_silver(mid)
    changed = config_path.read_text().replace("seed: 42", "seed: 7")
    changed = changed.replace("design_sample_size: 2000", "design_sample_size: 3")
    config_path.write_text(changed)
    later = Service(load_config(config_path, env_file=None))
    report = later.check_design(mid)
    provenance = report.provenance
    assert provenance.profile_id == record.generation.profile_id
    assert (provenance.seed, provenance.design_sample_size) == (42, 2000)
    (raws, _) = seen[0]
    assert len(raws) == 5  # the design's 2000-record sample holds the whole batch
    assert provenance.sample_sha256 == dv.sample_digest(raws)
    assert provenance.thresholds["fk_containment_min"] == 0.99
    stored = json.loads(
        (service.workspace.migration_dir(mid) / "designs" / "v001.checks.json").read_text()
    )
    assert stored["provenance"]["profile_id"] == record.generation.profile_id


def test_the_checks_refuse_to_run_without_the_designs_profile(make):
    service, mid, _, seen = make([proposal()])
    record = service.design_silver(mid)
    service.workspace.profile_path(mid, record.generation.profile_id).unlink()
    with pytest.raises(dv.SampleExecuteFailed, match="cannot be reproduced"):
        service.check_design(mid)
    assert seen == []


# --- Concurrent decisions ----------------------------------------------------------------------


def _during_rerun(transport, act):
    """Run `act` while the re-run's L2 call is in flight (the second L2 request)."""
    parse = transport.parse

    def interleaved(request):
        if len(transport.requests) == 1:
            act()
        return parse(request)

    transport.parse = interleaved


@pytest.mark.parametrize("action", ["override", "abandon", "rerun"])
def test_no_decision_lands_while_a_rerun_is_in_flight(make, action):
    service, mid, transport, _ = make([proposal(), proposal()], counts=failing_first)
    service.design_silver(mid)
    service.check_design(mid)
    refused = []

    def decide():
        with pytest.raises(DesignDecisionRefused, match="a rerun by anna is in progress") as err:
            if action == "override":
                service.override_design(mid, 1, reason="ship it", who="bo")
            elif action == "abandon":
                service.abandon_design(mid, 1, who="bo")
            else:
                service.rerun_design(mid, 1, who="bo")
        refused.append(err.value)

    _during_rerun(transport, decide)
    new = service.rerun_design(mid, 1, who="anna")
    assert len(refused) == 1
    state = service.design_state(mid, 1)
    assert state.decision.action == "rerun" and state.decision.who == "anna"
    assert state.decision.rerun_design_version == new.design_version == 2
    assert [d.design_version for d in service.list_designs(mid)] == [1, 2]  # one successor
    assert service.workspace.read_design_file(mid, 1, "claim") is None


def test_a_rerun_job_is_refused_while_a_decision_is_in_progress(make):
    service, mid, transport, _ = make([proposal(), proposal()], counts=failing_first)
    service.design_silver(mid)
    service.check_design(mid)
    refused = []

    def start_job():
        with pytest.raises(DesignDecisionRefused, match="in progress"):
            service.start_rerun_design(mid, 1)
        refused.append(True)

    _during_rerun(transport, start_job)
    service.rerun_design(mid, 1, who="anna")
    assert refused == [True]


def test_racing_decisions_record_exactly_one(make):
    service, mid, _, _ = make([proposal(), proposal()], counts=failing_first)
    service.design_silver(mid)
    service.check_design(mid)
    start = threading.Barrier(6)
    outcomes: list[str] = []

    def attempt(name, decide):
        start.wait()
        try:
            decide()
        except DesignDecisionRefused:
            outcomes.append("refused")
        else:
            outcomes.append(name)

    attempts = [
        ("rerun", lambda: service.rerun_design(mid, 1, who="a")),
        ("override", lambda: service.override_design(mid, 1, reason="r", who="b")),
        ("abandon", lambda: service.abandon_design(mid, 1, who="c")),
        ("override", lambda: service.override_design(mid, 1, reason="r", who="d")),
        ("abandon", lambda: service.abandon_design(mid, 1, who="e")),
        ("rerun", lambda: service.rerun_design(mid, 1, who="f")),
    ]
    threads = [threading.Thread(target=attempt, args=a) for a in attempts]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    winners = [o for o in outcomes if o != "refused"]
    assert len(outcomes) == 6 and len(winners) == 1
    decision = service.design_state(mid, 1).decision
    assert decision is not None and decision.action == winners[0]
    versions = [d.design_version for d in service.list_designs(mid)]
    assert versions == ([1, 2] if winners[0] == "rerun" else [1])
    assert service.workspace.read_design_file(mid, 1, "claim") is None


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def test_a_claim_left_by_a_dead_process_is_cleared(make):
    service, mid, _, _ = make([proposal()], counts=failing_first)
    service.design_silver(mid)
    service.check_design(mid)
    stale = {"pid": _dead_pid(), "token": "x", "action": "rerun", "who": "gone"}
    service.workspace.write_design_file(mid, 1, "claim", json.dumps(stale))
    service.override_design(mid, 1, reason="ship it", who="anna")
    assert service.design_state(mid, 1).decision.action == "override"
    assert service.workspace.read_design_file(mid, 1, "claim") is None


def test_a_successor_frozen_by_a_dead_rerun_is_recorded_not_designed_again(make):
    service, mid, transport, _ = make([proposal(), proposal()], counts=failing_first)
    service.design_silver(mid)
    service.check_design(mid)

    def die(*_args, **_kwargs):
        raise KeyboardInterrupt  # the process stops after freezing v002, before deciding

    original = service._decide
    service._decide = die  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt):
        service.rerun_design(mid, 1, who="anna")
    service._decide = original  # type: ignore[method-assign]
    # as if the process had died holding the claim
    stale = {"pid": _dead_pid(), "token": "x", "action": "rerun", "who": "anna"}
    service.workspace.write_design_file(mid, 1, "claim", json.dumps(stale))
    with pytest.raises(DesignDecisionRefused, match="already has a decision: rerun by recovered"):
        service.rerun_design(mid, 1, who="anna")
    assert service.design_state(mid, 1).decision.rerun_design_version == 2
    assert [d.design_version for d in service.list_designs(mid)] == [1, 2]
    assert len(transport.requests) == 2


# --- representation_fit and accept_raw (ADR-0025) ----------------------------------------------


@pytest.mark.representation_fit
def test_representation_fit_runs_with_the_data_checks_and_reports_sparse_paths(make):
    service, mid, _, _ = make([proposal()])
    service.design_silver(mid)
    report = service.check_design(mid)
    fit = [c for c in report.checks if c.check == "representation_fit"]
    assert fit, "representation_fit runs with the data checks"
    # the source has 5 records: fewer than representation_min_values, so nothing is claimed
    assert {c.status for c in fit} == {"not_assessed"}
    assert all("too sparse" in c.detail for c in fit)
    assert report.status == "passed" and report.coverage == "partial"


def test_an_override_records_accepted_raw_columns_that_exist(make):
    from dma.spec.design import AcceptRaw

    service, mid, _, _ = make([proposal()], counts=failing_first)
    service.design_silver(mid)
    service.check_design(mid)
    with pytest.raises(DesignDecisionRefused, match="no column of the design: order.nope"):
        service.override_design(
            mid, 1, reason="ok", accept_raw=[AcceptRaw(entity="order", column="nope", reason="x")]
        )
    accepted = AcceptRaw(entity="order", column="customer_name", reason="free text as written")
    decision = service.override_design(mid, 1, reason="ok", who="anna", accept_raw=[accepted])
    assert decision.accept_raw == (accepted,)


def test_only_an_override_accepts_raw_columns():
    from datetime import UTC, datetime

    from dma.spec.design import AcceptRaw

    raw = (AcceptRaw(entity="e", column="c", reason="r"),)
    with pytest.raises(ValueError, match="only an override"):
        DesignDecision(
            design_version=1,
            action="abandon",
            who="a",
            decided_at=datetime.now(UTC),
            accept_raw=raw,
        )
