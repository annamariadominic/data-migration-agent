"""The single LLM call path (ADR-0016), driven through a scripted fake transport."""

import datetime
import threading
import time

import pytest

from dma.config import Config, Price, StageLLM
from dma.llm import (
    CacheMiss,
    LLMCache,
    LLMClient,
    LLMOutput,
    LLMOutputInvalid,
    PromptStore,
    ScriptedTransport,
    parallel_map,
)
from dma.workspace import Workspace

MIGRATION = "orders-abc123"


class Capital(LLMOutput):
    schema_version = 1
    city: str


class CapitalV2(LLMOutput):
    schema_version = 2
    city: str


@pytest.fixture
def prompts(tmp_path):
    root = tmp_path / "prompts"
    (root / "capital").mkdir(parents=True)
    (root / "capital" / "v1.md").write_text("Capital of {{ country }}?\n")
    (root / "capital" / "v2.md").write_text("What is the capital of {{ country }}?\n")
    return PromptStore(root)


@pytest.fixture
def workspace(tmp_path):
    return Workspace(tmp_path / "ws")


def make_config(tmp_path, **overrides):
    stages = {
        s: StageLLM(provider="anthropic", model="claude-sonnet-5-5", max_tokens=1000)
        for s in ("L1", "L2", "L3", "L4")
    }
    stages["L5"] = StageLLM(provider="openai", model="gpt-6.2-sol", temperature=0.0)
    values = {
        "workspace": tmp_path / "ws",
        "data_dir": tmp_path / "data",
        "llm": stages,
        "prices": {"claude-sonnet-5-5": Price(input_per_mtok=3.0, output_per_mtok=15.0)},
        "scoring": _SCORING,
        "design_checks": {
            "pk_unique_min_with_dedup": 0.99,
            "fk_containment_min": 0.99,
            "type_contradiction_max": 0.5,
        },
    }
    values.update(overrides)
    return Config.model_validate(values)


_SCORING = {
    "points": {
        "verifier": {"agree": 40, "uncertain": 15, "disagree": 0},
        "signature": {"consistent": 20, "partly": 10, "contradicts": 0},
        "competitors": {"none": 15, "one": 5, "several": 0},
        "proposer": {"high": 15, "medium": 8, "low": 0},
        "transform": {"strong": 10, "partial": 5, "poor": 0},
    },
    "provisional_accept_min_score": 75,
    "signature_min_outputs": 30,
    "signature_consistent_min": 0.98,
    "signature_contradicts_below": 0.8,
    "competitor_cap": 30,
    "transform_strong_min": 0.98,
    "transform_partial_min": 0.9,
    "lossy_nulls_introduced_max": 0.05,
    "l5_pairs_per_mapping": 20,
    "l5_max_failure_pairs": 5,
    "l5_max_edge_pairs": 5,
}


def make_client(tmp_path, workspace, prompts, *, mode="prefer_cache", script=None, **config):
    fake = ScriptedTransport(script or [{"city": "Paris"}] * 5, resolved_model="claude-x-dated")
    client = LLMClient(
        make_config(tmp_path, cache_mode=mode, **config),
        workspace=workspace,
        migration_id=MIGRATION,
        transports={"anthropic": fake, "openai": fake},
        prompts=prompts,
    )
    return client, fake


def call(client, **overrides):
    args = {
        "stage": "L1",
        "prompt": "capital/v1",
        "variables": {"country": "France"},
        "output_model": Capital,
        "input_artifact_ids": ["profile:b", "batch:a"],
    }
    args.update(overrides)
    return client.call(**args)


@pytest.mark.unit
def test_a_live_call_renders_the_prompt_and_uses_the_stage_settings(tmp_path, workspace, prompts):
    client, fake = make_client(tmp_path, workspace, prompts)

    result = call(client)

    assert result.output == Capital(city="Paris")
    assert result.source == "live"
    (request,) = fake.requests
    assert request.prompt == "Capital of France?\n"
    assert (request.model, request.max_tokens, request.temperature) == (
        "claude-sonnet-5-5",
        1000,
        None,
    )
    assert request.output_model is Capital


@pytest.mark.unit
def test_a_stage_on_another_provider_uses_that_providers_transport(tmp_path, workspace, prompts):
    anthropic = ScriptedTransport([{"city": "A"}])
    openai = ScriptedTransport([{"city": "O"}])
    client = LLMClient(
        make_config(tmp_path),
        workspace=workspace,
        migration_id=MIGRATION,
        transports={"anthropic": anthropic, "openai": openai},
        prompts=prompts,
    )

    assert call(client, stage="L5").output.city == "O"
    assert openai.requests[0].model == "gpt-6.2-sol"
    assert openai.requests[0].temperature == 0.0
    assert anthropic.requests == []


@pytest.mark.unit
def test_prefer_cache_replays_an_identical_call_without_the_provider(tmp_path, workspace, prompts):
    client, fake = make_client(tmp_path, workspace, prompts)

    first = call(client)
    second = call(client, input_artifact_ids=["batch:a", "profile:b"])  # order does not matter

    assert len(fake.requests) == 1
    assert second.source == "replayed"
    assert second.output == first.output
    assert second.cache_key == first.cache_key


@pytest.mark.unit
@pytest.mark.parametrize(
    "change",
    [
        {"prompt": "capital/v2"},
        {"output_model": CapitalV2},
        {"variables": {"country": "Spain"}},
        {"input_artifact_ids": ["batch:a"]},
        {"stage": "L5"},
    ],
    ids=["prompt version", "output version", "variables", "input artifacts", "provider+model"],
)
def test_each_part_of_the_identity_changes_the_cache_key(tmp_path, workspace, prompts, change):
    client, fake = make_client(tmp_path, workspace, prompts)

    first = call(client)
    second = call(client, **change)

    assert second.cache_key != first.cache_key
    assert second.source == "live"
    assert len(fake.requests) == 2


@pytest.mark.unit
def test_stage_settings_are_part_of_the_cache_key(tmp_path, workspace, prompts):
    client, _ = make_client(tmp_path, workspace, prompts)
    hotter, _ = make_client(
        tmp_path,
        workspace,
        prompts,
        llm={
            s: StageLLM(provider="anthropic", model="claude-sonnet-5-5", temperature=0.7)
            for s in ("L1", "L2", "L3", "L4", "L5")
        },
    )

    assert call(hotter).cache_key != call(client).cache_key


@pytest.mark.unit
def test_the_output_json_schema_is_part_of_the_cache_key(tmp_path, workspace, prompts):
    class Wider(LLMOutput):  # same name and version as Capital, different schema
        schema_version = 1
        city: str
        country: str = ""

    Wider.__name__ = "Capital"
    client, _ = make_client(tmp_path, workspace, prompts, script=[{"city": "P"}] * 2)

    assert call(client, output_model=Wider).cache_key != call(client).cache_key


@pytest.mark.unit
def test_live_mode_always_calls_the_provider_and_refreshes_the_cache(tmp_path, workspace, prompts):
    client, fake = make_client(
        tmp_path, workspace, prompts, mode="live", script=[{"city": "Old"}, {"city": "New"}]
    )
    call(client)
    second = call(client)

    replay, _ = make_client(tmp_path, workspace, prompts, mode="replay_only")
    assert second.source == "live"
    assert len(fake.requests) == 2
    assert call(replay).output.city == "New"


@pytest.mark.unit
def test_replay_only_refuses_a_cache_miss_and_never_calls_the_provider(
    tmp_path, workspace, prompts
):
    client, fake = make_client(tmp_path, workspace, prompts, mode="replay_only")

    with pytest.raises(CacheMiss, match="capital/v1"):
        call(client)
    assert fake.requests == []


@pytest.mark.unit
def test_a_cassette_folder_can_stand_in_for_the_workspace_cache(tmp_path, workspace, prompts):
    recorder, _ = make_client(tmp_path, workspace, prompts)
    key = call(recorder).cache_key
    cassettes = LLMCache(tmp_path / "cassettes")
    cassettes.write(key, workspace.llm_cache.read(key))

    fake = ScriptedTransport([])
    replayer = LLMClient(
        make_config(tmp_path, cache_mode="replay_only"),
        workspace=Workspace(tmp_path / "other"),
        migration_id=MIGRATION,
        transports={"anthropic": fake},
        prompts=prompts,
        cache=cassettes,
    )

    assert call(replayer).output == Capital(city="Paris")


@pytest.mark.unit
def test_every_call_is_appended_to_the_migrations_call_log(tmp_path, workspace, prompts):
    client, _ = make_client(tmp_path, workspace, prompts, script=[{"city": "Paris"}])
    client.clock = iter([10.0, 10.25, 20.0, 20.001]).__next__
    call(client)
    call(client)

    live, replayed = workspace.read_llm_calls(MIGRATION)

    assert live["source"] == "live"
    assert live["stage"] == "L1"
    assert live["provider"] == "anthropic"
    assert live["requested_model"] == "claude-sonnet-5-5"
    assert live["resolved_model"] == "claude-x-dated"
    assert (live["prompt_name"], live["prompt_version"]) == ("capital", 1)
    assert (live["output_model"], live["output_version"]) == ("Capital", 1)
    assert live["settings"] == {"temperature": None, "max_tokens": 1000}
    assert live["input_artifact_ids"] == ["batch:a", "profile:b"]
    assert (live["input_tokens"], live["output_tokens"]) == (100, 20)
    # 100 * 3 / 1e6 + 20 * 15 / 1e6
    assert live["cost_usd"] == pytest.approx(0.0006)
    assert live["latency_ms"] == pytest.approx(250)

    assert replayed["source"] == "replayed"
    assert replayed["cache_key"] == live["cache_key"]
    assert replayed["cost_usd"] == 0
    assert replayed["original_cost_usd"] == pytest.approx(0.0006)
    assert replayed["original_latency_ms"] == pytest.approx(250)
    assert replayed["latency_ms"] == pytest.approx(1)
    assert replayed["resolved_model"] == "claude-x-dated"
    assert (replayed["input_tokens"], replayed["output_tokens"]) == (100, 20)


@pytest.mark.unit
def test_cost_is_unknown_when_the_model_has_no_price(tmp_path, workspace, prompts):
    client, _ = make_client(tmp_path, workspace, prompts)
    call(client, stage="L5")

    (record,) = workspace.read_llm_calls(MIGRATION)

    assert record["cost_usd"] is None


@pytest.mark.unit
def test_a_missing_template_variable_fails_before_any_call(tmp_path, workspace, prompts):
    client, fake = make_client(tmp_path, workspace, prompts)

    with pytest.raises(ValueError, match="country"):
        call(client, variables={})
    assert fake.requests == []


@pytest.mark.unit
def test_an_unknown_prompt_is_refused(tmp_path, workspace, prompts):
    client, _ = make_client(tmp_path, workspace, prompts)

    with pytest.raises(FileNotFoundError, match="capital/v9"):
        call(client, prompt="capital/v9")


@pytest.mark.unit
def test_parallel_map_keeps_input_order_and_the_worker_limit():
    running, peak, lock = 0, 0, threading.Lock()

    def work(n):
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.01 * (5 - n % 5))  # later items finish first
        with lock:
            running -= 1
        return n * n

    assert parallel_map(work, range(10), max_parallel=3) == [n * n for n in range(10)]
    assert peak <= 3


@pytest.mark.unit
def test_parallel_calls_replay_in_input_order(tmp_path, workspace, prompts):
    countries = ["France", "Spain", "Italy", "Peru", "Chad"]
    script = {f"Capital of {c}?\n": {"city": c.upper()} for c in countries}
    client, _ = make_client(tmp_path, workspace, prompts, script=script)

    results = client.parallel_map(lambda c: call(client, variables={"country": c}), countries)

    assert [r.output.city for r in results] == [c.upper() for c in countries]
    assert len(workspace.read_llm_calls(MIGRATION)) == 5


@pytest.mark.unit
def test_a_prompt_edited_in_place_misses_the_cache_instead_of_replaying(
    tmp_path, workspace, prompts
):
    client, fake = make_client(tmp_path, workspace, prompts)
    call(client)
    (prompts.root / "capital" / "v1.md").write_text("Name the capital of {{ country }}.\n")

    assert call(client).source == "live"
    assert len(fake.requests) == 2


@pytest.mark.unit
def test_variables_need_only_render_not_encode_as_json(tmp_path, workspace, prompts):
    client, _ = make_client(tmp_path, workspace, prompts)

    result = call(client, variables={"country": datetime.date(2026, 1, 1)})

    assert result.source == "live"


@pytest.mark.unit
def test_a_cached_output_that_no_longer_validates_is_an_invalid_output(
    tmp_path, workspace, prompts
):
    client, _ = make_client(tmp_path, workspace, prompts)
    key = call(client).cache_key
    entry = workspace.llm_cache.read(key)
    workspace.llm_cache.write(key, {**entry, "output": {"town": "Paris"}})

    with pytest.raises(LLMOutputInvalid):
        call(client)


@pytest.mark.unit
def test_a_failed_live_call_is_logged_with_its_error(tmp_path, workspace, prompts):
    client, _ = make_client(tmp_path, workspace, prompts, script=[RuntimeError("network down")])

    with pytest.raises(RuntimeError):
        call(client)

    (record,) = workspace.read_llm_calls(MIGRATION)
    assert record["source"] == "live"
    assert "network down" in record["error"]
    assert record["cost_usd"] is None
    assert workspace.llm_cache.read(record["cache_key"]) is None


@pytest.mark.unit
def test_the_call_log_reader_skips_a_half_written_last_line(tmp_path, workspace, prompts):
    client, _ = make_client(tmp_path, workspace, prompts)
    call(client)
    log = workspace.migration_dir(MIGRATION) / "llm_calls.jsonl"
    log.write_text(log.read_text() + '{"stage": "L1", "sou')

    assert len(workspace.read_llm_calls(MIGRATION)) == 1


@pytest.mark.unit
def test_a_call_after_a_crashed_append_starts_a_fresh_line(tmp_path, workspace, prompts):
    client, _ = make_client(tmp_path, workspace, prompts)
    call(client)
    log = workspace.migration_dir(MIGRATION) / "llm_calls.jsonl"
    log.write_bytes(log.read_bytes() + b'{"stage": "L1", "city": "S\xc3')  # cut mid-character

    call(client)

    assert [r["source"] for r in workspace.read_llm_calls(MIGRATION)] == ["live", "replayed"]


@pytest.mark.unit
def test_the_call_log_is_written_as_ascii(tmp_path, workspace, prompts):
    client, _ = make_client(tmp_path, workspace, prompts)

    call(client, input_artifact_ids=["batch:café"])

    log = workspace.migration_dir(MIGRATION) / "llm_calls.jsonl"
    assert log.read_bytes().isascii()
    assert workspace.read_llm_calls(MIGRATION)[0]["input_artifact_ids"] == ["batch:café"]


@pytest.mark.unit
def test_a_replay_only_cache_miss_is_logged(tmp_path, workspace, prompts):
    client, _ = make_client(tmp_path, workspace, prompts, mode="replay_only")

    with pytest.raises(CacheMiss):
        call(client)

    (record,) = workspace.read_llm_calls(MIGRATION)
    assert record["source"] == "replayed"
    assert record["error"].startswith("CacheMiss")


@pytest.mark.unit
def test_an_invalid_cached_answer_is_logged(tmp_path, workspace, prompts):
    client, _ = make_client(tmp_path, workspace, prompts)
    key = call(client).cache_key
    workspace.llm_cache.write(key, {**workspace.llm_cache.read(key), "output": {"town": "P"}})

    with pytest.raises(LLMOutputInvalid):
        call(client)

    _, failed = workspace.read_llm_calls(MIGRATION)
    assert failed["source"] == "replayed"
    assert failed["error"].startswith("LLMOutputInvalid")


class CapitalPlain(LLMOutput):
    """A simpler form of Capital, as a stage's fallback model."""

    schema_version = 1
    name: str


def fallback(client):
    return client.call_with_fallback(
        "L1", "capital/v1", {"country": "France"}, Capital, CapitalPlain, ["batch:a"]
    )


@pytest.mark.unit
def test_a_refused_schema_falls_back_and_the_provider_is_remembered(tmp_path, workspace, prompts):
    from dma.llm import SchemaUnsupported

    script = [SchemaUnsupported("refused"), {"name": "Paris"}, {"name": "Lyon"}]
    client, fake = make_client(tmp_path, workspace, prompts, mode="live", script=script)

    first = fallback(client)
    second = fallback(client)

    assert first.output == CapitalPlain(name="Paris") and second.output.name == "Lyon"
    assert [r.output_model for r in fake.requests] == [Capital, CapitalPlain, CapitalPlain]
    log = workspace.read_llm_calls(MIGRATION)
    assert log[0]["error"].startswith("SchemaUnsupported") and "error" not in log[1]


@pytest.mark.unit
def test_an_accepted_schema_never_falls_back(tmp_path, workspace, prompts):
    client, fake = make_client(tmp_path, workspace, prompts, script=[{"city": "Paris"}])
    assert fallback(client).output == Capital(city="Paris")
    assert [r.output_model for r in fake.requests] == [Capital]


@pytest.mark.unit
def test_a_replay_finds_the_fallback_answer(tmp_path, workspace, prompts):
    from dma.llm import SchemaUnsupported

    script = [SchemaUnsupported("refused"), {"name": "Paris"}]
    client, _ = make_client(tmp_path, workspace, prompts, script=script)
    fallback(client)
    replay, fake = make_client(tmp_path, workspace, prompts, mode="replay_only", script=[])

    result = fallback(replay)

    assert result.output == CapitalPlain(name="Paris") and result.source == "replayed"
    assert fake.requests == []


@pytest.mark.unit
def test_other_errors_do_not_fall_back(tmp_path, workspace, prompts):
    from dma.llm import CacheMiss

    client, fake = make_client(tmp_path, workspace, prompts, mode="replay_only", script=[])
    with pytest.raises(CacheMiss):
        fallback(client)
    assert fake.requests == []


@pytest.mark.unit
def test_an_answer_that_does_not_validate_is_asked_again_in_the_fallback_form(
    tmp_path, workspace, prompts
):
    from dma.llm import LLMOutputInvalid

    script = [LLMOutputInvalid("empty mapping"), {"name": "Paris"}, {"city": "Lyon"}]
    client, fake = make_client(tmp_path, workspace, prompts, mode="live", script=script)

    first = fallback(client)
    second = client.call_with_fallback(
        "L1", "capital/v1", {"country": "Spain"}, Capital, CapitalPlain, ["batch:a"]
    )

    assert first.output == CapitalPlain(name="Paris")
    assert second.output == Capital(city="Lyon")  # only that call fell back
    assert [r.output_model for r in fake.requests] == [Capital, CapitalPlain, Capital]
    replay, again = make_client(tmp_path, workspace, prompts, mode="replay_only", script=[])
    assert fallback(replay).output == CapitalPlain(name="Paris") and again.requests == []


def _corrupt_first_form(client, workspace, country):
    """Cache an invalid first-form answer beside the valid fallback answer for `country`."""
    variables = {"country": country}
    typed = client._identity("L1", "capital/v1", variables, Capital, ["batch:a"])[1]
    plain = client._identity("L1", "capital/v1", variables, CapitalPlain, ["batch:a"])[1]
    entry = workspace.llm_cache.read(plain)
    workspace.llm_cache.write(typed, {**entry, "key": typed, "output": {"town": "?"}})


@pytest.mark.unit
@pytest.mark.parametrize("mode", ["replay_only", "prefer_cache"])
def test_a_cached_first_form_that_no_longer_validates_falls_back_to_the_cached_second(
    tmp_path, workspace, prompts, mode
):
    from dma.llm import SchemaUnsupported

    client, _ = make_client(
        tmp_path, workspace, prompts, script=[SchemaUnsupported("refused"), {"name": "Paris"}]
    )
    fallback(client)
    _corrupt_first_form(client, workspace, "France")
    replay, fake = make_client(tmp_path, workspace, prompts, mode=mode, script=[])

    result = fallback(replay)

    assert result.output == CapitalPlain(name="Paris") and result.source == "replayed"
    assert fake.requests == []
    errors = [r for r in workspace.read_llm_calls(MIGRATION) if "error" in r]
    assert errors[-1]["error"].startswith("LLMOutputInvalid")


@pytest.mark.unit
def test_parallel_fallback_calls_replay_the_same_forms_in_input_order(tmp_path, workspace, prompts):
    from dma.llm import SchemaUnsupported

    countries = ["France", "Spain", "Italy", "Peru"]
    script = [SchemaUnsupported("refused")] + [{"name": c.upper()} for c in countries]
    client, _ = make_client(tmp_path, workspace, prompts, mode="live", script=script)
    for c in countries:  # sequentially, so the script order is the prompt order
        client.call_with_fallback(
            "L1", "capital/v1", {"country": c}, Capital, CapitalPlain, ["batch:a"]
        )
    _corrupt_first_form(client, workspace, "Spain")

    def replayed():
        replay, fake = make_client(tmp_path, workspace, prompts, mode="replay_only", script=[])
        results = replay.parallel_map(
            lambda c: replay.call_with_fallback(
                "L1", "capital/v1", {"country": c}, Capital, CapitalPlain, ["batch:a"]
            ),
            countries,
        )
        assert fake.requests == []
        return [(type(r.output).__name__, r.output.model_dump(), r.cache_key) for r in results]

    first = replayed()
    assert first == replayed()
    assert [o for _, o, _ in first] == [{"name": c.upper()} for c in countries]


class _ProviderLike(ScriptedTransport):
    """Stands in for an SDK transport: same `origin` attribute, no network."""

    origin = "provider"


@pytest.mark.unit
def test_every_answer_records_whether_a_provider_or_a_script_produced_it(
    tmp_path, workspace, prompts
):
    client, _ = make_client(tmp_path, workspace, prompts)
    scripted_live, scripted_replay = call(client), call(client)
    assert (scripted_live.record["origin"], scripted_replay.record["origin"]) == (
        "scripted",
        "scripted",
    )

    provider = _ProviderLike([{"city": "Rome"}])
    client = LLMClient(
        make_config(tmp_path, cache_mode="prefer_cache"),
        workspace=workspace,
        migration_id=MIGRATION,
        transports={"anthropic": provider, "openai": provider},
        prompts=prompts,
    )
    live = call(client, variables={"country": "Italy"})
    replayed = call(client, variables={"country": "Italy"})
    assert (live.source, live.record["origin"]) == ("live", "provider")
    assert (replayed.source, replayed.record["origin"]) == ("replayed", "provider")


@pytest.mark.unit
def test_a_cache_entry_written_before_origins_were_kept_replays_as_unrecorded(
    tmp_path, workspace, prompts
):
    client, _ = make_client(tmp_path, workspace, prompts)
    first = call(client)
    entry = workspace.llm_cache.read(first.cache_key)
    del entry["origin"]
    workspace.llm_cache.write(first.cache_key, entry)
    assert call(client).record["origin"] == "unrecorded"
