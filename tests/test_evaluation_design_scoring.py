"""Scoring the agent's own design against the reference (ADR-0025, change 1).

Pure functions on small synthetic specs (a product catalogue, not the benchmark): semantic
correspondence by entity, source path and extracted key; design quality with one denominator;
source coverage; and the agent run's rows translated to reference names for golden records.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from dma.evaluation.reference import ReferenceMappings
from dma.evaluation.scoring import (
    ObservedRow,
    correspond,
    extracted_key,
    score_design,
    source_coverage,
    translate_observed,
    type_family,
    without_columns,
)
from dma.spec.models import MigrationSpec
from dma.spec.operators import GetField, ParseEmbedded, Trim

pytestmark = pytest.mark.unit

PARSE = {"op": "parse_embedded", "format": "python_literal", "ddl": "map<string,boolean>"}


def _column(name: str, type_: str, *hints: str) -> dict:
    return {
        "name": name,
        "type": type_,
        "nullable": name not in ("sku", "tag"),
        "description": "",
        "semantic_role": None,
        "expected_domain": None,
        "source_hints": list(hints),
    }


def _entity(name: str, columns: list[dict], pk: list[str], explode: str | None = None) -> dict:
    row_source: dict = {"kind": "root"}
    if explode:
        row_source = {
            "kind": "explode",
            "path": explode,
            "pre_transform": {"op": "split_to_array", "delimiter": ","},
        }
    return {
        "name": name,
        "description": "",
        "grain": f"one {name}",
        "row_source": row_source,
        "primary_key": pk,
        "dedup": None,
        "foreign_keys": [],
        "columns": columns,
    }


def _mapping(n: int, target: str, paths: list[str], transform=(), unsupported=None) -> dict:
    return {
        "mapping_id": f"m-{n:03d}",
        "target": target,
        "design_version": 1,
        "source_paths": [] if unsupported else paths,
        "transform": [] if unsupported else list(transform),
        "unsupported": unsupported,
        "review": {"status": "approved", "reviewer": "test"},
    }


def _spec(entities: list[dict], mappings: list[dict], dispositions=()) -> MigrationSpec:
    return MigrationSpec.model_validate(
        {
            "spec_version": 1,
            "status": "draft",
            "origin": "agent",
            "source": {"source_id": "s", "contract_id": "c", "schema_fingerprint": "-"},
            "design": {"design_version": 1, "entities": entities},
            "mappings": mappings,
            "source_dispositions": list(dispositions),
        }
    )


def _reference() -> tuple[ReferenceMappings, MigrationSpec]:
    """sku (a code, string), price (decimal), two keys of the embedded `features` dict, a
    column the profile cannot fill, and one tag per row of the exploded `tags` string."""
    labels = ReferenceMappings.model_validate(
        {
            "design_version": 1,
            "mappings": [
                {"id": "rm-001", "target": "product.sku", "source_paths": ["sku"],
                 "transform_class": ["trim"]},
                {"id": "rm-002", "target": "product.price", "source_paths": ["price"],
                 "transform_class": ["cast"],
                 "alternatives": [{"source_paths": ["list_price"], "transform_class": ["cast"]}]},
                {"id": "rm-003", "target": "product.features_wifi", "source_paths": ["features"],
                 "transform_class": ["parse_embedded", "get_field"]},
                {"id": "rm-004", "target": "product.features_vegan", "source_paths": ["features"],
                 "transform_class": ["parse_embedded", "get_field"]},
                {"id": "rm-005", "target": "product.weight", "source_paths": ["weight"],
                 "transform_class": ["cast"]},
                {"id": "rm-006", "target": "product_tag.tag", "source_paths": ["@elem"],
                 "transform_class": ["identity"]},
            ],
        }
    )  # fmt: skip
    spec = _spec(
        [
            _entity(
                "product",
                [
                    _column("sku", "string"),
                    _column("price", "decimal(8,2)"),
                    _column("features_wifi", "boolean"),
                    _column("features_vegan", "boolean"),
                    _column("weight", "double"),
                ],
                ["sku"],
            ),
            _entity("product_tag", [_column("tag", "string")], ["tag"], explode="tags[]"),
        ],
        [
            _mapping(1, "product.sku", ["sku"], [{"op": "trim"}]),
            _mapping(2, "product.price", ["price"], [{"op": "cast", "to": "decimal(8,2)"}]),
            _mapping(3, "product.features_wifi", ["features"], [PARSE, _get("wifi")]),
            _mapping(4, "product.features_vegan", ["features"], [PARSE, _get("vegan")]),
            _mapping(5, "product.weight", ["weight"], unsupported="the source has no weight"),
            _mapping(6, "product_tag.tag", ["@elem"]),
        ],
    )
    return labels, spec


def _get(*path: str) -> dict:
    return {"op": "get_field", "path": list(path)}


def test_type_families_join_numeric_kinds_and_keep_the_rest_apart():
    assert type_family("double") == type_family("decimal(2,1)") == "fractional"
    assert type_family("int") == type_family("bigint") == "integral"
    assert type_family("string") != type_family("boolean")
    assert type_family("array<int>") == "array<integral>"


def test_the_extracted_key_is_every_get_field_path_in_order():
    chain = (ParseEmbedded(format="json", ddl="map<string,string>"), GetField(path=("a", "b")))
    assert extracted_key(chain) == ("a", "b")
    assert extracted_key((Trim(),)) == ()


def test_keys_tell_apart_columns_from_one_dict_and_an_opaque_column_matches_neither():
    labels, reference = _reference()
    agent = _spec(
        [
            _entity(
                "item",  # names differ from the reference: matching never reads them
                [
                    _column("code", "string", "sku"),
                    _column("cost", "double", "list_price"),  # an alternative's path
                    _column("has_vegan", "boolean", "features"),
                    _column("features_raw", "string", "features"),
                ],
                ["code"],
            ),
            _entity("label", [_column("value", "string", "@elem")], ["value"], explode="tags[]"),
        ],
        [
            _mapping(1, "item.code", ["sku"]),
            _mapping(2, "item.cost", ["list_price"], [{"op": "cast", "to": "double"}]),
            _mapping(3, "item.has_vegan", ["features"], [PARSE, _get("vegan")]),
            _mapping(4, "item.features_raw", ["features"]),
            _mapping(5, "label.value", ["@elem"]),
        ],
    )
    corr = correspond(labels, reference, agent)
    assert corr.entities == {"product": "item", "product_tag": "label"}
    found = {m.reference: m.agent for m in corr.matches}
    assert found == {
        "product.sku": "item.code",
        "product.price": "item.cost",
        "product.features_wifi": None,  # the raw string extracts no key; vegan's key is vegan
        "product.features_vegan": "item.has_vegan",
        "product_tag.tag": "label.value",
    }
    # weight cannot be filled from this source: out of every denominator, and named
    assert corr.not_applicable == {"product.weight": "the source has no weight"}
    wifi = next(m for m in corr.matches if m.reference == "product.features_wifi")
    assert "wants key wifi" in wifi.why and "features_raw extracts no key" in wifi.why

    scored = score_design(corr)
    assert (scored.columns.numerator, scored.columns.denominator) == (4, 5)
    # price decimal(8,2) vs double: wrong exactly, right by family; the missing column misses
    assert (scored.types_exact.numerator, scored.types_exact.denominator) == (3, 5)
    assert (scored.types_family.numerator, scored.types_family.denominator) == (4, 5)
    assert any(f.startswith("product.features_wifi:") for f in scored.types_family.failures)


def test_a_missing_column_stays_in_the_denominator_and_its_disposition_is_named():
    labels, reference = _reference()
    agent = _spec(
        [_entity("product", [_column("sku", "string", "sku")], ["sku"])],
        [_mapping(1, "product.sku", ["sku"])],
        dispositions=[{"path": "features", "status": "excluded", "reason": "hard to parse"}],
    )
    corr = correspond(labels, reference, agent)
    scored = score_design(corr)
    assert (scored.columns.numerator, scored.columns.denominator) == (1, 5)
    assert corr.unmatched_agent_entities == ()
    why = {m.reference: m.why for m in corr.matches}
    assert why["product.features_wifi"] == (
        "no column reads features (features excluded: hard to parse)"
    )
    assert why["product_tag.tag"] == "no agent entity reads rows like product_tag"


def test_an_agent_entity_with_no_reference_counterpart_is_reported():
    labels, reference = _reference()
    agent = _spec(
        [
            _entity("product", [_column("sku", "string", "sku")], ["sku"]),
            _entity("other_tag", [_column("t", "string", "@elem")], ["t"], explode="others[]"),
        ],
        [_mapping(1, "product.sku", ["sku"]), _mapping(2, "other_tag.t", ["@elem"])],
    )
    corr = correspond(labels, reference, agent)
    assert corr.entities == {"product": "product"}
    assert corr.unmatched_agent_entities == ("other_tag",)


@dataclass(frozen=True)
class _Field:
    path: str
    type: str


FIELDS = [
    _Field("sku", "string"),
    _Field("price", "double"),
    _Field("features", "string"),
    _Field("specs", "string"),
    _Field("notes", "string"),
    _Field("meta", "struct"),
    _Field("meta.a", "string"),
    _Field("meta.b", "string"),
]


def test_coverage_counts_leaves_by_disposition_and_embedded_paths_by_how_they_are_read():
    spec = _spec(
        [
            _entity(
                "product",
                [
                    _column("sku", "string", "sku"),
                    _column("price", "double", "price"),
                    _column("wifi", "boolean", "features"),
                    _column("specs", "string", "specs"),
                ],
                ["sku"],
            )
        ],
        [
            _mapping(1, "product.sku", ["sku"]),
            _mapping(2, "product.price", ["price"]),
            _mapping(3, "product.wifi", ["features"], [PARSE, _get("wifi")]),
            _mapping(4, "product.specs", ["specs"]),
        ],
        dispositions=[
            {"path": "notes", "status": "excluded", "reason": "free text, not meaningful"},
            {"path": "meta", "status": "unmapped", "reason": "left for later"},
        ],
    )
    cov = source_coverage(spec, FIELDS, embedded={"features", "specs", "notes"})
    counts = {k: (s.numerator, s.denominator) for k, s in cov.items()}
    assert counts == {
        "leaves_read": (4, 7),  # sku, price, features, specs; containers are not leaves
        "leaves_unmapped": (2, 7),  # meta.a and meta.b, under the struct's disposition
        "leaves_excluded": (1, 7),
        "leaves_unsupported": (0, 7),
        "embedded_extracted": (1, 3),
        "embedded_opaque": (1, 3),
        "embedded_disposed": (1, 3),
    }
    assert cov["leaves_excluded"].failures == ("notes: free text, not meaningful",)
    assert cov["embedded_opaque"].failures == ("specs: read whole by product.specs",)
    assert cov["embedded_disposed"].failures == ("notes: excluded: free text, not meaningful",)


def test_agent_rows_are_renamed_to_reference_names_and_unmatched_columns_are_absent():
    labels, reference = _reference()
    agent = _spec(
        [
            _entity(
                "item",
                [
                    _column("code", "string", "sku"),
                    _column("features_raw", "string", "features"),
                ],
                ["code"],
            ),
            _entity("extra", [_column("x", "string", "@elem")], ["x"], explode="others[]"),
        ],
        [
            _mapping(1, "item.code", ["sku"]),
            _mapping(2, "item.features_raw", ["features"]),
            _mapping(3, "extra.x", ["@elem"]),
        ],
    )
    corr = correspond(labels, reference, agent)
    observed = {
        "item": {"i1": [ObservedRow("loaded", {"code": "A1", "features_raw": "{'wifi': True}"})]},
        "extra": {"i1": [ObservedRow("loaded", {"x": "y"})]},
    }
    translated = translate_observed(observed, corr)
    # product_tag has no agent entity, so it is not in the translation: its rows miss
    assert set(translated) == {"product"}
    (row,) = translated["product"]["i1"]
    assert row.disposition == "loaded"
    assert row.values == {"sku": "A1"}  # features_wifi absent: its golden cells miss


def test_cells_of_columns_the_source_cannot_fill_are_taken_out_of_golden_scoring():
    from pathlib import Path

    from dma.evaluation.reference import DONT_CARE, load_golden

    golden = load_golden(Path(__file__).parents[1] / "eval" / "fixtures" / "golden_records.yaml")
    targets = {"business.alcohol", "business.ambience_casual"}
    kept, removed = without_columns(golden, targets)
    # the fixture's four loaded businesses each expect both as null: 8 cells
    assert removed == 8
    for record in kept.records:
        for row in record.expected.get("business", ()):
            assert row.values.get("alcohol", DONT_CARE) == DONT_CARE
            assert row.values.get("ambience_casual", DONT_CARE) == DONT_CARE
    assert without_columns(golden, ())[1] == 0
