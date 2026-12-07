# 0016. One LLM call shape, versioned prompts, full-identity cache

Accepted · 2026-12-07

**Decision.** `llm.call(stage, prompt, variables, output_model, input_artifact_ids)`; native parse APIs (forced-tool fallback for Anthropic); prompt files with explicit `vN` plus content-hash guard; cache key includes schema hash and rendered-variables hash; modes live / prefer_cache / replay_only; proposal models separate from spec models; resolved model id logged; transport retries separate from validation repair; `max_parallel_calls` with deterministic ordering.

**Why.** Reproducible demos and honest live/replayed reporting.
