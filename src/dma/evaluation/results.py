"""Evaluation results (plan §Evaluation, honesty rules, ADR-0021).

What is committed (`eval/results/<profile>.json` and `.md`) holds counts and metadata only:
each metric's numerator and denominator, where the LLM outputs behind it came from (live from
a provider, replayed provider output, scripted, or replayed without a recorded origin), and
enough to reproduce and interpret the run: run id, full commit and whether the tree was
dirty, freeze fingerprint, dataset and golden-label hashes, configured and resolved models,
prompt versions, cache mode, review and scoring policies, table format and runtime, and the
hashes of the specs and generated code that ran. Which examples failed, and why, goes to the
data directory, which is never committed.

Only a canonical evaluation (frozen inputs, every LLM output from a real provider) is written
to the committed results folder; any other goes to `<data_dir>/eval/results/noncanonical`.
Publication is atomic under a lock: the markdown, then the JSON, each renamed into place, so an
interrupted or concurrent run never leaves a half-written file, and the JSON (what the
Evaluation page reads) changes last. Every attempt, failed ones included, is recorded beside
the detail so a failure is never mistaken for the latest result.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import Field

from dma.spec.base import StrictModel
from dma.workspace import file_lock, write_text_atomic

CallOrigin = Literal[
    "live provider",
    "replayed provider",
    "live scripted",
    "replayed scripted",
    "replayed unrecorded",
]
"""Where an LLM output behind a metric came from (the call log's source and origin)."""
NON_PROVIDER = ("live scripted", "replayed scripted", "replayed unrecorded")


class Metric(StrictModel):
    id: str
    title: str
    numerator: int = Field(ge=0)
    denominator: int = Field(ge=0)
    calls: dict[CallOrigin, int] = {}
    """LLM outputs behind the metric, by origin; empty for a metric no LLM stage feeds."""
    status: Literal["measured", "not_executable"] = "measured"
    """`not_executable`: what it measures could not run (`reason` says why); its counts are 0
    and mean nothing."""
    reason: str = ""
    note: str = ""

    @property
    def result(self) -> str:
        if self.status == "not_executable":
            return "not executable"
        if self.denominator == 0:
            return "undefined (0 of 0)"
        return f"{self.numerator} of {self.denominator}"

    @property
    def llm(self) -> str:
        return ", ".join(f"{k} ({v})" for k, v in self.calls.items() if v) or "no LLM"


Provenance = Literal["provider", "scripted", "mixed", "unrecorded", "no LLM"]


class StageModel(StrictModel):
    provider: str
    model: str
    """As configured."""
    resolved: tuple[str, ...] = ()
    """As the provider reported it, for the outputs behind this run."""


class EvaluationResults(StrictModel):
    version: Literal[2] = 2
    run_id: str
    kind: Literal["canonical", "noncanonical"]
    """Canonical: frozen inputs and provider output only. Anything else is not a benchmark
    result and is never written to the committed results folder."""
    provenance: Provenance
    suite: str
    freeze_sha256: str | None
    """sha256 of the suite's `freeze.json`; None for unfrozen (custom) inputs."""
    profile: str
    source_file: str
    source_sha256: str
    golden_file: str
    golden_sha256: str
    commit: str
    """The full commit sha."""
    dirty: bool
    """The tree had uncommitted changes: the commit alone does not say what ran."""
    started_at: datetime
    finished_at: datetime
    review_mode: Literal["assisted", "strict"]
    review_policy: str
    scoring_sha256: str
    """sha256 of the scoring rules' source: a change to them changes what a count means."""
    cache_mode: str
    models: dict[str, StageModel]
    prompt_versions: dict[str, str]
    table_format: str
    runtime: dict[str, str]
    specs: dict[str, str]
    """sha256 of each spec that ran or was scored, by role."""
    code_hashes: dict[str, str]
    """The generated package's code hash of each run, by role."""
    metrics: tuple[Metric, ...]
    detail: str | None = None
    """Where the failing examples were written, relative to the data directory."""

    def to_json(self) -> str:
        return json.dumps(self.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"


def provenance_of(metrics: tuple[Metric, ...]) -> Provenance:
    origins = {k for m in metrics for k, v in m.calls.items() if v}
    if not origins:
        return "no LLM"
    provider = origins <= {"live provider", "replayed provider"}
    if provider:
        return "provider"
    if origins <= {"live scripted", "replayed scripted"}:
        return "scripted"
    if origins == {"replayed unrecorded"}:
        return "unrecorded"
    return "mixed"


class Attempt(StrictModel):
    """One `dma eval run`, whatever became of it."""

    run_id: str
    profile: str
    kind: Literal["canonical", "noncanonical"]
    status: Literal["running", "failed", "complete"]
    started_at: datetime
    finished_at: datetime | None = None
    error: str | None = None


@dataclass(frozen=True)
class Written:
    results: EvaluationResults
    json: Path
    markdown: Path
    detail: Path


ATTEMPTS = "attempts"
LOCK = ".publish.lock"


def record_attempt(attempt: Attempt, detail_dir: Path) -> Path:
    """The latest attempt per kind and profile, kept in the data directory."""
    path = detail_dir / ATTEMPTS / f"{attempt.kind}-{attempt.profile}.json"
    write_text_atomic(path, attempt.model_dump_json(indent=2) + "\n")
    return path


def last_attempts(detail_dir: Path) -> list[Attempt]:
    folder = detail_dir / ATTEMPTS
    if not folder.is_dir():
        return []
    return [
        Attempt.model_validate_json(p.read_text("utf-8")) for p in sorted(folder.glob("*.json"))
    ]


def write_results(
    results: EvaluationResults,
    failures: dict[str, list[str]],
    results_dir: Path,
    detail_dir: Path,
) -> Written:
    """Publish the count-only results under `results_dir` (one JSON and one markdown file per
    profile, replaced by each run: history is in git) and `failures` (metric id -> why each
    failing example failed) under `detail_dir`, in a file of its own per run id. Refuses to put
    a non-canonical result anywhere but a non-canonical folder."""
    if results.kind == "canonical" and (
        results.provenance not in ("provider", "no LLM") or results.freeze_sha256 is None
    ):
        raise ValueError(
            f"a {results.provenance} result on "
            f"{'unfrozen' if results.freeze_sha256 is None else 'frozen'} inputs is not canonical"
        )
    detail = detail_dir / f"{results.run_id}-{results.profile}.detail.json"
    write_text_atomic(
        detail,
        json.dumps({"run_id": results.run_id, "kind": results.kind, "failures": failures}, indent=2)
        + "\n",
    )
    results = results.model_copy(update={"detail": detail.name})
    json_path = results_dir / f"{results.profile}.json"
    md_path = results_dir / f"{results.profile}.md"
    with file_lock(results_dir / LOCK):
        write_text_atomic(md_path, to_markdown(results))
        write_text_atomic(json_path, results.to_json())
    return Written(results, json_path, md_path, detail)


def latest_results(results_dir: Path) -> list[EvaluationResults]:
    """The results last published for each profile, by profile name."""
    if not results_dir.is_dir():
        return []
    return [
        EvaluationResults.model_validate_json(p.read_text(encoding="utf-8"))
        for p in sorted(results_dir.glob("*.json"))
    ]


def archived_results(results_dir: Path) -> list[tuple[str, EvaluationResults]]:
    """Earlier results kept in the results folder's subfolders (a baseline before a change,
    the result after it), labelled by their folder: `baselines/adr-0025-change-1`."""
    if not results_dir.is_dir():
        return []
    out = []
    for path in sorted(results_dir.glob("*/*/*.json")):
        try:
            result = EvaluationResults.model_validate_json(path.read_text(encoding="utf-8"))
        except ValueError:
            continue  # not a results file
        out.append((path.parent.relative_to(results_dir).as_posix(), result))
    return out


COMPARED = (
    ("profile", "a different benchmark profile"),
    ("suite", "a different reference suite"),
    ("freeze_sha256", "a different frozen suite"),
    ("scoring_sha256", "different scoring rules"),
    ("source_file", "a different source sample"),
    ("golden_file", "different golden records"),
    ("review_mode", "a different review mode"),
)


def not_comparable(a: EvaluationResults, b: EvaluationResults) -> list[str]:
    """Why two results cannot be compared metric by metric; empty when they can. Both must
    be canonical provider results on the same frozen inputs, scored by the same rules."""
    reasons = [
        f"{r.run_id} is not a canonical provider result"
        for r in (a, b)
        if r.kind != "canonical" or r.provenance != "provider"
    ]
    reasons += [why for field, why in COMPARED if getattr(a, field) != getattr(b, field)]
    return reasons


def to_markdown(results: EvaluationResults) -> str:
    tree = " (with uncommitted changes)" if results.dirty else ""
    prompts = ", ".join(f"{s} {v}" for s, v in sorted(results.prompt_versions.items()))
    models = ", ".join(
        f"{s} {m.provider}/{m.model}" + (f" → {', '.join(m.resolved)}" if m.resolved else "")
        for s, m in sorted(results.models.items())
    )
    freeze = f"`{results.freeze_sha256[:12]}…`" if results.freeze_sha256 else "none (custom inputs)"
    lines = [
        f"# Evaluation: {results.suite}, profile {results.profile}",
        "",
        f"- Run: `{results.run_id}`, {results.kind}, LLM outputs: {results.provenance}",
        f"- Source: `{results.source_file}` (sha256 `{results.source_sha256[:12]}…`)",
        f"- Golden records: `{results.golden_file}` (sha256 `{results.golden_sha256[:12]}…`)",
        f"- Freeze: {freeze}",
        f"- Commit: `{results.commit}`{tree}",
        f"- Run at: {results.started_at.isoformat()} to {results.finished_at.isoformat()}",
        f"- Review: {results.review_mode} mode; policy: {results.review_policy}",
        f"- Cache mode: {results.cache_mode}; table format: {results.table_format}",
        f"- Models: {models or 'none'}",
        f"- Prompt versions: {prompts or 'none'}",
        f"- Scoring rules: sha256 `{results.scoring_sha256[:12]}…`",
        "",
        "Counts, not percentages: samples are small. Structural mapping accuracy checks paths and",
        "operator names, not parameters; output correctness is in the golden-record metrics. The",
        "evidence score is a heuristic, not a calibrated probability.",
        "",
        "| Metric | Result | LLM outputs | Note |",
        "| --- | --- | --- | --- |",
    ]
    for m in results.metrics:
        note = f"{m.note}; {m.reason}" if m.reason and m.note else (m.reason or m.note)
        lines.append(f"| {m.title} | {m.result} | {m.llm} | {note} |")
    return "\n".join(lines) + "\n"
