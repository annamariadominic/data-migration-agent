"""E2E (T25, issue #26): the evaluation harness on the fixture, through the service and the CLI.

This is a harness integration test, not an accuracy measurement. L4 and L5 answer from a
scripted transport playing a near-perfect agent built from the reference suite itself, so its
output is labelled scripted and never published as a benchmark result. It answers the fixture
profile's reference chains for every column but two, wrong on purpose:

- `business.city` read from `state`: a wrong path, which structural accuracy catches;
- `business.business_parking_lot` reading the `garage` field of BusinessParking instead of
  `lot`: right path and right operators, wrong parameter. Structural accuracy (ADR-0021) counts
  it right; the agent spec's own output, scored on golden records, does not.

L2 (the end-to-end experiment, ADR-0025) answers with the reference design, minus the columns
the fixture cannot fill, with two weak representations on purpose: BusinessParking kept whole as
one opaque `business_parking` string, and `restaurants_price_range2` typed `string`. Every
other leaf is disposed of as unmapped. L4 maps that design as above (city still from `state`),
both weak columns by identity.

Every expected count below is worked out from the fixture and its golden records, not read
back from a run (see each assertion's comment).
"""

from __future__ import annotations

import html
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
from dma.spec.models import ExplodeRowSource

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
        self.suite = suite
        self.calls = 0

    def design(self, prompt: str) -> dict:
        """The reference design as L2 would write it for this source: hints from the labels,
        the two weak columns, and every leaf no column hints at disposed of as unmapped."""
        block = re.search(r"<leaves>\n(.*?)\n</leaves>", prompt, re.S)[1]  # type: ignore[index]
        leaves = [html.unescape(line) for line in block.splitlines() if line.strip()]
        labels = {m.target: m for m in self.suite.mappings.mappings}
        hinted = set()
        entities = []
        for e in self.suite.design.design.entities:
            columns = []
            for c in e.columns:
                target = f"{e.name}.{c.name}"
                path = str(labels[target].source_paths[0])
                if not path.startswith("@elem") and path not in leaves:
                    continue  # the fixture has no such path
                name, kind = c.name, c.type
                if target == "business.business_parking_lot":
                    name, kind = "business_parking", "string"
                if target == "business.restaurants_price_range2":
                    kind = "string"
                columns.append(
                    {
                        "name": name,
                        "type": kind,
                        "nullable": c.nullable,
                        "description": c.description,
                        "semantic_role": c.semantic_role,
                        "expected_domain": c.expected_domain,
                        "domain": None,
                        "source_hints": [path],
                    }
                )
                hinted.add(path)
            source = e.row_source
            explode = pre = None
            if isinstance(source, ExplodeRowSource):
                explode = str(source.path)
                hinted.add(explode.removesuffix("[]"))  # the string the array is made from
                if source.pre_transform is not None:
                    args = source.pre_transform.model_dump(mode="json", exclude={"op"})
                    pre = {"op": source.pre_transform.op, "args_json": json.dumps(args)}
            entities.append(
                {
                    "name": e.name,
                    "description": e.description,
                    "row_source": "explode" if explode else "root",
                    "explode_path": explode,
                    "pre_transform": pre,
                    "grain": e.grain,
                    "primary_key": list(e.primary_key),
                    "dedup": e.dedup is not None,
                    "foreign_keys": [
                        {
                            "columns": list(fk.columns),
                            "ref_entity": fk.ref_entity,
                            "ref_columns": list(fk.ref_columns),
                        }
                        for fk in e.foreign_keys
                    ],
                    "columns": columns,
                }
            )
        dispositions = [
            {"path": leaf, "status": "unmapped", "reason": "not needed for this evaluation"}
            for leaf in leaves
            if leaf not in hinted
        ]
        return {"entities": entities, "source_dispositions": dispositions}

    def mappings(self, prompt: str, entity: str) -> list[dict]:
        """The reference answers for the columns this entity has: the fixed target's, or the
        agent design's, whose two weak columns are mapped by identity."""
        columns = re.findall(r"^  (\w+): ", prompt.split("Columns:", 1)[1], re.M)
        answers = {a["column"]: a for a in self.answers[entity]}
        out = []
        for column in columns:
            if column == "business_parking":
                answer = {**answers["business_parking_lot"], "column": column}
                answer["transform"] = []
            elif column == "restaurants_price_range2" and "business_parking_lot" not in columns:
                answer = {**answers[column], "transform": []}
            else:
                answer = answers[column]
            out.append(answer)
        return out

    def parse(self, request: Request) -> Completion:
        self.calls += 1
        if request.output_model.__name__ == "DesignProposal":
            output = self.design(request.prompt)
        elif request.output_model.__name__ == "EntityMappings":
            entity = re.search(r"^Name: (\S+)$", request.prompt, re.M)[1]  # type: ignore[index]
            output = {"mappings": self.mappings(request.prompt, entity)}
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
    # business by the frozen not_null rule, and its two category rows with it (ADR-0022), so
    # business_category passes its key check: all 7 tables publish.
    assert _counts(first, "reference.tables") == (7, 7)
    assert "reference.tables" not in detail
    # golden records: 113 scored cells, 25 + 25 + 25 + 22 for the four loaded businesses with
    # their categories (19 business cells, 3 per category row), 8 for the bad literal, 2 for
    # the truncated line, 3 + 3 for the two deduplicated occurrences (a dropped row is scored
    # on its disposition alone). G1: L000031's categories are quarantined with their business
    # row; G2: L000039's are deduplicated with theirs, Sandwiches included. Every cell is right.
    assert _counts(first, "golden.cells") == (113, 113)
    assert _counts(first, "golden.rows") == (22, 22)
    # gold: every table matches its definition recomputed from silver (avg at Spark's scale)
    assert _counts(first, "gold.tables") == (4, 4)

    # agent spec, automated approval, executed: 16 mappings run (20 less the 4 the fixture
    # cannot fill) and every table publishes. Misses: city wrong on the 4 loaded businesses,
    # parking (garage, not lot) on the 3 whose lot and garage differ: 7 of 113. G1 and G2
    # rows are right.
    assert _counts(first, "agent_spec.mappings") == (16, 20)
    assert _counts(first, "agent_spec.tables") == (7, 7)
    assert _counts(first, "golden_agent.cells") == (106, 113)
    agent_misses = detail["golden_agent.cells"]
    assert sum(" city:" in f for f in agent_misses) == 4
    assert sum(" business_parking_lot:" in f for f in agent_misses) == 3
    assert not any("business_category" in f for f in agent_misses)
    assert _counts(first, "golden_agent.rows") == (22, 22)

    # injected faults: 5 records each, every one caught
    for category in ("out_of_range", "null_required", "duplicate_key", "unparseable"):
        assert _counts(first, f"faults.{category}") == (5, 5), detail.get(f"faults.{category}")
    assert _counts(first, "faults.all") == (20, 20)
    # of the 30 records no fault touched (50 lines less 15 changed in place and the 5
    # originals of the copies), one changed: f-002 quarantined L000020, the kept occurrence of
    # fx_biz_0004, so its exact duplicate L000050 is no longer deduplicated against it, and
    # its categories, which follow its business row, load too
    assert _counts(first, "faults.unaffected") == (29, 30)
    assert detail["faults.unaffected"] == ["L000050: rows changed in business, business_category"]

    # drift: verdicts 2 of 3. d-003 stringifies review_count, which the fixture's contract
    # already types as string (one planted "1,204"): no type change, so not the incompatible
    # verdict the sample-written scenario expects. Fully right 1 of 3: d-001's loyalty_tier is
    # already in the fixture's contract (fx_biz_unknown_field), so it is not reported added.
    assert _counts(first, "drift.verdicts") == (2, 3)
    assert [f.split(":")[0] for f in detail["drift.verdicts"]] == ["d-003"]
    assert _counts(first, "drift.full") == (1, 3)
    assert [f.split(":")[0] for f in detail["drift.full"]] == ["d-001", "d-003"]

    # the agent's own design, end to end (ADR-0025). The fixture can fill 16 of the 20
    # reference columns (the profile marks 4 unsupported), so every design.* count is of 16.
    # BusinessParking kept whole matches no column (the reference extracts key `lot`): 15.
    # Types: that one, and restaurants_price_range2 typed string, not int: 14 exactly, and
    # 14 by family (string is not integral).
    assert _counts(first, "design.columns") == (15, 16)
    assert _counts(first, "design.types_exact") == (14, 16)
    assert _counts(first, "design.types_family") == (14, 16)
    assert [f.split(":")[0] for f in detail["design.columns"]] == ["business.business_parking_lot"]
    assert "business_parking extracts no key" in detail["design.columns"][0]
    # coverage, of the fixture's 24 leaves: the design hints 15 (11 top-level fields, WiFi,
    # RestaurantsPriceRange2, BusinessParking, and categories for the explode); city's mapping
    # reads state, so city is read by no mapping and completed as unmapped: 14 read, 10
    # unmapped (RestaurantsTakeOut, loyalty_tier and the 7 hours, then city). One embedded
    # path (BusinessParking), read whole.
    assert _counts(first, "coverage.leaves_read") == (14, 24)
    assert _counts(first, "coverage.leaves_unmapped") == (10, 24)
    assert _counts(first, "coverage.leaves_excluded") == (0, 24)
    assert _counts(first, "coverage.leaves_unsupported") == (0, 24)
    assert _counts(first, "coverage.embedded_extracted") == (0, 1)
    assert _counts(first, "coverage.embedded_opaque") == (1, 1)
    assert _counts(first, "coverage.embedded_disposed") == (0, 1)
    assert _metric(first, "design.columns").calls == {"live scripted": 3}  # L2, L4 x2
    # 16 mappings, none blocked. Golden records on the agent's own rows, under reference
    # names: the 16 cells of the 4 columns the fixture cannot fill (each of the 4 loaded
    # businesses expects them null) are not scored, so 113 - 16 = 97. Misses: city (from
    # state) on the 4 loaded businesses, and business_parking_lot, absent from the agent's
    # output, on the same 4. And the cost of the opaque string: L000031's truncated
    # BusinessParking literal is never parsed, so its business row and both category rows
    # load instead of being quarantined: 3 dispositions. 97 - 11 = 86.
    # restaurants_price_range2 as a string still matches: every golden row expects it null.
    # the design's data checks: the fixture's planted duplicates and null key leave both
    # primary keys under the 99% needed with dedup, and representation_fit (ADR-0025) fails
    # the scripted design's one opaque string for the BusinessParking dict; recorded, then
    # overridden by the policy
    checks = _metric(first, "e2e.design_checks")
    assert sorted(f.split(":")[0] for f in detail["e2e.design_checks"]) == [
        "business primary_key_unique business_id",
        "business representation_fit business_parking <- attributes.`BusinessParking`",
        "business_category primary_key_unique business_id, category",
    ]
    # and one advisory: restaurants_price_range2 typed string, numeric values, no role
    assert checks.numerator == checks.denominator - 4 and "overridden" in checks.note
    assert "1 advisory" in checks.note
    assert _counts(first, "e2e.mappings") == (16, 16)
    assert _counts(first, "e2e.cells") == (86, 97)
    misses = detail["e2e.cells"]
    assert sum(" city:" in f for f in misses) == 4
    assert sum(" business_parking_lot:" in f for f in misses) == 4
    assert [f for f in misses if " disposition:" in f] == [
        "L000031 business row 1 disposition: want 'quarantined', got 'loaded'",
        "L000031 business_category row 1 disposition: want 'quarantined', got 'loaded'",
        "L000031 business_category row 2 disposition: want 'quarantined', got 'loaded'",
    ]
    assert _counts(first, "e2e.rows") == (22, 22)
    assert (
        "16 cells of columns this source cannot fill not scored" in _metric(first, "e2e.cells").note
    )

    assert first.prompt_versions == {
        "L2": "design/v4",
        "L4": "mapping/v2",
        "L5": "verification/v2",
    }
    assert len(first.commit) == 40 and first.freeze_sha256 and first.scoring_sha256
    assert set(first.code_hashes) == {"agent", "agent_design", "reference", "faults"}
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
