# ADR-0025 progress report (2026-12-14)

Branch `claude/silver-representation-quality`, off `main`. Each change is its own commit;
`git log main..HEAD` lists them. Status per change, deviations and findings are in
ADR-0025's "Implementation status" section. This report has the measurements.

## How it was measured

- **Before:** commit 1ba77ec (change 1 only: `design/v3`, `mapping/v1`), canonical
  `dma eval run` on the fixture and the 2,000-record sample, run from a clean checkout. L2 ran
  live; the fixed-target L4 replayed the committed cache. Results:
  `eval/results/baselines/adr-0025-change-1/`.
- **After:** commit a7fe6ad (`design/v4`, `mapping/v2`, profiler v2, representation fit,
  target quality, review acknowledgement, deferred checks, `html_unescape`), the same
  commands from a clean checkout with an **empty LLM cache**, so every L2, L3, L4 and L5 call
  was live. Results: `eval/results/after/adr-0025-a7fe6ad/` and `eval/results/*.md`.
- No threshold, label or golden record was changed to get these numbers. One evaluation
  *policy* change was made (commit 33acde9): the automated approval acknowledges unresolved
  deferred checks explicitly, as it already did for target quality, instead of the run being
  refused. Every acknowledgement is counted in the metric notes.
- These are single runs. L2 and L4 are not deterministic; see the variance note below.

## Sample (2,000 Yelp records)

| Metric | Before | After |
| --- | --- | --- |
| `design.columns` | 18 of 20 | **20 of 20** |
| `design.types_exact` | 14 of 20 | **17 of 20** (the 3 left: decimal precision of latitude, longitude, stars) |
| `design.types_family` | 17 of 20 | **20 of 20** |
| embedded paths: keys extracted | 0 of 6 | **5 of 6** |
| embedded paths: read whole (opaque) | 6 of 6 | **0 of 6** |
| embedded paths: disposed of | 0 of 6 | 1 of 6 (`HairSpecializesIn`, "too sparse": about 20 values) |
| leaves read / excluded / unmapped | 56 / 0 / 0 of 56 | 52 / 4 / 0 of 56 (4 sparse: 1, 2, ~17, ~20 values) |
| `e2e.cells` (agent's own design, end to end) | 315 of 359 | **357 of 359** |
| `e2e.rows` | 67 of 67 | 67 of 67 |
| design data checks passed, of assessed | 55 of 55 | 133 of 133 (more columns, more checks) |
| fixed target: structural mapping accuracy | 10 of 20 | **8 of 20** under the original labels; **12 of 20** re-scored under the corrective freeze of 064a372 (see below) |
| fixed target: golden-record cells | 357 of 359 | 357 of 359 |
| error recall / flag precision | 10 of 10 / 10 of 20 | 12 of 12 / 12 of 20 |
| reference pipeline, drift, injected faults | all full marks | unchanged |

The two remaining `e2e.cells` misses (an empty address and a trailing space in a name) are the
same two the fixed-target run misses: the agent does not `trim`/`null_if('')`.

## Fixture (50 synthetic records)

| Metric | Before | After |
| --- | --- | --- |
| `design.columns` | 15 of 16 | **16 of 16** |
| `design.types_exact` | 12 of 16 | 12 of 16 (decimal precision ×3, review_count int vs bigint) |
| `design.types_family` | 15 of 16 | **16 of 16** |
| embedded path extracted / opaque | 0 / 1 of 1 | **1 / 0** of 1 |
| `e2e.cells` | 86 of 97 | **93 of 97** (97 of 97 in an earlier after-run, see variance) |
| fixed target: structural accuracy | 10 of 20 | 10 of 20 under the original labels; **11 of 20** re-scored under 064a372 |
| fixed target: golden-record cells | 109 of 113 | 109 of 113 |
| reference pipeline, drift, injected faults | — | unchanged |

## Regressions and their causes

- **Sample fixed-target structural accuracy, 10 → 8, then 12 after the label decision.**
  L4 now uses a single `parse_embedded` step with a scalar ddl for rm-012 to rm-015, as
  `mapping/v2` asks. The labels listed only `trim`/`null_if`/`regex_extract`/`map_values` or
  `null_if`/`to_boolean` chains, so rm-014 and rm-015 went from right to wrong; rm-012 and
  rm-013 were wrong before too (`regex_extract` alone). The produced values were not worse:
  fixed-target golden-record cells stayed at 357 of 359. On the owner's decision (2026-12-14),
  the corrective freeze in 064a372 accepts `parse_embedded` as an alternative for all four.
  Re-scoring the saved fixed-target specs of both live runs (same specs, no new LLM call):
  sample before 10 → 10 (its chains do not use the operator), after 8 → **12**; fixture
  before 10 → 10, after 10 → **11** (rm-012; the fixture has no rm-013 to rm-015 attributes).
  The published files in `eval/results/` were scored under the earlier freeze and keep its
  hash; they are not rewritten.
- **Fixture `e2e.cells` 93, not 97.** All four misses are `review_count`, whose source spells
  some values `1,204`. In this run L4 marked the column unsupported ("no operator can remove
  the comma"), where the previous after-run cast it (lossy on comma values, which the golden
  records expect null). This is run-to-run variance on a real registry gap: there is no
  operator to strip thousands separators.

## Variance

There were three live fixture runs after the behavioural changes. All had the same commits
except for the prompt-wording fix:

- **33acde9:** e2e cells 97 of 97, fixed target 9 of 20 (the `&amp;` defect below).
- **a7fe6ad:** e2e cells 93 of 97, fixed target 10 of 20.

On the design-quality metrics, the two complete runs agreed:

- columns 16 of 16
- types_family 16 of 16
- embedded extracted 1 of 1

## Defects found by the live runs and fixed

1. **Final approval refused in the evaluation** (33acde9). This came from the fixture's
   planted truncated literal: it left four per-key deferred checks unresolved, because parsing
   succeeded on only 97.5% of values. The evaluation policy now acknowledges these explicitly.
   Final approval for people is unchanged.
2. **`&amp;` read as source data** (c1b2768). Prompts escape `&` inside their tags, and
   `mapping/v2`'s new bullet named `&amp;` as a reference to decode. L4 therefore applied
   `html_unescape` to categories that hold none, which made rm-020 fail. The wording now
   includes a worked example. The re-recorded L4 maps `category` with identity. Neither the
   Yelp sample nor the fixture holds a single HTML character reference. The original
   motivation for change 10, L5 asking for decoding, was most likely the same misreading.
3. **Reverse rule missed classification codes** (325828f). This was found on Open Food Facts.

## Tests

- **Unit tier:** 1,418 passed, 2 skipped, on the final tree (`-m unit`).
- **Full non-live suite** (`-m "not live_llm"`, 1 h 50 min, at 064a372): 1,615 passed,
  2 skipped, 3 failed. All three failures came from change 7 (290f9b7, found by bisect
  against `main`), and the earlier report missed them because it ran the unit tier only:
  `test_agent_spec_e2e` and both `test_demo_e2e` tests approved every mapping plainly, so
  final approval was refused once flagged target quality and unresolved deferred checks
  needed an explicit acknowledgement. The test (8d5be0a) and the demo's automated approval
  (5ac5446) now acknowledge them through `accept_representation`, as the evaluation
  policy does; the service rule is unchanged. The three tests pass after the fixes, run on
  their own.
- **Cassette replays** (L1 to L5, spark tier, `-m "not live_llm"`): 4 of 4 pass at c1b2768.
- **`tests/test_evaluation_e2e.py`** (scripted L2, live downstream): passed at e5eb7f7,
  33acde9 and a7fe6ad.
- **Lint and format** are clean. Pyright reports 2 errors at `src/dma/ui/pages/design.py:44`
  and `:56`, both already on `main` and untouched.

## Outstanding

- **Change 4, grounded dispositions.** This is not started. The sample's four sparse
  exclusions are plausible (1 to ~20 values of 2,000) but are not yet verified by a validator.
- **`verification/v3`** to tell L5 that a lone `&amp;` is a plain `&`. It needs an L5
  re-record.
- **Readiness and the run report** should list deferred checks.
- **A committed generic synthetic fixture** (ADR acceptance criteria), with an L2 run on it.
- **A `thousands separator` operator, or `regex_replace`,** for `review_count`-style numbers.
- **Repeat runs** to separate variance from effect, preferably three per profile.
- **Not started, as instructed:** automatic semantic repair and human-directed mapping
  refinement.

## Blockers

None that stopped work. Change 4 was deferred by choice, not because anything blocked it: it
needs another full cassette and evaluation cycle, and the other changes came first.
