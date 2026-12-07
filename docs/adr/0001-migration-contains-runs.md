# 0001. Migration is the container; a run is one execution

Accepted · 2026-12-07

**Decision.** A **migration** holds one source, its batches, objective and spec versions, approvals and LLM log. A **run** is one immutable execution of spec vN on batch B under `migrations/<id>/runs/<run_id>/`. Only `llm_cache/` is shared across migrations.

**Why.** PLAN used "run" for both; drift, review versions and rerun-equivalence need several runs per container.
