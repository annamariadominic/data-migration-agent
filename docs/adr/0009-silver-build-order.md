# 0009. Eight-step silver build; dedup before unique; per-entity quarantine

Accepted · 2026-12-07

**Decision.** Parse gate, row source, mappings, row rules, severity split (all failed rule ids recorded), dedup on survivors (`first_by_src_ordinal`), table rules (`unique` as post-condition, fail by default for PKs), counts and ledger. One quarantine table per entity.

**Why.** Duplicates are either explicitly deduplicated and counted or fail the table; never silently resolved.

**Amendment (2026-12-11, narrowed 2026-12-12).** Steps 5 and 6 also carry the disposition of an exploded row's owner, the one root entity its foreign keys lead to, from the owner's row in the same record (ADR-0022). The row is quarantined with that row, or discarded with it outside any key group; it is quarantined as `parent_unknown:<owner>`, failing the table, when the owner left no valid disposition for the record. An exploded entity has exactly one owner, so no precedence between owners arises: a design whose exploded entity reaches two roots is refused. Step 6 writes every discarded row to the entity's dedup log.
