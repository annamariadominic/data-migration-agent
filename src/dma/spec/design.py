"""A design version: L2's silver design, frozen per `design_version` (ADR-0020, contract E).

Written once as `designs/v<NNN>.json` when the design passes the static validator, and never
changed. It holds the `TargetDesign` mappings and gold will target, the source dispositions of
every source leaf no column hints at, and how L2 produced it: the objective and batch it was
designed from, live or replayed, and the static findings each repair fixed.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Literal, Self

from pydantic import Field, model_validator

from dma.spec.base import StrictModel
from dma.spec.gold import GoldTable, RejectedGold, UnansweredQuestion
from dma.spec.models import SourceDisposition, TargetDesign


class DesignAttempt(StrictModel):
    """One L2 answer and what the static validator found in it; empty findings mean it
    passed."""

    cache_key: str | None = None
    """None when the answer did not match the output schema, so nothing was cached."""
    source: Literal["live", "replayed"] | None = None
    findings: tuple[str, ...] = ()


class DesignGeneration(StrictModel):
    """How a design version was produced: the L2 calls behind it, in order. A `reference`
    design was given, not designed (fixed-target evaluation): its one attempt made no call."""

    stage: Literal["L2", "reference"] = "L2"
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
    revises: int | None = Field(default=None, ge=1)
    """For a scoped re-run: the design version whose failed data checks it answers."""
    revision_findings: tuple[str, ...] = ()
    """The data-check findings the re-run was given."""
    created_at: datetime

    @classmethod
    def from_json(cls, text: str | bytes) -> DesignVersion:
        return cls.model_validate_json(text)

    def to_json(self) -> str:
        data = self.model_dump(mode="json", by_alias=True)
        return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


# --- Design data checks (contract E, ADR-0020) ------------------------------------------------

CheckKind = Literal[
    "row_source_complete",
    "primary_key_unique",
    "foreign_key_containment",
    "type_consistent",
    "representation_fit",
]
CheckStatus = Literal["passed", "failed", "advisory", "not_assessed"]
"""`advisory` (ADR-0025): assessed, worth a look, never blocking: a numeric-looking string
column whose role says neither measure nor identifier."""
Coverage = Literal["complete", "partial", "none"]


class DesignCheck(StrictModel):
    """One data check of one entity on the validation sample."""

    entity: str
    check: CheckKind
    target: str
    """The key columns, the foreign key's name, or `column <- hint`."""
    status: CheckStatus
    measured: float | None = None
    """The share the threshold applies to; None when not assessed."""
    threshold: float | None = None
    detail: str

    @property
    def finding(self) -> str:
        return f"entity {self.entity}: {self.detail}"


class ValidationProvenance(StrictModel):
    """What the validation sample was drawn from, so the same checks can be reproduced: the
    frozen design's profile, its seed and design-sample size (never the current config), the
    edge-case cap, a digest of the exact records measured, and the thresholds applied."""

    profile_id: str
    seed: int
    design_sample_size: int
    max_edge_cases: int
    schema_fingerprint: str
    sample_sha256: str
    """SHA-256 of the validation sample's raw records, newline-joined in batch order."""
    thresholds: dict[str, float]


class DesignCheckReport(StrictModel):
    """`designs/v<NNN>.checks.json`: the data checks of a frozen design version, written once.
    `failed` when any check failed; not-assessed checks never fail a design.

    `coverage` says how much of that verdict was measured: `complete` when every check was
    assessed, `partial` when some were not, `none` when none was. A `passed` design with
    coverage `none` was not shown to be right, only not shown to be wrong."""

    model_version: Literal[1] = 1
    design_version: int = Field(ge=1)
    batch_id: str
    sample_records: int
    edge_cases: int
    provenance: ValidationProvenance
    status: Literal["passed", "failed"]
    coverage: Coverage
    checks: tuple[DesignCheck, ...]
    created_at: datetime

    @property
    def failures(self) -> tuple[DesignCheck, ...]:
        return tuple(c for c in self.checks if c.status == "failed")

    @property
    def not_assessed(self) -> tuple[DesignCheck, ...]:
        return tuple(c for c in self.checks if c.status == "not_assessed")

    @property
    def advisories(self) -> tuple[DesignCheck, ...]:
        return tuple(c for c in self.checks if c.status == "advisory")

    @property
    def assessed(self) -> int:
        return len(self.checks) - len(self.not_assessed)

    @property
    def summary(self) -> str:
        """`passed`, `failed (2 of 17 failed)`, `passed (12 of 17 assessed)` or
        `passed, but no check could be assessed`: never a bare pass over unmeasured checks."""
        total = len(self.checks)
        if self.status == "failed":
            text = f"failed ({len(self.failures)} of {total} failed"
            return text + (f"; {self.assessed} assessed)" if self.coverage != "complete" else ")")
        if self.coverage == "none":
            return "passed, but no check could be assessed"
        if self.coverage == "partial":
            return f"passed ({self.assessed} of {total} assessed)"
        return "passed"

    def to_json(self) -> str:
        data = self.model_dump(mode="json")
        return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


class AcceptRaw(StrictModel):
    """One column accepted with its source representation, and why."""

    entity: str
    column: str
    reason: str = Field(min_length=1)


class DesignDecision(StrictModel):
    """`designs/v<NNN>.decision.json`: what the user chose after the design's data checks
    failed, written once. `rerun` names the design version the scoped L2 call produced."""

    model_version: Literal[1] = 1
    design_version: int = Field(ge=1)
    action: Literal["rerun", "abandon", "override"]
    reason: str | None = None
    who: str
    decided_at: datetime
    rerun_design_version: int | None = Field(default=None, ge=1)
    accept_raw: tuple[AcceptRaw, ...] = ()
    """Columns a person accepted as they are, each with why (ADR-0025): honoured by the
    mapping's representation evidence and the deferred checks."""

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if self.action == "override" and not (self.reason or "").strip():
            raise ValueError("proceeding past failed data checks needs a reason")
        if self.accept_raw and self.action != "override":
            raise ValueError("only an override accepts columns as they are")
        if (self.action == "rerun") != (self.rerun_design_version is not None):
            raise ValueError("a rerun decision, and only one, names its new design version")
        return self

    def to_json(self) -> str:
        data = self.model_dump(mode="json")
        return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


# --- Gold design (L3, contract F, ADR-0020) ---------------------------------------------------


class GoldGeneration(StrictModel):
    """How L3 produced a gold design: its calls in order, each with the validator's findings
    for the tables of that answer."""

    stage: Literal["L3"] = "L3"
    prompt: str  # name/vN
    attempts: tuple[DesignAttempt, ...] = Field(min_length=1)


class GoldDesign(StrictModel):
    """`designs/v<NNN>.gold.json`: L3's gold tables for a ready design version, written once.

    `gold` holds the tables that passed the gold validator; a table still failing it after two
    repairs is in `rejected_gold` with its findings, and silver goes on without it. Every
    confirmed question no gold table cites is in `unanswered_questions`."""

    model_version: Literal[1] = 1
    design_version: int = Field(ge=1)
    objective_ref: int = Field(ge=1)
    gold: tuple[GoldTable, ...] = ()
    rejected_gold: tuple[RejectedGold, ...] = ()
    unanswered_questions: tuple[UnansweredQuestion, ...] = ()
    join_basis: dict[str, str] = {}
    """The entities a join could reach, each with why its key is unique: measured unique on
    the validation sample, or unique only after its dedup policy keeps one row per key. The
    generated join row-count rule still guards every run."""
    generation: GoldGeneration
    created_at: datetime

    @model_validator(mode="after")
    def _kept_names_are_unique(self) -> Self:
        names = [t.name for t in self.gold]
        repeated = sorted({n for n in names if names.count(n) > 1})
        if repeated:
            raise ValueError(f"gold table names repeat: {', '.join(repeated)}")
        return self

    @classmethod
    def from_json(cls, text: str | bytes) -> GoldDesign:
        return cls.model_validate_json(text)

    def to_json(self) -> str:
        data = self.model_dump(mode="json", by_alias=True)
        return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


class DeferredCheck(StrictModel):
    """A design check the data checks left to mapping time (ADR-0025): the type of a column
    hinted at an embedded string is only known once a chain parses it. `resolved` only when a
    parse_embedded chain measurably parsed it; an identity or pass-through chain never
    resolves one, however cleanly it runs. `open` until evidence exists; `unresolved` with
    why. `acknowledged` names who or what accepted an unresolved one: the design decision's
    accept_raw, accept_representation, or a rejection of the mapping."""

    entity: str
    check: CheckKind
    target: str
    column: str
    """`entity.column`."""
    stage: Literal["mapping"] = "mapping"
    status: Literal["open", "resolved", "unresolved"]
    detail: str
    mapping_id: str | None = None
    acknowledged: str | None = None
