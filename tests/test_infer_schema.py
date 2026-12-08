"""The source contract: paths, types, all-null marks and fingerprint (ADR-0003, ADR-0007)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pyspark.sql.types import (
    ArrayType,
    BooleanType,
    DoubleType,
    LongType,
    StringType,
    StructField,
    StructType,
)

from dma.jobs.infer_schema import contract_fields, infer_contract, schema_fingerprint
from dma.runtime.reader import SourceFile, file_sha256, read_jsonl
from dma.spec.paths import SpecPath
from dma.workspace import Workspace


def _struct(*fields: tuple[str, object]) -> StructType:
    return StructType([StructField(name, kind) for name, kind in fields])  # type: ignore[arg-type]


ITEM = _struct(("sku", StringType()), ("tags", ArrayType(StringType())))
SCHEMA = _struct(
    ("Status", StringType()),
    ("items", ArrayType(ITEM)),
    ("notes", StringType()),
    ("ship-to", _struct(("post-code", StringType()))),
    ("status", StringType()),
    ("v2_score", DoubleType()),
)
# Paths holding a value somewhere: everything but notes and the item tags.
EVERY = {
    SpecPath.parse(p).segments
    for p in [
        "`Status`",
        "items",
        "items[]",
        "items[].sku",
        "items[].tags",
        "items[].tags[]",
        "notes",
        "`ship-to`",
        "`ship-to`.`post-code`",
        "status",
        "v2_score",
    ]
}
NOT_ALL_NULL = EVERY - {
    SpecPath.parse(p).segments for p in ["items[].tags", "items[].tags[]", "notes"]
}


@pytest.mark.unit
def test_contract_fields_list_every_path_with_its_simple_type_and_all_null_mark():
    fields = [(f.path, f.type, f.all_null) for f in contract_fields(SCHEMA, NOT_ALL_NULL)]

    assert fields == [
        ("`Status`", "string", False),
        ("`ship-to`", "struct", False),
        ("`ship-to`.`post-code`", "string", False),
        ("items", "array", False),
        ("items[]", "struct", False),
        ("items[].sku", "string", False),
        ("items[].tags", "array", True),
        ("items[].tags[]", "string", True),
        ("notes", "string", True),
        ("status", "string", False),
        ("v2_score", "double", False),
    ]


@pytest.mark.unit
def test_simple_types_are_sparks_names():
    schema = _struct(("n", LongType()), ("b", BooleanType()))
    assert [(f.path, f.type) for f in contract_fields(schema, set())] == [
        ("b", "boolean"),
        ("n", "bigint"),
    ]


@pytest.mark.unit
def test_the_fingerprint_ignores_field_order_and_tracks_types_and_all_null_marks():
    fingerprint = schema_fingerprint(contract_fields(SCHEMA, NOT_ALL_NULL))
    reordered = StructType(list(reversed(SCHEMA.fields)))

    assert schema_fingerprint(contract_fields(reordered, NOT_ALL_NULL)) == fingerprint
    assert schema_fingerprint(contract_fields(SCHEMA, EVERY)) != fingerprint  # no all_null
    retyped = _struct(*[(f.name, f.dataType) for f in SCHEMA.fields if f.name != "v2_score"])
    retyped = retyped.add("v2_score", StringType())
    assert schema_fingerprint(contract_fields(retyped, NOT_ALL_NULL)) != fingerprint


# --- inference on a real landing (spark tier) ------------------------------------------------

FIXTURE = Path(__file__).resolve().parents[1] / "examples" / "fixtures" / "generic_nested_20.jsonl"
# Lines json.loads refuses (or that are not objects) but Spark would read and add fields from.
MALFORMED = (
    b"{'single_quoted': 1}\n"
    b'[{"inside_array": 1}]\n'
    b'{"truncated": \n'
    b'{"dup": 1, "dup": 2}\n'  # Spark would infer `dup` twice and fail as ambiguous
)


def _landing(tmp_path: Path, data: bytes) -> Path:
    source = tmp_path / "batch.jsonl"
    source.write_bytes(data)
    rows = read_jsonl(
        [SourceFile(path=source, relative="batch.jsonl", sha256=file_sha256(source))], source_id="t"
    )
    Workspace.write_landing(rows, tmp_path / "landing")
    return tmp_path / "landing"


@pytest.mark.spark
def test_infer_contract_on_the_generic_fixture(spark, tmp_path):
    landing = _landing(tmp_path, FIXTURE.read_bytes() + MALFORMED)

    contract = infer_contract(spark, landing)

    fields = {f["path"]: (f["type"], f["all_null"]) for f in contract["fields"]}
    assert contract["parseable_records"] == 20 and contract["parse_error_records"] == 4
    # element paths, with their own types
    assert fields["items"] == ("array", False)
    assert fields["items[]"] == ("struct", False)
    assert fields["items[].qty"] == ("bigint", False)
    assert fields["items[].unit_price"] == ("double", False)
    assert fields["items[].tags[]"] == ("string", False)
    # keys differing only in case stay two paths; odd keys are quoted
    assert fields["`Status`"] == ("string", False) and fields["status"] == ("string", False)
    assert fields["`ship-to`.`post-code`"] == ("string", False)
    assert fields["`3d_model`"] == ("string", False)
    # fields null in every record
    assert fields["legacy_code"] == ("string", True)
    assert fields["notes"] == ("string", True)
    assert fields["meta.source.region_code"] == ("string", True)
    assert fields["meta.source.system"] == ("string", False)
    # malformed records add nothing
    assert not {"single_quoted", "inside_array", "truncated", "dup"} & set(fields)
    assert contract["spark_schema"]["type"] == "struct"


@pytest.mark.spark
def test_the_fingerprint_is_stable_across_reruns(spark, tmp_path):
    landing = _landing(tmp_path, FIXTURE.read_bytes())
    first, second = infer_contract(spark, landing), infer_contract(spark, landing)
    assert first["schema_fingerprint"] == second["schema_fingerprint"]
    assert first == second


@pytest.mark.spark
def test_a_batch_with_no_parseable_record_has_an_empty_contract(spark, tmp_path):
    contract = infer_contract(spark, _landing(tmp_path, MALFORMED))
    assert contract["fields"] == [] and contract["parseable_records"] == 0


@pytest.mark.spark
def test_all_null_means_no_record_holds_a_value(spark, tmp_path):
    lines = [
        {"empty": [], "obj": {"a": None}, "deep": [{"x": None, "ys": [None]}], "v": None},
        {"empty": [], "obj": {"a": None}, "deep": None, "v": 1},
    ]
    data = "".join(json.dumps(line) + "\n" for line in lines).encode()

    contract = infer_contract(spark, _landing(tmp_path, data))

    all_null = {f["path"]: f["all_null"] for f in contract["fields"]}
    assert all_null == {
        "deep": False,
        "deep[]": False,
        "deep[].x": True,
        "deep[].ys": False,
        "deep[].ys[]": True,
        "empty": False,  # an empty array is a value; it has no elements
        "empty[]": True,
        "obj": False,  # an object whose fields are all null is still a value
        "obj.a": True,
        "v": False,
    }


@pytest.mark.spark
def test_a_source_key_cannot_collide_with_the_unreadable_record_column(spark, tmp_path):
    data = b'{"_dma_unreadable_record": "a real value", "_corrupt_record": 1}\n'
    contract = infer_contract(spark, _landing(tmp_path, data))
    fields = {f["path"]: (f["type"], f["all_null"]) for f in contract["fields"]}
    assert fields == {
        "_dma_unreadable_record": ("string", False),
        "_corrupt_record": ("bigint", False),
    }
