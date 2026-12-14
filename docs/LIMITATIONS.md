# Limitations log

What the P0-core system does not do, or does only partly, stated plainly (plan T26, §22). The
roadmap items that address them are plan tickets T27 to T52.

## Data and ingestion

- **Embedded-string drift is not detected.** Drift diffs source contracts, and paths inside
  embedded strings (Yelp's `attributes.BusinessParking`, a Python-literal dict held as a
  string) are not contract paths. A new, renamed or retyped key inside such a string reaches
  no drift report. It shows up only at run time, as `transform_failed` quarantine or as
  `_unknown_keys` diagnostics. Schema drift at contract paths is detected and reported, and
  the affected tables are blocked; nothing is remapped (see Drift).
- **The Python reader suits files up to a few GB.** Landing reads JSON Lines in Python, one
  process; a Spark-native reader is deferred (P2, T52). The source contract is inferred from
  the full batch, which also has to fit the local Spark session.
- **JSON Lines only.** `json_array` and `json_document` record formats are P0-full (T29).
- **Very wide sources are not offered AI design in the UI.** A batch whose source contract has
  more than 1,000 structural paths (`dma.ui.source_readiness.MAX_SOURCE_PATHS`) has its
  objective framing (L1) and silver design (L2) buttons disabled; its contract, profile and
  existing artifacts stay on view. This is a provisional UI guardrail, not a token-budget check: the service and CLI do
  not enforce it. ADR-0024 (proposed) records why such sources fail L1 and L2 today.
- **Record dispositions are not referential integrity.** The ledger proves every record was
  loaded, quarantined, deduplicated or excluded. An exploded row follows its owner's row in
  the same record (ADR-0022), but foreign keys are not enforced beyond that. A root entity
  with a foreign key to another root (for example `review` → `user`) keeps its own disposition,
  and so does a row under an exploded parent whose own row was quarantined or deduplicated. A
  loaded row there may reference a parent that did not load. The ledger also does not prove
  that a loaded value is semantically right. Golden records and the gold check measure
  correctness on small samples only.
- **One owner per exploded entity.** A design whose exploded entity's foreign keys lead to two
  root entities (an order's items that also reference the order's customer) is refused: a
  foreign key does not say which root the record is an occurrence of. Such a design must drop
  the extra foreign key or model the reference on the owner, until the spec can name the owner
  explicitly (#58).

## Confidence and review

- **The evidence score is a heuristic, not a calibrated probability.** Its weights and
  thresholds are starting priors (ADR-0018), never calibrated against labelled outcomes.
  Calibration analysis is P2 (T52). The UI and the evaluation say so.
- **Review is approve or reject only.** Editing a mapping's source or transform, with its
  evidence re-run, is P0-full (T27). A rejected column stays null: the demo's spec loads
  nulls in every column whose mapping was blocked and rejected.
- **The demo approves automatically; that is not human review.** `demo.sh` approves every
  mapping validity allows as proposed and rejects every blocked one, recorded as
  `demo-auto-approval`, so it can run unattended. `./demo.sh --stop-at-review` stops before
  that step so a person can review on the Mappings & Review page instead.
- **The demo overrides one anticipated design-check failure only:** a primary-key uniqueness
  check on an entity that deduplicates on that key (the source plants duplicate keys). Any
  other failed check stops it. Overriding is still a decision a person should take.
- **The review page's piles and drafts are guidance, not a decision.** Which pile a mapping is
  in, and a quality exception's drafted justification, are read from recorded evidence by
  `dma.service.review_guide`; every action still goes through the service with its
  safeguards. The draft states what the evidence shows and never says a person inspected
  anything; the reviewer edits it and owns it. No LLM writes it.
- **Job progress is what the job recorded.** The job panel shows stages, LLM calls, repairs
  and warnings from the job's event log; it shows no percentage, and a job started before
  event logging has none to show.
- **Design revision is manual.** A failed data check offers re-run, abandon or override; the
  bounded automatic revision is P0-full (T28).

## Drift

- **Drift is reported, never remapped.** Rename candidates are listed, the affected tables are
  blocked, and a batch whose change reaches the root table is refused. Remapping after
  approval is P1 (T35). The demo shows whichever of these its drift batch gives: by default
  the added-field batch (compatible, same code reused); pass a renamed or retyped batch with
  `--drift` to show a partial publication or a refusal.

- **A package download runs elsewhere only after editing its `config.yaml`,** which holds
  this machine's batch and run paths.
- **Gold charts read a table's files with pyarrow.** A Delta table's log is replayed (adds
  minus removes, from the last checkpoint); deletion vectors and column mapping are not
  read. When the files cannot be read, the chart uses the report's 20-row preview and says so.

## Evaluation

- **Small samples.** 20 reference mappings, 10 golden records on the Yelp sample and 8 on the
  fixture, 4 fault categories with 5 records each, 3 drift scenarios: results are counts,
  never percentages, and one run does not show variance (T32 measures it over live runs).
- **Four experiments, measuring different things.** Structural fixed-target accuracy (paths
  and operator names, not parameters) measures L4's proposals. The agent spec executed under
  automated approval measures L4's output on golden records. The reference pipeline's golden
  records, gold tables, faults and drift measure the generated pipeline on the benchmark's own
  chains. None of them is end-to-end design generation: the evaluation freezes the reference
  design in L2's place.
- **L4's profile slice is bounded, and ranked past the bound (ADR-0023).** L4 sees every
  hinted path, then every other eligible path when they fit in 120 profile lines; on a wider
  source the rest are ranked against the columns by name, description, hints and type, with
  three guaranteed per column. The ranking is a fixed heuristic: a source whose name shares
  nothing with its column, and that the description does not name, can still be left out on
  a source wider than the budget. Fixed-target mode runs with no design hints, so the
  `fixed_target.candidate_coverage` metric counts, of the labels whose source paths the
  source contract holds, those L4 was shown; it names the others, and names apart the labels
  the contract cannot serve (on the 50-row fixture, four `attributes.*` keys it never has). Before this change a 40-path cap filled in contract order hid 9 of
  the 20 Yelp sample labels' paths (name, city, state, postal code, coordinates, stars,
  review count, is_open) behind 38 `attributes.*` paths.
- **Fixed-target mode uses an objective written for the evaluation**, with no critical field,
  so mandatory review condition 2 never fires there; error recall and flag precision would
  differ under a confirmed objective with critical fields.
- **Simulated review.** Error recall and flag precision take the labels as the reviewer
  (oracle review), in assisted mode only. No timed human sessions were run.
- **One baseline.** Name similarity with type compatibility, threshold fixed at 0.5; it sees
  root paths and an exploded entity's element, fewer candidates than L4. The
  flatten-and-explode design baseline is P0-full (T33).
- **The fixture is not the Yelp sample.** Two drift scenarios do not apply to it as written
  (its contract already types `review_count` as string and already holds `loyalty_tier`), so
  its drift counts are lower for reasons of the fixture, not the agent.
- **One dataset.** Yelp business records only; Open Food Facts and a held-out USGS run are P1
  (T36, T41).

## Deferred tiers

- **P0-full** (T27 to T34): editable review, design revision, more record formats, failure
  handling, more operators, fuller confidence evaluation, quarantine inspector.
- **P1** (T35 to T41): drift remap, Open Food Facts, a second objective, an evidence UI,
  USGS held out.
- **P2** (T42 to T52): Databricks, model comparisons, self-consistency, lineage view, richer
  gold, Lakeflow, a target schema as input, documentation input, learning from corrections,
  `custom_expr`, calibration, slowly changing dimensions, a Spark-native reader.
