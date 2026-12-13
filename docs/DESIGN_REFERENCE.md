# Data Migration Agent — Revised POC Plan

Dec 7, 2026 · @Anna Dominic

**Reference only.** This tab keeps the research rationale and detailed component design. Decisions, contracts, tiers, ticket ids and schedule in Final plan take precedence wherever the two differ.

## Summary

The product is a design-time agent that turns an unfamiliar nested JSON source into a reviewed, versioned mapping specification. Plain code generated from that spec then runs the bronze, silver and gold pipeline with no LLM in the loop. The plan accepts most of the reviewer feedback, refines four points and pushes back on two.

Labels used throughout:

- **\[Req\]** an explicit assignment requirement
- **\[Design\]** a proposed design decision
- **\[Opt\]** an optional enhancement (P1 or P2)
- **\[Open\]** an unresolved question to settle before or during implementation

### Positions on the reviewer feedback

| # | Feedback | Position | Resulting design |
| --- | --- | --- | --- |
| 1 | Build in P0 / P1 / P2 tiers, demoable at each step | Agree | Section H tiers every feature; Section I ends each milestone in a demo |
| 2 | Separate target design from mapping; one proposal plus one verifier | Agree, with a refinement | The designer emits source hints; the target schema is frozen before mapping. A frozen schema later makes repeated mapping runs comparable, so self-consistency becomes cheap in P2 if evaluation shows it is needed |
| 3 | Confidence conflates wrong mappings with dirty data | Agree, with a partial defence | Four separate layers: spec validity (gate), transform compatibility, semantic confidence, data quality. The defence: the *magnitude and pattern* of transform failures is real semantic evidence, so it still feeds confidence, but only above a threshold |
| 4 | bronze = silver + quarantine does not hold | Agree | Replaced by a disposition ledger: every bronze record gets exactly one outcome per eligible target table. Checks follow each table's declared grain and cardinality |
| 5 | Gold layer must live in the spec | Agree | Constrained gold vocabulary stored as an expression tree, not SQL strings. P0 is single-entity aggregates |
| 6 | Business objective as a first-class input | Agree, with one caution | The objective is a versioned artifact that drives gold design, entity emphasis and rule severity. It should not decide which source fields silver keeps; dropping data because of today's objective breaks tomorrow's |
| 7 | UI early, without blocking engineering | Agree, with sequencing | Streamlit sits over a service layer that the CLI also uses. Views stay read-only until the spec model stabilises; editing arrives with the review workflow |
| 8 | Dataset-agnostic; Yelp, then Open Food Facts, then unseen data | Agree, plus one addition | Open Food Facts stops being unseen once you debug against it, so a third dataset is held out and run once on a frozen commit |
| 9 | Evaluation that does not penalise valid alternative designs | Agree | Designs are aligned to the reference by source lineage, not by names. Separating design from mapping gives a fixed-target evaluation mode for free |
| 10 | Drift handling, reuse approved specs | Agree | Change types are classified; only affected tables are blocked or remapped, and the rest run |
| 11 | One execution environment first? | Agree: local first | Local Spark plus Delta in P0; generated code stays environment-neutral; Databricks Free Edition becomes a P1 deployment target |

The two pushbacks are in Section J: the same-model verifier risks correlated errors, and dataset-agnostic does not mean format-agnostic in P0.

## A. Problem definition

We automate the slow first phase of a lakehouse migration: deciding what the target model should be and how each source field maps into it. A data engineer still owns every judgement call the system cannot back with evidence.

### The problem

When a team moves semi-structured data onto a lakehouse, engineers profile the source by hand. They decide entities, grain and keys, write field-level mappings in spreadsheets, and then hand-code transformations. The design and the code drift apart, and errors surface late. This phase is expensive in published cases: the Matchmaker paper cites 500 expert hours to map MIMIC to OMOP. A real deployment of constraint-guided mapping (CGM) reports cutting expert effort from 10.5 to 1.5 days per data source. Those are illustrative figures from other domains, not predictions for this system.

### What the product automates

- Profiling nested JSON: paths, types, nulls, value patterns, candidate keys, embedded structures **\[Req\]**
- Turning the business objective into a structured artifact, or proposing one with stated assumptions **\[Design\]**
- Drafting a bronze, silver and gold target design **\[Req\]**
- Drafting source-to-target mappings and transformations, then verifying them against executed sample outputs **\[Req\]**
- Scoring each mapping and routing uncertain ones to a person **\[Req\]**
- Generating quality rules, and generating and running PySpark code **\[Req\]**
- Reconciliation, the quality report, and detecting schema drift on new batches **\[Req\]**, with proposed remaps **\[Design\]**

### What stays with a human data engineer

- Confirming or choosing the business objective
- Approving the target design before mapping starts
- Resolving flagged mappings and approving drift patches
- Business rules the data cannot reveal: definitions, thresholds, exclusions
- Custom transformations outside the supported vocabulary
- Production concerns: security, PII handling, governance, scheduling, cost

### Assumptions

- The source is JSON or JSON Lines, possibly several files from one system. Other formats are out of P0.
- Processing is batch, not streaming. Design runs on a sample of 1,000 to 5,000 records; execution runs on the full batch.
- One execution platform: Spark with Delta tables (local in P0, Databricks Free Edition in P1).
- Field names are usually meaningful but are not required to be. The perturbation tests cover opaque names.

### Limitations

- No entity resolution or data fusion across independent sources. MaDI-Bench shows those are separate, hard problems.
- No change-data-capture (CDC) or slowly changing dimensions in P0.
- Some semantic drift cannot be detected, for example a field that keeps its range but changes meaning.
- Public datasets such as Yelp may appear in model pretraining data, which can flatter results on the unperturbed data.
- The evaluation is small and labelled by one person, so it is indicative rather than conclusive.

### Assignment requirements and where they are met

| Requirement \[Req\] | Where it is met |
| --- | --- |
| Read the data and figure out its structure | Profiler (F) |
| Suggest a bronze, silver and gold design | Objective framing, target and gold design (E) |
| Write working PySpark or Delta Live Tables code | Code generator emits a PySpark package; a Lakeflow backend is P2 (F) |
| Quality checks: missing values, wrong ranges, duplicate keys | Rules in the spec, compiled to predicates, with quarantine (D, F) |
| Confidence per mapping, unsure ones flagged | Evidence score and review queue (E) |
| Public data only | Yelp, Open Food Facts, one held-out public dataset (G) |
| Runs on Databricks Free Edition or local Spark | Local Spark in P0, Free Edition in P1 (F) |
| Handles nested and changing data | Nested row sources, embedded parsing, drift handling (F) |
| Accuracy measured honestly | Evaluation strategy (G) |
| Pitch, live demo, limits | Product definition and demo script (B), risks (J) |

## B. Product definition

The product is a migration workbench. An engineer points it at raw data, states what the business wants, reviews a short list of flagged decisions, and leaves with a running pipeline, inspectable code and a quality report.

### Users and buyers

| Role | What they do with it | What they care about |
| --- | --- | --- |
| Data or analytics engineer (primary user) | Runs migrations, reviews mappings, ships the pipeline | Less manual mapping, code they can read and own |
| Domain owner or analyst (reviewer) | Confirms the objective and resolves semantic questions | Gold tables that answer their questions |
| Databricks consulting partners and system integrators (buyer) | Run fixed-price migrations for clients | Shorter design phase, protected margin, consistent deliverables |
| Enterprise data platform lead (buyer) | Owns the lakehouse programme | Faster onboarding of new sources, audit trail of decisions |

The consultancy buyer is the sharpest pitch. The mapping phase is billable but hard to estimate, so every day it shrinks on a fixed bid is margin. **\[Design\]**

### Inputs

- One or more source datasets: an upload or a path, JSON or JSON Lines **\[Req\]**
- An optional business objective in natural language **\[Design\]**
- Run settings: sample size, review thresholds, target naming conventions **\[Design\]**
- An existing target schema to map into **\[Opt, P2 in the UI\]**; the same mode exists in P0 for evaluation
- Source documentation such as data dictionaries **\[Opt, P2\]**

### Outputs

- A structured migration objective, including assumptions and key questions
- A versioned target schema covering bronze, silver and gold
- A versioned mapping spec with evidence, scores and review decisions
- A generated PySpark package that runs outside the app **\[Req\]**
- Delta tables for bronze, silver, gold and quarantine, plus a disposition ledger
- A quality and reconciliation report, as HTML for people and JSON for machines
- Drift reports on later batches, and an evaluation report

### Core user journey

1. Create a migration run, add the source and type an objective (or ask the agent to propose one).
2. Read the profile: fields, nesting, null rates, suspicious formats, candidate keys.
3. Read the framed objective and its assumptions, and confirm or edit it.
4. Inspect the proposed silver entities and gold tables, with each table's grain and keys, then approve the design.
5. Work through the mapping queue, sorted by review priority. Each item shows its source, transform, sample before and after, verifier verdict and score breakdown. Approve, edit or reject.
6. Generate the code, read it, and run the pipeline.
7. Read the quality report: rule results, quarantine counts, record dispositions, reconciliation per table.
8. Later, load a new batch. The system classifies the drift, reruns what is compatible and queues only the changed fields for remapping.

### Product experience

The app is a multi-page Streamlit tool with these pages: Runs, Source, Objective, Design, Mappings, Code, Results, Drift, Evaluation. Every page reads from the same run workspace that the CLI writes to. A run is resumable at any stage, and the app never hides a decision: every automated choice has visible evidence and every human choice is logged.

### What a successful live demo looks like

The demo takes about 12 of the 30 minutes and runs on a 2,000-record Yelp business sample. LLM steps replay from cache so latency cannot derail it; the Spark pipeline runs live. A screen recording of the same flow is the fallback.

1. **Setup (1 min).** New run, upload the sample, objective: "Restaurant market intelligence: compare categories, ratings and opening hours across cities."
2. **Profile (1 min).** Show the nested `attributes` values stored as Python-literal strings, the `hours` struct and the comma-separated `categories`.
3. **Design (2 min).** The agent splits business, category and hours entities and proposes a city-by-category gold table that cites the objective's questions. Approve.
4. **Review (2 min).** Open a flagged mapping such as `attributes.WiFi` with before and after values and the score breakdown. Fix the value map and approve; the spec moves to the next version.
5. **Run (2 min).** Open the generated code, run it, then show the report: quarantined rows with reasons, dispositions per table, grain checks.
6. **Drift (2 min).** Load batch 2 with one renamed field, one new nested field and one type change. Only the renamed field enters the queue, unaffected tables run, approve, rerun.
7. **Objective switch (1 min).** Show a precomputed run with the objective "customer review analytics": silver is the same, gold differs.
8. **Evidence (1 min).** One slide: accuracy against the non-LLM baseline, the review-effort curve, and what does not work yet.

## C. Architecture

All LLM reasoning happens at design time and ends in an approved spec. Everything after that, from code generation to the quality report, is deterministic and reproducible. **\[Design\]**

&#91;embedded content: migration agent architecture · 10 design-time steps, 4 run-time steps\]

Design time ends at a human-approved spec version. Run time executes only generated code, and a changed schema on a new batch loops back to mapping, not to design.

### Components

| Component | Responsibility | Kind |
| --- | --- | --- |
| Ingest and sampler | Reads files, writes a batch manifest (paths, sizes, checksums), draws a seeded sample | Deterministic |
| Profiler | Walks nested schemas generically, computes per-path statistics, detects embedded structures and candidate keys | Deterministic |
| Objective framer | Structures the user's objective, or proposes candidates with assumptions | LLM |
| Schema designer | Proposes silver entities with grain, keys, columns and expected domains, plus source hints | LLM |
| Design validator | Checks key uniqueness and coverage on the sample, resolves relationships, enforces naming | Deterministic |
| Gold designer | Proposes gold tables against the frozen silver schema and the objective's questions | LLM |
| Mapper | Produces source paths and operator chains for each target column | LLM |
| Spec validator and sample executor | Enforces blocking checks and runs each mapping on the sample to capture before-and-after evidence | Deterministic |
| Verifier | Independently judges each mapping from its executed outputs | LLM |
| Evidence scorer | Turns the evidence into a review-priority score with a visible breakdown | Deterministic |
| Review service | Records approvals, edits and rejections; every change creates a new spec version | Human, via UI or CLI |
| Code generator | Renders the approved spec into a PySpark package from operator templates | Deterministic |
| Executor | Runs the generated package as a separate Spark process | Deterministic |
| Quality and reconciliation engine | Applies rules, quarantines rows, writes the disposition ledger and reconciliation results | Deterministic, inside the generated code |
| Drift detector | Compares a new batch's profile with the approved source contract and classifies the changes | Deterministic |
| Remap proposer | Proposes spec patches for renamed, moved or reformatted fields | LLM (P1) |
| Evaluation harness | Runs fixtures, baselines and perturbations, and writes metric reports | Deterministic |
| UI | Thin Streamlit client over the service layer | Presentation only |

### Data and control flow

- Each stage reads its inputs from the run workspace and writes one immutable artifact back. Stages are resumable, and the UI and CLI call the same service functions.
- Control passes forward only when a stage's output validates against its Pydantic model. Human gates come after design validation and after scoring.
- At run time the executor receives only the generated package, its config and the batch manifest. It never calls an LLM. This separation also suits Databricks Free Edition, where [outbound internet access is restricted to a limited set of trusted domains](https://docs.databricks.com/aws/en/getting-started/free-edition-limitations).

### Persistence and versioning

P0 uses a file-based workspace, which is easy to inspect, diff and commit:

```
workspace/
  sources/<source_id>/batches/<batch_id>/manifest.json
  profiles/<source_id>/<schema_fingerprint>.json
  objectives/<objective_id>/v001.json
  specs/<spec_id>/v001.json, v002.json, ...   (immutable, content-hashed)
  specs/<spec_id>/approvals.jsonl              (append-only review log)
  runs/<run_id>/run.json                        (spec version, batch id, code hash, status)
  runs/<run_id>/generated/                      (the PySpark package)
  runs/<run_id>/report.json, report.html
  llm_cache/<prompt_hash>.json                  (replayable LLM responses)
  lake/bronze|silver|gold|quarantine|ledger/    (Delta tables)
```

- **Source contract:** the schema fingerprint and baseline profile that a spec version was approved against.
- **Spec version:** an immutable JSON document with a parent version and a change log. Code is regenerated deterministically from it, and its hash is recorded.
- **Run:** one execution of one spec version on one batch. Rerunning the same pair must give identical tables.
- **\[Opt, P2\]** Move metadata into SQLite or Delta tables once file counts become unwieldy.

### Failure handling

| Failure | Behaviour |
| --- | --- |
| LLM output fails schema validation | Retry up to 2 times with the validation error in the prompt, then stop the stage with a visible error |
| LLM provider unavailable | Replay from cache if the prompt hash exists; otherwise pause the stage and resume later |
| Mapping fails a blocking spec check | Retry the mapper up to 2 times with the error; then mark it blocked. Other mappings continue |
| Unsupported structure or transformation | Recorded as an explicit unsupported item, shown in the UI and report; never dropped silently |
| Spark job fails | Run marked failed; the batch's outputs are not marked complete, so downstream readers ignore them |
| A fail-severity quality rule trips | That table and its dependants stop; independent tables complete |
| New batch incompatible with the approved spec | Affected tables are blocked or quarantined; unaffected tables run; a drift item is queued |

## D. Central specification

The spec is the single source of truth: an immutable, versioned JSON document validated by Pydantic. It holds the design, the mappings, the quality rules, the evidence and the review state. Code, reports and UI views are all derived from it. **\[Design\]** It contains no dataset-specific logic; Yelp appears only in example instances and evaluation fixtures.

### Structure

```
MigrationSpec
  spec_id, version, parent_version, status (draft | in_review | approved | superseded)
  source_contract_ref           -> schema fingerprint + baseline profile
  objective_ref                 -> MigrationObjective version
  conventions                   -> naming, key style, timestamp zone
  bronze: [BronzeTable]         -> one per source; raw + parsed + metadata columns
  silver: [Entity]
      name, description, row_source, grain, primary_key, natural_key
      cardinality (relative to its bronze record), dedup, exclusions
      columns: [Column]
          name, type, nullable, semantic_role, expected_domain, description
          mapping: Mapping
              source_paths, transform: [OperatorCall], rationale, alternatives
              evidence: Evidence
              score: EvidenceScore
              review: ReviewState
      relationships: [ForeignKey]
  gold: [GoldTable]
  quality_rules: [QualityRule]  -> derived from column definitions, plus objective and human rules
  unsupported: [UnsupportedItem]
  unmapped_source_paths: [{path, reason}]
  change_log: [{version, author (agent | human), summary, diff_ref}]
```

### Bronze, silver and gold

- **Bronze** is generic and needs no LLM. It holds the raw line as a string, the parsed struct, and the metadata columns `_ingest_id`, `_batch_id`, `_source_file`, `_record_hash` and `_ingested_at`. Nothing is dropped here.
- **Silver** entities declare a `row_source`. `root` gives one row per bronze record. `explode` (with a path) gives one row per array element, keeping its position. `map_entries` gives one row per key of a map-like struct. Each entity also declares its grain, keys, cardinality, dedup policy and exclusion rules.
- **Gold** tables are declarative aggregations over silver entities, stored as an expression tree rather than SQL strings, so they can be validated, compiled and diffed.

### Transformation vocabulary

Every operator is a registered class: a name, an argument schema, input type constraints, an output type rule, a PySpark template, a sample implementation and unit tests. The mapper's prompt includes an operator catalogue generated from this registry. Adding an operator means registering one class with tests; nothing else changes.

| Operator | Purpose | Priority |
| --- | --- | --- |
| `identity`, `cast(type)` | Pass through or cast | P0 |
| `trim`, `lower`, `upper` | String hygiene | P0 |
| `null_if(values)`, `coalesce(paths)` | Sentinels to null; fallback sources | P0 |
| `parse_timestamp(formats)`, `parse_date(formats)` | Multi-format temporal parsing | P0 |
| `to_boolean(true_values, false_values)` | "True", "Y", "1" and similar to boolean | P0 |
| `parse_number(decimal_sep, strip)` | Numbers stored as strings | P0 |
| `split_to_array(delimiter)` | Delimited string to array | P0 |
| `parse_embedded(format: json, python_literal)` | Strings that hold structures | P0 |
| `map_values(mapping, default)` | Value normalisation through an explicit table | P0 |
| `regex_extract(pattern, group)` | Pull a part out of a string | P0 |
| `html_unescape` | Decode HTML character references (`&amp;`, `&#39;`) | P1 (ADR-0025) |
| `concat(paths, sep)` | Combine fields | P0 |
| `unit_convert(from, to)`, `date_part`, `arithmetic` | Units, dates, numeric derivations | P1 |
| `surrogate_key(columns)` | Deterministic hash key | P1 |
| `lookup(taxonomy)` | Map values onto a supplied vocabulary | P2 |
| `custom_expr(spark_sql)` | Escape hatch, parsed on the sample, always needs human review | P2 |

Structural operations (`explode`, `map_entries`, dedup, exclusions) live on the entity, not in column operators. When the mapper needs something outside the vocabulary it must emit `unsupported` with a description; it may not approximate.

### Grain, relationships and cardinality

- `grain` lists the columns that make a row unique. The validator checks uniqueness on the sample and the generated code re-checks it on every run.
- `cardinality` describes how bronze records map to rows: `one_to_one`, `one_to_zero_or_one`, `one_to_many` (via explode), or `many_to_one` (via dedup). Reconciliation reads it.
- `relationships` declare foreign keys between entities. In P0 they drive orphan checks; in P1 they also define permitted gold joins.

### Quality rules

Rules come from three origins: derived from column definitions (types, nullability, `expected_domain`, keys); added for objective-critical fields; and added by reviewers. Each rule has an id, a target, a kind, parameters, a severity, a tolerance, an origin and a rationale.

- **Kinds:** `not_null`, `unique`, `range`, `accepted_values`, `regex`, `foreign_key`, `row_count`, and `custom_expr` in P2.
- **Severities** match Databricks expectations, so a Lakeflow backend is a direct translation: `warn` keeps the row and records it, `quarantine` diverts the row with a reason, and `fail` stops the table ([Databricks expectations](https://docs.databricks.com/aws/en/ldp/expectations)).
- `tolerance` sets the share of violations above which a warning escalates, for example orphans above 1%.

### Confidence evidence and review state

`Evidence` holds the blocking-check results, sample-execution statistics, a value-signature comparison, the verifier verdict, the proposer's stated confidence and any competing candidate sources. `EvidenceScore` holds a 0 to 100 number, a band, every contribution and any caps applied. Section E explains how it is computed.

`ReviewState.status` is one of: `proposed`, `blocked`, `needs_review`, `auto_accepted`, `approved`, `edited`, `rejected`. Every transition is appended to `approvals.jsonl` with who made it, when, the previous value and a note. Only `auto_accepted`, `approved` and `edited` mappings are eligible to execute.

### Lineage and reconciliation fields

- Every silver row carries `_ingest_id`. Exploded rows also carry `_src_path` and `_src_pos`. A dedup survivor carries `_merged_ingest_ids`.
- The disposition ledger records one row per `(batch_id, ingest_id, target_table)` with a disposition of `loaded`, `quarantined`, `deduplicated`, `excluded` or `not_applicable`, plus a rule id, a reason and the number of output rows.

### Examples

A silver entity built by exploding a delimited string:

```yaml
name: business_category
row_source: {kind: explode, path: categories, pre_transform: [split_to_array: {delimiter: ","}, trim]}
grain: [business_id, category]
cardinality: one_to_many
primary_key: [business_id, category]
relationships: [{columns: [business_id], references: business.business_id}]
dedup: {keys: [business_id, category], keep: first_by_src_pos}
```

A scalar mapping with its evidence and review state:

```yaml
target: business.rating
type: decimal(2,1)
expected_domain: {min: 1.0, max: 5.0}
mapping:
  source_paths: [stars]
  transform: [cast: {type: "decimal(2,1)"}]
  evidence:
    spec_checks: passed
    sample: {n: 2000, transform_success: 1.0, nulls_introduced: 0.0}
    value_signature: {observed_min: 1.0, observed_max: 5.0, step: 0.5, matches_domain: true}
    verifier: {verdict: agree}
    proposer_confidence: medium
    competing_candidates: []
  score: {value: 93, band: high, contributions: {verifier: 40, signature: 20, proposer: 8, uniqueness: 15, transform: 10}}
  review: {status: auto_accepted}
```

A gold table:

```yaml
name: city_category_metrics
serves_questions: [Q1, Q3]
source: business_category
joins: [{to: business, on: business_id, kind: many_to_one}]
filters: [{column: business.is_open, op: "=", value: true}]
grain: [business.city, business_category.category]
measures:
  - {name: business_count, agg: count_distinct, column: business_id}
  - {name: avg_rating, agg: avg, column: business.rating}
  - {name: total_reviews, agg: sum, column: business.review_count}
```

### Gold vocabulary by priority

| Capability | P0 | P1 | P2 |
| --- | --- | --- | --- |
| Sources | One entity plus at most one declared many-to-one join | Joins across declared relationships (star schemas) | Arbitrary join graphs |
| Grain and grouping | `group_by` columns; grain uniqueness checked | Time buckets (`date_trunc`) | Rollups |
| Aggregations | `count`, `count_distinct`, `sum`, `avg`, `min`, `max` | `count_if`, `sum_if` | Percentiles |
| Calculated metrics | None | Expression tree: `+ - * /`, `safe_divide`, `round` | Window metrics: rank, rolling |
| Filters | Comparison, `in`, `is_null` before aggregation | `having` after aggregation | Parameterised filters |
| Dimensions | Pass-through dimension tables | Surrogate keys | Slowly changing dimensions (type 2) |

The gold validator checks that every reference resolves, every type fits its aggregation, every join follows a declared relationship, and the declared grain is unique in the output.

## E. AI workflow

Five LLM calls in P0, each with one narrow job and a Pydantic output schema. Deterministic checks sit between them, and a human gate follows design and mapping. **\[Design\]** This is a compositional program in Matchmaker's sense, not an autonomous agent loop: the decomposition is fixed, and the models fill in judgements.

### The LLM calls

| Call | Job | Inputs | Output | Priority |
| --- | --- | --- | --- | --- |
| L1 Objective framing | Structure the user's objective, or propose 2 to 3 candidates when none is given | Profile summary, optional objective text | `MigrationObjective`: statement, inferred flag, use cases, 3 to 7 key questions, critical fields, assumptions | P0 |
| L2 Target design | Propose silver entities | Full profile (paths, types, stats, top values), objective, structural capabilities, conventions | Entities with row source, grain, keys, relationships; columns with type, nullability, expected domain and **source hints**; excluded paths with reasons | P0 |
| L3 Gold design | Propose gold tables that answer the key questions | Frozen silver schema, objective | Gold tables in the constrained vocabulary, each citing questions it serves | P0 |
| L4 Mapping | Produce executable mappings, one call per entity | Frozen entity definition, profile slices for the hinted and nearby paths, operator catalogue | Per column: source paths, operator chain, rationale, coarse confidence (low, medium, high), alternatives considered, or `unsupported` | P0 |
| L5 Verification | Judge each mapping independently, one call per entity | Target column definition, source field profile, the transform, **20 executed before-and-after sample pairs**. Not the proposer's rationale | Verdict (agree, disagree, uncertain), issue category (wrong source, wrong transform, lossy, format, unit), suggested alternative | P0 |
| L6 Drift remap | Propose a spec patch for changed fields | Drift diff, approved spec, new profile slices | Patch with the same mapping fields as L4 | P1 |
| L7 Revision | Proposer revises after a verifier disagreement | Mapping, verifier critique, sample pairs | Revised mapping, then re-verified once | P1 |

### How design, mapping and verification stay separate

The reviewer is right that voting over whole designs turns confidence into a schema-matching problem. The revised sequence therefore designs first, freezes the target schema (human approval in P0, with auto-approval available as a setting), and only then maps against it.

One refinement: the designer cannot design without knowing where data comes from, so it emits **source hints** for each column. The mapper treats hints as candidates, Matchmaker-style, rather than final answers. It may choose another source or none, and any departure from a hint is recorded as evidence.

The verifier sees executed outputs, not the proposer's reasoning. This targets the two weaknesses the papers report. SchemaBridge finds types and nullability are where LLMs fail most. CGM finds that LLMs pick the right attributes but get transformation logic wrong. Concrete before-and-after values expose both. Because the verifier is the same model family in P0, its errors may correlate with the proposer's; Section J covers this.

### Confidence methodology

**Why the original rule was half right.** It merged spec errors, wrong mappings and dirty data into one band, which is the flaw the reviewer identified. Yet data evidence is not irrelevant to semantics. If 3% of values fail a date parse, the data is dirty. If 70% fail, the mapping or its transform is probably wrong. So the revision keeps data evidence in confidence, but only through its magnitude and pattern, never through individual rule failures.

**Four layers, four effects:**

| Layer | Question it answers | Evidence | Effect |
| --- | --- | --- | --- |
| Spec validity | Can this mapping run at all? | Source path exists in the contract; operator registered; arguments valid; operator input type accepts the source type; output casts to the target type; target exists; no two mappings write one column | **Execution gate.** Fails mean `blocked`: bounded repair, then human. No score is computed |
| Transform compatibility | Does the transform suit these values? | Sample success rate; nulls introduced (non-null in, null out); lossy casts; array mapped to a scalar | Score input, by magnitude only |
| Semantic confidence | Is this source field the intended target concept? | Verifier verdict; value signature against `expected_domain` (type, range, cardinality, pattern); competing candidates; proposer's coarse confidence; departure from the design hint | Score input |
| Data quality | Do the records satisfy the constraints? | Rule pass rates on the full batch | **Report and quarantine only.** Never lowers the mapping score |

**Where each deterministic check goes:**

- **Execution eligibility (gates):** spec validity checks, review status (only `auto_accepted`, `approved` and `edited` run), and fail-severity rules such as a table with zero rows or a primary key entirely null.
- **Mapping score:** transform success below 90% (with a cap below 50%), nulls introduced above 5%, value signature contradicting the expected domain, two or more plausible competing sources, and a declared key that is less than 90% unique on the sample. That last check is evidence of a wrong grain or key, so it is routed to design review rather than the mapping.
- **Data quality report only:** null rates, range and format violations within tolerance, small duplicate counts that dedup handles, orphan rates within tolerance, accepted-value violations.

The thresholds (90%, 50%, 5%) are starting values. They are tuned on the development perturbations only, never on test variants.

**Evidence score: interpretable, not a probability.** Each mapping gets a 0 to 100 score from named contributions. The UI always shows the breakdown next to the number.

| Signal | Points |
| --- | --- |
| Verifier verdict | agree 40 · uncertain 20 · disagree 0 |
| Value signature against expected domain | consistent 20 · partly 10 · contradicts 0 |
| Competing candidate sources | none 15 · one plausible 5 · several 0 |
| Proposer's coarse confidence | high 15 · medium 8 · low 0 |
| Transform evidence (success, nulls introduced) | strong 10 · partial 5 · poor 0 |

Caps: verifier disagreement caps the score at 40; transform success below 50% caps it at 30. Bands: 75 and above is `auto_accepted` (still reviewable), 40 to 74 is review recommended, below 40 must be reviewed.

The weights are stated priors, not learned parameters. The UI labels the number a "review priority score" and never calls it a probability. The verifier carries the most weight because it is the only signal that inspects outputs semantically. The proposer's self-rating carries little, because verbalised LLM confidence is unreliable as a probability. Matchmaker leans on token-level and multiple-choice calibration findings that do not transfer to a single free-text rating. If evaluation shows the weights mis-rank errors, a simpler or better-ordered signal replaces them; Section G has the comparison.

**Low confidence versus confident-but-dirty.** The two axes are shown separately, as two badges per mapping:

|  | Clean data | Dirty data |
| --- | --- | --- |
| **High score** | Auto-accept; run | Accept the mapping; quarantine or warn on bad rows; report data issues to the owner |
| **Low score** | Review the mapping; the data is fine | Review the mapping first; a correct mapping may explain much of the "dirt" |

If a mapping is confident but its transform fails on a small, patterned subset (empty strings, a sentinel like `"None"`, one alternate date format), the system suggests a transform refinement such as `null_if` or an extra format. It does not lower semantic confidence.

**Risk weighting \[P1\].** Review order becomes `(100 − score) × impact`. Impact is higher for keys, foreign keys, and fields the objective marks as critical. A weak mapping on a field nobody queries matters less than a medium mapping on the primary key.

### Review and revision behaviour

- **Blocked:** mapper retries up to 2 times with the validation error (bounded repair, as in CGM and SINT-Flow); then it goes to a human.
- **Verifier disagrees:** in P0 the mapping goes to review with the suggested alternative shown. In P1 the proposer gets one revision round (L7) before review.
- **Human edits** create a new spec version and re-run the sample executor on the edited mapping, so edits get evidence too.
- **Unsupported:** stays visible as an open item. The human can write a custom transform (P2 escape hatch) or exclude the field with a reason.
- **\[Opt, P2\]** Approved edits become few-shot examples for later runs on similar sources.

### How the business objective shapes the workflow

The objective is a versioned artifact, `MigrationObjective`, not a prompt string. It holds a statement, whether it was inferred, use cases, key questions with ids, critical fields, exclusions and explicit assumptions. When the user gives none, L1 proposes 2 to 3 candidates from the profile, the user picks one in the UI, and its assumptions stay visible on every page.

- **Silver:** the objective sets emphasis and descriptions, and which entities to build first. It does not drop source fields. Fields the objective ignores still land in silver or stay recoverable in bronze. **\[Design\]**
- **Gold:** each gold table must cite the question ids it serves; uncited gold tables are flagged.
- **Quality:** rules on critical fields get stricter severity, for example quarantine instead of warn.
- **Review:** critical fields get higher impact in risk weighting (P1).
- **Evaluation:** each objective comes with reference questions, so the same data under two objectives is both a demo and a test of whether gold changes for the right reasons.

## F. Data engineering and execution

The run-time half is plain PySpark generated from the approved spec. It runs as its own process, so the code shown in the demo is exactly the code that ran. **\[Req\]** for code generation; the rest is **\[Design\]**.

### Profiling

The profiler walks any inferred Spark schema recursively and knows nothing about Yelp. For each leaf path it records:

- Type as inferred, plus parse-success rates for the candidates: number, boolean, date or timestamp, JSON string, Python-literal string
- Null and empty rate, distinct count, min and max, length range
- The top 10 values by frequency, using Magneto's frequency-weighted sampling rather than random rows
- Pattern signatures such as `dddd-dd-dd` and `"u'...'"`
- Uniqueness, to find candidate keys

Arrays record their element type and length distribution. Structs whose many sparse keys share a suffix pattern are flagged as **map-like** (Open Food Facts' `nutriments.*_100g` is the motivating case; this detection is P1). Arrays of arrays, and nesting deeper than a configured limit, are reported as unsupported items. The profile and a schema fingerprint (a hash of the path-and-type set) become the source contract.

### Nested data

- **Structs** are flattened by path; column names come from the design, not from the path.
- **Arrays** become child entities with `row_source: explode`, generated as `posexplode` so each row keeps `_src_pos`. Empty or null arrays produce no child rows, and the ledger records them as `not_applicable`.
- **Map-like structs and maps** become key-value child entities through `map_entries` (P1).
- **Embedded structures** stored as strings (Yelp's `attributes` values) go through `parse_embedded`. Parse failures are counted in the evidence, and the raw value is kept in quarantine.

### PySpark code generation

Each operator has a Jinja template that renders a PySpark column expression. Entity and gold templates assemble those expressions into functions. The output for each run is a small, readable package:

```
generated/
  config.yaml            # paths or catalog names, batch id, spec version
  bronze.py              # ingest_<source>()
  silver.py              # build_<entity>() per entity, one comment per mapping id
  gold.py                # build_<gold_table>()
  quality.py             # rule predicates, quarantine split, ledger writes
  reconcile.py           # grain-aware checks and report JSON
  run_pipeline.py        # entry point for spark-submit or a Databricks job
  tests/test_smoke.py    # runs on a 50-row fixture
```

Every generated block has a comment such as `# m-017 stars -> business.rating (approved, spec v3)`, linking code back to the spec. In CI the generated code is compiled, linted and run on a fixture. A Databricks notebook export uses the `# COMMAND ----------` source format (P1). A second backend emitting Lakeflow declarative pipeline code from the same spec is P2; it shows the spec is a portable intermediate representation.

### Medallion layers

- **Bronze:** read as text, parse with `from_json`, and keep the raw string, the parsed struct and the metadata columns. Writes for a batch overwrite that batch's partition (`replaceWhere _batch_id = ...`), so reruns never duplicate. On Databricks, bronze can later use Auto Loader in `rescue` mode. Note that Auto Loader [infers JSON columns as strings by default and puts non-conforming data in `_rescued_data`](https://docs.databricks.com/aws/en/ingestion/cloud-object-storage/auto-loader/schema). The local path keeps the raw string for the same guarantee.
- **Silver:** one table per entity, typed, cleaned and deduplicated. Writes use `MERGE` on the primary key, or partition overwrite by batch for append-only facts.
- **Gold:** recomputed from silver per run in P0; incremental merges are P2.

### Data quality and quarantine

Rules compile to Spark boolean expressions and are evaluated per row in a single pass:

- `warn`: the row is written, and the violation is counted per rule.
- `quarantine`: the row goes to `quarantine.<table>` with `_ingest_id`, `rule_ids`, a reason, the offending values and the raw source value.
- `fail`: the table and its dependants stop; the run records the failure.

Table-level rules (uniqueness, foreign-key orphan rate, row count) run after the write and are compared with their tolerance.

### Reconciliation

The central check is not a row-count equation. It is the **disposition invariant**: every bronze record in the batch has exactly one disposition in every target table it is eligible for. A gap means silent loss and fails the run. Checks then depend on each table's declared cardinality:

| Cardinality | Check |
| --- | --- |
| `one_to_one` | loaded + quarantined + deduplicated + excluded = bronze records in the batch |
| `one_to_zero_or_one` | the same sum, plus `not_applicable` where the source path is null |
| `one_to_many` (explode) | child rows loaded + child rows quarantined = sum of array lengths in bronze; empty arrays counted as `not_applicable` |
| `many_to_one` (dedup) | output rows = distinct keys among eligible rows; the removed count is reported per key policy |
| Gold aggregate | grain unique in output; control totals match silver (for example, sum of review counts over included rows); filtered-out rows counted |
| Relationships | orphan rate per foreign key, compared with tolerance |

A business with five categories and no hours shows as `loaded` in `business`, `loaded` with five output rows in `business_category`, and `not_applicable` in `business_hours`.

### Schema drift and evolution

Each new batch is profiled and diffed against the approved source contract. Lineage then gives the blast radius: only tables that read a changed path are affected.

| Change | Detection | Handling | AI? | Human? |
| --- | --- | --- | --- | --- |
| Added field | Path in batch, not in contract | Bronze keeps it; spec runs unchanged; reported as unmapped. Optional remap proposal | P1, optional | Approve any new mapping |
| Missing field | Path absent or 100% null | Nullable target: run and warn on the null-rate jump. Required or key target: block that table | No | Required fields only |
| Type widening | int to long, int to double | Accept automatically under policy | No | No |
| Incompatible type change | Number to string, new date format | Transform success drops; affected table quarantines; remap proposed | Yes (P1) | Yes |
| Renamed field | An added and a missing path in the same batch with similar value signatures | Candidate pairs ranked deterministically, verified by LLM, then approved | Yes (P1) | Always |
| Nested structure change | Same leaf name and value signature under a different parent | Treated as a rename | Yes (P1) | Always |
| Value format or meaning change | Profile shift against the baseline (range, distinct values, pattern mix) and rule failure spikes | Flagged as possible semantic drift; nothing changes automatically | Can hypothesise | Always |

Each batch gets one of four verdicts: **compatible** (run), **compatible with warnings** (run and report), **requires remap** (affected tables blocked or quarantined, the rest run), or **incompatible** (halt). Approved patches create a new spec version against a new source contract version. Earlier runs keep pointing at the versions they used.

### Reproducibility and idempotency

- `_ingest_id` = hash of source id, source file, raw line and occurrence index. It is stable across reruns, and exact duplicate lines stay distinguishable.
- `_batch_id` = hash of the batch manifest: paths, sizes, checksums.
- Rerunning the same spec version on the same batch overwrites that batch's partitions and merges on keys. A test runs the pipeline twice and compares table checksums.
- Design-time nondeterminism is contained: LLM responses are cached by prompt hash, prompts are versioned, and the run only ever sees a frozen spec.
- Every run records spec version, code hash, manifest hash, operator registry version, and Spark and Delta versions.

## G. Evaluation strategy

The evaluation separates five questions, so no single exact-match score can punish a valid alternative design. Reference labels are written before prompts are tuned, and every result is reported with its sample size and its non-LLM baseline. **\[Req\]** is that accuracy is measured honestly; the rest is **\[Design\]**.

### Five evaluation modes

| Mode | Question | How it is measured |
| --- | --- | --- |
| 1. Open-ended design | Is the agent's target design sound, even if it differs from mine? | Structural checks plus concept-level alignment to a reference, aligned by source lineage |
| 2. Fixed-target matching | Given my target schema, does the mapper pick the right sources and transforms? | Standard schema-matching accuracy, including "no match" |
| 3. Transformation correctness | Are the output values right? | Cell-level accuracy on hand-written golden records |
| 4. Objective fulfilment | Can gold answer the business's questions? | Answerability and answer correctness on reference questions |
| 5. End-to-end migration | Does the whole thing run, reconcile, catch bad data and survive drift? | Run success, invariants, injected-fault recall, drift classification |

**Mode 1 without the matching trap.** Every target column carries its source paths. The predicted design can therefore be aligned to the reference through shared source fields, not names. A predicted `business.rating` and a reference `business.stars` both come from `stars`, so they align without any name similarity. On that alignment, the evaluation measures:

- **Coverage:** the share of source paths mapped or explicitly excluded with a reason. Target is 100%.
- **Concept coverage:** the share of reference concepts represented at an acceptable grain. The reference lists acceptable alternatives, such as "hours as 7 columns *or* as a day-level child table".
- **Structural soundness:** declared keys unique, grain holds, arrays normalised rather than stringified, no concept represented twice (the minimality criterion from Batini et al., via SINT-Flow), types plausible for their values.
- **A short human rubric** (1 to 5) for understandability and fit to the objective, scored by you. LLM-as-judge is P2 and only reported next to the human scores.

**Mode 2 comes free from the architecture.** The mapper already works against a frozen schema, so feeding it the reference silver schema is a configuration, not new code. This yields the standard metrics: accuracy at 1, and precision, recall and F1 over correspondences, with "no match" scored (Matchmaker's definition). It is also the most comparable number to the literature.

### Ground truth, built before implementation

After the profiler exists and before any prompt is written, create these fixtures for the Yelp business sample:

1. **Reference concept inventory:** every source path, the concept it carries, acceptable target representations, and fields that should be excluded or flagged. Yelp business has roughly 60 leaf paths, including attribute keys.
2. **Reference silver schema** for mode 2, with correct source paths and transforms per column.
3. **Golden records:** 30 to 50 source records chosen to cover edge cases (null attributes, nested dict strings, odd hours), with hand-written expected silver rows.
4. **Objective questions:** 5 questions each for two objectives, with reference SQL and expected answers on the sample.
5. **Perturbation catalogue** with expected outcomes (next section).

This takes about one day of focused human work. It is the most valuable day in the project, because it fixes what "correct" means before the system can bias it.

### Avoiding leakage

- Fixtures never appear in prompts or few-shot examples. Prompts get the operator catalogue and generic conventions only.
- Perturbations are split into development and test sets by seed and by type. Some perturbation types appear only in test. Thresholds and weights are tuned on development only.
- Prompt versions and the code commit are frozen and tagged before test runs.
- Generalisation datasets follow strict rules (cross-dataset evaluation, below).
- Yelp may be in pretraining data. Opaque-name perturbations measure how much accuracy depends on recognisable names; MaDI-Bench raises the same concern.

### Baselines

| Baseline | Used in | What it does |
| --- | --- | --- |
| Flatten-and-explode heuristic | Mode 1, 5 | Every scalar leaf becomes a column in one table; every array becomes a child table; types as Spark infers them; first fully unique column is the key; no objective |
| Name similarity plus type compatibility | Mode 2 | Best target by normalised string similarity above a threshold, else "no match"; optionally COMA via the open-source `valentine` package, as SINT-Flow used |
| Random and proposer-only ordering | Confidence | Review order by random shuffle, or by the LLM's self-rating alone |
| Name-diff drift detector | Drift | Exact path diff only; no rename detection |

### Perturbation testing

Generated from the Yelp sample with seeds, following MaDI-Bench's difficulty knobs. Each perturbation comes with an expected outcome:

| Perturbation | Example | Expected outcome |
| --- | --- | --- |
| Renamed field | `stars` to `rtg` or `f_07` | Drift: rename candidate, remap proposed, same silver output after approval |
| Added field | new `attributes.EVCharging` | Compatible; reported unmapped |
| Missing field | `postal_code` removed | Nullable: warn. Key field: table blocked |
| Nested structure change | `latitude` moved under `location` | Treated as a rename |
| Type change | `review_count` as string `"12"` | Remap or cast refinement; same values after approval |
| Inconsistent format | dates in three formats; booleans as Y/N | Transform refinement suggested; values parsed |
| Duplicates | 3% duplicated `business_id` | Dedup counts in ledger; key uniqueness holds after dedup |
| Invalid values | stars = 7, latitude = 200 | Quarantined by range rules; mapping score unchanged |
| Ambiguous mapping | two plausible rating fields | Flagged for review with both candidates |

### Cross-dataset evaluation

- **Primary: Yelp business sample.** Development data; all modes.
- **Robustness: Yelp perturbations.** Test split reported separately from development.
- **Development generalisation: Open Food Facts sample** (2,000 to 5,000 products). It enters in P1, after the P0 loop works on Yelp. Fixes it triggers must be generic and are logged; it is no longer "unseen" after the first fix.
- **Held-out generalisation: one more public nested dataset**, run once on a tagged commit with no code changes, at the end. A good candidate is the USGS earthquake GeoJSON feed: nested geometry and properties, epoch-millisecond timestamps, and natural range checks on magnitude, depth and coordinates. **\[Open\]** Confirm the choice.
- **Objective variation:** the Yelp sample under two objectives. Measured by mode 4 per objective, plus the share of gold tables that differ.

### Confidence and human review evaluation

On every labelled mapping (modes 1 and 2, clean plus perturbed), mark each mapping correct or incorrect, then measure:

- **Error recall:** share of incorrect mappings that were flagged. This is the headline safety number, because unflagged errors are the real risk.
- **Flag precision:** share of flagged mappings that were actually incorrect, which is the review burden.
- **Accuracy against automated coverage:** accuracy of the auto-accepted set as the auto-accept threshold moves.
- **Accuracy against review effort:** sort by review priority, simulate a reviewer fixing the lowest k% (k from 0 to 50), and plot final accuracy. Compare against random and proposer-only ordering. This mirrors Matchmaker's deferral experiment, where entropy-based deferral beat random.
- **Time saved (P1):** your own timed effort to label the reference mapping from scratch, against your time to review only flagged items.

### Metric priorities

| Metric | Mode | Priority | Effort |
| --- | --- | --- | --- |
| Pipeline success and disposition invariant | 5 | P0 | Low |
| Fixed-target mapping accuracy against name baseline | 2 | P0 | Low, once fixtures exist |
| Golden-record cell accuracy | 3 | P0 | Medium (fixtures) |
| Injected invalid-value recall (quarantine catches planted faults) | 5 | P0 | Low |
| Error recall and flag precision at the chosen threshold | Confidence | P0 | Low |
| Accuracy against review effort, with baselines | Confidence | P1 | Low |
| Design coverage, concept coverage, structural checks | 1 | P1 | Medium |
| Drift classification accuracy on perturbation test split | 5 | P1 | Medium |
| Objective question answerability | 4 | P1 | Medium |
| Run-to-run variance across 3 design runs | All | P1 | Low (cost only) |
| Generalisation results (Open Food Facts, held-out) | 1, 5 | P1 to P2 | Medium |
| LLM-judge rubric, calibration curves, cost and latency | All | P2 | Medium |

### Known limitations of the evaluation

- About 60 to 100 labelled mappings per dataset give wide uncertainty. Report counts ("54 of 60") and bootstrap intervals, not bare percentages.
- One annotator, who also built the system, means bias in labels and in the design rubric.
- Perturbations are synthetic. They test robustness to known change types, not the open-ended mess of real migrations.
- Thresholds come from a small development set and may not transfer.
- Published research results (Matchmaker, Magneto, CGM, SINT-Flow) come from other domains and setups. They motivate the design but predict nothing about this system's numbers.

## H. Prioritised feature roadmap

P0 delivers the full assignment end to end on Yelp: an AI-designed, reviewed and executed pipeline with drift basics and an honest P0 evaluation. P1 makes it robust and differentiated. P2 is the ambitious vision. Sizes: S is under half a day of AI-assisted work, M is half to one and a half days, L is one and a half to three days. Rubric shorthand: Pipe (working pipeline, 30%), DE (data engineering, 25%), Acc (accuracy, 20%), Pitch (15%), Pres (presentation, 10%).

### P0: essential, working end to end

| ID | Feature and purpose | Depends on | Acceptance criteria | Size | Rubric |
| --- | --- | --- | --- | --- | --- |
| F01 | Foundation: service layer, CLI, run workspace, config, test harness | none | `dma run create` makes a run folder; service functions callable from CLI and tests | M | Pipe |
| F02 | Spec models in Pydantic, including evidence, score, review, lineage and objective fields; JSON schema export; content hashing | F01 | Round-trips to JSON; editing makes a new version with a parent link | M | DE, Acc |
| F03 | Operator registry with the P0 vocabulary | F02 | Each operator has an argument schema, type rule, PySpark template, sample implementation and unit tests | M | DE |
| F04 | Ingest and bronze: raw string, parsed struct, metadata, deterministic ids, batch manifest | F01 | Running twice gives identical bronze checksums | M | Pipe, DE |
| F05 | Generic profiler: nested paths, stats, top values, embedded-string detection, candidate keys, fingerprint | F04 | Runs on Yelp and a synthetic nested fixture with no dataset-specific code | M | DE |
| F06 | Code generator for silver plus executor as a separate Spark process | F02, F03, F04 | A hand-written Yelp spec renders a package that runs standalone via spark-submit | L | Pipe |
| F07 | Quality rules, quarantine and disposition ledger | F06 | warn, quarantine and fail behave as specified; disposition invariant enforced | M | DE |
| F08 | Gold P0 vocabulary and code generation | F06 | Single-entity aggregates with filters; grain uniqueness checked in the run | M | Pipe, DE |
| F09 | Quality and reconciliation report, HTML and JSON | F07, F08 | Per-table cardinality-aware checks, rule results, quarantine reasons | M | Pipe, Pres |
| F10 | Streamlit shell, read-only: runs, upload, objective box, profile, spec, run button, report | F01, F05, F09 | Clicks through a run using the hand-written spec | M | Pres |
| F11 | LLM client: structured outputs, retries, prompt versions, cache, cost log | F02 | Cached replay reproduces a design run exactly | S | Pipe |
| F12 | Evaluation fixtures, built before F13 to F15 prompts are tuned | F05 | Concept inventory, reference schema, golden records and objective questions committed with a timestamp | M | Acc |
| F13 | Objective framing (L1) | F05, F11 | Given text, a structured objective; given none, candidates with assumptions | S | Pitch, DE |
| F14 | Target design (L2), design validator and freeze | F11, F13 | Valid silver design on Yelp; every source path mapped or excluded; validator findings shown | L | DE |
| F15 | Gold design (L3) | F08, F14 | Every gold table cites at least one objective question and passes the gold validator | M | DE, Pitch |
| F16 | Mapping (L4), spec validation, sample execution and bounded repair | F03, F14 | Every target column mapped, unsupported, or blocked with a reason | L | Acc, DE |
| F17 | Verifier (L5) and evidence score with breakdown and bands | F16 | Every mapping has a verdict, score and contributions | M | Acc |
| F18 | Review workflow: approve, edit, reject in the UI and CLI; versioned spec; only eligible mappings execute | F10, F17 | An edit creates spec v+1 with evidence re-run; a blocked mapping never executes | M | Acc, Pres |
| F19 | Evaluation harness P0: fixed-target mode, name baseline, golden records, injected-fault recall, error recall and flag precision | F12, F16, F17 | One command writes the P0 metric table | M | Acc |
| F20 | Drift P0: schema diff against the contract, deterministic handling of additions, missing fields and widening, batch verdicts | F05, F06 | An additive batch runs; a missing key field blocks only its table | M | DE |

### P1: robust, differentiated, impressive

| ID | Feature and purpose | Depends on | Acceptance criteria | Size | Rubric |
| --- | --- | --- | --- | --- | --- |
| F21 | Perturbation generator and catalogue, with development and test splits | F05 | At least 9 perturbation types, seeded, each with expected outcomes | M | Acc, DE |
| F22 | Drift P1: rename and move detection, LLM remap (L6), approval, partial runs by blast radius | F16, F18, F20 | Renamed field remapped after approval; unaffected tables still run | L | DE |
| F23 | Databricks Free Edition backend: config profile, notebook export, job run | F06 | The same spec runs on Free Edition with matching row counts and dispositions | M | Pitch, Pres |
| F24 | Multiple source files and relationships (Yelp review, user): foreign-key checks, star-schema gold | F08, F14 | Orphan rates reported; gold joins only along declared relationships | M | DE |
| F25 | Gold P1 vocabulary: expression tree for metrics, conditional aggregates, time buckets, having | F08 | Calculated metrics validated by type and compiled | M | DE |
| F26 | Objective comparison: two objectives on the same data, with a side-by-side design diff | F13, F15 | Silver mostly shared, gold differs, each answers its own questions | M | Pitch, Pres |
| F27 | Open Food Facts run and generic profiler extensions (map-like structs, dynamic keys) | F05, F14 | Completes with no Yelp-specific code; fixes logged as generic | M | DE, Acc |
| F28 | Review-effort evaluation: accuracy against coverage and against review effort, with random and proposer-only baselines | F19 | Curves generated by the harness | S | Acc |
| F29 | UI P1: evidence panel with before-and-after samples, table previews, quarantine inspector, code viewer, run history, drift page | F18 | Every artifact in the demo script is visible in the app | M | Pres |
| F30 | Verifier revision round (L7) | F17 | One revise-and-reverify cycle before human review | S | Acc |
| F31 | Run-to-run variance across 3 design runs | F19 | Variance reported per metric | S | Acc |
| F32 | Risk-weighted review priority | F17 | Keys and critical fields rise in the queue | S | Acc |
| F33 | Design evaluation, mode 1: lineage alignment, coverage, structural checks, rubric | F12, F14 | Mode 1 table generated | M | Acc |
| F34 | Objective fulfilment, mode 4: answerability and answer checks | F12, F15 | Per objective: questions answerable and correct | M | Acc, Pitch |

### P2: if time permits

| ID | Feature and purpose | Depends on | Acceptance criteria | Size | Rubric |
| --- | --- | --- | --- | --- | --- |
| F35 | Self-consistency: k mapping proposals against the frozen schema, voting as evidence | F16, F31 | Only if F31 shows instability; agreement added as a score signal | M | Acc |
| F36 | Verifier from a different model family | F17 | Correlated-error comparison reported | S | Acc |
| F37 | Lakeflow declarative pipeline backend using `dp.expect` and related | F06, F23 | The same spec emits a declarative pipeline that runs on Free Edition | M | Pipe, Pitch |
| F38 | Column-level lineage visualisation in the UI | F29 | Any gold metric traces back to source paths | M | Pres |
| F39 | Held-out third dataset, run once on a tagged commit | F27 | Results reported with no code changes | S | Acc |
| F40 | Existing target schema as a product input in the UI | F19 | User uploads a target; design step skipped | S | Pitch |
| F41 | Source documentation input (data dictionaries) | F14 | Docs measurably change design or mapping on a test case | M | DE |
| F42 | Learning from approved corrections as few-shot examples | F18 | Improvement measured on a later run, not assumed | M | Acc |
| F43 | `custom_expr` escape hatch with mandatory review | F03 | Parsed and run on sample; never auto-accepted | S | DE |
| F44 | Calibration analysis: reliability diagrams; isotonic fit only if the sample size supports it | F28 | Reported with intervals | S | Acc |
| F45 | Slowly changing dimensions (type 2), incremental gold, window metrics | F25 | Correct results on a fixture | L | DE |

### Foundations laid in P0 for later features

These cost little in P0 and prevent redesign later:

- The spec already carries `evidence`, `score`, `review`, `cardinality`, lineage columns and the objective reference, even while some are filled by simple logic.
- An operator registry from day one, so new operators and backends plug in.
- A service layer under the UI, so pages are added without touching logic.
- Immutable versions for specs, contracts and objectives, so drift, review and history need no migration of stored artifacts.
- An LLM cache and prompt versions, so evaluation and demos are reproducible.
- An environment-neutral config (paths or catalog names), so Databricks is configuration, not a rewrite.
- The disposition ledger from the first pipeline run, so reconciliation never has to be retrofitted.

## I. Implementation sequence

The deterministic pipeline comes first, so the 30% working-pipeline criterion is secured before any prompt is written. Every milestone ends with something you could show a client. Feature ids refer to Section H.

1. **M0: Foundations and fixtures.** F01, F02, F03 (core operators), F04, F05, F11, then F12 straight after the profiler. Tests: operator unit tests, bronze idempotency test.
   - Demo: `dma profile` on the Yelp sample prints a readable profile; reference fixtures are committed.
2. **M1: Deterministic vertical slice.** F06, F07, F08, F09, and F10 read-only, all driven by a **hand-written Yelp spec** that is itself a valid instance of the generic model. Tests: a regression test snapshots the slice's outputs on a 50-row fixture.
   - Demo: in the app, upload, run and view the report. The generated package runs standalone. The pipeline criterion is met.
3. **M2: AI design.** F13, F14, F15, plus a read-only design page. Until the mapper exists, the designer's source hints compile into simple cast mappings so runs still work; this shim is deleted in M3.
   - Demo: upload, type an objective, get an AI-designed silver and gold schema, approve, run.
4. **M3: AI mapping, verification and review.** F16, F17, F18. The mappings page gains approve, edit and reject.
   - Demo: the full agent loop, with a review queue sorted by priority and evidence on every item.
5. **M4: P0 evaluation and drift basics.** F19, F20. Run the P0 metric table on Yelp against the baselines.
   - Demo: **P0 complete.** Assignment-complete and presentable: design, map, verify, review, generate, run, reconcile, additive drift, honest numbers.
6. **M5: Robustness.** F21, F22, F28, F30, F31. Prompt and threshold tuning on development perturbations only, then one frozen test run.
   - Demo: batch 2 with a rename, a nested move and a type change; targeted remap; partial run; review-effort curve against baselines.
7. **M6: Breadth and credibility.** F23 first (a Databricks run de-risks the demo), then F24, F26, F25, F27, F32, F33, F34.
   - Demo: the same spec running on Databricks Free Edition; two objectives side by side; Open Food Facts processed without code changes.
8. **M7: Product polish and presentation.** F29 (much of it lands incrementally from M3 on), the final evaluation report, slides, demo script rehearsal and a screen recording as fallback.
   - Demo: the full script in Section B.
9. **M8: P2 as time allows.** Order by value for the presentation: F37 (Lakeflow backend), F39 (held-out dataset), F38 (lineage view), then the rest.

How the UI avoids blocking engineering: each capability lands first as a service function with a CLI command and a test, then as a page that only renders artifacts. Pages stay read-only until the spec model stops changing (after M3), so schema churn never forces UI rewrites. Spark always runs as a subprocess, so the UI stays responsive and never holds a Spark session.

Testing runs throughout: unit tests per operator; a snapshot regression test of the end-to-end slice from M1; validation tests that every LLM output parses; and the evaluation harness rerun at the end of each milestone from M4, with results kept per milestone so progress is visible.

## J. Risks and unresolved decisions

The biggest risks are environment friction with Spark and Databricks, and an evaluation too small to separate real improvements from noise. Both are handled by sequencing: local first, with fixtures early.

### Technical risks

| Risk | Impact | Mitigation |
| --- | --- | --- |
| Local Spark, Java and Delta version friction | Lost days in M0 | Pin versions on day 1; one install script; a container image if needed |
| Generated code works locally but not on Databricks serverless | Demo risk | Plain PySpark and Delta only; config-driven paths; run on Free Edition early in M6, not at the end |
| Free Edition limits: serverless only, [restricted outbound internet, one active pipeline per type, 5 concurrent job tasks](https://docs.databricks.com/aws/en/getting-started/free-edition-limitations) | Agent cannot call LLMs from Databricks; few concurrent jobs | LLM work stays local by design; the generated pipeline needs no internet; one job per run |
| LLM output malformed or inconsistent across runs | Flaky demos and evaluation | Pydantic validation with retries; cache; temperature 0; measure variance (F31) |
| Verifier shares the proposer's blind spots | Errors pass as `agree` | Verifier sees executed outputs, not rationale; different model family in P2 (F36); measure error recall honestly |
| Prompts grow too large on wide sources | Truncation and quality drop | Mapping runs per entity with profile slices; the design prompt summarises paths with top values only. Retrieval only if a source exceeds about 300 paths |
| `parse_embedded` on Python-literal strings is unsafe or brittle | Wrong parses | Use a safe literal parser (no `eval`); failures counted and quarantined |
| Small evaluation sets | Differences look real but are noise | Report counts and intervals; avoid ranking variants on 1 to 2 point gaps |

### Sources of unnecessary complexity to avoid

- Agent frameworks, multi-agent orchestration or vector databases. The call graph is fixed and fits in plain Python.
- Arbitrary SQL in gold, or a general expression language in silver, before the constrained vocabulary is exhausted.
- A custom frontend. Streamlit is enough for a client demo.
- Supporting CSV, Parquet or databases in P0. Dataset-agnostic does not have to mean format-agnostic yet.
- Learned confidence weights or calibration on fewer than a few hundred labels.
- Streaming, CDC or slowly changing dimensions before P2.

### Research assumptions that may not transfer

- **Matchmaker and Magneto** match into a *given* target schema with many tables (healthcare, biomedical). Here the agent designs the target, sources are narrower and fit in one prompt, so their retrieval stages are unnecessary.
- **CGM's** large gains came from record-level matching against catalogues of about 12,000 targets with exact structural keys. Here, hard checks act as gates on executability; the gain will be smaller and of a different kind.
- **SINT-Flow's** self-consistency gains (3% for GPT-5.2, 13% for Qwen) were for schema integration across many tables. With one source and a frozen schema, the benefit may be small; F31 decides whether F35 is worth building.
- **MaDI-Bench** found value normalisation was the weakest step across pipelines. That transfers as a warning, not a number: expect most real errors in transforms and value maps, not column choice.
- **SchemaBridge's** finding that types and nullability are weakest comes from text-to-schema generation without data. With profiles available, type errors should be rarer, but nullability will remain a judgement call.

### Ambiguous assignment requirements

- **"Mapping" when the agent designs the target.** Interpreted here as source-path-to-target-column mappings with transforms, plus fixed-target mode for comparable accuracy.
- **"PySpark or Delta Live Tables code."** PySpark is primary; Lakeflow declarative code is P2. Confirm that is acceptable. **\[Open\]**
- **"Confidence score for each mapping."** Interpreted per target column, with a separate design-level confidence for entities and keys shown at design review.
- **"Handles changing data."** Interpreted as schema and format drift across batches, not slowly changing dimensions.
- **"Quality report."** Interpreted as rule results plus reconciliation and dispositions, in HTML and JSON.
- **Public data rules.** Yelp's dataset has its own terms of use; check them before showing samples publicly. **\[Open\]**

### Decisions to settle before implementation

1. LLM provider and model for each call, and whether the verifier uses a different model from day one. **\[Open\]**
2. Spark and Delta versions. Pick them to match the Databricks serverless runtime you will demo on. **\[Open\]**
3. Spec storage format: JSON on disk with YAML views in the UI is recommended. **\[Design\]**
4. The `_ingest_id` scheme in Section F. **\[Design\]**
5. Auto-accept policy: whether the 75 threshold auto-accepts in P0, or everything needs a click until evaluation supports a threshold. **\[Open\]**
6. Silver keeps all mappable fields regardless of objective (recommended), or the objective prunes silver. **\[Open\]**
7. Sample size for design: 2,000 records recommended. **\[Design\]**
8. Naming conventions: snake\_case, singular entity names, `_id` suffix for keys. **\[Design\]**
9. Deadline: it decides how far past P0 to plan. **\[Open\]**

### Where this plan disagrees with the feedback

- **One verifier pass is right for P0, but not as an independent check.** A same-family verifier is a second opinion, not an independent one. The plan reduces correlation by changing its inputs (executed outputs, no rationale) and measures it in P2. It should not be presented as independent verification until a different model family is tested.
- **Dataset-agnostic, yes; format-agnostic, not yet.** The profiler, spec and engine must avoid any Yelp logic from day one. Abstracting over file formats before a second format is needed adds cost without evidence.
- **The objective should not prune silver.** The feedback says the objective should influence entity selection and mapping decisions. That is accepted for gold, emphasis and priorities. Silver is the reusable conformed layer, though; tying it to one objective throws away data the next objective needs.
- **The UI should stay read-only through M2.** An early UI is right, but early editable UI couples the frontend to a spec model that will still change. Editing arrives in M3 with the review workflow.
- **The numeric score should be secondary to its breakdown.** A single number invites over-reading even with disclaimers. The UI shows the band and contributions first and the number for sorting.

## K. Effort estimates

P0 takes about 8 to 11 focused days; P0 plus P1 about 15 to 20; everything about 22 to 30. Human work, not code generation, sets the pace. Assumptions: one person; heavy use of Claude Code; strong Python and LLM-pipeline experience; new to Spark and Databricks. These are planning estimates with wide uncertainty, not commitments.

| Scope | AI-assisted code generation | Human effort: decisions, verification, debugging, evaluation | Total focused days |
| --- | --- | --- | --- |
| P0 (M0 to M4) | 4 to 5 days | 4 to 6 days: version pinning and Spark debugging (1 to 2), fixtures (1), prompt iteration (1), reviewing generated code (1), P0 evaluation runs (0.5) | 8 to 11 |
| P0 + P1 (to M7) | +3 to 4 days | +4 to 5 days: Databricks porting (1), drift and perturbation tuning (1 to 2), Open Food Facts debugging (1), evaluation analysis (1) | 15 to 20 |
| P0 + P1 + P2 | +3 to 5 days | +4 to 5 days: model comparisons, held-out run, lineage UI review, calibration analysis | 22 to 30 |
| Presentation, any scope | none | 1 to 1.5 days: slides, pitch numbers, demo rehearsal, recording | add to each row |

Why human effort dominates:

- Spark, Java and Delta environment issues and Databricks quirks need hands-on debugging; generated code cannot fix a misconfigured runtime.
- Fixtures and labels must be written by a person, or the evaluation measures the model against itself.
- Prompt quality is judged by reading outputs on real data, which is slow.
- Generated code still needs reading; the demo depends on understanding every line that runs.

**If the deadline is about a week \[Open\]:** aim for P0 plus three P1 items with the best rubric return: F22 (rename drift), F28 (review-effort curve) and F23 (Databricks run). Leave the rest as "what we would build next" in the presentation, which the rubric rewards for openness.
