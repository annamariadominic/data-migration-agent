"""Quality rules the generated silver can enforce, and entity dependencies (issue #9).

The app-side half of `dma.runtime.quality`: which rule kinds run, which parameters each takes,
and the order entities build in. Row rules (`not_null`, `range`) judge one row; `unique` is a
table rule, judged after dedup, so it can warn or fail the table but not quarantine a row.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

from dma.spec.models import Entity, MigrationSpec, QualityRule
from dma.spec.operators import _NUMERIC

ROW_RULES = frozenset({"not_null", "range"})
TABLE_RULES = frozenset({"unique"})
SUPPORTED = ROW_RULES | TABLE_RULES
RANGE_BOUNDS = ("min", "max")


def rule_findings(spec: MigrationSpec) -> list[str]:
    """Every reason a rule of the spec cannot run; empty when all can."""
    columns = {f"{e.name}.{c.name}": c.type for e in spec.design.entities for c in e.columns}
    findings = []
    for rule in spec.rules:
        where = f"{rule.rule_id} ({rule.kind})"
        if rule.kind not in SUPPORTED:
            findings.append(f"{where}: only {', '.join(sorted(SUPPORTED))} rules run so far")
            continue
        if rule.target not in columns:
            findings.append(f"{where}: {rule.target} is not a column of the design")
            continue
        findings += [f"{where}: {f}" for f in _param_findings(rule, columns[rule.target])]
        if rule.kind == "not_null" and rule.allow_null:
            findings.append(f"{where}: a not_null rule that allows null can never fail")
        if rule.kind in TABLE_RULES and rule.severity == "quarantine":
            findings.append(
                f"{where}: unique is judged on the whole table, so it can warn or fail, "
                "not quarantine"
            )
    return findings


def _param_findings(rule: QualityRule, column_type: str) -> list[str]:
    params = rule.params
    if rule.kind != "range":
        return [f"takes no params, got {', '.join(sorted(params))}"] if params else []
    findings = []
    unknown = sorted(set(params) - set(RANGE_BOUNDS))
    if unknown:
        findings.append(f"range takes min and max, not {', '.join(unknown)}")
    bounds = [params.get(b) for b in RANGE_BOUNDS]
    if all(b is None for b in bounds):
        findings.append("range needs a min, a max or both")
    for name, bound in zip(RANGE_BOUNDS, bounds, strict=True):
        if bound is None:
            continue
        if isinstance(bound, bool) or not isinstance(bound, int | float):
            findings.append(f"range {name} must be a number")
        elif not _finite(bound):
            findings.append(f"range {name} must be finite")
    low, high = bounds
    if isinstance(low, int | float) and isinstance(high, int | float) and low > high:
        findings.append("range min is above its max")
    if not _NUMERIC.fullmatch(column_type):
        findings.append(f"range needs a numeric column; {rule.target} is {column_type}")
    return findings


def foreign_key_findings(entities: Sequence[Entity]) -> list[str]:
    """Each foreign key must name a known entity and existing columns on both sides, and
    entities may not depend on each other in a cycle."""
    by_name = {e.name: e for e in entities}
    findings = []
    for entity in entities:
        own = {c.name for c in entity.columns}
        for fk in entity.foreign_keys:
            where = f"entity {entity.name}: foreign key {fk.name}"
            parent = by_name.get(fk.ref_entity)
            if parent is None:
                findings.append(f"{where} refers to {fk.ref_entity}, which is not an entity")
                continue
            if parent is entity:
                findings.append(f"{where} refers to its own entity")
                continue
            for column in fk.columns:
                if column not in own:
                    findings.append(f"{where}: {column} is not one of its columns")
            theirs = {c.name for c in parent.columns}
            for column in fk.ref_columns:
                if column not in theirs:
                    findings.append(f"{where}: {fk.ref_entity}.{column} does not exist")
    if not findings and build_order(entities) is None:
        findings.append("entities' foreign keys form a cycle")
    return findings


def parents(entity: Entity) -> tuple[str, ...]:
    return tuple(sorted({fk.ref_entity for fk in entity.foreign_keys}))


def build_order(entities: Sequence[Entity]) -> list[str] | None:
    """Entity names, parents before children and otherwise by name; None for a cycle."""
    waiting = {e.name: set(parents(e)) for e in entities}
    order: list[str] = []
    while waiting:
        ready = sorted(n for n, deps in waiting.items() if deps <= set(order))
        if not ready:
            return None
        order.append(ready[0])
        del waiting[ready[0]]
    return order


def _finite(bound: int | float) -> bool:
    """A JSON int may be too large for a float; such a bound is not finite either."""
    try:
        return math.isfinite(bound)
    except OverflowError:
        return False
