"""The `sample_execute` job (ADR-0003): design-validation mode (ADR-0020) and mapping mode
(T20, ADR-0018).

Mapping mode is at the end of this module (`measure_mappings`). Design-validation mode:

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
    python -m dma.jobs.sample_execute mappings --input input.json --out measurements.json
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter
from pyspark.errors import AnalysisException
from pyspark.sql import Column, DataFrame, SparkSession
from pyspark.sql import functions as F
from pyspark.sql.types import StructType

from dma.codegen import call_expr, mapping_plan, source_expr
from dma.runtime import embedded, ops
from dma.spec.models import Column as Column_
from dma.spec.models import Entity, ExpectedDomain, ExplodeRowSource, MigrationSpec, TargetDesign
from dma.spec.operators import OperatorCall
from dma.spec.paths import EXPLODED, SpecPath, from_record_root

_OPERATOR: TypeAdapter[OperatorCall] = TypeAdapter(OperatorCall)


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
    return parsed.select("*", F.posexplode(array).alias("_src_pos", "_elem"))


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


# --- Mapping mode ----------------------------------------------------------------------------

CANDIDATE_CHUNK = 10
"""Candidates measured per Spark pass."""
POOL_FREQUENT = 200
POOL_FAILURES = 50
POOL_EDGE = 50
"""Value groups returned per mapping, by kind: enough to pick the verifier's pairs from."""
_NAMESPACE = {"F": F, "ops": ops, "embedded": embedded}


@dataclass(frozen=True)
class Cardinality:
    """How the cardinality facet is scored (see `_facet_shares`)."""

    low_top_values: int = 50
    low_top_share: float = 0.1
    high_distinct_share: float = 0.5


@dataclass(frozen=True)
class MappingRequest:
    mapping_id: str
    candidates: tuple[dict[str, Any], ...] = ()
    """Competing source paths to execute: `{"path": str, "transform": [call, ...]}`."""


def _code(expr: str) -> Column:
    """A generated expression: the same text the generated silver code holds, built by
    `dma.codegen` from literals only, evaluated against the same runtime modules."""
    return eval(expr, dict(_NAMESPACE))  # noqa: S307 - code generated from literals, not input


def measure_mappings(
    spark: SparkSession,
    raws: list[str],
    spark_schema: dict,
    spec: MigrationSpec,
    requests: Sequence[MappingRequest],
    *,
    edge_positions: Sequence[int] = (),
    cardinality: Cardinality = Cardinality(),
) -> dict[str, Any]:
    """Each requested mapping run on `raws` through the step expressions the code generator
    writes, counted on its entity's rows. The raws at `edge_positions` are edge cases; the
    rest are the design sample. Per mapping:

    - `rows`, `non_null_inputs` (first source path), `failed` (a non-null input whose chain
      gave null at a step that should not), `non_null_outputs`, `nulls_introduced`;
    - `facets`: the share of non-null outputs that fit each facet of the column's domain;
    - `groups`: (source values, output, failed, edge) with counts, the most frequent of each
      kind, to choose the verifier's pairs from;
    - `candidates`: each competing path's non-null outputs and facet shares, or `error` when
      Spark cannot analyse it;
    - `error` instead of all that when Spark cannot analyse the mapping itself."""
    schema = StructType.fromJson(spark_schema)
    edges = set(edge_positions)
    frame = spark.createDataFrame(
        [(i, i in edges, r) for i, r in enumerate(raws)], "_i int, _is_edge boolean, _raw string"
    )
    parsed = frame.select(
        "_i", "_is_edge", F.from_json("_raw", schema, {"mode": "PERMISSIVE"}).alias("_parsed")
    ).cache()
    entities = {e.name: e for e in spec.design.entities}
    mappings = {m.mapping_id: m for m in spec.mappings}
    out: dict[str, Any] = {}
    rows_by_entity: dict[str, DataFrame] = {}
    for request in requests:
        mapping = mappings[request.mapping_id]
        entity_name, column_name = mapping.target.split(".")
        entity = entities[entity_name]
        column = next(c for c in entity.columns if c.name == column_name)
        if entity_name not in rows_by_entity:
            rows_by_entity[entity_name] = entity_rows(parsed, entity).cache()
        rows = rows_by_entity[entity_name]
        try:
            result = _measure_mapping(
                rows,
                spec,
                mapping,
                column.domain,
                cardinality,
            )
        except AnalysisException as exc:
            out[request.mapping_id] = {"error": _first_line(exc)}
            continue
        result["candidates"] = _measure_candidates(
            rows, request.candidates, column.domain, cardinality
        )
        out[request.mapping_id] = result
    for rows in rows_by_entity.values():
        rows.unpersist()
    parsed.unpersist()
    return out


def _measure_mapping(
    rows: DataFrame,
    spec: MigrationSpec,
    mapping: Any,
    domain: ExpectedDomain | None,
    cardinality: Cardinality,
) -> dict[str, Any]:
    plan = mapping_plan(spec, mapping)
    steps = rows
    for step in plan.steps:
        steps = steps.withColumn(step.column, _code(step.expr))
    inputs = [_code(source_expr(p)) for p in mapping.source_paths]
    failed = F.lit(False)
    for check in plan.checks:
        failed = failed | (_code(check.input).isNotNull() & F.col(check.output).isNull())
    first = inputs[0]
    result = F.col(plan.result)
    measured = steps.select(
        first.isNotNull().alias("_in"),
        F.coalesce(failed, F.lit(False)).alias("_failed"),
        result.alias("_out"),
        F.to_json(F.array(*inputs)).alias("_input_json"),
        F.to_json(F.array(result)).alias("_output_json"),
        F.col("_is_edge").alias("_edge"),
    ).cache()
    counted = measured.select(
        F.count(F.lit(1)).alias("rows"),
        F.count(F.when(F.col("_in"), 1)).alias("non_null_inputs"),
        F.count(F.when(F.col("_in") & F.col("_failed"), 1)).alias("failed"),
        F.count("_out").alias("non_null_outputs"),
        F.count(F.when(F.col("_in") & F.col("_out").isNull(), 1)).alias("nulls_introduced"),
    ).first()
    assert counted is not None
    facets = _facet_shares(measured, "_out", domain, cardinality)
    grouped = measured.groupBy("_input_json", "_output_json", "_failed", "_edge").count()
    groups: list[dict[str, Any]] = []
    for kind, limit in (("_failed", POOL_FAILURES), ("_edge", POOL_EDGE), (None, POOL_FREQUENT)):
        picked = grouped if kind is None else grouped.where(F.col(kind))
        top = picked.orderBy(F.desc("count"), "_input_json", "_output_json").limit(limit)
        for row in top.collect():
            group = {
                "input": json.loads(row["_input_json"]),
                "output": json.loads(row["_output_json"])[0],
                "failed": bool(row["_failed"]),
                "edge": bool(row["_edge"]),
                "count": row["count"],
            }
            if group not in groups:
                groups.append(group)
    measured.unpersist()
    return {**counted.asDict(), "facets": facets, "groups": groups}


def _measure_candidates(
    rows: DataFrame,
    candidates: Sequence[dict[str, Any]],
    domain: ExpectedDomain | None,
    cardinality: Cardinality,
) -> list[dict[str, Any]]:
    """Every candidate's outputs and facet shares; analysable ones run `CANDIDATE_CHUNK` at a
    time in one select."""
    results: list[dict[str, Any]] = [{"path": c["path"]} for c in candidates]
    ready: list[tuple[int, Column]] = []
    for n, candidate in enumerate(candidates):
        expr = source_expr(SpecPath.parse(candidate["path"]))
        for raw in candidate.get("transform", ()):
            call = _OPERATOR.validate_python(raw)
            expr = call_expr(call, [expr])
        value = _code(expr)
        try:
            rows.select(value).schema  # noqa: B018 - analysis only
        except AnalysisException as exc:
            results[n]["error"] = _first_line(exc)
            continue
        ready.append((n, value))
    for start in range(0, len(ready), CANDIDATE_CHUNK):
        chunk = ready[start : start + CANDIDATE_CHUNK]
        executed = rows.select(*[value.alias(f"_c{n}") for n, value in chunk]).cache()
        for n, _ in chunk:
            name = f"_c{n}"
            outputs = executed.select(F.count(name)).first()
            assert outputs is not None
            results[n]["outputs"] = outputs[0]
            results[n]["facets"] = _facet_shares(executed, name, domain, cardinality)
        executed.unpersist()
    return results


def _facet_shares(
    frame: DataFrame,
    name: str,
    domain: ExpectedDomain | None,
    cardinality: Cardinality,
) -> dict[str, float]:
    """The share of the non-null values in `name` that fit each declared facet; empty when
    the domain declares none or there are no values. Cardinality: `unique` is distinct values
    over values; `low` the share covered by the K most frequent values, K the smaller of
    `low_top_values` and `low_top_share` of the values (so a small sample is not covered by
    its own every value); `high` distinct over values relative to `high_distinct_share`,
    capped at 1."""
    if domain is None or not domain.facets():
        return {}
    value = F.col(name)
    values = frame.where(value.isNotNull())
    aggregates = [F.count(F.lit(1)).alias("n"), F.count_distinct(value).alias("distinct")]
    if "range" in domain.facets():
        inside = F.lit(True)
        if domain.min is not None:
            inside = inside & (value >= F.lit(domain.min))
        if domain.max is not None:
            inside = inside & (value <= F.lit(domain.max))
        aggregates.append(F.count(F.when(inside, 1)).alias("range"))
    if "accepted_values" in domain.facets():
        accepted = value.cast("string").isin(*(domain.accepted_values or ()))
        aggregates.append(F.count(F.when(accepted, 1)).alias("accepted_values"))
    if "pattern" in domain.facets():
        matched = value.cast("string").rlike(f"^(?:{domain.pattern})$")
        aggregates.append(F.count(F.when(matched, 1)).alias("pattern"))
    counted = values.select(*aggregates).first()
    assert counted is not None
    n = counted["n"]
    if n == 0:
        return {}
    shares: dict[str, float] = {}
    for facet in ("range", "accepted_values", "pattern"):
        if facet in domain.facets():
            shares[facet] = counted[facet] / n
    if domain.cardinality == "unique":
        shares["cardinality"] = counted["distinct"] / n
    elif domain.cardinality == "high":
        shares["cardinality"] = min(1.0, counted["distinct"] / n / cardinality.high_distinct_share)
    elif domain.cardinality == "low":
        k = max(1, min(cardinality.low_top_values, math.ceil(n * cardinality.low_top_share)))
        top = values.groupBy(value).count().orderBy(F.desc("count")).limit(k)
        covered = top.select(F.sum("count")).first()
        assert covered is not None
        shares["cardinality"] = (covered[0] or 0) / n
    return shares


def main(argv: list[str] | None = None) -> None:
    import argparse

    from dma.runtime.session import build_session
    from dma.workspace import write_json

    parser = argparse.ArgumentParser(description="Sample execution of a design or mappings.")
    parser.add_argument("mode", choices=["design", "mappings"])
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)

    spec = json.loads(args.input.read_text(encoding="utf-8"))
    raws = Path(spec["sample"]).read_text(encoding="utf-8").splitlines()
    spark = build_session(app_name="dma-sample-execute", table_format="parquet")
    try:
        if args.mode == "design":
            design = TargetDesign.model_validate(spec["design"])
            result = measure(spark, raws, spec["spark_schema"], design, spec["not_assessed"])
        else:
            result = measure_mappings(
                spark,
                raws,
                spec["spark_schema"],
                MigrationSpec.model_validate(spec["spec"]),
                [MappingRequest(r["mapping_id"], tuple(r["candidates"])) for r in spec["requests"]],
                edge_positions=spec["edge_positions"],
                cardinality=Cardinality(**spec["cardinality"]),
            )
    finally:
        spark.stop()
    write_json(args.out, result)


if __name__ == "__main__":
    main()
