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
from pyspark.sql.types import StringType, StructType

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

CANDIDATE_CHUNK = 25
"""Candidates measured per Spark pass (one select and one aggregate)."""
POOL_SAMPLED = 200
POOL_FAILURES = 50
POOL_EDGE = 50
"""Value groups returned per mapping, by kind: enough to pick the verifier's pairs from."""
_NAMESPACE = {"F": F, "ops": ops, "embedded": embedded}
_TWO_53 = float(2**53)


@dataclass(frozen=True)
class Cardinality:
    """How the cardinality facet is scored (see `_facet_shares`)."""

    low_top_values: int = 50
    low_top_share: float = 0.1
    high_distinct_share: float = 0.5


@dataclass(frozen=True)
class Screening:
    """When a candidate's `low` cardinality is worth a pass of its own: only when it has
    `min_outputs` outputs and its other declared facets reach `consistent_min`; otherwise it
    cannot be value-consistent whatever its cardinality, and the facet is left out."""

    consistent_min: float = 0.98
    min_outputs: int = 30


@dataclass(frozen=True)
class MappingRequest:
    mapping_id: str
    candidates: tuple[dict[str, Any], ...] = ()
    """Competing sources to execute: `{"source_paths": [str, ...], "transform": [call, ...]}`."""
    seed: str = "0"
    """Seeds the frequency-weighted draw of this mapping's value groups."""


def _code(expr: str) -> Column:
    """A generated expression: the same text the generated silver code holds, built by
    `dma.codegen` from literals only, evaluated against the same runtime modules."""
    return eval(expr, dict(_NAMESPACE))  # noqa: S307 - code generated from literals, not input


def is_fatal(exc: BaseException) -> bool:
    """Whether a failure ends the whole job rather than one mapping or candidate: the JVM or
    its gateway is gone, or the process is out of memory. Analysis and task failures of one
    expression are local."""
    from py4j.protocol import Py4JNetworkError

    if isinstance(exc, MemoryError | Py4JNetworkError | ConnectionError):
        return True
    text = str(exc)
    return "OutOfMemoryError" in text or "SparkContext was shut down" in text


def measure_mappings(
    spark: SparkSession,
    raws: list[str],
    spark_schema: dict,
    spec: MigrationSpec,
    requests: Sequence[MappingRequest],
    *,
    edge_positions: Sequence[int] = (),
    cardinality: Cardinality = Cardinality(),
    screening: Screening = Screening(),
) -> dict[str, Any]:
    """Each requested mapping run on `raws` through the step expressions the code generator
    writes, counted on its entity's rows. The raws at `edge_positions` are edge cases; the
    rest are the design sample. Per mapping:

    - `rows`; `non_null_inputs`: rows where any source path holds a value; `failed`: rows
      where a failure check of the generated code fires (a step that should not give null
      gave null from a non-null input); `non_null_outputs`; `nulls_introduced`: rows with a
      non-null input and a null output;
    - `facets`: the share of non-null outputs that fit each facet of the column's domain;
    - `groups`: (source values, output, failed, edge) with counts: the most frequent failed
      and edge groups, and a seeded draw of the rest weighted by count over every group
      (`rank` is the draw order), to choose the verifier's pairs from;
    - `candidates`: each competing source's exact chain, non-null outputs and facet shares,
      or `error` when it could not be executed;
    - `error` instead of all that when the mapping itself could not be executed.

    A mapping or candidate that fails is recorded and the rest go on; only a failure of the
    job itself (`is_fatal`) ends it. Cached frames are released whatever happens."""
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
    try:
        for request in requests:
            mapping = mappings[request.mapping_id]
            entity_name, column_name = mapping.target.split(".")
            entity = entities[entity_name]
            column = next(c for c in entity.columns if c.name == column_name)
            try:
                if entity_name not in rows_by_entity:
                    rows_by_entity[entity_name] = entity_rows(parsed, entity).cache()
                rows = rows_by_entity[entity_name]
                result = _measure_mapping(
                    rows, spec, mapping, column.domain, cardinality, request.seed
                )
            except Exception as exc:
                if is_fatal(exc):
                    raise
                out[request.mapping_id] = {"error": _first_line(exc)}
                continue
            result["candidates"] = _measure_candidates(
                rows, request.candidates, column.domain, cardinality, screening
            )
            out[request.mapping_id] = result
    finally:
        for rows in rows_by_entity.values():
            rows.unpersist()
        parsed.unpersist()
    return out


def _uniform(seed: str, *columns: str) -> Column:
    """A uniform value in (0, 1) per row, fixed by `seed` and the row's values."""
    hashed = F.pmod(F.xxhash64(F.lit(seed), *[F.col(c) for c in columns]), F.lit(2**53))
    return (hashed.cast("double") + F.lit(1.0)) / F.lit(_TWO_53 + 2.0)


def _measure_mapping(
    rows: DataFrame,
    spec: MigrationSpec,
    mapping: Any,
    domain: ExpectedDomain | None,
    cardinality: Cardinality,
    seed: str,
) -> dict[str, Any]:
    plan = mapping_plan(spec, mapping)
    steps = rows
    for step in plan.steps:
        steps = steps.withColumn(step.column, _code(step.expr))
    inputs = [_code(source_expr(p)) for p in mapping.source_paths]
    failed = F.lit(False)
    for check in plan.checks:
        failed = failed | (_code(check.input).isNotNull() & F.col(check.output).isNull())
    any_input = F.lit(False)
    for value in inputs:
        any_input = any_input | value.isNotNull()
    result = F.col(plan.result)
    measured = steps.select(
        any_input.alias("_in"),
        F.coalesce(failed, F.lit(False)).alias("_failed"),
        result.alias("_out"),
        F.to_json(F.array(*inputs)).alias("_input_json"),
        F.to_json(F.array(result)).alias("_output_json"),
        F.col("_is_edge").alias("_edge"),
    ).cache()
    try:
        counted = measured.select(
            F.count(F.lit(1)).alias("rows"),
            F.count(F.when(F.col("_in"), 1)).alias("non_null_inputs"),
            F.count(F.when(F.col("_failed"), 1)).alias("failed"),
            F.count("_out").alias("non_null_outputs"),
            F.count(F.when(F.col("_in") & F.col("_out").isNull(), 1)).alias("nulls_introduced"),
        ).first()
        assert counted is not None
        facets = _facet_shares(measured, "_out", domain, cardinality)
        grouped = measured.groupBy("_input_json", "_output_json", "_failed", "_edge").count()
        groups = _groups(grouped, seed)
        representation = _representation(measured, "_out")
    finally:
        measured.unpersist()
    return {
        **counted.asDict(),
        "facets": facets,
        "groups": groups,
        "representation": representation,
    }


QUOTED_OUTPUT = r"""^u?(?:'.*'|".*")$"""
NUMBER_OUTPUT = r"^[+-]?(?:\d+\.?\d*|\.\d+)$"
LEADING_ZERO_OUTPUT = r"^[+-]?0\d"


def _representation(measured: DataFrame, name: str) -> dict[str, int] | None:
    """How a string column's outputs still spell their source (ADR-0025): quoted literals,
    bare null literals, boolean literals, numbers, and numbers with a leading zero (identifier
    evidence). None for a column of any other type: its type already says what it holds."""
    if not isinstance(measured.schema[name].dataType, StringType):
        return None
    out = F.col(name)
    row = measured.select(
        F.count(out).alias("strings"),
        F.count(F.when(out.rlike(QUOTED_OUTPUT), 1)).alias("quoted"),
        F.count(F.when(out.isin("None", "null"), 1)).alias("null_literal"),
        F.count(F.when(out.isin("True", "False", "true", "false"), 1)).alias("boolean_literal"),
        F.count(F.when(out.rlike(NUMBER_OUTPUT), 1)).alias("number"),
        F.count(F.when(out.rlike(LEADING_ZERO_OUTPUT), 1)).alias("leading_zero"),
    ).first()
    assert row is not None
    return row.asDict()


def _groups(grouped: DataFrame, seed: str) -> list[dict[str, Any]]:
    """The most frequent failed and edge groups, then a draw of the groups that did not fail
    weighted by their counts: each group's key is u ** (1 / count) for a seeded uniform u
    (Efraimidis-Spirakis), so the first `POOL_SAMPLED` by key are a weighted sample without
    replacement over every group, rare values included, the same for the same seed."""
    picks: list[tuple[str, DataFrame]] = [
        (
            "failed",
            grouped.where("_failed")
            .orderBy(F.desc("count"), "_input_json", "_output_json")
            .limit(POOL_FAILURES),
        ),
        (
            "edge",
            grouped.where("_edge AND NOT _failed")
            .orderBy(F.desc("count"), "_input_json", "_output_json")
            .limit(POOL_EDGE),
        ),
    ]
    keyed = grouped.where(~F.col("_failed")).withColumn(
        "_key", F.log(_uniform(seed, "_input_json", "_output_json", "_edge")) / F.col("count")
    )
    picks.append(
        (
            "sampled",
            keyed.orderBy(F.desc("_key"), "_input_json", "_output_json").limit(POOL_SAMPLED),
        )
    )
    out: list[dict[str, Any]] = []
    for kind, frame in picks:
        for rank, row in enumerate(frame.collect()):
            out.append(
                {
                    "input": json.loads(row["_input_json"]),
                    "output": json.loads(row["_output_json"])[0],
                    "failed": bool(row["_failed"]),
                    "edge": bool(row["_edge"]),
                    "count": row["count"],
                    "pool": kind,
                    "rank": rank,
                }
            )
    return out


def candidate_expr(paths: Sequence[SpecPath], calls: Sequence[OperatorCall]) -> str:
    """A chain over source paths as one expression, as the generated steps compute it: the
    first path through each call, a multi-input first call taking every path."""
    from dma.spec.operators import REGISTRY

    expr = source_expr(paths[0])
    for n, call in enumerate(calls):
        inputs = [expr]
        if n == 0 and REGISTRY[call.op].multi_input:
            inputs += [source_expr(p) for p in paths[1:]]
        expr = call_expr(call, inputs)
    return expr


def _measure_candidates(
    rows: DataFrame,
    candidates: Sequence[dict[str, Any]],
    domain: ExpectedDomain | None,
    cardinality: Cardinality,
    screening: Screening,
) -> list[dict[str, Any]]:
    """Every candidate's exact chain, outputs and facet shares; candidates Spark can analyse
    run `CANDIDATE_CHUNK` at a time in one select and one aggregate. A chunk that fails is
    retried one candidate at a time, so one bad candidate never hides the others."""
    results: list[dict[str, Any]] = [
        {"source_paths": list(c["source_paths"]), "transform": list(c.get("transform", ()))}
        for c in candidates
    ]
    ready: list[tuple[int, Column]] = []
    for n, candidate in enumerate(candidates):
        try:
            paths = [SpecPath.parse(p) for p in candidate["source_paths"]]
            calls = [_OPERATOR.validate_python(raw) for raw in candidate.get("transform", ())]
            value = _code(candidate_expr(paths, calls))
            rows.select(value).schema  # noqa: B018 - analysis only
        except Exception as exc:
            if is_fatal(exc):
                raise
            results[n]["error"] = _first_line(exc)
            continue
        ready.append((n, value))
    for start in range(0, len(ready), CANDIDATE_CHUNK):
        chunk = ready[start : start + CANDIDATE_CHUNK]
        try:
            measured = _measure_chunk(rows, chunk, domain, cardinality, screening)
        except Exception as exc:
            if is_fatal(exc):
                raise
            measured = {}
            for one in chunk:
                try:
                    measured |= _measure_chunk(rows, [one], domain, cardinality, screening)
                except Exception as inner:
                    if is_fatal(inner):
                        raise
                    measured[one[0]] = {"error": _first_line(inner)}
        for n, found in measured.items():
            results[n] |= found
    return results


def _measure_chunk(
    rows: DataFrame,
    chunk: Sequence[tuple[int, Column]],
    domain: ExpectedDomain | None,
    cardinality: Cardinality,
    screening: Screening,
) -> dict[int, dict[str, Any]]:
    executed = rows.select(*[value.alias(f"_c{n}") for n, value in chunk]).cache()
    try:
        declared = domain.facets() if domain is not None else ()
        aggregates = []
        for n, _ in chunk:
            aggregates += _facet_counts(f"_c{n}", domain, prefix=f"_c{n}_")
        counted = executed.select(*aggregates).first()
        assert counted is not None
        out: dict[int, dict[str, Any]] = {}
        for n, _ in chunk:
            outputs = counted[f"_c{n}_n"]
            shares = _shares(counted, f"_c{n}_", domain, outputs, cardinality)
            others = [f for f in declared if f != "cardinality"]
            if (
                domain is not None
                and domain.cardinality == "low"
                and outputs >= screening.min_outputs
                and all(shares.get(f, 0.0) >= screening.consistent_min for f in others)
            ):
                shares["cardinality"] = _low_cover(executed, f"_c{n}", outputs, cardinality)
            out[n] = {"outputs": outputs, "facets": shares if outputs else {}}
        return out
    finally:
        executed.unpersist()


def _facet_counts(name: str, domain: ExpectedDomain | None, *, prefix: str) -> list[Column]:
    """Aggregates over column `name`: its non-null values, distinct values and how many fit
    each declared facet (range, accepted values, pattern by Spark's own Java regex)."""
    value = F.col(name)
    present = value.isNotNull()
    aggregates = [
        F.count(value).alias(f"{prefix}n"),
        F.count_distinct(value).alias(f"{prefix}distinct"),
    ]
    if domain is None:
        return aggregates
    facets = domain.facets()
    if "range" in facets:
        inside = present
        if domain.min is not None:
            inside = inside & (value >= F.lit(domain.min))
        if domain.max is not None:
            inside = inside & (value <= F.lit(domain.max))
        aggregates.append(F.count(F.when(inside, 1)).alias(f"{prefix}range"))
    if "accepted_values" in facets:
        accepted = present & value.cast("string").isin(*(domain.accepted_values or ()))
        aggregates.append(F.count(F.when(accepted, 1)).alias(f"{prefix}accepted_values"))
    if "pattern" in facets:
        matched = present & value.cast("string").rlike(f"^(?:{domain.pattern})$")
        aggregates.append(F.count(F.when(matched, 1)).alias(f"{prefix}pattern"))
    return aggregates


def _shares(
    counted: Any, prefix: str, domain: ExpectedDomain | None, n: int, cardinality: Cardinality
) -> dict[str, float]:
    if domain is None or not domain.facets() or n == 0:
        return {}
    shares: dict[str, float] = {}
    for facet in ("range", "accepted_values", "pattern"):
        if facet in domain.facets():
            shares[facet] = counted[f"{prefix}{facet}"] / n
    distinct = counted[f"{prefix}distinct"]
    if domain.cardinality == "unique":
        shares["cardinality"] = distinct / n
    elif domain.cardinality == "high":
        shares["cardinality"] = min(1.0, distinct / n / cardinality.high_distinct_share)
    return shares


def _low_cover(frame: DataFrame, name: str, n: int, cardinality: Cardinality) -> float:
    """`low` cardinality: the share of the values covered by the K most frequent, K the
    smaller of `low_top_values` and `low_top_share` of the values (so a small sample is not
    covered by its own every value)."""
    value = F.col(name)
    k = max(1, min(cardinality.low_top_values, math.ceil(n * cardinality.low_top_share)))
    top = frame.where(value.isNotNull()).groupBy(value).count().orderBy(F.desc("count")).limit(k)
    covered = top.select(F.sum("count")).first()
    assert covered is not None
    return (covered[0] or 0) / n


def _facet_shares(
    frame: DataFrame,
    name: str,
    domain: ExpectedDomain | None,
    cardinality: Cardinality,
) -> dict[str, float]:
    """The share of the non-null values in `name` that fit each declared facet; empty when
    the domain declares none or there are no values. Cardinality: `unique` is distinct values
    over values; `low` as `_low_cover`; `high` distinct over values relative to
    `high_distinct_share`, capped at 1."""
    if domain is None or not domain.facets():
        return {}
    counted = frame.select(*_facet_counts(name, domain, prefix="_f_")).first()
    assert counted is not None
    n = counted["_f_n"]
    shares = _shares(counted, "_f_", domain, n, cardinality)
    if n and domain.cardinality == "low":
        shares["cardinality"] = _low_cover(frame, name, n, cardinality)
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
                [
                    MappingRequest(r["mapping_id"], tuple(r["candidates"]), str(r["seed"]))
                    for r in spec["requests"]
                ],
                edge_positions=spec["edge_positions"],
                cardinality=Cardinality(**spec["cardinality"]),
                screening=Screening(**spec["screening"]),
            )
    finally:
        spark.stop()
    write_json(args.out, result)


if __name__ == "__main__":
    main()
