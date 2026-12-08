"""Building blocks shared by every spec model."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

Scalar = str | int | float | bool
"""A literal value in a spec: an operator argument or a gold filter value."""


class StrictModel(BaseModel):
    """Refuses unknown keys, so a typo never passes silently, and non-finite floats, which JSON
    cannot hold. Fields cannot be reassigned, and collections are tuples; the free-form
    `dict[str, JsonValue]` fields (`Mapping.evidence`, `QualityRule.params`) stay mutable dicts,
    so treat them as read-only."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, populate_by_name=True, allow_inf_nan=False
    )
