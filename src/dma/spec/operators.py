"""Operator calls as they appear in a spec: a discriminated union on `op` (ADR-0008).

Each call carries its own typed arguments. Type rules, lossy and intentional-null flags belong
to the app registry below; `dma.runtime.ops` stays pure PySpark, and a parity test keeps the two
in step. Only the P0-thin operators exist so far; T17 and T31 add the rest.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import Field

from dma.spec.base import Scalar, StrictModel
from dma.spec.names import ColumnType


class Identity(StrictModel):
    op: Literal["identity"] = "identity"


class Cast(StrictModel):
    op: Literal["cast"] = "cast"
    to: ColumnType


class Trim(StrictModel):
    op: Literal["trim"] = "trim"


class NullIf(StrictModel):
    """Null out the listed values. Intentionally null-producing."""

    op: Literal["null_if"] = "null_if"
    values: tuple[Scalar, ...] = Field(min_length=1)


class ToBoolean(StrictModel):
    """Map strings to booleans; `None` means the runtime's default vocabulary."""

    op: Literal["to_boolean"] = "to_boolean"
    true_values: tuple[str, ...] | None = None
    false_values: tuple[str, ...] | None = None


OperatorCall = Annotated[Identity | Cast | Trim | NullIf | ToBoolean, Field(discriminator="op")]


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
    )
}


def chain_type(source_type: str, calls: Sequence[Any]) -> tuple[str | None, list[str]]:
    """The type a chain produces from `source_type`, or None with the reasons it is invalid.
    An empty chain is identity."""
    kind = source_type
    for position, call in enumerate(calls, start=1):
        entry = REGISTRY.get(call.op)
        if entry is None:
            return None, [f"step {position}: unknown operator {call.op}"]
        if not entry.accepts(kind):
            return None, [f"step {position}: {call.op} does not accept {kind}"]
        findings = entry.check_args(kind, call)
        if findings:
            return None, [f"step {position}: {f}" for f in findings]
        kind = entry.output_type(kind, call)
    if not calls and not (_scalar(kind) or _ARRAY_OF_SCALAR.fullmatch(kind)):
        return None, [f"a {kind} value cannot fill a column without an operator"]
    return kind, []
