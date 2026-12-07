# 0004. ANSI on; ops use try_*; failures detected per step column

Accepted · 2026-12-07

**Decision.** Each mapping chain is generated as `_<mapping_id>_sN` step columns. A step fails when input is non-null, output is null and the op is not registry-marked intentional-null; the row is quarantined as `transform_failed:<mapping_id>:<op>`. `sample_execute` uses the same expressions. `parse_embedded` counts unknown keys into a diagnostic column.

**Why.** Spark 4 ANSI would otherwise abort runs; per-step attribution makes evidence and quarantine reasons precise.
