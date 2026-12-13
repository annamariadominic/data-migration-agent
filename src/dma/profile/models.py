"""What the profiler produces. The service re-exports these, so the UI and agent see them."""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True)


class ValueCount(_Model):
    value: Any  # a JSON scalar; long strings are cut short
    count: int


class PatternCount(_Model):
    pattern: str  # A upper-case letter, a lower-case letter, 9 digit; other characters kept
    count: int


class Embedded(_Model):
    """A string path whose values hold serialized objects or arrays."""

    format: Literal["json", "python_literal"]
    share: float  # of the non-null values, the share that parse as an object or array
    keys: tuple[str, ...]  # top-level keys seen in the parsed objects, sorted (capped)


class ScalarEncoding(_Model):
    """How a string path spells scalars (ADR-0025): shares of its non-null string values by
    class, and the counter-evidence that a numeric-looking string is an identifier or code.
    Evidence for a type, never proof: semantic role and these counters can overrule it."""

    boolean_literal: float  # True / False / true / false
    null_literal: float  # a bare None or null (a quoted 'none' is a value: `quoted`)
    empty: float  # empty or whitespace only
    quoted: float  # a whole Python or JSON string literal: u'x', 'x', "x"
    integer: float  # digits, optionally signed
    decimal: float  # a plain decimal or exponent number
    leading_zero: float  # of the integer-looking values, those with a leading 0 (2+ digits)
    fixed_width: int | None  # the one length 95%+ of the non-empty values have, if any
    beyond_exact: bool  # an integer-looking value past 2^53 (not exact as a double)
    mixed_quoting: bool  # a value appears both quoted and bare

    @property
    def encoded(self) -> float:
        """The share spelled as a literal or number rather than plain text."""
        return self.boolean_literal + self.null_literal + self.quoted + self.integer + self.decimal


class PathProfile(_Model):
    path: str  # display form of the shared path notation (ADR-0007)
    type: str  # the contract's Spark simple type
    all_null: bool  # from the contract: no value anywhere in the batch
    count: int  # values at the path: one per record, or one per element of a non-null array
    null_count: int
    null_rate: float
    distinct_count: int | None  # None for struct and array paths
    top_values: tuple[ValueCount, ...]
    patterns: tuple[PatternCount, ...]  # string values only
    embedded: Embedded | None
    element_paths: tuple[str, ...]  # array paths: what one element holds
    scalar_encoding: ScalarEncoding | None = None  # string paths (profiler v2 on)


class CandidateKey(_Model):
    """A path whose values are present and unique on every row of one row level."""

    row_level: str  # `root` (one row per record), or the element path an explode would give
    path: str


class SampleProfile(_Model):
    record_count: int
    paths: tuple[PathProfile, ...]
    candidate_keys: tuple[CandidateKey, ...]

    def summary(self) -> str:
        """One line per path for LLM prompts: type, null rate, distinct count, top 5 values,
        patterns, embedded flag and, for arrays, element paths."""
        return "\n".join(self.lines())

    def lines(self) -> list[str]:
        """The summary's lines, one per path in `paths` order."""
        return [_summary_line(p) for p in self.paths]


class Profile(SampleProfile):
    """A batch's profile, cached in the migration's `profiles/<profile_id>.json`."""

    profile_id: str
    batch_id: str
    profiler_version: str
    sample_size: int  # configured design-sample size; record_count is what the batch gave
    seed: int
    top_k: int
    schema_fingerprint: str


def _summary_line(p: PathProfile) -> str:
    parts = [f"{_one_line(p.path)}: {p.type}", f"nulls {_percent(p.null_rate)}"]
    if p.all_null:
        parts.append("all_null")
    if p.distinct_count is not None:
        parts.append(f"distinct {p.distinct_count}")
    if p.top_values:
        shown = ", ".join(f"{_short(v.value)} ({v.count})" for v in p.top_values[:5])
        parts.append(f"top {shown}")
    if p.patterns:
        parts.append("patterns " + ", ".join(_short(x.pattern) for x in p.patterns[:5]))
    if p.embedded is not None:
        shown_keys = ", ".join(_one_line(k) for k in p.embedded.keys[:10])
        keys = f" keys {shown_keys}" if shown_keys else ""
        parts.append(f"embedded {p.embedded.format} ({p.embedded.share:.0%}){keys}")
    if p.element_paths:
        parts.append("elements " + ", ".join(_one_line(e) for e in p.element_paths))
    if p.scalar_encoding is not None and p.scalar_encoding.encoded >= ENCODING_SHOWN_MIN:
        parts.append(_encoding_text(p.scalar_encoding))
    return " | ".join(parts)


ENCODING_SHOWN_MIN = 0.5
"""A path's scalar encoding is shown once literals and numbers are half its values."""


def _encoding_text(e: ScalarEncoding) -> str:
    classes = [
        ("boolean", e.boolean_literal),
        ("null-literal", e.null_literal),
        ("quoted", e.quoted),
        ("integer", e.integer),
        ("decimal", e.decimal),
        ("empty", e.empty),
    ]
    shown = [f"{name} {_percent(share)}" for name, share in classes if share > 0]
    if e.integer and e.leading_zero:
        shown.append(f"leading zeros {_percent(e.leading_zero)}")
    if e.fixed_width is not None:
        shown.append(f"fixed width {e.fixed_width}")
    if e.beyond_exact:
        shown.append("beyond exact range")
    if e.mixed_quoting:
        shown.append("mixed quoting")
    return "encodes " + ", ".join(shown)


def _percent(rate: float) -> str:
    """Whole percent, except that a rate strictly between 0 and 1 never shows as 0% or 100%."""
    if rate in (0.0, 1.0) or 0.01 <= rate <= 0.99:
        return f"{rate:.0%}"
    if 0 < rate < 0.001:
        return "<0.1%"
    if 0.999 < rate < 1:
        return ">99.9%"
    return f"{rate:.1%}"


def _one_line(text: str) -> str:
    """Source keys may hold control characters; escape them so one path stays one line."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in text)


def _short(value: Any, limit: int = 40) -> str:
    text = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else repr(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"
