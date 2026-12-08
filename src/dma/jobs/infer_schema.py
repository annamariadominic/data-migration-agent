"""The `infer_schema` job: a batch's source contract (ADR-0003, ADR-0007).

The contract is the Spark schema of the batch's parseable records plus the schema fingerprint.
Every node of the schema becomes a contract field, element paths (`x[]`) included, with its
Spark simple type: `struct` and `array` for containers, so a change inside one moves only the
paths that changed, and Spark's simple-string name (`string`, `bigint`, ...) for the rest.
A field is `all_null` when no record holds a non-null value there.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

from pyspark.sql import Column, DataFrame, SparkSession
from pyspark.sql import functions as F
from pyspark.sql.types import ArrayType, DataType, StructType

from dma.spec.paths import ELEMENT, Segment, SpecPath

Path_ = tuple[Segment, ...]


@dataclass(frozen=True)
class ContractField:
    path: str  # display form of the shared path notation
    type: str  # Spark simple type; `struct` / `array` for containers
    all_null: bool


def infer_contract(spark: SparkSession, landing: Path | str) -> dict:
    """The contract of the landing's parseable rows (`_parse_error` null): `spark.read.json`
    with samplingRatio 1.0 over every one of them. Rows json.loads refused never reach Spark,
    even ones Spark would accept (single quotes, a top-level array). A parseable row Spark
    cannot read fails the job: json.loads is the only authority on the record boundary."""
    rows = spark.read.parquet(str(landing))
    parseable = rows.where(F.col("_parse_error").isNull()).select("_raw")
    raw = parseable.rdd.map(lambda row: row[0]).cache()
    try:
        total, count = rows.count(), raw.count()
        schema, holding = StructType([]), set()
        if count:
            # Spark adds this column when it cannot read a record json.loads accepted. A random
            # name per run, so no source key can be taken for it.
            unreadable = f"_dma_unreadable_{uuid.uuid4().hex}"
            reader = spark.read.option("samplingRatio", 1.0)
            records = reader.option("columnNameOfCorruptRecord", unreadable).json(raw)
            schema = records.schema
            if unreadable in schema.fieldNames():
                raise ValueError("Spark could not read records that json.loads accepted")
            holding = _paths_holding_a_value(records)
    finally:
        raw.unpersist()
    fields = contract_fields(schema, holding)
    return {
        "spark_schema": schema.jsonValue(),
        "fields": [asdict(f) for f in fields],
        "schema_fingerprint": schema_fingerprint(fields),
        "parseable_records": count,
        "parse_error_records": total - count,
    }


def contract_fields(schema: StructType, holding: set[Path_]) -> list[ContractField]:
    """Fields of `schema`, sorted by path; a path not in `holding` is `all_null`."""
    return sorted(
        (
            ContractField(
                path=str(SpecPath(path)), type=_simple(kind), all_null=path not in holding
            )
            for path, kind in _nodes(schema, ())
        ),
        key=lambda f: f.path,
    )


def schema_fingerprint(fields: list[ContractField]) -> str:
    """16 hex chars of the sha256 of the sorted (path, type, all_null) set."""
    entries = sorted([f.path, f.type, f.all_null] for f in fields)
    canonical = json.dumps(entries, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def _paths_holding_a_value(records: DataFrame) -> set[Path_]:
    """Every schema path with a non-null value in some record, in one aggregation pass.
    An empty array or an object of nulls is a value; its elements or fields may not be."""
    paths = [path for path, _ in _nodes(records.schema, ())]
    if not paths:
        return set()
    checks = [
        F.bool_or(F.exists(_values_at(path), lambda v: v.isNotNull())).alias(f"p{i}")
        for i, path in enumerate(paths)
    ]
    found = records.agg(*checks).first()
    assert found is not None
    return {path for i, path in enumerate(paths) if found[f"p{i}"]}


def _values_at(path: Path_) -> Column:
    """An array of every value at `path` in one record, arrays on the way flattened."""
    first, *rest = path
    assert isinstance(first, str)
    values = F.array(F.col("`" + first.replace("`", "``") + "`"))
    for segment in rest:
        if isinstance(segment, str):
            values = F.transform(values, _field(segment))
        else:  # ELEMENT: schema paths hold no @elem
            values = F.flatten(F.filter(values, lambda v: v.isNotNull()))
    return values


def _field(key: str):
    """`v -> v.key` for F.transform, which reads a second lambda parameter as the index."""
    return lambda v: v.getField(key)


def _nodes(kind: DataType, prefix: Path_) -> Iterator[tuple[Path_, DataType]]:
    if isinstance(kind, StructType):
        for field in kind.fields:
            path = (*prefix, field.name)
            yield path, field.dataType
            yield from _nodes(field.dataType, path)
    elif isinstance(kind, ArrayType):
        path = (*prefix, ELEMENT)
        yield path, kind.elementType
        yield from _nodes(kind.elementType, path)


def _simple(kind: DataType) -> str:
    if isinstance(kind, StructType):
        return "struct"
    if isinstance(kind, ArrayType):
        return "array"
    return kind.simpleString()


def main(argv: list[str] | None = None) -> None:
    """`python -m dma.jobs.infer_schema --landing DIR --out contract.json --batch-id ID`."""
    import argparse

    from dma.runtime.session import build_session
    from dma.workspace import write_json

    parser = argparse.ArgumentParser(description="Infer a batch's source contract.")
    parser.add_argument("--landing", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--batch-id", required=True)
    args = parser.parse_args(argv)

    spark = build_session(app_name="dma-infer-schema", table_format="parquet")
    try:
        contract = infer_contract(spark, args.landing)
    finally:
        spark.stop()
    write_json(args.out, {"batch_id": args.batch_id, **contract})


if __name__ == "__main__":
    main()
