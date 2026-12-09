"""Jobs: long stages run as detached processes with atomic status files, a per-job log and
one job per migration, held by a PID lock file (ADR-0013, T12b)."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from dma.llm import ScriptedTransport, default_transports
from dma.service import JobNotFound, JobRunning, ServiceError, Upload, jobs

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
    """Detached jobs whose runner is still busy: the launcher returns a live PID (this
    process) and the job stays queued."""
    monkeypatch.setattr("dma.service.jobs.spawn_runner", lambda *_: os.getpid())


def test_a_job_records_its_result_and_log(service, migration, inline_jobs):
    mid, batch = migration([proposal("Ratings by city")])

    job = service.start_frame_objective(mid, batch, "ratings")

    assert job.status == "succeeded" and job.error is None
    assert job.started_at is not None and job.finished_at is not None
    (draft,) = service.objective_drafts(job)
    assert draft.statement == "Ratings by city"
    assert service.get_job(mid, job.job_id) == job
    log = service.job_log(mid, job.job_id)
    assert "frame_objective" in log and "succeeded" in log


def test_a_failed_job_records_the_error(service, migration, monkeypatch, inline_jobs):
    mid, batch = migration()
    keyless = default_transports(None, None)  # L1 fails: a live call with no API key
    monkeypatch.setattr("dma.service.core.default_transports", lambda *_: keyless)

    job = service.start_frame_objective(mid, batch, "ratings")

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


def run_job_inline_for(service):
    def run(_settings, mid, job_id):
        service.run_job(mid, job_id)
        return os.getpid()

    return run


def _runner_dies(service, mid, job_id):
    service.workspace.write_job_pid(mid, job_id, _dead_pid(), role="runner")


def test_a_dead_runner_frees_the_lock_and_fails_its_job(service, migration, monkeypatch, request):
    mid, batch = migration([proposal("Ratings by city")])
    monkeypatch.setattr("dma.service.jobs.spawn_runner", lambda *_: os.getpid())
    stale = service.start_frame_objective(mid, batch, "ratings")
    _runner_dies(service, mid, stale.job_id)
    request.getfixturevalue("inline_jobs")

    fresh = service.start_frame_objective(mid, batch, "ratings")

    old = service.workspace.read_job(mid, stale.job_id)
    assert old["status"] == "failed" and old["error"] == "process died"
    assert fresh.status == "succeeded"


def test_polling_a_job_whose_runner_died_reports_it_failed(service, migration, no_spawn):
    mid, batch = migration()
    job = service.start_frame_objective(mid, batch, "ratings")
    _runner_dies(service, mid, job.job_id)

    polled = service.get_job(mid, job.job_id)

    assert polled.status == "failed" and polled.error == "process died"
    assert "process died" in service.job_log(mid, job.job_id)
    assert service.active_job(mid) is None


def test_a_refused_start_leaves_no_job_behind(service, migration, no_spawn):
    mid, batch = migration()
    first = service.start_frame_objective(mid, batch, "ratings")
    with pytest.raises(JobRunning):
        service.start_frame_objective(mid, batch, "ratings")
    assert [j.job_id for j in service.list_jobs(mid)] == [first.job_id]


def test_a_runner_that_never_started_is_reported_failed(service, migration, monkeypatch):
    mid, batch = migration()
    monkeypatch.setattr("dma.service.jobs.spawn_runner", lambda *_: _dead_pid())

    job = service.start_frame_objective(mid, batch, "ratings")

    assert job.status == "failed" and job.error == "process died"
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
    assert not [p.name for p in jobs_dir.iterdir() if p.suffix == ".tmp"]
    assert json.loads(before)["status"] == "queued"


def test_jobs_are_listed_newest_first(service, migration, inline_jobs):
    mid, batch = migration([proposal("One"), proposal("Two")])
    first = service.start_frame_objective(mid, batch, "one")
    second = service.start_frame_objective(mid, batch, "two")

    listed = service.list_jobs(mid)
    assert [j.job_id for j in listed] == [second.job_id, first.job_id]
    assert listed[0].created_at > listed[1].created_at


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


def test_a_job_that_ended_is_never_marked_dead(service, migration, inline_jobs, monkeypatch):
    """A runner writes its last status, then exits: a poll that read the job before the
    write and checks the PID after the exit must keep the final status."""
    mid, batch = migration([proposal("Ratings by city")])
    job = service.start_frame_objective(mid, batch, "ratings")
    assert job.status == "succeeded"
    stale_snapshot = job.model_copy(update={"status": "running"}).model_dump(mode="json")
    real_read = service.workspace.read_job
    reads = iter([stale_snapshot])
    monkeypatch.setattr(
        service.workspace, "read_job", lambda m, j: next(reads, None) or real_read(m, j)
    )
    _runner_dies(service, mid, job.job_id)

    polled = service.get_job(mid, job.job_id)

    assert polled.status == "succeeded" and polled.result == job.result


def test_listing_skips_a_job_removed_meanwhile(service, migration, inline_jobs, monkeypatch):
    mid, batch = migration([proposal("One")])
    kept = service.start_frame_objective(mid, batch, "one")
    ids = service.workspace.list_job_ids(mid)
    monkeypatch.setattr(
        service.workspace, "list_job_ids", lambda _: [*ids, "20991231T235959Z-abcdef"]
    )

    assert [j.job_id for j in service.list_jobs(mid)] == [kept.job_id]


def test_jobs_started_in_the_same_second_list_newest_first(service, migration, monkeypatch):
    mid, batch = migration([proposal("One"), proposal("Two")])
    monkeypatch.setattr(
        "dma.service.jobs.new_job_id",
        iter(["20261208T120000Z-ffffff", "20261208T120000Z-000000"]).__next__,
    )
    monkeypatch.setattr("dma.service.jobs.spawn_runner", run_job_inline_for(service))
    first = service.start_frame_objective(mid, batch, "one")
    second = service.start_frame_objective(mid, batch, "two")

    assert [j.job_id for j in service.list_jobs(mid)] == [second.job_id, first.job_id]


def test_a_failure_after_the_lock_releases_it(service, migration, monkeypatch):
    mid, batch = migration()

    def broken(*_):
        raise OSError("cannot start")

    monkeypatch.setattr("dma.service.jobs.spawn_runner", broken)
    with pytest.raises(ServiceError, match="could not start the job: cannot start"):
        service.start_frame_objective(mid, batch, "ratings")

    (job,) = service.list_jobs(mid)
    assert job.status == "failed" and "could not start" in job.error
    assert service.workspace.read_lock(mid) is None


def test_the_lock_is_released_only_by_its_job(service, migration, no_spawn):
    mid, batch = migration()
    job = service.start_frame_objective(mid, batch, "ratings")

    service.workspace.remove_lock(mid, "20261208T120000Z-abcdef")

    assert service.workspace.read_lock(mid) == job.job_id


def _starter_dies_during_handoff(service, migration, monkeypatch):
    """A job whose starter died after starting its runner but before recording it: the PID
    file still names the dead starter, and the runner has not claimed the job yet."""
    mid, batch = migration([proposal("Ratings by city")])
    monkeypatch.setattr("dma.service.jobs.spawn_runner", lambda *_: os.getpid())
    job = service.start_frame_objective(mid, batch, "ratings")
    service.workspace.write_job_pid(mid, job.job_id, _dead_pid(), role="starter")
    return mid, batch, job


def test_a_runner_keeps_its_job_when_its_starter_dies_during_handoff(
    service, migration, monkeypatch
):
    mid, batch, job = _starter_dies_during_handoff(service, migration, monkeypatch)

    # another start, and polls, find the lock held and the job still queued
    with pytest.raises(JobRunning, match=job.job_id):
        service.start_frame_objective(mid, batch, "ratings")
    assert service.get_job(mid, job.job_id).status == "queued"
    assert service.active_job(mid) is not None

    done = service.run_job(mid, job.job_id)  # the runner claims it and runs it

    assert done.status == "succeeded"
    assert service.workspace.read_job_pid(mid, job.job_id) == (os.getpid(), "runner")
    assert service.workspace.read_lock(mid) is None


def test_a_runner_never_runs_a_job_it_lost(service, migration, monkeypatch):
    mid, _, job = _starter_dies_during_handoff(service, migration, monkeypatch)
    monkeypatch.setattr("dma.service.jobs.HANDOFF_GRACE", 0.0)  # its runner never claimed it
    assert service.get_job(mid, job.job_id).error == "process died"
    assert service.workspace.read_lock(mid) is None
    ran = []
    monkeypatch.setitem(jobs.KINDS, "frame_objective", lambda *_: ran.append(True))

    with pytest.raises(ServiceError, match="no longer this runner's"):
        service.run_job(mid, job.job_id)

    assert ran == []
    assert service.get_job(mid, job.job_id).status == "failed"


def test_a_runner_never_runs_a_job_whose_lock_another_holds(service, migration, monkeypatch):
    mid, _, job = _starter_dies_during_handoff(service, migration, monkeypatch)
    lock = service.workspace.migration_dir(mid) / "lock"
    lock.write_text("20261208T120000Z-abcdef\n")  # the lock names some other job

    with pytest.raises(ServiceError, match="no longer this runner's"):
        service.run_job(mid, job.job_id)

    assert service.workspace.read_job(mid, job.job_id)["status"] == "queued"
