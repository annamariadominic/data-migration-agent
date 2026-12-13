"""`representation_fit`: does a column's type fit what its source values encode (ADR-0025)?

A deterministic design check from the frozen design and its own profile: no Spark, no LLM.
The profile's scalar encoding is evidence, never proof, so the column's semantic role and the
counter-evidence that numeric-looking strings are identifiers (leading zeros, a fixed width
with many distinct values, digits beyond exact range) decide how much it says:

- a `string` column over boolean literals fails ("declare boolean"), advisory for a name or
  free text;
- a `string` column over numbers fails only for a measure or flag with no counter-evidence;
  it passes, with why, for identifiers, codes, addresses and names or when counter-evidence
  holds; otherwise it is advisory (shown, never blocking);
- a numeric column over strings with counter-evidence, or in an identifier, foreign key or
  code role, fails ("keep string"): the reverse rule that protects zero-padded codes,
  barcodes and classification codes;
- a `string` column that alone reads an embedded object keeps it opaque and fails: one column
  per meaningful key, or a disposition, represents it;
- a path with fewer than `representation_min_values` values is not assessed.

Only bare null literals count as sentinels; empty strings are values.
"""

from __future__ import annotations

from collections import Counter

from dma.config import DesignChecks
from dma.profile.models import PathProfile, Profile, ScalarEncoding
from dma.spec.design import CheckStatus, DesignCheck
from dma.spec.models import Column, Entity, ExplodeRowSource, TargetDesign
from dma.spec.paths import from_record_root

CHECK = "representation_fit"
NUMERIC_PREFIXES = ("int", "bigint", "double", "float", "decimal", "smallint", "tinyint")
TEXT_ROLES = frozenset({"name", "text"})
STRING_ROLES = frozenset({"identifier", "foreign_key", "code", "address", "name"})
TYPED_ROLES = frozenset({"measure", "flag"})
IDENTIFIER_ROLES = frozenset({"identifier", "foreign_key", "code"})
"""A numeric column over a string path in one of these roles fails the reverse rule even
without statistical counter-evidence: the role says the spelling is the value."""
HIGH_CARDINALITY = 0.5
"""A fixed-width path whose distinct values are at least this share of its values reads as an
identifier (barcodes, account numbers), not a small numeric scale."""


def representation_fit(
    design: TargetDesign, profile: Profile, thresholds: DesignChecks
) -> tuple[DesignCheck, ...]:
    """One check per column with a source hint, in design order."""
    paths = {p.path: p for p in profile.paths}
    readers = _readers(design)
    checks: list[DesignCheck] = []
    for entity in design.entities:
        for column in entity.columns:
            if not column.source_hints:
                continue
            check = _column(entity, column, paths, readers, thresholds)
            if check is not None:
                checks.append(check)
    return tuple(checks)


def _readers(design: TargetDesign) -> Counter[str]:
    """How many columns hint at each record-root path."""
    counts: Counter[str] = Counter()
    for entity in design.entities:
        for column in entity.columns:
            for hint in column.source_hints:
                counts[str(from_record_root(hint, _explode(entity)))] += 1
    return counts


def _explode(entity: Entity):  # noqa: ANN202 - SpecPath | None
    source = entity.row_source
    return source.path if isinstance(source, ExplodeRowSource) else None


def _column(
    entity: Entity,
    column: Column,
    paths: dict[str, PathProfile],
    readers: Counter[str],
    thresholds: DesignChecks,
) -> DesignCheck | None:
    hint = str(from_record_root(column.source_hints[0], _explode(entity)))
    target = f"{column.name} <- {hint}"
    profiled = paths.get(hint)
    if profiled is None or profiled.type in ("struct", "array"):
        return None  # a container, or a path the profile does not show: nothing to say

    def check(status: CheckStatus, detail: str) -> DesignCheck:
        return DesignCheck(
            entity=entity.name, check=CHECK, target=target, status=status, detail=detail
        )

    values = profiled.count - profiled.null_count
    if values < thresholds.representation_min_values:
        return check(
            "not_assessed",
            f"{target}: {values} values in the sample, fewer than "
            f"{thresholds.representation_min_values}: too sparse to say what it encodes",
        )
    kind = column.type
    numeric = kind.startswith(NUMERIC_PREFIXES)
    if profiled.type != "string":
        return check("passed", f"{target}: the source is typed {profiled.type}")
    embedded = profiled.embedded
    if embedded is not None and embedded.keys and kind == "string":
        if len(column.source_hints) == 1 and readers[hint] == 1:
            return check(
                "failed",
                f"{target}: an embedded {embedded.format} object (keys "
                f"{', '.join(embedded.keys[:8])}) kept whole as one string; give one column "
                "per key that carries meaning, or a disposition naming its ground",
            )
        return check("passed", f"{target}: one of {readers[hint]} columns reading its keys")
    encoding = profiled.scalar_encoding
    if encoding is None:
        return check("passed", f"{target}: plain text")
    role = column.semantic_role
    counter = _counter_evidence(encoding, profiled, values)
    minimum = thresholds.encoded_scalar_min
    if numeric:
        if counter:
            return check(
                "failed",
                f"{target}: declared {kind}, but the values look like an identifier or code "
                f"({counter}); a number would lose that: keep string",
            )
        if role in IDENTIFIER_ROLES:
            return check(
                "failed",
                f"{target}: declared {kind} for a {role} held as text; identifiers and codes "
                "keep their spelling: keep string",
            )
        return check("passed", f"{target}: numbers with no identifier evidence")
    if kind != "string":
        return check("passed", f"{target}: declared {kind}")
    booleans = encoding.boolean_literal + encoding.null_literal
    if encoding.boolean_literal > 0 and booleans >= minimum:
        detail = (
            f"{target}: {_pct(booleans)} of the values are boolean or null literals; "
            "declare boolean"
        )
        if role in TEXT_ROLES:
            return check("advisory", detail + f" (advisory: its role is {role})")
        return check("failed", detail)
    numbers = encoding.integer + encoding.decimal + encoding.null_literal
    if encoding.integer + encoding.decimal > 0 and numbers >= minimum:
        shown = f"{_pct(numbers)} of the values are numbers or null literals"
        if role in STRING_ROLES:
            return check("passed", f"{target}: {shown}, kept string as its role is {role}")
        if counter:
            return check("passed", f"{target}: {shown}, kept string: {counter}")
        if role in TYPED_ROLES:
            return check(
                "failed",
                f"{target}: {shown}, with no identifier evidence, for a {role}; "
                "declare a numeric type (or boolean for a 0/1 flag)",
            )
        return check(
            "advisory",
            f"{target}: {shown}; a numeric type may fit, unless it is an identifier or code "
            f"(role {role or 'not given'})",
        )
    return check("passed", f"{target}: string values")


def _counter_evidence(encoding: ScalarEncoding, profiled: PathProfile, values: int) -> str:
    """Why numeric-looking strings may be identifiers, or "" when nothing says so."""
    found = []
    if encoding.leading_zero > 0:
        found.append(f"leading zeros on {_pct(encoding.leading_zero)}")
    if encoding.beyond_exact:
        found.append("digits beyond exact range")
    distinct = profiled.distinct_count or 0
    integers_only = encoding.integer > 0 and encoding.decimal == 0
    if (
        integers_only
        and encoding.fixed_width is not None
        and values
        and distinct / values >= HIGH_CARDINALITY
    ):
        found.append(f"fixed width {encoding.fixed_width} with many distinct values")
    return ", ".join(found)


def _pct(share: float) -> str:
    return f"{share:.0%}"
