"""Operator calls as they appear in a spec: a discriminated union on `op` (ADR-0008).

Each call carries its own typed arguments. Type rules, lossy and intentional-null flags belong
to the app registry below; `dma.runtime.ops` stays pure PySpark, and a parity test keeps the two
in step. T17 added the nested-data operators; T31 adds the rest.

A chain's input is its mapping's first source path; a multi-input operator (`coalesce`) takes
every source path and must come first. Types are Spark type strings (`dma.spec.types`).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import Field

from dma.spec.base import Scalar, StrictModel
from dma.spec.names import ColumnType
from dma.spec.types import Array, Map, Struct, canonical, parse_type
from dma.spec.types import Scalar as ScalarType


class Identity(StrictModel):
    op: Literal["identity"] = "identity"


class Cast(StrictModel):
    op: Literal["cast"] = "cast"
    to: ColumnType


class Trim(StrictModel):
    op: Literal["trim"] = "trim"


class HtmlUnescape(StrictModel):
    """Decode HTML character references (`&amp;`, `&#39;`, `&eacute;`) to the characters."""

    op: Literal["html_unescape"] = "html_unescape"


class NullIf(StrictModel):
    """Null out the listed values. Intentionally null-producing."""

    op: Literal["null_if"] = "null_if"
    values: tuple[Scalar, ...] = Field(min_length=1)


class ToBoolean(StrictModel):
    """Map strings to booleans; `None` means the runtime's default vocabulary."""

    op: Literal["to_boolean"] = "to_boolean"
    true_values: tuple[str, ...] | None = None
    false_values: tuple[str, ...] | None = None


class SplitToArray(StrictModel):
    """Split a delimited string into an array of trimmed, non-empty parts."""

    op: Literal["split_to_array"] = "split_to_array"
    delimiter: str = Field(min_length=1)


class ParseEmbedded(StrictModel):
    """Parse a string holding a structure: JSON, or a Python literal (read by a length-capped
    literal evaluator, never `eval`). `ddl` is the Spark type to read it as; keys of a struct
    that `ddl` leaves out are listed in the entity's `_unknown_keys` diagnostic column."""

    op: Literal["parse_embedded"] = "parse_embedded"
    format: Literal["json", "python_literal"]
    ddl: str = Field(min_length=1)


class GetField(StrictModel):
    """Read a field of a struct, or a key of a map, by its keys from the outside in. A field
    that is absent or null gives null: that is a value, not a failure."""

    op: Literal["get_field"] = "get_field"
    path: tuple[str, ...] = Field(min_length=1)


class ParseTimestamp(StrictModel):
    """Read a string as a timestamp with the first of `formats` (Spark datetime patterns) that
    fits; a string no format fits fails."""

    op: Literal["parse_timestamp"] = "parse_timestamp"
    formats: tuple[Annotated[str, Field(min_length=1)], ...] = Field(min_length=1)


class MapValues(StrictModel):
    """Replace each listed string with its value; any other string becomes `default`. A null
    default makes unlisted values null on purpose."""

    op: Literal["map_values"] = "map_values"
    mapping: dict[str, Scalar] = Field(min_length=1)
    default: Scalar | None = None


class RegexExtract(StrictModel):
    """The `group` of the first match of `pattern`; a string it does not match fails."""

    op: Literal["regex_extract"] = "regex_extract"
    pattern: str = Field(min_length=1)
    group: int = Field(default=1, ge=0)


class Coalesce(StrictModel):
    """The first non-null of the mapping's source paths. Multi-input: it comes first."""

    op: Literal["coalesce"] = "coalesce"


OperatorCall = Annotated[
    Identity
    | Cast
    | Trim
    | HtmlUnescape
    | NullIf
    | ToBoolean
    | SplitToArray
    | ParseEmbedded
    | GetField
    | ParseTimestamp
    | MapValues
    | RegexExtract
    | Coalesce,
    Field(discriminator="op"),
]


# --- The app registry (ADR-0008) --------------------------------------------------------------
#
# Types are Spark simple strings, as in the contract (`string`, `bigint`, ...; `struct` and
# `array` for containers). The registry decides which input types each operator accepts and
# what it produces; ops.py only implements them.

_NUMERIC = re.compile(r"tinyint|smallint|int|bigint|float|double|decimal\(\d+,\d+\)")
_SCALAR = re.compile(rf"string|boolean|date|timestamp|{_NUMERIC.pattern}")
_ARRAY_OF_SCALAR = re.compile(rf"array<(?:{_SCALAR.pattern})>")


_INTEGRAL = frozenset({"tinyint", "smallint", "int", "bigint"})


def _scalar(kind: str) -> bool:
    return _SCALAR.fullmatch(kind) is not None


def _string(kind: str) -> bool:
    return kind == "string"


def _same(kind: str, call: object) -> str:
    return kind


def _null_if_findings(kind: str, call: NullIf) -> list[str]:
    values = call.values
    if kind == "string":
        ok, what = all(isinstance(v, str) for v in values), "strings"
    elif kind == "boolean":
        ok, what = all(isinstance(v, bool) for v in values), "booleans"
    elif kind in _INTEGRAL:
        ok = all(
            isinstance(v, int | float) and not isinstance(v, bool) and float(v).is_integer()
            for v in values
        )
        what = "whole numbers"
    elif _NUMERIC.fullmatch(kind):
        ok = all(isinstance(v, int | float) and not isinstance(v, bool) for v in values)
        what = "numbers"
    else:
        ok, what = all(isinstance(v, str) for v in values), "strings"
    return [] if ok else [f"null_if values must be {what} for a {kind} input"]


def _cast_findings(kind: str, call: Cast) -> list[str]:
    return [] if _scalar(call.to) else [f"cast cannot produce {call.to}; cast to a scalar type"]


def _value(kind: str) -> bool:
    """A scalar, or an array of scalars: what a column can hold."""
    return _scalar(kind) or _ARRAY_OF_SCALAR.fullmatch(kind) is not None


def _spelled_out(kind: object) -> bool:
    """Whether a type spells out everything inside it (no bare `struct` or `array`)."""
    if isinstance(kind, Struct):
        return kind.fields is not None and all(_spelled_out(t) for _, t in kind.fields)
    if isinstance(kind, Array):
        return kind.element is not None and _spelled_out(kind.element)
    if isinstance(kind, Map):
        return _spelled_out(kind.key) and _spelled_out(kind.value)
    return True


def _parse_embedded_findings(kind: str, call: ParseEmbedded) -> list[str]:
    try:
        target = parse_type(call.ddl)
    except ValueError as exc:
        return [f"parse_embedded ddl: {exc}"]
    if not _spelled_out(target):
        return ["parse_embedded ddl must spell out every struct and array inside it"]
    if isinstance(target, Map) and target.key != ScalarType("string"):
        return ["parse_embedded can read maps with string keys only"]
    if call.format == "json" and isinstance(target, ScalarType):
        return ["parse_embedded reads JSON as a struct, map or array; for a scalar use cast"]
    return []


def _field_type(kind: str, call: GetField) -> str | None:
    """The type at `call.path` inside `kind`; None when a key is not there."""
    try:
        current = parse_type(kind)
    except ValueError:
        return None
    for key in call.path:
        if isinstance(current, Struct) and current.fields is not None:
            found = current.field(key)
        elif isinstance(current, Map) and current.key == ScalarType("string"):
            found = current.value
        else:
            return None
        if found is None:
            return None
        current = found
    return str(current)


def _readable(kind: str) -> bool:
    """A struct with its fields, or a map with string keys: what get_field reads."""
    try:
        parsed = parse_type(kind)
    except ValueError:
        return False
    if isinstance(parsed, Struct):
        return parsed.fields is not None
    return isinstance(parsed, Map) and parsed.key == ScalarType("string")


def _get_field_findings(kind: str, call: GetField) -> list[str]:
    if _field_type(kind, call) is None:
        return [f"get_field: {'.'.join(call.path)} is not a field of {kind}"]
    return []


def _literal_type(value: object) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "bigint"
    if isinstance(value, float):
        return "double"
    return "string"


def _map_values_type(call: MapValues) -> str | None:
    """The one type the values and default share; ints widen to double beside floats."""
    kinds = {_literal_type(v) for v in call.mapping.values()}
    if call.default is not None:
        kinds.add(_literal_type(call.default))
    if kinds == {"bigint", "double"}:
        return "double"
    return kinds.pop() if len(kinds) == 1 else None


def _map_values_findings(kind: str, call: MapValues) -> list[str]:
    if _map_values_type(call) is None:
        return ["map_values values and default must all be strings, all numbers or all booleans"]
    return []


# Spark runs Java regex. A pattern is checked with Python's re after a scan that refuses the
# syntax Python accepts and Java does not, and rewrites Java-only syntax Python cannot read.
_PYTHON_ONLY_FLAGS = re.compile(r"\(\?[a-zA-Z]*[aL][a-zA-Z]*[:)]")
_PYTHON_ONLY_STARTS = {
    "(?P<": "(?P<name>...) groups",
    "(?P=": "(?P=name) backreferences",
    "(?P>": "(?P>...) syntax",
    "(?#": "(?#...) comments",
    "(?(": "conditional groups (?(...)...)",
    "{,": "{,n} quantifiers (write {0,n})",
}
_JAVA_NAMED_GROUP = re.compile(r"\(\?<([A-Za-z][A-Za-z0-9]*)>")


def compile_pattern(pattern: str) -> re.Pattern[str]:
    """`pattern` compiled, for checking only (its group count, that it parses): Spark runs it
    with Java's regex. Syntax only Python accepts (`(?P...)`, `(?#...)`, conditionals, `{,n}`,
    `\\U` escapes, the `a` and `L` flags) is refused; Java's `(?<name>...)`, `\\k<name>` and
    `\\p{...}` classes are read as Python equivalents of the same group count. Raises re.error."""
    if _PYTHON_ONLY_FLAGS.search(pattern):
        raise re.error("the a and L flags are Python-only; Spark runs Java regex")
    out: list[str] = []
    depth = 0  # Java nests character classes
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if char == "\\":
            escape = pattern[i + 1 : i + 2]
            if escape == "U":
                raise re.error("\\U escapes are Python-only; Spark runs Java regex (use \\x{...})")
            unicode_class = re.match(r"\\[pP](\{[^}]*\}|[A-Za-z])", pattern[i:])
            backreference = re.match(r"\\k<([A-Za-z][A-Za-z0-9]*)>", pattern[i:])
            if unicode_class:  # a class of one character, for Python
                out.append("x")
                i += len(unicode_class.group(0))
            elif backreference:
                out.append(f"(?P={backreference.group(1)})")
                i += len(backreference.group(0))
            else:
                out.append(pattern[i : i + 2])
                i += 2
            continue
        if depth:
            depth += {"[": 1, "]": -1}.get(char, 0)
            out.append(char)
            i += 1
            continue
        for start, what in _PYTHON_ONLY_STARTS.items():
            if pattern.startswith(start, i):
                raise re.error(f"{what} are Python-only; Spark runs Java regex")
        if char == "[":
            depth = 1
        out.append(char)
        i += 1
    return re.compile(_JAVA_NAMED_GROUP.sub(r"(?P<\1>", "".join(out)))


# How many times in a row Spark's parser takes each pattern letter (probed on Spark 4.0);
# any other letter, or another count, fails the whole job.
_DATETIME_COUNTS: dict[str, frozenset[int]] = {
    **dict.fromkeys("a", frozenset({1})),
    **dict.fromkeys("dhkmsHK", frozenset({1, 2})),
    **dict.fromkeys("D", frozenset({1, 2, 3})),
    **dict.fromkeys("zGLM", frozenset(range(1, 5))),
    **dict.fromkeys("xXZ", frozenset(range(1, 6))),
    **dict.fromkeys("y", frozenset(range(1, 7))),
    **dict.fromkeys("S", frozenset(range(1, 10))),
    **dict.fromkeys("g", frozenset(range(1, 20))),
    **dict.fromkeys("vO", frozenset({1, 4})),
    **dict.fromkeys("V", frozenset({2})),
}


def _datetime_findings(kind: str, call: ParseTimestamp) -> list[str]:
    """Spark fails the whole job, not a row, on a pattern it cannot read: check each first."""
    findings = []
    for fmt in call.formats:
        unquoted = re.sub(r"'[^']*'", "", fmt)
        if "'" in unquoted:
            findings.append(f"parse_timestamp format {fmt!r} has an unclosed quote")
            continue
        for run in re.finditer(r"([A-Za-z])\1*", unquoted):
            if len(run.group(0)) not in _DATETIME_COUNTS.get(run.group(1), frozenset()):
                findings.append(
                    f"parse_timestamp format {fmt!r}: Spark cannot parse with {run.group(0)!r}"
                )
                break
    return findings


def _regex_findings(kind: str, call: RegexExtract) -> list[str]:
    try:
        groups = compile_pattern(call.pattern).groups
    except re.error as exc:
        return [f"regex_extract pattern does not compile: {exc}"]
    if call.group > groups:
        return [f"regex_extract group {call.group}, but the pattern has {groups} groups"]
    return []


@dataclass(frozen=True)
class RegisteredOperator:
    name: str
    args: type[StrictModel]
    accepts: Callable[[str], bool]
    output_type: Callable[[str, Any], str]
    lossy: bool
    intentional_null: bool
    catalogue: str
    example: dict[str, Any]
    check_args: Callable[[str, Any], list[str]] = lambda kind, call: []
    multi_input: bool = False  # takes every source path; must be a chain's first step
    intentional_null_when: Callable[[Any], bool] | None = None  # for this call's arguments

    def produces_null_on_purpose(self, call: Any) -> bool:
        """Whether a null output of `call` is intended, so not a failed step (ADR-0004)."""
        if self.intentional_null_when is not None:
            return self.intentional_null_when(call)
        return self.intentional_null


REGISTRY: dict[str, RegisteredOperator] = {
    entry.name: entry
    for entry in (
        RegisteredOperator(
            name="identity",
            args=Identity,
            accepts=lambda kind: _scalar(kind) or _ARRAY_OF_SCALAR.fullmatch(kind) is not None,
            output_type=_same,
            lossy=False,
            intentional_null=False,
            catalogue="Pass the value through unchanged.",
            example={"op": "identity"},
        ),
        RegisteredOperator(
            name="cast",
            args=Cast,
            accepts=_scalar,
            output_type=lambda kind, call: call.to,
            lossy=True,
            intentional_null=False,
            catalogue="Convert to another scalar type; a value that does not convert fails.",
            example={"op": "cast", "to": "double"},
            check_args=_cast_findings,
        ),
        RegisteredOperator(
            name="trim",
            args=Trim,
            accepts=_string,
            output_type=_same,
            lossy=False,
            intentional_null=False,
            catalogue="Strip leading and trailing whitespace from a string.",
            example={"op": "trim"},
        ),
        RegisteredOperator(
            name="html_unescape",
            args=HtmlUnescape,
            accepts=_string,
            output_type=_same,
            lossy=False,
            intentional_null=False,
            catalogue=(
                "Decode HTML character references (&amp;, &#39;, &eacute;) in a string to the "
                "characters they stand for."
            ),
            example={"op": "html_unescape"},
        ),
        RegisteredOperator(
            name="null_if",
            args=NullIf,
            accepts=_scalar,
            output_type=_same,
            lossy=True,
            intentional_null=True,
            catalogue="Replace the listed placeholder values with null.",
            example={"op": "null_if", "values": ["", "n/a"]},
            check_args=_null_if_findings,
        ),
        RegisteredOperator(
            name="to_boolean",
            args=ToBoolean,
            accepts=_string,
            output_type=lambda kind, call: "boolean",
            lossy=False,
            intentional_null=False,
            catalogue="Map words such as yes/no or 1/0 to booleans; other words fail.",
            example={"op": "to_boolean", "true_values": ["1"], "false_values": ["0"]},
        ),
        RegisteredOperator(
            name="split_to_array",
            args=SplitToArray,
            accepts=_string,
            output_type=lambda kind, call: "array<string>",
            lossy=False,
            intentional_null=False,
            catalogue="Split a delimited string into an array of trimmed, non-empty parts.",
            example={"op": "split_to_array", "delimiter": ","},
        ),
        RegisteredOperator(
            name="parse_embedded",
            args=ParseEmbedded,
            accepts=_string,
            output_type=lambda kind, call: canonical(call.ddl),
            lossy=True,
            intentional_null=False,
            catalogue=(
                "Parse a string that holds JSON or a Python literal into the Spark type `ddl`, "
                "a struct, array or scalar: ddl `string` reads the quoted literal u'free' as "
                "free, ddl `boolean` reads True; a null literal (None, null) is null. A string "
                "that does not parse fails, and keys `ddl` leaves out are reported."
            ),
            example={
                "op": "parse_embedded",
                "format": "python_literal",
                "ddl": "struct<garage:boolean,street:boolean>",
            },
            check_args=_parse_embedded_findings,
        ),
        RegisteredOperator(
            name="get_field",
            args=GetField,
            accepts=_readable,
            output_type=lambda kind, call: _field_type(kind, call) or kind,
            lossy=False,
            intentional_null=True,
            catalogue="Read a field of a struct or a key of a map; an absent field is null.",
            example={"op": "get_field", "path": ["garage"]},
            check_args=_get_field_findings,
        ),
        RegisteredOperator(
            name="parse_timestamp",
            args=ParseTimestamp,
            accepts=_string,
            output_type=lambda kind, call: "timestamp",
            lossy=True,
            intentional_null=False,
            catalogue="Read a string as a timestamp with the first format that fits.",
            check_args=_datetime_findings,
            example={"op": "parse_timestamp", "formats": ["yyyy-MM-dd'T'HH:mm:ssXXX"]},
        ),
        RegisteredOperator(
            name="map_values",
            args=MapValues,
            accepts=_string,
            output_type=lambda kind, call: _map_values_type(call) or "string",
            lossy=True,
            intentional_null=False,
            catalogue=(
                "Replace listed strings through an explicit table; others become the default "
                "(null when none is given)."
            ),
            example={"op": "map_values", "mapping": {"Y": True, "N": False}},
            check_args=_map_values_findings,
            intentional_null_when=lambda call: call.default is None,
        ),
        RegisteredOperator(
            name="regex_extract",
            args=RegexExtract,
            accepts=_string,
            output_type=lambda kind, call: "string",
            lossy=True,
            intentional_null=False,
            catalogue="Pull a regex group out of a string; a string it does not match fails.",
            example={"op": "regex_extract", "pattern": "(\\d+)", "group": 1},
            check_args=_regex_findings,
        ),
        RegisteredOperator(
            name="coalesce",
            args=Coalesce,
            accepts=_value,
            output_type=_same,
            lossy=False,
            intentional_null=False,
            catalogue="The first non-null of the mapping's source paths, which share a type.",
            example={"op": "coalesce"},
            multi_input=True,
        ),
    )
}


def chain_type(
    source_types: str | Sequence[str], calls: Sequence[Any]
) -> tuple[str | None, list[str]]:
    """The type a chain produces from its source paths' types, or None with the reasons it is
    invalid. An empty chain is identity. Several source paths need a multi-input first step."""
    types = [source_types] if isinstance(source_types, str) else list(source_types)
    first = REGISTRY.get(calls[0].op) if calls else None
    if len(types) > 1 and (first is None or not first.multi_input):
        multi = ", ".join(sorted(n for n, e in REGISTRY.items() if e.multi_input))
        return None, [f"{len(types)} source paths need a multi-input first step ({multi})"]
    kind = types[0]
    for position, call in enumerate(calls, start=1):
        entry = REGISTRY.get(call.op)
        if entry is None:
            return None, [f"step {position}: unknown operator {call.op}"]
        if entry.multi_input and position != 1:
            return None, [f"step {position}: {call.op} takes the source paths, so it comes first"]
        inputs = types if entry.multi_input else [kind]
        refused = sorted({t for t in inputs if not entry.accepts(t)})
        if refused:
            return None, [f"step {position}: {call.op} does not accept {', '.join(refused)}"]
        if len(set(inputs)) > 1:
            return None, [
                f"step {position}: {call.op} inputs must share a type, not "
                + ", ".join(sorted(set(inputs)))
            ]
        findings = entry.check_args(kind, call)
        if findings:
            return None, [f"step {position}: {f}" for f in findings]
        kind = entry.output_type(kind, call)
    if not calls and not _value(kind):
        return None, [f"a {kind} value cannot fill a column without an operator"]
    return kind, []
