"""Structures embedded in strings: JSON and Python literals (`ops.parse_embedded`, plan §I).

Both formats are first read strictly in Python and written back as canonical JSON: JSON with
`json.loads` (no trailing text, no NaN), a Python literal with `ast.literal_eval`, which reads
literals only, never running code, and only for strings up to `MAX_TEXT_LENGTH`. Spark's
`from_json` then reads the canonical text as the target type, with a corrupt-record column,
so a value that does not fit the type is null rather than a struct of silent nulls.

`unknown_keys` lists a struct's keys that the target type leaves out, for the entity's
`_unknown_keys` diagnostic column: they are reported, never dropped silently.
"""

from __future__ import annotations

import ast
import json
import math
from typing import Any

from pyspark.sql import Column
from pyspark.sql import functions as F
from pyspark.sql.types import StringType, StructType

MAX_TEXT_LENGTH = 100_000
_CORRUPT = "_dma_corrupt"
_udf = None


def canonical_json(text: str | None, format: str) -> str | None:
    """The value `text` holds, as canonical JSON; None when it does not parse."""
    if text is None or len(text) > MAX_TEXT_LENGTH:
        return None
    try:
        if format == "json":
            value = json.loads(text, parse_constant=_refuse)
        elif format == "python_literal":
            value = ast.literal_eval(text)
        else:
            return None
        return json.dumps(_jsonable(value), allow_nan=False, sort_keys=True)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return None


def parse(col: Column, format: str, ddl: str) -> Column:
    """`col` read as the type `ddl`; null when it does not parse or does not fit."""
    wrapped = F.concat(F.lit('{"v":'), _canonical(col, format), F.lit("}"))
    schema = f"struct<v:{ddl},{_CORRUPT}:string>"
    parsed = F.from_json(wrapped, schema, {"columnNameOfCorruptRecord": _CORRUPT})
    return F.when(parsed[_CORRUPT].isNull(), parsed["v"])


def without_null_literal(col: Column, format: str) -> Column:
    """`col`, or null when its text holds a null literal (JSON `null`, Python `None`): a value
    that parses to null on purpose, so its null output is not a failed step."""
    holds_null = F.coalesce(_canonical(col, format) == F.lit("null"), F.lit(False))
    return F.when(~holds_null, col)


def unknown_keys(col: Column, format: str, ddl: str) -> Column:
    """The keys of the struct `col` holds that `ddl` does not name, sorted; empty for any other
    target type or a value that does not parse."""
    names = _struct_names(ddl)
    if names is None:
        return F.array().cast("array<string>")
    keys = F.map_keys(F.from_json(_canonical(col, format), "map<string,string>"))
    unknown = F.filter(keys, lambda key: ~key.isin(*names)) if names else keys
    return F.coalesce(F.array_sort(unknown), F.array().cast("array<string>"))


def _canonical(col: Column, format: str) -> Column:
    global _udf
    if _udf is None:
        _udf = F.udf(canonical_json, StringType())
    return _udf(col, F.lit(format))


def _struct_names(ddl: str) -> list[str] | None:
    """The field names of a struct type string, read by Spark; None for other types."""
    try:
        wrapper = StructType.fromDDL(f"v {ddl}")
        assert isinstance(wrapper, StructType)
        kind = wrapper["v"].dataType
    except Exception:
        return None
    return list(kind.fieldNames()) if isinstance(kind, StructType) else None


def _refuse(constant: str) -> Any:
    raise ValueError(f"{constant} is not JSON")


def _jsonable(value: Any) -> Any:
    """Python literal values as JSON values: tuples and sets become lists; anything JSON has
    no form for (bytes, complex numbers, non-finite floats, odd keys) is refused."""
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("a non-finite number is not JSON")
        return value
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    if isinstance(value, set | frozenset):
        return sorted((_jsonable(v) for v in value), key=lambda v: json.dumps(v, sort_keys=True))
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if not isinstance(key, str | int | float | bool) and key is not None:
                raise TypeError(f"a {type(key).__name__} key is not JSON")
            name = key if isinstance(key, str) else json.dumps(key)
            if name in out:  # 1 and "1" would collapse into one JSON key
                raise ValueError(f"the keys collide as JSON key {name!r}")
            out[name] = _jsonable(item)
        return out
    raise TypeError(f"a {type(value).__name__} is not JSON")
