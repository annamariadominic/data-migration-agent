# 0014. Four test tiers, replay cassettes, principle guards

Accepted · 2026-12-07

**Decision.** unit / spark / e2e / live_llm markers with time budgets; one session-scoped Spark session from the runtime factory; replay-only cassettes and a scripted fake client; guards for Yelp names in `src/`, eval leakage into prompts, and LLM imports in runtime code. Local `make` targets and a pre-push hook; no hosted CI.

**Why.** Keeps the suite fast enough to run on the busiest days without paid calls.
