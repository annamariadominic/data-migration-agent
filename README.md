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
| `uv run dma design override MIGRATION --version N --reason TEXT` | After failed data checks: proceed anyway; the spec carries `validation: overridden` with the reason and who, and the run report shows it |
| `uv run dma design gold MIGRATION [--version N] [--wait/--detach]` | Designs gold with L3 for a version whose data checks passed or were overridden: one to three tables, each citing a confirmed question, checked by the gold validator with at most two repairs. A table still invalid is rejected (silver goes on); questions no table answers are listed. Written once as `designs/v<NNN>.gold.json`; `mapping run` carries it into the spec. Runs as a job of the migration |
| `uv run dma mapping run MIGRATION [--design N] [--wait/--detach]` | Maps a design version whose data checks passed or were overridden with L4: one call per entity, at most two repairs; a mapping still invalid is `blocked`. Then runs every mapping that could run on the validation sample (one Spark job, with competing candidates) and asks L5 to verify each entity's mappings from 20 seeded pairs. Each mapping is then scored, given its mandatory-review reasons and routed by `review_mode` (assisted: `provisionally_accepted` or `needs_review`; strict: `needs_review`). Saves the next spec version, a draft agent spec with generated rules, source dispositions and each mapping's evidence, after checking its package compiles. Runs as a job of the migration |
| `uv run dma mapping show MIGRATION [--version N]` | Shows a spec version's mappings (source paths, operator chain, confidence), blocked ones with why, its execution blockers, and its source dispositions |
| `uv run dma review show MIGRATION [--version N]` | Shows the latest spec version's mappings in review-priority order with status, evidence score, coverage and mandatory-review reasons, the pending review actions, the review **revision** to pass to every action, and whether final approval would be refused (with every reason). With `--version`, an earlier version read-only |
| `uv run dma review approve MIGRATION MAPPING... --revision R [--who W] [--note TEXT]` | Approves mappings; logged in `approvals.jsonl` at once, pending until `review commit`. Refused on another spec version than the revision; a mapping spec validity blocked can never be approved |
| `uv run dma review reject MIGRATION MAPPING... --revision R [--who W] [--note TEXT]` | Rejects mappings: once saved they never run, their columns are null and the source paths only they read are excluded as `rejected_in_review` |
| `uv run dma review approve-provisional MIGRATION --revision R [--who W]` | Approves every provisionally accepted mapping, as the revision showed them |
| `uv run dma review commit MIGRATION --revision R [--who W]` | Save review: commits the pending actions the revision showed as one new spec version (`in_review`) listing their approval ids; refused if another action was taken since |
| `uv run dma review approve-spec MIGRATION --revision R [--who W] [--note TEXT]` | Final approval: writes the `approved` version only an approved spec executes; refused while an action is unsaved, a mapping needs review (in strict mode, also one only provisionally accepted), a key, dedup-key or non-nullable column has no executable mapping, or the spec fails validation. Safe to repeat: it returns the approval already given |
| `uv run dma review evidence MIGRATION MAPPING [--version N]` | Shows a mapping's evidence read-only: the five signals with their points and detail, the sample counts, the pairs L5 judged and the competing candidates that ran |
| `uv run dma run list MIGRATION` | Lists a migration's runs |
| `make test` | Unit and Spark tests |
| `make e2e` | Subprocess tests of runnable packages |
| `make live` | Real API calls (costs money) |
| `make check` | ruff lint and format check, pyright |
| `uv run python scripts/make_fixtures.py` | Regenerates the synthetic fixtures in `examples/fixtures/` (byte-identical from the seed) |
| `uv run python scripts/make_drift_batches.py [--input FILE --out DIR]` | Writes the drift scenario batches (added field, two renames, a number as a string, a widened number). With no arguments it rewrites `examples/fixtures/drift/` and its expected-verdicts sidecar; on a Yelp sample, point `--out` into `data_dir` |
| `uv run python scripts/extract_sample.py <file.json>` | Writes a seeded 2,000-record sample and its `.sha256` to `<data_dir>/samples/` |

## Configuration

`dma.yaml` holds every setting: workspace and data paths, per-stage LLM settings, prices, sample sizes, `table_format` (`delta` or `parquet`), review and cache modes, parallelism and scoring thresholds. API keys live only in `.env`, which is gitignored. A secret-looking key in `dma.yaml` is rejected.

## Data hygiene

Nothing Yelp-derived is committed: samples, golden records, drift batches and cassettes live in `data_dir`. The repo holds only synthetic fixtures (`examples/fixtures/`, ids starting `fx_`), and a guard test fails if a Yelp-looking file is tracked.
