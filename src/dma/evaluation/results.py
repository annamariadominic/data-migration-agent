"""Evaluation results (plan §Evaluation, honesty rules, ADR-0021).

What is committed (`eval/results/<profile>.json` and `.md`) holds counts and metadata only:
each metric's numerator and denominator, how many LLM outputs behind it were live and how many
replayed, the commit, whether the tree had uncommitted changes, and the prompt versions.
Which examples failed, and why, goes to the data directory, which is never committed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import Field

from dma.spec.base import StrictModel

RESULTS_DIR = Path("eval") / "results"


class Metric(StrictModel):
    id: str
    title: str
    numerator: int = Field(ge=0)
    denominator: int = Field(ge=0)
    live_calls: int = Field(default=0, ge=0)
    replayed_calls: int = Field(default=0, ge=0)
    """LLM outputs behind the metric, by where they came from; both 0 for a metric no LLM
    stage feeds."""
    note: str = ""

    @property
    def llm(self) -> str:
        parts = [f"live ({self.live_calls})"] if self.live_calls else []
        parts += [f"replayed ({self.replayed_calls})"] if self.replayed_calls else []
        return ", ".join(parts) or "no LLM"


class EvaluationResults(StrictModel):
    version: Literal[1] = 1
    suite: str
    profile: str
    source_file: str
    source_sha256: str
    commit: str
    dirty: bool
    """The tree had uncommitted changes: the commit alone does not say what ran."""
    created_at: datetime
    review_mode: Literal["assisted", "strict"]
    prompt_versions: dict[str, str]
    metrics: tuple[Metric, ...]
    detail: str | None = None
    """Where the failing examples were written, relative to the data directory."""

    def to_json(self) -> str:
        return json.dumps(self.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"


@dataclass(frozen=True)
class Written:
    results: EvaluationResults
    json: Path
    markdown: Path
    detail: Path


def write_results(
    results: EvaluationResults,
    failures: dict[str, list[str]],
    results_dir: Path,
    detail_dir: Path,
) -> Written:
    """Write the count-only results under `results_dir` (one JSON and one markdown file per
    profile, replaced by each run: history is in git) and `failures` (metric id -> why each
    failing example failed) under `detail_dir`, in a file of its own per run."""
    stamp = results.created_at.strftime("%Y%m%dT%H%M%SZ")
    detail = detail_dir / f"{stamp}-{results.profile}.detail.json"
    detail.parent.mkdir(parents=True, exist_ok=True)
    detail.write_text(
        json.dumps({"results": f"{results.profile}.json", "failures": failures}, indent=2) + "\n",
        encoding="utf-8",
    )
    results = results.model_copy(update={"detail": detail.name})
    results_dir.mkdir(parents=True, exist_ok=True)
    json_path = results_dir / f"{results.profile}.json"
    md_path = results_dir / f"{results.profile}.md"
    json_path.write_text(results.to_json(), encoding="utf-8")
    md_path.write_text(to_markdown(results), encoding="utf-8")
    return Written(results, json_path, md_path, detail)


def latest_results(results_dir: Path) -> list[EvaluationResults]:
    """The results last written for each profile, by profile name."""
    if not results_dir.is_dir():
        return []
    return [
        EvaluationResults.model_validate_json(p.read_text(encoding="utf-8"))
        for p in sorted(results_dir.glob("*.json"))
    ]


def to_markdown(results: EvaluationResults) -> str:
    tree = " (with uncommitted changes)" if results.dirty else ""
    prompts = ", ".join(f"{s} {v}" for s, v in sorted(results.prompt_versions.items()))
    lines = [
        f"# Evaluation: {results.suite}, profile {results.profile}",
        "",
        f"- Source: `{results.source_file}` (sha256 `{results.source_sha256[:12]}…`)",
        f"- Commit: `{results.commit}`{tree}",
        f"- Run at: {results.created_at.isoformat()}",
        f"- Review mode: {results.review_mode}",
        f"- Prompt versions: {prompts or 'none'}",
        "",
        "Counts, not percentages: samples are small. The evidence score is a heuristic.",
        "",
        "| Metric | Result | LLM outputs | Note |",
        "| --- | --- | --- | --- |",
    ]
    lines += [
        f"| {m.title} | {m.numerator} of {m.denominator} | {m.llm} | {m.note} |"
        for m in results.metrics
    ]
    return "\n".join(lines) + "\n"
