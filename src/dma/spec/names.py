"""Constrained strings shared by the spec models: names, column references and column types."""

from __future__ import annotations

import re
from typing import Annotated

from pydantic import AfterValidator, StringConstraints

_NAME = r"[a-z_][a-z0-9_]*"

Name = Annotated[str, StringConstraints(pattern=rf"^{_NAME}$")]
"""A snake_case entity, column or gold-table name."""

ColumnRef = Annotated[str, StringConstraints(pattern=rf"^{_NAME}\.{_NAME}$")]
"""A qualified column, always written `entity.column` (ADR-0011)."""

TableOrColumnRef = Annotated[str, StringConstraints(pattern=rf"^{_NAME}(\.{_NAME})?$")]
"""What a quality rule applies to: a table (`entity`) or one of its columns (`entity.column`)."""

MappingId = Annotated[str, StringConstraints(pattern=r"^m-\d{3,}$")]
RuleId = Annotated[str, StringConstraints(pattern=r"^r-\d{3,}$")]

# Spark simpleString names of the types a silver column may have (ADR-0020).
_SIMPLE = (
    r"(?:string|boolean|tinyint|smallint|int|bigint|float|double|date|timestamp|decimal\(\d+,\d+\))"
)
_COLUMN_TYPE = re.compile(rf"{_SIMPLE}|array<{_SIMPLE}>")
_DECIMAL = re.compile(r"decimal\((\d+),(\d+)\)")
_MAX_DECIMAL_PRECISION = 38


def _check_column_type(value: str) -> str:
    if not _COLUMN_TYPE.fullmatch(value):
        raise ValueError(
            f"unsupported column type {value!r}: use a Spark simple type, "
            "decimal(p,s) or array<simple>"
        )
    if decimal := _DECIMAL.search(value):
        precision, scale = int(decimal[1]), int(decimal[2])
        if not 1 <= precision <= _MAX_DECIMAL_PRECISION or scale > precision:
            raise ValueError(
                f"invalid decimal type {value!r}: precision must be 1-{_MAX_DECIMAL_PRECISION} "
                "and scale at most the precision"
            )
    return value


ColumnType = Annotated[str, AfterValidator(_check_column_type)]
