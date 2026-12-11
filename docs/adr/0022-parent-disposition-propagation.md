# 0022. An exploded row follows its owning parent row's disposition

Accepted · 2026-12-11

**Decision.** An exploded entity's rows from a record follow the disposition of the row each of its **owning parents** has in that same record. The owning parents are the root entities its foreign keys reach, passing through exploded parents on the way (`dma.spec.rules.owners`, generated as `silver.OWNERS`).
- If an owning parent row is quarantined, the child rows are quarantined in the severity split (step 5), with `parent_quarantined:<parent>`. A row already quarantined for its own reasons stays one row: its own rule ids come first and the cascade id is added after them.
- If an owning parent row was deduplicated, the child rows are discarded in dedup (step 6). Such a row still joins its own key's group but can never survive it, so a survivor with the same key traces it in `_merged_ingest_ids`. A group made up only of such rows keeps none. This happens with or without a dedup policy on the child.
- Quarantine wins over dedup when several owning parents differ.
- The parent's disposition is its ledger outcome for the record. Parents are built first, so dispositions chain through exploded parents. The rows count as `quarantined` or `deduplicated` in the ledger as usual, and the report also gives `parent_quarantined` and `parent_deduplicated`.

**Why.** Nested explodes are refused, so every exploded row comes from one record, and a root entity has exactly one row per record. "The parent occurrence" is therefore the record itself. Matching is by ingest id, not by key values, so null or failed parent keys and composite keys need no special case, and nothing is specific to a dataset. Before this, the child of a quarantined or discarded occurrence still loaded (G1, G2 in ADR-0021). Gold then counted it, and a null parent key failed the child table's key check.

**Not propagated (maintainer decision).** A root entity with a foreign key to another root (for example `review` → `user`) keeps its own disposition. A record there is not an occurrence of its parent: cascading a parent's dedup would discard every review of a repeat user. An exploded parent's *own* disposition is not propagated either: its dedup of a shared value, such as a category dimension, would discard its children in the same way. Foreign keys remain unenforced in both cases.
