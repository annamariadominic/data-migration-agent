"""Jobs: long stages run as detached processes with atomic status files, a per-job log and
one job per migration, held by a PID lock file (ADR-0013, T12b)."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from dma.llm import ScriptedTransport, default_transports
from dma.service import JobNotFound, JobRunning, Upload

pytestmark = pytest.mark.unit

DATA = b'{"id": "a", "stars": 4.5}\n{"id": "b", "stars": 3.0}\n'


def proposal(statement):
    return {
        "statement": statement,
        "use_cases": ["scan"],
        "key_questions": ["Q1?", "Q2?", "Q3?"],
        "critical_fields": [],
        "assumptions": [],
    }


@pytest.fixture
def migration(service, monkeypatch):
    """A migration with one batch, and L1 answering from a script."""

    def make(script=()):
        transport = ScriptedTransport(list(script))
        monkeypatch.setattr(
            "dma.service.core.default_transports", lambda *_: {"anthropic": transport}
        )
        m = service.create_migration("jobs")
        batch = service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=DATA)])
        return m.migration_id, batch.batch_id

    return make


def _dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


@pytest.fixture
def no_spawn(monkeypatch):
    """Detached jobs that never start: the launcher returns a live PID (this process) and the
    job stays queued, as if its runner were still busy."""
    monkeypatch.setattr("dma.service.jobs.spawn_runner", lambda *_: os.getpid())


def test_a_job_runs_inline_and_records_its_result(service, migration):
    mid, batch = migration([proposal("Ratings by city")])

    job = service.start_frame_objective(mid, batch, "ratings", detach=False)

    assert job.status == "succeeded" and job.error is None
    assert job.started_at is not None and job.finished_at is not None
    (draft,) = service.objective_drafts(job)
    assert draft.statement == "Ratings by city"
    assert service.get_job(mid, job.job_id) == job
    log = service.job_log(mid, job.job_id)
    assert "frame_objective" in log and "succeeded" in log


def test_a_failed_job_records_the_error(service, migration, monkeypatch):
    mid, batch = migration()
    keyless = default_transports(None, None)  # L1 fails: a live call with no API key
    monkeypatch.setattr("dma.service.core.default_transports", lambda *_: keyless)

    job = service.start_frame_objective(mid, batch, "ratings", detach=False)

    assert job.status == "failed"
    assert "objective framing failed" in job.error
    assert "failed" in service.job_log(mid, job.job_id)
    assert service.active_job(mid) is None


def test_a_second_job_is_refused_while_one_runs(service, migration, no_spawn):
    mid, batch = migration()
    first = service.start_frame_objective(mid, batch, "ratings")

    with pytest.raises(JobRunning, match=first.job_id):
        service.start_frame_objective(mid, batch, "ratings")

    assert service.active_job(mid) == service.get_job(mid, first.job_id)
    assert service.get_job(mid, first.job_id).status == "queued"


def test_a_dead_runner_frees_the_lock_and_fails_its_job(service, migration, monkeypatch):
    mid, batch = migration([proposal("Ratings by city")])
    dead = _dead_pid()
    monkeypatch.setattr("dma.service.jobs.spawn_runner", lambda *_: dead)
    stale = service.start_frame_objective(mid, batch, "ratings")
    monkeypatch.undo()
    mid_transport = ScriptedTransport([proposal("Ratings by city")])
    monkeypatch.setattr(
        "dma.service.core.default_transports", lambda *_: {"anthropic": mid_transport}
    )

    fresh = service.start_frame_objective(mid, batch, "ratings", detach=False)

    old = service.get_job(mid, stale.job_id)
    assert old.status == "failed" and old.error == "process died"
    assert fresh.status == "succeeded"


def test_polling_a_job_whose_runner_died_reports_it_failed(service, migration, monkeypatch):
    mid, batch = migration()
    dead = _dead_pid()
    monkeypatch.setattr("dma.service.jobs.spawn_runner", lambda *_: dead)
    job = service.start_frame_objective(mid, batch, "ratings")

    polled = service.get_job(mid, job.job_id)

    assert polled.status == "failed" and polled.error == "process died"
    assert service.active_job(mid) is None


def test_job_status_is_written_atomically(service, migration, no_spawn, monkeypatch):
    mid, batch = migration()
    job = service.start_frame_objective(mid, batch, "ratings")
    jobs_dir = service.workspace.migration_dir(mid) / "jobs"
    before = (jobs_dir / f"{job.job_id}.json").read_text()

    def crash(*_):
        raise OSError("disk full")

    monkeypatch.setattr("dma.workspace.os.replace", crash)
    with pytest.raises(OSError):
        service.workspace.write_job(mid, job.job_id, {"status": "running"})

    assert (jobs_dir / f"{job.job_id}.json").read_text() == before
    assert sorted(p.name for p in jobs_dir.iterdir()) == [f"{job.job_id}.json", f"{job.job_id}.log"]
    assert json.loads(before)["status"] == "queued"


def test_jobs_are_listed_newest_first(service, migration):
    mid, batch = migration([proposal("One"), proposal("Two")])
    first = service.start_frame_objective(mid, batch, "one", detach=False)
    second = service.start_frame_objective(mid, batch, "two", detach=False)

    assert [j.job_id for j in service.list_jobs(mid)] == sorted(
        [first.job_id, second.job_id], reverse=True
    )


def test_an_unknown_job_is_not_found(service, migration):
    mid, _ = migration()
    with pytest.raises(JobNotFound):
        service.get_job(mid, "20261208T120000Z-abcdef")
    with pytest.raises(JobNotFound):
        service.get_job(mid, "../../etc")


def test_a_detached_job_runs_in_its_own_process(service, migration):
    """The real runner, `python -m dma.jobs.runner`: it replays the framing that an inline
    run put in the LLM cache, so it needs no API key."""
    mid, batch = migration([proposal("Ratings by city")])
    service.frame_objective(mid, batch, "ratings")  # fills the cache

    job = service.start_frame_objective(mid, batch, "ratings")
    done = service.wait_job(mid, job.job_id, timeout=60)

    assert done.status == "succeeded", service.job_log(mid, job.job_id)
    assert [d.statement for d in service.objective_drafts(done)] == ["Ratings by city"]
    assert done.pid not in (None, os.getpid())
    assert service.active_job(mid) is None
