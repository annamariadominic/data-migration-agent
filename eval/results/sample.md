# Evaluation: eval/yelp, profile sample

- Run: `20261212T163013Z-0ead6b6a`, canonical, LLM outputs: provider
- Source: `yelp_academic_dataset_business.sample2000.seed42.jsonl` (sha256 `c3dbbc2a7c0e…`)
- Golden records: `golden_records.yaml` (sha256 `36abc5a8269b…`)
- Freeze: `3469e589851b…`
- Commit: `d81f80ca417a9022d772954aeac39a708493e4f2`
- Run at: 2026-12-12T16:30:13.306419+00:00 to 2026-12-12T16:43:59.690604+00:00
- Review: assisted mode; policy: automated-v1: every mapping validity allows is approved as L4 proposed it, every blocked mapping rejected; no edits, no human or oracle review, no reference chain substituted
- Cache mode: replay_only; table format: delta
- Models: L4 anthropic/claude-sonnet-5-5 → claude-sonnet-5-5, L5 openai/gpt-6.2-sol → gpt-6.2-sol
- Prompt versions: L4 mapping/v1, L5 verification/v2
- Scoring rules: sha256 `121c620f4ae4…`

Counts, not percentages: samples are small. Structural mapping accuracy checks paths and
operator names, not parameters; output correctness is in the golden-record metrics. The
evidence score is a heuristic, not a calibrated probability.

| Metric | Result | LLM outputs | Note |
| --- | --- | --- | --- |
| Fixed-target mapping accuracy (structural), agent | 6 of 20 | replayed provider (2) | L4 draft spec: path and operator names, not parameters; blocked counts as none; 9 of 20 labels have source paths L4 was not shown (profile slice capped at 40 paths, no design hints): rm-002 (business.name): name; rm-004 (business.city): city; rm-005 (business.state): state; rm-006 (business.postal_code): postal_code; rm-007 (business.latitude): latitude; rm-008 (business.longitude): longitude; rm-009 (business.stars): stars; rm-010 (business.review_count): review_count; rm-011 (business.is_open): is_open |
| Fixed-target mapping accuracy (structural), name baseline | 5 of 20 | no LLM | name similarity and type compatibility, fixed threshold 0.5; same scorer |
| Error recall | 14 of 14 | replayed provider (4) | simulated (oracle review), assisted mode; a missing mapping is an unflagged error |
| Flag precision | 14 of 20 | replayed provider (4) | simulated (oracle review), assisted mode; a missing mapping is an unflagged error |
| Agent spec: mappings approved as proposed, of all its mappings | 11 of 20 | replayed provider (2) | 11 approved as proposed, 0 blocked and rejected, 9 marked unsupported by L4, 0 labelled columns with no mapping; automated approval, not human review |
| Tables the agent spec's run published | 4 of 4 | replayed provider (2) | run published; of the design's gold, not generated: business_by_city_state, business_by_state, open_business_by_state (they read columns no runnable mapping fills) |
| Golden-record cells, agent spec (automated approval) | 268 of 359 | replayed provider (2) | run published |
| Golden-record rows accounted for, agent spec (automated approval) | 67 of 67 | replayed provider (2) | run published |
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
