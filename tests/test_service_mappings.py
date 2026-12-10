"""Service and CLI: L4 maps a checked design into an agent spec (T18)."""

from __future__ import annotations

import json

import pytest
from design_helpers import (
    FIELDS,
    ByEntityTransport,
    mapping_answer,
    measurements,
    proposal,
    untyped,
)
from typer.testing import CliRunner

from dma.cli import app
from dma.config import Settings, load_config
from dma.llm import MissingAPIKey, SchemaUnsupported, ScriptedTransport
from dma.service import DesignNotReady, MappingFailed, Service, Upload
from dma.spec.models import MigrationSpec
from dma.spec.objective import ObjectiveDraft

pytestmark = pytest.mark.unit

DATA = (
    b'{"order_id": "o1", "customer": {"name": "A", "tier": null}, "placed_at": "2026-01-01",'
    b' "tags": "x,y", "items": [{"sku": "s1", "qty": 2}], "Meta": "{}"}\n'
)
DRAFT = ObjectiveDraft(statement="Track orders", inferred=False, key_questions=("How many?",))
ENTITY_NAMES = ("order", "order_item", "order_tag")
ANSWERS = [mapping_answer(e) for e in ENTITY_NAMES]


@pytest.fixture
def make(config_path, monkeypatch):
    def infer(landing, out, batch_id):
        contract = {
            "batch_id": batch_id,
            "spark_schema": {"type": "struct", "fields": []},
            "fields": [{"path": f.path, "type": f.type, "all_null": f.all_null} for f in FIELDS],
            "schema_fingerprint": "f" * 16,
            "parseable_records": 1,
            "parse_error_records": 0,
        }
        out.write_text(json.dumps(contract))

    monkeypatch.setattr("dma.service.batches.run_infer_schema", infer)

    def build(script, *, mode="prefer_cache", counts=None, checked=True):
        transport = ScriptedTransport(script)
        transports = {"anthropic": transport, "openai": transport}
        loaded = load_config(config_path, env_file=None)
        # one L4 call at a time, so the scripted answers meet the entities in order
        config = loaded.config.model_copy(update={"cache_mode": mode, "max_parallel_calls": 1})
        settings = Settings(config=config, secrets=loaded.secrets)
        service = Service(settings, transports=transports)
        monkeypatch.setattr("dma.service.core.default_transports", lambda *_: transports)
        if counts is not None:
            monkeypatch.setattr(
                "dma.service.design_validation.run_sample_execute",
                lambda raws, contract, design, skip: counts(design),
            )
        return service, transport

    def migration(script, **kwargs):
        service, transport = build([proposal(), *script], **kwargs)
        m = service.create_migration("map")
        service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=DATA)])
        service.confirm_objective(m.migration_id, DRAFT)
        service.design_silver(m.migration_id)
        if kwargs.get("checked", True):
            service.check_design(m.migration_id)
        return service, m.migration_id, transport

    migration.build = build
    return migration


def test_l4_maps_every_column_into_an_agent_spec(make):
    service, mid, transport = make(ANSWERS)
    spec = service.map_design(mid)
    assert spec.origin == "agent" and spec.status == "draft" and spec.spec_version == 1
    assert spec.objective_ref == 1 and spec.design.design_version == 1
    assert spec.design.validation is not None and spec.design.validation.status == "passed"
    assert [m.mapping_id for m in spec.mappings] == [f"m-{n:03d}" for n in range(1, 10)]
    assert [m.target for m in spec.mappings[:2]] == ["order.order_id", "order.customer_name"]
    assert all(m.review.status == "needs_review" for m in spec.mappings)
    assert {m.design_version for m in spec.mappings} == {1}
    assert spec.source.schema_fingerprint == "f" * 16
    assert len(transport.requests) == 4  # L2, then one L4 call per entity
    assert service.get_spec(mid) == spec


def test_rules_are_generated_with_ids_in_code(make):
    service, mid, _ = make(ANSWERS)
    spec = service.map_design(mid)
    rules = [(r.rule_id, r.target, r.kind, r.severity, r.origin) for r in spec.rules]
    assert rules[0] == ("r-001", "order.order_id", "not_null", "quarantine", "generated")
    assert ("r-002", "order.order_id", "unique", "fail", "generated") in rules
    assert not any(r.kind == "unique" and r.target.startswith("order_item.") for r in spec.rules)


def test_every_source_path_is_mapped_or_given_a_disposition(make):
    service, mid, _ = make(ANSWERS)
    spec = service.map_design(mid)
    dispositions = {str(d.path): (d.status, d.reason) for d in spec.source_dispositions}
    assert dispositions == {"customer.tier": ("excluded", "never holds a value")}
    without_name = mapping_answer("order")
    without_name["mappings"][1] = {
        **without_name["mappings"][1],
        "source_paths": [],
        "transform": [],
        "unsupported": "kept out on purpose",
    }
    service, mid, _ = make([without_name, *ANSWERS[1:]], mode="live")  # not the cached answer
    spec = service.map_design(mid)
    dispositions = {str(d.path): (d.status, d.reason) for d in spec.source_dispositions}
    assert dispositions["customer.name"] == (
        "unmapped",
        "design v001 hints at it, but no mapping reads it",
    )


def test_blocked_mappings_stay_in_the_spec_and_never_run(make):
    bad = mapping_answer("order")
    bad["mappings"][3]["transform"] = [{"op": "trim"}]
    service, mid, _ = make([bad, bad, bad, *ANSWERS[1:]])
    spec = service.map_design(mid)
    blocked = [m for m in spec.mappings if m.review.status == "blocked"]
    assert [m.target for m in blocked] == ["order.meta_flag"]
    assert blocked[0].review.note.startswith("blocked after 2 repairs")
    assert MigrationSpec.from_json(spec.to_json()) == spec


def test_l4_waits_for_a_ready_design(make):
    service, mid, transport = make([], checked=False)
    with pytest.raises(DesignNotReady, match="has not been checked"):
        service.map_design(mid)
    dupes = {"rows": 10, "primary_key": {"complete_rows": 10, "distinct_keys": 5}}
    service, mid, _ = make([], counts=lambda d: measurements(d, order=dupes))
    with pytest.raises(DesignNotReady, match="failed 1 data check"):
        service.map_design(mid)
    service.override_design(mid, 1, reason="dupes are known", who="anna")
    service2, _ = make.build(ANSWERS)
    spec = service2.map_design(mid)
    assert spec.design.validation.status == "overridden"
    assert spec.design.validation.reason == "dupes are known"
    assert spec.design.validation.who == "anna"


def test_replay_reproduces_the_spec_byte_for_byte(make):
    refused = SchemaUnsupported("refused")
    # once the provider refuses the typed union, every later entity goes straight to the
    # untyped form
    service, mid, _ = make([refused, *(untyped(a) for a in ANSWERS)])
    first = service.map_design(mid)
    replay, transport = make.build([], mode="replay_only")
    second = replay.map_design(mid)
    assert transport.requests == []
    assert second.spec_version == 2 and second.parent_version == 1
    expected = first.model_copy(update={"spec_version": 2, "parent_version": 1})
    assert second.to_json() == expected.to_json()


def test_the_generated_package_compiles(make):
    from dma.service.agent_spec import package_findings

    service, mid, _ = make(ANSWERS)
    spec = service.map_design(mid)
    contract = service.get_contract(mid, spec.source.contract_id)
    assert package_findings(spec, contract.spark_schema) == []


def test_an_llm_failure_is_a_mapping_failure_and_writes_no_spec(make):
    service, mid, _ = make([MissingAPIKey("no key")])
    with pytest.raises(MappingFailed, match="mapping \\(L4\\) failed: no key"):
        service.map_design(mid)
    assert service.list_specs(mid) == []


def test_l4_runs_as_a_job(make, inline_jobs):
    service, mid, _ = make(ANSWERS)
    job = service.start_map_design(mid)
    assert job.kind == "map_design" and job.status == "succeeded"
    assert job.result == {
        "spec_version": 1,
        "mappings": 9,
        "blocked": 0,
        "execution_blockers": 0,
    }


runner = CliRunner()


def test_cli_mapping_run_and_show(make, config_path, inline_jobs, monkeypatch):
    _, mid, _ = make([])
    # the job's own service runs L4 in parallel: answer by entity, not in call order
    transport = ByEntityTransport([], {e: mapping_answer(e) for e in ENTITY_NAMES})
    monkeypatch.setattr("dma.service.core.default_transports", lambda *_: {"anthropic": transport})
    result = runner.invoke(app, ["mapping", "run", mid, "--config", str(config_path)])
    assert result.exit_code == 0, result.output
    assert "spec v001 (agent, draft) from design v001: 9 mappings, 0 blocked" in result.output
    assert "m-003  order.placed_at <- placed_at | parse_timestamp" in result.output
    shown = runner.invoke(app, ["mapping", "show", mid, "--config", str(config_path)])
    assert shown.exit_code == 0 and shown.output == result.output


def test_cli_mapping_run_refuses_an_unready_design(make, config_path, inline_jobs):
    _, mid, _ = make([], checked=False)
    result = runner.invoke(app, ["mapping", "run", mid, "--config", str(config_path)])
    assert result.exit_code == 1 and "has not been checked" in result.output


def test_l4_maps_from_the_designs_own_profile_not_the_current_sampling(make, config_path):
    service, mid, _ = make([])
    record = service.get_design(mid)
    changed = config_path.read_text().replace("seed: 42", "seed: 7")
    config_path.write_text(changed.replace("design_sample_size: 2000", "design_sample_size: 3"))
    later, _ = make.build(ANSWERS)
    assert later._profile_id(record.generation.batch_id) != record.generation.profile_id

    later.map_design(mid)

    l4 = [c for c in later.workspace.read_llm_calls(mid) if c["stage"] == "L4"]
    assert l4 and all(record.generation.profile_id in c["input_artifact_ids"] for c in l4)


def test_l4_refuses_a_contract_whose_fingerprint_moved_since_the_design(make, monkeypatch):
    service, mid, transport = make(ANSWERS)
    contract = service.get_contract(mid, service.get_design(mid).generation.batch_id)
    moved = contract.model_copy(update={"schema_fingerprint": "e" * 16})
    monkeypatch.setattr(service, "get_contract", lambda *_: moved)
    with pytest.raises(MappingFailed, match="was designed on schema"):
        service.map_design(mid)
    assert len(transport.requests) == 1  # L2 only: L4 never ran


def test_a_compiling_draft_names_its_execution_blockers(make):
    from dma.service.agent_spec import execution_blockers

    bad = mapping_answer("order")
    bad["mappings"][0]["source_paths"] = ["order_number"]  # order_id: the key
    bad["mappings"][3]["transform"] = [{"op": "trim"}]  # meta_flag: nullable
    service, mid, _ = make([bad, bad, bad, *ANSWERS[1:]])
    spec = service.map_design(mid)  # compiles, so it is saved as a draft
    assert {m.target for m in spec.mappings if m.review.status == "blocked"} == {
        "order.order_id",
        "order.meta_flag",
    }
    assert execution_blockers(spec) == [
        "order.order_id: a key column with m-001 is blocked, so order cannot run"
    ]


def test_the_cli_says_a_draft_with_blockers_is_not_ready_to_run(make, config_path):
    bad = mapping_answer("order")
    bad["mappings"][0]["source_paths"] = ["order_number"]
    service, mid, _ = make([bad, bad, bad, *ANSWERS[1:]])
    service.map_design(mid)
    result = CliRunner().invoke(app, ["mapping", "show", mid, "--config", str(config_path)])
    assert result.exit_code == 0, result.output
    assert "not ready to run: 1 execution blocker" in result.output
    assert "order.order_id: a key column with m-001 is blocked" in result.output
