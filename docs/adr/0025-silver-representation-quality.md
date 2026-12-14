# 0025. Silver representation quality: L2 types what the source encodes, and a second axis scores it

Proposed · 2026-12-14 · implemented in part on `claude/silver-representation-quality` (see Implementation status)

**Context.** A UI run on the Yelp 2,000-record sample (`yelp-dataset-test-49f092`) produced an approved spec, v004, with 57 mappings: 55 identity, one `cast`, one `trim`. All 37 `attributes.*` columns hold the raw source text. That includes `'True'`/`'False'`/`'None'` strings, quoted enums written two ways (`u'free'` and `'free'` are distinct WiFi values), numeric strings (`RestaurantsPriceRange2` `'2'`), and six Python-literal dicts kept as opaque strings. Evidence from the migration's artifacts:

- **L2 decided it.** `designs/v001.json` declares every attribute column `type: string`, `semantic_role: null`, no domain, with descriptions such as "Raw attribute: …" and "…as a Python literal string". It was produced in one attempt with no findings.
- **L4 could not do otherwise.** `mapping/v1` freezes the design and requires each chain to end in exactly the column's type (`agent/mapping.py`, "the chain produces boolean, but the column is string"). `to_boolean` into a `string` column is rejected, so identity was the valid answer. The cached L4 answer proposes no alternatives, and spec versions v001 to v004 never change a transform: nothing was proposed and rejected, and nothing was repaired.
- **Every check confirmed the weak target.**
  - Design validation's `type_consistent` asks only whether raw values contradict the declared type, and `string` is never contradicted.
  - The six dict columns were `not_assessed` with "its type is checked at mapping time" (`service/design_validation.not_assessed`). At mapping time the chain is string→string identity: the deferred check was never resolved, yet nothing records that it is still open.
  - L5 agreed because the column's own definition says "raw string".
  - The transform signal is trivially `strong` for identity.
  - Result: mapping scores of 65 ("agree") on columns that fall short of silver.
- **Human review did not catch it.** 55 mappings were approved in one bulk action (approval `a-0002`), then given final approval. Nothing in review distinguished "correct mapping" from "adequate target".
- **The registry was not the limit.** `to_boolean`, `cast`, `null_if`, `map_values`, `regex_extract` and `parse_embedded` + `get_field` cover it. `parse_embedded(format=python_literal)` also accepts a scalar `ddl`, which turns `u'free'` into `free`, `True` into `true` and `None` into null in one safe step (`ast.literal_eval`, length-capped). Neither prompt says so: `mapping/v1` presents `parse_embedded` as dict-only, and L2 sees only the pre-transform operators.
- **The standard is already written down.**
  - The glossary defines silver as "typed, cleaned entity tables".
  - `design/v3` opens with the same words.
  - Decision D6 in the frozen Yelp reference (`eval/yelp/reference_design.json`) applies it: strip `u'..'`/`'..'` quoting; `'None'` → null; `'True'`/`'False'` → boolean; embedded dicts → one column per key.
- **Nothing measures L2's design.** The evaluation scores L4 against the reference (fixed) design, and golden records under that design. L2 never runs in an evaluation.
- **Numeric-looking is not numeric.** The Open Food Facts run (`open-food-facts-100-records-test-4addd1`) shows why a pure encoding rule would be wrong:
  - `code`, `_id` and `id` are 100% 13-digit strings with leading zeros (`0000101209159`): barcodes, and unique.
  - `agribalyse.code` holds 5-digit category codes.
  - All of them must stay strings. Postal codes, account numbers and phone numbers behave the same way.
- **One real registry gap.** L5 disagreed with `business_category.category` (score 18) and asked for HTML-entity decoding. The objective and the design both call for it, and no operator does it.

The root problem is that the system scores only **mapping correctness** (does this source and chain fill the column as defined?). It never scores **representation quality** (is the column, as defined, a good silver representation of what the source encodes?). Every signal answers the first question, so a weak definition propagates with high confidence.

## Principles

- **Two axes, never folded together.** The evidence score stays mapping-correctness evidence (ADR-0018). Representation quality is reported beside it, with its own states.
- **Encoding is evidence, not proof.** How a string looks suggests a type. Semantic role, leading zeros, fixed widths, cardinality and exact-range limits can overrule it. When the evidence conflicts, the system asks rather than decides.
- **Honest coverage.** Every representation assessment is `clean`, `issues` or `not_assessed`. Too few values, no executed outputs or an unsupported case is `not_assessed`, never `clean`. A check deferred to a later stage stays open until something actually assesses it.
- **Humans keep authority, with a trace.** A person may accept a raw or otherwise imperfect representation, but only by an explicit acknowledgement that records who, when and why. No bulk action passes a representation finding silently.
- **Dataset-agnostic.** Rules come from profile evidence classes and `dma.yaml` thresholds, never from field names of one dataset. Generation prompts never see a reference design. The Yelp reference is a regression benchmark, not the definition of a correct design.
- **No new LLM stage.** Everything below is deterministic code, a prompt revision, or a check on executed outputs.

## Decision

Eight changes. Each can land on its own and is listed in rollout order.

### 1. Evaluation: measure the agent's own design, end to end (first)

A new experiment runs L2 and then L4 on the benchmark source with the evaluation objective. It then runs the same automated approval policy as the fixed-target executed experiment, and the pipeline. The objective is written for the evaluation and names no reference decision, and L2 never sees the reference design. L3 does not run: gold is not under test here.

**Matching by semantic identity.** A reference column and an agent column correspond when they have the same:

- **Entity correspondence:** root entity to root entity; an exploded entity to the one exploding the same path.
- **Source path:** for the agent, from the column's `source_hints`, which is L2's decision.
- **Extracted key:** the `get_field` path of the column's chain. For the reference, this comes from the benchmark chain (`benchmark_prerequisites.yaml`, e.g. `BusinessParking` → `lot`). For the agent, it comes from L4's chain, because the design does not record keys.

An agent column hinting an embedded path whose chain extracts no key has key "none". It therefore matches no keyed reference column. Several columns extracted from one dict are told apart by key, and an opaque string never stands in for them. A reference column with no match is a miss and stays in the denominator.

The results keep four measures apart, each with its own stated denominator, under two families:

| Family | Measure | Metric ids | Denominator |
| --- | --- | --- | --- |
| Fixed reference design (existing) | Mapping correctness | `fixed_target.agent`, `review.*` | reference mapping labels |
| Fixed reference design (existing) | Clean-value agreement | `golden_agent.*` | golden cells (and rows) named |
| Agent's own design (new) | Design quality | `design.columns`, `design.types_exact`, `design.types_family` | reference columns applicable to the profile |
| Agent's own design (new) | Source coverage | `coverage.*` | contract leaves; embedded paths in the profile |
| Agent's own design (new) | Clean-value agreement | `e2e.cells`, `e2e.rows` | golden cells named; rows the run gave in matched entities |

Notes on the new measures:

- **Design quality.**
  - `design.columns`: a reference column has a semantic match.
  - `design.types_exact`: the match has the reference type.
  - `design.types_family`: the match has the same type family (integral, fractional, boolean, string, date, timestamp). This keeps `double` versus `decimal(2,1)` apart from `string` versus `boolean`.
- **Source coverage.** It counts:
  - leaves read, `unmapped`, `excluded` and `unsupported`, from the spec's completed dispositions
  - for embedded paths: `extracted` (keys extracted), `opaque` (read as one string), `disposed`
  - every exclusion's reason, listed in the failing-example detail

  Coverage is reported, not scored right or wrong. It makes exclusions visible so a better `design.*` result bought with exclusions shows up.
- **End-to-end clean-value agreement.** Agent rows are renamed to reference names through the correspondence. Golden records are then scored with the reference types, so `"True"` never equals `true` and `u'free'` never equals `free`. A reference column with no match misses every cell it names. Agent entities with no reference counterpart are reported, not scored.

A design that fails its static validator, or a run that publishes no silver, is `not_executable` with the reason, never a score. Failed data checks are recorded as a metric (`e2e.design_checks`) and overridden under the evaluation policy, as the fixed-target experiment does, so the remaining measures still run. The same scorer can be applied to an existing migration's approved spec, which gives a no-LLM baseline for any past run.

### 2. The profiler records how strings encode scalars

Add a `scalar_encoding` facet to `PathProfile` for string paths. It is computed from the same sample strings as `patterns`. Classes, as shares of non-null values:

- `boolean_literal`: `True`/`False`/`true`/`false`
- `null_literal`: a bare `None`/`null`. A quoted `'none'` is a value, not a sentinel.
- `empty`: an empty or whitespace-only string
- `quoted`: a Python or JSON string literal, `u'…'`, `'…'`, `"…"`
- `integer`, `decimal`: digits only, or a plain decimal
- `plain`: anything else

Counter-evidence is recorded beside it:

- `leading_zero_share`: integer-looking values with a leading `0` and more than one digit
- `fixed_width`: one length covers at least 95% of the values
- `beyond_exact`: integers past 2^53, or past bigint range
- `mixed_quoting`: quoted and bare forms of the same values

Classification runs `ast.literal_eval` only on strings a cheap regex already flagged, under the same length cap as `runtime/embedded.py`. `SampleProfile.summary()` prints the facet when a non-plain class is at least 50% of values, for example `encodes boolean 96%, null-literal 4%` or `encodes integer 100%, leading zeros 100%, fixed width 13`.

### 3. A deterministic design check: `representation_fit`

Add a new `CheckKind` with a new non-blocking status, `advisory`, beside `passed`/`failed`/`not_assessed`. It is computed from the profile and the design, with no Spark and no LLM. Thresholds go in `dma.yaml` `design_checks` as starting priors, for example `encoded_scalar_min: 0.95`.

**Booleans.** A `string` column hinted at a path that holds at least `encoded_scalar_min` boolean and null literals, with at least one boolean literal, is **failed** ("declare `boolean`"). This applies unless the column's `semantic_role` is `name` or `text`, which makes it **advisory**.

**Numbers: evidence, not proof.** Numeric encoding at or above `encoded_scalar_min` gives:

- **failed** ("declare a numeric type") only when all of these hold:
  - `semantic_role` is `measure` or `flag`
  - no value has a leading zero
  - no value is beyond exact range
  - not a fixed-width, high-cardinality path
- **passed, with the reason recorded**, when the role is `identifier`, `foreign_key`, `code`, `address` or `name`, or when any counter-evidence holds. Leading zeros and fixed-width high cardinality are identifier evidence.
- **advisory** otherwise (the role is null or ambiguous): shown in the design checks and in review, never blocking.

**The reverse direction protects legitimate strings.** A **numeric** column hinted at a path with leading zeros, values beyond exact range, or fixed-width high-cardinality values is **failed** ("would lose leading zeros / precision; keep `string`"). This guards the Open Food Facts `code` case.

**Opaque embedded structure** (failed): a `string` column whose only hint is a path with an `embedded` facet. It passes when the design gives one column per meaningful key, or disposes of the path on a ground change 4 accepts.

**Too sparse** (`not_assessed`): fewer than `signature_min_outputs` non-null values, as with `AgesAllowed` (2 values) or `Open24Hours` (1).

**Sentinels respect semantics.** Only bare null literals count as sentinels. An empty string in an `address` or `text` column is a legitimate value and gives no finding.

A failed check uses the existing paths: re-run the design for the affected entities with the findings, or override it. The override (`DesignDecision`) gains a per-column `accept_raw` list, each entry with a reason: the columns a person has deliberately accepted as they are. That acceptance is what changes 6 and 7 honour.

### 4. Dispositions are justified, and exclusion is not a shortcut

A disposition on a path that a design check would otherwise assess must state a `ground`. The static design validator checks each ground against the profile:

- `sparse`: fewer than `signature_min_outputs` non-null values, verified against the profile.
- `redundant`: names the column or path that already carries the information, verified to exist and be read.
- `all_null`: verified against the contract.
- `unsupported`: names the construct silver cannot express (keys that are data, an array inside an array). It is refused for an embedded object whose profile shows a bounded set of keys (at most `embedded_keys_max`), because one column per key represents it.
- `not_meaningful`: allowed only with a reason of at least `disposition_reason_min_words`, and always counted as an exclusion in evaluation (change 1).

An ungrounded or refuted disposition is a static finding, repaired like any other. Coverage reporting (`coverage.*`, and the existing spec dispositions) stays as it is: every leaf is still read or disposed of.

### 5. L2 prompt `design/v4`: what silver representation means

Bump the prompt version (cassettes re-recorded) and add a short, dataset-neutral section:

- Type a column by what its values mean, not how the source stores them. Booleans and quantities spelled as strings become `boolean` or numeric. Identifiers, codes, postal codes, phone and account numbers stay `string` even when they look numeric: leading zeros and fixed widths are part of the value.
- Quoted text becomes the plain string. A bare null literal the source uses for absence is null; a quoted word such as `'none'` is a value.
- An embedded object becomes one column per key that carries meaning, named `<field>_<key>`, all hinting the same path. Otherwise it gets a disposition on a ground from change 4. Never use one opaque string column.
- A `flag` column holding 0/1 is `boolean`.
- Show L2 the mapping operators as one-liners (`agent/operators.catalogue()`), and the `scalar_encoding` facet and its counter-evidence in the profile lines.

Width trade-off: a full per-key design of the six Yelp dicts adds about 42 columns. A dict that is too sparse may still be disposed of on the `sparse` ground.

### 6. Representation evidence: a second axis with three states

Measure each mapping's executed outputs on the validation sample; `sample_execute` already returns the pools. Add a `representation` block to the mapping evidence:

- share of string outputs still quoted (`^u?['"].*['"]$`)
- share still holding a bare null literal
- share of string outputs that are boolean literals, or numbers without counter-evidence
- for an embedded source path, whether the chain starts with `parse_embedded`

Each mapping's level is one of:

- **`clean`**: assessed, and nothing found.
- **`issues`**: assessed, and a share is over its threshold.
- **`not_assessed`**, with why: fewer than `signature_min_outputs` non-null outputs, no executed outputs (blocked, unsupported, or a failed sample run), or a case the measures do not cover (array columns). It is never shown as clean.

Rules:

- **It does not enter `score`.** The review page shows *Mapping confidence* (score) and *Target quality* (level) side by side.
- **Routing:** provisional acceptance additionally requires `clean`. An `issues` or `not_assessed` mapping is `needs_review`, consistent with how unassessed correctness signals already block provisional acceptance.
- **Refinement suggestions** come through the existing `routing.refinement` text:
  - quoted outputs → `parse_embedded` (python_literal, scalar ddl), or `map_values` when `mixed_quoting`
  - bare null literals → `null_if`
  - boolean-like outputs → change the column type, which points back to the design
- **A design `accept_raw` acknowledges an issue.** A column in the design decision's `accept_raw` list shows its level as `issues (accepted: <reason>, <who>)`. It needs no second acknowledgement.

### 7. Review and approval: explicit acknowledgement, never a silent bypass

- **Bulk approval skips flagged mappings.** "Approve all provisional" cannot include `issues` or `not_assessed` mappings, which are never provisional. Ordinary bulk "approve" of selected mappings also skips them. The result says how many were skipped and why.
- **Acceptance is a new review action.** A person accepts a representation finding with `accept_representation`, which names the mapping ids and needs a non-empty justification. It is recorded in `approvals.jsonl` like any action, with who and when. It may cover several mappings at once, but only ones the person selected; it never applies to "all".
- **Final approval** is refused while any mapping is `issues` without an acknowledgement (from this action or a design `accept_raw`), or while a deferred check is unresolved without one (change 8).
- **Strict review mode** keeps its current meaning and adds nothing beyond this.

### 8. Deferred checks are tracked until resolved

A design check that is `not_assessed` because it belongs to a later stage becomes a recorded **deferred check**. Each one carries:

- the check and its target
- the stage it is deferred to (`mapping`)
- a `status`: `open`, `resolved` (with the mapping id and the evidence that settled it) or `unresolved` (with why)

At mapping validation a deferred check is resolved only by evidence that actually assesses it. For an embedded path, that means a `parse_embedded` chain into a declared type whose measured parse success meets `transform_strong_min`. **An identity or pass-through chain never resolves a deferred check**, however cleanly it runs. The same applies to a chain that does not touch the deferred property.

The mapping-time rule then follows. A mapping reading an embedded path must start with `parse_embedded`, or the column must be `unsupported`, unless the column is in the design decision's `accept_raw`. Such a column's deferred check is closed as `unresolved (accepted raw: <reason>)`, never `resolved`. Unresolved deferred checks are listed in review, in readiness and in the run report.

### 9. Registry: `html_unescape`

Add an operator: string → string, not lossy, not intentionally null. Runtime: a UDF over `html.unescape`, plus a registry/runtime parity test. It closes the `category` gap that L5 flagged. No dedicated `unquote` operator: `parse_embedded` with a scalar ddl covers quoted values, and `map_values` covers mixed quoted and bare values.

## Trade-offs

- **Wider silver.** Per-key dict columns and typed attributes add columns and validation work. A grounded disposition remains the release valve.
- **More L2 repairs.** `representation_fit` and grounded dispositions will fail designs that pass today, at one re-run each. The override with `accept_raw` keeps a person able to accept a raw representation deliberately.
- **More review.** `not_assessed` mappings (sparse attributes) now need review instead of provisional acceptance. That is the honest outcome when the system cannot tell; the count is small on Yelp (4 of 37 attribute paths have fewer than 30 values).
- **`advisory` adds a status** readers must learn. It is the price of not deciding numeric types on encoding alone.
- **Mixed quoting.** `parse_embedded` with a scalar ddl fails on bare values in a mixed path. `mixed_quoting` steers the suggestion to `map_values`.
- **Prompt bumps invalidate cassettes** for L2 and L4 (`docs/cassettes.md`).
- **The end-to-end experiment adds LLM calls** to each evaluation: one L2 call, plus L4 and L5 per entity.

## Tests

Unit tests use synthetic designs, profiles and fixtures, never Yelp names in rule code.

- **Evaluation (change 1):**
  - semantic matching tells apart several columns from one dict by key
  - an opaque column matches no keyed reference column
  - missing reference columns stay in every denominator
  - exact and family type agreement
  - coverage counts and exclusion detail
  - end-to-end golden translation: renamed rows, reference types, misses for unmatched columns, unmatched agent entities reported
  - `not_executable` paths
- **Profiler:** `scalar_encoding` and counter-evidence on synthetic strings: `'True'`, `u'free'`, `'2'`, bare `None`, quoted `'none'`, `00123`, a 13-digit barcode, a 20-digit account number, `+1 555 0100`, empty strings, mixed quoted and bare values.
- **`representation_fit`:**
  - the boolean rule, including the role exception
  - numeric rule outcomes: failed, passed with a recorded reason, advisory
  - the reverse rule on leading zeros and beyond-range values
  - the opaque embedded rule
  - sparse is `not_assessed`
  - an override with `accept_raw`
- **Dispositions:** each ground verified or refuted, `unsupported` refused for a bounded-key dict, short reasons refused.
- **Representation evidence:**
  - the three levels, with `not_assessed` for few outputs, no outputs and array columns
  - score unchanged by representation
  - routing to `needs_review`
  - refinement texts
- **Review:**
  - bulk approval skips flagged mappings and says so
  - `accept_representation` needs ids and a justification and is logged
  - final approval is refused while an issue or deferred check is unacknowledged
- **Deferred checks:**
  - identity never resolves one
  - `parse_embedded` with measured success resolves it
  - `accept_raw` closes it as unresolved
  - it is listed in readiness and the run report
- **`html_unescape`:** registry/runtime parity; `Beauty &amp; Spas` → `Beauty & Spas`.

## Acceptance criteria

Each change is accepted on several datasets, not on Yelp alone.

- **Generic synthetic fixtures** (a new committed fixture beside `generic_nested_20.jsonl`) cover:
  - numeric-looking identifiers: zero-padded ids, postal codes, barcodes, 20-digit account numbers, phone numbers
  - legitimate strings that look like literals: a name `None`, a title `True`
  - sparse fields
  - mixed quoted and bare values
  - embedded structures with bounded keys, and map-like ones whose keys are data

  On it:
  - no identifier or code is typed numeric
  - no legitimate string is nulled or turned boolean
  - sparse fields are `not_assessed`
  - bounded-key dicts are extracted per key, or disposed of on a verified ground
  - map-like dicts are `unsupported` with a named construct
- **Open Food Facts** (deterministic changes only, until ADR-0024 lets L2 run on it):
  - the profiler and `representation_fit` leave `code`, `_id`, `id` and `agribalyse.code` as strings
  - a design typing any of them numeric is failed by the reverse rule
- **Yelp fixture and sample: a regression benchmark, not the definition of correct.**
  - On the sample, `design.types_family` improves on the baseline recorded by change 1, with `design.types_exact` at least 18 of 20 (decimal precision of latitude, longitude and stars may still differ).
  - `e2e.cells` improves on its baseline.
  - `coverage.*` does not trade extraction for exclusion: no embedded path moves from `opaque` to `disposed` without a verified ground.
  - The fixed-target metrics (`fixed_target.*`, `golden_agent.*`, `golden.*`) do not regress.
- **Approval consistency:**
  - no approved mapping is `issues` without an acknowledgement recorded in `approvals.jsonl` or a design `accept_raw`
  - no spec is finally approved with an unresolved deferred check that is unacknowledged

## Rollout (one commit each, behaviour changes only after the baseline is reported)

1. Evaluation: semantic correspondence, `design.*`, `coverage.*`, `e2e.*`. Baseline recorded on the fixture and the sample, plus the no-LLM scorer on past runs.
2. Profiler: `scalar_encoding` and counter-evidence.
3. `representation_fit` design check, the `advisory` status, `accept_raw` on design decisions, and `dma.yaml` thresholds.
4. Grounded dispositions in the static design validator.
5. `design/v4` prompt, operator one-liners for L2; cassettes re-recorded.
6. Representation evidence with three levels, routing, and refinement text.
7. Review: skipping in bulk actions, `accept_representation`, final-approval rule, review page column.
8. Deferred-check tracking; the mapping-time `parse_embedded` rule with the `accept_raw` exception.
9. `mapping/v2` prompt and `parse_embedded` catalogue text; cassettes re-recorded.
10. `html_unescape` operator.

## Follow-ups (not in this ADR)

- Embedded-string drift (LIMITATIONS) becomes visible per key once dicts are per-key columns, through `_unknown_keys`. Feeding that into drift verdicts is separate work.
- Calibrating `encoded_scalar_min` and the counter-evidence thresholds against labelled results across more sources.

## Implementation status (2026-12-14)

Results: `eval/results/baselines/adr-0025-change-1/` (before) and
`eval/results/after/adr-0025-a7fe6ad/` (after); the full report is
`docs/ADR-0025_PROGRESS.md`.

| Change | Status |
| --- | --- |
| 1. Evaluation | Done; baseline recorded on the fixture and the sample (live L2, commit 1ba77ec) |
| 2. Profiler `scalar_encoding` | Done (profiler version 2) |
| 3. `representation_fit`, `advisory`, `accept_raw` | Done |
| 4. Grounded dispositions | **Not done**: needs a `ground` field in L2's output, its validator, a full cassette chain re-record and another evaluation round |
| 5. `design/v4` | Done |
| 6. Representation evidence | Done |
| 7. Review acknowledgement | Done |
| 8. Deferred checks | Done, with the deviation below |
| 9. `mapping/v2` | Done |
| 10. `html_unescape` | Done, with the finding below |

Deviations from the text above:

- **Sparse threshold.** `representation_fit` uses its own `representation_min_values` (10), not
  `signature_min_outputs`, because it reads the profile, not executed outputs.
- **Unit tier.** As with the Spark design checks, a conftest stub turns `representation_fit`
  off in unit tests on few-record sources; its tests run it directly or opt in with the
  `representation_fit` marker. Spark, e2e and live tests run it for real.
- **Reverse rule.** Besides statistical counter-evidence, a numeric column over a string path
  in an `identifier`, `foreign_key` or `code` role fails. Found on Open Food Facts:
  `ecoscore_data.agribalyse.code` (five-digit codes, no leading zeros, no fixed width) passed a
  bigint column on statistics alone.
- **Mapping-time rule (change 8).** An embedded path read without `parse_embedded` is a
  target-quality `issues` finding and leaves its deferred check unresolved, which blocks final
  approval until resolved or acknowledged. It is not a spec-validity error that blocks the
  mapping from running.
- **Evaluation policy.** The automated approval acknowledges flagged target quality and
  unresolved deferred checks through `accept_representation` with a stated justification, so
  the agent's output is measured as proposed; metric notes count what it acknowledged.
  Without this, the fixture's planted truncated literal (parse rate 97.5%, under 98%) made
  the end-to-end run unmeasurable.
- **Readiness and the run report** do not list deferred checks yet; the review page and final
  approval do.

Findings:

- **The `html_unescape` gap was an artefact of prompt escaping.** The Yelp sample (2,000
  records) and the fixture hold no HTML character references. Prompts escape `&` as `&amp;`
  inside their tags, and models read that as source data. `design/v4` and `mapping/v2` now
  say so with an example; `verification/v2` has the same exposure (follow-up).
- **Structural fixed-target accuracy fell on the sample (10 → 8 of 20)** because L4 now
  normalises quoted literals with `parse_embedded`, which labels rm-012 to rm-015 do not list;
  golden-record cells are unchanged (357 of 359). The owner accepted it as a labelled
  alternative (corrective freeze, 064a372); re-scored, the after-run's structural accuracy is
  12 of 20 on the sample and 11 of 20 on the fixture.
- **Open Food Facts (deterministic):** `code`, `_id` and `id` profile as integers with 40%
  leading zeros; `representation_fit` passes them as strings and fails a bigint typing with
  either role. `agribalyse.code` (actually `ecoscore_data.agribalyse.code`) fails a bigint
  `code`-role column (reverse rule above) and is advisory as a role-less string.
- **Not met:** `design.types_exact` on the sample is 17 of 20, not 18: the three misses are
  the decimal precisions the criterion allows for, but the count is below the stated bar. The
  generic synthetic fixture is not committed; `representation_fit` is tested on synthetic
  columns in unit tests only.
