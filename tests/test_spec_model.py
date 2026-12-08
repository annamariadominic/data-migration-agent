"""MigrationSpec through its canonical JSON form (ADR-0006, ADR-0008)."""

import json

import pytest
from pydantic import ValidationError

from dma.spec.models import MigrationSpec
from dma.spec.paths import ELEMENT, SpecPath


def _load(raw: dict) -> MigrationSpec:
    return MigrationSpec.from_json(json.dumps(raw))


@pytest.mark.unit
def test_a_hand_written_spec_validates_with_p0_core_fields_defaulted(hand_written_spec):
    spec = _load(hand_written_spec)

    assert spec.status == "draft"
    assert spec.objective_ref is None
    assert spec.design.validation is None
    assert spec.design.rejected_gold == ()
    assert spec.design.unanswered_questions == ()
    assert spec.change_log == ()
    assert spec.mappings[0].transform == ()
    assert spec.mappings[0].score is None
    assert spec.rules[0].severity == "quarantine"


@pytest.mark.unit
def test_paths_in_the_spec_are_segment_lists_written_as_display_strings(hand_written_spec):
    spec = _load(hand_written_spec)

    assert spec.mappings[1].source_paths == (SpecPath(("Stars-Raw",)),)
    row_source = spec.design.entities[1].row_source
    assert row_source.kind == "explode"
    assert row_source.path.segments == ("categories", ELEMENT)
    written = json.loads(spec.to_json())
    assert written["mappings"][1]["source_paths"] == ["`Stars-Raw`"]
    assert written["design"]["entities"][1]["row_source"]["path"] == "categories[]"


@pytest.mark.unit
def test_operator_calls_are_told_apart_by_op_with_their_own_args(hand_written_spec):
    spec = _load(hand_written_spec)

    trim, cast = spec.mappings[1].transform
    assert trim.op == "trim"
    assert cast.op == "cast" and cast.to == "double"
    null_if = spec.mappings[2].transform[0]
    assert null_if.op == "null_if" and null_if.values == ("", "n/a")


@pytest.mark.unit
@pytest.mark.parametrize(
    "transform",
    [
        [{"op": "no_such_op"}],
        [{"op": "cast"}],
        [{"op": "trim", "to": "double"}],
        [{"op": "cast", "to": "not a type"}],
    ],
)
def test_unknown_operators_and_wrong_args_are_refused(transform, hand_written_spec):
    hand_written_spec["mappings"][1]["transform"] = transform

    with pytest.raises(ValidationError):
        _load(hand_written_spec)


@pytest.mark.unit
@pytest.mark.parametrize(
    "change",
    [
        {"severity": "error"},
        {"kind": "made_up"},
        {"rule_id": "rule-1"},
        {"allow_null": "sometimes"},
    ],
)
def test_quality_rules_are_validated(change, hand_written_spec):
    hand_written_spec["rules"][0].update(change)

    with pytest.raises(ValidationError):
        _load(hand_written_spec)


@pytest.mark.unit
def test_a_bronze_section_is_refused(hand_written_spec):
    hand_written_spec["bronze"] = {"table": "x"}

    with pytest.raises(ValidationError):
        _load(hand_written_spec)


@pytest.mark.unit
def test_duplicate_mapping_ids_are_refused(hand_written_spec):
    hand_written_spec["mappings"][1]["mapping_id"] = "m-001"

    with pytest.raises(ValidationError, match="m-001"):
        _load(hand_written_spec)


@pytest.mark.unit
def test_an_overridden_design_validation_needs_a_reason(hand_written_spec):
    hand_written_spec["design"]["validation"] = {
        "status": "overridden",
        "findings": ["pk not unique"],
    }

    with pytest.raises(ValidationError, match="reason"):
        _load(hand_written_spec)


@pytest.mark.unit
def test_the_canonical_json_round_trips_byte_for_byte(hand_written_spec):
    hand_written_spec["design"]["gold"][0]["group_by"][0]["as"] = "city"
    hand_written_spec["rules"][0]["params"] = {"min": 0.5, "max": 5, "note": "ünïcode"}
    hand_written_spec["design"]["validation"] = {
        "status": "overridden",
        "findings": ["pk not unique"],
        "reason": "known duplicates",
        "who": "anna",
    }
    text = _load(hand_written_spec).to_json()

    assert MigrationSpec.from_json(text).to_json() == text
    assert text == json.dumps(json.loads(text), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    assert json.loads(text)["origin"] == "hand_written"


@pytest.mark.unit
@pytest.mark.parametrize(
    "where",
    [
        lambda raw: raw["design"]["entities"][1]["row_source"].update(path="@elem.tags[]"),
        lambda raw: raw["source_dispositions"][0].update(path="@elem.x"),
    ],
)
def test_elem_is_refused_where_paths_are_absolute_from_the_record_root(hand_written_spec, where):
    where(hand_written_spec)

    with pytest.raises(ValidationError, match="@elem"):
        _load(hand_written_spec)


@pytest.mark.unit
@pytest.mark.parametrize(
    "change",
    [
        {"source_paths": []},
        {"unsupported": "no representable source", "transform": [{"op": "trim"}]},
    ],
)
def test_a_mapping_needs_an_input_unless_it_is_unsupported(hand_written_spec, change):
    hand_written_spec["mappings"][1].update(change)

    with pytest.raises(ValidationError, match="m-002"):
        _load(hand_written_spec)


@pytest.mark.unit
def test_an_unsupported_mapping_needs_no_source_path(hand_written_spec):
    hand_written_spec["mappings"][1].update(
        source_paths=[], transform=[], unsupported="no representable source"
    )

    assert _load(hand_written_spec).mappings[1].unsupported == "no representable source"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("change", "named"),
    [
        (lambda s: s["design"]["entities"][1].update(name="business"), "business"),
        (
            lambda s: s["design"]["entities"][0]["columns"].append(
                {"name": "stars", "type": "int"}
            ),
            "stars",
        ),
        (lambda s: s["design"]["gold"].append(dict(s["design"]["gold"][0])), "stars_by_city"),
    ],
)
def test_duplicate_names_in_the_design_are_refused(hand_written_spec, change, named):
    change(hand_written_spec)

    with pytest.raises(ValidationError, match=named):
        _load(hand_written_spec)


@pytest.mark.unit
def test_foreign_key_column_lists_must_pair_up(hand_written_spec):
    hand_written_spec["design"]["entities"][1]["foreign_keys"] = [
        {
            "name": "fk_business",
            "columns": ["business_id", "category"],
            "ref_entity": "business",
            "ref_columns": ["business_id"],
        }
    ]

    with pytest.raises(ValidationError, match="fk_business"):
        _load(hand_written_spec)


@pytest.mark.unit
def test_a_spec_from_another_model_version_is_refused(hand_written_spec):
    hand_written_spec["model_version"] = 2

    with pytest.raises(ValidationError):
        _load(hand_written_spec)


@pytest.mark.unit
def test_parent_version_starts_at_one(hand_written_spec):
    hand_written_spec["parent_version"] = 0

    with pytest.raises(ValidationError, match="parent_version"):
        _load(hand_written_spec)


@pytest.mark.unit
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_floats_are_refused(hand_written_spec, value):
    hand_written_spec["mappings"][2]["transform"][0]["values"] = [value]

    with pytest.raises(ValidationError, match="finite"):
        MigrationSpec.model_validate(hand_written_spec)


@pytest.mark.unit
@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_from_json_refuses_non_finite_tokens(hand_written_spec, token):
    hand_written_spec["rules"][0]["params"] = {"min": "PLACEHOLDER"}
    text = json.dumps(hand_written_spec).replace('"PLACEHOLDER"', token)

    with pytest.raises(ValueError, match=token):
        MigrationSpec.from_json(text)


@pytest.mark.unit
@pytest.mark.parametrize("type_", ["decimal(10,2)", "decimal(38,38)", "array<decimal(1,0)>"])
def test_valid_decimal_types_are_accepted(hand_written_spec, type_):
    hand_written_spec["design"]["entities"][0]["columns"][1]["type"] = type_

    _load(hand_written_spec)


@pytest.mark.unit
@pytest.mark.parametrize(
    "type_", ["decimal(0,0)", "decimal(2,3)", "decimal(39,2)", "array<decimal(0,0)>"]
)
def test_invalid_decimal_types_are_refused(hand_written_spec, type_):
    hand_written_spec["design"]["entities"][0]["columns"][1]["type"] = type_

    with pytest.raises(ValidationError, match="invalid decimal type"):
        _load(hand_written_spec)
