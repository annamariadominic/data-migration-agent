# Final POC plan: data migration agent

Dec 7, 2026 · @Anna Dominic

Presentation: Dec 14, 2026

This tab is the authoritative input for implementation planning and ticket generation. The research rationale and full component descriptions stay in Detailed design (v2 reference); where the two tabs conflict, this tab wins. The implementation contracts settled on December 7 are folded into this plan. Their full record is in `docs/GRILL_SUMMARY.md` (cited below as §N), `docs/adr/` and `GLOSSARY.md`.

The commitment is a working, assignment-complete agent (P0-core) by code freeze on the evening of December 11, with the end of December 10 as a stretch target. P0-thin plus P0-core add up to about 52 focused hours after the December 7 implementation decisions (45 before them), against roughly 40 to 42 available from December 7 to 11. December 12 and 13 are for the pitch, the demo and understanding the code.

Realistic expectation, stated plainly: P0-core fills the whole build window and needs the fallbacks below to stay on time. P0-full and P1 land only if milestones finish early; P2 will not. The backlog is kept, and the presentation's "what we would build next" section covers it.

## Finalised decisions

Every item below is settled for implementation. Changing one needs a stated reason, not a new debate.

### Models and LLM usage

| Stage | Default model | Single-provider fallback |
| --- | --- | --- |
| L1 objective framing | Claude Sonnet 5.5 (`claude-sonnet-5-5`) | same |
| L2 silver design | Claude Sonnet 5.5; Opus 5.5 (`claude-opus-5-5`) is a config switch if design quality is weak | same |
| L3 gold design | Claude Sonnet 5.5 | same |
| L4 mapping proposals | Claude Sonnet 5.5 | same |
| L5 semantic verification | OpenAI GPT-6.2 Sol (`gpt-6.2-sol`), the [balanced tier on OpenAI's models page](https://developers.openai.com/api/docs/models) | Claude Sonnet 5.5 with the verification prompt; GPT-6.1 Terra (`gpt-6.1-terra`) if cost or latency bites |

- Each stage reads its provider, model, temperature and token limit from one config file. Any stage can switch provider without code changes.
- Official SDKs only (`anthropic`, `openai`), using each provider's structured-output mechanism with Pydantic models. No agent framework.
- OpenAI's models page does not state structured-output support per model, so the M0 smoke test confirms it for the chosen model before L5 is built.
- Every call records: provider, model id, prompt version, settings, input artifact ids, output schema version, token counts, cost estimate, latency, and whether it was **live or replayed from cache**.
- L5 is described everywhere as a separate semantic verification pass. A different model family may reduce correlated errors; it does not make the check independent.
- Structured outputs use `messages.parse` (Anthropic) and `responses.parse` (OpenAI), verified in the M0 smoke test against the pinned SDKs. If Anthropic's native structured output is unavailable, the adapter uses a forced tool call with the Pydantic JSON schema; callers are unaffected.
- The call record also stores the model id resolved by the provider, next to the requested id.
- Per-entity L4 and L5 calls run with `max_parallel_calls` (default 4). Results are collected in deterministic entity order, and the cache and log behave identically.
- Prompts are versioned files with an explicit `vN`. The cache key also includes the output JSON-schema hash and a hash of the rendered variables. Cache modes are `live`, `prefer_cache` (default) and `replay_only` (tests and demo). LLM-facing proposal models are separate from spec models, and ids are assigned in code (§16).

### Execution environment

- Python 3.11, Java 17, PySpark 4.0.1 and delta-spark 4.0.1, pinned after the M0 smoke test. Delta 4.0.x is documented for Spark 4.0.x, and [4.0.1 fixed a binary-compatibility issue with Spark 4.0.1](https://delta.io/blog/2026-01-09-delta-lake-4-0-1).
- Fallback: if Delta blocks progress for more than about 1 hour, the vertical slice writes Parquet behind the same writer function and Delta is restored later. That is a one-line config switch, not a redesign.
- Local only for the assignment. Databricks Free Edition is P2. The generated code uses portable DataFrame operations, but Databricks compatibility is not claimed until tested.
- All Spark work runs in short-lived subprocesses: the generated pipeline, `infer_schema` and `sample_execute`. The record reader, profiler and validators are pure Python (§3).
- A shared session factory in `dma.runtime` sets the UTC session time zone, `local[*]`, Spark UI off, WARN logging and `spark.sql.caseSensitive=true`. It loads Delta through `configure_spark_with_delta_pip` and ships the vendored runtime to workers with `addPyFile`. ANSI mode stays on.
- The generated package runs standalone as `python run_pipeline.py --config config.yaml` with its shipped `requirements.txt`. A `run.sh` using `spark-submit --packages` ships and is smoke-tested in T01, but it is not the demo path.

### Specification and persistence

- JSON is canonical; YAML is a read-only view in the UI. Pydantic models define the spec.
- File-based workspace; no database. Specs, objectives and source contracts are versioned and immutable once written.
- One service layer serves both the CLI and Streamlit. Service functions are synchronous. M1 calls them blocking. From M2, long work runs as file-backed jobs that the UI polls: status files are written atomically, and a PID lock file allows one job per migration (§13).
- A **migration** is the long-lived container: source, batches, objective and spec versions, approvals and LLM call log. A **run** is one execution of one spec version on one batch, stored under `workspace/migrations/<migration_id>/runs/<run_id>/`. The LLM cache is the only folder shared across migrations (§1).
- The spec keeps two separate collections:
  - the design (`TargetDesign`, versioned by `design_version`),
  - a flat list of mappings linked by `target` and `design_version`.

  There is no bronze section. An `origin` field marks hand-written, agent and reference specs. T04 defines the whole skeleton, with P0-core fields optional (§6).
- A mapping executes only if its review status is `approved`, `provisionally_accepted` or `edited` **and** the spec version has final approval. Hand-written mappings carry `approved` by `hand_written`. Mapping and rule ids are assigned in code, never by an LLM.
- Persistence grows by milestone: M1 writes migration and run folders. Objective and spec versioning, the LLM cache and approval logs arrive in M2 and M3.

### Review policy

- Two modes: **strict** (every mapping needs explicit approval) and **assisted** (the default: high-confidence, non-critical mappings are provisionally accepted).
- In both modes, the whole spec needs one final approval before execution.
- Mandatory explicit review, whatever the score: primary and foreign keys; business-critical mappings; verifier disagreement or uncertainty; contradictory semantic evidence; unsupported or materially lossy transforms.
- First implementation: approve or reject per mapping, plus approve-all-provisional. Editing comes in P0-full.
- Human gates in P0-core:
  - the user confirms the objective (critical fields and key questions) after L1,
  - there is no separate design gate,
  - final spec approval comes after review (§17).

  With no objective text, L1 proposes three candidates and the user picks one.
- Review actions are appended to `approvals.jsonl` immediately. "Save review" commits them as one new spec version.
- A rejected mapping does not execute: its column is null, and its source path is recorded as excluded with reason `rejected_in_review`.
- The service refuses final approval while any of these hold: a key or non-nullable column is left without an executable mapping, a mapping is still `needs_review`, or the spec fails validation.

### Silver design

- Silver is reusable across objectives and keeps every meaningfully representable source field.
- Anything not represented is listed as `unmapped`, `excluded` or `unsupported`, with a reason, and stays recoverable in bronze.
- The objective shapes emphasis, descriptions, priorities, quality severity and gold. It never causes silent information loss.

### Sampling

| Sample | Purpose | Default |
| --- | --- | --- |
| Development fixture | Fast tests, first vertical slice | 10 to 50 records |
| Structural contract | Schema and fingerprint inference | Full selected batch where it fits in memory |
| Design sample | Profiling statistics and LLM context | 2,000 records, seeded, configurable |
| Validation sample | Sample execution of transforms | Design sample plus deliberately selected edge cases (nulls, odd formats, extreme values) |
| Evaluation fixtures | Reference mappings and golden records | Fixed record ids, separate from tuning data |
| Held-out set | Generalisation test | Frozen file plus checksum; never used for debugging before its reported run |

The migration itself and all quality checks run on the complete selected batch.

### Naming conventions

snake\_case; singular entity names; `_id` suffix for identifiers; reserved metadata columns prefixed with `_` (`_ingest_id`, `_record_hash`, `_batch_id`, `_run_id`, `_source_file`, `_source_position`, `_src_ordinal`, `_src_pos`, `_raw`, `_parse_error`, `_ingested_at`, `_merged_ingest_ids`, `_rule_ids`, `_reason`, and generated step columns `_<mapping_id>_s<N>`); timestamps stored in UTC. The design validator rejects collisions after normalisation, including clashes with reserved names.

### Datasets

| Order | Dataset | Access and terms | Handling |
| --- | --- | --- | --- |
| 1 | Yelp business JSON | [Direct download, about 4.35 GB zipped](https://business.yelp.com/data/resources/open-dataset/); described as for educational use, with detailed terms in the bundled PDF | Read the PDF terms before showing data publicly. Files and samples stay outside the repo; the repo holds only synthetic fixtures |
| 2 | Yelp perturbations | Derived locally | Generated by script from the local sample; outputs not committed |
| 3 | Open Food Facts | [Open Database License](https://wiki.openfoodfacts.org/Reusing_Open_Food_Facts_Data); [JSONL dump and a Parquet export on Hugging Face](https://lu-lb.pro.openfoodfacts.org/data) | Sample 2,000 to 5,000 products; attribute OFF in the demo; data outside the repo for size |
| 4 | USGS earthquakes (held out) | [GeoJSON FeatureCollection](https://earthquake.usgs.gov/data/comcat/event-fields.php) from the FDSN event service; described by a third party as U.S. public domain | Freeze one query snapshot by fixed start and end time; store its checksum; do not open it until its reported run |

If the Yelp download blocks work, development continues on a hand-written fixture that mimics its shapes: nested structs, Python-literal strings, delimited categories.

Nothing Yelp-derived is committed. Samples, golden records, drift batches and LLM cassettes (which contain profile values and sample pairs) live in `data_dir`, outside the repo. The repo holds only synthetic fixtures and fixture-derived cassettes (§15, §22).

## Remaining blockers

No architectural decision is still blocking. Four practical prerequisites must be confirmed on December 7, during M0:

- [ ] Anthropic and OpenAI API keys work, each with a spending cap. Expected spend is a few dollars per full design run; set about $50 total.
- [ ] Java 17 and Python 3.11 are installed, and the PySpark plus Delta smoke test passes on your machine.
- [ ] The Yelp download has started (4.35 GB), and the terms in its bundled PDF are read for any limits on showing data in a presentation.
- [ ] Structured outputs work on `gpt-6.2-sol` through the OpenAI SDK; if not, use the Claude fallback for L5 and note it.

Three minor choices are settled here rather than debated:

- **Business-critical fields:** L1 proposes them in the objective and the user confirms them in the UI. Keys and foreign keys are always critical.
- **Repository layout and package name:** settled on December 7: package `dma`, src layout, uv, Typer CLI, one `dma.yaml` config, and `dma.runtime` as the subpackage vendored into generated code (ADR-0002, §2).
- **Presentation of cost:** observed token costs from the run log, never estimates presented as measurements.

## Corrected technical contracts

These contracts replace the corresponding parts of the detailed design tab. Each states what is built and when.

### A. Disposition ledger with mixed outcomes

One ledger row per `(run_id, ingest_id, target_table)`, built by aggregating child rows by `_ingest_id` inside the same job. There is no event-level lineage system.

| Column | Meaning |
| --- | --- |
| `expected_rows` | 1 for root entities; array length after pre-transforms for exploded entities; 0 when the path is null or empty |
| `loaded_rows`, `quarantined_rows`, `deduplicated_rows`, `excluded_rows` | Counts of this record's rows by outcome |
| `outcome` | Derived: `all_loaded`, `mixed`, `all_quarantined`, `all_deduplicated`, `none_expected` (with reason) |

Invariants checked every run:

1. **Parent completeness:** every bronze `_ingest_id` has exactly one ledger row per silver table.
2. **Count closure:** for each row, expected = loaded + quarantined + deduplicated + excluded.
3. **Child reconciliation:** the sum of `loaded_rows` equals the silver table's row count, and the sum of `quarantined_rows` equals its quarantine row count.

Deduplicated rows are counted against the losing record. The surviving row carries `_merged_ingest_ids`. Gold tables are reconciled by control totals, not through the ledger. Build order: P0-thin checks invariant 1 for one root entity; P0-core adds exploded entities and invariants 2 and 3.

Invariants are evaluated only for tables that executed. A breach fails that table and its dependants, not the whole run (contract H). Blocked tables are reported as "not processed: N records". Quarantine is one table per silver entity, and each quarantined row lists every rule it failed.

The silver build order is fixed (§9):
1. Parse gate.
2. Row source.
3. Mappings as step columns.
4. Row rules.
5. Severity split.
6. Dedup on surviving rows (default `first_by_src_ordinal`; losers count as `deduplicated`).
7. Table rules, with `unique` as a post-condition: without a dedup policy, a primary-key duplicate fails the table.
8. Counts and the ledger.

### B. Stable ingestion identifiers

- A small Python record reader streams each input file and emits `(source_position, raw_record_text)` before Spark reads anything. Positions therefore never depend on DataFrame ordering. Positions are the line number for JSON Lines, the array index for JSON arrays, and the collection path plus index for nested collections.
- `_ingest_id` = SHA-256 of source id, file content hash and source position.
- `_record_hash` = SHA-256 of the canonical JSON (sorted keys) of the parsed record.
- Business keys are separate columns chosen by the design. Two identical records share `_record_hash` and differ in `_ingest_id`.
- Limit: the Python reader suits files up to a few GB; a Spark-native reader is P2.
- The reader is vendored in `dma.runtime`. It runs at batch registration and writes a Parquet landing with these columns: `_source_file`, `_source_position`, `_src_ordinal` (numeric sort key), `_ingest_id`, `_raw`, `_record_hash` and `_parse_error`.
- Generated bronze reads that landing, or re-runs the reader on the manifest's files when no matching landing exists. Both paths give identical ids.
- The reader's `json.loads` is the only authority for `_parse_error`.
- Bronze persists raw text and metadata columns only, never a parsed struct, because Delta rejects column names that differ only in case and some special characters. Silver parses `_raw` in memory with `from_json` against the run's parse schema (§5).
- Batches are registered idempotently. Uploaded files are copied into the workspace. Picked files are referenced and fully hashed at registration; later reads check size and mtime, with a flag for a full re-hash.

### C. Snapshot-based execution and idempotency

- Each run writes only inside its own folder: `migrations/<migration_id>/runs/<run_id>/staging/{bronze,silver,gold,quarantine,ledger}`.
- Generated code is byte-identical for the same spec version and runtime version: sorted iteration, no timestamps, pinned `ruff format`. `code_hash` excludes the run-specific `config.yaml` and `parse_schema.json`, so a drift run on a new batch uses the same code (§12). There is no cross-run `MERGE`, upsert or incremental gold.
- Logical equivalence test: rerun the same approved spec on the same batch. Compare per-table content hashes over sorted rows, excluding volatile columns (`_run_id`, `_ingested_at`, execution timestamps).
- Schema evolution is shown as successive runs on successive batches, each with its own spec version and report. Cross-batch upserts, CDC, deletes and late data are deferred.

### D. Cache identities

| Identity | Built from | Used for |
| --- | --- | --- |
| `batch_id` | Hash of the manifest: file paths, sizes, content hashes, record format | Everything downstream |
| `schema_fingerprint` | Hash of the sorted set of (path, type), including array element paths (`x[]`, `x[].field`); all-null fields marked `all_null` | Drift detection only |
| `profile_id` | `batch_id` + profiler version + profiling config (sample size, seed, top-k) | Profile cache |
| LLM cache key | Provider + model + prompt version + output schema version and JSON-schema hash + settings + input artifact ids + rendered-variables hash | Replay |

The UI marks every LLM-derived artifact as **live** or **replayed**. Evaluation tables report which runs were live, and accuracy is never computed only on replays without saying so.

The **source contract** is the schema JSON plus fingerprint that `infer_schema` writes. It runs `spark.read.json` with samplingRatio 1.0 over every parseable record of the batch. The profiler takes paths and types from the contract and computes statistics on the design sample only, so there is one type system.

Paths use one notation everywhere (§7):
- segment lists, displayed dotted with backtick quoting for non-identifier keys,
- `x[]` for an array element,
- `@elem` for an exploded entity's own element.

Paths inside embedded strings are not contract paths; that drift gap is in the limitations log.

### E. Bounded target-design revision

- The target schema is frozen per design version. Mappings and gold definitions record the design version they target.
- Revision triggers: a declared key not unique on the validation sample, a grain violation, a failed relationship containment check, a type contradicted by most values, or a referenced path missing from the contract.
- Action: record the trigger and reason, then call L2 once, scoped to the affected entities. This creates design v+1. Dependent mappings and gold tables are invalidated and re-proposed; unaffected ones carry over.
- Bound: at most one automatic revision per design version and two per run; after that a human decides. No open-ended repair loop.
- Automatic revision is delivered in P0-full (T28).
- In P0-core, the design data checks run as a separate design-validation `sample_execute`, before L3 and L4:
  - key uniqueness,
  - relationship containment,
  - type contradicted by most values (not assessed for hints the profiler flags as embedded strings).
- When a data check fails, L3 and L4 do not run, and the human picks one of:
  - re-run the design with the findings (one scoped L2 call, which creates design v+1),
  - abandon,
  - proceed with a recorded reason (`validation: overridden`, stored in the spec and shown in the report).
- Static design checks (naming, references, full source-path coverage) block, with at most two L2 repairs (§20).

### F. Gold vocabulary

| Capability | P0-thin | P0-core | P1 and later |
| --- | --- | --- | --- |
| Source | One silver entity | One entity plus at most one validated many-to-one join | Joins along several declared relationships |
| Grouping | `group_by` | `group_by` | Time buckets, rollups |
| Aggregations | `count`, `sum`, `avg` | Adds `count_distinct`, `min`, `max` | Conditional aggregates, percentiles |
| Filters | One comparison | Comparisons, `in`, `is_null`, `is_not_null`, combined with AND, before aggregation | `having`, OR groups |
| Calculated metrics | None | None | Expression tree with `safe_divide` and similar |

Join validation runs at design time and at run time. The join must follow a declared relationship, and the dimension key must be unique on the full batch. The fact table's row count must be unchanged after the join; otherwise the gold table fails rather than multiplying measures.

Gold tables use the GoldTable model in §11:
- a source entity and an optional single many-to-one join,
- filters combined with AND,
- `group_by` as the grain, enforced by a fail rule,
- measures.

Column references are always written `entity.column`. Gold reads only published, loaded silver rows. The validator rejects vocabulary that is not yet implemented. A gold table that still fails validation after two repairs is dropped into `rejected_gold`; it never blocks silver. Objective questions without a gold table are listed as `unanswered_questions`.

### G. Record-boundary contract

The input config declares `record_format`:

- `jsonl`: one record per line. Needed for P0-thin.
- `json_array`: a top-level array of records. Needed for P0-full.
- `json_document` with `record_path` (for example `features` in GeoJSON): records are taken from a nested collection. Document-level fields such as GeoJSON `metadata` are stored once per batch, not per record. Needed before the USGS run.

All three use the same reader interface. A malformed record still gets a bronze row carrying its raw text and `_parse_error`, and is quarantined in every silver table with the rule `parse_error`, so it is never silently skipped. Malformed means the reader's `json.loads` failed or the record is not a JSON object. Such records are excluded from schema inference.

### H. Quality checks, null semantics and publishing

- Every rule compiles to an expression that is always TRUE or FALSE, never NULL:

  `valid = (col IS NULL AND allow_null) OR coalesce(condition, false)`

  Missing values are judged by `not_null` rules alone. Range and format rules declare `allow_null`. Generated tests include null inputs for every rule kind.
- Transforms never raise: ANSI mode stays on and operators use `try_*` functions. Each mapping's chain is generated as step columns. A step fails when its input is not null, its output is null and the operator is not registry-marked as intentionally null-producing. Any failed step quarantines the row with rule `transform_failed:<mapping_id>:<op>`.
- **Publishing is decided per table, not per run.** A run writes to staging. Each table ends as:
  - `published`: written, with all its fail-severity rules and ledger invariants passing.
  - `failed`: one of its own fail-severity rules or a ledger invariant tripped.
  - `blocked`: drift excluded it before execution, or a dependency did not publish. Dependencies are a gold table's source and join entities, and a child entity's declared foreign-key parent, so a published child never references an unpublished parent.
- A failed table also blocks its dependants. Invariants are evaluated only for tables that executed; blocked tables are reported as "not processed: N records".
- Run status is derived from the tables:
  - `published` if every table published,
  - `partially_published` if at least one table published,
  - `failed` if none did, or if bronze failed, or if the ledger could not be written.
- The generated package makes this decision itself. `reconcile.py` writes `report.json` and `published.json`, which lists per table the status, row count, content hash and path. Nothing is copied. Exit codes: 0 published, 2 partially published, 1 failed.
- The UI shows data only from tables listed as published, and lists failed and blocked tables with their reasons.

### I. Canonical operators, one implementation

- Each operator is one Python function that returns a PySpark `Column` expression, in a runtime module (`ops.py`).
- Sample execution calls the same functions on the validation sample in a local Spark session. There is no separate Python re-implementation.
- The code generator copies a version-stamped `ops.py` into each generated package. `silver.py` calls those functions with arguments from the spec, so the package runs outside the app and behaves exactly as verified.
- Embedded JSON uses `from_json` with a schema inferred at design time. Python-literal strings use `ast.literal_eval` inside a UDF, with an input length cap, which evaluates literals only. Nothing ever passes source strings to `eval` or `exec`.
- This replaces the "sample implementation per operator" in the detailed design tab.
- Operator type rules (accepted input types, output type, lossy and intentional-null flags) live in an app-side registry. `ops.py` stays pure PySpark, and a parity test keeps the two in step.
- In the spec, an operator call is a discriminated union on `op` with typed arguments.
- A chain takes `source_paths[0]` as input (multi-input operators take all the paths). Its final type must equal the target type exactly, with no implicit cast (§8).
- `get_field` is added for reading into structs, maps and parsed embedded values.
- `parse_embedded` counts keys missing from its schema into a diagnostic column instead of dropping them silently.

### J. Schema drift between batches

Registering a batch in an existing migration runs `infer_schema` and diffs the new contract against the approved spec's contract. The result is written as a drift report (§19).

- **Path classes:**
  - `added`,
  - `removed` (or newly all-null),
  - `widened` (int→long, long→double, all-null→any),
  - `type_changed`,
  - `rename_candidate`: a removed and an added path with compatible types and similar profiles. Reported only; remapping is T35.
- **Blast radius** follows spec lineage: path → mappings → entity → foreign-key and gold dependants.
- **Impact:**
  - a type change on a used path → that table is blocked,
  - a removed path with a rename candidate → blocked,
  - a removed path without a candidate → blocked only if it feeds a key or non-nullable column, otherwise the run continues with a warning,
  - added paths → reported as unmapped,
  - widened paths → no impact when the chain accepts the wider type.
- **Verdicts:**
  - `compatible`,
  - `compatible_with_warnings`,
  - `requires_remap`,
  - `incompatible` (root entity blocked, record format changed, or more than 50% parse failures; the run is refused).
- A drift run uses identical generated code, with `blocked_tables` in `config.yaml`. Its parse schema takes the approved contract's paths with the new batch's types applied to widened paths, so permissive `from_json` does not null widened values.

## Confidence scoring

The four layers stay as designed: spec validity (an execution gate), transform compatibility, semantic confidence, data quality (report and quarantine only). Two things are added: mandatory-review conditions that no score can override, and explicit handling of missing evidence. The 0 to 100 number is called the **evidence score**. It is an interpretable heuristic, not a calibrated probability, and the UI and slides say so.

### Evidence score

Every signal has a state: positive, negative or **not assessed**. A signal that was not assessed earns 0 points and is shown as missing, never treated as good news.

| Signal | Points | Not assessed when |
| --- | --- | --- |
| Verifier verdict | agree 40 · uncertain 15 · disagree 0 | The call failed or was skipped |
| Value signature against expected domain | consistent 20 · partly 10 · contradicts 0 | The design declared no expected domain |
| Competing candidate sources | none plausible 15 · one 5 · several 0 | The candidate search did not cover every type-compatible path in the contract |
| Proposer's coarse confidence | high 15 · medium 8 · low 0 | Not returned |
| Transform evidence (success rate, nulls introduced) | strong 10 · partial 5 · poor 0 | Sample execution did not run |

Next to the score the UI shows **evidence coverage**, for example "4 of 5 signals assessed". Weights are starting priors to be checked against labelled results, not tuned in advance.

Operational definitions (§18). Every threshold below is a config constant labelled as a starting prior. Each signal is stored as `{state: positive | partial | negative | not_assessed, points, detail}`.

- **Expected domain** (set by L2): optional `{min, max}`, `accepted_values` (at most 50), `pattern`, and `cardinality` (`unique`, `low` or `high`).
- **Value signature:** checked on the transformed, non-null outputs of the validation sample.
  - Not assessed below 30 such outputs.
  - `consistent` if every declared facet scores at least 0.98, `contradicts` if any facet scores below 0.80, `partly` otherwise.
- **Competing candidates:**
  - The candidate set is every contract leaf path that can reach the target type through at most one registry operator.
  - Profiler statistics pre-filter the set. Survivors are executed in chunks inside the single `sample_execute` job.
  - A candidate is plausible when it is value-consistent **and** one of these holds: its name or description tokens overlap the target's, L4 listed it as an alternative, or the chosen path itself has no name overlap.
  - Assessed only if every candidate was executed, up to a cap of 30.
- **Transform evidence:** success = 1 − (share of non-null inputs with a failed step). `strong` at 0.98 or more, `partial` at 0.90 or more, `poor` below. The same share drives mandatory condition 6.
- **L5 inputs:** 20 seeded before-and-after pairs per mapping (up to 5 failures, up to 5 edge rows, the rest frequency-weighted). The proposer's rationale is never included.

### Mandatory review conditions

Any one of these forces explicit review in both modes, whatever the score:

1. The mapping writes a primary key, foreign key or relationship column.
2. The target is a business-critical field (proposed by L1, confirmed by the user).
3. The verifier is uncertain, disagrees, or was not assessed.
4. The value signature contradicts the expected domain.
5. Semantic evidence conflicts, for example a high proposer rating with verifier disagreement, or verifier agreement with a contradicting signature.
6. The transform is unsupported or materially lossy: narrowing casts, truncation, or more than 5% nulls introduced.
7. One or more plausible competing sources exist.

A mapping that fails a spec-validity check is `blocked`, gets no score, and cannot execute.

### Routing in assisted mode

| Condition | Status |
| --- | --- |
| Spec validity fails | `blocked` |
| Any mandatory condition | `needs_review` |
| Score of 75 or more, no mandatory condition, and verifier, signature and transform all assessed | `provisionally_accepted` |
| Everything else | `needs_review` |

In strict mode every non-blocked mapping is `needs_review`. In both modes, execution needs final approval of the whole spec version.

### Review priority (separate from confidence)

The review queue is sorted by a separate ranking. Blocked items come first, then mandatory items ordered by criticality, then the rest by `(100 − evidence score) × impact`. Impact is 3 for keys and relationships, 2 for business-critical fields and 1 otherwise. This ranking expresses where human attention pays off; it is not a confidence.

### Confident mapping, dirty data

Data-quality failures never lower the evidence score. When a confident mapping's transform fails on a small, patterned subset (empty strings, a sentinel such as `"None"`, an extra date format), the system suggests a refinement such as `null_if` or an added format. Bad rows are quarantined or warned according to the rules, and the report attributes them to data, not to the mapping.

## Evaluation

The five modes stay (open-ended design, fixed-target matching, transformation correctness, objective fulfilment, end-to-end correctness), but the first reference suite is small enough to write in about 3 hours. It is written on December 8, after the profiler exists and before any prompt is tuned.

### Initial reference suite

| Artifact | Initial size | Feeds |
| --- | --- | --- |
| Reference mappings (source path, target concept, type, transform) | 20 to 30 | Fixed-target accuracy, error recall, flag precision |
| Golden records with hand-written expected silver rows | 10 to 15, chosen for edge cases | Transformation correctness |
| Business objective with reference questions and expected answers | 1 objective, 3 to 5 questions | Objective fulfilment |
| Drift scenarios with expected verdicts | 3: added field, renamed field, numbers stored as strings | Drift handling |
| Injected data-quality fault categories | 4: out-of-range values, nulls in required fields, duplicate keys, unparseable values | Quality-check recall |
| Non-LLM baseline | 1: name similarity plus type compatibility, in fixed-target mode | Whether the AI adds value |

Formats (§21):
- **Committed under `eval/yelp/`** (structure, ids and synthetic values only):
  - `reference_design.json`: a `TargetDesign` that fixed-target mode feeds to L4,
  - `reference_mappings.yaml`: target, source paths or `no_match`, a coarse transform class, acceptable alternatives,
  - `faults.yaml`: injected by a seeded script,
  - `drift_scenarios.yaml`.
- Records are referenced by occurrence: the frozen file's sha256 plus `_source_position`, resolved to the current migration's `_ingest_id` when evaluating (§21). `_ingest_id` alone would change with each migration's `source_id`, and `_record_hash` alone is shared by identical records.
- **Yelp golden records** live in `data_dir/eval/yelp/golden_records.yaml`. The freeze commit records their sha256 to prove they predate prompt tuning. Only the synthetic fixture's golden records are committed.
- **Scoring:**
  - A mapping is correct when the source path (or `no_match`) matches and its operator chain contains the class's required operators.
  - Golden records are scored cell by cell.
  - The name baseline is scored the same way, with its similarity threshold fixed at 0.5.

Expansion order once P0-core passes: a second objective; more mappings and golden records; a flatten-and-explode design baseline; the full perturbation catalogue; Open Food Facts; USGS.

### Honesty rules

- The hand-written M1 spec is a development artifact. It is never shown as evidence of agent accuracy. The reference mappings are labels written separately, before prompt tuning, and frozen with a timestamped commit.
- Lineage alignment proposes candidate matches between designs. A person confirms semantic equivalence: shared source lineage alone does not prove two columns mean the same thing (age and date of birth can share a source).
- Review-effort results are labelled **simulated (oracle review)**: the reference labels play the reviewer. Measured human performance is reported only from actually timed sessions.
- Time savings: observed timings (your own, with dates) are kept apart from commercial projections, which are labelled as assumptions.
- Results say whether LLM outputs were live or replayed. Held-out results come from one run on a frozen commit, and any later fix is reported separately.
- Small samples are reported as counts ("22 of 26") with the sample size, never as bare percentages.
- The baseline's similarity threshold (0.5) is fixed before any results and never tuned afterwards.
- Error recall and flag precision are computed on assisted-mode runs only, and the report states the mode.
- Committed evaluation results (`eval/results/`) contain counts and metadata only: numerator, denominator, live and replayed call counts, commit, prompt versions. Detail on failing examples goes to `data_dir`.

### Metrics by tier

| Metric | Mode | Tier |
| --- | --- | --- |
| Pipeline completes; ledger invariants hold; rerun logically equivalent | End-to-end | P0-thin (basic), P0-core (full) |
| Fixed-target mapping accuracy, agent against baseline | Matching | P0-core |
| Golden-record cell accuracy | Transformation | P0-core |
| Injected-fault detection recall | End-to-end | P0-core |
| Drift verdicts correct on the 3 scenarios | End-to-end | P0-core |
| Error recall and flag precision (simulated review) | Confidence | P0-core |
| Automated coverage and accuracy of provisionally accepted mappings | Confidence | P0-full |
| Accuracy against review effort, against random ordering (simulated) | Confidence | P0-full |
| Variance across 2 to 3 live design runs | All | P0-full |
| Design coverage and structural soundness checks | Design | P0-full |
| Objective question answerability | Objective | P0-full (1 objective), P1 (2 objectives) |
| Generalisation: Open Food Facts, then USGS held out | Design, end-to-end | P1 |

## UI strategy

One Streamlit app exists from M0 and grows a section at a time. Every section shows real artifacts from the workspace or says plainly that it is not built yet. There are no mock mappings and no fabricated results.

| Milestone | What the app gains |
| --- | --- |
| M0 | Dataset picker (from `data_dir`) or upload, optional objective box, "New migration" button, migration and run listing |
| M1 | "Run pipeline" (Spark as a subprocess, blocking behind a spinner), the quality report, row counts and 20-row previews of published bronze, silver and gold tables. The spec is labelled "Hand-written spec (development)" |
| M2 | Profile view, objective confirmation and assumptions, AI design view (entities, grain, keys, gold, validation findings with re-run, abandon or override), spec as YAML, generated code viewer, a live or replayed badge per artifact. Long work runs as jobs that the page polls |
| M3 | Mappings table with status, evidence score, coverage and mandatory-review reasons; approve and reject; approve-all-provisional; pending actions and "Save review"; final spec approval with its preconditions |
| M4 | Drift section (batch verdict, changed paths, rename candidates, blocked tables and the resulting partially published run); evaluation section reading the evaluation report |
| P0-full | Edit a mapping, quarantine inspector, ledger summary per table |
| P1 | Before-and-after sample pairs per mapping, side-by-side objective comparison, run history |

The app is one Streamlit app using `st.navigation`, with these pages: Migrations, Source & Profile, Objective, Design, Mappings & Review, Code, Runs & Report, Drift, Evaluation. Pages that are not built yet say so.

The UI calls only the service layer (an import-lint test enforces it); it holds no business logic and never holds a Spark session. A capability lands first as a service function with a CLI command and a test, then as a section, so the frontend can never block the backend.

## Priority tiers

Five tiers, each leaving a working system. Hours are focused human hours with heavy Claude Code assistance, covering prompting, reading generated code, debugging and testing. They are estimates with roughly ±30% uncertainty. Feature ids (T01 to T52) replace the F-ids of the detailed design tab and are the intended ticket order.

| Tier | Delivers | Est. hours |
| --- | --- | --- |
| P0-thin | Raw JSON to bronze, silver, gold and a quality report from a hand-written spec, visible in the UI | about 16.5 (12 before Dec 7 decisions) |
| P0-core | Assignment-complete AI agent: profile, objective, AI design, AI mapping, verification, scoring, review, nested data, drift basics, honest evaluation | about 35.5 (33 before Dec 7 decisions) |
| P0-full | Robust POC: editable review, design revision, all JSON shapes, hardening, fuller confidence evaluation | 12 to 14 |
| P1 | Differentiators: intelligent drift remap, Open Food Facts, second objective, evidence UI, held-out USGS run | 20 to 24 |
| P2 | Stretch: Databricks, model comparisons, self-consistency, lineage view, richer gold, Lakeflow | 25+ |

### P0-thin

| ID | Feature | Depends on | Hours |
| --- | --- | --- | --- |
| T01 | Environment smoke test (Spark, Delta, Java) through both launch paths (`python run_pipeline.py` and `run.sh`); pinned dependencies with uv (exact ruff and Streamlit pins); repo skeleton (§2); `dma.yaml` and `.env`; `dma.runtime` session factory; CLI entry point; both SDKs' `parse` APIs verified; Makefile and pre-push hook | none | 2.5 |
| T02 | Minimal Streamlit app: dataset picker (from `data_dir`) or upload, objective box, "New migration", list migrations and runs | T01 | 1 |
| T03 | Synthetic fixtures: Yelp-like 50 records with a planted-case sidecar, and a generic nested 20-record fixture (§15); seeded Yelp sample extraction script writing to `data_dir` | T01 | 1.5 |
| T04 | Spec models: full skeleton with optional P0-core fields (§6), path model (§7), operator union, GoldTable model with feature gating, rules | T01 | 2 |
| T05 | JSON Lines record reader writing the Parquet landing (positions, `_src_ordinal`, `_ingest_id`, `_record_hash`, `_parse_error`); idempotent batch registration with hashing and manifest; `infer_schema` job writing the source contract; raw-only bronze writer | T03, T04 | 2.5 |
| T06 | Minimal `ops.py` with `try_*` semantics: identity, cast, trim, null\_if, to\_boolean; app registry with type rules, lossy and intentional-null flags; parity test | T04 | 1 |
| T07 | Hand-written Yelp development spec: `origin: hand_written`, mappings `approved` by `hand_written`, dedup on the root entity | T04 | 0.5 |
| T08 | Code generator (§12): Jinja templates and chain helpers emitting step columns, vendored `dma_runtime` with VERSION, pinned `ruff format`, `code_hash`; subprocess executor; migration run folder with staging; golden-file test; end-to-end test from another working directory | T05, T06 | 3 |
| T09 | Silver build order (§9): parse gate, `transform_failed`, null-safe rules (not\_null, unique, range), quarantine per entity, dedup, ledger invariant 1 per executed table, single-entity gold aggregate; per-table status, `published.json`, exit codes | T08 | 1.5 |
| T10 | `report.json` written by the generated package; UI rendering behind a spinner; derived run status; previews of published tables | T02, T09 | 1 |

### P0-core

| ID | Feature | Depends on | Hours |
| --- | --- | --- | --- |
| T11 | Generic profiler on the contract's paths and types: stats on the design sample, top values, embedded-string detection, `all_null`, candidate keys, `schema_fingerprint`, `profile_id`; tested on the generic fixture | T05 | 2.5 |
| T12 | LLM client (§16): both SDKs, native structured outputs with forced-tool fallback, versioned prompt files, per-stage config, call log with resolved model id, cache with full identity and three modes, `max_parallel_calls`, cassette format and guards | T01 | 1.5 |
| T12b | Job runner (§13): detached jobs with atomic status files and per-job logs, PID lock file per migration, `st.fragment` polling, CLI `--detach` | T12 | 1 |
| T13 | Reference evaluation suite in the §21 formats, written by hand before prompt tuning; Yelp golden records in `data_dir`, with their sha256 committed | T11 | 3 |
| T14 | Spec models extended: objective, design versions, design validation (including override), evidence, score, review state, buffered approvals log, `rejected_gold`, `unanswered_questions` | T04 | 1 |
| T15 | L1 objective framing, including critical fields and assumptions; three candidates when no text is given; objective confirmation gate | T11, T12, T14 | 1 |
| T16 | L2 silver design; static design validator (naming, references, coverage) with 2 repairs; design-validation `sample_execute` data checks; re-run, abandon or override on failure; no M2 shim | T15 | 3.5 |
| T17 | Nested-data operators: explode via posexplode, split\_to\_array, parse\_embedded (JSON and Python literal, with an unknown-keys diagnostic column), get\_field, parse\_timestamp, map\_values, regex\_extract, coalesce; ledger invariants 2 and 3 | T09 | 3 |
| T18 | L4 mapping (discriminated-union output with the `{op, args}` fallback in the LLM layer), spec-validity checks and bounded repair (2 retries) | T16, T17 | 3 |
| T19 | L3 gold design and gold validator, including many-to-one join validation; `rejected_gold`, `unanswered_questions`, generated join row-count fail rule | T16 | 2 |
| T20 | Sample execution through `ops.py`: signal computations (§18), candidate pre-filter and chunked execution, L5 pair selection; L5 verification (OpenAI) | T18 | 3 |
| T21 | Evidence score, coverage, mandatory conditions, routing, review priority; thresholds as config constants | T20 | 1.5 |
| T22 | Review: approve, reject, approve-all-provisional committed per "Save review"; rejection semantics; final spec approval with preconditions; versioning | T21, T10 | 1.5 |
| T23 | UI pages for profile, objective, design, code, mappings and review | T22 | 2 |
| T24 | Drift basics (contract J): contract diff at batch registration, path classes, rename candidates, blast radius, batch verdicts, `blocked_tables`, widened parse schema; 3 scenario batches from the sample and the fixture; widened-batch no-new-nulls test | T11, T08 | 2.5 |
| T25 | Evaluation harness (§21): fixed-target mode, name baseline, golden records, injected faults, drift verdicts, error recall and flag precision (assisted mode); count-only results | T13, T21, T24 | 2.5 |
| T26 | Repeatable demo run (`demo.sh`: design replayed from `data_dir` cassettes, live pipeline, drift batch), demo script, limitations log | T25 | 1 |

### P0-full

| ID | Feature | Depends on | Hours |
| --- | --- | --- | --- |
| T27 | Editable review: change source or transform, re-run sample evidence, new version | T22 | 2 |
| T28 | Bounded design revision (contract E) | T18 | 2 |
| T29 | `json_array` and `json_document` record formats | T05 | 1.5 |
| T30 | Failure handling: resumable stages, clear failed-run states, LLM error paths | T22 | 1.5 |
| T31 | More operators: unit\_convert, date\_part, surrogate\_key, concat | T17 | 1 |
| T32 | Confidence evaluation: automated coverage, accuracy of provisional accepts, review-effort curve against random (simulated), variance over 2 to 3 live runs | T25 | 2 |
| T33 | Flatten-and-explode design baseline and design structural checks | T25 | 1.5 |
| T34 | Quarantine inspector, ledger summary, rerun-equivalence test | T23 | 1.5 |

### P1 (in priority order)

| ID | Feature | Depends on | Hours |
| --- | --- | --- | --- |
| T35 | Intelligent drift remap: rename and move candidates by value signature, L6 patch, approval, partial runs by blast radius | T24, T22 | 5 |
| T36 | Open Food Facts: sample, map-like struct detection, generic fixes logged, results reported as development generalisation | T25, T29 | 5 |
| T37 | Review-effort and automated-coverage evaluation expanded across datasets | T32 | 1.5 |
| T38 | Second objective on Yelp: reference questions, comparison view, answerability for both | T19, T23 | 3 |
| T39 | Evidence UI: before-and-after pairs, score breakdown, run history | T23 | 2.5 |
| T40 | Expanded design and objective-fulfilment evaluation | T33, T38 | 2 |
| T41 | USGS held-out run on a frozen commit | T29, T36 | 2 |

### P2 (backlog, unordered)

T42 Databricks Free Edition deployment and notebook export · T43 model comparisons, including a single-provider run · T44 self-consistency or majority voting, only if T32 shows instability · T45 column-level lineage view · T46 richer gold: calculated metrics, time buckets, several joins · T47 Lakeflow declarative pipeline backend · T48 existing target schema as product input · T49 source documentation input · T50 learning from approved corrections · T51 reviewed `custom_expr` escape hatch · T52 calibration analysis, slowly changing dimensions, Spark-native reader.

## Milestones and acceptance criteria

Each milestone is done only when every criterion passes on your machine. Each one leaves a system you can demonstrate.

1. **M0: Environment and skeleton** (T01 to T03, about 5 h)
   - A smoke job writes and reads a Delta table locally, through both `python run_pipeline.py` and `run.sh`; versions are pinned in `uv.lock`. Or the Parquet fallback is recorded as a decision.
   - The Streamlit app launches and creates a migration folder.
   - Both synthetic fixtures and the planted-case sidecar exist. The seeded 2,000-record Yelp sample exists in `data_dir`, or is pending its download.
   - Both SDKs return a structured output for a trivial Pydantic schema through their `parse` APIs.
2. **M1: P0-thin vertical slice** (T04 to T10, about 11.5 h)
   - From the UI, one click runs bronze, silver and gold on the fixture and on the 2,000-record sample.
   - The generated package runs standalone with `python run_pipeline.py`, both from its own folder and from another working directory.
   - A test proves two identical records share `_record_hash` and differ in `_ingest_id`.
   - An injected out-of-range value and an injected null are both quarantined, and neither disappears.
   - A malformed line is quarantined as `parse_error`. A planted malformed value gives `transform_failed`. A duplicate key is counted as `deduplicated` in the ledger, and `unique` without a dedup policy fails its table.
   - Ledger invariant 1 holds. A tripped fail-severity rule leaves that table `failed` and unpublished, its dependants `blocked`, and the run status derived from the tables, with the matching exit code.
   - The report shows layer row counts, rule results and quarantine reasons.
3. **M2: Functional AI agent** (T11 to T19 and T12b, about 21.5 h)
   - With no hand-written spec, the agent produces an objective, a silver design with at least two entities (one exploded child), a gold table citing objective questions, and mappings.
   - The spec validates; the generated pipeline runs and publishes.
   - Every source path is mapped, excluded or unsupported, with a reason.
   - The design validator rejects a planted naming collision and a planted coverage gap. A failed data check offers re-run, abandon or override.
   - Long-running stages run as jobs the UI polls.
   - Cache replay reproduces the spec byte for byte, and every call is logged.
   - The reference suite was committed before any prompt tuning.
4. **M3: Trust and review** (T20 to T23, about 8 h)
   - Every mapping shows its verifier verdict, evidence score, coverage and any mandatory-review reasons.
   - Keys, relationships and critical fields are always `needs_review`. A deliberately wrong mapping in a test is flagged.
   - Each review action appends an approvals-log entry; "Save review" commits one new spec version.
   - Execution refuses to start without final spec approval. Final approval is refused while a key or non-nullable column is left without an executable mapping.
   - The UI shows mappings, ledger summary and quarantine counts from the real run.
5. **M4: P0-core, assignment complete** (T24 to T26, about 6 h)
   - On the 3 drift batches: the additive batch runs; the rename and the type change are flagged; affected tables are blocked; unaffected tables publish, and the run is `partially_published`.
   - A widened batch publishes with no new nulls compared with the source values.
   - The evaluation report contains, each with counts and live or replayed labels: fixed-target accuracy (agent against baseline), golden-record cell accuracy, injected-fault recall over 4 categories, and error recall and flag precision (simulated, assisted mode). Committed results contain counts and metadata only.
   - The demo script runs end to end twice from a clean start in under 10 minutes.
   - The limitations log is written. **This is a legitimate submission.**
6. **M5: P0-full** (T27 to T34, about 13 h)
   - A reviewer edit re-runs evidence and creates a version.
   - A planted non-unique key triggers exactly one scoped design revision.
   - JSON array and GeoJSON inputs ingest correctly.
   - The confidence evaluation adds coverage, accuracy of provisional accepts and the simulated review-effort curve against random ordering.
   - A rerun-equivalence test passes.
7. **M6: P1** (T35 to T41, about 21 h)
   - The rename scenario is remapped after approval, with only affected tables rerun.
   - Open Food Facts completes with no Yelp-specific code; fixes are logged as generic.
   - Two objectives produce different gold tables that each answer their own questions.
   - The USGS run is executed once on a frozen commit and reported as-is.
8. **M7: P2** - backlog items as time allows; none are planned before the presentation.

## Schedule and effort

P0-core fits only with about 10 focused hours a day from December 8 to 11 and no major environment surprises. The plan therefore freezes code on the night of December 11, keeps the morning of December 12 as a blockers-only buffer, and protects the rest of December 12 and all of December 13 for the presentation.

&#91;embedded content: build schedule · 7 to 14 December 2026\]

The two fixed dates are the code freeze on the night of December 11 and the presentation on December 14. The shaded days take no new features.

After the December 7 implementation decisions, the plan needs about 52 focused hours against 40 to 42 available: M0 is about 5 h against a 4 h evening, and M1 about 11.5 h against a 10 h day. The day plan is unchanged, so the fallback cuts below are expected to trigger, starting with the deferrable P0-thin items in the Tuesday row.

| Day | Focused hours | Planned work | End-of-day checkpoint |
| --- | --- | --- | --- |
| Mon 7 Dec (evening) | 4 | M0: T01 to T03; start the Yelp download | Spark and Delta smoke test passes; app launches; both SDKs return structured output |
| Tue 8 Dec | 10 | M1: T04 to T10 (about 11.5 h); any M0 carry-over | **P0-thin works end to end in the UI** |
| Wed 9 Dec | 10 | T11, T12, T13 reference suite (morning, before prompts), T14, T15, T12b, start T16 | Profile, objective and a first AI design exist |
| Thu 10 Dec | 10 | T16 to T19 | **M2: AI-designed spec drives a published run** |
| Fri 11 Dec | 10 to 11 | M3: T20 to T23; M4: T24 to T26 | **P0-core passes; code freeze at night** |
| Sat 12 Dec | 4 + 6 | Morning: blockers only, no features. Afternoon: code walkthrough, final evaluation run on the frozen commit, slides | Evaluation numbers final |
| Sun 13 Dec | 8 | Pitch, demo rehearsal (3 times), screen recording as fallback, Q&A preparation | Demo recording saved |
| Mon 14 Dec | none | Present | none |

### Effort by tier

| Scope | Focused hours | Fits before the presentation? |
| --- | --- | --- |
| P0-thin | about 16.5 | Only with the Tuesday deferrals; otherwise it spills into December 9 |
| P0-thin + P0-core | about 52 | No, not at full pace alone; the fallbacks are part of the plan |
| + P0-full | about 65 | No; individual items only if milestones finish early |
| + P1 | about 86 | No; at most T35 (drift remap) if a full day is gained |
| + P2 | 100+ | No |
| Presentation work | 16 to 18 | Reserved December 12 and 13 |

What Claude Code does not speed up: Spark and Java environment debugging, writing the reference suite by hand, judging prompt outputs on real data, and reading the code well enough to explain every line on stage. Running two Claude Code sessions in parallel (for example, UI sections alongside operators) can save wall-clock time, but every change still needs your review.

## Fallbacks and stopping points

Each checkpoint has a pre-agreed cut, so slipping never means improvising at midnight. The hard stop is **noon on December 12**: whatever works then is what gets presented, and the rest moves to "what we would build next".

### Never cut

These cover every explicit requirement: an end-to-end run; generated, inspectable PySpark; nested-data handling; quality checks with a report; a confidence score with review flags; at least one drift scenario; at least one honest accuracy number against a baseline; a limitations slide.

### Cuts by checkpoint

| If at this checkpoint | You are behind because | Cut this (hours saved) |
| --- | --- | --- |
| Mon 7 Dec, after 1 h on Delta | Delta or Java setup fails | Switch to Parquet behind the same writer; retry Delta on Saturday morning only if trivial |
| Tue 8 Dec, evening | P0-thin not running | Defer the codegen golden-file test, the `run.sh` smoke test (and its M0 criterion) and the pre-push hook (about 1 h). Run from the CLI with the UI only reading reports (1 h); gold reduced to one `count` (0.5 h). Do not start AI work until the slice runs |
| Thu 10 Dec, evening | M2 incomplete | Gold design without joins (1 h); silver limited to the root entity plus one exploded child (1.5 h); one repair retry instead of two (0.5 h); reference suite reduced to 15 mappings and 8 golden records (1 h) |
| Fri 11 Dec, 14:00 | M3 incomplete | Keep mandatory-review rules and the evidence score; drop the review-priority ranking (0.5 h); approve and reject from the CLI, with the UI read-only (1 h) |
| Fri 11 Dec, 20:00 | M4 at risk | Drift with 2 scenarios: additive runs, rename flagged (0.5 h). Evaluation limited to fixed-target accuracy against the baseline, golden records, and error recall and flag precision from the same labels (1 h) |

### Coherent stopping points

1. **S1, P0-thin only:** deterministic pipeline, report and UI from a hand-written spec. It runs, but it is not an AI agent. Present only if everything else fails.
2. **S2, M2 reached:** AI design and mapping drive real runs. Add the mandatory-review flags (keys, critical fields, unsupported transforms) for about 1 hour, so confidence and flagging exist even without the verifier.
3. **S3, M3 reached:** everything except drift and measured evaluation. Add a minimal schema diff (1 h) and the golden-record check (1 h) to cover changing data and accuracy.
4. **S4, P0-core:** the target. All explicit requirements met with measured results.

## Requirements and rubric coverage at P0-core

Every explicit assignment requirement is met by P0-core (milestone M4). Later tiers strengthen the score but add no missing requirement.

### Assignment requirements

| Requirement | Met by | Shown in the demo as |
| --- | --- | --- |
| Read the data and figure out its structure | T05, T11 | Profile view: paths, types, nulls, embedded strings, candidate keys |
| Suggest a bronze, silver and gold design | T15, T16, T19 | AI design view with entities, grain, keys and objective-linked gold |
| Write working PySpark or Delta Live Tables code | T08, T17, T18 | Generated package opened in the app, then run standalone |
| Quality checks: missing values, wrong ranges, duplicate keys | T09, T17 | Quarantine reasons and rule results in the report |
| Confidence per mapping; unsure ones flagged for a person | T20, T21, T22 | Mappings table with evidence score, coverage, mandatory reasons, approve and reject |
| Public data only | T03 | Yelp sample (terms checked); synthetic fixtures in the repo |
| Runs on Databricks Free Edition or local Spark | T01, T08 | Local Spark and Delta |
| Handles nested and changing data | T17, T24 | Exploded child entity, parsed embedded attributes, drift batch verdicts |
| Accuracy measured honestly | T13, T25 | Evaluation slide: counts, baseline, live or replayed labels, simulated review labelled |
| Live demo from raw data to quality report | T10, T26 | Demo script under 10 minutes |
| Limits and next steps | T26 | Limitations log, plus T27 to T52 as the roadmap |

### Grading rubric

| Criterion (weight) | P0-core evidence | Strengthened by |
| --- | --- | --- |
| Working pipeline (30%) | Click-to-report run in the UI; standalone generated code; per-table published, failed or blocked status; rerun equivalence | T30, T34 |
| Data engineering (25%) | Nested operators, record ids, null-safe rules, quarantine, ledger with mixed outcomes, drift verdicts | T28, T29, T35, T36 |
| Accuracy (20%) | Fixed-target accuracy against baseline, golden records, injected-fault recall, error recall and flag precision, all with counts | T32, T33, T36, T40, T41 |
| Sales pitch (15%) | Clear buyer (consultancies and platform teams), objective-driven gold, observed timings kept apart from projections | T38 (two objectives) |
| Presentation (10%) | Rehearsed script, recording fallback, explicit limits | T39 (evidence UI) |

## Sources

- [Yelp Open Dataset page](https://business.yelp.com/data/resources/open-dataset/): download size and educational-use description
- [Open Food Facts: reusing the data (ODbL)](https://wiki.openfoodfacts.org/Reusing_Open_Food_Facts_Data) and [data exports](https://lu-lb.pro.openfoodfacts.org/data)
- [USGS ComCat event fields (GeoJSON output)](https://earthquake.usgs.gov/data/comcat/event-fields.php)
- [OpenAI models page](https://developers.openai.com/api/docs/models): current flagship tiers
- [Delta Lake 4.0.1 release](https://delta.io/blog/2026-01-09-delta-lake-4-0-1): Spark 4.0.1 compatibility fix
- Research rationale and earlier Databricks references: see the detailed design tab
