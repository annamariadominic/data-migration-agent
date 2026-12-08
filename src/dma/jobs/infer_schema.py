"""The `infer_schema` job: a batch's source contract (ADR-0003, ADR-0007).

The contract is the Spark schema of the batch's parseable records plus the schema fingerprint.
Every node of the schema becomes a contract field, element paths (`x[]`) included, with its
Spark simple type: `struct` and `array` for containers, so a change inside one moves only the
paths that changed, and Spark's simple-string name (`string`, `bigint`, ...) for the rest.
A field is `all_null` when it never holds a value in the batch.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

from pyspark.sql import SparkSession
from pyspark.sql import functions as F
from pyspark.sql.types import ArrayType, DataType, StructType

from dma.spec.paths import ELEMENT, Segment, SpecPath


@dataclass(frozen=True)
class ContractField:
    path: str  # display form of the shared path notation
    type: str  # Spark simple type; `struct` / `array` for containers
    all_null: bool


def infer_contract(spark: SparkSession, landing: Path | str) -> dict:
    """The contract of the landing's parseable rows (`_parse_error` null): `spark.read.json`
    with samplingRatio 1.0 over every one of them. Rows json.loads refused never reach Spark,
    even ones Spark would accept (single quotes, a top-level array)."""
    rows = spark.read.parquet(str(landing))
    parseable = rows.where(F.col("_parse_error").isNull()).select("_raw")
    raw = parseable.rdd.map(lambda row: row[0]).cache()
    try:
        total, count = rows.count(), raw.count()
        schema = present = StructType([])
        if count:
            # DROPMALFORMED: a record Spark still cannot read adds no `_corrupt_record` column
            reader = spark.read.option("samplingRatio", 1.0).option("mode", "DROPMALFORMED")
            schema = reader.json(raw).schema
            present = reader.option("dropFieldIfAllNull", True).json(raw).schema
    finally:
        raw.unpersist()
    fields = contract_fields(schema, present)
    return {
        "spark_schema": schema.jsonValue(),
        "fields": [asdict(f) for f in fields],
        "schema_fingerprint": schema_fingerprint(fields),
        "parseable_records": count,
        "excluded_records": total - count,
    }


def contract_fields(schema: StructType, present: StructType) -> list[ContractField]:
    """Fields of `schema`, sorted by path. `present` is the schema inferred with all-null
    fields and empty arrays dropped: a path missing from it never holds a value."""
    kept = {path for path, _ in _nodes(present, ())}
    return sorted(
        (
            ContractField(path=str(SpecPath(path)), type=_simple(kind), all_null=path not in kept)
            for path, kind in _nodes(schema, ())
        ),
        key=lambda f: f.path,
    )


def schema_fingerprint(fields: list[ContractField]) -> str:
    """16 hex chars of the sha256 of the sorted (path, type, all_null) set."""
    entries = sorted([f.path, f.type, f.all_null] for f in fields)
    canonical = json.dumps(entries, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def _nodes(
    kind: DataType, prefix: tuple[Segment, ...]
) -> Iterator[tuple[tuple[Segment, ...], DataType]]:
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
