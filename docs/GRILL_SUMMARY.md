# Shared understanding: P0-thin and P0-core implementation contracts

Dec 7, 2026. Output of the grilling session on `docs/PLAN.md`. This document settles what PLAN left ambiguous for implementing P0-thin (T01–T10) and P0-core (T11–T26). It does not reopen PLAN's architecture decisions. These decisions are folded into PLAN.md (see `docs/PLAN_CHANGES.md`); this document keeps the fuller detail. Each numbered section has a matching ADR in `docs/adr/`; terms are defined in `GLOSSARY.md`.

## 1. Migration and run (ADR-0001)

- A **migration** is the long-lived container: one source, its batches, objective versions, spec versions, the approvals log, the LLM call log and jobs. The UI button is "New migration", not "create run".
- A **run** is one execution of spec vN on batch B. It is immutable.
- Workspace (gitignored, path set in `dma.yaml`):

```
workspace/
  llm_cache/<cache_key>.json            # global; the only shared folder
  migrations/<migration_id>/
    migration.json  llm_calls.jsonl  approvals.jsonl  lock
    batches/<batch_id>/{manifest.json, raw/ (uploads only), landing/, contract.json, drift_report.json}
    profiles/<profile_id>.json
    objectives/v001.json …
    specs/v001.json …
    jobs/<job_id>.json, <job_id>.log    # from M2
    runs/<run_id>/{run.json, spec.json, generated/, staging/{bronze,silver,gold,quarantine,ledger}/,
                   report.json, published.json}
```

## 2. Repo layout and tooling (ADR-0002)

- `uv` + `uv.lock`, Python 3.11, `ruff` (pinned exactly), `pytest`, Typer CLI (`dma`), Streamlit (pinned to a version with `st.fragment(run_every=…)`).
- One config file: `dma.yaml`, holding the workspace path, `data_dir`, per-stage LLM settings, the price table, sample sizes, `table_format: delta|parquet`, `review_mode`, cache mode, `max_parallel_calls` and scoring thresholds. Secrets come from `.env` only.
- `src/dma/`: `cli.py`, `config.py`, `workspace.py` (the only file-I/O module), `service/`, `spec/` (Pydantic models and operator registry), `ingest/`, `profile/`, `llm/`, `agent/` (+ `prompts/`), `runtime/`, `codegen/`, `jobs/`, `executor.py`, `eval/`, `ui/app.py`, plus `doctor.py` and `smoke.py` for the environment commands, which bypass `service/` (ADR-0002 amendment).
- `dma.runtime` gets vendored into every generated package and imports only `pyspark`, delta-spark's `delta` helper (for `configure_spark_with_delta_pip`) and the standard library: `ops.py`, `reader.py`, `rules.py`, `session.py`, `ledger.py`, `io.py`.
- Also at the top level: `examples/` (synthetic fixtures, hand-written dev spec), `eval/` (committed reference suite), `scripts/`, `tests/`.

## 3. Where Spark runs (ADR-0003)

- All Spark work runs in short-lived subprocesses that write JSON artifacts: `run_pipeline` (the generated package), `infer_schema`, and `sample_execute` (two modes: design validation and post-mapping evidence).
- Pure Python, no JVM: the record reader, the profiler, every validator and the repair-loop validity checks.
- `infer_schema` runs `spark.read.json` with `samplingRatio=1.0` over the full batch, using only landing rows where `json.loads` succeeded, and writes the **source contract** (schema JSON + fingerprint). The profiler takes paths and types from the contract and computes stats on the 2,000-record design sample only. There is one type system.
- The shared session factory in `dma.runtime/session.py` sets: UTC session timezone, `local[*]`, Spark UI off, WARN logs, `spark.sql.caseSensitive=true`, Delta via `configure_spark_with_delta_pip`. It zips `dma_runtime` and ships it to workers with `addPyFile` (needed for Python UDFs).
- Standalone criterion: `python run_pipeline.py --config config.yaml` from the package folder, with the shipped `requirements.txt`. `run.sh` (`spark-submit --packages io.delta:delta-spark_2.13:4.0.1`) ships and is smoke-tested in T01, but it is not the demo path.

## 4. Transform failures under ANSI (ADR-0004)

- ANSI mode stays on. Ops use `try_*` functions and never raise on bad values.
- Each mapping's chain is generated as intermediate **step columns** (`_<mapping_id>_s0`, `_s1`, …). A step fails if its input is not null, its output is null and the op is not marked intentional-null in the registry (`null_if`, `map_values` with a null default).
- Any failed step quarantines the row with rule `transform_failed:<mapping_id>:<op>`. The step columns are dropped afterwards.
- `sample_execute` computes per-step failure counts with the same generated expressions.
- `parse_embedded` counts keys missing from its DDL schema into a diagnostic column instead of dropping them silently (this feeds the P1 "soft contract").

## 5. Reader, landing and bronze (ADR-0005)

- `dma.runtime/reader.py` is pure Python and deterministic. It runs (a) at batch registration (`dma batch add`), writing `batches/<id>/landing/`, and (b) inside generated `bronze.py` as a fallback, when `config.yaml` has no landing folder with a matching `batch_id`. A test asserts that both paths produce identical `_ingest_id`s.
- Landing format: Parquet written with pyarrow in chunks.

| column | type | notes |
|---|---|---|
| `_source_file` | string | relative to the manifest root |
| `_source_position` | string | `L000123` for jsonl; later `features[17]` |
| `_src_ordinal` | long | numeric sort key |
| `_ingest_id` | string | sha256(source_id, file content hash, position) |
| `_raw` | string | exact record text |
| `_record_hash` | string, nullable | sha256 of canonical JSON; null if unparseable |
| `_parse_error` | string, nullable | set by the reader |

- **The reader decides `_parse_error`** (`json.loads` fails, or the record isn't an object). Unparseable rows are quarantined in every silver table with rule `parse_error`.
- **Bronze persists raw text and metadata columns only** (landing columns + `_batch_id`, `_run_id`, `_ingested_at`). It does not persist a parsed struct, because Delta rejects column names that differ only in case and some special characters.
- Silver parses `_raw` in memory with `from_json` (PERMISSIVE) against the run's parse schema (by default `contract_schema.json`; see §19 for drift runs) and caches the parsed DataFrame once per run. A type mismatch against the contract becomes a null field. That shows up as `transform_failed` or drift, never as a parse error.

## 6. Spec shape (ADR-0006)

```
MigrationSpec
  model_version, spec_version, parent_version, status: draft|in_review|approved|superseded
  origin: hand_written|agent|reference
  source: {source_id, record_format: jsonl, contract_id, schema_fingerprint}
  objective_ref?                                   # P0-core
  design: TargetDesign {design_version, validation?: {status: passed|failed|overridden, findings, reason?, who?},
                        entities: [Entity], gold: [GoldTable], rejected_gold: [...], unanswered_questions: [...]}
  mappings: [Mapping{mapping_id, target: "entity.column", design_version, source_paths,
                     transform: [OperatorCall], unsupported?, rationale?, alternatives?,
                     proposer_confidence?, evidence?, score?, review}]
  rules: [QualityRule{rule_id, target, kind, params, severity: warn|quarantine|fail, allow_null, origin, rationale}]
  source_dispositions: [{path, status: unmapped|excluded|unsupported, reason}]
  change_log: [...]
```

- Design and mappings are separate collections. Mappings are a flat list linked by `target` + `design_version`.
- There is no bronze section: bronze is generic and derived from `source` + the contract.
- T04 builds the whole skeleton. P0-core fields are optional with defaults, so the hand-written spec stays valid.
- Mappings in the hand-written spec carry `review.status=approved, reviewer="hand_written"`.
- **Eligible to execute** = `review.status ∈ {approved, provisionally_accepted, edited}` **and** final approval at spec level. Nothing else runs; there is no special case.
- `mapping_id` and `rule_id` (`m-001`, `r-001`) are assigned in code, never by the LLM.

## 7. Paths and the contract fingerprint (ADR-0007)

- A path is a list of segments in the model. Its display string is dotted, with backtick quoting for any segment that isn't `[a-z_][a-z0-9_]*`. A validator also accepts the string form.
- `x[]` is an array element. `@elem` (and `@elem.field`) refers to the element of the entity's own `explode`. Every other path is absolute from the record root.
- Codegen resolves paths as `F.col("_parsed")[seg][seg]…` and never builds dotted strings.
- Fingerprint = hash of the sorted set of (path, Spark simple type), including element paths (`x[]`, `x[].field`) with their own types. Fields that are all null in a batch are marked `all_null`.
- Paths inside embedded strings are never contract paths; a mapping reaches them through `parse_embedded` + `get_field`. Drift inside embedded strings goes in the limitations log (P1 option: a soft contract of keys seen in parsed samples).

## 8. Operators (ADR-0008)

- The spec form is a discriminated union on `op`, with typed args per op. If one provider can't handle the schema, the LLM layer falls back to `{op, args}` and validates against the registry. That fallback never reaches the spec.
- The registry lives in the app (`dma/spec/operators.py`): args model, accepted input types, output-type function, lossy flag, intentional-null flag, catalogue text, example. `ops.py` stays pure PySpark. A parity test checks registry ↔ `ops.py` names and parameters.
- **Chain semantics:**
  - The input is `source_paths[0]`. With several paths, the first op must be multi-input (`coalesce`, later `concat`).
  - Each op receives the previous op's output, and an empty chain means identity.
  - The final type must equal the target type exactly; there is no implicit cast.
- `get_field(path)` is added to T17. `parse_embedded` takes its output schema as a DDL argument inferred at design time.

## 9. Silver build order (ADR-0009)

1. Parse gate (`parse_error` → quarantine).
2. Row source: root, or `posexplode_outer` + filter, so empty or null arrays give `expected_rows = 0`.
3. Mappings → step columns → `transform_failed:*`.
4. Row rules (`not_null`, `range`, `accepted_values`, `regex`), null-safe as in contract H.
5. Split: any transform failure or quarantine-severity rule sends the row to `quarantine/<entity>` (one quarantine table per entity) with `_ingest_id`, `_rule_ids` (**all** failed rules), `_reason`, the typed values that could be computed, and `_raw`. Warn failures are counted.
6. Dedup on surviving rows by the entity's `dedup` policy (default keys = PK, `keep: first_by_src_ordinal`). Losers count as `deduplicated` against their own `_ingest_id`; the survivor carries `_merged_ingest_ids`.
7. Table rules after dedup. `unique(pk)` is a post-condition. Without `dedup`, a violation fails the table by default (PK severity `fail`). At `quarantine` severity, every row sharing the key is quarantined as `unique:<cols>`. Duplicates are never silently resolved.
8. Counts and the ledger.

Tolerance-based escalation is P0-full. The dev spec declares `dedup` on the root entity. A test entity without `dedup` proves that `unique` fails the table.

## 10. Per-table publishing (ADR-0010)

- Table status is `published | failed | blocked`.
  - `failed`: its own fail rule or a ledger invariant tripped.
  - `blocked`: drift excluded it before the run, or a dependency did not publish.
- Dependencies: gold → its source silver (and join dimension); child entity → its declared FK parent. Published children never reference an unpublished parent.
- A ledger invariant breach fails that table and its dependants. Invariants are evaluated only for tables that executed. Blocked tables are reported as "not processed: N records".
- Run status: `published` (every table published), `partially_published` (≥ 1 published), `failed` (none published, bronze failed, or the ledger could not be written).
- The generated package decides. `reconcile.py` writes `report.json` and `published.json` (per table: status, row count, content hash over sorted rows excluding volatile columns, path). Nothing is copied. Exit codes: 0 published, 2 partially_published, 1 failed or crashed. The app's executor records the exit code and timings in `run.json`.
- Gold reconciliation in P0-thin: grain uniqueness, plus one control total (filtered silver `count(*)` = sum of the gold count measure, when one exists).

## 11. Gold model (ADR-0011)

```
GoldTable: name, description, serves_questions: [qid], source: entity,
  join?: {to, on: [[fact_col, dim_col]], relationship_ref},          # P0-core
  filters: [{column: "entity.column", op: eq|ne|lt|le|gt|ge|in|is_null|is_not_null, value?}],  # ANDed
  group_by: [{column, as?}], measures: [{name, agg: count|sum|avg|count_distinct|min|max, column?}]
```

- Gold reads only published, loaded silver rows. `group_by` is the grain, enforced by a fail rule, and an empty `group_by` gives one row.
- Aggregate nulls follow Spark's semantics, which are documented. Gold output carries `_run_id` only.
- Type rules: `sum`/`avg` need numeric input, `min`/`max` need orderable input; filter values must cast to the column type.
- The validator rejects features not yet implemented (`join`, P0-core aggregations, during P0-thin).
- `serves_questions` may be empty only when `origin=hand_written`.
- The run-time join check (fact row count unchanged after the join) is generated as a fail rule.

## 12. Code generation (ADR-0012)

- Jinja2 templates for structure, plus Python helpers that render each mapping chain to step-column code. Generated code calls `ops.<fn>(…)` with literal arguments from the spec.
- Package contents: `README.md`, `requirements.txt`, `run.sh`, `config.yaml`, `contract_schema.json`, `run_pipeline.py`, `bronze.py`, `silver.py` (one `build_<entity>()` each, with rules inline), `gold.py`, `reconcile.py`, and `dma_runtime/` with a `VERSION` file (runtime version + pinned ruff version).
- Each mapping block starts with a comment like `# m-017  stars -> business.rating  [approved by hand_written, spec v3]`, and each rule has a one-line comment.
- Byte-identical output for the same spec version and runtime version: sorted iteration, no timestamps, `ruff format` with the pinned ruff. `code_hash` excludes `config.yaml` and `parse_schema.json`.
- `config.yaml` paths are absolute or relative to the config file. The package never imports `dma`.
- Tests:
  - a golden-file test (`tests/golden/generated/`, refreshed with `--update-golden`),
  - every generated file compiles,
  - an end-to-end test runs the package from a **different working directory**, with a fixture spec that uses the Python-literal UDF.

## 13. Service layer and long-running work (ADR-0013)

- Service functions are synchronous: they take ids and return Pydantic models. The CLI, the UI and tests all call them.
- **M1:** blocking calls with `st.spinner`.
- **M2:** a file-backed job runner (`start_job` → detached `python -m dma.jobs.runner`), with job JSON written atomically (temp file + rename), logs per job, UI polling via `st.fragment(run_every=2)`, and CLI `--wait` (default) / `--detach`. The service interfaces don't change.
- One job per migration, enforced by a lock file that stores the PID. A dead PID clears the stale lock and marks the old job failed with "process died".
- The UI imports only `dma.service` and `dma.spec`, and never reads workspace files directly (import-lint test).

## 14. Test strategy (ADR-0014)

| marker | scope | default | budget |
|---|---|---|---|
| unit | models, registry parity, reader, ids, paths, profiler, validators, scoring, routing, codegen golden, import-lint | yes | < 20 s |
| `spark` | ops (null inputs per rule kind), silver steps, ledger; one session-scoped session from the runtime factory, `local[2]` | yes | < 2 min |
| `e2e` | generated package as a subprocess on fixtures: publish, fail, faults, UDF, cross-cwd, widened drift | `-m e2e` | < 3 min |
| `live_llm` | real API calls | never by default | costs money |

- LLM stages are tested with replay cassettes in `replay_only` mode, plus a scripted fake client for the repair paths.
- Guards:
  - no Yelp field names in `src/dma/**`,
  - nothing from `eval/` read by prompts,
  - no `anthropic`/`openai` import in `dma.runtime` or generated packages.
- Commands: `make test` (unit + spark), `make e2e`, `make check` (ruff, pyright on `dma.spec`), and a pre-push hook. There's no hosted CI.
- TDD for ops, rules, ledger, ids, scorer and routing.

## 15. Batches and fixtures (ADR-0015)

- Input comes from a `data_dir` picker or an upload (Streamlit limit 500 MB).
  - Uploads are copied into `batches/<id>/raw/`.
  - Picked files are referenced by absolute path and fully hashed at registration. Later reads check size + mtime, with a flag for a full re-hash. A mismatch fails loudly.
- Batch = files + one `record_format` + one source; `batch_id` is a hash of the manifest. Registration is idempotent.
- `examples/fixtures/yelp_like_50.jsonl` (synthetic, made by a seeded script) comes with a sidecar `yelp_like_50.cases.yaml` listing the planted cases:
  - an out-of-range `stars`, a null `business_id`, an exact duplicate line,
  - a duplicate `business_id` with different content, a malformed JSON line, an extra unknown field,
  - a malformed Python-literal string, empty `attributes`.

  Tests assert against the sidecar, never against line numbers.
- `examples/fixtures/generic_nested_20.jsonl`: arrays of structs, keys with hyphens and digits, all-null fields, keys differing only in case.
- `scripts/extract_sample.py`: a seeded reservoir sample (default 2,000, seed 42) written to `data_dir/samples/` with a `.sha256`. Never committed.

## 16. LLM client (ADR-0016)

- One call: `llm.call(stage, prompt, variables, output_model, input_artifact_ids) -> LLMResult[T]`. Stage settings come from `dma.yaml`.
- Native structured output: Anthropic `messages.parse`, OpenAI `responses.parse`. Both are verified in the M0 smoke test against the pinned SDK versions. If Anthropic native structured output is unavailable, the adapter falls back to a forced tool call with the Pydantic JSON schema.
- Prompts live at `src/dma/agent/prompts/<stage>/<name>.v<N>.md.j2`, with an explicit `vN`. A test fails if a cassette's prompt changed content without a version bump.
- Cache key = sha256 of {provider, model, prompt name + vN, output model name + model_version + JSON-schema hash, settings, sorted input artifact ids, rendered-variables hash}.
- Cache modes: `live`, `prefer_cache` (default), `replay_only` (tests, demo).
- Proposal models (LLM-facing) are separate from spec models. Deterministic converters assign the ids.
- `llm_calls.jsonl` logs every call, live or replayed, with requested **and resolved** model id. Replayed calls log cost 0 plus the original cost.
- Transport retries (3, with backoff) happen in the adapter. Validation repair (2 tries) happens in the stage.
- `max_parallel_calls` (default 4) applies to per-entity L4/L5 calls, with results collected in deterministic entity order.

## 17. Human gates and review versioning (ADR-0017)

- Gate A: confirming the objective after L1 (critical fields, key questions), which writes an objective version. The CLI uses `--accept-objective`. With no objective text, L1 proposes 3 candidates and the user picks one.
- No separate design gate in P0-core. The design is frozen per `design_version` and visible before review. Re-design is the human-triggered action in §20.
- Review actions (approve, reject, approve-all-provisional) append to `approvals.jsonl` immediately. **"Save review"** (`dma review commit`) writes one new spec version with `parent_version` and a change-log entry listing the approval-entry ids. Final approval is its own entry and produces the `approved` version.
- A rejected mapping doesn't execute. Its column is null, and its source path is recorded as `excluded: rejected_in_review`. Final approval is refused if that leaves a key or non-nullable column without a mapping.
- Final-approval preconditions are enforced in the service: no `needs_review` left, no `blocked` mapping on a non-nullable column, and the spec validates.

## 18. Evidence signals (ADR-0018)

Each signal is stored as `{state: positive|partial|negative|not_assessed, points, detail}`, and coverage = assessed / 5. Every threshold is a labelled config constant (a starting prior).

- **`expected_domain`** (from L2): optional `{min, max}`, `accepted_values` (≤ 50), `pattern`, `cardinality: unique|low|high`. If absent, the signature signal is not assessed.
- **Value signature:** computed on transformed, non-null outputs of the validation sample. It needs ≥ 30 such outputs; below that it is not assessed. `consistent` if every declared facet scores ≥ 0.98, `contradicts` if any scores < 0.80, `partly` otherwise.
- **Competing candidates:**
  - Candidate set: contract leaf paths reachable to the target type through ≤ 1 registry op.
  - Pre-filter with profiler stats (type, min/max, top values against `expected_domain`). Survivors run in chunks inside the single `sample_execute`.
  - Plausible = value-consistent **and** (name/description token overlap **or** listed in L4's alternatives **or** the chosen path itself has no name overlap).
  - Assessed only if every candidate was executed; there's a cap of 30.
- **Transform evidence:** success = 1 − failed-step share among non-null inputs. `strong` ≥ 0.98, `partial` ≥ 0.90, `poor` otherwise. The same number drives mandatory condition 6 (> 5 % nulls introduced).
- **Lossy:** a registry-flagged op, or `unsupported`.
- **L5 inputs:** 20 seeded pairs per mapping (≤ 5 failures, ≤ 5 edge rows, the rest frequency-weighted), as `{input_raw, output}`, without the proposer's rationale.
- **Proposer confidence:** `low|medium|high` from L4; not assessed if missing.

## 19. Drift (ADR-0019)

- `dma batch add` on an existing migration runs `infer_schema` (contract C2), diffs it against the approved spec's contract C1, and writes `drift_report.json` as a batch artifact.
- **Path classification:**
  - `added`, `removed` (or newly `all_null`),
  - `widened` (int→long, long→double, `all_null`→any),
  - `type_changed` (any other change),
  - `rename_candidate`: a removed and an added path of compatible type, ranked by profile similarity. Reported only; remapping is P1.
- Blast radius = path → mappings (source paths and `row_source.path`) → entity → FK/gold dependants.
- **Impact:**
  - `type_changed` on a used path → blocked.
  - `removed` with a rename candidate → blocked.
  - `removed` without a candidate → blocked if any target is a key or non-nullable column, otherwise run with a warning.
  - `added` → unmapped.
  - `widened` → no impact if the chain accepts the wider type, otherwise treated as `type_changed`.
- **Verdicts:** `compatible`, `compatible_with_warnings`, `requires_remap`, `incompatible` (root blocked, record format changed, or > 50 % parse failures; the run is refused).
- A drift run regenerates **identical code** (same `code_hash`). `config.yaml` carries `blocked_tables: {table: reason}`. The run's **parse schema** (`parse_schema.json`, excluded from `code_hash`) is C1's paths with C2's types applied wherever a change is classified `widened`, so permissive `from_json` doesn't null widened values.
- Scenario batches (added `attributes.EVCharging`, `stars`→`rating_value`, `review_count` as a string) are generated from both the Yelp sample (not committed) and the fixture (committed, with a sidecar of expected verdicts and blocked tables).
- Test: a widened batch publishes with no new nulls compared with the source values.

## 20. Design and gold stages (ADR-0020)

- **L2 scope:**
  - `root` / `explode` row sources (+ an optional `pre_transform` from the registry), grain, PK, optional `dedup`, FKs,
  - column types (simple types, `decimal(p,s)`, `date`, `timestamp`, `array<simple>`), nullable, `semantic_role`, `expected_domain`, description, `source_hints`,
  - `source_dispositions` for every unhinted leaf.

  Anything else is `unsupported`, with a reason. Hours become columns, because struct-to-rows (`map_entries`) is P1.
- **Static validator** (pure Python, blocking, 2 bounded L2 repairs, then `design_invalid`):
  - names, normalised collisions, reserved names,
  - hint paths exist; `explode` targets arrays,
  - PKs exist and are non-nullable; FK targets and types match,
  - full leaf coverage.
- **Data checks** run as a **separate `sample_execute` in design-validation mode, before L3/L4**:
  - PK uniqueness (≥ 0.99 with `dedup`, otherwise 1.0),
  - FK containment ≥ 0.99,
  - type contradicted by < 50 % of hinted values.

  For hint paths the profiler flags as embedded strings, the type check is `not_assessed`; the type is verified at mapping time through `parse_embedded` + `get_field`.
- **Data-check failure:** L3/L4 don't run, and the user picks one of:
  1. re-run design with findings (one scoped L2 call, which creates design v+1),
  2. abandon,
  3. proceed with a recorded reason (`validation: overridden, reason, who`, stored in the spec and shown in the report).

  T28 later automates option 1 within contract E's bounds.
- No M2 shim: T18 lands in M2.
- **L3 scope:** 1–3 gold tables, each citing ≥ 1 confirmed question. The gold validator checks references, aggregation types, the join (declared many-to-one, dimension key unique on the sample) and citations. After 2 failed repairs, that gold table is dropped into `rejected_gold`; silver always proceeds. Questions without a gold table are listed as `unanswered_questions`.

## 21. Evaluation suite (ADR-0021)

- Committed under `eval/yelp/` (structure, ids and synthetic values only): `reference_design.json` (a `TargetDesign` with `origin: reference`, fed to L4 in fixed-target mode), `reference_mappings.yaml` (20–30 entries: target, source paths or `no_match`, `transform_class`, acceptable alternatives), `faults.yaml` (4 categories, injected by a seeded script), and `drift_scenarios.yaml`.
- Records are referenced by **occurrence**: the frozen source file's sha256 plus `_source_position` (`{file_sha256, position: L000123}`), with the file's sha256 checked. Not by `_ingest_id`: it includes the migration's random `source_id`, so the same frozen file gets new ids in every new migration. Not by `_record_hash` alone either: identical records share it. At evaluation time each reference is resolved to the current migration's `_ingest_id` through the batch's manifest (file sha256 → `_source_file`) and landing (`_source_position`); a reference that resolves to no row is an evaluation error. The `_ingest_id` contract itself is unchanged.
- **Yelp golden records live in `data_dir/eval/yelp/golden_records.yaml`.** The freeze commit includes their sha256 to prove they predate prompt tuning. Only the fixture's golden records are committed.
- **Mapping scoring:** the source path (or `no_match`) matches and the chain's op set contains the class's required ops. Golden records are scored cell by cell (`"*"` = don't care, explicit nulls).
- **Name baseline:** best normalised token similarity among type-compatible paths, with threshold **0.5, fixed now and never tuned**. It's scored by the same scorer.
- Error recall and flag precision (simulated oracle review) come from **assisted-mode runs only**, and the report states the mode.
- `dma eval run` writes `eval/results/<commit>_<ts>.json` + markdown with **counts and metadata only** (numerator, denominator, live/replayed call counts, commit, prompt versions). Failing-example detail goes to `data_dir`.

## 22. Data hygiene and demo

- Nothing Yelp-derived is committed: no samples, golden records, drift batches or cassettes (profile top values and sample pairs are Yelp data). Yelp cassettes live in `data_dir`; only fixture-derived cassettes are committed.
- `scripts/demo.sh`: reset a demo workspace → register the sample → replay the design from `data_dir` cassettes (`replay_only`) → live pipeline → drift batch.

## 23. Assumptions (decided without a question; correct if wrong)

- P0-core row sources are `root` and `explode` only.
- L4/L5 run one call per entity. L4 gets the frozen entity, profile slices for hinted + type-compatible paths (cap 40) and the registry-generated catalogue.
- The L2 profile summary has one line per path: type, null rate, distinct count, top 5 values, patterns, embedded flag, plus element paths for arrays.
- UI: one Streamlit app with `st.navigation`. Pages: Migrations, Source & Profile, Objective, Design, Mappings & Review, Code, Runs & Report, Drift, Evaluation. Unbuilt pages say so.
- `report.json` is canonical; the UI renders it. There's no HTML report in P0-core.
- Ids: `migration_id` = slug + short random suffix; `run_id` = UTC timestamp + short hash.
- ADRs stay a few lines each; terms go in `GLOSSARY.md`.

## 24. Open items deliberately left for later tiers

Tolerance-based rule escalation (P0-full), automated design revision (T28), editing mappings (T27), `json_array` / `json_document` (T29), `map_entries` and soft contracts (P1), rename remapping (T35), hosted CI (none planned).
