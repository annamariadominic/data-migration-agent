# Evaluation: eval/yelp, profile sample

- Run: `20261214T012909Z-9c7eebba`, canonical, LLM outputs: provider
- Source: `yelp_academic_dataset_business.sample2000.seed42.jsonl` (sha256 `c3dbbc2a7c0e…`)
- Golden records: `golden_records.yaml` (sha256 `36abc5a8269b…`)
- Freeze: `3469e589851b…`
- Commit: `a7fe6ad8bcbda4c5e02cc14ef7f852f00935a507`
- Run at: 2026-12-14T01:29:09.145917+00:00 to 2026-12-14T01:52:14.562645+00:00
- Review: assisted mode; policy: automated-v1: every mapping validity allows is approved as L4 proposed it, every blocked mapping rejected; no edits, no human or oracle review, no reference chain substituted
- Cache mode: prefer_cache; table format: delta
- Models: L2 anthropic/claude-sonnet-5-5 → claude-sonnet-5-5, L4 anthropic/claude-sonnet-5-5 → claude-sonnet-5-5, L5 openai/gpt-6.2-sol → gpt-6.2-sol
- Prompt versions: L2 design/v4, L4 mapping/v2, L5 verification/v2
- Scoring rules: sha256 `ed445418e01d…`

Counts, not percentages: samples are small. Structural mapping accuracy checks paths and
operator names, not parameters; output correctness is in the golden-record metrics. The
evidence score is a heuristic, not a calibrated probability.

| Metric | Result | LLM outputs | Note |
| --- | --- | --- | --- |
| Fixed-target mapping accuracy (structural), agent | 8 of 20 | live provider (3) | L4 draft spec: path and operator names, not parameters; blocked counts as none; L4 tokens: 42323 in, 3061 out over 3 calls |
| Fixed-target candidate coverage: labels whose source paths L4 was shown, of those the source contract holds | 20 of 20 | no LLM | no design hints; candidate paths per entity: business 56 of 56 (all shown), business_category 56 of 56 (all shown) |
| Fixed-target mapping accuracy (structural), name baseline | 5 of 20 | no LLM | name similarity and type compatibility, fixed threshold 0.5; same scorer |
| Error recall | 12 of 12 | live provider (5) | simulated (oracle review), assisted mode; a missing mapping is an unflagged error |
| Flag precision | 12 of 20 | live provider (5) | simulated (oracle review), assisted mode; a missing mapping is an unflagged error |
| Agent spec: mappings approved as proposed, of all its mappings | 20 of 20 | live provider (3) | 20 approved as proposed, 0 blocked and rejected, 0 marked unsupported by L4, 0 labelled columns with no mapping; automated approval, not human review |
| Tables the agent spec's run published | 7 of 7 | live provider (3) | run published |
| Golden-record cells, agent spec (automated approval) | 357 of 359 | live provider (3) | run published |
| Golden-record rows accounted for, agent spec (automated approval) | 67 of 67 | live provider (3) | run published |
| Agent design: data checks passed, of those assessed | 133 of 133 | no LLM | 34 not assessed; 0 advisory (assessed, not passed, never blocking); passed |
| Agent design: reference columns with a corresponding column | 20 of 20 | live provider (3) | of the reference columns this source can fill; matched by entity, source path (L2's hints) and extracted key (L4's get_field); a reference column with no match misses |
| Agent design: reference columns matched with the reference type | 17 of 20 | live provider (3) | of the reference columns this source can fill; matched by entity, source path (L2's hints) and extracted key (L4's get_field); a reference column with no match misses |
| Agent design: reference columns matched with the reference type family | 20 of 20 | live provider (3) | of the reference columns this source can fill; matched by entity, source path (L2's hints) and extracted key (L4's get_field); a reference column with no match misses |
| Agent spec: source leaves a mapping reads | 52 of 56 | live provider (1) | of the contract leaves; reported, not scored right or wrong (detail lists each) |
| Agent spec: source leaves left unmapped | 0 of 56 | live provider (1) | of the contract leaves; reported, not scored right or wrong (detail lists each) |
| Agent spec: source leaves excluded | 4 of 56 | live provider (1) | of the contract leaves; reported, not scored right or wrong (detail lists each) |
| Agent spec: source leaves marked unsupported | 0 of 56 | live provider (1) | of the contract leaves; reported, not scored right or wrong (detail lists each) |
| Agent spec: embedded-structure paths whose keys it extracts | 5 of 6 | live provider (3) | of the embedded-structure paths in the profile; reported, not scored right or wrong (detail lists each) |
| Agent spec: embedded-structure paths read whole as one value | 0 of 6 | live provider (3) | of the embedded-structure paths in the profile; reported, not scored right or wrong (detail lists each) |
| Agent spec: embedded-structure paths disposed of | 1 of 6 | live provider (3) | of the embedded-structure paths in the profile; reported, not scored right or wrong (detail lists each) |
| Agent design spec: mappings approved as proposed, of all its mappings | 82 of 82 | live provider (2) | 0 blocked and rejected, 0 marked unsupported by L4; automated approval, not human review |
| Tables the agent design spec's run published | 3 of 3 | live provider (5) | run published |
| Golden-record cells, agent design end to end (automated approval) | 357 of 359 | live provider (5) | run published; agent rows renamed to reference names, compared in reference types |
| Golden-record rows accounted for, agent design end to end | 67 of 67 | live provider (5) | run published |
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
