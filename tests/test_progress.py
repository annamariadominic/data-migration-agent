"""Progress events: what a running job reports, recorded as it happens (dma.progress)."""

from __future__ import annotations

import threading

import pytest
from design_helpers import mapping_answer

from dma import progress

pytestmark = pytest.mark.unit

ANSWERS = [mapping_answer(e) for e in ("order", "order_item", "order_tag")]


def test_outside_a_job_reporting_does_nothing():
    progress.event("info", "nobody listens")
    with progress.stage("a stage") as done:
        done("fine")


def test_a_stage_reports_its_start_and_finish_with_its_outcome():
    seen: list[dict] = []
    with progress.recording(seen.append), progress.stage("Build", "starting") as done:
        done("3 tables")
    assert [(e["kind"], e["stage"], e["message"]) for e in seen] == [
        ("stage_started", "Build", "starting"),
        ("stage_finished", "Build", "3 tables"),
    ]


def test_a_failing_stage_reports_the_failure_and_still_raises():
    seen: list[dict] = []
    with (
        pytest.raises(ValueError, match="boom"),
        progress.recording(seen.append),
        progress.stage("Build"),
    ):
        raise ValueError("boom")
    assert seen[-1]["kind"] == "stage_failed" and seen[-1]["level"] == "error"
    assert "boom" in seen[-1]["message"]


def test_a_broken_sink_never_breaks_the_work():
    def broken(_: dict) -> None:
        raise OSError("disk full")

    with progress.recording(broken):
        progress.event("info", "still fine")


def test_threads_report_to_the_job_that_started_them():
    seen: list[dict] = []
    with progress.recording(seen.append):
        worker = threading.Thread(target=progress.event, args=("info", "from a thread"))
        worker.start()
        worker.join()
    assert [e["message"] for e in seen] == ["from a thread"]


def test_the_sink_is_removed_when_the_job_ends():
    seen: list[dict] = []
    with progress.recording(seen.append):
        pass
    progress.event("info", "after")
    assert seen == []


def test_repairs_are_reported_until_none_is_left():
    seen: list[dict] = []
    with progress.recording(seen.append):
        progress.repairing("L4 order", progress.MAPPING, 0, ["bad op"], 2)
        progress.repairing("L4 order", progress.MAPPING, 2, ["bad op"], 2)
    assert seen[0]["kind"] == "repair" and "repair 1 of 2" in seen[0]["message"]
    assert seen[1]["level"] == "warning" and "no repair left" in seen[1]["message"]


def test_a_mapping_job_records_its_stages_calls_and_repairs(designed_migration, inline_jobs):
    bad = mapping_answer("order")
    bad["mappings"][3]["transform"] = [{"op": "trim"}]  # rejected, then repaired twice
    service, mid, _ = designed_migration([bad, bad, bad, *ANSWERS[1:]])
    job = service.start_map_design(mid)
    assert job.status == "succeeded"
    events = service.job_events(mid, job.job_id)

    stages = [(e["kind"], e["stage"]) for e in events if e["kind"].startswith("stage_")]
    expected = progress.JOB_STAGES["map_design"]
    assert [s for k, s in stages if k == "stage_started"][:2] == list(expected[:2])
    assert {s for k, s in stages if k == "stage_finished"} == set(expected)
    repairs = [e for e in events if e["kind"] == "repair"]
    assert [e["message"] for e in repairs] == [
        "L4 order answer 1 has 1 finding(s): repair 1 of 2",
        "L4 order answer 2 has 1 finding(s): repair 2 of 2",
    ]
    calls = [e for e in events if e["kind"] == "llm_call"]
    assert {e["stage"] for e in calls} >= {"L4"}
    assert all(e["data"]["source"] in ("live", "replayed") for e in calls)
    finished = {e["stage"]: e["message"] for e in events if e["kind"] == "stage_finished"}
    assert finished[progress.MAPPING] == "9 mappings proposed, 1 blocked"


def test_a_job_before_events_has_none(designed_migration, inline_jobs):
    service, mid, _ = designed_migration(ANSWERS)
    job = service.start_map_design(mid)
    service.workspace.job_events_path(mid, job.job_id).unlink()
    assert service.job_events(mid, job.job_id) == []
