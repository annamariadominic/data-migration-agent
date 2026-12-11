"""E2E (T25, issue #26): an evaluation of the fixture through the service and the CLI.

L4 and L5 answer from a scripted transport playing a near-perfect agent: the reference chains
for every column but `business.city`, which it reads from `state`. The first evaluation calls
it (live), and its answers are cached; `dma eval run` in `replay_only` then replays them with
no transport at all.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from dma.cli import app
from dma.config import load_config
from dma.evaluation.benchmark import load_prerequisites
from dma.evaluation.harness import default_inputs, run_evaluation
from dma.evaluation.reference import load_suite
from dma.evaluation.results import EvaluationResults
from dma.llm.adapters import Completion, Request
from dma.service import Service

pytestmark = pytest.mark.e2e

REPO = Path(__file__).resolve().parents[1]
SUITE = REPO / "eval" / "yelp"


class NearPerfectAgent:
    """L4 answers with the fixture profile's reference chains (one column wrong on purpose);
    L5 agrees with everything."""

    def __init__(self) -> None:
        suite = load_suite(SUITE)
        pre = load_prerequisites((SUITE / "benchmark_prerequisites.yaml").read_text())
        profile = pre.profiles["fixture"]
        self.answers: dict[str, list[dict]] = {}
        for label in suite.mappings.mappings:
            entity, column = label.target.split(".")
            paths = [str(p) for p in label.source_paths]
            chain = profile.chains.get(label.id, pre.chains[label.id])
            unsupported = profile.unsupported.get(label.id)
            if label.target == "business.city":
                paths = ["state"]
            self.answers.setdefault(entity, []).append(
                {
                    "column": column,
                    "source_paths": [] if unsupported else paths,
                    "transform": [] if unsupported else [c.model_dump() for c in chain],
                    "unsupported": unsupported,
                    "rationale": "reference",
                    "confidence": "high",
                    "alternatives": [],
                }
            )
        self.calls = 0

    def parse(self, request: Request) -> Completion:
        self.calls += 1
        if request.output_model.__name__ == "EntityMappings":
            entity = re.search(r"^Name: (\S+)$", request.prompt, re.M)[1]  # type: ignore[index]
            output = {"mappings": self.answers[entity]}
        else:
            columns = re.findall(r'<mapping column="([^"]+)">', request.prompt)
            output = {
                "verdicts": [
                    {
                        "column": c,
                        "verdict": "agree",
                        "issue": "none",
                        "suggestion": None,
                        "explanation": "fits",
                    }
                    for c in columns
                ]
            }
        return Completion(
            output=request.output_model.model_validate(output),
            resolved_model=request.model,
            input_tokens=10,
            output_tokens=10,
        )


def _metric(results: EvaluationResults, metric_id: str):
    return next(m for m in results.metrics if m.id == metric_id)


def test_an_evaluation_scores_the_fixture_then_replays_through_the_cli(config_path):
    settings = load_config(config_path, env_file=None)
    agent = NearPerfectAgent()
    service = Service(settings, transports={"anthropic": agent, "openai": agent})
    inputs = default_inputs(
        SUITE, "fixture", settings.config.data_dir, results_dir=settings.config.eval_results
    )

    written = run_evaluation(service, inputs)

    first = written.results
    agent_score = _metric(first, "fixed_target.agent")
    assert (agent_score.numerator, agent_score.denominator) == (19, 20)
    assert agent_score.live_calls == 2 and agent_score.replayed_calls == 0  # one per entity
    baseline = _metric(first, "fixed_target.baseline")
    assert baseline.denominator == 20 and baseline.llm == "no LLM"
    assert _metric(first, "golden.cells").denominator > 0
    assert _metric(first, "faults.all").denominator == sum(
        f.records for f in load_suite(SUITE).faults.faults
    )
    assert _metric(first, "drift.verdicts").denominator == 3
    recall = _metric(first, "review.error_recall")
    assert recall.denominator == 1 and "simulated (oracle review)" in recall.note
    assert first.prompt_versions == {"L4": "mapping/v1", "L5": "verification/v2"}

    committed = json.loads(written.json.read_text())
    assert "failures" not in json.dumps(committed)
    detail = json.loads(written.detail.read_text())
    assert any("rm-004" in f for f in detail["failures"]["fixed_target.agent"])
    assert written.detail.is_relative_to(settings.config.data_dir)

    # replay: the same evaluation from the cache, through the CLI, no transport
    text = config_path.read_text()
    config_path.write_text(re.sub(r"^cache_mode:.*$", "cache_mode: replay_only", text, flags=re.M))
    calls = agent.calls
    result = CliRunner().invoke(
        app,
        [
            "eval",
            "run",
            "--suite",
            str(SUITE),
            "--config",
            str(config_path),
        ],
    )
    assert result.exit_code == 0, result.output
    assert agent.calls == calls
    assert "| Fixed-target mapping accuracy, agent | 19 of 20 | replayed (2) |" in result.output
    replayed = EvaluationResults.model_validate_json(written.json.read_text())
    assert _metric(replayed, "fixed_target.agent").replayed_calls == 2
