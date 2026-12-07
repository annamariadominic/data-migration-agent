# 0011. GoldTable model with qualified column refs

Accepted · 2026-12-07

**Decision.** Source entity, optional single many-to-one `join`, ANDed filters, `group_by` as grain (fail rule), measures with Spark null semantics. Reads only published loaded silver. Validator gates features not yet implemented; join row-count check generated as a fail rule.

**Why.** Keeps gold declarative, validatable and diffable within contract F.
