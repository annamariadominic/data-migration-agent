"""Operator functions called by generated silver code (ADR-0004, ADR-0008).

Pure PySpark: each takes a Column (and its literal arguments from the spec) and returns a
Column. They never raise on a bad value under ANSI mode: a value an operator cannot handle
becomes null, and the generated step column records that as a transform failure. Type rules,
lossy and intentional-null flags live in the app registry (`dma.spec.operators`); a parity
test keeps the two in step.
"""

from __future__ import annotations

from collections.abc import Sequence

from pyspark.sql import Column
from pyspark.sql import functions as F

DEFAULT_TRUE = ("true", "t", "yes", "y", "1")
DEFAULT_FALSE = ("false", "f", "no", "n", "0")


def identity(col: Column) -> Column:
    return col


def cast(col: Column, to: str) -> Column:
    """`try_cast`: a value that does not convert becomes null."""
    return col.try_cast(to)


def trim(col: Column) -> Column:
    return F.trim(col)


def null_if(col: Column, values: Sequence[object]) -> Column:
    """Null when the value is one of `values`; intentionally null-producing."""
    return F.when(col.isin(*values), F.lit(None)).otherwise(col)


def to_boolean(
    col: Column,
    true_values: Sequence[str] | None = None,
    false_values: Sequence[str] | None = None,
) -> Column:
    """Case- and whitespace-insensitive match against the vocabularies; anything else is null."""
    word = F.lower(F.trim(col))
    trues = [v.strip().lower() for v in (true_values or DEFAULT_TRUE)]
    falses = [v.strip().lower() for v in (false_values or DEFAULT_FALSE)]
    return F.when(word.isin(*trues), F.lit(True)).when(word.isin(*falses), F.lit(False))
