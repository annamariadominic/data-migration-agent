"""A design version: L2's silver design, frozen per `design_version` (ADR-0020, contract E).

Written once as `designs/v<NNN>.json` when the design passes the static validator, and never
changed. It holds the `TargetDesign` mappings and gold will target, the source dispositions of
every source leaf no column hints at, and how L2 produced it: the objective and batch it was
designed from, live or replayed, and the static findings each repair fixed.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Literal

from pydantic import Field

from dma.spec.base import StrictModel
from dma.spec.models import SourceDisposition, TargetDesign


class DesignAttempt(StrictModel):
    """One L2 answer and what the static validator found in it; empty findings mean it
    passed."""

    cache_key: str | None = None
    """None when the answer did not match the output schema, so nothing was cached."""
    source: Literal["live", "replayed"] | None = None
    findings: tuple[str, ...] = ()


class DesignGeneration(StrictModel):
    """How a design version was produced: the L2 calls behind it, in order."""

    stage: Literal["L2"] = "L2"
    prompt: str  # name/vN
    batch_id: str
    profile_id: str
    attempts: tuple[DesignAttempt, ...] = Field(min_length=1)

    @property
    def source(self) -> Literal["live", "replayed"] | None:
        """The source of the last answer: the one kept, for a frozen design."""
        return self.attempts[-1].source

    @property
    def repairs(self) -> int:
        return len(self.attempts) - 1


class DesignVersion(StrictModel):
    model_version: Literal[1] = 1
    design_version: int = Field(ge=1)
    parent_version: int | None = Field(default=None, ge=1)
    objective_ref: int = Field(ge=1)
    """The confirmed objective version the design serves."""
    schema_fingerprint: str
    """The fingerprint of the source contract the design was checked against."""
    design: TargetDesign
    source_dispositions: tuple[SourceDisposition, ...] = ()
    generation: DesignGeneration
    created_at: datetime

    @classmethod
    def from_json(cls, text: str | bytes) -> DesignVersion:
        return cls.model_validate_json(text)

    def to_json(self) -> str:
        data = self.model_dump(mode="json", by_alias=True)
        return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
