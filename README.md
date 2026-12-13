# dma: data migration agent

Turns raw nested JSON into a bronze / silver / gold lakehouse. An LLM drafts the design and mappings, every mapping carries evidence, and a human reviews before anything runs. The plan is in `docs/PLAN.md`, the decisions in `docs/adr/`, and the vocabulary in `GLOSSARY.md`.

## Setup

Requirements: Python 3.11, Java 17 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
cp .env.example .env    # then add your API keys
make hooks              # installs the pre-push hook
```

Spark needs Java 17. If `java -version` doesn't report 17, set `JAVA_HOME`, for example with Homebrew:

```bash
export JAVA_HOME="$(brew --prefix openjdk@17)"
```

The Makefile tries `/usr/libexec/java_home -v 17` and then Homebrew's `openjdk@17` when `JAVA_HOME` is unset.

If the repo lives in an iCloud-synced folder (such as Documents), iCloud marks files in `.venv` hidden and Python then skips the `.pth` file that makes `dma` importable (`ModuleNotFoundError: No module named 'dma'`). Keep the environment out of iCloud:

```bash
mv .venv .venv.nosync && ln -s .venv.nosync .venv && chflags -R nohidden .venv.nosync
```

## Commands

| Command | What it does |
|---|---|
| `uv run dma version` | Package and runtime versions |
| `uv run dma doctor` | Checks Python, Java, Spark, Delta, config and API keys |
| `uv run dma smoke` | Builds the smoke package and runs it through `python run_pipeline.py` and `run.sh` |
| `uv run dma ui` | Starts the Streamlit app |
| `uv run dma migration new NAME [--objective TEXT]` | Creates a migration |
| `uv run dma migration list` | Lists migrations with their batch and run counts |
| `uv run dma batch add MIGRATION FILES... [--copy]` | Registers JSON Lines files as a batch (referenced, or copied with `--copy`), writes its landing and infers its source contract (a Spark subprocess) |
| `uv run dma batch verify MIGRATION BATCH [--full-rehash]` | Checks a batch's files still match its manifest by size and mtime; `--full-rehash` also compares content hashes |
| `uv run dma objective frame MIGRATION [--batch B] [--text TEXT] [--accept-objective] [--pick N] [--wait/--detach]` | Frames the objective with L1 on the batch's profile (the newest batch and the migration's text by default; `--text ""` asks for three candidates). Confirms nothing unless `--accept-objective` is given, with `--pick` choosing a candidate. A rerun replays the answer from the LLM cache. Framing runs as a job of the migration (one at a time): it runs in its own process, and `--wait` (the default) waits for it while `--detach` returns at once |
| `uv run dma job list MIGRATION` | Lists a migration's jobs, newest first, with their status |
| `uv run dma job show MIGRATION JOB` | Shows a job's status and its log (`jobs/<job_id>.log`) |
| `uv run dma objective show MIGRATION [--version N]` | Shows a confirmed objective version |
| `uv run dma design run MIGRATION [--objective N] [--wait/--detach]` | Designs silver with L2 from a confirmed objective (the latest by default) and the profile of the batch it was framed on. The static design validator checks every answer, with at most two repairs; a passing design is frozen as `designs/v<NNN>.json` and checked against the data, otherwise the job fails as `design_invalid` with the findings. Runs as a job of the migration |
| `uv run dma design show MIGRATION [--version N]` | Shows a frozen design version: entities, grain, keys, hints, dispositions, the findings L2 repaired, its data checks and the decision on them |
| `uv run dma design check MIGRATION [--version N]` | Checks a design version against the data on the validation sample (Spark), drawn with the design's own profile seed and size: primary key uniqueness, foreign key containment, column types, and records an explode pre-transform cannot read. Written once as `designs/v<NNN>.checks.json` with its provenance and coverage (how many checks could be assessed); `design run` already does it |
| `uv run dma design rerun MIGRATION --version N` | After failed data checks: one L2 call given the findings, changing only the affected entities, frozen as the next version and checked in turn |
| `uv run dma design abandon MIGRATION --version N [--reason TEXT]` | After failed data checks: L3 and L4 never run on this version |
| `uv run dma design override MIGRATION --version N --reason TEXT` | After failed data checks: proceed anyway; the spec carries `validation: overridden` with the reason and who, and the run report shows it. (The service also takes `accept_raw`: named columns accepted with their source representation, each with a reason; ADR-0025) |
| `uv run dma design gold MIGRATION [--version N] [--wait/--detach]` | Designs gold with L3 for a version whose data checks passed or were overridden: one to three tables, each citing a confirmed question, checked by the gold validator with at most two repairs. A table still invalid is rejected (silver goes on); questions no table answers are listed. Written once as `designs/v<NNN>.gold.json`; `mapping run` carries it into the spec. Runs as a job of the migration |
| `uv run dma mapping run MIGRATION [--design N] [--wait/--detach]` | Maps a design version whose data checks passed or were overridden with L4: one call per entity, at most two repairs; a mapping still invalid is `blocked`. Then runs every mapping that could run on the validation sample (one Spark job, with competing candidates) and asks L5 to verify each entity's mappings from 20 seeded pairs. Each mapping is then scored, given its mandatory-review reasons and routed by `review_mode` (assisted: `provisionally_accepted` or `needs_review`; strict: `needs_review`). Saves the next spec version, a draft agent spec with generated rules, source dispositions and each mapping's evidence, after checking its package compiles. Runs as a job of the migration |
| `uv run dma mapping show MIGRATION [--version N]` | Shows a spec version's mappings (source paths, operator chain, confidence), blocked ones with why, its execution blockers, and its source dispositions |
| `uv run dma review show MIGRATION [--version N]` | Shows the latest spec version's mappings in review-priority order with status, evidence score, coverage and mandatory-review reasons, the pending review actions, the review **revision** to pass to every action, and whether final approval would be refused (with every reason). With `--version`, an earlier version read-only |
| `uv run dma review approve MIGRATION MAPPING... --revision R [--who W] [--note TEXT]` | Approves mappings; logged in `approvals.jsonl` at once, pending until `review commit`. Refused on another spec version than the revision; a mapping spec validity blocked can never be approved |
| `uv run dma review reject MIGRATION MAPPING... --revision R [--who W] [--note TEXT]` | Rejects mappings: once saved they never run, their columns are null and the source paths only they read are excluded as `rejected_in_review` |
| `uv run dma review accept-representation MIGRATION MAPPING... --revision R --justification TEXT [--who W]` | Approves mappings whose target quality is not clean (issues or not assessed, ADR-0025), with a justification recorded in `approvals.jsonl`. Plain `approve` skips such mappings and says so; this is the only way to approve them, and only those named |
| `uv run dma review approve-provisional MIGRATION --revision R [--who W]` | Approves every provisionally accepted mapping, as the revision showed them (never one whose target quality is not clean: none is provisional) |
| `uv run dma review commit MIGRATION --revision R [--who W]` | Save review: commits the pending actions the revision showed as one new spec version (`in_review`) listing their approval ids; refused if another action was taken since |
| `uv run dma review approve-spec MIGRATION --revision R [--who W] [--note TEXT]` | Final approval: writes the `approved` version only an approved spec executes; refused while an action is unsaved, a mapping needs review (in strict mode, also one only provisionally accepted), an approved mapping's target-quality issues or a deferred design check are neither resolved nor acknowledged (ADR-0025), a key, dedup-key or non-nullable column has no executable mapping, or the spec fails validation. Safe to repeat: it returns the approval already given |
| `uv run dma review evidence MIGRATION MAPPING [--version N]` | Shows a mapping's evidence read-only: the five signals with their points and detail, the sample counts, the pairs L5 judged and the competing candidates that ran |
| `uv run dma run list MIGRATION` | Lists a migration's runs |
| `uv run dma eval run [--profile fixture\|sample] [--suite DIR]` | Scores the agent and the name baseline against the frozen reference suite (`eval_suite` in `dma.yaml` by default; verified against `freeze.json` at the moment of use): structural fixed-target mapping accuracy, the agent's own spec executed, golden-record cells and rows, gold tables, injected-fault recall per category, drift verdicts, error recall and flag precision (simulated, oracle review; assisted mode only), and the agent's own design end to end (design quality, source coverage, golden records). Makes four `eval ...` migrations; LLM stages follow `cache_mode`. A canonical run (frozen inputs, provider output only) writes counts and metadata to `eval/results/<profile>.json` and `.md`; any other run to `<data_dir>/eval/results/noncanonical/`; failing examples to `<data_dir>/eval/results/`. `sample` needs the frozen Yelp sample and golden records in `data_dir` |
| `uv run python -m dma.evaluation.faults IN.jsonl OUT.jsonl --suite eval/yelp` | Injects the frozen faults (`eval/yelp/faults.yaml`, seeded) into a batch and prints where each went |
| `./demo.sh [--record] [--stop-at-review] [--source F --drift F --cassettes DIR] [--env-file F]` | The repeatable demo. It checks its inputs and Java first, then resets only its own marked `<data_dir>/demo/workspace`: register the source, replay objective-to-mappings from `<data_dir>/cassettes/demo` in `replay_only` (no key read, no live call), override only the anticipated duplicate-key design check, approve automatically as `demo-auto-approval` (not human review; `--stop-at-review` stops for a person instead), run the pipeline live, then register the drift batch and prove its verdict through the service (same code reused, blocked tables blocked, an incompatible batch refused). Any failure stops it with a non-zero exit code. `--record` (API keys needed) saves validated cassettes once. See [docs/DEMO.md](docs/DEMO.md) and [docs/LIMITATIONS.md](docs/LIMITATIONS.md) |
| `make test` | Unit and Spark tests |
| `make e2e` | Subprocess tests of runnable packages |
| `make live` | Real API calls (costs money) |
| `make check` | ruff lint and format check, pyright |
| `uv run python scripts/make_fixtures.py` | Regenerates the synthetic fixtures in `examples/fixtures/` (byte-identical from the seed) |
| `uv run python scripts/make_drift_batches.py [--input FILE --out DIR]` | Writes the drift scenario batches (added field, two renames, a number as a string, a widened number). With no arguments it rewrites `examples/fixtures/drift/` and its expected-verdicts sidecar; on a Yelp sample, point `--out` into `data_dir` |
| `uv run python scripts/extract_sample.py <file.json>` | Writes a seeded 2,000-record sample and its `.sha256` to `<data_dir>/samples/` |

## Configuration

`dma.yaml` holds every setting: workspace, data and evaluation-results paths, per-stage LLM settings, prices, sample sizes, `table_format` (`delta` or `parquet`), review and cache modes, parallelism and scoring thresholds. API keys live only in `.env`, which is gitignored. A secret-looking key in `dma.yaml` is rejected.

## Evaluation

`dma eval run` measures the agent the same way on every run (plan T25, ADR-0021). It keeps five experiments apart, because they measure different things:

- **Fixed target, structural** (`fixed_target.*`). The reference design is frozen in L2's place, its data checks run (and are overridden if they fail: the target is not under test), then L4 and L5 run as for any design. A mapping is correct when its source paths (or `no_match`) match the label, or an alternative that applies to the source's types, and its chain holds the operators of the label's transform class. Parameters and order are not compared: this is structural mapping accuracy, not proof the transformation is right. A label the benchmark profile marks unsupported expects no mapping. Blocked, unsupported and rejected mappings count as no mapping. This is not end-to-end design generation: L2 and L3 do not run.
- **Agent design, end to end** (`design.*`, `coverage.*`, `e2e.*`; ADR-0025). L2 designs silver itself from the source and an evaluation objective that names no reference decision (it never sees the reference design); its data checks are recorded (`e2e.design_checks`) and overridden if they fail; L4 and L5 map it; the draft goes through the same automated approval and runs. Reference columns correspond to the agent's by semantic identity: corresponding entities (root to root, an exploded entity to the one exploding the same path), the same source path (L2's hint), and the same extracted key (the `get_field` path of the chain), so several columns from one embedded dict are told apart and a dict kept as one string matches none of them. Each measure states its denominator: **design quality** (`design.columns`, `design.types_exact`, `design.types_family`) over the reference columns the source can fill, a missing one counting as a miss; **source coverage** (`coverage.*`) over the contract's leaves and the profile's embedded-structure paths, reported rather than scored, with every exclusion's reason in the detail; **clean-value agreement** (`e2e.cells`, `e2e.rows`) on golden records, the agent's rows renamed to reference names and compared in reference types (cells of columns the source cannot fill are left out). `dma eval design MIGRATION` applies the same design-quality and coverage scorer to any saved spec on a benchmark source, with no LLM call.
- **Name baseline.** For each column, the contract path whose key is most similar (normalised token similarity: same once case and separators are dropped, else word Jaccard) among the root paths (and an exploded entity's element) that fill the column's type as they are or through one cast; nothing below 0.5, a threshold fixed before any result. Scored by the same rule as the agent. It sees fewer candidates than L4, which sees the whole contract.
- **Fixed target, executed** (`agent_spec.*`, `golden_agent.*`). The agent's own draft spec, put through an automated approval policy (every mapping validity allows approved as proposed, every blocked one rejected; no human, no oracle, no reference chain), is approved and run, and its golden records scored. A spec the service will not approve, or a run that publishes nothing, is reported as not executable, with why.
- **Reference pipeline** (`reference.*`, `golden.*`, `gold.*`). The benchmark's executable spec run through the generated pipeline. Golden records cell by cell: each expected row's disposition and every value it names (`"*"` is don't care, `null` an explicit null, a column absent from the output is not a null); a deduplicated row on its disposition alone (the run keeps no values for it). Rows are paired loaded and quarantined in element order, deduplicated by count. Rows nobody expected, in any entity, are counted apart (`golden.rows`). Every gold table is recomputed in Python from the run's own silver. Tables the run did not publish are reported (`reference.tables`) and their rows count as misses.
- **Injected faults**: the seeded injector perturbs only records the clean run loaded, and only with a real change (a duplicate only of a key no other record shares). A record is caught when every row it gives in the target entity has the expected outcome by the expected rule: a parse fault only by a failed transform of its own column's mapping, a duplicate only when the copy alone is dropped and the original kept. Records no fault touched are compared with their clean-run rows (`faults.unaffected`).
- **Drift**: each frozen scenario applied to the source (refused if it would change no record) and registered against the executable spec; the verdict alone, and verdict with path changes, blocked tables and rename candidates.
- **Error recall and flag precision**, in assisted mode only, labelled simulated (oracle review): an error is a labelled column the proposal gets wrong, or a required one with no mapping at all (never surfaced, so never flagged); a flag is a mapping routed to review or blocked. A ratio over nothing is shown as undefined.

Results hold counts only (`22 of 26`, never a bare percentage), where the LLM outputs behind each metric came from (live provider, replayed provider, scripted), the run id, the full commit (and whether the tree was dirty), the freeze, dataset and golden-label hashes, configured and resolved models, prompt versions, cache mode, review and scoring policies, table format, runtime, and the spec and generated-code hashes. Only a canonical run (frozen inputs, provider output only) is published to `eval/results/`; scripted or custom runs go to `<data_dir>/eval/results/noncanonical/`. Publication is atomic under a lock, and every attempt, failed ones included, is recorded in `<data_dir>/eval/results/attempts/`. The Evaluation page shows the latest canonical results per profile, labelled live, replayed or stale, and says when a later attempt failed.

## Data hygiene

Nothing Yelp-derived is committed: samples, golden records, drift batches and cassettes live in `data_dir`. The repo holds only synthetic fixtures (`examples/fixtures/`, ids starting `fx_`), and a guard test fails if a Yelp-looking file is tracked.
