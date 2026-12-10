"""Service and CLI: L2 designs silver from the confirmed objective, frozen per version (T16)."""

from __future__ import annotations

import json
import os

import pytest
from design_helpers import FIELDS, column, proposal
from typer.testing import CliRunner

from dma.cli import app
from dma.config import load_config
from dma.llm import MissingAPIKey, ScriptedTransport
from dma.service import (
    DesignFailed,
    DesignInvalid,
    DesignNotFound,
    JobRunning,
    MigrationNotFound,
    Service,
    Upload,
)
from dma.spec.design import DesignVersion
from dma.spec.objective import ObjectiveDraft

pytestmark = pytest.mark.unit

DATA = (
    b'{"order_id": "o1", "customer": {"name": "A", "tier": null}, "placed_at": "2026-01-01",'
    b' "tags": "x,y", "items": [{"sku": "s1", "qty": 2}], "Meta": "{}"}\n'
)
DRAFT = ObjectiveDraft(statement="Track orders", inferred=False, key_questions=("How many?",))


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

    def build(script, confirm=True):
        transport = ScriptedTransport(script)
        transports = {"anthropic": transport, "openai": transport}
        service = Service(load_config(config_path, env_file=None), transports=transports)
        monkeypatch.setattr("dma.service.core.default_transports", lambda *_: transports)
        m = service.create_migration("design")
        service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=DATA)])
        if confirm:
            service.confirm_objective(m.migration_id, DRAFT)
        return service, m.migration_id, transport

    return build


def test_a_design_is_frozen_as_numbered_immutable_versions(make):
    service, mid, _ = make([proposal(), proposal()])
    first = service.design_silver(mid)
    second = service.design_silver(mid)
    assert (first.design_version, second.design_version) == (1, 2)
    assert (first.parent_version, second.parent_version) == (None, 1)
    assert first.objective_ref == 1 and first.schema_fingerprint == "f" * 16
    assert first.design.design_version == 1 and second.design.design_version == 2
    assert service.get_design(mid) == second
    assert service.get_design(mid, 1) == first
    assert [d.design_version for d in service.list_designs(mid)] == [1, 2]
    text = (service.workspace.migration_dir(mid) / "designs" / "v001.json").read_text()
    assert DesignVersion.from_json(text) == first and first.to_json() == text
    with pytest.raises(FileExistsError):
        service.workspace.write_design(mid, 1, text)


def test_the_design_uses_the_profile_of_the_objective_batch(make):
    service, mid, transport = make([proposal()])
    design = service.design_silver(mid)
    batch = service.latest_batch(mid)
    assert design.generation.batch_id == batch.batch_id
    assert design.generation.profile_id == service.get_profile(mid, batch.batch_id).profile_id
    assert "order_id: string" in transport.requests[0].prompt


def test_design_needs_a_confirmed_objective(make):
    service, mid, transport = make([], confirm=False)
    with pytest.raises(DesignFailed, match="design needs a confirmed objective"):
        service.design_silver(mid)
    with pytest.raises(DesignFailed, match="design needs a confirmed objective"):
        service.start_design_silver(mid)
    assert transport.requests == []


def test_design_invalid_freezes_nothing(make):
    bad = proposal()
    bad["source_dispositions"] = []
    service, mid, _ = make([bad] * 3)
    with pytest.raises(DesignInvalid) as raised:
        service.design_silver(mid)
    assert raised.value.findings == (
        "source leaf customer.tier is neither read by a column hint nor given a disposition "
        "(unmapped, excluded or unsupported, with a reason)",
    )
    assert "design_invalid" in str(raised.value)
    with pytest.raises(DesignNotFound):
        service.get_design(mid)


def test_an_llm_failure_is_a_design_failure(make):
    service, mid, _ = make([MissingAPIKey("a live anthropic call needs ANTHROPIC_API_KEY")])
    with pytest.raises(DesignFailed, match="silver design \\(L2\\) failed: a live anthropic"):
        service.design_silver(mid)
    with pytest.raises(DesignNotFound):
        service.get_design(mid)


def test_l2_runs_as_a_job(make, inline_jobs):
    service, mid, _ = make([proposal()])
    job = service.start_design_silver(mid)
    assert job.kind == "design_silver" and job.status == "succeeded"
    assert job.result == {"design_version": 1, "checks": "passed", "coverage": "complete"}
    assert service.get_design(mid).design_version == 1


def test_a_design_invalid_job_fails_with_the_findings(make, inline_jobs):
    bad = proposal()
    bad["entities"][0]["columns"].append(column("customername", ["customer.name"]))
    service, mid, _ = make([bad] * 3)
    job = service.start_design_silver(mid)
    assert job.status == "failed"
    assert job.error is not None and job.error.startswith("design_invalid")
    assert "customer_name and customername collide" in job.error


def test_design_is_refused_while_a_job_runs(make, monkeypatch):
    service, mid, _ = make([])
    monkeypatch.setattr("dma.service.jobs.spawn_runner", lambda *_: os.getpid())
    service.start_design_silver(mid)
    with pytest.raises(JobRunning):
        service.start_design_silver(mid)


def test_an_unknown_migration_is_not_reported_as_a_missing_objective(make):
    service, _, transport = make([])
    for call in (service.design_silver, service.start_design_silver):
        with pytest.raises(MigrationNotFound):
            call("no-such-migration")
    assert transport.requests == []


def test_a_detached_design_job_pins_the_objective_it_was_started_on(make, monkeypatch):
    service, mid, _ = make([])
    monkeypatch.setattr("dma.service.jobs.spawn_runner", lambda *_: os.getpid())
    job = service.start_design_silver(mid)
    assert job.params["objective_version"] == 1


runner = CliRunner()


def _cli(config_path, *args):
    return runner.invoke(app, [*args, "--config", str(config_path)])


def test_cli_design_run_and_show(make, config_path, inline_jobs):
    _, mid, _ = make([proposal()])
    result = _cli(config_path, "design", "run", mid)
    assert result.exit_code == 0, result.output
    assert "design v001 (live, objective v001, 0 repairs)" in result.output
    assert "order_item (explode items[]; key order_id, sku)" in result.output
    assert "order_tag (explode tags[] after split_to_array" in result.output
    assert "fk_order_item_order: (order_id) -> order(order_id)" in result.output
    assert "customer.tier: excluded (never holds a value)" in result.output
    shown = _cli(config_path, "design", "show", mid, "--version", "1")
    assert shown.exit_code == 0 and shown.output == result.output


def test_cli_design_run_reports_design_invalid(make, config_path, inline_jobs):
    bad = proposal()
    bad["source_dispositions"] = []
    _, mid, _ = make([bad] * 3)
    result = _cli(config_path, "design", "run", mid)
    assert result.exit_code == 1
    assert "design_invalid" in result.output and "customer.tier" in result.output


def test_cli_design_show_without_a_design(make, config_path):
    _, mid, _ = make([])
    result = _cli(config_path, "design", "show", mid)
    assert result.exit_code != 0
    assert "has no design yet" in result.output
