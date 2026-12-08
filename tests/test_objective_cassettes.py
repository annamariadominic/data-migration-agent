"""L1 objective framing replayed from cassettes recorded on the fixture (T15, ADR-0014).

The spark test registers `yelp_like_50.jsonl` (real contract inference), profiles it and
frames the objective in `replay_only` mode from `tests/cassettes/L1/`: no API key, no network.
The batch id, profile and rendered prompts are deterministic, so the cache keys match.

To re-record after a prompt version bump (needs OPENAI_API_KEY in .env):

    uv run pytest -m live_llm tests/test_objective_cassettes.py

The cassettes are recorded with OpenAI (`CASSETTE_L1`), so the replay uses the same L1
settings; the provider is part of the cache key.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from dma.config import Secrets, Settings, StageLLM, load_config
from dma.service import Service

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE = REPO_ROOT / "examples" / "fixtures" / "yelp_like_50.jsonl"
CASSETTES = REPO_ROOT / "tests" / "cassettes" / "L1"
CASSETTE_L1 = StageLLM(provider="openai", model="gpt-6.2-sol", max_tokens=8000)
OBJECTIVE_TEXT = "Compare business ratings and how many are open across cities and categories."


def _service(config_path: Path, mode: str, secrets: Secrets) -> Service:
    config = load_config(config_path, env_file=None).config
    llm = dict(config.llm) | {"L1": CASSETTE_L1}
    config = config.model_copy(update={"llm": llm, "cache_mode": mode})
    return Service(Settings(config=config, secrets=secrets))


def _register(service: Service) -> tuple[str, str]:
    migration = service.create_migration("cassettes")
    batch = service.register_files(migration.migration_id, [FIXTURE], copy=True)
    return migration.migration_id, batch.batch_id


@pytest.mark.spark
def test_l1_replays_from_the_fixture_cassettes(config_path):
    service = _service(config_path, "replay_only", Secrets())
    for cassette in sorted(CASSETTES.glob("*.json")):
        service.workspace.llm_cache.root.mkdir(parents=True, exist_ok=True)
        shutil.copy(cassette, service.workspace.llm_cache.root / cassette.name)
    mid, bid = _register(service)
    paths = {f.path for f in service.get_contract(mid, bid).fields}

    (framed,) = service.frame_objective(mid, bid, OBJECTIVE_TEXT)
    candidates = service.frame_objective(mid, bid, None)

    assert framed.framing is not None and framed.framing.source == "replayed"
    assert not framed.inferred and 3 <= len(framed.key_questions) <= 7
    assert {str(f.path) for f in framed.critical_fields} <= paths
    assert len(candidates) == 3 and all(c.inferred and c.assumptions for c in candidates)
    assert len({c.statement for c in candidates}) == 3
    objective = service.confirm_objective(mid, candidates[1])
    assert objective.objective_version == 1 and objective.key_question_ids[0] == "q-001"
    log = service.workspace.read_llm_calls(mid)
    assert log and all(r["source"] == "replayed" and r["cost_usd"] == 0 for r in log)


@pytest.mark.live_llm
def test_record_the_l1_fixture_cassettes(config_path):
    secrets = load_config(REPO_ROOT / "dma.yaml", env_file=REPO_ROOT / ".env").secrets
    if secrets.openai_api_key is None:
        pytest.skip("OPENAI_API_KEY not set")
    service = _service(config_path, "live", secrets)
    mid, bid = _register(service)

    service.frame_objective(mid, bid, OBJECTIVE_TEXT)
    service.frame_objective(mid, bid, None)

    shutil.rmtree(CASSETTES, ignore_errors=True)
    CASSETTES.mkdir(parents=True)
    for key, _ in service.workspace.llm_cache.entries():
        shutil.copy(service.workspace.llm_cache.path(key), CASSETTES / f"{key}.json")
    assert any(CASSETTES.glob("*.json"))
