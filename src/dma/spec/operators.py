"""Operator calls as they appear in a spec: a discriminated union on `op` (ADR-0008).

Each call carries its own typed arguments. Type rules, lossy and intentional-null flags belong
to the app registry (T06), which will live beside these models; `ops.py` stays pure PySpark.
Only the P0-thin operators exist so far; T17 and T31 add the rest.
"""

from __future__ import annotations

from typing import Annotated, Literal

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
