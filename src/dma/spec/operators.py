"""Operator calls as they appear in a spec: a discriminated union on `op` (ADR-0008).

Each call carries its own typed arguments. Type rules, lossy and intentional-null flags belong
to the app registry (T06), which will live beside these models; `ops.py` stays pure PySpark.
Only the P0-thin operators exist so far; T17 and T31 add the rest.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from dma.spec.names import ColumnType

Scalar = str | int | float | bool


class _Op(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Identity(_Op):
    op: Literal["identity"] = "identity"


class Cast(_Op):
    op: Literal["cast"] = "cast"
    to: ColumnType


class Trim(_Op):
    op: Literal["trim"] = "trim"


class NullIf(_Op):
    """Null out the listed values. Intentionally null-producing."""

    op: Literal["null_if"] = "null_if"
    values: tuple[Scalar, ...] = Field(min_length=1)


class ToBoolean(_Op):
    """Map strings to booleans; `None` means the runtime's default vocabulary."""

    op: Literal["to_boolean"] = "to_boolean"
    true_values: tuple[str, ...] | None = None
    false_values: tuple[str, ...] | None = None


OperatorCall = Annotated[Identity | Cast | Trim | NullIf | ToBoolean, Field(discriminator="op")]
