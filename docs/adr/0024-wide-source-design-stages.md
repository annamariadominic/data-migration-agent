# 0024. Wide sources: L2 designs, code completes dispositions, prompts see a budgeted digest

Proposed · 2026-12-13 · not implemented

**Context.** An end-to-end UI run on an unseen 100-record Open Food Facts JSONL file (2.1 MB) profiled cleanly (100 records, 0 parse errors, 3,356 contract paths) and then failed at L2. Evidence from the migration's `llm_calls.jsonl`, profile and contract:

| Stage | Attempt | Input tokens | Output tokens | Latency | Outcome |
| --- | --- | --- | --- | --- | --- |
| L1 | 1 | 223,676 | 1,937 | 14 s | rule findings, repaired |
| L1 | 2 | 223,855 | 2,353 | 15 s | accepted |
| L2 | 1 | not logged | not logged | 94 s | `json_invalid`: EOF in a string at char 15,803 (inside a column's `expected_domain`) |
| L2 | 2 | not logged | not logged | 88 s | EOF at char 22,973 (inside `source_dispositions`) |
| L2 | 3 | not logged | not logged | 101 s | EOF at char 5,288 (inside a column's `source_hints`) |

Measured on the profile:

- **The prompts are almost entirely profile.** `SampleProfile.summary()` is 413k characters, one line per path. Paths with backticks, dots and dashes tokenise at about 1.85 characters a token, so the summary alone is the ~224k tokens L1 saw. L2 sends the same summary plus a second list of all 2,746 leaves, so it was larger again. Yelp has 58 paths and L1 uses 8k tokens there: this source is 58 times wider.
- **Most of the width is structure that repeats.** Thirteen top-level subtrees hold 2,387 of the 2,746 leaves. Three map-like structs, whose keys are data (one child per nutrient name, each with the same `{unit, value, …}` shape), account for 1,057 paths alone. 858 leaves have at most 2 non-null values in 100 records, and 74 are all null. Array lines also repeat every element path (13k characters) that already has its own line.
- **Exhaustive dispositions cannot fit in any output budget.** L2 must name every leaf it does not hint at, one `{path, status, reason}` each. For 2,746 leaves that is about 134k output tokens, above Sonnet 5.5's 128k output ceiling. Raising `max_tokens` cannot fix this.
- **Thinking shares the output budget.** On `claude-sonnet-5-5`, leaving out `thinking` runs adaptive thinking at the default `high` effort, and thinking tokens count against `max_tokens`. With `max_tokens: 16000` and ~90–100 s per call (about a full 16k budget at typical output speed), the three answers stopped at 5k, 16k and 23k characters of JSON. That spread fits a variable thinking share using up the budget. It is the strongest hypothesis, but it is **not proven**: the transport never records `stop_reason` or usage on a failed parse. Attempt 2 had already finished its entities and was inside `source_dispositions`, which suggests the entities alone fit in under ~23k characters.
- **Failed calls are invisible.** `AnthropicTransport` uses `messages.parse(output_format=…)` (a deprecated parameter). When the SDK's own parse fails, the `Message` is lost, so the call log records tokens, cost and `stop_reason` as null, although the calls were billed (about 3 × 250k+ input tokens).
- **The repair loop repeats the failure.** On `LLMOutputInvalid` L2 resends the same prompt with a one-line finding and no previous answer, so a truncation is retried identically, at about 95 s each.
- **Completion already exists downstream.** `service.agent_spec.spec_dispositions` already fills every leaf no mapping reads with `unmapped`, deterministically, when the spec is assembled. L2's exhaustive bookkeeping duplicates work that code already does after L4.

Separately, schema inference took several minutes for 100 records. The likely cause is `infer_schema._paths_holding_a_value`, which builds one Spark aggregation with 3,356 expressions (with `transform` over arrays), and Catalyst analysis and codegen grow faster than linearly with that. This needs measuring and is out of scope here; see *Follow-ups*.

## Decision

Five changes, each usable alone, in this order.

### 1. Failed structured output is observable

- `AnthropicTransport` calls `messages.create` with `output_config={"format": {"type": "json_schema", …}}` (replacing the deprecated `output_format`) and validates the text itself, so it always holds the `Message`. Streaming with `get_final_message()` is used when `max_tokens` is large enough to risk the SDK's HTTP timeout.
- `LLMOutputInvalid` carries a `failure` record: `stop_reason`, `input_tokens`, `output_tokens`, `output_chars`, `resolved_model`, `request_id`. Two subclasses let callers branch without parsing messages:
  - `LLMOutputTruncated`: `stop_reason == "max_tokens"` (Anthropic) or `incomplete_details.reason == "max_output_tokens"` / `LengthFinishReasonError` (OpenAI).
  - `LLMRefused`: `stop_reason == "refusal"`, with `stop_details.category`.
  - Any other invalid answer stays a plain `LLMOutputInvalid` (for example a schema mismatch on a complete answer).
- `LLMClient._log` writes these fields on error records, and computes cost from the failed call's usage, because the provider bills it. New call-log fields: `stop_reason`, `failure_kind` (`truncated`, `refused`, `invalid`, `transport`), `output_chars`. Existing fields keep their meaning.
- Answers that fail are still never cached, so replay is unchanged.

### 2. Truncation is not retried as if it were a mistake

- In L1 and L2, `LLMOutputTruncated` produces no identical retry. The stage records an attempt with `failure_kind: truncated` and its token counts. It then retries once, in the narrower form (step 5's per-entity form for L2), if one exists, or fails with a message that says the output budget ran out, gives the measured output tokens and the configured limit, and names the setting.
- A per-stage `effort` setting joins `dma.yaml` (`llm.<stage>.effort`, default null, meaning the provider default). It enters the cache identity's `settings` **only when set**, so every existing cache key, Yelp's cassettes included, is unchanged.
- `max_tokens` is raised only on evidence: once step 1 has logged real `stop_reason` and usage for the reduced prompts, and only if `max_tokens` is still the stop reason.

### 3. L2 designs; code completes the source dispositions

- L2's output model stays `DesignProposal` with the same shape, so its schema hash and Yelp's cached answers are unchanged. What changes is the contract the prompt states. L2 lists only **deliberate** dispositions: `excluded` (a judgement: redundant, meaningless, all null) and `unsupported` (silver cannot express it, such as a map-like struct's keys as rows), each with a reason, on a container where that covers a whole subtree. L2 may still write `unmapped`, but it no longer has to.
- A new deterministic step, `complete_dispositions(design, explicit, fields)`, runs after `to_design` and before `design_findings`:
  1. Explicit dispositions are kept exactly as L2 gave them.
  2. Every leaf that no hint reads and no explicit disposition covers becomes `unmapped`, with reason `not used by design vNNN`.
  3. Leaves are rolled up to the highest container whose every leaf is uncovered and unread (one disposition on a 410-leaf subtree instead of 410). This uses the container semantics ADR-0020 already defines.
  4. The output is sorted by path, so the same proposal always gives byte-identical dispositions.
- `SourceDisposition` gains `origin: Literal["agent", "completed", "review"] = "agent"`. The default keeps every existing spec and design file valid. `spec_dispositions` keeps `origin` when it splits a container, and marks its own additions `completed`.
- **Coverage stays fully validated.** `design_findings` still runs on the completed set and still rejects unknown paths, duplicates, and a path both hinted and dispositioned. One new rule keeps completion from hiding intent: **an objective critical field may not be `completed`**. It must be hinted or given an explicit disposition with a reason, or the design goes back to L2.
- The design page shows explicit and completed dispositions apart, with counts, so a reviewer sees "2,400 leaves left unmapped by default" and can promote any of them.
- Status `unmapped` (representable, left out for now) is the honest default. Completion never writes `excluded`, which claims a judgement nobody made.

### 4. Prompts see a budgeted, hierarchical profile digest

A new pure module, `dma.profile.digest`, turns a `SampleProfile` into prompt text within a character budget. It uses structure and statistics only, never key names from any dataset.

- **Map-like folding.** A struct with at least `min_family` children (default 6) whose child subtrees share a shape (the same relative paths and types, Jaccard ≥ `family_similarity`, default 0.8) is drawn as one family line: the parent path, the key count, the first keys, the shared member shape with merged statistics, and its fill rate. On this source that turns about 1,057 lines into 3. The family's own paths stay valid hint targets.
- **Sparse rollup.** Leaves that are all null, or have fewer than `sparse_min_values` non-null values, are counted per parent (`12 sparse leaves under x.y, all null: 7`) rather than listed. They stay addressable and are covered by step 3.
- **Outline, then detail.** Every top-level node, and every struct down to `outline_depth`, always gets an outline line: path, leaf count, fill rate and type mix. Full profile lines are then added in priority order until the budget is spent:
  1. candidate keys, always;
  2. objective critical fields, always (L2);
  3. paths ranked by objective relevance, reusing ADR-0023's word-overlap `_relevance` against the statement, key questions, critical-field reasons and use cases (lexical, deterministic, offline);
  4. fill rate, then depth (shallower first), then display form.

  Ties never depend on contract position.
- **No element-path repetition** on array lines in the digest.
- **Nothing becomes invisible.** Every leaf either has its own line, or belongs to a family line, or is counted in a sparse or outline line that names its subtree. A path L2 names from an outline line still resolves through `known_paths` and `resolve_path` against the full contract. A test asserts this reachability.
- Budgets live in `dma.yaml` (`digest: {l1_chars, l2_chars, min_family, family_similarity, sparse_min_values, outline_depth}`). Targets: L1 under ~30k tokens and L2 under ~60k tokens on this source, against ~224k today.
- **Narrow sources keep today's prompt byte for byte.** When the full summary fits the stage's budget, the digest returns `summary()` unchanged and the existing prompt version renders. Yelp (58 paths, ~11.5k characters) is always under the budget, so its rendered prompts, cache keys and cassettes are untouched. Wide sources render new prompt versions (`objective/v2`, `objective_candidates/v2`, `design/v4`), which add the family, sparse and outline notation and the disposition contract from step 3. The existing versions are not edited.

### 5. Contingency: a two-pass L2 for sources still too wide

Steps 1–4 may be enough: attempt 2 suggests the entities alone fit. If step 1's logs show L2 still truncating on entities, L2 splits in two:

- **(a) Skeleton:** entities, grain, row source, keys, foreign keys, explicit dispositions, and the subtrees each entity draws from.
- **(b) Columns:** one call per entity, run in parallel with the existing `parallel_map`, given only its subtrees' detail.

Both passes go through the same `to_design`, completion and `design_findings`; cross-entity findings (such as foreign-key type mismatches) go back to the pass that owns them. The trade-off is more calls and more orchestration code. This is only built if the measurements call for it.

## Trade-offs

- **L2 loses a forcing function.** Listing every leaf made the model look at every leaf. With completion, a field the model never considered becomes `unmapped` silently. The critical-field rule, the explicit-versus-completed counts, and the review page's promotion are the answer. A completed `unmapped` field is recoverable at review time, while a truncated design is not.
- **The digest is lossy by design.** Below the budget, a relevant field could rank low and appear only as part of an outline or family line. The relevance heuristic is ADR-0023's, untuned to any suite. Critical fields and candidate keys are always shown in full, and coverage never depends on what the prompt showed.
- **Two prompt families** (narrow keeps v3; wide uses v4) are more to maintain. The alternative, one new version for everything, changes every Yelp cache key and forces re-recording cassettes and re-running the evaluation, which compromises the comparison with today's results. Both families share the converter, the completion step and the validator.
- **`origin` on `SourceDisposition` is a spec-model change** (ADR-0006). It is additive with a default, so old specs parse unchanged. New specs carry it in their fingerprint.
- **Switching off `messages.parse`** means validating the output in the transport. That is a few lines, and it is what makes failures observable.

## Tests

Unit (no Spark, no network):
- Transport: a fake Anthropic client returns a `Message` with `stop_reason: "max_tokens"` and cut JSON → `LLMOutputTruncated` with tokens and chars; `refusal` → `LLMRefused` with its category; a complete answer that is wrong for the schema → plain `LLMOutputInvalid`. OpenAI: `incomplete` / `LengthFinishReasonError` → truncated.
- Client: a failed live call logs `stop_reason`, `failure_kind`, tokens and a non-null cost (when prices are set), and writes no cache entry.
- Repair loops (scripted transport): a truncation is never followed by an identical request; the `DesignGeneration` attempts record it; the stage's error names the output budget.
- `complete_dispositions`: on `generic_nested_20` and on synthetic profiles, explicit dispositions are kept unchanged; no hinted path is dispositioned; containers roll up; output is deterministic and idempotent; an uncovered critical field is a finding; `design_findings` is empty after completion for any proposal whose explicit parts are valid.
- `spec_dispositions` keeps `origin` through container splits.
- Digest: on a **generated** wide profile (random key names, seeded: map-like families, sparse subtrees, arrays, deep nesting; no real dataset), the budget holds; folding finds the planted families and no false ones; candidate keys and critical fields always appear in full; every contract leaf is reachable; same input gives the same bytes; a narrow profile gives exactly `summary()`.
- Dataset agnosticism: a test fails if `src/dma` contains literals from the Open Food Facts run (a short deny-list, such as `nutri`, `ecoscore`, `off:`).

Regression (existing tiers):
- Yelp invariance: L1 and L2 prompts rendered for `yelp_like_50` hash to the `rendered_prompt_sha256` recorded in the committed cassettes; every cassette replay test passes without re-recording.
- `dma eval run` on the sample suite reproduces the committed `eval/results/sample.json` counts.

Live (`-m live_llm`, results kept in `data_dir`, never committed):
- The 100-record Open Food Facts run through L1 and L2, recording input and output tokens, `stop_reason`, latency and repairs per call.

## Acceptance criteria

1. Every failed structured-output call is logged with `stop_reason`, `failure_kind`, input and output tokens, and cost; a truncation can be told apart from a refusal and from a schema mismatch from the call log alone.
2. A truncated answer is never retried with an identical request.
3. On the 100-record Open Food Facts run: L1 input under 40k tokens; L2 input under 60k tokens; L2 produces a design that passes static validation in at most one repair; no call stops on `max_tokens`. If `max_tokens` had to change, the change rests on logged usage, recorded in this ADR.
4. The frozen design accounts for 100% of contract leaves (`design_findings` empty); explicit and completed dispositions are distinguishable in the spec and on the design page; no objective critical field is `completed`.
5. Yelp: no cassette is re-recorded, every replay test passes, and the sample evaluation's committed counts are unchanged.
6. No dataset-specific names in code or prompts; every new threshold is in `dma.yaml`.

## Rollout (one commit each)

1. Transport `create` + manual validation, failure record, call-log fields.
2. Truncation handling in the L1/L2 repair loops; `effort` stage setting.
3. `SourceDisposition.origin`; `complete_dispositions`; critical-field rule; `spec_dispositions` keeps `origin`.
4. Design page: explicit and completed dispositions apart.
5. `dma.profile.digest` with the generated wide-profile tests.
6. L1 on the digest (`objective/v2`, `objective_candidates/v2` for wide sources only).
7. L2 on the digest with `design/v4` and the new disposition contract.
8. Live Open Food Facts measurement; this ADR moves to Accepted with the numbers, or step 5 (two-pass L2) is opened.
9. GLOSSARY entries: *completed disposition*, *profile digest*, *map-like family*.

## Follow-ups (not in this ADR)

- Schema inference time on wide sources: profile `_paths_holding_a_value` (one aggregation over 3,356 expressions); consider batching the checks or computing presence from the profiler's Python pass on the design sample.
- Prompt caching of the profile block across L1 repairs: worthwhile once prompts are smaller and stable.
