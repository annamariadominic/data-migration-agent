"""The `sample_execute` job in design-validation mode (ADR-0003, ADR-0020).

Runs a frozen design's entities on the validation sample with the same row sources the
generated silver code uses (root rows; `posexplode` of an array, through the registry's
pre-transform) and reads every column from its source hints, untransformed, since no mapping
exists yet. It measures, per entity:

- row source: for an array read through a pre-transform, the records holding a value there
  and how many of them the pre-transform could not read (null), whose elements never become
  rows;
- primary key: rows, rows whose key is complete, and distinct complete keys;
- foreign keys: child rows with a complete key, and how many of them the parent's keys hold;
- types: per column, non-null hinted values and how many of them the column type refuses
  (`try_cast` gives null).

It writes counts only; `dma.service.design_validation` turns them into pass, fail or not
assessed against the configured thresholds. What it cannot measure from raw values is
reported with the reason instead of a count: hints the app marks not assessable (embedded
strings, containers), casts Spark does not support from the source type, and keys whose
value the mapping decides (a key column with several hints, or none, or read from a hint
that is not assessable).

    python -m dma.jobs.sample_execute design --input input.json --out measurements.json
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pyspark.errors import AnalysisException
from pyspark.sql import Column, DataFrame, SparkSession
from pyspark.sql import functions as F
from pyspark.sql.types import StructType

from dma.runtime import ops
from dma.spec.models import Column as Column_
from dma.spec.models import Entity, ExplodeRowSource, TargetDesign
from dma.spec.paths import EXPLODED, SpecPath, from_record_root


def _path(path: SpecPath) -> Column:
    """The value at `path`, indexed by segment (ADR-0007); `@elem` paths start at the
    exploded element."""
    if path.segments[0] is EXPLODED:
        col = F.col("_elem")
        rest = path.segments[1:]
    else:
        col = F.col("_parsed")
        rest = path.segments
    for segment in rest:
        col = col[str(segment)]
    return col


def _array(source: ExplodeRowSource) -> tuple[Column, Column]:
    """The value at the exploded path's parent, and the array its rows come from (through
    the pre-transform, when there is one)."""
    raw = _path(SpecPath(source.path.segments[:-1]))
    if source.pre_transform is None:
        return raw, raw
    call = source.pre_transform
    return raw, getattr(ops, call.op)(raw, **call.model_dump(exclude={"op"}))


def entity_rows(parsed: DataFrame, entity: Entity) -> DataFrame:
    """The entity's rows: one per record, or one per element of its exploded array (null and
    empty arrays give none), with `_parsed` and, when exploded, `_elem`."""
    source = entity.row_source
    if not isinstance(source, ExplodeRowSource):
        return parsed
    _, array = _array(source)
    return parsed.select("_parsed", F.posexplode(array).alias("_src_pos", "_elem"))


def _row_source_counts(parsed: DataFrame, entity: Entity) -> dict[str, Any] | None:
    """For an array read through a pre-transform: records with a value there (`inputs`), and
    how many the pre-transform turned into null (`failed`). Those records give the entity no
    rows, so every other count of the entity is blind to them."""
    source = entity.row_source
    if not isinstance(source, ExplodeRowSource) or source.pre_transform is None:
        return None
    raw, array = _array(source)
    counted = parsed.select(
        F.count(raw).alias("inputs"),
        F.count(F.when(raw.isNotNull() & array.isNull(), 1)).alias("failed"),
    ).first()
    assert counted is not None
    return {"inputs": counted["inputs"], "failed": counted["failed"]}


def measure(
    spark: SparkSession,
    raws: list[str],
    spark_schema: dict,
    design: TargetDesign,
    not_assessed: dict[str, str],
) -> dict[str, Any]:
    """Counts for every entity of `design` on `raws`. `not_assessed` maps a hint's root path
    (display form) to why its type cannot be checked from raw values."""
    schema = StructType.fromJson(spark_schema)
    frame = spark.createDataFrame([(r,) for r in raws], "_raw string")
    parsed = frame.select(F.from_json("_raw", schema, {"mode": "PERMISSIVE"}).alias("_parsed"))
    parsed = parsed.cache()
    by_name = {e.name: e for e in design.entities}
    keys: dict[str, DataFrame | None] = {}
    rows_by_entity: dict[str, DataFrame] = {}
    out: dict[str, Any] = {"records": len(raws), "entities": {}}

    for entity in design.entities:
        rows = entity_rows(parsed, entity).cache()
        rows_by_entity[entity.name] = rows
        key_exprs = _key_exprs(rows, entity, entity.primary_key, not_assessed)
        result: dict[str, Any] = {"rows": rows.count()}
        row_source = _row_source_counts(parsed, entity)
        if row_source is not None:
            result["row_source"] = row_source
        if isinstance(key_exprs, str):
            result["primary_key"] = {"not_assessed": key_exprs}
            keys[entity.name] = None
        else:
            key_frame = rows.select(*[e.alias(f"k{i}") for i, e in enumerate(key_exprs)])
            complete = key_frame.dropna()
            distinct = complete.distinct()
            keys[entity.name] = distinct
            result["primary_key"] = {
                "complete_rows": complete.count(),
                "distinct_keys": distinct.count(),
            }
        result["types"] = [
            _type_counts(rows, entity, column, hint, not_assessed)
            for column in entity.columns
            for hint in column.source_hints
        ]
        out["entities"][entity.name] = result

    for entity in design.entities:
        fks = []
        for fk in entity.foreign_keys:
            parent = by_name.get(fk.ref_entity)
            rows = rows_by_entity[entity.name]
            child_exprs = _key_exprs(rows, entity, fk.columns, not_assessed)
            parent_keys = keys.get(fk.ref_entity)
            why = None
            if parent is None:
                why = f"no entity {fk.ref_entity}"
            elif isinstance(child_exprs, str):
                why = child_exprs
            elif parent_keys is None:
                why = f"the primary key of {fk.ref_entity} is not assessed"
            elif set(fk.ref_columns) != set(parent.primary_key):
                why = f"the referenced columns are not the primary key of {fk.ref_entity}"
            if why is not None:
                fks.append({"name": fk.name, "not_assessed": why})
                continue
            assert parent is not None and parent_keys is not None
            assert not isinstance(child_exprs, str)
            # the parent's keys are held in its primary-key order; compare them in the
            # foreign key's order, which may differ for a composite key
            parent_keys = parent_keys.select(
                *[
                    F.col(f"k{parent.primary_key.index(name)}").alias(f"k{i}")
                    for i, name in enumerate(fk.ref_columns)
                ]
            )
            child = rows.select(*[e.alias(f"k{i}") for i, e in enumerate(child_exprs)]).dropna()
            names = [f"k{i}" for i in range(len(child_exprs))]
            contained = child.join(parent_keys, on=names, how="left_semi").count()
            fks.append({"name": fk.name, "child_rows": child.count(), "contained": contained})
        out["entities"][entity.name]["foreign_keys"] = fks

    for rows in rows_by_entity.values():
        rows.unpersist()
    parsed.unpersist()
    return out


def _key_exprs(
    rows: DataFrame, entity: Entity, names: tuple[str, ...], not_assessed: dict[str, str]
) -> list[Column] | str:
    """Each key column's value, cast to the column type so both sides of a foreign key
    compare as the design declares them; or why the key cannot be read from raw values.

    Only a key column with exactly one hint, assessable and castable as it stands, is read:
    with several hints, or a hint the mapping must transform first, the key's value is the
    mapping's to decide, and guessing it from one hint would measure a different key."""
    columns = {c.name: c for c in entity.columns}
    explode = entity.row_source.path if isinstance(entity.row_source, ExplodeRowSource) else None
    exprs = []
    for name in names:
        column = columns.get(name)
        if column is None:
            return f"key column {name} is not a column of {entity.name}"
        hints = list(column.source_hints)
        if not hints:
            return f"key column {name} has no source hint"
        if len(hints) > 1:
            return (
                f"key column {name} has {len(hints)} source hints "
                f"({', '.join(str(h) for h in hints)}); the mapping decides how they combine"
            )
        hint = hints[0]
        root = str(from_record_root(hint, explode))
        if root in not_assessed:
            return f"key column {name} is read from {hint}, {not_assessed[root]}"
        refused = _unsupported_cast(rows, _path(hint), column.type)
        if refused is not None:
            return f"key column {name}: {refused}"
        exprs.append(_path(hint).try_cast(column.type))
    return exprs


def _unsupported_cast(rows: DataFrame, value: Column, column_type: str) -> str | None:
    """Why Spark refuses to cast `value` to `column_type` at all (for example a number to a
    date, or a string to an array), or None when it can try. Spark refuses such a cast when it
    analyses the query, so it is found here, before any count runs."""
    try:
        source = rows.select(value.alias("v")).schema["v"].dataType.simpleString()
    except AnalysisException as exc:
        return f"the hint cannot be read: {_first_line(exc)}"
    try:
        rows.select(value.try_cast(column_type)).schema  # noqa: B018 - analysis only
    except AnalysisException:
        return f"Spark cannot cast {source} to {column_type}; the mapping must convert it"
    return None


def _first_line(exc: Exception) -> str:
    return str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__


def _type_counts(
    rows: DataFrame, entity: Entity, column: Column_, hint: SpecPath, not_assessed: dict[str, str]
) -> dict[str, Any]:
    explode = entity.row_source.path if isinstance(entity.row_source, ExplodeRowSource) else None
    root = str(from_record_root(hint, explode))
    where = {"column": column.name, "hint": str(hint)}
    if root in not_assessed:
        return where | {"not_assessed": not_assessed[root]}
    column_type = column.type
    value = _path(hint)
    refused = _unsupported_cast(rows, value, column_type)
    if refused is not None:
        return where | {"not_assessed": refused}
    counted = rows.select(
        F.count(value).alias("values"),
        F.count(F.when(value.isNotNull() & value.try_cast(column_type).isNull(), 1)).alias(
            "contradicted"
        ),
    ).first()
    assert counted is not None
    return where | {"values": counted["values"], "contradicted": counted["contradicted"]}


def main(argv: list[str] | None = None) -> None:
    import argparse

    from dma.runtime.session import build_session
    from dma.workspace import write_json

    parser = argparse.ArgumentParser(description="Sample execution of a frozen design.")
    parser.add_argument("mode", choices=["design"])
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)

    spec = json.loads(args.input.read_text(encoding="utf-8"))
    raws = Path(spec["sample"]).read_text(encoding="utf-8").splitlines()
    design = TargetDesign.model_validate(spec["design"])
    spark = build_session(app_name="dma-sample-execute", table_format="parquet")
    try:
        result = measure(spark, raws, spec["spark_schema"], design, spec["not_assessed"])
    finally:
        spark.stop()
    write_json(args.out, result)


if __name__ == "__main__":
    main()
