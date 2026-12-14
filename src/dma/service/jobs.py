"""Jobs (ADR-0013): long stages that outlive a Streamlit rerun.

A job is `jobs/<job_id>.json` (status, written atomically), `jobs/<job_id>.log` and
`jobs/<job_id>.pid`, the process that runs it. One job runs per migration at a time, held by
the migration's `lock` file, which names the job. A lock whose job has ended is free; a lock
whose job's process is dead is stale: the next start, or a poll of the job, clears it and
marks the job failed with "process died". So reading a job can write its failure.

Who owns a job: `jobs/<job_id>.pid` names its owner's PID and role. The starter writes the job
`queued` with itself as owner, takes the lock, starts the detached runner
(`python -m dma.jobs.runner`) and records the runner as owner. The runner claims the job before
it runs: under the lock guard it checks that the lock still names its job and that the job is
still queued, then records itself and writes `running`; a runner that finds otherwise has lost
the job and exits without running it. It writes every later status and releases the lock when
its job ends.

Stale recovery takes the same guard and checks the owner again before failing a job, so it
never races a claim. A dead starter is given `HANDOFF_GRACE` seconds from the job's creation:
it may have died after starting its runner but before recording it, and that runner is about
to claim the job.
"""

from __future__ import annotations

import os
import secrets
import subprocess
import sys
import time
import traceback
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from dma import progress
from dma.config import Settings
from dma.service.errors import JobNotFound, JobRunning, ServiceError
from dma.service.models import Job, JobKind
from dma.workspace import Workspace

if TYPE_CHECKING:
    from dma.service.core import Service

PROCESS_DIED = "process died"
HANDOFF_GRACE = 30.0  # seconds a queued job's runner has to claim it once its starter is dead

# What each kind of job does, given the service and the job's params. Its result is JSON.
Kind = Callable[["Service", dict[str, Any]], Any]


def _frame_objective(service: Service, params: dict[str, Any]) -> Any:
    drafts = service.frame_objective(
        params["migration_id"], params["batch_id"], params.get("objective_text")
    )
    return [d.model_dump(mode="json") for d in drafts]


def _design_silver(service: Service, params: dict[str, Any]) -> Any:
    """L2, then the data checks of the frozen design (ADR-0020)."""
    design = service.design_silver(params["migration_id"], params.get("objective_version"))
    checks = service.check_design(params["migration_id"], design.design_version)
    return _checked(design.design_version, checks)


def _checked(version: int, checks: Any) -> dict[str, Any]:
    return {"design_version": version, "checks": checks.status, "coverage": checks.coverage}


def _check_design(service: Service, params: dict[str, Any]) -> Any:
    checks = service.check_design(params["migration_id"], params["version"])
    return _checked(checks.design_version, checks)


def _rerun_design(service: Service, params: dict[str, Any]) -> Any:
    mid = params["migration_id"]
    design = service.rerun_design(mid, params["version"], who=params.get("who", "user"))
    checks = service.check_design(mid, design.design_version)
    return _checked(design.design_version, checks)


def _design_gold(service: Service, params: dict[str, Any]) -> Any:
    gold = service.design_gold(params["migration_id"], params.get("design_version"))
    return {
        "design_version": gold.design_version,
        "gold": len(gold.gold),
        "rejected": len(gold.rejected_gold),
        "unanswered": len(gold.unanswered_questions),
    }


def _map_design(service: Service, params: dict[str, Any]) -> Any:
    from dma.service import agent_spec

    spec = service.map_design(params["migration_id"], params.get("design_version"))
    blocked = sum(m.review.status == "blocked" for m in spec.mappings)
    return {
        "spec_version": spec.spec_version,
        "mappings": len(spec.mappings),
        "blocked": blocked,
        "execution_blockers": len(agent_spec.execution_blockers(spec)),
    }


KINDS: dict[JobKind, Kind] = {
    "frame_objective": _frame_objective,
    "design_silver": _design_silver,
    "check_design": _check_design,
    "rerun_design": _rerun_design,
    "design_gold": _design_gold,
    "map_design": _map_design,
}


def new_job_id() -> str:
    return f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"


def load(workspace: Workspace, migration_id: str, job_id: str) -> Job:
    """The job's status; a job whose process died is marked failed first."""
    record = workspace.read_job(migration_id, job_id)
    if record is None:
        raise JobNotFound(f"migration {migration_id!r} has no job {job_id!r}")
    job = Job.model_validate(record)
    if not job.done and not _owner_alive(workspace, job):
        job = _recover(workspace, migration_id, job_id) or job
    return job


def list_jobs(workspace: Workspace, migration_id: str) -> list[Job]:
    """Every job of the migration, newest first."""
    jobs = []
    for job_id in workspace.list_job_ids(migration_id):
        try:
            jobs.append(load(workspace, migration_id, job_id))
        except JobNotFound:  # a refused start removed it after the listing
            continue
    return sorted(jobs, key=lambda job: job.created_at, reverse=True)


def active(workspace: Workspace, migration_id: str) -> Job | None:
    """The job holding the migration's lock, if its process is alive."""
    _clear_stale_lock(workspace, migration_id)
    job_id = workspace.read_lock(migration_id)
    if not job_id:
        return None
    try:
        job = load(workspace, migration_id, job_id)
    except JobNotFound:
        return None
    return None if job.done else job


def start(service: Service, migration_id: str, kind: JobKind, params: dict[str, Any]) -> Job:
    """Take the migration's lock and start a job of `kind` in a detached runner process.

    Raises JobRunning when the migration already has a live job."""
    workspace = service.workspace
    _clear_stale_lock(workspace, migration_id)
    job = Job(
        job_id=new_job_id(),
        migration_id=migration_id,
        kind=kind,
        params=params,
        status="queued",
        created_at=datetime.now(UTC),
    )
    # The job exists, with a live PID, before the lock names it: a lock never names a job
    # that another starter could take for stale.
    workspace.write_job_pid(migration_id, job.job_id, os.getpid(), role="starter")
    _write(workspace, job)
    if not workspace.create_lock(migration_id, job.job_id):
        workspace.remove_job(migration_id, job.job_id)
        holder = workspace.read_lock(migration_id)
        raise JobRunning(
            f"migration {migration_id!r} already has a job running ({holder}); "
            "wait for it to finish"
        )
    try:
        workspace.append_job_log(migration_id, job.job_id, f"{_now()} queued {kind}")
        pid = spawn_runner(service.settings, migration_id, job.job_id)
    except Exception as exc:  # recorded, the lock released, and raised as a service error
        failed = _finish(workspace, job, error=f"could not start the job: {exc}")
        raise ServiceError(failed.error or "could not start the job") from exc
    except BaseException:
        _finish(workspace, job, error="interrupted while starting")
        raise
    with workspace.lock_guard(migration_id):  # unless the runner has claimed it already
        record = workspace.read_job(migration_id, job.job_id)
        if record is not None and record.get("status") == "queued":
            workspace.write_job_pid(migration_id, job.job_id, pid, role="runner")
    return load(workspace, migration_id, job.job_id)


def run(service: Service, migration_id: str, job_id: str) -> Job:
    """Run a queued job in this process (the runner), writing each status, then release the
    lock."""
    workspace = service.workspace
    job = _claim(workspace, migration_id, job_id)
    workspace.append_job_log(migration_id, job_id, f"{_now()} running {job.kind} (pid {job.pid})")

    def record(event: dict[str, Any]) -> None:
        workspace.append_job_event(migration_id, job_id, event)

    try:
        with progress.recording(record):
            result = KINDS[job.kind](service, job.params)
    except ServiceError as exc:
        return _finish(workspace, job, error=str(exc))
    except Exception as exc:
        workspace.append_job_log(migration_id, job_id, traceback.format_exc())
        return _finish(workspace, job, error=f"{type(exc).__name__}: {exc}")
    except BaseException:  # killed by a signal Python sees: the job ends, the signal goes on
        _finish(workspace, job, error="interrupted")
        raise
    return _finish(workspace, job, result=result)


def wait(
    workspace: Workspace,
    migration_id: str,
    job_id: str,
    *,
    poll: float = 0.5,
    timeout: float | None = None,
) -> Job:
    """Poll until the job ends; TimeoutError after `timeout` seconds."""
    deadline = None if timeout is None else time.monotonic() + timeout
    while not (job := load(workspace, migration_id, job_id)).done:
        if deadline is not None and time.monotonic() > deadline:
            raise TimeoutError(f"job {job_id} is still {job.status} after {timeout}s")
        time.sleep(poll)
    return job


def spawn_runner(settings: Settings, migration_id: str, job_id: str) -> int:
    """Start `python -m dma.jobs.runner` for the job, detached in its own session, its output
    going to the job's log. Returns its PID."""
    if settings.config_path is None:
        raise ServiceError("detached jobs need settings loaded from a dma.yaml")
    command = [sys.executable, "-m", "dma.jobs.runner", "--config", str(settings.config_path)]
    if settings.env_file is not None:
        command += ["--env-file", str(settings.env_file)]
    command += [migration_id, job_id]
    env = {**os.environ, "PYSPARK_PYTHON": sys.executable}
    workspace = Workspace(settings.config.workspace)
    with workspace.open_job_log(migration_id, job_id) as log:
        proc = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,  # a Ctrl-C or a Streamlit restart does not reach it
        )
    return proc.pid


def pid_alive(pid: int) -> bool:
    """Whether `pid` is a running process. A finished child of this process is reaped first,
    or it would linger as a zombie that still answers signals."""
    if pid <= 0:
        return False
    try:
        reaped, _ = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:  # not our child
        pass
    except OSError:
        return False
    else:
        if reaped == pid:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # alive, owned by someone else
        return True
    return True


def _claim(workspace: Workspace, migration_id: str, job_id: str) -> Job:
    """Make this process the job's runner and write it `running`, if the job is still queued
    and still holds the lock; otherwise it was given up (recovered, or never ours), and it
    must not run."""
    with workspace.lock_guard(migration_id):
        record = workspace.read_job(migration_id, job_id)
        if record is None:
            raise JobNotFound(f"migration {migration_id!r} has no job {job_id!r}")
        job = Job.model_validate(record)
        if job.status != "queued" or workspace.read_lock(migration_id) != job_id:
            raise ServiceError(f"job {job_id} is {job.status} and no longer this runner's to run")
        workspace.write_job_pid(migration_id, job_id, os.getpid(), role="runner")
        job = job.model_copy(
            update={"status": "running", "started_at": datetime.now(UTC), "pid": os.getpid()}
        )
        _write(workspace, job)
    return job


def _owner_alive(workspace: Workspace, job: Job) -> bool:
    """Whether the job's owner may still be working on it: its process is alive, or it is a
    starter that died within the handoff grace, whose runner may be about to claim the job."""
    owner = workspace.read_job_pid(job.migration_id, job.job_id)
    if owner is None:
        return False
    pid, role = owner
    if pid_alive(pid):
        return True
    age = (datetime.now(UTC) - job.created_at).total_seconds()
    return role == "starter" and job.status == "queued" and age < HANDOFF_GRACE


def _clear_stale_lock(workspace: Workspace, migration_id: str) -> None:
    """Free a lock whose job has ended or whose owner is gone, failing that job."""
    job_id = workspace.read_lock(migration_id)
    if job_id is None:
        return
    if not job_id:  # a lock that names no job
        workspace.remove_lock(migration_id, job_id)
        return
    _recover(workspace, migration_id, job_id)


def _recover(workspace: Workspace, migration_id: str, job_id: str) -> Job | None:
    """Under the guard, read the job and its owner again: fail it if its owner is gone, and
    release the lock if its job has ended. A runner writes its last status before it exits,
    so a status read after its death is final. None when the job no longer exists."""
    with workspace.lock_guard(migration_id):
        record = workspace.read_job(migration_id, job_id)
        if record is None:
            workspace.remove_lock(migration_id, job_id)
            return None
        job = Job.model_validate(record)
        if job.done:
            workspace.remove_lock(migration_id, job_id)
            return job
        if _owner_alive(workspace, job):
            return job
        return _finish(workspace, job, error=PROCESS_DIED)


def _finish(workspace: Workspace, job: Job, *, error: str | None = None, result: Any = None) -> Job:
    """Write the job's last status, then release its lock, even when logging fails."""
    done = job.model_copy(
        update={
            "status": "failed" if error is not None else "succeeded",
            "finished_at": datetime.now(UTC),
            "error": error,
            "result": result,
        }
    )
    try:
        _write(workspace, done)
        outcome = f"failed: {error}" if error is not None else "succeeded"
        workspace.append_job_log(job.migration_id, job.job_id, f"{_now()} {outcome}")
    finally:
        workspace.remove_lock(job.migration_id, job.job_id)
    return done


def _write(workspace: Workspace, job: Job) -> None:
    workspace.write_job(job.migration_id, job.job_id, job.model_dump(mode="json"))


def _now() -> str:
    return f"{datetime.now(UTC):%Y-%m-%d %H:%M:%S}Z"
