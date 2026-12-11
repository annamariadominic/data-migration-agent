"""Scoring against the frozen reference suite (plan §Evaluation, ADR-0021).

Pure functions, the same rules for the agent and the name baseline:

- a mapping is correct when its source paths (or `no_match`) match the label or an alternative
  that applies to the source, and its chain holds every operator the label's classes require;
- golden records are scored cell by cell: `"*"` is don't care, `null` is an explicit null;
- an injected fault is caught when its record gets the expected outcome by the expected rule;
- a drift scenario is right when its verdict, path changes and blocked tables all match;
- error recall and flag precision treat the labels as the reviewer (simulated, oracle review).
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from pydantic import JsonValue

from dma.evaluation.reference import (
    DONT_CARE,
    GoldenRecords,
    RecordOccurrence,
    ReferenceMapping,
    ReferenceMappings,
    class_matches,
)
from dma.spec.models import Entity, ExplodeRowSource, MigrationSpec, TargetDesign
from dma.spec.models import Mapping as SpecMapping
from dma.spec.operators import Cast, chain_type
from dma.spec.paths import ELEMENT, SpecPath


@dataclass(frozen=True)
class Prediction:
    """What a mapper answered for one target column: its source paths, in order, and the
    operators of its chain. No prediction (None) means it mapped nothing."""

    source_paths: tuple[str, ...]
    ops: tuple[str, ...] = ()


def mapping_correct(
    label: ReferenceMapping,
    prediction: Prediction | None,
    source_types: Mapping[str, str],
    *,
    unsupported: bool = False,
) -> bool:
    """Whether `prediction` answers `label` on a source with these contract types (path ->
    type). `unsupported`: the source cannot fill the label (the benchmark profile says why),
    so, as for `no_match`, the right answer is no mapping."""
    if label.no_match or unsupported:
        return prediction is None
    if prediction is None:
        return False
    return any(
        tuple(str(p) for p in paths) == prediction.source_paths
        and class_matches(classes, prediction.ops)
        for paths, classes in label.accepted(source_types)
    )


@dataclass(frozen=True)
class Score:
    """A count, never a bare percentage: `numerator` of `denominator`, and why each miss
    missed (detail kept out of committed results)."""

    numerator: int
    denominator: int
    failures: tuple[str, ...] = ()


def prediction_of(mapping: SpecMapping | None) -> Prediction | None:
    """A spec mapping as a prediction. One that cannot run (blocked by validity, marked
    unsupported, or rejected in review) fills nothing, so it predicts no mapping."""
    if mapping is None or mapping.unsupported is not None:
        return None
    if mapping.review.status in ("blocked", "rejected"):
        return None
    return Prediction(
        tuple(str(p) for p in mapping.source_paths), tuple(c.op for c in mapping.transform)
    )


def score_predictions(
    labels: ReferenceMappings,
    predictions: Mapping[str, Prediction | None],
    source_types: Mapping[str, str],
    *,
    unsupported: Collection[str] = (),
) -> Score:
    """Every label scored against the prediction for its target (`entity.column`); a target
    with no prediction mapped nothing."""
    failures = []
    for label in labels.mappings:
        prediction = predictions.get(label.target)
        if not mapping_correct(
            label, prediction, source_types, unsupported=label.id in unsupported
        ):
            failures.append(f"{label.id}: {label.target} got {_describe(prediction)}")
    total = len(labels.mappings)
    return Score(total - len(failures), total, tuple(failures))


def score_spec(
    labels: ReferenceMappings,
    spec: MigrationSpec,
    source_types: Mapping[str, str],
    *,
    unsupported: Collection[str] = (),
) -> Score:
    """Fixed-target accuracy of a spec's mappings."""
    predictions = {m.target: prediction_of(m) for m in spec.mappings}
    return score_predictions(labels, predictions, source_types, unsupported=unsupported)


def _describe(prediction: Prediction | None) -> str:
    if prediction is None:
        return "no mapping"
    return f"{', '.join(prediction.source_paths)} via [{', '.join(prediction.ops)}]"


# --- the name baseline -------------------------------------------------------------------------

BASELINE_THRESHOLD = 0.5
"""Fixed before any result and never tuned (plan §Evaluation, honesty rules)."""

_TOKEN = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")


def _tokens(name: str) -> frozenset[str]:
    """Words of a name: split on separators, case changes and digits, lower-cased."""
    return frozenset(t.lower() for t in _TOKEN.findall(name))


def _squashed(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def name_similarity(column: str, key: str) -> float:
    """Normalised token similarity of a column name and a path's key: 1 when they are the
    same once case and separators are dropped (`wifi`, `WiFi`), otherwise the Jaccard
    similarity of their words."""
    if _squashed(column) == _squashed(key):
        return 1.0
    a, b = _tokens(column), _tokens(key)
    return len(a & b) / len(a | b) if a | b else 0.0


def name_baseline(
    design: TargetDesign,
    fields: Sequence[tuple[str, str]],
    threshold: float = BASELINE_THRESHOLD,
) -> dict[str, Prediction | None]:
    """The non-LLM baseline, in fixed-target mode: for every column of the design, the
    contract path (path, type) whose key is most similar to the column's name among those that
    can fill the column's type as they are or through one cast; none below `threshold`.
    Ties go to the path needing no cast, then to the first path in order. An exploded entity
    also reads its element (`@elem`, `@elem.<key>`), its key being the array's own name."""
    out: dict[str, Prediction | None] = {}
    for entity in design.entities:
        candidates = _candidates(entity, fields)
        for column in entity.columns:
            best: tuple[float, bool, str] | None = None
            chosen: Prediction | None = None
            for path, key, kind in candidates:
                chain = _fill(kind, column.type)
                if chain is None:
                    continue
                rank = (name_similarity(column.name, key), not chain, path)
                if rank[0] < threshold:
                    continue
                if best is None or (rank[0], rank[1]) > (best[0], best[1]):
                    best, chosen = rank, Prediction((path,), chain)
            out[f"{entity.name}.{column.name}"] = chosen
    return out


def _fill(kind: str, column_type: str) -> tuple[str, ...] | None:
    """The chain a baseline answer uses: none when the type already fits, one cast when the
    registry allows it, None when neither gives the column's type."""
    if chain_type(kind, [])[0] == column_type:
        return ()
    if chain_type(kind, [Cast(to=column_type)])[0] == column_type:
        return ("cast",)
    return None


def _candidates(entity: Entity, fields: Sequence[tuple[str, str]]) -> list[tuple[str, str, str]]:
    """(path, key, type) an entity's rows can read: root paths outside arrays, and for an
    exploded entity its element's paths."""
    out = []
    source = entity.row_source
    explode = str(source.path) if isinstance(source, ExplodeRowSource) else None
    for path, kind in fields:
        segments = SpecPath.parse(path).segments
        if ELEMENT not in segments:
            out.append((path, str(segments[-1]), kind))
    if explode is not None and isinstance(source, ExplodeRowSource):
        array_key = str(source.path.segments[-2])
        if source.pre_transform is not None:
            parent = str(SpecPath(source.path.segments[:-1]))
            parent_type = dict(fields).get(parent)
            produced = chain_type(parent_type, [source.pre_transform])[0] if parent_type else None
            element = re.fullmatch(r"array<(.+)>", produced or "")
            if element:
                out.append(("@elem", array_key, element[1]))
        else:
            for path, kind in fields:
                if path == explode:
                    out.append(("@elem", array_key, kind))
                elif path.startswith(explode + "."):
                    rest = SpecPath.parse(path).segments[len(source.path.segments) :]
                    if ELEMENT not in rest:
                        out.append(("@elem." + path[len(explode) + 1 :], str(rest[-1]), kind))
    return out


# --- golden records ----------------------------------------------------------------------------


@dataclass(frozen=True)
class ObservedRow:
    """One row a run gave a record in one silver entity: loaded (silver), quarantined (with
    the rule ids that sent it there) or deduplicated (no values kept)."""

    disposition: str
    values: Mapping[str, JsonValue]
    rule_ids: tuple[str, ...] = ()


Observed = Mapping[str, Mapping[str, Sequence[ObservedRow]]]
"""entity -> ingest id -> the rows, in element order for an exploded entity."""


def score_golden(
    golden: GoldenRecords,
    design: TargetDesign,
    ingest_ids: Mapping[RecordOccurrence, str],
    observed: Observed,
) -> Score:
    """Golden records cell by cell. Each expected row scores its disposition and every value
    it names that is not `"*"` (a `null` must be null); a row the run did not give misses all
    of them, and each row it gave beyond those expected costs one cell."""
    types = {e.name: {c.name: c.type for c in e.columns} for e in design.entities}
    right = total = 0
    failures: list[str] = []
    for record in golden.records:
        ingest_id = ingest_ids[record.occurrence]
        for entity, expected_rows in record.expected.items():
            got = list(observed.get(entity, {}).get(ingest_id, ()))
            where = f"{record.occurrence.position} {entity}"
            for i, want in enumerate(expected_rows):
                row = got[i] if i < len(got) else None
                cells = [("disposition", want.disposition, row and row.disposition, "string")]
                cells += [
                    (col, value, row.values.get(col) if row else None, types[entity][col])
                    for col, value in want.values.items()
                    if value != DONT_CARE
                ]
                for col, value, actual, kind in cells:
                    total += 1
                    if row is not None and _same(kind, value, actual):
                        right += 1
                    else:
                        shown = "no row" if row is None else repr(actual)
                        failures.append(f"{where} row {i + 1} {col}: want {value!r}, got {shown}")
            for i in range(len(expected_rows), len(got)):
                total += 1
                failures.append(f"{where} row {i + 1}: not expected ({got[i].disposition})")
    return Score(right, total, tuple(failures))


def _same(kind: str, want: JsonValue, got: JsonValue) -> bool:
    """Equal as values of the column type: decimals by value, dates and timestamps parsed
    (a naive and an aware time compared on their clock reading), arrays element by element."""
    if want is None or got is None:
        return want is None and got is None
    if array := re.fullmatch(r"array<(.+)>", kind):
        return (
            isinstance(want, list)
            and isinstance(got, list)
            and len(want) == len(got)
            and all(_same(array[1], w, g) for w, g in zip(want, got, strict=True))
        )
    try:
        if kind.startswith("decimal"):
            return Decimal(str(want)) == Decimal(str(got))
        if kind in ("date", "timestamp"):
            parse = date.fromisoformat if kind == "date" else datetime.fromisoformat
            a, b = parse(str(want)), parse(str(got))
            if isinstance(a, datetime) and isinstance(b, datetime):
                if (a.tzinfo is None) != (b.tzinfo is None):
                    a, b = a.replace(tzinfo=None), b.replace(tzinfo=None)
            return a == b
    except (InvalidOperation, ValueError):
        return False
    if kind in ("float", "double"):
        return isinstance(got, int | float) and float(want) == float(got)  # type: ignore[arg-type]
    return want == got and type(want) is type(got)
