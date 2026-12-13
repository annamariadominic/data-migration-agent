"""`representation_fit` (ADR-0025) on synthetic records: numeric-looking identifiers stay
strings, legitimate strings are never pushed to boolean, sparse paths are not assessed, and an
embedded object kept whole fails. No dataset-specific rule: only roles and profile evidence."""

from __future__ import annotations

import json

import pytest

from dma.config import DesignChecks
from dma.profile import ContractPath, Profile, profile_records
from dma.service.representation_fit import representation_fit
from dma.spec.models import TargetDesign

pytestmark = pytest.mark.unit

THRESHOLDS = DesignChecks(
    pk_unique_min_with_dedup=0.99, fk_containment_min=0.99, type_contradiction_max=0.5
)


def _records(n: int = 40) -> list[dict]:
    rows = []
    for i in range(n):
        rows.append(
            {
                "id": f"{i:08d}",  # zero-padded identifier
                "barcode": f"{4006381333931 + i * 7919:013d}",  # fixed width, all distinct
                "postal": f"{(i * 37) % 100:05d}",  # postal codes with leading zeros
                "open": "True" if i % 3 else ("False" if i % 2 else "None"),
                "label": "True" if i % 2 else "False",  # a title that happens to be a literal
                "price_level": str(1 + i % 4),
                "count_text": str(i * 3),
                "rating": f"{1 + (i % 9) / 2:.1f}",
                "note": "" if i % 5 == 0 else f"note {i}",
                "rare": "True" if i == 0 else None,
                "features": json.dumps({"wifi": i % 2 == 0, "vegan": i % 3 == 0}),
            }
        )
    return rows


FIELDS = [
    ContractPath(p, "string", False)
    for p in (
        "id",
        "barcode",
        "postal",
        "open",
        "label",
        "price_level",
        "count_text",
        "rating",
        "note",
        "rare",
        "features",
    )
]


def _profile() -> Profile:
    stats = profile_records(_records(), FIELDS)
    return Profile(
        **stats.model_dump(),
        profile_id="p",
        batch_id="b",
        profiler_version="2",
        sample_size=40,
        seed=1,
        top_k=5,
        schema_fingerprint="f",
    )


def _column(name: str, type_: str, hint: str, role: str | None = None) -> dict:
    return {"name": name, "type": type_, "semantic_role": role, "source_hints": [hint]}


def _checks(*columns: dict) -> dict[str, tuple[str, str]]:
    design = TargetDesign.model_validate(
        {
            "design_version": 1,
            "entities": [
                {
                    "name": "item",
                    "row_source": {"kind": "root"},
                    "primary_key": ["item_id"],
                    "columns": list(columns),
                }
            ],
        }
    )
    return {
        c.target.split(" <- ")[0]: (c.status, c.detail)
        for c in representation_fit(design, _profile(), THRESHOLDS)
    }


def test_identifiers_codes_and_postal_codes_stay_strings():
    got = _checks(
        _column("item_id", "string", "id", "identifier"),
        _column("barcode", "string", "barcode", None),  # no role: counter-evidence decides
        _column("postal_code", "string", "postal", "address"),
    )
    assert {k: s for k, (s, _) in got.items()} == {
        "item_id": "passed",
        "barcode": "passed",
        "postal_code": "passed",
    }
    assert "fixed width 13" in got["barcode"][1]


def test_the_reverse_rule_fails_a_numeric_identifier():
    got = _checks(
        _column("item_id", "bigint", "id", "identifier"),
        _column("barcode", "bigint", "barcode", "code"),
        _column("postal_code", "int", "postal", "address"),
    )
    assert {k: s for k, (s, _) in got.items()} == {
        "item_id": "failed",
        "barcode": "failed",
        "postal_code": "failed",
    }
    assert "keep string" in got["barcode"][1] and "leading zeros" in got["item_id"][1]


def test_boolean_literals_fail_a_string_flag_but_not_a_title():
    got = _checks(
        _column("item_id", "string", "id", "identifier"),
        _column("is_open", "string", "open", "flag"),
        _column("label", "string", "label", "name"),
        _column("is_open_typed", "boolean", "open", "flag"),
    )
    assert got["is_open"][0] == "failed" and "declare boolean" in got["is_open"][1]
    assert got["label"][0] == "advisory"
    assert got["is_open_typed"][0] == "passed"


def test_numbers_fail_only_for_a_measure_and_are_advisory_without_a_role():
    got = _checks(
        _column("item_id", "string", "id", "identifier"),
        _column("count", "string", "count_text", "measure"),
        _column("price_level", "string", "price_level", None),
        _column("rating", "double", "rating", "measure"),
    )
    assert got["count"][0] == "failed" and "declare a numeric type" in got["count"][1]
    assert got["price_level"][0] == "advisory"
    assert got["rating"][0] == "passed"


def test_empty_strings_are_values_and_sparse_paths_are_not_assessed():
    got = _checks(
        _column("item_id", "string", "id", "identifier"),
        _column("note", "string", "note", "text"),
        _column("rare", "string", "rare", "flag"),
    )
    assert got["note"][0] == "passed"
    assert got["rare"][0] == "not_assessed" and "too sparse" in got["rare"][1]


def test_an_embedded_object_kept_whole_fails_and_per_key_columns_pass():
    whole = _checks(
        _column("item_id", "string", "id", "identifier"),
        _column("features", "string", "features", None),
    )
    assert whole["features"][0] == "failed" and "vegan, wifi" in whole["features"][1]
    per_key = _checks(
        _column("item_id", "string", "id", "identifier"),
        _column("features_wifi", "boolean", "features", "flag"),
        _column("features_vegan", "boolean", "features", "flag"),
    )
    assert per_key["features_wifi"][0] == per_key["features_vegan"][0] == "passed"


def test_a_code_role_fails_numeric_typing_without_counter_evidence():
    # five-digit classification codes: no leading zeros, no fixed width, many repeats
    got = _checks(
        _column("item_id", "string", "id", "identifier"),
        _column("level_code", "bigint", "price_level", "code"),
        _column("level", "int", "price_level", None),
    )
    assert got["level_code"][0] == "failed" and "keep string" in got["level_code"][1]
    assert got["level"][0] == "passed"
