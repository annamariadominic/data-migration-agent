# 0006. Spec: design and mappings as separate collections

Accepted · 2026-12-07

**Decision.** `MigrationSpec` holds `design` (versioned `TargetDesign`) and a flat `mappings` list linked by `target` + `design_version`; no bronze section; `origin` field; full skeleton in T04 with optional P0-core fields. Eligible to execute = review status in {approved, provisionally_accepted, edited} AND spec final approval; hand-written mappings are `approved` by `hand_written`. Ids are assigned in code.

**Why.** Contract E invalidation and fixed-target evaluation need design and mappings decoupled.
