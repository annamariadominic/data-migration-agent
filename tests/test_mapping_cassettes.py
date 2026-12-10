"""L4 mapping replayed from cassettes recorded on the fixture (T18, ADR-0014).

The spark test registers `yelp_like_50.jsonl`, replays the L2 design from
`tests/cassettes/L2/`, runs the real design data checks (the fixture's planted duplicate keys
fail them, so the test proceeds with a recorded reason) and maps the design in `replay_only`
mode from `tests/cassettes/L4/`: no API key, no network. Mapping again replays the same calls,
and the spec is the same byte for byte but for its version.

Mapping also gathers evidence: the real mapping sample_execute runs on the validation sample,
and L5 replays from `tests/cassettes/L5/`.

To re-record after a prompt version bump (needs ANTHROPIC_API_KEY and OPENAI_API_KEY in .env;
L2 and L4 replay from their cassettes, so only calls with no cassette go live: after a
verifier change, L5 alone):

    uv run pytest -m live_llm tests/test_mapping_cassettes.py
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from dma.config import Secrets, Settings, load_config
from dma.service import Service
from dma.service.agent_spec import package_findings
from dma.spec.objective import ObjectiveDraft

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE = REPO_ROOT / "examples" / "fixtures" / "yelp_like_50.jsonl"
L2 = REPO_ROOT / "tests" / "cassettes" / "L2"
CASSETTES = REPO_ROOT / "tests" / "cassettes" / "L4"
L5 = REPO_ROOT / "tests" / "cassettes" / "L5"
OBJECTIVE = ObjectiveDraft(  # the objective the L2 cassette was recorded for
    statement="Compare ratings and openness of businesses across cities and categories.",
    inferred=False,
    key_questions=(
        "Which cities have the highest average rating?",
        "How many open businesses are there per category?",
        "How are price ranges distributed by city?",
    ),
)
REASON = "the fixture plants duplicate keys on purpose"


def _service(config_path: Path, mode: str, secrets: Secrets, cassettes: list[Path]) -> Service:
    config = load_config(config_path, env_file=None).config
    service = Service(
        Settings(config=config.model_copy(update={"cache_mode": mode}), secrets=secrets)
    )
    service.workspace.llm_cache.root.mkdir(parents=True, exist_ok=True)
    for folder in cassettes:
        for cassette in sorted(folder.glob("*.json")):
            shutil.copy(cassette, service.workspace.llm_cache.root / cassette.name)
    return service


def _designed(service: Service) -> str:
    """A migration on the fixture with the L2 cassette's design, checked against the data and,
    when the checks fail, overridden with a recorded reason."""
    migration = service.create_migration("mapping cassettes")
    mid = migration.migration_id
    service.register_files(mid, [FIXTURE], copy=True)
    service.confirm_objective(mid, OBJECTIVE)
    service.design_silver(mid)
    checks = service.check_design(mid)
    if checks.status == "failed":
        service.override_design(mid, 1, reason=REASON, who="cassette test")
    return mid


@pytest.mark.spark
def test_l4_replays_from_the_fixture_cassette(config_path):
    service = _service(config_path, "replay_only", Secrets(), [L2, CASSETTES, L5])
    mid = _designed(service)

    spec = service.map_design(mid)

    assert spec.origin == "agent" and spec.status == "draft"
    targets = {m.target for m in spec.mappings}
    columns = {f"{e.name}.{c.name}" for e in spec.design.entities for c in e.columns}
    assert targets == columns  # every column mapped, unsupported or blocked
    assert all(m.design_version == 1 for m in spec.mappings)
    contract = service.get_contract(mid, spec.source.contract_id)
    assert package_findings(spec, contract.spark_schema) == []
    log = service.workspace.read_llm_calls(mid)
    l4 = [r for r in log if r["stage"] == "L4"]
    assert len(l4) >= len(spec.design.entities)
    assert all(r["source"] == "replayed" and r["cost_usd"] == 0 for r in log)
    l5 = [r for r in log if r["stage"] == "L5"]
    assert len(l5) == len(spec.design.entities)
    runnable = [m for m in spec.mappings if m.review.status != "blocked" and not m.unsupported]
    for mapping in runnable:
        evidence = mapping.evidence
        assert evidence is not None and evidence.sample is not None, mapping.mapping_id
        assert evidence.sample.rows > 0 and evidence.pairs
        assert evidence.signals.transform.state != "not_assessed"
        assert evidence.signals.verifier.state != "not_assessed", evidence.signals.verifier
    assessed = [m for m in runnable if m.evidence and m.evidence.signals.signature.level]
    assert assessed  # the fixture has domains L2 declared (stars 1-5, latitude, ...)

    again = service.map_design(mid)
    expected = spec.model_copy(update={"spec_version": 2, "parent_version": 1})
    assert again.to_json() == expected.to_json()


@pytest.mark.live_llm
def test_record_the_l4_fixture_cassette(config_path):
    """Records what is not already a cassette: L2 and L4 replay from theirs, so a change to
    the verifier re-records L5 alone and leaves L4's answers as they were. A new L4 answer
    (its prompt or inputs changed) is added to the L4 folder."""
    secrets = load_config(REPO_ROOT / "dma.yaml", env_file=REPO_ROOT / ".env").secrets
    if secrets.anthropic_api_key is None or secrets.openai_api_key is None:
        pytest.skip("ANTHROPIC_API_KEY or OPENAI_API_KEY not set")
    service = _service(config_path, "prefer_cache", secrets, [L2, CASSETTES])
    replayed = {p.stem for folder in (L2, CASSETTES) for p in folder.glob("*.json")}
    mid = _designed(service)

    service.map_design(mid)

    shutil.rmtree(L5, ignore_errors=True)
    L5.mkdir(parents=True)
    for key, entry in service.workspace.llm_cache.entries():
        if key not in replayed:
            stage = L5 if entry["identity"]["prompt"]["name"] == "verification" else CASSETTES
            shutil.copy(service.workspace.llm_cache.path(key), stage / f"{key}.json")
    assert any(CASSETTES.glob("*.json")) and any(L5.glob("*.json"))
