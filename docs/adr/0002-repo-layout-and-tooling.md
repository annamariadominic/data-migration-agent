# 0002. Repo layout, `dma` package, uv + Typer + dma.yaml

Accepted · 2026-12-07

**Decision.** `src/dma/` with `service/` as the only entry for CLI and UI; `uv` lockfile, pinned ruff, pytest, Typer, one `dma.yaml` (secrets in `.env`). `dma.runtime` is vendored into generated packages and imports only pyspark + stdlib.

**Why.** One self-contained runtime package is what makes generated code run outside the app.
