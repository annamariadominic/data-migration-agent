# 0021. Evaluation file formats and data hygiene

Accepted · 2026-12-07

**Decision.** Committed: reference design (a `TargetDesign`), reference mappings with transform classes, faults, drift scenarios; records keyed by `_ingest_id`. Yelp golden records and Yelp cassettes live in `data_dir`, with golden-record sha256 in the freeze commit. Baseline threshold fixed at 0.5. Error recall / flag precision from assisted mode only. Results hold counts and metadata only.

**Why.** Labels fixed before tuning; no Yelp data in the repo.

**Amendment (2026-12-08).** Records are referenced by occurrence, (frozen file sha256, `_source_position`), not by `_ingest_id`, which includes the migration's random `source_id` and so differs in every new migration. The evaluator resolves each occurrence to the current migration's `_ingest_id` through the manifest and landing. `_record_hash` alone is not enough, because identical records share it. The `_ingest_id` contract (contract B) is unchanged.
