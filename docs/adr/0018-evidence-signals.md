# 0018. Operational definitions for the five evidence signals

Accepted · 2026-12-07

**Decision.** Expected-domain facets; value signature on >= 30 transformed outputs (0.98 / 0.80 thresholds); competing candidates by stats pre-filter + sample execution, plausible if value-consistent and (name overlap, L4 alternative, or chosen path itself opaque), cap 30; transform success bands 0.98 / 0.90; 20 seeded L5 pairs without rationale. Thresholds are labelled config constants.

**Why.** T21 must be testable; opaque names must not earn "no competitors" for free.

**Refinements (#21).** The domain is stored both in words and as facets, which L2 declares from prompt `design/v3`. Cardinality is scored as a share like the other facets: `unique` is distinct over outputs; `low` is the share covered by the most frequent values, at most 50 and at most 10% of the outputs (so a small sample never covers itself); `high` is distinct over outputs relative to 0.5, capped at 1. A candidate's name overlap ignores the entity's own name tokens, which every column of it shares. A verdict stores its cache key but not whether it was replayed (the call log has that), so a replayed spec is byte-identical.
