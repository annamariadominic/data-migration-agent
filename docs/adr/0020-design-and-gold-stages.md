# 0020. L2/L3 scope, two-tier design validation, human choices on failure

Accepted · 2026-12-07

**Decision.** L2 emits root/explode entities and columns with hints, domains and dispositions. Static checks block with 2 repairs; data checks run in a separate design-validation `sample_execute` before L3/L4 (embedded hint paths: type check not assessed). On data-check failure: re-run with findings, abandon, or proceed with a recorded override. Gold failures drop that gold table to `rejected_gold`; uncovered questions listed. No M2 shim.

**Why.** Contract E's P0-core "stop and ask" made concrete without an automatic repair loop.
