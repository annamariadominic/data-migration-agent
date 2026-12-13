"""The approvals log (ADR-0017): one entry per review action, appended to `approvals.jsonl`
as soon as it is taken. "Save review" commits the pending entries as one spec version whose
change log lists their ids; final approval is its own entry and makes the approved version."""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Self

from pydantic import Field, field_validator, model_validator

from dma.spec.base import StrictModel
from dma.spec.names import MappingId

ReviewAction = Literal[
    "approve", "reject", "approve_all_provisional", "accept_representation", "final_approval"
]
"""`accept_representation` (ADR-0025) approves mappings whose target quality is not clean,
with the reviewer's justification in `note`: an explicit acknowledgement, never a bulk one."""
APPROVAL_ID = r"^a-\d{4,}$"


class ApprovalEntry(StrictModel):
    approval_id: str = Field(pattern=APPROVAL_ID)
    spec_version: int = Field(ge=1)
    """The spec version the action was taken on."""
    action: ReviewAction
    mapping_ids: tuple[MappingId, ...] = ()
    """The mappings it acts on; for approve-all-provisional, those provisionally accepted
    when it was taken. Empty for final approval."""
    who: str
    note: str | None = None
    at: datetime

    @field_validator("who")
    @classmethod
    def _someone(cls, who: str) -> str:
        if not who.strip():
            raise ValueError("who must name the reviewer")
        return who.strip()

    @field_validator("at")
    @classmethod
    def _aware(cls, at: datetime) -> datetime:
        if at.tzinfo is None:
            raise ValueError("at needs a time zone")
        return at

    @model_validator(mode="after")
    def _mappings_fit_the_action(self) -> Self:
        if self.action == "final_approval":
            if self.mapping_ids:
                raise ValueError("a final approval names no mapping")
            return self
        if not self.mapping_ids:
            raise ValueError(f"{self.action} needs at least one mapping")
        if self.action == "accept_representation" and not (self.note or "").strip():
            raise ValueError("accepting target-quality findings needs a justification")
        if len(set(self.mapping_ids)) != len(self.mapping_ids):
            raise ValueError(f"{self.action} names a mapping more than once")
        return self
