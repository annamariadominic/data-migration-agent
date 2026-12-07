# 0005. Reader writes Parquet landing; bronze persists raw + metadata only

Accepted · 2026-12-07

**Decision.** The vendored reader runs at batch registration and as bronze's fallback, writing `_source_file, _source_position, _src_ordinal, _ingest_id, _raw, _record_hash, _parse_error`. `json.loads` is the sole authority for `_parse_error`. Bronze never persists a parsed struct; silver parses `_raw` with `from_json` against the run's parse schema and caches it once per run.

**Why.** Delta rejects case-only and some special-character column names found in real JSON.
