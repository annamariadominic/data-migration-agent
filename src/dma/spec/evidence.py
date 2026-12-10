"""What sample execution and the L5 verifier found about one mapping (T20, ADR-0018).

Five signals feed the evidence score. Each is stored as `{state, level, points, detail}`:
`state` is positive, partial, negative or not assessed; `level` is the signal's own word for
it (`agree`, `consistent`, `one`, `high`, `strong`, ...); a signal that was not assessed earns
no points and says why in `detail`, so missing evidence is never read as good news.

Next to the signals the evidence keeps what they were computed from: the sample counts, the
facet scores of the value signature, the competing candidates that were executed, the
verifier's answer and the before-and-after pairs it was shown.
"""

from __future__ import annotations

from typing import Literal, Self

from pydantic import Field, JsonValue, model_validator

from dma.spec.base import StrictModel
from dma.spec.operators import OperatorCall
from dma.spec.paths import SpecPath

SignalName = Literal["verifier", "signature", "competitors", "proposer", "transform"]
SIGNALS: tuple[SignalName, ...] = ("verifier", "signature", "competitors", "proposer", "transform")
SignalState = Literal["positive", "partial", "negative", "not_assessed"]


class Signal(StrictModel):
    state: SignalState
    level: str | None = None
    """The signal's own word for its state (`agree`, `partly`, `several`, `medium`, `poor`)."""
    points: int = Field(ge=0)
    detail: str

    @model_validator(mode="after")
    def _not_assessed_earns_nothing(self) -> Self:
        if self.state == "not_assessed" and self.points:
            raise ValueError("a signal that was not assessed earns no points")
        return self


class Signals(StrictModel):
    verifier: Signal
    signature: Signal
    competitors: Signal
    proposer: Signal
    transform: Signal

    def items(self) -> tuple[tuple[SignalName, Signal], ...]:
        return tuple((name, getattr(self, name)) for name in SIGNALS)


class SampleStats(StrictModel):
    """The mapping run on the validation sample, counted on the entity's rows."""

    rows: int = Field(ge=0)
    non_null_inputs: int = Field(ge=0)
    """Rows whose first source path holds a value."""
    failed: int = Field(ge=0)
    """Of those, rows where a step that should not give null gave null (a failed step)."""
    non_null_outputs: int = Field(ge=0)
    nulls_introduced: int = Field(ge=0)
    """Rows with a non-null input and a null output, failed or on purpose."""


class SamplePair(StrictModel):
    """One before-and-after pair shown to the verifier: the source values (one per source
    path) and the column value, how many sample rows gave it, and why it was chosen."""

    input: tuple[JsonValue, ...]
    output: JsonValue
    kind: Literal["failure", "edge", "frequent"]
    count: int = Field(ge=1)


class Candidate(StrictModel):
    """A competing source path, executed on the sample to the column's type."""

    path: SpecPath
    transform: tuple[OperatorCall, ...] = ()
    outputs: int = Field(ge=0)
    consistent: bool
    """Its value signature is consistent with the column's expected domain."""
    plausible: bool
    why: str


class Verification(StrictModel):
    """The L5 verifier's answer for this mapping."""

    verdict: Literal["agree", "uncertain", "disagree"]
    issue: str | None = None
    suggestion: str | None = None
    explanation: str = ""
    cache_key: str | None = None
    """The L5 call's cache entry; whether it was live or replayed is in the call log."""


class Evidence(StrictModel):
    signals: Signals
    sample: SampleStats | None = None
    """None when sample execution did not run."""
    facets: dict[str, float] = {}
    """Value-signature score per declared facet (share of outputs that fit it)."""
    candidates: tuple[Candidate, ...] = ()
    verification: Verification | None = None
    pairs: tuple[SamplePair, ...] = ()

    @property
    def assessed(self) -> tuple[SignalName, ...]:
        return tuple(name for name, s in self.signals.items() if s.state != "not_assessed")
