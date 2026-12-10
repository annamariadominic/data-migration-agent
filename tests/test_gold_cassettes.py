"""L3 gold design replayed from cassettes recorded on the fixture (T19, ADR-0014).

The spark test reuses the L4 cassette test's migration (L2 replayed from `tests/cassettes/L2/`,
real data checks, the planted duplicate keys overridden), designs gold in `replay_only` mode
from `tests/cassettes/L3/`, and maps the design from `tests/cassettes/L4/`: the spec carries the
gold, passes readiness for its gold tables, and its package compiles. No API key, no network.

To re-record after a prompt version bump (needs ANTHROPIC_API_KEY in .env):

    uv run pytest -m live_llm tests/test_gold_cassettes.py
"""

from __future__ import annotations

import shutil

import pytest
from test_mapping_cassettes import CASSETTES as L4
from test_mapping_cassettes import L2, REPO_ROOT, _designed, _service

from dma.config import Secrets, load_config
from dma.service.agent_spec import package_findings
from dma.spec.gold_checks import gold_findings

CASSETTES = REPO_ROOT / "tests" / "cassettes" / "L3"


@pytest.mark.spark
def test_l3_replays_from_the_fixture_cassette(config_path):
    service = _service(config_path, "replay_only", Secrets(), [L2, CASSETTES, L4])
    mid = _designed(service)

    gold = service.design_gold(mid)

    assert 1 <= len(gold.gold) + len(gold.rejected_gold) <= 3
    questions = set(service.get_objective(mid).key_question_ids)
    cited = {q for t in gold.gold for q in t.serves_questions}
    assert cited <= questions and gold.gold, gold.rejected_gold
    unanswered = {q.question_id for q in gold.unanswered_questions}
    assert unanswered == questions - cited
    log = [r for r in service.workspace.read_llm_calls(mid) if r["stage"] == "L3"]
    assert log and all(r["source"] == "replayed" for r in log)

    spec = service.map_design(mid)
    assert spec.design.gold == gold.gold
    assert all(gold_findings(t, spec.design.entities) == [] for t in spec.design.gold)
    contract = service.get_contract(mid, spec.source.contract_id)
    assert package_findings(spec, contract.spark_schema) == []


@pytest.mark.live_llm
def test_record_the_l3_fixture_cassette(config_path):
    secrets = load_config(REPO_ROOT / "dma.yaml", env_file=REPO_ROOT / ".env").secrets
    if secrets.anthropic_api_key is None:
        pytest.skip("ANTHROPIC_API_KEY not set")
    service = _service(config_path, "prefer_cache", secrets, [L2])
    replayed = {p.stem for p in L2.glob("*.json")}
    mid = _designed(service)

    service.design_gold(mid)

    shutil.rmtree(CASSETTES, ignore_errors=True)
    CASSETTES.mkdir(parents=True)
    for key, _ in service.workspace.llm_cache.entries():
        if key not in replayed:
            shutil.copy(service.workspace.llm_cache.path(key), CASSETTES / f"{key}.json")
    assert any(CASSETTES.glob("*.json"))
