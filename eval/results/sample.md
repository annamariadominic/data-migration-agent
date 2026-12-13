# Evaluation: eval/yelp, profile sample

- Run: `20261213T153601Z-a001cff9`, canonical, LLM outputs: provider
- Source: `yelp_academic_dataset_business.sample2000.seed42.jsonl` (sha256 `c3dbbc2a7c0e…`)
- Golden records: `golden_records.yaml` (sha256 `36abc5a8269b…`)
- Freeze: `3469e589851b…`
- Commit: `c1506c1a51eaea6da719e58d07b39bc00d12f317` (with uncommitted changes)
- Run at: 2026-12-13T15:36:01.621694+00:00 to 2026-12-13T15:49:00.149792+00:00
- Review: assisted mode; policy: automated-v1: every mapping validity allows is approved as L4 proposed it, every blocked mapping rejected; no edits, no human or oracle review, no reference chain substituted
- Cache mode: prefer_cache; table format: delta
- Models: L4 anthropic/claude-sonnet-5-5 → claude-sonnet-5-5, L5 openai/gpt-6.2-sol → gpt-6.2-sol
- Prompt versions: L4 mapping/v1, L5 verification/v2
- Scoring rules: sha256 `121c620f4ae4…`

Counts, not percentages: samples are small. Structural mapping accuracy checks paths and
operator names, not parameters; output correctness is in the golden-record metrics. The
evidence score is a heuristic, not a calibrated probability.

| Metric | Result | LLM outputs | Note |
| --- | --- | --- | --- |
| Fixed-target mapping accuracy (structural), agent | 10 of 20 | replayed provider (3) | L4 draft spec: path and operator names, not parameters; blocked counts as none; L4 tokens: 38426 in, 2971 out over 3 calls |
| Fixed-target candidate coverage: labels whose source paths L4 was shown, of those the source contract holds | 20 of 20 | no LLM | no design hints; candidate paths per entity: business 56 of 56 (all shown), business_category 56 of 56 (all shown) |
| Fixed-target mapping accuracy (structural), name baseline | 5 of 20 | no LLM | name similarity and type compatibility, fixed threshold 0.5; same scorer |
| Error recall | 10 of 10 | replayed provider (5) | simulated (oracle review), assisted mode; a missing mapping is an unflagged error |
| Flag precision | 10 of 20 | replayed provider (5) | simulated (oracle review), assisted mode; a missing mapping is an unflagged error |
| Agent spec: mappings approved as proposed, of all its mappings | 20 of 20 | replayed provider (3) | 20 approved as proposed, 0 blocked and rejected, 0 marked unsupported by L4, 0 labelled columns with no mapping; automated approval, not human review |
| Tables the agent spec's run published | 7 of 7 | replayed provider (3) | run published |
| Golden-record cells, agent spec (automated approval) | 357 of 359 | replayed provider (3) | run published |
| Golden-record rows accounted for, agent spec (automated approval) | 67 of 67 | replayed provider (3) | run published |
| Tables the reference pipeline published | 7 of 7 | no LLM | run published; a table it did not publish leaves its rows unscored as misses |
| Golden-record cells, reference pipeline | 359 of 359 | no LLM | reference spec through the generated pipeline |
| Golden-record rows accounted for, reference pipeline | 67 of 67 | no LLM | reference spec through the generated pipeline |
| Gold tables matching their definition, reference pipeline | 4 of 4 | no LLM | recomputed in Python from the run's own silver; joins are not recomputed |
| Drift verdicts | 3 of 3 | no LLM | records perturbed: d-001 2000, d-002 2000, d-003 2000 |
| Drift scenarios fully right | 3 of 3 | no LLM | verdict, path changes, blocked tables and rename candidates |
| Tables the faults run published | 7 of 7 | no LLM | run published |
| Injected-fault recall, out_of_range | 5 of 5 | no LLM |  |
| Injected-fault recall, null_required | 5 of 5 | no LLM |  |
| Injected-fault recall, duplicate_key | 5 of 5 | no LLM |  |
| Injected-fault recall, unparseable | 5 of 5 | no LLM |  |
| Injected-fault recall, all categories | 20 of 20 | no LLM | 20 records perturbed, each one fault |
| Records no fault touched with their clean-run rows | 1980 of 1980 | no LLM | unintended effects of the faults on other records, in business, business_category |
