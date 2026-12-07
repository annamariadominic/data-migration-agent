# 0007. One path notation and fingerprint everywhere

Accepted · 2026-12-07

**Decision.** Paths are segment lists; display form is dotted with backtick quoting; `x[]` for elements, `@elem` for the exploded element. Codegen indexes by segment. Fingerprint covers (path, Spark simple type) including element paths; all-null fields marked `all_null`. Embedded-string internals are not contract paths (limitation logged).

**Why.** Contract, profiler, spec and drift must agree on spelling or drift reports false changes.
