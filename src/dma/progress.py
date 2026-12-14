"""Progress events of a running job: what a long stage is doing, as it does it.

A job's runner installs a sink (`recording`); the service and the agents report through
`stage`, `event` and `warn`, and every event is appended to the job's `events.jsonl` the
moment it happens. Outside a job there is no sink and reporting does nothing, so the same code
runs unchanged in tests, the CLI and the evaluation.

Events record what happened, never an estimate: a stage that started, finished or failed, a
repair attempt, an LLM call (live or replayed), a warning or an error. The UI derives elapsed
time and stage state from them; it never invents a percentage.

The sink is process-wide, not a context variable: L4 maps entities on a thread pool, and its
threads must report to the same job. One runner process runs one job.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Literal

Kind = Literal["stage_started", "stage_finished", "stage_failed", "repair", "llm_call", "info"]
Level = Literal["info", "warning", "error"]
Sink = Callable[[dict[str, Any]], None]

_sink: Sink | None = None
_lock = threading.Lock()


@contextmanager
def recording(sink: Sink) -> Iterator[None]:
    """Send every event reported in this process to `sink` until the block ends."""
    global _sink
    with _lock:
        previous, _sink = _sink, sink
    try:
        yield
    finally:
        with _lock:
            _sink = previous


def event(
    kind: Kind,
    message: str,
    *,
    stage: str | None = None,
    level: Level = "info",
    **data: Any,
) -> None:
    """Report one event; a no-op outside a job. A sink that fails never fails the stage."""
    with _lock:
        sink = _sink
        if sink is None:
            return
        record = {
            "at": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "kind": kind,
            "level": level,
            "stage": stage,
            "message": message,
            **({"data": data} if data else {}),
        }
        try:
            sink(record)
        except Exception:  # visibility is best effort; the work itself must go on
            pass


def warn(message: str, *, stage: str | None = None, **data: Any) -> None:
    event("info", message, stage=stage, level="warning", **data)


@contextmanager
def stage(name: str, detail: str = "") -> Iterator[Callable[[str], None]]:
    """Report a stage's start, then its finish or failure. The block may call the yielded
    function with what the stage produced (`2 entities, 85 columns`): it is the finish note."""
    outcome: list[str] = []
    event("stage_started", detail or name, stage=name)
    try:
        yield outcome.append
    except BaseException as exc:
        event("stage_failed", f"{type(exc).__name__}: {exc}", stage=name, level="error")
        raise
    event("stage_finished", outcome[-1] if outcome else "done", stage=name)


def started(name: str, detail: str = "") -> None:
    """A stage began. Pair it with `finished`; when the job fails in between, the job's own
    error says why and the stage reads as failed."""
    event("stage_started", detail or name, stage=name)


def finished(name: str, outcome: str = "done") -> None:
    event("stage_finished", outcome, stage=name)


# The stages the service reports, by name; the UI lists a job's expected stages from them.
OBJECTIVE = "Objective framing (L1)"
SILVER = "Silver design (L2)"
DATA_CHECKS = "Data checks (Spark)"
GOLD = "Gold design (L3)"
MAPPING = "Mapping proposals (L4)"
VALIDATION = "Static validation"
SAMPLE = "Sample execution (Spark)"
VERIFICATION = "Semantic verification (L5)"
SCORING = "Evidence scoring and routing"

JOB_STAGES: dict[str, tuple[str, ...]] = {
    "frame_objective": (OBJECTIVE,),
    "design_silver": (SILVER, DATA_CHECKS),
    "rerun_design": (SILVER, DATA_CHECKS),
    "check_design": (DATA_CHECKS,),
    "design_gold": (GOLD,),
    "map_design": (MAPPING, VALIDATION, SAMPLE, VERIFICATION, SCORING),
}
"""What each kind of job does, in order: the stages it reports when it runs them. A stage a
job skips (no mapping could run, so nothing is executed) is reported as skipped."""


def repairing(
    who: str, stage_name: str, attempt: int, findings: list[str], max_repairs: int
) -> None:
    """Report an answer the validator rejected and, while repairs remain, the repair that
    follows (`who` is the call, such as `L4 business`)."""
    if attempt >= max_repairs:
        warn(
            f"{who} answer {attempt + 1} still has {len(findings)} finding(s); no repair left",
            stage=stage_name,
        )
        return
    event(
        "repair",
        f"{who} answer {attempt + 1} has {len(findings)} finding(s): repair "
        f"{attempt + 1} of {max_repairs}",
        stage=stage_name,
        level="warning",
        findings=list(findings[:5]),
    )
