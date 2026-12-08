"""Jobs (ADR-0013): long stages that outlive a Streamlit rerun.

A job is `jobs/<job_id>.json` (status, written atomically), `jobs/<job_id>.log` and
`jobs/<job_id>.pid`, the process that runs it. One job runs per migration at a time, held by
the migration's `lock` file, which names the job. A lock whose job has ended is free; a lock
whose job's process is dead is stale: the next start, or a poll of the job, clears it and
marks the job failed with "process died". So reading a job can write its failure.

Who writes what: the starter writes the job `queued` with its own PID, then takes the lock,
then starts the detached runner (`python -m dma.jobs.runner`) and records the runner's PID.
The runner records its own PID too (a starter that dies before doing so leaves no gap), writes
every later status and releases the lock when its job ends.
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

from dma.config import Settings
from dma.service.errors import JobNotFound, JobRunning, ServiceError
from dma.service.models import Job, JobKind
from dma.workspace import Workspace

if TYPE_CHECKING:
    from dma.service.core import Service

PROCESS_DIED = "process died"

# What each kind of job does, given the service and the job's params. Its result is JSON.
Kind = Callable[["Service", dict[str, Any]], Any]


def _frame_objective(service: Service, params: dict[str, Any]) -> Any:
    drafts = service.frame_objective(
        params["migration_id"], params["batch_id"], params.get("objective_text")
    )
    return [d.model_dump(mode="json") for d in drafts]


KINDS: dict[JobKind, Kind] = {"frame_objective": _frame_objective}


def new_job_id() -> str:
    return f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"


def load(workspace: Workspace, migration_id: str, job_id: str) -> Job:
    """The job's status; a job whose process died is marked failed first."""
    record = workspace.read_job(migration_id, job_id)
    if record is None:
        raise JobNotFound(f"migration {migration_id!r} has no job {job_id!r}")
    job = Job.model_validate(record)
    if not job.done and not _process_alive(workspace, job):
        job = _died(workspace, job)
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
    workspace.write_job_pid(migration_id, job.job_id, os.getpid())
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
    except BaseException as exc:
        _finish(workspace, job, error=f"could not start the job: {exc}")
        raise
    workspace.write_job_pid(migration_id, job.job_id, pid)  # the runner writes the same
    return load(workspace, migration_id, job.job_id)


def run(service: Service, migration_id: str, job_id: str) -> Job:
    """Run a queued job in this process (the runner), writing each status, then release the
    lock."""
    workspace = service.workspace
    workspace.write_job_pid(migration_id, job_id, os.getpid())
    job = load(workspace, migration_id, job_id)
    if job.status != "queued":
        raise ServiceError(f"job {job_id} is {job.status}, not queued")
    job = job.model_copy(
        update={"status": "running", "started_at": datetime.now(UTC), "pid": os.getpid()}
    )
    _write(workspace, job)
    workspace.append_job_log(migration_id, job_id, f"{_now()} running {job.kind} (pid {job.pid})")
    try:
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


def _process_alive(workspace: Workspace, job: Job) -> bool:
    pid = workspace.read_job_pid(job.migration_id, job.job_id)
    return pid is not None and pid_alive(pid)


def _clear_stale_lock(workspace: Workspace, migration_id: str) -> None:
    """Free a lock whose job has ended or whose process is dead, failing that job."""
    job_id = workspace.read_lock(migration_id)
    if job_id is None:
        return
    record = workspace.read_job(migration_id, job_id) if job_id else None
    if record is not None:
        job = Job.model_validate(record)
        if not job.done:
            if _process_alive(workspace, job):
                return
            _died(workspace, job)  # releases the lock
            return
    workspace.remove_lock(migration_id, job_id)


def _died(workspace: Workspace, job: Job) -> Job:
    """Fail a job whose process is dead, unless it ended meanwhile: a runner writes its last
    status before it exits, so a status read after its death is final."""
    current = Job.model_validate(
        workspace.read_job(job.migration_id, job.job_id) or job.model_dump()
    )
    if current.done:
        workspace.remove_lock(job.migration_id, job.job_id)
        return current
    return _finish(workspace, current, error=PROCESS_DIED)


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
