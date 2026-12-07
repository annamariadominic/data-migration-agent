# 0012. Jinja codegen with byte-identical output

Accepted · 2026-12-07

**Decision.** Templates plus chain-rendering helpers with literal spec arguments; rules inline in `silver.py`; traceability comment per mapping. Sorted iteration, no timestamps, pinned `ruff format`; `code_hash` excludes `config.yaml` and `parse_schema.json`. Golden-file test; cross-cwd e2e with a UDF fixture.

**Why.** Code hash and rerun equivalence are only meaningful if generation is deterministic.
