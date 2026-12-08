"""Building blocks shared by every spec model."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

Scalar = str | int | float | bool
"""A literal value in a spec: an operator argument or a gold filter value."""


class StrictModel(BaseModel):
    """Immutable, and refuses unknown keys, so a typo never passes silently."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, populate_by_name=True, allow_inf_nan=False
    )
