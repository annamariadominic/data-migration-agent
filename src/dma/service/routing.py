"""Evidence score, mandatory review, routing and review priority (T21, plan "Confidence
scoring", ADR-0018).

- **Score**: the points of the five evidence signals, 0 to 100; a signal not assessed earns
  nothing and shows as missing. **Coverage** is how many were assessed, out of five.
- **Mandatory review**, whatever the score, in both modes:
  1. the column is a primary key, foreign key or relationship column;
  2. the column is mapped from a business-critical field of the objective;
  3. the verifier is uncertain, disagrees, or was not assessed;
  4. the value signature contradicts the expected domain;
  5. semantic evidence conflicts (high proposer confidence with verifier disagreement, or
     verifier agreement with a contradicting signature);
  6. the transform is unsupported or materially lossy: a narrowing cast, a truncation, or
     more than `lossy_nulls_introduced_max` of non-null inputs failing (the share the
     transform signal is computed from);
  7. one or more plausible competing sources exist.
- **Routing** in assisted mode: `blocked` stays blocked (spec validity, no score); any
  mandatory condition gives `needs_review`; a score of at least
  `provisional_accept_min_score` with the verifier, signature and transform all assessed
  and target quality `clean` (ADR-0025: the outputs are clean values, a second axis that
  never enters the score) gives `provisionally_accepted`; anything else `needs_review`.
  Strict mode sends every mapping that is not blocked to `needs_review`.
- **Review priority** is a separate ranking of where attention pays off: blocked first,
  then mandatory items by criticality (impact), then the rest by (100 - score) x impact.
- **Refinements**: a confident mapping whose transform fails on a small, patterned subset
  (empty strings, a sentinel such as "None", another date format) gets a suggestion; the
  score is never lowered for it.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from dma.config import Scoring
from dma.spec.contract import ContractPath, ContractTypes
from dma.spec.evidence import Evidence, MandatoryReason, SampleStats
from dma.spec.models import Column, Entity, Mapping, MigrationSpec, Review
from dma.spec.objective import MigrationObjective, critical_targets, key_columns
from dma.spec.operators import REGISTRY, Cast, ParseTimestamp, chain_type

ReviewMode = Literal["assisted", "strict"]
REQUIRED_FOR_PROVISIONAL = ("verifier", "signature", "transform")
DECIDED = frozenset({"approved", "edited", "rejected"})
"""Review statuses a person set: no longer unresolved work."""
SENTINELS = frozenset({"", "none", "null", "nil", "nan", "n/a", "na", "-", "--", "?", "unknown"})
"""Placeholder strings a `null_if` refinement may name (compared trimmed and lower-cased)."""
_DATE_LIKE = re.compile(r"^\s*\d{1,4}[-/. ]\d{1,2}[-/. ]\d{1,4}([ T].*)?$")
_INTEGRAL_BY_WIDTH = ("tinyint", "smallint", "int", "bigint")
"""Integer types narrowest first: a cast to an earlier one narrows."""
_DECIMAL = re.compile(r"decimal\((\d+),(\d+)\)")


# --- conditions -------------------------------------------------------------------------------


def _entity(spec: MigrationSpec, mapping: Mapping) -> Entity:
    name = mapping.target.split(".")[0]
    return next(e for e in spec.design.entities if e.name == name)


def _column(spec: MigrationSpec, mapping: Mapping) -> Column:
    name = mapping.target.split(".")[1]
    return next(c for c in _entity(spec, mapping).columns if c.name == name)


def is_key(spec: MigrationSpec, mapping: Mapping) -> bool:
    """Whether the mapping writes a primary-key, dedup-key, foreign-key or relationship
    column."""
    return mapping.target.split(".")[1] in key_columns(_entity(spec, mapping))


_INTEGRAL_DIGITS = {"tinyint": 3, "smallint": 5, "int": 10, "bigint": 19}
"""Decimal digits the largest value of each integer type needs."""
_EXACT_INTEGER_BITS = {"float": 24, "double": 53}
"""Mantissa bits: every integer up to 2^bits is exact in the floating type."""
_INTEGRAL_BITS = {"tinyint": 7, "smallint": 15, "int": 31, "bigint": 63}
_EXACT_DIGITS = {"float": 6, "double": 15}
"""Significant decimal digits every value round-trips through the floating type."""


def narrowing(kind: str, to: str) -> bool:
    """Whether casting a `kind` value to `to` can change it (the losslessness rule drift
    analysis uses for widening): an integer into a smaller integer, too few decimal digits,
    or a floating type whose mantissa cannot hold it exactly (bigint to double above 2^53,
    int to float above 2^24); a floating or decimal number into an integer, a float or too
    few digits; a floating number into a decimal (binary fractions round); a timestamp to a
    date (truncation). A string is parsed, not narrowed: its failures are measured."""
    if kind == to:
        return False
    source, target = _DECIMAL.fullmatch(kind), _DECIMAL.fullmatch(to)
    if kind in _INTEGRAL_BY_WIDTH:
        if to in _INTEGRAL_BY_WIDTH:
            return _INTEGRAL_BY_WIDTH.index(to) < _INTEGRAL_BY_WIDTH.index(kind)
        if to in _EXACT_INTEGER_BITS:
            return _INTEGRAL_BITS[kind] > _EXACT_INTEGER_BITS[to]
        if target:
            return int(target[1]) - int(target[2]) < _INTEGRAL_DIGITS[kind]
        return False
    if kind in ("float", "double"):
        return to in _INTEGRAL_BY_WIDTH or (kind, to) == ("double", "float") or bool(target)
    if source:
        p, sc = int(source[1]), int(source[2])
        if to in _INTEGRAL_BY_WIDTH:
            return True
        if to in _EXACT_DIGITS:
            return p > _EXACT_DIGITS[to]
        if target:
            q, t = int(target[1]), int(target[2])
            return t < sc or q - t < p - sc
        return False
    return kind == "timestamp" and to == "date"


def lossy_steps(spec: MigrationSpec, mapping: Mapping, types: ContractTypes) -> list[str]:
    """The narrowing casts in the mapping's chain, as `step N: cast <from> to <to>`."""
    if not mapping.source_paths:
        return []
    entity = _entity(spec, mapping)
    kinds = []
    for path in mapping.source_paths:
        kind, problem = types.path_type(path, entity)
        if problem is not None:
            return []
        kinds.append(kind)
    found = []
    for n, call in enumerate(mapping.transform, start=1):
        before, _ = chain_type(kinds, mapping.transform[: n - 1]) if n > 1 else (kinds[0], [])
        if before is None:
            return found
        if isinstance(call, Cast) and narrowing(before, call.to):
            found.append(f"step {n}: cast {before} to {call.to}")
    return found


def mandatory_reasons(
    spec: MigrationSpec,
    mapping: Mapping,
    critical: set[str],
    types: ContractTypes,
    scoring: Scoring,
) -> tuple[MandatoryReason, ...]:
    reasons: list[MandatoryReason] = []

    def add(condition: int, reason: str) -> None:
        reasons.append(MandatoryReason(condition=condition, reason=reason))

    if is_key(spec, mapping):
        add(1, f"{mapping.target} is a key, dedup-key or relationship column")
    elif mapping.target in critical:
        add(2, f"{mapping.target} is mapped from a business-critical field of the objective")
    evidence = mapping.evidence
    if evidence is None and mapping.unsupported is None:
        add(3, "the verifier was not assessed: the mapping has no evidence")
    if evidence is not None:
        signals = evidence.signals
        verifier = signals.verifier
        if verifier.state == "not_assessed":
            add(3, f"the verifier was not assessed: {verifier.detail}")
        elif verifier.level in ("uncertain", "disagree"):
            says = "is uncertain" if verifier.level == "uncertain" else "disagrees"
            add(3, f"the verifier {says}: {verifier.detail}")
        if signals.signature.level == "contradicts":
            add(4, f"the value signature contradicts the domain: {signals.signature.detail}")
        if mapping.proposer_confidence == "high" and verifier.level == "disagree":
            add(5, "L4 rated it high, but the verifier disagrees")
        elif verifier.level == "agree" and signals.signature.level == "contradicts":
            add(5, "the verifier agrees, but the value signature contradicts the domain")
    lossy = _lossy(spec, mapping, evidence, types, scoring)
    if lossy:
        add(6, lossy)
    if evidence is not None and evidence.signals.competitors.level in ("one", "several"):
        add(7, f"plausible competing sources: {evidence.signals.competitors.detail}")
    return tuple(reasons)


def _lossy(
    spec: MigrationSpec,
    mapping: Mapping,
    evidence: Evidence | None,
    types: ContractTypes,
    scoring: Scoring,
) -> str | None:
    if mapping.unsupported is not None:
        return f"the transform is unsupported: {mapping.unsupported}"
    parts = lossy_steps(spec, mapping, types)
    if evidence is not None and evidence.sample is not None:
        parts += _null_production(mapping, evidence.sample, scoring)
    if not parts:
        return None
    return "the transform is materially lossy: " + "; ".join(parts)


def _null_production(mapping: Mapping, sample: SampleStats, scoring: Scoring) -> list[str]:
    """Material null production, from the rows whose input held a value: conversions that
    failed (a generated failure check fired) and nulls no failure check accounts for, each
    against `lossy_nulls_introduced_max` together. Nulls an intentional-null step (`null_if`)
    makes on purpose are not lost values and are left out; with such a step, every null
    without a failure is taken as intended."""
    if not sample.non_null_inputs:
        return []
    on_purpose = any(REGISTRY[c.op].produces_null_on_purpose(c) for c in mapping.transform)
    unexplained = 0 if on_purpose else max(sample.nulls_introduced - sample.failed, 0)
    share = (sample.failed + unexplained) / sample.non_null_inputs
    if share <= scoring.lossy_nulls_introduced_max:
        return []
    found = []
    if sample.failed:
        found.append(
            f"{_pct(sample.failed / sample.non_null_inputs)} of {sample.non_null_inputs:,} "
            "non-null inputs fail to convert"
        )
    if unexplained:
        found.append(
            f"{_pct(unexplained / sample.non_null_inputs)} of {sample.non_null_inputs:,} "
            "non-null inputs become null without a failure check or a null_if"
        )
    found[-1] += f" (together more than {_pct(scoring.lossy_nulls_introduced_max)})"
    return found


def _pct(share: float) -> str:
    text = f"{share * 100:.1f}".rstrip("0").rstrip(".")
    return f"{text}%"


# --- refinements ------------------------------------------------------------------------------


def refinement(mapping: Mapping, column: Column, scoring: Scoring) -> str | None:
    """A failure-pattern refinement, else what the target-quality findings suggest (ADR-0025),
    unless a person accepted the column as it is."""
    found = _failure_refinement(mapping, column, scoring)
    if found is not None:
        return found
    quality = mapping.evidence.representation if mapping.evidence is not None else None
    if quality is not None and quality.level == "issues" and quality.accepted is None:
        return "target quality: " + "; ".join(quality.findings)
    return None


def _failure_refinement(mapping: Mapping, column: Column, scoring: Scoring) -> str | None:
    """A suggested change when the transform fails on a small, patterned subset of the data:
    `null_if` for placeholder strings (not for a column that cannot hold nulls: those rows
    need a decision instead), or another `parse_timestamp` format for date-like values. Only
    for a mapping the evidence backs (the verifier agrees and the value signature does not
    contradict the domain); judged from the failing values L5 was shown, and said so when
    those are a sample of the failed rows. None when the failures share no pattern, or are
    not a small subset."""
    evidence = mapping.evidence
    if evidence is None or evidence.sample is None or not evidence.sample.failed:
        return None
    signals = evidence.signals
    if signals.verifier.level != "agree" or signals.signature.level == "contradicts":
        return None
    sample = evidence.sample
    if sample.failed / sample.non_null_inputs > scoring.refinement_max_failed_share:
        return None
    shown = [p for p in evidence.pairs if p.kind == "failure" and p.input]
    failed = [p.input[0] for p in shown]
    texts = [v for v in failed if isinstance(v, str)]
    if not texts or len(texts) != len(failed):
        return None
    share = _pct(sample.failed / sample.non_null_inputs)
    seen = sum(p.count for p in shown)
    basis = (
        ""
        if seen >= sample.failed
        else f" (judged from {seen} of {sample.failed} failed rows shown; check the rest)"
    )
    if all(v.strip().lower() in SENTINELS for v in texts):
        values = sorted(set(texts))
        listed = ", ".join(repr(v) for v in values)
        if not column.nullable:
            return (
                f"{share} of inputs are placeholders ({listed}), but {column.name} is not "
                "nullable: decide what those rows should hold rather than load them as null" + basis
            )
        return (
            f"{share} of inputs are placeholders ({listed}): add a first step null_if "
            f"{values!r} so they load as null instead of failing" + basis
        )
    if any(isinstance(c, ParseTimestamp) for c in mapping.transform) and all(
        _DATE_LIKE.match(v) for v in texts
    ):
        return (
            f"{share} of inputs look like dates in a format parse_timestamp does not list "
            f"(for example {', '.join(texts[:3])}): add that format" + basis
        )
    return None


# --- routing ----------------------------------------------------------------------------------


def route(
    mapping: Mapping,
    reasons: Sequence[MandatoryReason],
    mode: ReviewMode,
    scoring: Scoring,
) -> Review:
    if mapping.review.status == "blocked":
        return mapping.review
    if mode == "strict":
        return Review(
            status="needs_review",
            reviewer="strict_mode",
            note="strict mode: every mapping needs explicit approval",
        )
    if reasons:
        return Review(
            status="needs_review",
            reviewer="assisted_routing",
            note="mandatory review: " + "; ".join(str(r) for r in reasons),
        )
    evidence = mapping.evidence
    if evidence is None:
        return Review(status="needs_review", reviewer="assisted_routing", note="no evidence")
    missing = [s for s in REQUIRED_FOR_PROVISIONAL if s in evidence.missing]
    if missing:
        return Review(
            status="needs_review",
            reviewer="assisted_routing",
            note=f"not assessed: {', '.join(missing)}; provisional acceptance needs the "
            "verifier, signature and transform assessed",
        )
    quality = evidence.representation
    if quality is None or quality.level != "clean":
        level = "not assessed" if quality is None else quality.level.replace("_", " ")
        why = (
            ""
            if quality is None
            else ": " + ("; ".join(quality.findings) if quality.findings else quality.detail)
        )
        accepted = f" (accepted raw: {quality.accepted})" if quality and quality.accepted else ""
        return Review(
            status="needs_review",
            reviewer="assisted_routing",
            note=f"target quality {level}{accepted}{why}; provisional acceptance needs clean "
            "values",
        )
    if evidence.score < scoring.provisional_accept_min_score:
        return Review(
            status="needs_review",
            reviewer="assisted_routing",
            note=f"evidence score {evidence.score} is below {scoring.provisional_accept_min_score}",
        )
    return Review(
        status="provisionally_accepted",
        reviewer="assisted_routing",
        note=f"evidence score {evidence.score}, {mapping.coverage_text}, no mandatory "
        "condition; still needs final spec approval",
    )


def assess(
    spec: MigrationSpec,
    objective: MigrationObjective | None,
    mode: ReviewMode,
    scoring: Scoring,
    fields: Sequence[ContractPath],
) -> MigrationSpec:
    """The spec with each mapping's score, mandatory reasons, refinement and routed review
    status, and the review mode it was routed under."""
    critical = critical_targets(spec, objective)
    types = ContractTypes(fields)
    mappings = []
    for mapping in spec.mappings:
        if mapping.review.status == "blocked":
            mappings.append(mapping.model_copy(update={"score": None, "mandatory_review": ()}))
            continue
        reasons = mandatory_reasons(spec, mapping, critical, types, scoring)
        mappings.append(
            mapping.model_copy(
                update={
                    "score": None if mapping.evidence is None else mapping.evidence.score,
                    "mandatory_review": reasons,
                    "refinement": refinement(mapping, _column(spec, mapping), scoring),
                    "review": route(mapping, reasons, mode, scoring),
                }
            )
        )
    routed = spec.model_copy(update={"mappings": tuple(mappings), "review_mode": mode})
    return MigrationSpec.from_json(routed.to_json())


# --- review priority --------------------------------------------------------------------------


@dataclass(frozen=True)
class QueueItem:
    mapping_id: str
    group: Literal["blocked", "mandatory", "score", "decided"]
    impact: int
    priority: int | None
    """(100 - score) x impact for the score group; None for the other groups."""


def impact(spec: MigrationSpec, mapping: Mapping, critical: set[str], scoring: Scoring) -> int:
    if is_key(spec, mapping):
        return scoring.impact_key
    return scoring.impact_critical if mapping.target in critical else scoring.impact_other


def review_queue(
    spec: MigrationSpec, objective: MigrationObjective | None, scoring: Scoring
) -> list[QueueItem]:
    """Every mapping in review order: blocked first, then mandatory items by criticality
    (then lower score first), then the rest by (100 - score) x impact, highest first, and
    last the mappings a person already approved, edited or rejected, apart from the
    unresolved work. This ranks where attention pays off; it is not a confidence."""
    critical = critical_targets(spec, objective)
    items: list[tuple[tuple, QueueItem]] = []
    for m in spec.mappings:
        weight = impact(spec, m, critical, scoring)
        score = m.score if m.score is not None else 0
        if m.review.status == "blocked":
            item = QueueItem(m.mapping_id, "blocked", weight, None)
            rank: tuple = (0, 0, m.mapping_id)
        elif m.review.status in DECIDED:
            item = QueueItem(m.mapping_id, "decided", weight, None)
            rank = (3, 0, m.mapping_id)
        elif m.mandatory_review:
            item = QueueItem(m.mapping_id, "mandatory", weight, None)
            rank = (1, -weight, score, m.mapping_id)
        else:
            priority = (100 - score) * weight
            item = QueueItem(m.mapping_id, "score", weight, priority)
            rank = (2, -priority, m.mapping_id)
        items.append((rank, item))
    return [item for _, item in sorted(items, key=lambda pair: pair[0])]
