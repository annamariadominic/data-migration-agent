"""Operator functions called by generated silver code (ADR-0004, ADR-0008).

Pure PySpark: each takes a Column (and its literal arguments from the spec) and returns a
Column. They never raise on a bad value under ANSI mode: a value an operator cannot handle
becomes null, and the generated step column records that as a transform failure. Type rules,
lossy and intentional-null flags live in the app registry (`dma.spec.operators`); a parity
test keeps the two in step.
"""

from __future__ import annotations

import html
import re
from collections.abc import Mapping, Sequence

from pyspark.sql import Column
from pyspark.sql import functions as F
from pyspark.sql.types import StringType

from . import embedded

DEFAULT_TRUE = ("true", "t", "yes", "y", "1")
DEFAULT_FALSE = ("false", "f", "no", "n", "0")


def identity(col: Column) -> Column:
    return col


def cast(col: Column, to: str) -> Column:
    """`try_cast`: a value that does not convert becomes null."""
    return col.try_cast(to)


_EDGE_WHITESPACE = r"^\s+|\s+$"


def trim(col: Column) -> Column:
    """Strip leading and trailing whitespace: spaces, tabs, CR and LF (F.trim takes only spaces)."""
    return F.regexp_replace(col, _EDGE_WHITESPACE, "")


_unescape_udf = None


def html_unescape(col: Column) -> Column:
    """HTML character references decoded (Python's html.unescape); text without one, and
    null, pass through. A reference it does not know stays as written: it never fails."""
    global _unescape_udf
    if _unescape_udf is None:
        _unescape_udf = F.udf(_unescape, StringType())
    return _unescape_udf(col)


def _unescape(text: str | None) -> str | None:
    return None if text is None else html.unescape(text)


def null_if(col: Column, values: Sequence[object]) -> Column:
    """Null when the value is one of `values`; intentionally null-producing."""
    return F.when(col.isin(*values), F.lit(None)).otherwise(col)


def to_boolean(
    col: Column,
    true_values: Sequence[str] | None = None,
    false_values: Sequence[str] | None = None,
) -> Column:
    """Case- and whitespace-insensitive match against the vocabularies; anything else is null."""
    word = F.lower(trim(col))
    trues = [v.strip().lower() for v in (DEFAULT_TRUE if true_values is None else true_values)]
    falses = [v.strip().lower() for v in (DEFAULT_FALSE if false_values is None else false_values)]
    return F.when(word.isin(*trues), F.lit(True)).when(word.isin(*falses), F.lit(False))


def split_to_array(col: Column, delimiter: str) -> Column:
    """Split on the literal `delimiter`; parts are trimmed and empty ones dropped."""
    parts = F.split(col, re.escape(delimiter))
    return F.filter(F.transform(parts, trim), lambda part: part != F.lit(""))


def parse_embedded(col: Column, format: str, ddl: str) -> Column:
    """A string holding JSON or a Python literal, read as the Spark type `ddl`. A string that
    does not parse, or does not fit `ddl`, becomes null. Python literals go through a
    length-capped literal evaluator (`embedded.canonical_json`), never `eval`."""
    return embedded.parse(col, format, ddl)


def get_field(col: Column, path: Sequence[str]) -> Column:
    """The struct field, or map key, at `path`; null when it is absent."""
    for key in path:
        col = col[key]
    return col


def parse_timestamp(col: Column, formats: Sequence[str]) -> Column:
    """The first format that reads the string; null when none does."""
    return F.coalesce(*[F.try_to_timestamp(col, F.lit(f)) for f in formats])


def map_values(col: Column, mapping: Mapping[str, object], default: object | None = None) -> Column:
    """Each listed string's value, `default` for any other string, null for null.
    Whole numbers are bigint, as the registry declares; F.lit alone gives int for small ones."""
    out = F.when(col.isNull(), F.lit(None))
    for key in sorted(mapping):
        out = out.when(col == F.lit(key), _value(mapping[key]))
    return out.otherwise(_value(default))


def _value(value: object) -> Column:
    if isinstance(value, int) and not isinstance(value, bool):
        return F.lit(value).cast("bigint")
    return F.lit(value)


def regex_extract(col: Column, pattern: str, group: int = 1) -> Column:
    """The group of the first match; null when the pattern does not match or the group takes
    no part in the match (Spark gives "" for both, so an empty capture is null too)."""
    found = F.regexp_extract(col, pattern, group)
    return F.when(col.rlike(pattern) & (found != F.lit("")), found)


def coalesce(col: Column, *others: Column) -> Column:
    """The first non-null of the inputs (multi-input: one per source path)."""
    return F.coalesce(col, *others)
