# Reference-suite annotation tool (temporary)

A local Streamlit app for writing the issue #15 reference suite by hand (ADR-0021). It is
internal tooling, separate from the `dma` application: nothing in `src/` imports it, and it
adds no dependencies. Whether to keep it in the repository is an open decision.

It never proposes labels. It shows the frozen sample, its contract and profile (deterministic
outputs already in the workspace), records the annotator's decisions, validates them against the
spec models (`dma.spec`) and the suite formats (`dma.evaluation.reference`), and writes the files.

## Run

```bash
uv run streamlit run tools/annotate/app.py -- --data-dir <data_dir> --workspace <workspace>
```

Both default to `dma.yaml`'s `data_dir` and `workspace`. The sample is the first
`<data_dir>/samples/*.jsonl`; its contract and profile come from the newest registered batch of
exactly that file in the workspace.

## Where things go

| What | Where | In git |
| --- | --- | --- |
| Draft (written on every save) | `<data_dir>/eval/yelp/annotation_draft.json` | no |
| Previous draft, plus copies every 5 min (last 30) | `<data_dir>/eval/yelp/annotation_backups/` | no |
| Yelp golden records | `<data_dir>/eval/yelp/golden_records.yaml` | no |
| Design, mappings, faults, drift, freeze record | `eval/yelp/` | yes |
| Fixture golden records | `eval/fixtures/golden_records.yaml` | yes |

## Persistence

- Every page run starts by reading the draft from disk; nothing lives only in the browser
  session, so stopping Streamlit, closing the browser or rebooting loses nothing saved.
- Each save is atomic (temp file, fsync, rename) and bumps a revision. A tab holding an older
  revision cannot overwrite a newer save: it is told to redo the change instead.
- Partial work is saved as it is: invalid entities, mappings without paths, golden records with
  blank cells (kept as typed and listed as incomplete until export).
- Starting the app never writes the draft. A draft that does not parse is reported and left
  untouched; restore it from `annotation_backups/`.
- The sidebar shows the last save time, the revision and progress counts.

Export refuses committed text that holds an identifier from the real sample.

## Test

```bash
uv run pytest tools/annotate/test_core.py
```
