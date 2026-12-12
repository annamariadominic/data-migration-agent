"""Quality rules the generated silver can enforce, and entity dependencies (issue #9).

The app-side half of `dma.runtime.quality`: which rule kinds run, which parameters each takes,
and the order entities build in. Row rules (`not_null`, `range`, `accepted_values`, `regex`)
judge one row; `unique` is a table rule, judged after dedup, so it can warn or fail the table
but not quarantine a row.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence

from dma.spec.models import Entity, MigrationSpec, QualityRule, RootRowSource
from dma.spec.operators import _NUMERIC, compile_pattern

ROW_RULES = frozenset({"not_null", "range", "accepted_values", "regex"})
TABLE_RULES = frozenset({"unique"})
SUPPORTED = ROW_RULES | TABLE_RULES
RANGE_BOUNDS = ("min", "max")
MAX_ACCEPTED_VALUES = 50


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
    if rule.kind == "accepted_values":
        return _accepted_values_findings(params, column_type)
    if rule.kind == "regex":
        return _regex_findings(params, column_type)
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


def _accepted_values_findings(params: dict, column_type: str) -> list[str]:
    findings = []
    unknown = sorted(set(params) - {"values"})
    if unknown:
        findings.append(f"accepted_values takes values, not {', '.join(unknown)}")
    values = params.get("values")
    if not isinstance(values, list) or not values:
        return [*findings, "accepted_values needs a non-empty list of values"]
    if len(values) > MAX_ACCEPTED_VALUES:
        findings.append(f"accepted_values takes at most {MAX_ACCEPTED_VALUES} values")
    if column_type == "string":
        fits, what = all(isinstance(v, str) for v in values), "strings"
    elif column_type == "boolean":
        fits, what = all(isinstance(v, bool) for v in values), "true or false"
    elif _NUMERIC.fullmatch(column_type):
        fits = all(isinstance(v, int | float) and not isinstance(v, bool) for v in values)
        fits = fits and all(_finite(v) for v in values)
        what = "finite numbers"
    else:
        return [
            *findings,
            f"accepted_values needs a string, number or boolean column, not {column_type}",
        ]
    if not fits:
        findings.append(f"accepted_values for a {column_type} column must be {what}")
    return findings


def _regex_findings(params: dict, column_type: str) -> list[str]:
    findings = []
    unknown = sorted(set(params) - {"pattern"})
    if unknown:
        findings.append(f"regex takes pattern, not {', '.join(unknown)}")
    pattern = params.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        findings.append("regex needs a pattern")
    else:
        try:
            compile_pattern(pattern)
        except re.error as exc:
            findings.append(f"regex pattern does not compile: {exc}")
    if column_type != "string":
        findings.append(f"regex needs a string column, not {column_type}")
    return findings


def foreign_key_findings(entities: Sequence[Entity]) -> list[str]:
    """Each foreign key must name a known entity and existing columns on both sides, entities
    may not depend on each other in a cycle, and an exploded entity's foreign keys must lead
    to exactly one root entity, its owner (ADR-0022)."""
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
    if not findings:
        for entity in entities:
            if isinstance(entity.row_source, RootRowSource) or not entity.foreign_keys:
                continue  # an exploded entity with no foreign key is the design check's finding
            roots = _reachable_roots(entity, entities)
            if len(roots) != 1:
                findings.append(_ownership_finding(entity, roots))
    return findings


def parents(entity: Entity) -> tuple[str, ...]:
    return tuple(sorted({fk.ref_entity for fk in entity.foreign_keys}))


def owner(entity: Entity, entities: Sequence[Entity]) -> str | None:
    """The root entity whose row in a record decides an exploded entity's rows from it
    (ADR-0022), or None for a root entity.

    Nested explodes are refused, so an exploded row belongs to one record, and every root
    entity has one row per record. A design must give an exploded entity a foreign key to the
    entity it belongs to (`design_checks`), so when its foreign keys lead to exactly one root,
    directly or through exploded entities, that root is its owner. Foreign keys that lead to
    two roots do not say which one the record is an occurrence of: an order's items that also
    reference its customer belong to the order, and the customer's dedup only says the
    customer repeats. Such a design is refused (`foreign_key_findings`); this raises.

    A root-to-root foreign key is never followed, and an exploded parent's own disposition
    (its dedup of a shared value, say) never propagates: only the owner's does."""
    if isinstance(entity.row_source, RootRowSource):
        return None
    roots = _reachable_roots(entity, entities)
    if len(roots) != 1:
        raise ValueError(_ownership_finding(entity, roots))
    return roots[0]


def _reachable_roots(entity: Entity, entities: Sequence[Entity]) -> tuple[str, ...]:
    by_name = {e.name: e for e in entities}
    found: set[str] = set()
    seen: set[str] = set()
    waiting = list(parents(entity))
    while waiting:
        name = waiting.pop()
        if name in seen or name not in by_name:
            continue
        seen.add(name)
        if isinstance(by_name[name].row_source, RootRowSource):
            found.add(name)  # a root's own foreign keys are not followed
        else:
            waiting.extend(parents(by_name[name]))
    return tuple(sorted(found))


def _ownership_finding(entity: Entity, roots: Sequence[str]) -> str:
    reached = (
        f"more than one root entity ({', '.join(roots)}), so the record occurrence it belongs "
        "to is ambiguous"
        if roots
        else "no root entity, so no record occurrence owns it"
    )
    return (
        f"entity {entity.name}: its foreign keys reach {reached}; an exploded entity's foreign "
        "keys must lead to exactly one root entity, directly or through exploded entities "
        "(ADR-0022)"
    )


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
