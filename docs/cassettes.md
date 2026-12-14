# LLM cache entries and cassettes

Every successful live LLM call writes one cache entry, `<cache_key>.json`. The workspace keeps them in
`workspace/llm_cache/`, the only folder shared across migrations. A **cassette** is the same
file, committed or kept in `data_dir`, so a stage can be replayed with `cache_mode:
replay_only` and no API key (ADR-0014, ADR-0016).

- Fixture-derived cassettes are committed under `tests/cassettes/<stage or test>/`.
- Cassettes from real source data (they hold profile values and sample pairs) live in
  `data_dir`, never in git.

## Committed cassettes

| Folder | Recorded from | Replayed by | Re-record |
| --- | --- | --- | --- |
| `tests/cassettes/L1/` | L1 objective framing on `examples/fixtures/yelp_like_50.jsonl`: one framing of a fixed objective text, one three-candidate framing | `tests/test_objective_cassettes.py` (spark tier) | `uv run pytest -m live_llm tests/test_objective_cassettes.py` |
| `tests/cassettes/L2/` | L2 silver design (prompt `design/v4`, with domain facets and the profile's scalar encoding, profiler v2) on the same fixture, for a fixed objective written by hand, with the L2 settings in `dma.yaml` (Anthropic) | `tests/test_design_cassettes.py` (spark tier) | `uv run pytest -m live_llm tests/test_design_cassettes.py` |
| `tests/cassettes/L3/` | L3 gold design of the L2 cassette's design on the same fixture, after its data checks were overridden, with the L3 settings in `dma.yaml` (Anthropic) | `tests/test_gold_cassettes.py` (spark tier) | `uv run pytest -m live_llm tests/test_gold_cassettes.py` |
| `tests/cassettes/L4/` | L4 mapping (prompt `mapping/v2`) of the L2 cassette's design on the same fixture, after its data checks were overridden (the fixture plants duplicate keys), with the L4 settings in `dma.yaml` (Anthropic) | `tests/test_mapping_cassettes.py` (spark tier) | `uv run pytest -m live_llm tests/test_mapping_cassettes.py` |
| `tests/cassettes/L5/` | L5 verification of the L4 cassette's mappings, from the pairs the real mapping sample execution draws on the fixture, with the L5 settings in `dma.yaml` (OpenAI) | `tests/test_mapping_cassettes.py` (spark tier) | `uv run pytest -m live_llm tests/test_mapping_cassettes.py` (L2 and L4 replay from their cassettes; only calls without one go live) |

The L1 cassettes are recorded with OpenAI (`CASSETTE_L1` in that test), not the Anthropic
model `dma.yaml` configures for L1, because the provider is part of the cache key and the
recording needs whichever key is available. The replay test uses the same L1 settings.
Re-record after changing or bumping a prompt: editing a version in place fails the guard below,
and a bumped version leaves the old cassettes valid but makes the replay test miss the cache.

Validation-repair paths are tested with the scripted fake transport (`dma.llm.ScriptedTransport`)
rather than cassettes: a cassette holds what a model answered once, and a repair test needs a
chosen wrong answer.

## Cache key

`cache_key` is the sha256 of the canonical JSON (sorted keys, no spaces) of `identity`:

| Field | Meaning |
| --- | --- |
| `provider`, `model` | The stage's configured provider and requested model id |
| `prompt.name`, `prompt.version` | The prompt file `src/dma/llm/prompts/<name>/v<version>.md` |
| `output.name`, `output.version` | The output model's class name and its `schema_version` |
| `output.schema_sha256` | sha256 of the output model's JSON schema |
| `settings` | `temperature` and `max_tokens` from the stage config (null = provider default) |
| `input_artifact_ids` | The ids of the artifacts the call was built from, sorted |
| `rendered_prompt_sha256` | sha256 of the prompt as rendered with its variables (so an in-place prompt edit misses the cache) |

## Entry format (`format: 1`)

```json
{
  "format": 1,
  "key": "<64 hex>",
  "identity": { "...": "the table above" },
  "prompt_sha256": "<sha256 of the prompt file text when recorded>",
  "resolved_model": "<model id the provider reported>",
  "output": { "...": "the output model as JSON" },
  "input_tokens": 1234,
  "output_tokens": 567,
  "cost_usd": 0.0123,
  "latency_ms": 4210.5,
  "recorded_at": "2026-12-09T10:00:00+00:00"
}
```

`cost_usd` is null when the model has no price in `dma.yaml`: cost is then unknown, never
estimated.

## Guards

- `tests/test_llm_prompts.py` fails when a cassette's `prompt_sha256` no longer matches its
  prompt file: a prompt was edited without a version bump. Add `v<N+1>.md` and re-record.
- Prompts render with no file access, so they cannot read the evaluation suite; a test also
  checks that no prompt file mentions it.

## Call log

Each call, live or replayed, succeeded or failed, appends one ASCII JSON line to
`workspace/migrations/<migration_id>/llm_calls.jsonl` with the stage, `source` (`live` or
`replayed`), cache key, provider, requested and resolved model, prompt name and version,
output model and version, settings, input artifact ids, tokens, cost and latency. A replay
logs `cost_usd: 0` with the recorded `original_cost_usd` and `original_latency_ms`.

Failures carry an `error` (exception type and message):

- a live call that fails (transport error after retries, or an invalid answer) has unknown
  model, tokens and cost, and caches nothing;
- a `replay_only` cache miss is logged as `replayed` with everything unknown;
- a cached answer that no longer validates is logged as `replayed` with its entry's values.

A crash mid-append can leave a half line; the next append starts a fresh line and the reader
skips the half line.

Calls run in parallel append in the order they finish, so the log's line order can differ
between runs; results returned to the stage are always in input order.

**L5 re-recorded for `verification/v2` (#21 review).** The verifier prompt now carries each mapping's ordered source paths and the table's grain and row source, and its pairs come from the weighted draw over every value group; both change L5's cache identity, so only `tests/cassettes/L5/` was recorded again. L2, L3 and L4 cassettes are unchanged: the recorder replays L2 and L4 from theirs.

**Recording order.** `test_record_the_l2_fixture_cassette` always calls L2 live and rewrites its
answer under the same key, and L3 and L4 key on that design: running it alone leaves the L3
and L4 cassettes unreachable. After it, record L3 and L4 too, in one run:
`uv run pytest -m live_llm tests/test_design_cassettes.py tests/test_gold_cassettes.py tests/test_mapping_cassettes.py`.
The L4 recorder adds new entries and never removes old ones: delete those the replay no
longer asks for. A run without `-m` includes the live recorders.
