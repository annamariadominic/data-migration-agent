# 0010. Publishing is per table; run status is derived

Accepted · 2026-12-07

**Decision.** Tables are `published | failed | blocked`; dependencies include gold sources and FK parents. Invariant breaches fail the table and dependants; only bronze or ledger-write failure fails the run. Run status `published | partially_published | failed`. The generated package writes `report.json` and `published.json` and exits 0/2/1.

**Why.** Required for M4 (unaffected tables publish under drift); supersedes PLAN contract H's run-level gate.
