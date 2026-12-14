# Replay demo of `yelp-post-adr0025-efa52d`

How to run the presentation demo on this branch (`claude/ui-demo-readiness`) in `replay_only`
mode, and what the rehearsal of 2026-12-14 measured. It complements the presentation runbook
(`docs/presentation/runbook.md` on `claude/demo-presentation`), and corrects it where the
redesigned UI or the rehearsal differs.

Every path below is under the main checkout's gitignored `data/`. Nothing here is committed.

```bash
DATA=<main checkout>/data/demo-presentation
DEMO=$DATA/replay                                       # the demo workspace and its dma.yaml
BACKUP=$DATA/backup/yelp-post-adr0025-efa52d-20261214  # read-only, with SHA256SUMS
```

## What is where

| Path | Holds |
| --- | --- |
| `$BACKUP` | The original migration and its eight cassettes, copied from the worktree that ran it. Read-only; `SHA256SUMS` lists every file. |
| `$DEMO/dma.yaml` | This checkout's `dma.yaml` with only `workspace`, `data_dir`, `cache_mode: replay_only` and the repo paths changed. The scoring fingerprint is `569319f3…`, the one the original spec recorded. |
| `$DEMO/workspace/llm_cache/` | The eight cassettes. |
| `$DEMO/workspace/migrations/yelp-post-adr0025-efa52d/` | A copy of the completed migration: the fallback in the migration selector. |
| `$DEMO/inputs/` | `data_dir`: only the source file, so the data-directory picker offers exactly one file. |

`scripts/replay_demo.sh` made `$DEMO` from `$BACKUP` (`setup`), checks it (`check`) and
resets it (`reset`). It refuses any folder it did not make.

## Launch

```bash
uv run dma ui --config "$DEMO/dma.yaml"                 # http://localhost:8501
uv run dma ui --config "$DEMO/dma.yaml" --port 8502     # a second window, if wanted
```

No API key is read in `replay_only`. A cache miss fails the job; it never calls a model.

## Demo steps that changed

**Dataset.** On Migrations → New migration, choose **Data directory** and the one file,
`yelp_academic_dataset_business.sample2000.seed42.jsonl`. Upload works as well, if the file
keeps that name. Either way the batch id is `33eeeb467e29f3ef`.

- **Name:** anything. The rehearsal used `yelp-post-adr0025`; the selector tells migrations
  apart by id suffix. The name is in no cache key.
- **Objective:** `Compare ratings and openness of businesses across cities and categories.`

**Objective edit.** After **Frame objective** (badge: Replayed), in **Assumptions (one per
line)** replace only line 6:

- **Proposed:** `HTML-escaped ampersands in category names are decoded, for example 'Beauty &amp; Spas' becomes 'Beauty & Spas'.`
- **Replace with:** `Categories are separated by commas. Surrounding whitespace is trimmed, and original category punctuation is preserved.`

Then **Confirm objective**. Touch no other field.

**Mapping.** The button is **Propose mappings** on Mappings & Review, not "Run mapping".

**Review actions** on Mappings & Review. Reviewer: `user`, the default.

1. Under Bulk actions, **Approve all provisional**. This records a-0001: m-007, m-008, m-077.
2. The evidence card opens on **m-085**. Type the note into **Approval note (optional)** and
   press **Approve** (a-0002):
   *Approved for the current batch. Sampled category labels preserve their original
   punctuation, all 8,761 elements transformed successfully, and the source contains no known
   HTML references requiring decoding. Verifier uncertainty concerns unobserved input cases.*
3. Accept the quality exceptions (a-0003). Set Pile to **Quality exceptions (3)**, press
   **Select the 3 shown**, paste the justification into **Required justification**, then
   press **Accept target quality**:
   *Manually inspected all observed input/output pairs. Transformations are correct, with zero
   failures. Target quality is unassessed solely because of insufficient non-null values.
   Accepted for this batch, subject to future revalidation.*
4. **Save review** saves spec v002.
5. Approve the rest:
   - Pile **Bulk-approvable (70)** → **Select the 70 shown** → **Approve 70 selected** (a-0004).
   - Pile **Individual review (8)** → **Select the 8 shown** → **Approve 8 selected** (a-0005).
6. **Save review** saves spec v003.
7. **Approve spec** gives v004 final approval (a-0006). Then go to Runs & Report and press
   **Run pipeline**.

Never press **Use hand-written spec (development)** on Runs & Report.

The original approved the remaining 82 in one action (a-0004, including the four already
approved), so its log ends at a-0005. The new piles take two actions, so this log ends at
a-0006. Mapping statuses, transforms and the generated code are the same.

## Measured timings (rehearsal, 2026-12-14)

From the job and run records. Every job also waits about 6 s for its runner to start.

| Step | Original | Rehearsal |
| --- | --- | --- |
| New migration: register batch | 27 s | 44 s |
| Frame objective (L1) | 7.2 s | 1.7 s |
| Design silver (L2 + data checks) | 89 s | 70 s |
| Design gold (L3, one repair) | 17.7 s | 0.1 s |
| Propose mappings (L4, sample run, L5) | 340 s | 203 s |
| Review actions to final approval | about 14 min, by hand | 39 s, scripted; allow 2–3 min live |
| Run pipeline | 188 s | 214 s |

## What the rehearsal verified

- **LLM calls:** eight calls, all `replayed`, one per cassette (L1, L2, L3 ×2, L4 ×2, L5 ×2),
  and zero live calls. The server ran with no API keys in its environment.
- **Spec:** the confirmed objective equals the original's except for its timestamp and framing
  source. Spec v001 equals the original's in every field but `source.source_id`.
- **Code:** the generated package differs only in `README.md` (the gold-tables fix). With the
  original README it hashes to `21f1b9ebc9bdcaff`, the original code hash; the rehearsal run's
  code hash is `9846f7999841f4d3`.
- **Output:** published, with the same row counts (2,000 / 2,000 / 8,759 / 1,032 / 6,150 /
  427) and the same ledger (4,000 rows: 3,998 all_loaded, 2 mixed). The three gold tables'
  content hashes equal the manifest's.
- **Bronze and silver content hashes differ.** This is by design, and the runbook's claim that
  they "should match too" is wrong for a new migration. `_ingest_id` is sha256 of the source
  id (the migration id), the file hash and the record position, so every new migration has new
  ingest ids. With `_ingest_id`, `_merged_ingest_ids`, `_run_id` and `_ingested_at` left out,
  every bronze, business and business_category row equals the original's.

## Reset between rehearsals

```bash
scripts/replay_demo.sh reset "$DEMO"   # removes every migration but yelp-post-adr0025-efa52d
scripts/replay_demo.sh check "$DEMO"   # cassettes and input unchanged
```

Stop the app first. Reset never touches `llm_cache`, `inputs`, the fallback migration or
`$BACKUP`. To rebuild the demo from scratch, delete `$DEMO` and run:

```bash
scripts/replay_demo.sh setup "$DEMO" "$BACKUP" yelp-post-adr0025-efa52d
```

The fallback copy and the original stayed identical to `$BACKUP` through the rehearsal. To
check again:

```bash
diff -rq -x '*.pid' -x lock.guard -x __pycache__ \
  "$BACKUP/migrations/yelp-post-adr0025-efa52d" \
  "$DEMO/workspace/migrations/yelp-post-adr0025-efa52d"
```
