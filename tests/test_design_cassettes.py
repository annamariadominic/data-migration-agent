"""L2 silver design replayed from a cassette recorded on the fixture (T16, ADR-0014).

The spark test registers `yelp_like_50.jsonl` (real contract inference), confirms a fixed
objective written by hand and designs silver in `replay_only` mode from `tests/cassettes/L2/`:
no API key, no network. The batch id, profile and rendered prompt are deterministic, so the
cache key matches, and the replayed design is the recorded one byte for byte.

To re-record after a prompt version bump (needs ANTHROPIC_API_KEY in .env; L2 runs with the
settings in dma.yaml):

    uv run pytest -m live_llm tests/test_design_cassettes.py
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from dma.config import Secrets, Settings, load_config
from dma.service import Service
from dma.spec.design_checks import design_findings
from dma.spec.objective import ObjectiveDraft

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE = REPO_ROOT / "examples" / "fixtures" / "yelp_like_50.jsonl"
CASSETTES = REPO_ROOT / "tests" / "cassettes" / "L2"
OBJECTIVE = ObjectiveDraft(
    statement="Compare ratings and openness of businesses across cities and categories.",
    inferred=False,
    key_questions=(
        "Which cities have the highest average rating?",
        "How many open businesses are there per category?",
        "How are price ranges distributed by city?",
    ),
)


def _service(config_path: Path, mode: str, secrets: Secrets) -> Service:
    config = load_config(config_path, env_file=None).config
    return Service(Settings(config=config.model_copy(update={"cache_mode": mode}), secrets=secrets))


def _register(service: Service) -> str:
    migration = service.create_migration("design cassettes")
    service.register_files(migration.migration_id, [FIXTURE], copy=True)
    service.confirm_objective(migration.migration_id, OBJECTIVE)
    return migration.migration_id


@pytest.mark.spark
def test_l2_replays_from_the_fixture_cassette(config_path):
    service = _service(config_path, "replay_only", Secrets())
    service.workspace.llm_cache.root.mkdir(parents=True, exist_ok=True)
    for cassette in sorted(CASSETTES.glob("*.json")):
        shutil.copy(cassette, service.workspace.llm_cache.root / cassette.name)
    mid = _register(service)

    record = service.design_silver(mid)

    assert record.generation.source == "replayed" and record.design_version == 1
    names = [e.name for e in record.design.entities]
    assert len(names) >= 2
    explodes = [e for e in record.design.entities if e.row_source.kind == "explode"]
    assert explodes and all(e.foreign_keys for e in explodes)
    contract = service.get_contract(mid, record.generation.batch_id)
    assert design_findings(record.design, record.source_dispositions, contract.fields) == []
    log = service.workspace.read_llm_calls(mid)
    assert log and all(r["source"] == "replayed" and r["cost_usd"] == 0 for r in log)

    again = service.design_silver(mid)  # the same call: the same design, byte for byte
    assert again.design.model_copy(update={"design_version": 1}) == record.design
    assert again.source_dispositions == record.source_dispositions


@pytest.mark.live_llm
def test_record_the_l2_fixture_cassette(config_path):
    secrets = load_config(REPO_ROOT / "dma.yaml", env_file=REPO_ROOT / ".env").secrets
    if secrets.anthropic_api_key is None:
        pytest.skip("ANTHROPIC_API_KEY not set")
    service = _service(config_path, "live", secrets)
    mid = _register(service)

    service.design_silver(mid)

    shutil.rmtree(CASSETTES, ignore_errors=True)
    CASSETTES.mkdir(parents=True)
    for key, _ in service.workspace.llm_cache.entries():
        shutil.copy(service.workspace.llm_cache.path(key), CASSETTES / f"{key}.json")
    assert any(CASSETTES.glob("*.json"))
