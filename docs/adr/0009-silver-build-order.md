# 0009. Eight-step silver build; dedup before unique; per-entity quarantine

Accepted · 2026-12-07

**Decision.** Parse gate, row source, mappings, row rules, severity split (all failed rule ids recorded), dedup on survivors (`first_by_src_ordinal`), table rules (`unique` as post-condition, fail by default for PKs), counts and ledger. One quarantine table per entity.

**Why.** Duplicates are either explicitly deduplicated and counted or fail the table; never silently resolved.
