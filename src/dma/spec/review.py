"""The approvals log (ADR-0017): one entry per review action, appended to `approvals.jsonl`
as soon as it is taken. "Save review" commits the pending entries as one spec version whose
change log lists their ids; final approval is its own entry and makes the approved version."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field

from dma.spec.base import StrictModel
from dma.spec.names import MappingId

ReviewAction = Literal["approve", "reject", "approve_all_provisional", "final_approval"]
APPROVAL_ID = r"^a-\d{4,}$"


class ApprovalEntry(StrictModel):
    approval_id: str = Field(pattern=APPROVAL_ID)
    spec_version: int = Field(ge=1)
    """The spec version the action was taken on."""
    action: ReviewAction
    mapping_ids: tuple[MappingId, ...] = ()
    """The mappings it acts on; for approve-all-provisional, those provisionally accepted
    when it was taken. Empty for final approval."""
    who: str = Field(min_length=1)
    note: str | None = None
    at: datetime
