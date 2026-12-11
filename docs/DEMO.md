# Demo script

A live demo from raw records to a quality report, then a drifted batch (plan T26). About 10
minutes: `demo.sh` builds the state, then the UI walks through it. Limits are in
[LIMITATIONS.md](LIMITATIONS.md).

## Before the session

1. Java 17 and `uv sync` (see the README). `uv run dma doctor` passes.
2. The frozen Yelp sample is in `<data_dir>/samples/` and its drift batches are in
   `<data_dir>/drift/` (`scripts/extract_sample.py`, then
   `scripts/make_drift_batches.py --input <sample> --out <data_dir>/drift`).
3. Cassettes, once: `./demo.sh --record` calls the providers (API keys in `.env`) and saves
   every LLM answer it used to `<data_dir>/cassettes/demo/`. They stay out of git: they hold
   profile values and sample pairs.
4. Rehearse: `./demo.sh` twice. Each run deletes and rebuilds `<data_dir>/demo/workspace`,
   replays every LLM stage in `replay_only` (no key and no network needed), and prints how
   long each step took. It must finish in under 10 minutes.
5. Optional: `uv run dma eval run` for the Evaluation page (see the README). Without the
   providers it needs its own cache entries; the page says plainly when it has no results.

Without the Yelp data, the same demo runs on the committed fixture and its committed
cassettes:

```bash
./demo.sh --source examples/fixtures/yelp_like_50.jsonl --drift examples/fixtures/drift/yelp_like_50.added_field.jsonl --cassettes tests/cassettes
```

## During the session

Run `./demo.sh` (about 5 minutes on the fixture, untimed on the Yelp sample; talk through the steps as they print), then
`uv run dma ui --config <data_dir>/demo/dma.yaml` and walk the pages in order.

| Step | Page | Show | Say |
| --- | --- | --- | --- |
| 1 | Migrations | The `demo` migration, its batches and runs | A migration holds one source: batches, objective, designs, spec versions, approvals and runs |
| 2 | Source & Profile | Paths, types, null rates, embedded strings (`attributes.*`), candidate keys | Profiled on a seeded 2,000-record design sample; the contract comes from every parseable record |
| 3 | Objective | Key questions | Nothing is designed until a person confirms the objective |
| 4 | Design | Entities (`business` and its exploded categories), keys, gold tables citing questions, the data checks and the recorded override; the replayed badge | L2 is checked statically, then against the data; a failure needs a decision |
| 5 | Mappings & Review | Status, evidence score, coverage and mandatory-review reasons; open one mapping's evidence | The score is a heuristic, not a probability; keys and critical fields always need review. `demo.sh` approved for the reviewer; in a real migration a person does this step |
| 6 | Code | The generated `silver.py` and `run_pipeline.py` | Plain, deterministic PySpark: the same spec gives the same code |
| 7 | Runs & Report | Layer row counts, rule results, quarantine reasons, previews | Nothing disappears: every record is loaded, quarantined, deduplicated or excluded, and the ledger proves it |
| 8 | Drift | The added-field batch: `compatible`, the added path, the drift run of the same code. Then register a renamed or retyped batch (`<data_dir>/drift/`) and show its verdict and blocked tables | Same code (same `code_hash`); blocked tables go in the run config. A change the root table reads makes the batch `incompatible` and the run is refused |
| 9 | Evaluation | Counts against the name baseline, live or replayed labels, simulated review | Small samples, so counts and not percentages; labels frozen before any prompt tuning |

Close on the limitations log and the roadmap (plan T27 to T52).

## If something fails on stage

- A step fails: `demo.sh` stops and names the step and the error. Rerun it: it always starts
  from a clean workspace.
- "no cassettes": record them (`./demo.sh --record`), or use the fixture command above.
- A cache miss in `replay_only` means a prompt version, model or input changed since
  recording: record again.
