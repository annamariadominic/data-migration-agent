"""The job view: stage states, counters and the log, read from recorded events only."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from dma import progress
from dma.service.models import Job
from dma.ui.jobs import duration, job_view

pytestmark = pytest.mark.unit

T0 = datetime(2026, 12, 14, 13, 0, tzinfo=UTC)


def _job(status="running", error=None, finished=None):
    return Job(
        job_id="20261214T130000Z-abcdef",
        migration_id="m",
        kind="map_design",
        params={},
        status=status,
        created_at=T0,
        started_at=T0,
        finished_at=finished,
        error=error,
    )


def _event(seconds, kind, message, stage=None, level="info", **data):
    record = {
        "at": (T0 + timedelta(seconds=seconds)).isoformat(),
        "kind": kind,
        "level": level,
        "stage": stage,
        "message": message,
    }
    return record | ({"data": data} if data else {})


EVENTS = [
    _event(1, "stage_started", "3 entities", progress.MAPPING),
    _event(5, "llm_call", "L4 mapping: live (4.0 s)", "L4", source="live"),
    _event(6, "llm_call", "L4 mapping: replayed (0.0 s)", "L4", source="replayed"),
    _event(7, "repair", "L4 order answer 1 has 1 finding(s)", progress.MAPPING, "warning"),
    _event(9, "stage_finished", "9 mappings proposed, 0 blocked", progress.MAPPING),
    _event(10, "stage_started", "compiling", progress.VALIDATION),
]


def test_stages_follow_the_events_and_the_rest_stay_pending():
    view = job_view(_job(), EVENTS, now=T0 + timedelta(seconds=12))
    states = {s.name: s.state for s in view.stages}
    assert [s.name for s in view.stages] == list(progress.JOB_STAGES["map_design"])
    assert states[progress.MAPPING] == "done"
    assert states[progress.VALIDATION] == "running"
    assert states[progress.SAMPLE] == "pending"
    assert (view.live_calls, view.replayed_calls, view.repairs) == (1, 1, 1)
    assert view.elapsed_seconds == 12
    assert view.warnings == ["L4 order answer 1 has 1 finding(s)"]
    assert view.log[0] == "13:00:01 INFO    3 entities"


def test_a_failed_job_fails_the_stage_it_was_in_and_never_runs_the_rest():
    job = _job(
        "failed", error="SampleExecuteFailed: spark died", finished=T0 + timedelta(seconds=30)
    )
    view = job_view(job, EVENTS)
    states = {s.name: (s.state, s.note) for s in view.stages}
    assert states[progress.VALIDATION] == ("failed", "SampleExecuteFailed: spark died")
    assert states[progress.SAMPLE][0] == "not_run"
    assert view.elapsed_seconds == 30


def test_a_skipped_stage_is_not_shown_as_done():
    events = [*EVENTS, _event(11, "stage_finished", "skipped: no mapping", progress.SAMPLE)]
    view = job_view(_job(), events)
    assert {s.name: s.state for s in view.stages}[progress.SAMPLE] == "skipped"


def test_a_job_without_events_says_so_and_invents_nothing():
    view = job_view(_job("succeeded", finished=T0 + timedelta(seconds=90)), [])
    assert not view.has_events
    assert {s.state for s in view.stages} == {"not_run"}
    assert view.elapsed_seconds == 90


def test_failed_llm_calls_are_counted_apart():
    events = [_event(1, "llm_call", "L4: live, failed", "L4", "error", source="live")]
    view = job_view(_job(), events)
    assert (view.live_calls, view.failed_calls) == (0, 1)
    assert view.errors == []  # an LLM failure is counted, the log keeps the line


@pytest.mark.parametrize(("seconds", "text"), [(5, "5s"), (204, "3m 24s"), (3720, "1h 02m")])
def test_durations_read_naturally(seconds, text):
    assert duration(seconds) == text
