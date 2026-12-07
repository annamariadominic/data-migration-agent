# 0021. Evaluation file formats and data hygiene

Accepted · 2026-12-07

**Decision.** Committed: reference design (a `TargetDesign`), reference mappings with transform classes, faults, drift scenarios; records keyed by `_ingest_id`. Yelp golden records and Yelp cassettes live in `data_dir`, with golden-record sha256 in the freeze commit. Baseline threshold fixed at 0.5. Error recall / flag precision from assisted mode only. Results hold counts and metadata only.

**Why.** Labels fixed before tuning; no Yelp data in the repo.
