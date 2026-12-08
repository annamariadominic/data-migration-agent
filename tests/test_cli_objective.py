"""`dma objective`: frame with L1, confirm with --accept-objective, show versions (T15)."""

from __future__ import annotations

import json
import os

import pytest
from typer.testing import CliRunner

from dma.cli import app
from dma.llm import ScriptedTransport
from dma.service import Upload

pytestmark = pytest.mark.unit

runner = CliRunner()
DATA = b'{"id": "a", "stars": 4.5}\n{"id": "b", "stars": 3.0}\n'


def proposal(statement):
    return {
        "statement": statement,
        "use_cases": ["scan"],
        "key_questions": ["Q1?", "Q2?", "Q3?"],
        "critical_fields": [{"path": "stars", "reason": "ratings"}],
        "assumptions": [f"{statement} assumption"],
    }


CANDIDATES = {"candidates": [proposal(f"Goal {n}") for n in (1, 2, 3)]}


@pytest.fixture
def setup(config_path, service, monkeypatch, inline_jobs):
    def infer(landing, out, batch_id):
        fields = [{"path": p, "type": t, "all_null": False} for p, t in (("id", "string"),)]
        fields.append({"path": "stars", "type": "double", "all_null": False})
        contract = {"batch_id": batch_id, "spark_schema": {"type": "struct", "fields": []}}
        contract |= {"fields": fields, "schema_fingerprint": "f" * 16}
        contract |= {"parseable_records": 2, "parse_error_records": 0}
        out.write_text(json.dumps(contract))

    monkeypatch.setattr("dma.service.batches.run_infer_schema", infer)

    def make(script, objective=None):
        transport = ScriptedTransport(script)
        monkeypatch.setattr(
            "dma.service.core.default_transports", lambda *_: {"anthropic": transport}
        )
        m = service.create_migration("cli objective", objective=objective)
        service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=DATA)])
        return m.migration_id, transport

    return make


def _run(config_path, *args):
    return runner.invoke(app, [*args, "--config", str(config_path)])


def test_framing_text_shows_the_proposal_and_confirms_nothing(config_path, service, setup):
    mid, transport = setup([proposal("Ratings by city")], objective="ratings by city")

    result = _run(config_path, "objective", "frame", mid)

    assert result.exit_code == 0, result.output
    assert "Ratings by city" in result.output and "(live)" in result.output
    assert "stars: ratings" in result.output and "--accept-objective" in result.output
    assert "ratings by city" in transport.requests[0].prompt
    assert service.list_objectives(mid) == []


def test_accept_objective_confirms_a_version(config_path, service, setup):
    mid, _ = setup([proposal("Ratings by city")], objective="ratings by city")

    result = _run(config_path, "objective", "frame", mid, "--accept-objective")

    assert result.exit_code == 0, result.output
    assert "confirmed objective v001" in result.output
    assert service.get_objective(mid).statement == "Ratings by city"


def test_text_option_overrides_the_migration_objective(config_path, setup):
    mid, transport = setup([proposal("Other")], objective="ratings by city")
    result = _run(config_path, "objective", "frame", mid, "--text", "open hours")
    assert result.exit_code == 0, result.output
    assert "open hours" in transport.requests[0].prompt


def test_without_text_three_candidates_and_pick_chooses_one(config_path, service, setup):
    mid, _ = setup([CANDIDATES])

    shown = _run(config_path, "objective", "frame", mid)
    assert shown.exit_code == 0, shown.output
    assert all(f"candidate {n}" in shown.output for n in (1, 2, 3))
    assert "Goal 3 assumption" in shown.output

    picked = _run(config_path, "objective", "frame", mid, "--accept-objective", "--pick", "2")
    assert picked.exit_code == 0, picked.output
    assert "(replayed)" in picked.output
    objective = service.get_objective(mid)
    assert objective.statement == "Goal 2" and objective.inferred


def test_accepting_candidates_needs_a_pick(config_path, service, setup):
    mid, _ = setup([CANDIDATES])
    result = _run(config_path, "objective", "frame", mid, "--accept-objective")
    assert result.exit_code == 1 and "--pick" in result.output
    assert service.list_objectives(mid) == []
    out_of_range = _run(config_path, "objective", "frame", mid, "--accept-objective", "--pick", "4")
    assert out_of_range.exit_code == 1 and "--pick" in out_of_range.output


def test_show_prints_the_confirmed_objective(config_path, setup):
    mid, _ = setup([proposal("Ratings by city")], objective="ratings")
    _run(config_path, "objective", "frame", mid, "--accept-objective")

    result = _run(config_path, "objective", "show", mid)

    assert result.exit_code == 0, result.output
    assert "objective v001" in result.output and "q-001  Q1?" in result.output
    assert "(live)" in result.output


def test_framing_failures_exit_with_an_error(config_path, setup):
    mid, _ = setup([proposal("x") | {"key_questions": []}] * 3, objective="ratings")
    result = _run(config_path, "objective", "frame", mid)
    assert result.exit_code == 1 and "3 to 7 key questions" in result.output


def test_show_without_an_objective(config_path, setup):
    mid, _ = setup([])
    result = _run(config_path, "objective", "show", mid)
    assert result.exit_code == 1 and "no confirmed objective" in result.output


# --- jobs (T12b): --wait (default) runs the job here, --detach leaves it running -------------


def test_framing_runs_as_a_job_and_waits_for_it(config_path, service, setup):
    mid, _ = setup([proposal("Ratings by city")], objective="ratings")

    result = _run(config_path, "objective", "frame", mid)

    assert result.exit_code == 0, result.output
    (job,) = service.list_jobs(mid)
    assert job.kind == "frame_objective" and job.status == "succeeded"


def test_detach_starts_the_job_and_returns(config_path, service, setup, monkeypatch):
    mid, _ = setup([proposal("Ratings by city")], objective="ratings")
    started = []
    monkeypatch.setattr(
        "dma.service.jobs.spawn_runner", lambda _s, m, j: started.append((m, j)) or os.getpid()
    )

    result = _run(config_path, "objective", "frame", mid, "--detach")

    assert result.exit_code == 0, result.output
    (job,) = service.list_jobs(mid)
    assert started == [(mid, job.job_id)]
    assert f"started job {job.job_id}" in result.output
    assert f"dma job show {mid} {job.job_id} --config {config_path}" in result.output


def test_detach_cannot_confirm(config_path, service, setup):
    mid, _ = setup([proposal("Ratings by city")], objective="ratings")
    result = _run(config_path, "objective", "frame", mid, "--detach", "--accept-objective")
    assert result.exit_code == 1 and "--accept-objective" in result.output
    assert service.list_jobs(mid) == []


def test_framing_is_refused_while_a_job_runs(config_path, service, setup, monkeypatch):
    mid, _ = setup([proposal("Ratings by city")], objective="ratings")
    monkeypatch.setattr("dma.service.jobs.spawn_runner", lambda *_: os.getpid())
    _run(config_path, "objective", "frame", mid, "--detach")

    result = _run(config_path, "objective", "frame", mid)

    assert result.exit_code == 1 and "already has a job running" in result.output


def test_job_list_and_show(config_path, service, setup):
    mid, _ = setup([proposal("Ratings by city")], objective="ratings")
    _run(config_path, "objective", "frame", mid)
    (job,) = service.list_jobs(mid)

    listed = _run(config_path, "job", "list", mid)
    shown = _run(config_path, "job", "show", mid, job.job_id)

    assert listed.exit_code == 0 and f"{job.job_id}  frame_objective  succeeded" in listed.output
    assert shown.exit_code == 0, shown.output
    assert "succeeded" in shown.output and "running frame_objective" in shown.output
