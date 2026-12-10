# 0017. Objective gate only; review committed per save

Accepted · 2026-12-07

**Decision.** Users confirm the objective after L1; no separate design gate in P0-core. Review actions append to `approvals.jsonl` immediately; "Save review" commits one spec version. Rejected mappings null their column and are recorded as excluded; final approval refused if a key or non-nullable column is left unmapped. Preconditions enforced in the service.

**Why.** Avoids one version per click while keeping a complete audit log.

**Refinements (T22).** Review actions act on the latest spec version and are refused on an approved one; a blocked mapping can be rejected but not approved. Pending actions are those of the latest version no later version has committed; applied in log order, a later action on a mapping wins, and the review page and `dma review show` preview them. Final approval is a log entry of its own (`final_approval`, no mapping ids) and its version's change log cites it alone. "Fails validation" means readiness on the spec's pinned batch, evaluated as if approved, plus a package that compiles; the batch's contract must be consistent with its manifest and fingerprint.
