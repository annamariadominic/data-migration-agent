# Evaluation: eval/yelp, profile fixture

- Run: `20261214T011018Z-537bd4d7`, canonical, LLM outputs: provider
- Source: `yelp_like_50.jsonl` (sha256 `a02752f63f13…`)
- Golden records: `golden_records.yaml` (sha256 `533b5490f764…`)
- Freeze: `3469e589851b…`
- Commit: `a7fe6ad8bcbda4c5e02cc14ef7f852f00935a507`
- Run at: 2026-12-14T01:10:18.679310+00:00 to 2026-12-14T01:29:00.220840+00:00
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
| Fixed-target mapping accuracy (structural), agent | 10 of 20 | live provider (3) | L4 draft spec: path and operator names, not parameters; blocked counts as none; L4 tokens: 30891 in, 5285 out over 3 calls |
| Fixed-target candidate coverage: labels whose source paths L4 was shown, of those the source contract holds | 16 of 16 | no LLM | no design hints; candidate paths per entity: business 24 of 24 (all shown), business_category 24 of 24 (all shown); not counted, 4 label(s) whose paths the source contract does not hold: rm-013 (business.alcohol): attributes.`Alcohol` (not in the source contract); rm-014 (business.restaurants_delivery): attributes.`RestaurantsDelivery` (not in the source contract); rm-015 (business.outdoor_seating): attributes.`OutdoorSeating` (not in the source contract); rm-018 (business.ambience_casual): attributes.`Ambience` (not in the source contract) |
| Fixed-target mapping accuracy (structural), name baseline | 9 of 20 | no LLM | name similarity and type compatibility, fixed threshold 0.5; same scorer |
| Error recall | 10 of 10 | live provider (5) | simulated (oracle review), assisted mode; a missing mapping is an unflagged error |
| Flag precision | 10 of 20 | live provider (5) | simulated (oracle review), assisted mode; a missing mapping is an unflagged error |
| Agent spec: mappings approved as proposed, of all its mappings | 15 of 20 | live provider (3) | 15 approved as proposed, 0 blocked and rejected, 5 marked unsupported by L4, 0 labelled columns with no mapping; automated approval, not human review |
| Tables the agent spec's run published | 6 of 6 | live provider (3) | run published; the policy acknowledged 1 mapping(s) with target quality not clean or a deferred check unresolved (0 deferred); of the design's gold, not generated: business_by_city_state (gold table business_by_city_state after L4: it reads business.review_count, which no runnable mapping fills, so it would be all null) |
| Golden-record cells, agent spec (automated approval) | 109 of 113 | live provider (3) | run published; the policy acknowledged 1 mapping(s) with target quality not clean or a deferred check unresolved (0 deferred) |
| Golden-record rows accounted for, agent spec (automated approval) | 22 of 22 | live provider (3) | run published; the policy acknowledged 1 mapping(s) with target quality not clean or a deferred check unresolved (0 deferred) |
| Agent design: data checks passed, of those assessed | 50 of 52 | no LLM | 5 not assessed; 0 advisory (assessed, not passed, never blocking); failed, overridden under the evaluation policy |
| Agent design: reference columns with a corresponding column | 16 of 16 | live provider (3) | of the reference columns this source can fill (4 it cannot left out); matched by entity, source path (L2's hints) and extracted key (L4's get_field); a reference column with no match misses |
| Agent design: reference columns matched with the reference type | 12 of 16 | live provider (3) | of the reference columns this source can fill (4 it cannot left out); matched by entity, source path (L2's hints) and extracted key (L4's get_field); a reference column with no match misses |
| Agent design: reference columns matched with the reference type family | 16 of 16 | live provider (3) | of the reference columns this source can fill (4 it cannot left out); matched by entity, source path (L2's hints) and extracted key (L4's get_field); a reference column with no match misses |
| Agent spec: source leaves a mapping reads | 22 of 24 | live provider (1) | of the contract leaves; reported, not scored right or wrong (detail lists each) |
| Agent spec: source leaves left unmapped | 1 of 24 | live provider (1) | of the contract leaves; reported, not scored right or wrong (detail lists each) |
| Agent spec: source leaves excluded | 1 of 24 | live provider (1) | of the contract leaves; reported, not scored right or wrong (detail lists each) |
| Agent spec: source leaves marked unsupported | 0 of 24 | live provider (1) | of the contract leaves; reported, not scored right or wrong (detail lists each) |
| Agent spec: embedded-structure paths whose keys it extracts | 1 of 1 | live provider (3) | of the embedded-structure paths in the profile; reported, not scored right or wrong (detail lists each) |
| Agent spec: embedded-structure paths read whole as one value | 0 of 1 | live provider (3) | of the embedded-structure paths in the profile; reported, not scored right or wrong (detail lists each) |
| Agent spec: embedded-structure paths disposed of | 0 of 1 | live provider (3) | of the embedded-structure paths in the profile; reported, not scored right or wrong (detail lists each) |
| Agent design spec: mappings approved as proposed, of all its mappings | 26 of 27 | live provider (2) | 0 blocked and rejected, 1 marked unsupported by L4; automated approval, not human review |
| Tables the agent design spec's run published | 3 of 3 | live provider (5) | run published; the policy acknowledged 8 mapping(s) with target quality not clean or a deferred check unresolved (4 deferred); 16 cells of columns this source cannot fill not scored |
| Golden-record cells, agent design end to end (automated approval) | 93 of 97 | live provider (5) | run published; the policy acknowledged 8 mapping(s) with target quality not clean or a deferred check unresolved (4 deferred); 16 cells of columns this source cannot fill not scored; agent rows renamed to reference names, compared in reference types |
| Golden-record rows accounted for, agent design end to end | 22 of 22 | live provider (5) | run published; the policy acknowledged 8 mapping(s) with target quality not clean or a deferred check unresolved (4 deferred); 16 cells of columns this source cannot fill not scored |
| Tables the reference pipeline published | 7 of 7 | no LLM | run published; a table it did not publish leaves its rows unscored as misses |
| Golden-record cells, reference pipeline | 113 of 113 | no LLM | reference spec through the generated pipeline |
| Golden-record rows accounted for, reference pipeline | 22 of 22 | no LLM | reference spec through the generated pipeline |
| Gold tables matching their definition, reference pipeline | 4 of 4 | no LLM | recomputed in Python from the run's own silver; joins are not recomputed |
| Drift verdicts | 2 of 3 | no LLM | records perturbed: d-001 48, d-002 49, d-003 48 |
| Drift scenarios fully right | 1 of 3 | no LLM | verdict, path changes, blocked tables and rename candidates |
| Tables the faults run published | 7 of 7 | no LLM | run published |
| Injected-fault recall, out_of_range | 5 of 5 | no LLM |  |
| Injected-fault recall, null_required | 5 of 5 | no LLM |  |
| Injected-fault recall, duplicate_key | 5 of 5 | no LLM |  |
| Injected-fault recall, unparseable | 5 of 5 | no LLM |  |
| Injected-fault recall, all categories | 20 of 20 | no LLM | 20 records perturbed, each one fault |
| Records no fault touched with their clean-run rows | 29 of 30 | no LLM | unintended effects of the faults on other records, in business, business_category |
