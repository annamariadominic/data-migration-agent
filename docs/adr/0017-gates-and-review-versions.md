# 0017. Objective gate only; review committed per save

Accepted · 2026-12-07

**Decision.** Users confirm the objective after L1; no separate design gate in P0-core. Review actions append to `approvals.jsonl` immediately; "Save review" commits one spec version. Rejected mappings null their column and are recorded as excluded; final approval refused if a key or non-nullable column is left unmapped. Preconditions enforced in the service.

**Why.** Avoids one version per click while keeping a complete audit log.
