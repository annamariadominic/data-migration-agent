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

import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from pydantic import JsonValue

from dma.evaluation.faults import InjectedRecord
from dma.evaluation.reference import (
    DONT_CARE,
    FAULT_CATEGORIES,
    DriftScenarios,
    ExpectedRow,
    Fault,
    Faults,
    GoldenRecords,
    RecordOccurrence,
    ReferenceMapping,
    ReferenceMappings,
    class_matches,
)
from dma.service.models import DriftReport
from dma.spec.contract import ContractPath
from dma.spec.gold import GoldFilter, GoldMeasure, GoldTable
from dma.spec.models import Entity, ExplodeRowSource, MigrationSpec, QualityRule, TargetDesign
from dma.spec.models import Mapping as SpecMapping
from dma.spec.operators import Cast, GetField, chain_type
from dma.spec.paths import ELEMENT, SpecPath, from_record_root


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

    @property
    def defined(self) -> bool:
        """A ratio over nothing is undefined, never 0 or 1: say so rather than show one."""
        return self.denominator > 0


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


def proposal_of(mapping: SpecMapping) -> Prediction | None:
    """What the mapper proposed, whether or not it can run: a blocked mapping keeps the paths
    and chain it was blocked for. None for an unsupported mapping or one with no paths."""
    if mapping.unsupported is not None or not mapping.source_paths:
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
"""entity -> ingest id -> the rows, loaded and quarantined ones in element order (an exploded
entity's `_src_pos`), then one deduplicated row per row the ledger counts."""


@dataclass(frozen=True)
class GoldenScore:
    """Golden records scored two ways, so that neither hides the other.

    `cells`: of the cells the golden records name (each expected row's disposition and every
    value that is not `"*"`), how many the run got right; a row the run did not give misses
    all of its cells. `rows`: of the rows the run gave those records, in any silver entity, how
    many an expected row accounts for; every row nobody expected is a failure here."""

    cells: Score
    rows: Score


_ABSENT = object()


def score_golden(
    golden: GoldenRecords,
    design: TargetDesign,
    ingest_ids: Mapping[RecordOccurrence, str],
    observed: Observed,
) -> GoldenScore:
    """Golden records against the rows a run gave them.

    A deduplicated row is scored on its disposition alone: the run keeps no values for a row
    it dropped (only the ledger's count), so the values written on it identify the row and are
    not output to compare.

    Rows are paired by disposition group: loaded and quarantined rows in element order, and
    deduplicated rows by count (the ledger keeps no position for them), so a duplicate element
    early in an array cannot shift every later row. A column the run did not write at all is
    reported as missing, never taken for a null. Entities a record does not list are still
    read: any row there is unexpected."""
    types = {e.name: {c.name: c.type for c in e.columns} for e in design.entities}
    right = total = 0
    paired = given = 0
    cell_failures: list[str] = []
    row_failures: list[str] = []
    for record in golden.records:
        ingest_id = ingest_ids[record.occurrence]
        listed = list(record.expected)
        unlisted = sorted(e for e in observed if e not in record.expected)
        for entity in listed + unlisted:
            expected_rows = record.expected.get(entity, ())
            got = list(observed.get(entity, {}).get(ingest_id, ()))
            where = f"{record.occurrence.position} {entity}"
            pairs, extra = _pair_rows(expected_rows, got)
            given += len(got)
            paired += len(got) - len(extra)
            for i, row in extra:
                row_failures.append(f"{where} row {i + 1}: not expected ({row.disposition})")
            for i, (want, row) in enumerate(pairs):
                cells: list[tuple[str, JsonValue, object, str]] = [
                    ("disposition", want.disposition, row.disposition if row else None, "string")
                ]
                if want.disposition != "deduplicated":  # a dropped row keeps no values
                    cells += [
                        (
                            col,
                            value,
                            row.values.get(col, _ABSENT) if row else None,
                            types[entity][col],
                        )
                        for col, value in want.values.items()
                        if value != DONT_CARE
                    ]
                for col, value, actual, kind in cells:
                    total += 1
                    if row is not None and actual is not _ABSENT and _same(kind, value, actual):  # type: ignore[arg-type]
                        right += 1
                        continue
                    if row is None:
                        shown = "no row"
                    elif actual is _ABSENT:
                        shown = "no such column in the output"
                    else:
                        shown = repr(actual)
                    cell_failures.append(f"{where} row {i + 1} {col}: want {value!r}, got {shown}")
    return GoldenScore(
        Score(right, total, tuple(cell_failures)),
        Score(paired, given, tuple(row_failures)),
    )


def _pair_rows(
    expected: Sequence[ExpectedRow], got: Sequence[ObservedRow]
) -> tuple[list[tuple[ExpectedRow, ObservedRow | None]], list[tuple[int, ObservedRow]]]:
    """Each expected row with the observed row it is compared with (None: the run gave none),
    and the observed rows left over, with their index in `got`."""
    want_kept = [w for w in expected if w.disposition != "deduplicated"]
    want_dedup = [w for w in expected if w.disposition == "deduplicated"]
    got_kept = [(i, r) for i, r in enumerate(got) if r.disposition != "deduplicated"]
    got_dedup = [(i, r) for i, r in enumerate(got) if r.disposition == "deduplicated"]
    pairs: list[tuple[ExpectedRow, ObservedRow | None]] = []
    extra: list[tuple[int, ObservedRow]] = []
    for wants, gots in ((want_kept, got_kept), (want_dedup, got_dedup)):
        for k, want in enumerate(wants):
            pairs.append((want, gots[k][1] if k < len(gots) else None))
        extra += gots[len(wants) :]
    order = {id(w): n for n, w in enumerate(expected)}
    pairs.sort(key=lambda p: order[id(p[0])])
    return pairs, sorted(extra, key=lambda x: x[0])


def _same(kind: str, want: JsonValue, got: JsonValue) -> bool:
    """Equal as values of the column type: decimals by value, dates parsed, timestamps as
    instants (a value without an offset is UTC, the pipeline's session time zone), arrays
    element by element. A boolean never equals a number, nor a string a number."""
    if want is None or got is None:
        return want is None and got is None
    if array := re.fullmatch(r"array<(.+)>", kind):
        return (
            isinstance(want, list)
            and isinstance(got, list)
            and len(want) == len(got)
            and all(_same(array[1], w, g) for w, g in zip(want, got, strict=True))
        )
    if isinstance(want, bool) or isinstance(got, bool):
        return isinstance(want, bool) and isinstance(got, bool) and want == got
    try:
        if kind.startswith("decimal"):
            if not isinstance(want, str | int | float) or not isinstance(got, str | int | float):
                return False
            return Decimal(str(want)) == Decimal(str(got))
        if kind == "date":
            return date.fromisoformat(str(want)) == date.fromisoformat(str(got))
        if kind == "timestamp":
            return _instant(str(want)) == _instant(str(got))
    except (InvalidOperation, ValueError):
        return False
    if kind in ("float", "double"):
        return (
            isinstance(want, int | float)
            and isinstance(got, int | float)
            and float(want) == float(got)
        )
    return want == got and type(want) is type(got)


def _instant(text: str) -> datetime:
    value = datetime.fromisoformat(text)
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


# --- gold aggregates ---------------------------------------------------------------------------


def score_gold(
    gold: Sequence[GoldTable],
    silver: Mapping[str, Sequence[Mapping[str, JsonValue]]],
    published: Mapping[str, Sequence[Mapping[str, JsonValue]]],
) -> Score:
    """Each gold table the run published against the same aggregate recomputed here, in
    Python, from the run's own loaded silver rows: whether the generated gold code computes
    what its definition says. Not whether silver is right (golden records judge that). A table
    with a join, or one the run did not publish, fails with its reason."""
    failures: list[str] = []
    right = 0
    for table in gold:
        if table.join is not None:
            failures.append(f"{table.name}: has a join, which this check does not recompute")
            continue
        if table.name not in published:
            failures.append(f"{table.name}: not published")
            continue
        want = _aggregate(table, silver.get(table.source, ()))
        got = {_group_key(table, row): row for row in published[table.name]}
        problems = [f"group {k} missing" for k in want if k not in got]
        problems += [f"group {k} not expected" for k in got if k not in want]
        for key in want.keys() & got.keys():
            for measure in table.measures:
                a, b = want[key][measure.name], got[key].get(measure.name)
                if not _close(a, b):
                    problems.append(f"group {key} {measure.name}: want {a!r}, got {b!r}")
        if problems:
            failures.append(f"{table.name}: " + "; ".join(problems[:5]))
        else:
            right += 1
    return Score(right, len(gold), tuple(failures))


def _group_key(table: GoldTable, row: Mapping[str, JsonValue]) -> tuple:
    return tuple(_hashable(row.get(g.output)) for g in table.group_by)


def _hashable(value: JsonValue) -> object:
    return json.dumps(value, sort_keys=True) if isinstance(value, list | dict) else value


def _column(ref: str) -> str:
    return ref.split(".", 1)[1]


def _aggregate(
    table: GoldTable, rows: Sequence[Mapping[str, JsonValue]]
) -> dict[tuple, dict[str, object]]:
    kept = [r for r in rows if all(_keeps(f, r.get(_column(f.column))) for f in table.filters)]
    groups: dict[tuple, list[Mapping[str, JsonValue]]] = {}
    for row in kept:
        key = tuple(_hashable(row.get(_column(g.column))) for g in table.group_by)
        groups.setdefault(key, []).append(row)
    if not table.group_by and not groups:
        groups[()] = []
    return {
        key: {m.name: _measure(m, members) for m in table.measures}
        for key, members in groups.items()
    }


def _keeps(f: GoldFilter, value: JsonValue) -> bool:
    """Spark's semantics: a comparison with a null drops the row."""
    if f.op == "is_null":
        return value is None
    if f.op == "is_not_null":
        return value is not None
    if value is None:
        return False
    target = f.value
    if f.op == "in":
        return any(_equal(value, t) for t in target)  # type: ignore[union-attr]
    if f.op == "eq":
        return _equal(value, target)
    if f.op == "ne":
        return not _equal(value, target)
    a, b = _number(value), _number(target)  # type: ignore[arg-type]
    if a is None or b is None:
        a, b = str(value), str(target)  # type: ignore[assignment]
    return {"lt": a < b, "le": a <= b, "gt": a > b, "ge": a >= b}[f.op]  # type: ignore[operator]


def _equal(a: object, b: object) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b or (isinstance(a, bool) and isinstance(b, bool) and a == b)
    x, y = _number(a), _number(b)
    return x == y if x is not None and y is not None else a == b


def _number(value: object) -> Decimal | None:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _measure(m: GoldMeasure, rows: Sequence[Mapping[str, JsonValue]]) -> object:
    if m.agg == "count" and m.column is None:
        return len(rows)
    values = [r.get(_column(m.column)) for r in rows] if m.column else []
    present = [v for v in values if v is not None]
    if m.agg == "count":
        return len(present)
    if m.agg == "count_distinct":
        return len({_hashable(v) for v in present})
    if not present:
        return None
    if m.agg in ("min", "max"):
        numbers = [_number(v) for v in present]
        if all(n is not None for n in numbers):
            return (min if m.agg == "min" else max)(numbers)  # type: ignore[type-var]
        return (min if m.agg == "min" else max)(str(v) for v in present)
    numbers = [_number(v) for v in present]
    total = sum((n for n in numbers if n is not None), Decimal(0))
    return total if m.agg == "sum" else total / len(numbers)


def _close(want: object, got: JsonValue) -> bool:
    """A recomputed measure against the published one. A decimal the run wrote (a string)
    has the scale Spark gave it, rounded half up: the recomputed value is rounded the same way
    and must then be equal. Anything else numeric within a relative 1e-9."""
    if want is None or got is None:
        return want is None and got is None
    a, b = _number(want), _number(got)
    if a is None or b is None:
        return want == got
    if isinstance(got, str):
        exponent = b.as_tuple().exponent
        if isinstance(exponent, int) and exponent < 0:
            return a.quantize(Decimal(1).scaleb(exponent), rounding=ROUND_HALF_UP) == b
        return a == b
    return abs(a - b) <= Decimal("1e-9") * max(Decimal(1), abs(a))


# --- injected faults ---------------------------------------------------------------------------

PARSE_RULE = "parse_error"
TRANSFORM_FAILED = "transform_failed:"


def score_faults(
    faults: Faults,
    injected: Sequence[InjectedRecord],
    ingest_ids: Mapping[str, str],
    observed: Observed,
    table_status: Mapping[str, str],
    rules: Sequence[QualityRule],
    mapping_ids: Mapping[str, str],
) -> dict[str, Score]:
    """Recall per fault category. An injected record is caught only when every row it gave
    in the target entity has the expected outcome by the expected rule, and every table the
    fault should block is blocked:

    - a quality rule kind: a declared rule of that kind on the target column;
    - `parse`: a failed transform of the target column's own mapping
      (`transform_failed:<mapping id>:<op>`), never another column's;
    - `dedup`: the copy's rows are all deduplicated and the original it copies was kept.

    `ingest_ids` maps positions (each injected record's and each duplicate's original) to
    ingest ids; `mapping_ids` maps `entity.column` to the evaluated spec's mapping id."""
    unmeasured = [f.id for f in faults.faults if f.expected_outcome == "warned"]
    if unmeasured:
        raise ValueError(
            "warned outcomes are not measured yet (rule results, not rows): "
            + ", ".join(unmeasured)
        )
    by_id = {f.id: f for f in faults.faults}
    caught: dict[str, list[bool]] = {c: [] for c in FAULT_CATEGORIES}
    failures: dict[str, list[str]] = {c: [] for c in FAULT_CATEGORIES}
    for record in injected:
        fault = by_id[record.fault_id]
        why = _fault_missed(fault, record, observed, ingest_ids, table_status, rules, mapping_ids)
        caught[fault.category].append(why is None)
        if why is not None:
            failures[fault.category].append(f"{fault.id} at {record.position}: {why}")
    return {c: Score(sum(caught[c]), len(caught[c]), tuple(failures[c])) for c in FAULT_CATEGORIES}


def _fault_missed(
    fault: Fault,
    record: InjectedRecord,
    observed: Observed,
    ingest_ids: Mapping[str, str],
    table_status: Mapping[str, str],
    rules: Sequence[QualityRule],
    mapping_ids: Mapping[str, str],
) -> str | None:
    entity = str(fault.target).split(".")[0]
    unblocked = [t for t in fault.expected_blocked_tables if table_status.get(t) != "blocked"]
    if unblocked:
        return f"not blocked: {', '.join(unblocked)}"
    if fault.expected_outcome == "table_failed":
        return None if table_status.get(entity) == "failed" else f"{entity} did not fail"
    rows = observed.get(entity, {}).get(ingest_ids[record.position], ())
    if not rows:
        return f"no row in {entity}"
    got = "; ".join(f"{r.disposition} {list(r.rule_ids)}" for r in rows)
    if fault.expected_outcome == "deduplicated":
        if any(r.disposition != "deduplicated" for r in rows):
            return f"copy gave {got}, not only deduplicated rows"
        kept = observed.get(entity, {}).get(ingest_ids[record.original], ())
        if not any(r.disposition == "loaded" for r in kept):
            return f"the original at {record.original} was not kept"
        return None
    if fault.expected_rule == "parse":
        mapping_id = mapping_ids.get(str(fault.target))
        if mapping_id is None:
            return f"the evaluated spec has no mapping for {fault.target}"
        prefix = f"{TRANSFORM_FAILED}{mapping_id}:"
        expected = lambda rid: rid.startswith(prefix)  # noqa: E731
    else:
        ids = {
            r.rule_id
            for r in rules
            if r.kind == fault.expected_rule and str(r.target) == str(fault.target)
        }
        expected = ids.__contains__
    if all(r.disposition == "quarantined" and any(expected(i) for i in r.rule_ids) for r in rows):
        return None
    return f"want quarantined by {fault.expected_rule}, got {got}"


def score_unaffected(
    clean: Observed,
    clean_ids: Mapping[str, str],
    faulted: Observed,
    faulted_ids: Mapping[str, str],
    touched: Collection[str],
) -> Score:
    """Of the records no fault touched (by position, present in both batches), how many gave
    exactly the rows they gave in the clean run, in every entity: the faults' unintended
    effects on their neighbours. A duplicate's original is touched: dedup may move its rows.
    Compared in the entities both runs published: a table one run did not publish says nothing
    about any one record, and the run's table outcomes report it."""
    entities = sorted(set(clean) & set(faulted))
    same = 0
    failures: list[str] = []
    positions = sorted(p for p in clean_ids if p in faulted_ids and p not in touched)
    for position in positions:
        changed = [
            e
            for e in entities
            if _rows_of(clean, e, clean_ids[position])
            != _rows_of(faulted, e, faulted_ids[position])
        ]
        if changed:
            failures.append(f"{position}: rows changed in {', '.join(changed)}")
        else:
            same += 1
    return Score(same, len(positions), tuple(failures))


def _rows_of(observed: Observed, entity: str, ingest_id: str) -> list[tuple]:
    return [
        (r.disposition, json.dumps(dict(r.values), sort_keys=True), tuple(sorted(r.rule_ids)))
        for r in observed.get(entity, {}).get(ingest_id, ())
    ]


# --- drift -------------------------------------------------------------------------------------


def score_drift(
    scenarios: DriftScenarios, reports: Mapping[str, DriftReport | None]
) -> tuple[Score, Score]:
    """Per scenario: whether its verdict is the expected one, and whether its verdict, path
    changes and blocked tables all are. Expected rename candidates must be among those
    reported. A scenario with no report is wrong on both."""
    verdicts: list[str] = []
    full: list[str] = []
    for s in scenarios.scenarios:
        report = reports.get(s.id)
        if report is None:
            verdicts.append(f"{s.id}: no drift report")
            full.append(f"{s.id}: no drift report")
            continue
        if report.verdict != s.expected_verdict:
            verdicts.append(f"{s.id}: verdict {report.verdict}, want {s.expected_verdict}")
        problems = []
        if report.verdict != s.expected_verdict:
            problems.append(f"verdict {report.verdict}")
        want = {(str(c.path), c.change) for c in s.expected_changes}
        got = {(c.path, c.change) for c in report.changes}
        if want != got:
            problems.append(f"changes {sorted(got)}, want {sorted(want)}")
        if set(report.blocked_tables) != set(s.expected_blocked_tables):
            problems.append(
                f"blocked {sorted(report.blocked_tables)}, want {sorted(s.expected_blocked_tables)}"
            )
        renames = {(r.removed, r.added) for r in report.rename_candidates}
        missing = [
            f"{r.removed} -> {r.added}"
            for r in s.expected_rename_candidates
            if (str(r.removed), str(r.added)) not in renames
        ]
        if missing:
            problems.append(f"rename candidates missing: {', '.join(missing)}")
        if problems:
            full.append(f"{s.id}: {'; '.join(problems)}")
    n = len(scenarios.scenarios)
    return (
        Score(n - len(verdicts), n, tuple(verdicts)),
        Score(n - len(full), n, tuple(full)),
    )


# --- error recall and flag precision -----------------------------------------------------------

FLAGGED = frozenset({"needs_review", "blocked"})


def simulated_review(
    labels: ReferenceMappings,
    spec: MigrationSpec,
    source_types: Mapping[str, str],
    *,
    unsupported: Collection[str] = (),
) -> tuple[Score, Score]:
    """Error recall and flag precision of an assisted-mode spec, the labels playing the
    reviewer (simulated, oracle review). Recall: flagged errors of all errors; precision:
    flagged errors of all flags. Either is undefined (denominator 0) when there is nothing to
    divide by, and is reported so.

    - An error is a labelled column the proposal gets wrong (`proposal_of`, so a blocked
      mapping is judged on what L4 proposed, not on being blocked).
    - A flag is a mapping routed to review or blocked rather than provisionally accepted; a
      blocked right proposal is a false flag, a blocked wrong one a caught error.
    - A labelled column with no mapping object at all is an error when the label expects a
      mapping, and it is never flagged: review lists mappings, so nothing surfaces it. When the
      label expects no mapping (`no_match`, or unsupported on this source) it is right, and
      there is nothing to flag."""
    mappings = {m.target: m for m in spec.mappings}
    errors: list[str] = []
    flags: list[str] = []
    missed: list[str] = []
    false_flags: list[str] = []
    for label in labels.mappings:
        mapping = mappings.get(label.target)
        if mapping is None:
            if not (label.no_match or label.id in unsupported):
                errors.append(label.id)
                missed.append(f"{label.id}: no mapping for {label.target}, so never reviewed")
            continue
        wrong = not mapping_correct(
            label, proposal_of(mapping), source_types, unsupported=label.id in unsupported
        )
        flagged = mapping.review.status in FLAGGED
        if wrong:
            errors.append(label.id)
            if not flagged:
                missed.append(f"{label.id}: wrong but {mapping.review.status}")
        if flagged:
            flags.append(label.id)
            if not wrong:
                false_flags.append(f"{label.id}: right but {mapping.review.status}")
    caught = len(errors) - len(missed)
    return (
        Score(caught, len(errors), tuple(missed)),
        Score(caught, len(flags), tuple(false_flags)),
    )


# --- the agent's own design (ADR-0025, change 1) -----------------------------------------------
#
# A reference column and an agent column correspond by semantic identity: corresponding
# entities (root to root, an exploded entity to the one exploding the same path), the same
# source path, and the same extracted key (the `get_field` path of the column's chain). The
# key tells apart several columns taken from one embedded structure; an agent column that reads
# such a structure but extracts no key ("opaque") matches no keyed reference column. The
# agent's path is L2's (its `source_hints`); its key is L4's (the design records no keys).


INTEGRAL = frozenset({"tinyint", "smallint", "int", "bigint"})


def type_family(kind: str) -> str:
    """Integral, fractional, or the type itself (string, boolean, date, timestamp), element by
    element for arrays: `double` and `decimal(2,1)` share a family, `string` and `boolean` do
    not."""
    if array := re.fullmatch(r"array<(.+)>", kind):
        return f"array<{type_family(array[1])}>"
    if kind in INTEGRAL:
        return "integral"
    if kind in ("float", "double") or kind.startswith("decimal"):
        return "fractional"
    return kind


def extracted_key(chain: Sequence[object]) -> tuple[str, ...]:
    """The key path a chain reads out of a structure: every `get_field` path, in order."""
    return tuple(key for call in chain if isinstance(call, GetField) for key in call.path)


@dataclass(frozen=True)
class ColumnMatch:
    """One reference column and the agent column that corresponds to it, if any (`why` says
    why none does)."""

    reference: str  # entity.column, reference names
    reference_type: str
    key: tuple[str, ...]
    agent: str | None = None  # entity.column, agent names
    agent_type: str | None = None
    why: str = ""


@dataclass(frozen=True)
class Correspondence:
    """The agent's design read against the reference: entities, then one match per reference
    column the profile can fill. A reference column the profile cannot fill (a benchmark
    `unsupported`, or a `no_match` label) is left out of every denominator and named."""

    entities: Mapping[str, str]  # reference entity -> agent entity
    matches: tuple[ColumnMatch, ...]
    not_applicable: Mapping[str, str] = field(default_factory=dict)  # target -> why
    unmatched_agent_entities: tuple[str, ...] = ()


def _signature(entity: Entity) -> tuple[str, ...]:
    source = entity.row_source
    return ("explode", str(source.path)) if isinstance(source, ExplodeRowSource) else ("root",)


def _accepted_paths(label: ReferenceMapping) -> frozenset[str]:
    """The source paths a column may read to correspond to `label`: the label's first path and
    each alternative's (whatever the source types: matching does not judge the chain)."""
    firsts = [label.source_paths, *(a.source_paths for a in label.alternatives)]
    return frozenset(str(paths[0]) for paths in firsts if paths)


def correspond(
    labels: ReferenceMappings, reference: MigrationSpec, agent: MigrationSpec
) -> Correspondence:
    """Match `agent` (its design and its mappings' chains) against `reference`, the benchmark's
    executable spec for the profile (the reference design, and a chain or `unsupported` per
    label)."""
    ref_mappings = {m.target: m for m in reference.mappings}
    agent_mappings = {m.target: m for m in agent.mappings}
    dispositions = agent.source_dispositions
    labelled = {label.target: label for label in labels.mappings}

    def agent_key(target: str) -> tuple[str, ...]:
        mapping = agent_mappings.get(target)
        if mapping is None or mapping.unsupported is not None:
            return ()
        return extracted_key(mapping.transform)

    wanted: list[tuple[Entity, str, frozenset[str], tuple[str, ...], str]] = []
    not_applicable: dict[str, str] = {}
    for entity in reference.design.entities:
        for column in entity.columns:
            target = f"{entity.name}.{column.name}"
            label = labelled.get(target)
            mapping = ref_mappings.get(target)
            if label is None or label.no_match:
                not_applicable[target] = "no source (no_match label)"
            elif mapping is None or mapping.unsupported is not None:
                why = mapping.unsupported if mapping is not None else None
                not_applicable[target] = why or "no reference mapping"
            else:
                key = extracted_key(mapping.transform)
                wanted.append((entity, column.name, _accepted_paths(label), key, column.type))

    def matches_in(agent_entity: Entity | None, want) -> ColumnMatch:
        entity, name, paths, key, kind = want
        base = ColumnMatch(reference=f"{entity.name}.{name}", reference_type=kind, key=key)
        if agent_entity is None:
            return replace(base, why=f"no agent entity reads rows like {entity.name}")
        candidates = []
        reads_path = []
        for column in agent_entity.columns:
            target = f"{agent_entity.name}.{column.name}"
            if not paths & {str(h) for h in column.source_hints}:
                continue
            got = agent_key(target)
            if got == key:
                candidates.append(column)
            else:
                reads_path.append(f"{column.name} extracts {_key_text(got)}")
        if candidates:
            best = min(
                candidates,
                key=lambda c: (c.type != kind, type_family(c.type) != type_family(kind), c.name),
            )
            return replace(base, agent=f"{agent_entity.name}.{best.name}", agent_type=best.type)
        if reads_path:
            why = f"wants key {_key_text(key)}; " + "; ".join(reads_path)
        else:
            why = f"no column reads {' or '.join(sorted(paths))}" + _disposed(
                dispositions, paths, entity
            )
        return replace(base, why=why)

    entity_map: dict[str, str] = {}
    matches: list[ColumnMatch] = []
    for entity in reference.design.entities:
        mine = [w for w in wanted if w[0] is entity]
        candidates = [e for e in agent.design.entities if _signature(e) == _signature(entity)]
        best_entity, best = None, [matches_in(None, w) for w in mine]
        for candidate in sorted(candidates, key=lambda e: e.name):
            tried = [matches_in(candidate, w) for w in mine]
            if best_entity is None or sum(m.agent is not None for m in tried) > sum(
                m.agent is not None for m in best
            ):
                best_entity, best = candidate, tried
        if best_entity is not None:
            entity_map[entity.name] = best_entity.name
        matches += best
    used = set(entity_map.values())
    return Correspondence(
        entities=entity_map,
        matches=tuple(matches),
        not_applicable=not_applicable,
        unmatched_agent_entities=tuple(
            sorted(e.name for e in agent.design.entities if e.name not in used)
        ),
    )


def _key_text(key: tuple[str, ...]) -> str:
    return ".".join(key) if key else "no key"


def _disposed(dispositions: Sequence, paths: frozenset[str], entity: Entity) -> str:
    """Why a path nobody reads went unread, when a disposition says so."""
    explode = entity.row_source.path if isinstance(entity.row_source, ExplodeRowSource) else None
    for path in sorted(paths):
        segments = from_record_root(SpecPath.parse(path), explode).segments
        for d in dispositions:
            if segments[: len(d.path.segments)] == d.path.segments:
                return f" ({d.path} {d.status}: {d.reason})"
    return ""


@dataclass(frozen=True)
class DesignScore:
    """Design quality, one denominator for all three: the reference columns the profile can
    fill. A reference column with no corresponding agent column misses in each."""

    columns: Score
    types_exact: Score
    types_family: Score


def score_design(correspondence: Correspondence) -> DesignScore:
    matches = correspondence.matches
    total = len(matches)
    missing = tuple(f"{m.reference}: {m.why}" for m in matches if m.agent is None)
    exact = tuple(
        f"{m.reference}: want {m.reference_type}, got {m.agent} {m.agent_type}"
        for m in matches
        if m.agent is not None and m.agent_type != m.reference_type
    )
    family = tuple(
        f"{m.reference}: want {type_family(m.reference_type)}, got {m.agent} {m.agent_type}"
        for m in matches
        if m.agent is not None and type_family(m.agent_type or "") != type_family(m.reference_type)
    )
    return DesignScore(
        Score(total - len(missing), total, missing),
        Score(total - len(missing) - len(exact), total, missing + exact),
        Score(total - len(missing) - len(family), total, missing + family),
    )


_CONTAINERS = frozenset({"struct", "array"})


def source_coverage(
    spec: MigrationSpec, fields: Sequence[ContractPath], embedded: Collection[str]
) -> dict[str, Score]:
    """How the spec covers the source: reported, not scored right or wrong.

    `leaves_*`: of the contract's leaves, those read by a mapping and those under each
    disposition status (the spec's completed dispositions, each with its reason in the
    detail). `embedded_*`: of the paths whose strings hold a structure (`embedded`, from the
    profile), those whose keys a mapping extracts, those read as one opaque value, and those
    disposed of. An exclusion is never hidden: it is counted here whatever it did to
    `design.*`."""
    leaves = [f.path for f in fields if f.type not in _CONTAINERS]
    by_status: dict[str, list[str]] = {"unmapped": [], "excluded": [], "unsupported": []}
    disposed: dict[str, object] = {}
    for leaf in leaves:
        segments = SpecPath.parse(leaf).segments
        for d in spec.source_dispositions:
            if segments[: len(d.path.segments)] == d.path.segments:
                by_status[d.status].append(f"{leaf}: {d.reason}")
                disposed[leaf] = d
                break
    read = [leaf for leaf in leaves if leaf not in disposed]
    total = len(leaves)
    out = {"leaves_read": Score(len(read), total)}
    for status, detail in by_status.items():
        out[f"leaves_{status}"] = Score(len(detail), total, tuple(detail))

    keyed: dict[str, list[str]] = {}
    opaque: dict[str, list[str]] = {}
    mappings = {m.target: m for m in spec.mappings}
    for entity in spec.design.entities:
        explode = (
            entity.row_source.path if isinstance(entity.row_source, ExplodeRowSource) else None
        )
        for column in entity.columns:
            target = f"{entity.name}.{column.name}"
            mapping = mappings.get(target)
            key = () if mapping is None or mapping.unsupported else extracted_key(mapping.transform)
            for hint in column.source_hints:
                path = str(from_record_root(hint, explode))
                if path in embedded:
                    (keyed if key else opaque).setdefault(path, []).append(target)
    paths = sorted(embedded)
    extracted = [p for p in paths if p in keyed]
    as_one = [
        f"{p}: read whole by {', '.join(opaque[p])}"
        for p in paths
        if p in opaque and p not in keyed
    ]
    gone = [
        f"{p}: {disposed[p].status}: {disposed[p].reason}"  # type: ignore[attr-defined]
        for p in paths
        if p not in keyed and p not in opaque and p in disposed
    ]
    out["embedded_extracted"] = Score(len(extracted), len(paths))
    out["embedded_opaque"] = Score(len(as_one), len(paths), tuple(as_one))
    out["embedded_disposed"] = Score(len(gone), len(paths), tuple(gone))
    return out


def translate_observed(observed: Observed, correspondence: Correspondence) -> Observed:
    """The agent run's rows under reference names, for golden-record scoring: each reference
    entity takes its corresponding agent entity's rows, holding only the columns that
    correspond (a reference column with none is absent, so its golden cells miss). Agent
    entities with no reference counterpart are left out (`unmatched_agent_entities`)."""
    renames: dict[str, dict[str, str]] = {}
    for m in correspondence.matches:
        if m.agent is None:
            continue
        ref_entity, ref_column = m.reference.split(".", 1)
        agent_entity, agent_column = m.agent.split(".", 1)
        if correspondence.entities.get(ref_entity) == agent_entity:
            renames.setdefault(ref_entity, {})[agent_column] = ref_column
    out: dict[str, dict[str, list[ObservedRow]]] = {}
    for ref_entity, agent_entity in correspondence.entities.items():
        names = renames.get(ref_entity, {})
        out[ref_entity] = {
            ingest_id: [
                ObservedRow(
                    row.disposition,
                    {names[k]: v for k, v in row.values.items() if k in names},
                    row.rule_ids,
                )
                for row in rows
            ]
            for ingest_id, rows in observed.get(agent_entity, {}).items()
        }
    return out


def without_columns(golden: GoldenRecords, targets: Collection[str]) -> tuple[GoldenRecords, int]:
    """`golden` with every cell of these columns (`entity.column`) made don't care, and how
    many cells that took out: for columns the source cannot fill, which an agent design may
    rightly leave out, so their expected nulls are not scored as its misses."""
    removed = 0
    records = []
    for record in golden.records:
        expected = {}
        for entity, rows in record.expected.items():
            kept = []
            for row in rows:
                values = dict(row.values)
                for column, value in row.values.items():
                    if f"{entity}.{column}" in targets and value != DONT_CARE:
                        values[column] = DONT_CARE
                        removed += row.disposition != "deduplicated"  # a dropped row's values
                kept.append(row.model_copy(update={"values": values}))  # were never scored
            expected[entity] = tuple(kept)
        records.append(record.model_copy(update={"expected": expected}))
    return golden.model_copy(update={"records": tuple(records)}), removed
