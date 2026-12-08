# 0002. Repo layout, `dma` package, uv + Typer + dma.yaml

Accepted · 2026-12-07 · Amended 2026-12-07 (T01)

**Decision.** `src/dma/` with `service/` as the only entry for CLI and UI; `uv` lockfile, pinned ruff, pytest, Typer, one `dma.yaml` (secrets in `.env`). `dma.runtime` is vendored into generated packages and imports only pyspark, delta-spark's Python helper (`delta`) and stdlib.

**Amendment (T01).** `delta` is allowed in the runtime because ADR-0003 requires `configure_spark_with_delta_pip`, and delta-spark already ships in every generated package's requirements. Environment commands (`dma version`, `doctor`, `smoke`) check the machine, not a migration, so they call `dma.doctor` and `dma.smoke` directly rather than through `service/`.

**Why.** One self-contained runtime package is what makes generated code run outside the app.
