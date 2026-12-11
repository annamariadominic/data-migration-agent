# Limitations log

What the P0-core system does not do, or does only partly, stated plainly (plan T26, §22). The
roadmap items that address them are plan tickets T27 to T52.

## Data and ingestion

- **Embedded-string drift is not detected.** Drift diffs source contracts, and paths inside
  embedded strings (Yelp's `attributes.BusinessParking`, a Python-literal dict held as a
  string) are not contract paths. A new, renamed or retyped key inside such a string reaches
  no drift report. It shows up only at run time, as `transform_failed` quarantine or as
  `_unknown_keys` diagnostics.
- **The Python reader suits files up to a few GB.** Landing reads JSON Lines in Python, one
  process; a Spark-native reader is deferred (P2, T52). The source contract is inferred from
  the full batch, which also has to fit the local Spark session.
- **JSON Lines only.** `json_array` and `json_document` record formats are P0-full (T29).
- **Runtime gaps the labels deliberately do not follow** (ADR-0021): G1, a quarantined parent
  row does not quarantine its foreign-key children; G2, child rows of a discarded duplicate
  occurrence are not discarded with it. Golden-record cells measure both as failures.

## Confidence and review

- **The evidence score is a heuristic, not a probability.** Its weights and thresholds are
  starting priors (ADR-0018), never calibrated against labelled outcomes. Calibration analysis
  is P2 (T52). The UI and the evaluation say so.
- **Review is approve or reject only.** Editing a mapping's source or transform, with its
  evidence re-run, is P0-full (T27). A rejected column stays null.
- **The demo approves for the reviewer.** `demo.sh` approves every mapping validity allows,
  so it can run unattended. In a real migration a person does that on the Mappings & Review
  page.
- **Design revision is manual.** A failed data check offers re-run, abandon or override; the
  bounded automatic revision is P0-full (T28).

## Drift

- **Drift is reported, never remapped.** Rename candidates are listed, and the affected tables
  are blocked. Remapping after approval is P1 (T35).

## Evaluation

- **Small samples.** 20 reference mappings, 10 golden records on the Yelp sample and 8 on the
  fixture, 4 fault categories with 5 records each, 3 drift scenarios: results are counts,
  never percentages, and one run does not show variance (T32 measures it over live runs).
- **Golden records, faults and drift measure the pipeline, not L4.** They run the benchmark's
  executable spec (reference chains and declared rules). Fixed-target accuracy and the
  simulated review measure L4 and L5.
- **Fixed-target mode uses an objective written for the evaluation**, with no critical field,
  so mandatory review condition 2 never fires there; error recall and flag precision would
  differ under a confirmed objective with critical fields.
- **Simulated review.** Error recall and flag precision take the labels as the reviewer
  (oracle review), in assisted mode only. No timed human sessions were run.
- **One baseline.** Name similarity with type compatibility, threshold fixed at 0.5. The
  flatten-and-explode design baseline is P0-full (T33).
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
