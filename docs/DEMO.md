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
4. Rehearse: `./demo.sh` twice. Each run checks its inputs (config, source, drift batch,
   cassettes, Java 17+) first, then deletes and rebuilds `<data_dir>/demo/workspace` (only a
   folder carrying the demo's marker file, never a symlink or a folder holding your data),
   replays every LLM stage in `replay_only` (no key is read and no provider is reached: a call
   that misses the cassettes fails the demo), and prints where each LLM answer came from and
   how long each step took. It must finish in under 10 minutes. Any failure stops it with a
   non-zero exit code and is written to `<data_dir>/demo/status.json`.
5. Optional: `uv run dma eval run` for the Evaluation page (see the README). Without the
   providers it needs its own cache entries; the page says plainly when it has no results.

Without the Yelp data, the same demo runs on the committed fixture and its committed
cassettes:

```bash
./demo.sh --source examples/fixtures/yelp_like_50.jsonl --drift examples/fixtures/drift/yelp_like_50.added_field.jsonl --cassettes tests/cassettes
```

## During the session

Run `./demo.sh` (talk through the steps as they print; timings are measured, see the PR), then
`uv run dma ui --config <data_dir>/demo/dma.yaml` and walk the pages in order.

`./demo.sh` approves for the reviewer: an **automated demo approval, not human review**,
recorded as `demo-auto-approval`. To show human review instead, run
`./demo.sh --stop-at-review`: it stops after mapping, and you review on Mappings & Review,
approve the spec, and run it from Runs & Report.

| Step | Page | Show | Say |
| --- | --- | --- | --- |
| 1 | Migrations | The `demo` migration, its batches and runs | A migration holds one source: batches, objective, designs, spec versions, approvals and runs |
| 2 | Source & Profile | Paths, types, null rates, embedded strings (`attributes.*`), candidate keys; scalar encoding (shares or observed counts) and the design columns each path became | Profiled on a seeded 2,000-record design sample; the contract comes from every parseable record. How a string spells its values (boolean or quoted literals, numbers) is evidence L2 reads for a column's type |
| 3 | Objective | Key questions | Nothing is designed until a person confirms the objective |
| 4 | Design | Entities (`business` and its exploded categories), keys, gold tables citing questions, the data checks and the recorded override; the replayed badge. While a job runs, its panel: stages, elapsed time, live and replayed LLM calls, repairs and the live log, with the finished design still on view | L2 is checked statically, then against the data; a failure needs a decision. The demo overrides only the anticipated duplicate-key check on an entity that deduplicates on that key, and any other failure stops it. Progress comes from recorded events, never an estimate |
| 5 | Mappings & Review | The four piles (bulk-approvable, individual review, quality exceptions, blocked) and what needs attention; one mapping's evidence card; a quality exception's drafted justification; final-approval blockers grouped by root cause; the approvals by `demo-auto-approval` | The score is a heuristic, not a calibrated probability; keys and critical fields always need review. A quality exception cannot be approved without a recorded justification; the draft only restates recorded evidence and is the reviewer's to edit. `demo.sh` approved automatically (blocked mappings rejected, their columns null): that is not human review |
| 6 | Runs & Report | The summary (status, retention, failures, quarantine, duplicates, gold tables), the ledger by table and outcome, quality rules and what each severity does, discarded duplicates beside the rows kept, gold insights | Nothing disappears: every record is loaded, quarantined, deduplicated or excluded, and the ledger proves it |
| 7 | Code | The generated `silver.py` and `run_pipeline.py`, apart from the reusable `dma_runtime/`; the package download | Plain, deterministic PySpark: the same spec gives the same code. The zip is the complete package; its `config.yaml` holds this machine's paths |
| 8 | Drift | The added-field batch: `compatible`, the added path, the drift run of the same code (the demo checked the spec version and `code_hash` match). Then register a renamed batch (`<data_dir>/drift/`) on the page itself and show its verdict, affected mappings, blocked tables and what can be done | Blocked tables go in the run config. A change the root table reads makes the batch `incompatible` and the service refuses the run (`./demo.sh --drift <renamed_stars batch>` proves it). Remapping a renamed field is not built yet, and the page says so |
| 9 | Evaluation | The development-benchmark disclaimer; counts against the name baseline, and against an earlier comparable result; whether the results are live, replayed, scripted or stale; simulated review | Small samples, so counts and not percentages; labels frozen before any prompt tuning; mapping accuracy is structural, and golden records measure the output |

Close on the limitations log and the roadmap (plan T27 to T52).

## If something fails on stage

- A step fails: `demo.sh` stops, names the step and the error, and exits non-zero. Rerun it:
  it always starts from a clean workspace. Interrupted (Ctrl-C) runs do the same.
- "without the demo's marker file": the demo workspace path holds something the demo did not
  make. Move it away; the demo will not delete it.
- "Java 17": set `JAVA_HOME` to a JDK 17 (macOS `brew install openjdk@17`; Linux your
  distribution's `openjdk-17` package; Windows a Temurin JDK 17).
- "no cassettes": record them (`./demo.sh --record`), or use the fixture command above.
- A cache miss in `replay_only` means a prompt version, model or input changed since
  recording: record again. The replay never falls back to a live call.
- "cassettes do not validate": a cassette's name is not the key of its contents, or two
  cassettes share a name with different answers. Record again into an empty folder.
