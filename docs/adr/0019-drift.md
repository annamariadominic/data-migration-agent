# 0019. Drift as a batch artifact; same code, run-specific parse schema

Accepted · 2026-12-07

**Decision.** Batch registration diffs contract C2 against C1: added, removed, widened, type_changed, rename candidates (reported only). Blast radius via spec lineage; four verdicts. Drift runs reuse identical code with `blocked_tables` in config and a `parse_schema.json` applying C2's types to widened paths.

**Why.** Permissive from_json would otherwise null widened values; code hash stays stable across batches.
