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
    """The mapping run on the validation sample, counted on the entity's rows. The counts
    must be consistent with one another; a measurement that is not is refused."""

    rows: int = Field(ge=0)
    non_null_inputs: int = Field(ge=0)
    """Rows where any of the mapping's source paths holds a value."""
    failed: int = Field(ge=0)
    """Of those, rows where a step that should not give null gave null (a failed step), as
    the generated code's failure checks see it."""
    non_null_outputs: int = Field(ge=0)
    nulls_introduced: int = Field(ge=0)
    """Rows with a non-null input and a null output, failed or on purpose."""

    @model_validator(mode="after")
    def _counts_are_consistent(self) -> Self:
        problems = []
        if self.non_null_inputs > self.rows:
            problems.append("more non-null inputs than rows")
        if self.failed > self.non_null_inputs:
            problems.append("more failed rows than non-null inputs")
        if self.nulls_introduced > self.non_null_inputs:
            problems.append("more nulls introduced than non-null inputs")
        if self.non_null_outputs + self.nulls_introduced > self.rows:
            problems.append("non-null outputs and nulls introduced exceed the rows")
        if problems:
            raise ValueError("inconsistent sample counts: " + "; ".join(problems))
        return self


def check_shares(shares: dict[str, float]) -> dict[str, float]:
    """Facet scores are shares of outputs: each must lie in [0, 1]."""
    bad = sorted(k for k, v in shares.items() if not 0.0 <= v <= 1.0)
    if bad:
        raise ValueError(f"facet scores outside [0, 1]: {', '.join(bad)}")
    return shares


class SamplePair(StrictModel):
    """One before-and-after pair shown to the verifier: the source values (one per source
    path) and the column value, how many sample rows gave it, and why it was chosen."""

    input: tuple[JsonValue, ...]
    output: JsonValue
    kind: Literal["failure", "edge", "frequent"]
    count: int = Field(ge=1)


class Candidate(StrictModel):
    """A competing source, executed on the sample to the column's type: a contract leaf
    through one argument-free conversion (`search`), or an alternative L4 listed and spec
    validity accepted (`alternative`), with the exact chain that ran."""

    source_paths: tuple[SpecPath, ...] = Field(min_length=1)
    transform: tuple[OperatorCall, ...] = ()
    origin: Literal["search", "alternative"] = "search"
    outputs: int | None = Field(default=None, ge=0)
    """Non-null outputs on the sample; None when it could not be executed."""
    facets: dict[str, float] = {}
    consistent: bool = False
    """Its value signature is consistent with the column's expected domain."""
    plausible: bool = False
    error: str | None = None
    """Why it could not be executed."""
    why: str

    @property
    def path(self) -> SpecPath:
        return self.source_paths[0]

    @model_validator(mode="after")
    def _shares(self) -> Self:
        check_shares(self.facets)
        if self.error is not None and (self.outputs is not None or self.plausible):
            raise ValueError("a candidate that could not be executed has no outputs")
        return self


class Verification(StrictModel):
    """The L5 verifier's answer for this mapping."""

    verdict: Literal["agree", "uncertain", "disagree"]
    issue: str | None = None
    suggestion: str | None = None
    explanation: str = ""
    cache_key: str | None = None
    """The L5 call's cache entry; whether it was live or replayed is in the call log."""


class Representation(StrictModel):
    """Target quality (ADR-0025), a second axis beside the evidence score and never part of
    it: whether the column's executed outputs are clean values or still spell the source.

    `clean`: assessed and nothing found. `issues`: assessed, with `findings`. `not_assessed`:
    too few outputs, no outputs (not run), or a column type the measures do not cover; never
    shown as clean. `accepted` holds the design decision's reason and who when a person
    accepted the column with its source representation (`accept_raw`)."""

    level: Literal["clean", "issues", "not_assessed"]
    detail: str
    findings: tuple[str, ...] = ()
    counts: dict[str, int] = {}
    accepted: str | None = None

    @model_validator(mode="after")
    def _findings_match_the_level(self) -> Self:
        if (self.level == "issues") != bool(self.findings):
            raise ValueError("an issues level, and only that, lists its findings")
        return self


class Evidence(StrictModel):
    signals: Signals
    sample: SampleStats | None = None
    """None when sample execution did not run."""
    facets: dict[str, float] = {}
    """Value-signature score per declared facet (share of outputs that fit it)."""
    candidates: tuple[Candidate, ...] = ()
    verification: Verification | None = None
    pairs: tuple[SamplePair, ...] = ()
    representation: Representation | None = None
    """None in evidence gathered before ADR-0025: read as not assessed."""

    @model_validator(mode="after")
    def _facet_scores(self) -> Self:
        check_shares(self.facets)
        return self

    @property
    def assessed(self) -> tuple[SignalName, ...]:
        return tuple(name for name, s in self.signals.items() if s.state != "not_assessed")

    @property
    def missing(self) -> tuple[SignalName, ...]:
        return tuple(name for name, s in self.signals.items() if s.state == "not_assessed")

    @property
    def score(self) -> int:
        """The evidence score: the points of the five signals, 0 to 100. An interpretable
        heuristic, not a probability; a signal not assessed adds nothing."""
        return sum(s.points for _, s in self.signals.items())


class MandatoryReason(StrictModel):
    """Why a mapping needs explicit review whatever its score (conditions 1 to 7 of the
    plan's confidence scoring)."""

    condition: int = Field(ge=1, le=7)
    reason: str

    def __str__(self) -> str:
        return f"({self.condition}) {self.reason}"


EVIDENCE_ALGORITHMS = {
    "sample_execute": "mappings/3",  # 3: representation counts (ADR-0025)
    "candidate_search": "one-step/2",
    "pair_selection": "weighted/2",
}
"""Versions of the code that produced the evidence; bumped when its results would change."""


class EvidenceProvenance(StrictModel):
    """What a spec's evidence was gathered from, so it can be explained and reproduced: the
    design's profile, the validation sample its data checks recorded (re-drawn and checked
    against their digest), the scoring policy as a fingerprint, and the algorithm versions."""

    profile_id: str
    seed: int
    design_sample_size: int
    max_edge_cases: int
    sample_sha256: str
    """The validation sample's digest: the one the design's data checks recorded."""
    sample_records: int
    edge_cases: int
    scoring_sha256: str
    """SHA-256 of the scoring policy's canonical JSON."""
    verification_prompt: str
    algorithms: dict[str, str]
