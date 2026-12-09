"""The `sample_execute` job in design-validation mode (ADR-0003, ADR-0020).

Runs a frozen design's entities on the validation sample with the same row sources the
generated silver code uses (root rows; `posexplode` of an array, through the registry's
pre-transform) and reads every column from its source hints, untransformed, since no mapping
exists yet. It measures, per entity:

- primary key: rows, rows whose key is complete, and distinct complete keys;
- foreign keys: child rows with a complete key, and how many of them the parent's keys hold;
- types: per column, non-null hinted values and how many of them the column type refuses
  (`try_cast` gives null).

It writes counts only; `dma.service.design_validation` turns them into pass, fail or not
assessed against the configured thresholds. Hints the app marks not assessable (embedded
strings, containers) are reported with the reason instead of a count.

    python -m dma.jobs.sample_execute design --input input.json --out measurements.json
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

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


def entity_rows(parsed: DataFrame, entity: Entity) -> DataFrame:
    """The entity's rows: one per record, or one per element of its exploded array (null and
    empty arrays give none), with `_parsed` and, when exploded, `_elem`."""
    source = entity.row_source
    if not isinstance(source, ExplodeRowSource):
        return parsed
    array = _path(SpecPath(source.path.segments[:-1]))
    if source.pre_transform is not None:
        call = source.pre_transform
        array = getattr(ops, call.op)(array, **call.model_dump(exclude={"op"}))
    return parsed.select("_parsed", F.posexplode(array).alias("_src_pos", "_elem"))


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
        key_exprs = _key_exprs(entity, entity.primary_key)
        result: dict[str, Any] = {"rows": rows.count()}
        if key_exprs is None:
            result["primary_key"] = {"not_assessed": "a key column has no source hint"}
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
            child_exprs = _key_exprs(entity, fk.columns)
            parent_keys = keys.get(fk.ref_entity)
            if parent is None or child_exprs is None or parent_keys is None:
                fks.append({"name": fk.name, "not_assessed": "a key column has no source hint"})
                continue
            child = (
                rows_by_entity[entity.name]
                .select(*[e.alias(f"k{i}") for i, e in enumerate(child_exprs)])
                .dropna()
            )
            names = [f"k{i}" for i in range(len(child_exprs))]
            contained = child.join(parent_keys, on=names, how="left_semi").count()
            fks.append({"name": fk.name, "child_rows": child.count(), "contained": contained})
        out["entities"][entity.name]["foreign_keys"] = fks

    for rows in rows_by_entity.values():
        rows.unpersist()
    parsed.unpersist()
    return out


def _key_exprs(entity: Entity, names: tuple[str, ...]) -> list[Column] | None:
    """Each key column's first hint, cast to the column type so both sides of a foreign key
    compare as the design declares them; None when a key column has no hint."""
    columns = {c.name: c for c in entity.columns}
    exprs = []
    for name in names:
        column = columns.get(name)
        if column is None or not column.source_hints:
            return None
        exprs.append(_path(column.source_hints[0]).try_cast(column.type))
    return exprs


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
