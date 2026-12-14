"""What the Source & Profile page shows of scalar encoding (ADR-0025) and of the design.

A string path's scalar encoding is a set of shares of its non-null values. Shown as counts,
each share times the non-null values is the number of values observed in that class (the
profiler counted them; the share is that count over the non-null values, so the product
recovers it up to rounding).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from dma.service.models import PathProfile, ScalarEncoding
from dma.spec.models import TargetDesign

CLASSES: tuple[tuple[str, str], ...] = (
    ("boolean_literal", "boolean literal"),
    ("null_literal", "null literal"),
    ("quoted", "quoted literal"),
    ("integer", "integer"),
    ("decimal", "decimal"),
    ("empty", "empty"),
)


def non_null(p: PathProfile) -> int:
    return max(p.count - p.null_count, 0)


def dominant(encoding: ScalarEncoding) -> str:
    """The class most values are spelled in, or plain text when none is the majority."""
    shares = {label: getattr(encoding, name) for name, label in CLASSES}
    plain = 1.0 - sum(shares.values())
    label, share = max(shares.items(), key=lambda kv: kv[1])
    return label if share > plain else "plain text"


def flags(encoding: ScalarEncoding) -> list[str]:
    """Counter-evidence that numbers are identifiers or codes, and mixed spelling."""
    out = []
    if encoding.leading_zero:
        out.append(f"leading zeros on {encoding.leading_zero:.0%} of integers")
    if encoding.fixed_width is not None:
        out.append(f"fixed width {encoding.fixed_width}")
    if encoding.beyond_exact:
        out.append("integers past 2^53")
    if encoding.mixed_quoting:
        out.append("quoted and bare")
    return out


def encoding_rows(paths: Iterable[PathProfile], *, counts: bool) -> list[dict[str, Any]]:
    """One row per string path spelling anything as a literal or number, most encoded first."""
    rows = []
    for p in paths:
        e = p.scalar_encoding
        if e is None or not (e.encoded or e.empty or flags(e)):
            continue
        n = non_null(p)
        row: dict[str, Any] = {"path": p.path, "non-null values": n, "spelled as": dominant(e)}
        for name, label in CLASSES:
            share = getattr(e, name)
            row[label] = round(share * n) if counts else share
        row["encoded"] = round(e.encoded * n) if counts else e.encoded
        row["signals"] = ", ".join(flags(e))
        rows.append(row)
    return sorted(rows, key=lambda r: (-r["encoded"], r["path"]))


def design_links(design: TargetDesign) -> dict[str, list[str]]:
    """Source path -> the design columns that name it as a source hint, `entity.column (type)`."""
    links: dict[str, list[str]] = {}
    for entity in design.entities:
        for column in entity.columns:
            for hint in column.source_hints:
                links.setdefault(str(hint), []).append(
                    f"{entity.name}.{column.name} ({column.type})"
                )
    return links
