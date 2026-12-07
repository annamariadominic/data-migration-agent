# Changes to docs/PLAN.md from the grilling session

Dec 7, 2026. Each item says what to change in PLAN.md and cites the section of `docs/GRILL_SUMMARY.md` (§) and the ADR it comes from. **Status: all items below were applied to PLAN.md on Dec 7, 2026.** Drift became a new contract J; the job runner became ticket T12b.

## Finalised decisions

| PLAN section | Change | Source |
|---|---|---|
| Models and LLM usage | The call record adds the **resolved** model id next to the requested one. Add `max_parallel_calls` (default 4) for per-entity L4/L5 calls, with deterministic result order. The M0 smoke test verifies Anthropic `messages.parse` and OpenAI `responses.parse`; Anthropic falls back to a forced tool call. | §16, ADR-0016 |
| Execution environment | Add the session factory settings: UTC, `local[*]`, UI off, WARN, `spark.sql.caseSensitive=true`, and `addPyFile` of `dma_runtime`. ANSI stays on. Standalone run = `python run_pipeline.py` + `requirements.txt`; `run.sh` (spark-submit) is smoke-tested only. All Spark work runs in subprocesses. | §3, ADR-0003 |
| Specification and persistence | Replace "M1 writes a run folder" with the migration/run workspace layout. Add the spec shape (separate design and mappings, no bronze section, `origin`). Eligibility = review status in {approved, provisionally_accepted, edited} + final approval. | §1, §6, ADR-0001, ADR-0006 |
| Specification and persistence | "One service layer" gains: synchronous functions; a file-backed job runner from M2; one job per migration via a PID lock file. | §13, ADR-0013 |
| Review policy | Add: an objective confirmation gate after L1; no separate design gate in P0-core; review actions logged immediately and committed as **one spec version per "Save review"**; rejected-mapping semantics (column null, excluded disposition, final approval refused if a required column ends up unmapped); final-approval preconditions enforced in the service. | §17, ADR-0017 |
| Naming conventions | Extend the reserved metadata columns: `_raw`, `_parse_error`, `_src_ordinal`, `_record_hash`, `_merged_ingest_ids`, `_rule_ids`, `_reason`, `_ingested_at`, and step-column prefixes `_<mapping_id>_s<N>`. | §5, §9 |
| Datasets | Add: no Yelp-derived artifact is committed (samples, golden records, drift batches, cassettes). Only synthetic fixtures and fixture-derived cassettes are in the repo. | §22 |
| Remaining blockers | "Repository layout and package name" is now settled (`dma`, layout in ADR-0002). | §2 |

## Corrected technical contracts

| Contract | Change | Source |
|---|---|---|
| A. Ledger | Invariant breaches fail **that table and its dependants**, not the run. Invariants are evaluated only for tables that executed. Blocked tables are reported as "not processed: N records". A ledger write failure fails the run. Quarantine is one table per silver entity. | §9, §10, ADR-0010 |
| B. Ingestion ids | The reader writes a **Parquet landing** (columns in §5), adding `_src_ordinal`. The reader is vendored in `dma.runtime` and runs at batch registration and as bronze's fallback. `json.loads` is the sole authority for `_parse_error`. | §5, ADR-0005 |
| C. Snapshot execution | The run path becomes `migrations/<id>/runs/<run_id>/staging/…`. Publishing produces `published.json`. `code_hash` excludes `config.yaml` and `parse_schema.json`. Drift runs reuse identical code with `blocked_tables` and a run-specific parse schema. | §1, §12, §19 |
| D. Cache identities | The source contract = `infer_schema` output (full batch, parseable rows only). The fingerprint includes element paths and `all_null` markers. The LLM cache key adds the output JSON-schema hash and the rendered-variables hash. | §3, §7, §16 |
| E. Design revision | The P0-core "stop and ask" becomes three actions: re-run design with findings (scoped L2, design v+1), abandon, or proceed with a recorded override (`validation: overridden`, shown in the report). Data checks run in a separate design-validation `sample_execute` before L3/L4. | §20, ADR-0020 |
| F. Gold vocabulary | Add the GoldTable model (§11). Failed gold tables go to `rejected_gold`; uncovered questions go to `unanswered_questions`. The validator gates features not yet implemented. The join row-count check is a generated fail rule. | §11, §20 |
| G. Record boundary | Malformed records are defined by the reader (`json.loads`). `infer_schema` excludes them. | §5 |
| H. Quality and publishing | **Done:** per-table publishing, derived run status, `published.json`, exit codes 0/2/1, ANSI `try_*` + `transform_failed` step columns. | §4, §10, ADR-0010 |
| I. Operators | The type registry lives in the app with a parity test against `ops.py`. Chains are emitted as step columns. `get_field` is added. `dma_runtime` is shipped to workers with `addPyFile`. `parse_embedded` writes an unknown-keys diagnostic column. | §4, §8, ADR-0008 |
| New: bronze | Bronze persists raw text + metadata only, never a parsed struct. Silver parses in memory against the parse schema. (DESIGN_REFERENCE's "parsed struct in bronze" is superseded.) | §5, ADR-0005 |
| New: paths | Path notation (segments, backticks, `x[]`, `@elem`) is shared by the contract, profiler, spec and drift. | §7, ADR-0007 |

## Confidence scoring

| PLAN section | Change | Source |
|---|---|---|
| Evidence score table | Add operational definitions: expected_domain facets; value signature needs ≥ 30 outputs (thresholds 0.98 / 0.80); competing candidates via stats pre-filter + sample execution, with the plausibility rule and a cap of 30; transform bands 0.98 / 0.90; 20 seeded L5 pairs. All thresholds are config constants labelled as priors. | §18, ADR-0018 |
| Not assessed column | Competing candidates are not assessed when more than 30 candidates survive the pre-filter. The signature is not assessed with fewer than 30 outputs. Design-time type checks on embedded hint paths are not assessed. | §18, §20 |

## Evaluation

| PLAN section | Change | Source |
|---|---|---|
| Initial reference suite | Fix the formats (§21). Yelp golden records go in `data_dir`, with their sha256 in the freeze commit; only fixture golden records are committed. Records are keyed by `_ingest_id`. Mapping scoring uses lenient transform classes. | §21, ADR-0021 |
| Honesty rules | Add: the baseline threshold is 0.5, fixed before results. Error recall / flag precision come from assisted-mode runs only, with the mode stated. Result files hold counts and metadata only. | §21 |

## UI strategy

| Milestone | Change | Source |
|---|---|---|
| M0 | "create run" → "New migration". | §1 |
| M1 | Blocking service calls with `st.spinner`. | §13 |
| M2 | Add the job runner, `st.fragment` polling and CLI `--detach`. | §13 |
| M3 | Review shows pending actions and "Save review"; the final-approval button enforces the preconditions. | §17 |
| M4 | Drift section shows the run as `partially_published` with blocked tables and reasons. | §10, §19 |
| All | One app with `st.navigation`; page list per §23. | §23 |

## Ticket scope

| Ticket | Change | Est. impact |
|---|---|---|
| T01 | Add: uv, pinned ruff and Streamlit, `dma.yaml`, `.env`, session factory, smoke test of **both** launch paths, SDK `parse` verification, Makefile + pre-push hook. | +0.5 h |
| T02 | "Create migration" (picker from `data_dir` + upload), list migrations and runs. | 0 |
| T03 | Two synthetic fixtures (Yelp-like 50 with a planted-case sidecar; generic nested 20); the seeded extraction script writes to `data_dir`. | +0.5 h |
| T04 | The full spec skeleton (§6), the path model (§7), the operator union, the GoldTable model with gated features. | +0.5 h |
| T05 | Reader → Parquet landing; idempotent batch registration with hashing; **`infer_schema` job and source contract**; raw-only bronze. | +1 h |
| T06 | `try_*` ops, app registry with parity test, intentional-null and lossy flags. | +0.5 h |
| T07 | Dev spec: mappings `approved` by `hand_written`, `dedup` on the root entity, `origin: hand_written`. | 0 |
| T08 | Package layout (§12), Jinja + chain helpers, step columns, pinned `ruff format`, `code_hash`, VERSION, golden-file test, `addPyFile`, cross-cwd e2e. | +1 h |
| T09 | The 8-step silver order, dedup, `transform_failed`, per-table status, `published.json`, exit codes; invariant 1 per executed table. | +0.5 h |
| T10 | The package writes `report.json`; the UI renders it with `st.spinner`. | 0 |
| T11 | The profiler consumes the contract; `all_null`; embedded-string flags; tested on the generic fixture. | 0 |
| T12 | Per §16, plus `max_parallel_calls` and cassette format/guards. **Add the job runner** (atomic status, PID lock, fragment polling, `--detach`); suggest splitting it out as T12b. | +1 h (T12b) |
| T13 | Formats per §21; Yelp golden records in `data_dir` with sha256 committed. | 0 |
| T14 | Add: `origin`, `validation` (incl. override), `rejected_gold`, `unanswered_questions`, buffered approval entries. | 0 |
| T15 | Objective gate; 3 candidates when no text is given; `--accept-objective`. | 0 |
| T16 | Two-tier validator; **design-validation `sample_execute` mode**; 2 static repairs; three failure actions. **No M2 shim.** | +0.5 h |
| T17 | Add `get_field`; `parse_embedded` diagnostic column. | 0 |
| T18 | Discriminated union with the `{op, args}` fallback in the LLM layer. | 0 |
| T19 | `rejected_gold`, `unanswered_questions`, generated join row-count fail rule. | 0 |
| T20 | Signal computations (§18), candidate pre-filter + chunked execution, L5 pair selection. | +0.5 h |
| T21 | Thresholds as config constants; signal state structure. | 0 |
| T22 | Buffered review + "Save review" commit; rejection semantics; preconditions. | 0 |
| T23 | Pages per §23. | 0 |
| T24 | Drift per §19, including the **widened parse schema** and the widened-batch no-new-nulls test. | +0.5 h |
| T25 | Formats and rules per §21. | 0 |
| T26 | `demo.sh` reads Yelp cassettes from `data_dir` in `replay_only`. | 0 |

**Effort impact:** about +7 h across P0-thin and P0-core (P0-thin about +4.5 h, P0-core about +2.5 h). That pushes P0-thin to about 16.5 h and the total to about 52 h, against 40–42 h available. Either PLAN's fallbacks need to start earlier (the Tue 8 Dec cut list), or some of these additions should be marked optional. The cheapest to defer are the golden-file codegen test, the `run.sh` smoke test and the pre-push hook.

## Milestones and acceptance criteria

| Milestone | Change |
|---|---|
| M0 | "The Streamlit app launches and creates a **migration** folder." Add: both launch paths smoke-tested; both SDK `parse` APIs verified. |
| M1 | Standalone criterion → `python run_pipeline.py` from the package folder **and from another working directory**. Add: a malformed line is quarantined as `parse_error`; a duplicate key shows as `deduplicated` in the ledger; `unique` without `dedup` fails its table; a planted malformed Python literal gives `transform_failed`; exit codes 0/1. "Leaves the run `failed` and unpublished" → "leaves that table `failed`, its dependants `blocked`, and the run status derived". |
| M2 | Add: the design validator rejects a planted coverage gap; data-check failure offers re-run / abandon / override; long passes run as jobs. "Cache replay reproduces the spec byte for byte" stays (ids are assigned in code). |
| M3 | "Approve and reject create a new spec version" → "each action appends an approvals entry; Save review commits one new spec version". Add: final approval refused while a key or non-nullable column is left unmapped. |
| M4 | "Affected tables are blocked; unaffected tables publish" → run status `partially_published`. Add: a widened batch publishes with no new nulls. Error recall and flag precision come from assisted mode. Evaluation results contain counts only. |
