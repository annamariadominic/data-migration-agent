# 0008. Typed operator union, app-side registry, explicit final cast

Accepted · 2026-12-07

**Decision.** Spec ops are a discriminated union on `op`; type rules, lossy and intentional-null flags live in an app registry; `ops.py` stays pure PySpark with a parity test. Chain input is `source_paths[0]` (multi-input ops take all); final type must equal the target type. `get_field` added to T17.

**Why.** Validity checks and the L4 catalogue need type metadata the vendored runtime must not carry.
