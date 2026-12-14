"""The live view of a long-running job: its stages, elapsed time, LLM calls, repairs,
warnings and log, all read from what the job recorded (dma.progress). Nothing here estimates:
a stage is pending, running, done, skipped or failed because an event said so, and elapsed
time is the clock since the job started."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

import streamlit as st

from dma import progress
from dma.service import Service
from dma.service.models import Job
from dma.ui.evidence_card import BadgeColor

StageState = Literal["pending", "running", "done", "skipped", "failed", "not_run"]

KIND_TITLES = {
    "frame_objective": "Framing the objective",
    "design_silver": "Designing silver",
    "rerun_design": "Re-running the silver design",
    "check_design": "Checking the design against the data",
    "design_gold": "Designing gold",
    "map_design": "Proposing mappings",
}

ICONS: dict[StageState, str] = {
    "pending": ":gray[:material/radio_button_unchecked:]",
    "running": ":blue[:material/progress_activity:]",
    "done": ":green[:material/check_circle:]",
    "skipped": ":gray[:material/do_not_disturb_on:]",
    "failed": ":red[:material/error:]",
    "not_run": ":gray[:material/remove:]",
}


@dataclass
class StageView:
    name: str
    state: StageState = "pending"
    note: str = ""
    started_at: datetime | None = None
    finished_at: datetime | None = None


@dataclass
class JobView:
    stages: list[StageView]
    elapsed_seconds: float
    live_calls: int = 0
    replayed_calls: int = 0
    failed_calls: int = 0
    repairs: int = 0
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    log: list[str] = field(default_factory=list)
    has_events: bool = False


def _time(text: str) -> datetime:
    return datetime.fromisoformat(text)


def job_view(job: Job, events: Sequence[dict], now: datetime | None = None) -> JobView:
    """What `events` say about `job`: each expected stage's state, in order (stages a job
    reports beyond the expected ones follow them), the LLM calls by source, repairs, warnings,
    errors and a log line per event."""
    now = now or datetime.now(UTC)
    stages = {name: StageView(name) for name in progress.JOB_STAGES.get(job.kind, ())}
    view = JobView(stages=[], elapsed_seconds=0.0, has_events=bool(events))
    for e in events:
        kind, name, message = e.get("kind"), e.get("stage"), e.get("message", "")
        at = _time(e["at"]) if e.get("at") else None
        level = e.get("level", "info")
        view.log.append(f"{at:%H:%M:%S} {level.upper():7} {message}" if at else message)
        if kind == "llm_call":
            source = (e.get("data") or {}).get("source")
            if level == "error":
                view.failed_calls += 1
            elif source == "live":
                view.live_calls += 1
            elif source == "replayed":
                view.replayed_calls += 1
            continue
        if kind == "repair":
            view.repairs += 1
        if level == "warning":
            view.warnings.append(message)
        elif level == "error":
            view.errors.append(message)
        if not kind or not kind.startswith("stage_") or not name:
            continue
        stage = stages.setdefault(name, StageView(name))
        if kind == "stage_started":
            stage.state, stage.note, stage.started_at = "running", message, at
        elif kind == "stage_finished":
            skipped = message.startswith("skipped")
            stage.state, stage.note, stage.finished_at = (
                ("skipped" if skipped else "done"),
                message,
                at,
            )
        elif kind == "stage_failed":
            stage.state, stage.note, stage.finished_at = "failed", message, at
    if job.done:
        for stage in stages.values():
            if stage.state == "running":  # the job ended inside it
                failed = job.status == "failed"
                stage.state = "failed" if failed else "done"
                if failed:
                    stage.note = job.error or "the job failed here"
            elif stage.state == "pending":
                stage.state = "not_run"
    view.stages = list(stages.values())
    start = job.started_at or job.created_at
    end = job.finished_at if job.done and job.finished_at else now
    view.elapsed_seconds = max(0.0, (end - start).total_seconds())
    return view


def duration(seconds: float) -> str:
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, rest = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {rest:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def show_job(
    service: Service, migration_id: str, job: Job, *, key: str, history: bool = False
) -> None:
    """The job's panel: a status line, its stages, counters and the log. Stage names are
    ours; notes and log lines may quote LLM output, so they are plain text. As `history` (a
    finished job kept on view) it raises no alert of its own: the page reports a failure."""
    view = job_view(job, service.job_events(migration_id, job.job_id))
    title = KIND_TITLES.get(job.kind, job.kind.replace("_", " ").capitalize())
    with st.container(border=True, key=f"job_panel_{key}"):
        with st.container(horizontal=True, vertical_alignment="center"):
            st.markdown(f"**{title}**")
            st.space("stretch")
            states: dict[str, tuple[str, BadgeColor, str]] = {
                "queued": ("Queued", "gray", ":material/schedule:"),
                "running": ("Running", "blue", ":material/progress_activity:"),
                "succeeded": ("Finished", "green", ":material/check_circle:"),
                "failed": ("Failed", "red", ":material/error:"),
            }
            state = states[job.status]
            st.badge(state[0], color=state[1], icon=state[2])
            st.caption(f"Elapsed {duration(view.elapsed_seconds)} · job {job.job_id}")
        if not view.has_events:
            st.caption(
                "This job recorded no progress events (it ran before they existed, or it has "
                "not reached its first stage yet)."
            )
        for stage in view.stages:
            with st.container(horizontal=True, gap="small", vertical_alignment="center"):
                st.markdown(f"{ICONS[stage.state]} **{stage.name}**")
                if stage.started_at is not None and stage.state != "pending":
                    end = stage.finished_at or datetime.now(UTC)
                    st.caption(duration((end - stage.started_at).total_seconds()))
            if stage.note and stage.state != "pending":
                st.text(stage.note)
        with st.container(horizontal=True):
            st.metric("Live LLM calls", view.live_calls, border=True)
            st.metric("Cached (replayed) calls", view.replayed_calls, border=True)
            st.metric("Repair attempts", view.repairs, border=True)
            st.metric("Warnings", len(view.warnings), border=True)
        if view.failed_calls:
            st.caption(f"{view.failed_calls} LLM call(s) failed; the log says which.")
        if job.status == "failed" and not history:
            st.error(
                "The job failed. Its error is the last line of the log.", icon=":material/error:"
            )
        if view.log or job.error:
            with st.expander("Live log", expanded=job.status in ("running", "failed")):
                lines = list(view.log)
                if job.error and not any(job.error in line for line in lines):
                    lines.append(f"ERROR   {job.error}")
                st.code("\n".join(lines[-200:]) or "(empty)", language=None)


def last_job(service: Service, migration_id: str, kinds: Sequence[str]) -> Job | None:
    """The newest finished job of these kinds: kept on view after it ends."""
    for job in service.list_jobs(migration_id):
        if job.kind in kinds and job.done:
            return job
    return None
