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
    return " | ".join(parts)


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
