"""E2E (T25, issue #26): the evaluation harness on the fixture, through the service and the CLI.

This is a harness integration test, not an accuracy measurement. L4 and L5 answer from a
scripted transport playing a near-perfect agent built from the reference suite itself, so its
output is labelled scripted and never published as a benchmark result. It answers the fixture
profile's reference chains for every column but two, wrong on purpose:

- `business.city` read from `state`: a wrong path, which structural accuracy catches;
- `business.business_parking_lot` reading the `garage` field of BusinessParking instead of
  `lot`: right path and right operators, wrong parameter. Structural accuracy (ADR-0021) counts
  it right; the agent spec's own output, scored on golden records, does not.

Every expected count below is worked out from the fixture and its golden records, not read
back from a run (see each assertion's comment).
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
    """L4 answers with the fixture profile's reference chains, two columns wrong on purpose;
    L5 agrees with everything. Scripted: no `origin` attribute, so its answers are recorded
    as scripted."""

    def __init__(self) -> None:
        suite = load_suite(SUITE)
        pre = load_prerequisites((SUITE / "benchmark_prerequisites.yaml").read_text())
        profile = pre.profiles["fixture"]
        self.answers: dict[str, list[dict]] = {}
        for label in suite.mappings.mappings:
            entity, column = label.target.split(".")
            paths = [str(p) for p in label.source_paths]
            chain = [c.model_dump() for c in profile.chains.get(label.id, pre.chains[label.id])]
            unsupported = profile.unsupported.get(label.id)
            if label.target == "business.city":
                paths = ["state"]
            if label.target == "business.business_parking_lot":
                chain = [c if c["op"] != "get_field" else {**c, "path": ["garage"]} for c in chain]
            self.answers.setdefault(entity, []).append(
                {
                    "column": column,
                    "source_paths": [] if unsupported else paths,
                    "transform": [] if unsupported else chain,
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


def _counts(results: EvaluationResults, metric_id: str) -> tuple[int, int]:
    m = _metric(results, metric_id)
    return m.numerator, m.denominator


def test_an_evaluation_scores_the_fixture_then_replays_through_the_cli(config_path):
    settings = load_config(config_path, env_file=None)
    agent = NearPerfectAgent()
    service = Service(settings, transports={"anthropic": agent, "openai": agent})
    canonical = settings.config.eval_results
    inputs = default_inputs(SUITE, "fixture", settings.config.data_dir, results_dir=canonical)

    written = run_evaluation(service, inputs)
    first = written.results
    detail = json.loads(written.detail.read_text())["failures"]

    # scripted output is never a benchmark result
    assert (first.kind, first.provenance) == ("noncanonical", "scripted")
    assert written.json.is_relative_to(inputs.noncanonical_dir)
    assert not canonical.exists() or not list(canonical.glob("*.json"))

    # structural: 20 labels; city's path is wrong, parking's parameter is not looked at
    assert _counts(first, "fixed_target.agent") == (19, 20)
    assert _metric(first, "fixed_target.agent").calls == {"live scripted": 2}  # one per entity
    assert [f.split(":")[0] for f in detail["fixed_target.agent"]] == ["rm-004"]
    # the name baseline, by the same scorer: its unit tests fix what it predicts; 9 of 20
    baseline = _metric(first, "fixed_target.baseline")
    assert (baseline.numerator, baseline.denominator, baseline.llm) == (9, 20, "no LLM")

    # review, simulated: the one wrong proposal (city) is the only error, and it is flagged.
    # On 50 records every mapping is routed to review (scripted L5 agrees, but the evidence
    # score stays under the 75 accept threshold), so 1 of 20 flags is an error.
    assert _counts(first, "review.error_recall") == (1, 1)
    assert _counts(first, "review.flag_precision") == (1, 20)

    # reference pipeline. The fixture's planted null business_id (L000028) is quarantined from
    # business by the frozen not_null rule, but by G1 its two category rows are not, and they
    # fail business_category's key check: business_category fails, business_by_category is
    # blocked. 5 of 7 tables published, and that is reported, not hidden.
    assert _counts(first, "reference.tables") == (5, 7)
    assert [f.split(" ")[0] for f in detail["reference.tables"]] == [
        "business_category",
        "business_by_category",
    ]
    # golden records: 113 scored cells, 25 + 25 + 25 + 22 for the four loaded businesses with
    # their categories (19 business cells, 3 per category row), 8 for the bad literal, 2 for
    # the truncated line, 3 + 3 for the two deduplicated occurrences (a dropped row is scored
    # on its disposition alone). Every business cell is right; all 32 business_category cells
    # miss, since the table was not published.
    assert _counts(first, "golden.cells") == (81, 113)
    assert all("business_category" in f and "got no row" in f for f in detail["golden.cells"])
    assert _counts(first, "golden.rows") == (8, 8)  # one business row per record, all expected
    # gold: the three business tables match their definitions recomputed from silver (avg at
    # Spark's scale); business_by_category was not published
    assert _counts(first, "gold.tables") == (3, 4)
    assert detail["gold.tables"] == ["business_by_category: not published"]

    # agent spec, automated approval, executed: 16 mappings run (20 less the 4 the fixture
    # cannot fill) and every table publishes. Misses: city wrong on the 4 loaded businesses,
    # parking (garage, not lot) on the 3 whose lot and garage differ, G1 on L000031's two
    # categories (loaded, not quarantined), G2 on L000039 (Sandwiches kept): 10 of 113.
    assert _counts(first, "agent_spec.mappings") == (16, 20)
    assert _counts(first, "agent_spec.tables") == (7, 7)
    assert _counts(first, "golden_agent.cells") == (103, 113)
    agent_misses = detail["golden_agent.cells"]
    assert sum(" city:" in f for f in agent_misses) == 4
    assert sum(" business_parking_lot:" in f for f in agent_misses) == 3
    assert sum("L000031 business_category" in f for f in agent_misses) == 2
    assert sum("L000039 business_category row 2" in f for f in agent_misses) == 1
    assert _counts(first, "golden_agent.rows") == (21, 22)
    assert detail["golden_agent.rows"] == ["L000039 business_category row 1: not expected (loaded)"]

    # injected faults: 5 records each, every one caught
    for category in ("out_of_range", "null_required", "duplicate_key", "unparseable"):
        assert _counts(first, f"faults.{category}") == (5, 5), detail.get(f"faults.{category}")
    assert _counts(first, "faults.all") == (20, 20)
    # of the 30 records no fault touched (50 lines less 15 changed in place and the 5
    # originals of the copies), one changed: f-002 quarantined L000020, the kept occurrence of
    # fx_biz_0004, so its exact duplicate L000050 is no longer deduplicated against it
    assert _counts(first, "faults.unaffected") == (29, 30)
    assert detail["faults.unaffected"] == ["L000050: rows changed in business"]

    # drift: verdicts 2 of 3. d-003 stringifies review_count, which the fixture's contract
    # already types as string (one planted "1,204"): no type change, so not the incompatible
    # verdict the sample-written scenario expects. Fully right 1 of 3: d-001's loyalty_tier is
    # already in the fixture's contract (fx_biz_unknown_field), so it is not reported added.
    assert _counts(first, "drift.verdicts") == (2, 3)
    assert [f.split(":")[0] for f in detail["drift.verdicts"]] == ["d-003"]
    assert _counts(first, "drift.full") == (1, 3)
    assert [f.split(":")[0] for f in detail["drift.full"]] == ["d-001", "d-003"]

    assert first.prompt_versions == {"L4": "mapping/v1", "L5": "verification/v2"}
    assert len(first.commit) == 40 and first.freeze_sha256 and first.scoring_sha256
    assert set(first.code_hashes) == {"agent", "reference", "faults"}
    committed = json.loads(written.json.read_text())
    assert "failures" not in json.dumps(committed)
    assert written.detail.is_relative_to(settings.config.data_dir)

    # replay: the same evaluation from the cache, through the CLI, no transport; still scripted
    text = config_path.read_text()
    config_path.write_text(re.sub(r"^cache_mode:.*$", "cache_mode: replay_only", text, flags=re.M))
    calls = agent.calls
    result = CliRunner().invoke(
        app, ["eval", "run", "--suite", str(SUITE), "--config", str(config_path)]
    )
    assert result.exit_code == 0, result.output
    assert agent.calls == calls
    assert "| 19 of 20 | replayed scripted (2) |" in result.output
    assert "not a benchmark result (scripted LLM outputs)" in result.output
    replayed = EvaluationResults.model_validate_json(written.json.read_text())
    assert replayed.run_id != first.run_id
    assert _metric(replayed, "fixed_target.agent").calls == {"replayed scripted": 2}
    assert not canonical.exists() or not list(canonical.glob("*.json"))
