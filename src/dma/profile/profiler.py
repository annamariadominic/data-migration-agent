"""The profiler: pure-Python stats on the design sample (ADR-0003), on the contract's paths.

The contract gives the paths and their types (one type system); the profiler only reads the
sampled records' values. Values at a path are gathered the way `infer_schema` reads them: a key
of a missing or null struct is a null value, and an array segment (`x[]`) yields one value per
element of each non-null array. So a root path has one value per record and an element path one
per element.
"""

from __future__ import annotations

import ast
import hashlib
import json
import random
import re
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from typing import Any, NamedTuple, Protocol

from dma.profile.models import (
    CandidateKey,
    Embedded,
    PathProfile,
    PatternCount,
    SampleProfile,
    ScalarEncoding,
    ValueCount,
)
from dma.spec.paths import ELEMENT, Segment, SpecPath

PROFILER_VERSION = "2"  # 2: scalar_encoding (ADR-0025)

CONTAINER_TYPES = frozenset({"struct", "array"})
# Never offered as keys: a float compares badly and a boolean has two values.
_NON_KEY_TYPES = frozenset({"double", "float", "boolean"})
EMBEDDED_MIN_SHARE = 0.5  # of non-null string values parsing as an object or array
LITERAL_MAX_CHARS = 10_000  # longer strings are not tried as Python literals
EMBEDDED_MAX_KEYS = 50
VALUE_MAX_CHARS = 200  # top values stored longer than this are cut
PATTERN_MAX_CHARS = 40


class FieldLike(Protocol):
    @property
    def path(self) -> str: ...
    @property
    def type(self) -> str: ...
    @property
    def all_null(self) -> bool: ...


class ContractPath(NamedTuple):
    path: str
    type: str
    all_null: bool


def profile_id(batch_id: str, sample_size: int, seed: int, top_k: int) -> str:
    """16 hex chars of the sha256 of batch, profiler version and profiling config."""
    identity = {
        "batch_id": batch_id,
        "profiler_version": PROFILER_VERSION,
        "sample_size": sample_size,
        "seed": seed,
        "top_k": top_k,
    }
    canonical = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def design_sample(raws: Iterable[str], size: int, seed: int) -> list[dict]:
    """A seeded reservoir sample of `size` records from parseable raw records in batch order,
    returned in batch order. The same records and seed always give the same sample."""
    return [json.loads(raw) for _, raw in _reservoir(raws, size, seed)]


def _reservoir(raws: Iterable[str], size: int, seed: int) -> list[tuple[int, str]]:
    """(batch position, raw) of the design sample, in batch order."""
    if size < 1:
        raise ValueError("the design sample needs at least one record")
    rng = random.Random(seed)
    reservoir: list[tuple[int, str]] = []
    for i, raw in enumerate(raws):
        if i < size:
            reservoir.append((i, raw))
        else:
            j = rng.randrange(i + 1)
            if j < size:
                reservoir[j] = (i, raw)
    return sorted(reservoir)


VALIDATION_EDGE_CASES = 50
"""At most this many records outside the design sample join it as edge cases."""


def validation_sample(
    raws: Callable[[], Iterable[str]],
    size: int,
    seed: int,
    key_paths: Iterable[SpecPath],
    value_paths: Iterable[SpecPath],
    max_edge_cases: int = VALIDATION_EDGE_CASES,
    positions: list[int] | None = None,
) -> tuple[list[str], int]:
    """The design sample plus edge cases from the rest of the batch, as raw records in batch
    order, and how many edge cases joined. `raws` gives a fresh pass over the batch each call.
    When `positions` is given, the edge cases' positions in the result are appended to it.

    Edge cases, in this order until `max_edge_cases`: for each key path, the first record
    whose value there is missing or null; for each value path, the records holding its
    smallest and largest number and its smallest and largest string (each kind on its own,
    so a path mixing them keeps both). Paths through an array element are skipped."""
    sample = _reservoir(raws(), size, seed)
    taken = {i for i, _ in sample}
    keys = [p.segments for p in key_paths if ELEMENT not in p.segments]
    values = [p.segments for p in value_paths if ELEMENT not in p.segments]
    missing: dict[tuple, int] = {}
    # extrema per path and kind: numbers compare with numbers, strings with strings, so a
    # path holding both keeps the smallest and largest of each (a string among numbers is
    # what the type check needs to see)
    low: dict[tuple, tuple[Any, int]] = {}
    high: dict[tuple, tuple[Any, int]] = {}
    for i, raw in enumerate(raws()):
        if i in taken:
            continue
        record = json.loads(raw)
        for path in keys:
            if path not in missing and _values_at([record], path)[0] is None:
                missing[path] = i
        for path in values:
            value = _values_at([record], path)[0]
            if isinstance(value, bool) or not isinstance(value, int | float | str):
                continue
            slot = (path, isinstance(value, str))
            if slot not in low or value < low[slot][0]:
                low[slot] = (value, i)
            if slot not in high or value > high[slot][0]:
                high[slot] = (value, i)
    edges: list[int] = []
    for i in [missing[p] for p in keys if p in missing] + [
        best[(p, kind)][1]
        for p in values
        for kind in (False, True)
        for best in (low, high)
        if (p, kind) in best
    ]:
        if i not in edges and len(edges) < max_edge_cases:
            edges.append(i)
    wanted = set(edges)
    extra = [(i, raw) for i, raw in enumerate(raws()) if i in wanted] if wanted else []
    ordered = sorted(sample + extra)
    if positions is not None:
        positions.extend(n for n, (i, _) in enumerate(ordered) if i in wanted)
    return [raw for _, raw in ordered], len(extra)


def profile_records(
    records: Sequence[dict], fields: Iterable[FieldLike], top_k: int = 5
) -> SampleProfile:
    """Profile `records` on each contract field, in the contract's order."""
    fields = list(fields)
    segments = {f.path: SpecPath.parse(f.path).segments for f in fields}
    profiles = [_profile_path(f, segments[f.path], records, segments, top_k) for f in fields]
    return SampleProfile(
        record_count=len(records),
        paths=tuple(profiles),
        candidate_keys=tuple(_candidate_keys(profiles, segments)),
    )


def _profile_path(
    field: FieldLike,
    path: tuple[Segment, ...],
    records: Sequence[dict],
    all_paths: dict[str, tuple[Segment, ...]],
    top_k: int,
) -> PathProfile:
    values = _values_at(records, path)
    present = [v for v in values if v is not None]
    container = field.type in CONTAINER_TYPES
    counts = None if container else Counter(_canonical(v) for v in present)
    strings = [v for v in present if isinstance(v, str)]
    return PathProfile(
        path=field.path,
        type=field.type,
        all_null=field.all_null,
        count=len(values),
        null_count=len(values) - len(present),
        null_rate=(len(values) - len(present)) / len(values) if values else 0.0,
        distinct_count=None if counts is None else len(counts),
        top_values=() if counts is None else _top_values(counts, top_k),
        patterns=() if field.type != "string" else _patterns(strings, top_k),
        embedded=None if field.type != "string" else _embedded(strings, len(present)),
        element_paths=_element_paths(path, all_paths) if field.type == "array" else (),
        scalar_encoding=None if field.type != "string" else scalar_encoding(strings),
    )


def _values_at(records: Sequence[dict], path: tuple[Segment, ...]) -> list[Any]:
    values: list[Any] = list(records)
    for segment in path:
        if segment is ELEMENT:
            values = [e for v in values if isinstance(v, list) for e in v]
        else:
            values = [v.get(segment) if isinstance(v, dict) else None for v in values]
    return values


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _top_values(counts: Counter[str], top_k: int) -> tuple[ValueCount, ...]:
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:top_k]
    return tuple(ValueCount(value=_cut(json.loads(k)), count=n) for k, n in ranked)


def _cut(value: Any) -> Any:
    if isinstance(value, str) and len(value) > VALUE_MAX_CHARS:
        return value[: VALUE_MAX_CHARS - 1] + "…"
    return value


def pattern_of(text: str) -> str:
    """Letters become A or a, digits 9; other characters stay. Cut at 40 characters."""
    out = "".join(
        "A" if c.isupper() else "a" if c.isalpha() else "9" if c.isdigit() else c for c in text
    )
    return out if len(out) <= PATTERN_MAX_CHARS else out[: PATTERN_MAX_CHARS - 1] + "…"


def _patterns(strings: list[str], top_k: int) -> tuple[PatternCount, ...]:
    counts = Counter(pattern_of(s) for s in strings)
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:top_k]
    return tuple(PatternCount(pattern=p, count=n) for p, n in ranked)


def _embedded(strings: list[str], non_null: int) -> Embedded | None:
    """Flag a string path when most of its `non_null` values are strings that parse as a JSON
    or Python-literal object or array. Python literals are read with ast.literal_eval only,
    never eval."""
    if not strings:
        return None
    formats: Counter[str] = Counter()
    keys: set[str] = set()
    for text in strings:
        parsed = _parse_embedded(text)
        if parsed is None:
            continue
        kind, value = parsed
        formats[kind] += 1
        if isinstance(value, dict):
            keys.update(str(k) for k in value)
    parsed_count = sum(formats.values())
    share = parsed_count / non_null
    if share < EMBEDDED_MIN_SHARE:
        return None
    kind = "json" if formats["json"] >= formats["python_literal"] else "python_literal"
    return Embedded(
        format=kind,
        share=round(share, 4),
        keys=tuple(sorted(keys)[:EMBEDDED_MAX_KEYS]),
    )


def _parse_embedded(text: str) -> tuple[str, Any] | None:
    stripped = text.strip()
    if not stripped or stripped[0] not in "{[":
        return None
    try:
        value = json.loads(stripped)
    except (ValueError, RecursionError):  # RecursionError: nesting deeper than the stack
        pass
    else:
        return ("json", value) if isinstance(value, dict | list) else None
    if len(stripped) > LITERAL_MAX_CHARS:
        return None
    try:
        value = ast.literal_eval(stripped)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return None
    return ("python_literal", value) if isinstance(value, dict | list) else None


_BOOLEAN_LITERALS = frozenset({"True", "False", "true", "false"})
_NULL_LITERALS = frozenset({"None", "null"})
_QUOTED = re.compile(r"u?'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"")
_INTEGER = re.compile(r"[+-]?\d+")
_DECIMAL = re.compile(r"[+-]?(?:\d+\.\d*|\.\d+|\d+(?=[eE]))(?:[eE][+-]?\d+)?")
FIXED_WIDTH_MIN_SHARE = 0.95
_EXACT_INTEGER = 2**53


def scalar_encoding(strings: Sequence[str]) -> ScalarEncoding | None:
    """How `strings` (a path's non-null string values) spell scalars. Quoted strings are
    confirmed with ast.literal_eval, length-capped, never eval; nothing else is evaluated."""
    if not strings:
        return None
    counts: Counter[str] = Counter()
    lengths: Counter[int] = Counter()
    leading = beyond = 0
    quoted_inner: set[str] = set()
    bare: set[str] = set()
    for text in strings:
        kind = _scalar_class(text)
        counts[kind] += 1
        if kind != "empty":
            lengths[len(text)] += 1
        if kind == "integer":
            digits = text.lstrip("+-")
            leading += len(digits) > 1 and digits[0] == "0"
            beyond += abs(int(text)) > _EXACT_INTEGER
        elif kind == "quoted":
            inner = ast.literal_eval(text)  # _scalar_class confirmed it is a string literal
            quoted_inner.add(inner)
        elif kind == "plain":
            bare.add(text)
    n = len(strings)
    width, most = lengths.most_common(1)[0] if lengths else (0, 0)
    non_empty = n - counts["empty"]

    def share(kind: str) -> float:
        return round(counts[kind] / n, 4)

    return ScalarEncoding(
        boolean_literal=share("boolean_literal"),
        null_literal=share("null_literal"),
        empty=share("empty"),
        quoted=share("quoted"),
        integer=share("integer"),
        decimal=share("decimal"),
        leading_zero=round(leading / counts["integer"], 4) if counts["integer"] else 0.0,
        fixed_width=width if non_empty > 1 and most / non_empty >= FIXED_WIDTH_MIN_SHARE else None,
        beyond_exact=beyond > 0,
        mixed_quoting=bool(quoted_inner & bare),
    )


def _scalar_class(text: str) -> str:
    if not text.strip():
        return "empty"
    if text in _BOOLEAN_LITERALS:
        return "boolean_literal"
    if text in _NULL_LITERALS:
        return "null_literal"
    if len(text) <= LITERAL_MAX_CHARS and _QUOTED.fullmatch(text):
        try:
            if isinstance(ast.literal_eval(text), str):
                return "quoted"
        except (ValueError, SyntaxError, MemoryError, RecursionError):
            pass
    if _INTEGER.fullmatch(text):
        return "integer"
    if _DECIMAL.fullmatch(text):
        return "decimal"
    return "plain"


def _element_paths(
    path: tuple[Segment, ...], all_paths: dict[str, tuple[Segment, ...]]
) -> tuple[str, ...]:
    """What one element of the array at `path` holds: the element's own fields, or the
    element path itself when its elements are scalars or arrays."""
    element = (*path, ELEMENT)
    children = sorted(
        text
        for text, segs in all_paths.items()
        if len(segs) == len(element) + 1 and segs[: len(element)] == element
    )
    if children:
        return tuple(children)
    return tuple(text for text, segs in all_paths.items() if segs == element)


def _row_level(path: tuple[Segment, ...]) -> str:
    """`root`, or the path up to its last array element: the rows an explode would give."""
    last = max((i for i, s in enumerate(path) if s is ELEMENT), default=None)
    return "root" if last is None else str(SpecPath(path[: last + 1]))


def _candidate_keys(
    profiles: list[PathProfile], segments: dict[str, tuple[Segment, ...]]
) -> list[CandidateKey]:
    keys = [
        CandidateKey(row_level=_row_level(segments[p.path]), path=p.path)
        for p in profiles
        if p.type not in CONTAINER_TYPES
        and p.type not in _NON_KEY_TYPES
        and p.count > 1
        and p.null_count == 0
        and p.distinct_count == p.count
    ]
    return sorted(keys, key=lambda k: (k.row_level != "root", k.row_level, k.path))
