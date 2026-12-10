"""The static design validator and the proposal converter (T16, ADR-0020).

Each test plants one fault in an otherwise valid L2 answer and checks the validator names it.
"""

from __future__ import annotations

import json

import pytest
from design_helpers import FIELDS, column, entity, proposal

from dma.agent.design import DesignProposal, _known_paths, check_proposal, to_design, to_proposal
from dma.agent.operators import OperatorProposal, operator_call
from dma.spec.design_checks import design_findings, normalised
from dma.spec.models import TargetDesign

pytestmark = pytest.mark.unit


def findings(answer: dict) -> list[str]:
    _, _, found = check_proposal(
        DesignProposal.model_validate(answer), FIELDS, _known_paths(FIELDS), design_version=1
    )
    return found


def by_name(answer, name):
    (match,) = [e for e in answer["entities"] if e["name"] == name]
    return match


def test_a_valid_design_passes_and_ids_are_assigned_in_code():
    design, dispositions, found = check_proposal(
        DesignProposal.model_validate(proposal()), FIELDS, _known_paths(FIELDS), 3
    )
    assert found == []
    assert design is not None and design.design_version == 3
    item = next(e for e in design.entities if e.name == "order_item")
    assert [fk.name for fk in item.foreign_keys] == ["fk_order_item_order"]
    tag = next(e for e in design.entities if e.name == "order_tag")
    assert tag.row_source.kind == "explode" and tag.row_source.pre_transform is not None
    assert tag.row_source.pre_transform.op == "split_to_array"
    assert [str(d.path) for d in dispositions] == ["customer.tier"]


def test_a_planted_naming_collision_is_rejected():
    answer = proposal()
    by_name(answer, "order")["columns"].append(column("customername", ["customer.name"]))
    assert findings(answer) == [
        "entity order: columns customer_name and customername collide once normalised "
        "(customername)"
    ]


def test_table_names_collide_across_entities_and_with_reserved_names():
    answer = proposal()
    by_name(answer, "order_tag")["name"] = "ordertag_"
    answer["entities"].append(
        entity("ledger", [column("order_id", ["order_id"], nullable=False)], ["order_id"])
    )
    found = findings(answer)
    assert "table ledger clashes with the reserved table name ledger" in found
    answer = proposal()
    answer["entities"].append(entity("order_", [column("x_id", ["order_id"])], ["x_id"]))
    assert any("table names order and order_ collide" in f for f in findings(answer))


def test_reserved_column_names_are_rejected():
    answer = proposal()
    by_name(answer, "order")["columns"].append(column("ingest_id", ["placed_at"]))
    assert findings(answer) == [
        "column order.ingest_id clashes with the reserved column _ingest_id"
    ]


def test_a_column_starting_with_an_underscore_is_reserved():
    answer = proposal()
    by_name(answer, "order")["columns"][1]["name"] = "_customer_name"
    assert findings(answer) == [
        "column order._customer_name starts with '_', which is reserved for metadata and step "
        "columns"
    ]


def test_a_column_name_must_be_snake_case():
    answer = proposal()
    by_name(answer, "order")["columns"][1]["name"] = "Customer Name"
    assert findings(answer) == [
        "entity 'order' column 'Customer Name': names are snake_case, matching [a-z_][a-z0-9_]*"
    ]


def test_a_planted_coverage_gap_is_rejected():
    answer = proposal()
    answer["source_dispositions"] = []
    assert findings(answer) == [
        "source leaf customer.tier is neither read by a column hint nor given a disposition "
        "(unmapped, excluded or unsupported, with a reason)"
    ]


def test_a_disposition_on_a_struct_covers_its_leaves():
    answer = proposal()
    by_name(answer, "order")["columns"] = [
        c for c in by_name(answer, "order")["columns"] if c["name"] != "customer_name"
    ]
    answer["source_dispositions"] = [
        {"path": "customer", "status": "unsupported", "reason": "nested profile"}
    ]
    assert findings(answer) == []


def test_an_exploded_child_without_element_hints_leaves_its_leaves_uncovered():
    answer = proposal()
    item = by_name(answer, "order_item")
    item["columns"] = [c for c in item["columns"] if c["name"] != "qty"]
    assert findings(answer) == [
        "source leaf items[].qty is neither read by a column hint nor given a disposition "
        "(unmapped, excluded or unsupported, with a reason)"
    ]


def test_a_leaf_cannot_be_hinted_and_disposed():
    answer = proposal()
    answer["source_dispositions"].append(
        {"path": "placed_at", "status": "excluded", "reason": "dup"}
    )
    assert findings(answer) == [
        "source path placed_at is read by a column and also marked excluded; give it one or "
        "the other"
    ]


def test_dispositions_must_name_contract_paths_once():
    answer = proposal()
    answer["source_dispositions"] += [
        {"path": "nowhere", "status": "excluded", "reason": "x"},
        {"path": "customer.tier", "status": "unmapped", "reason": "again"},
    ]
    assert findings(answer) == [
        "disposition path nowhere is not in the contract",
        "source path customer.tier has more than one disposition",
    ]


def test_hint_paths_must_exist_and_explodes_must_target_arrays():
    answer = proposal()
    by_name(answer, "order")["columns"][1]["source_hints"] = ["customer.nickname"]
    by_name(answer, "order_tag")["pre_transform"] = None
    found = findings(answer)
    assert (
        "entity order: column customer_name hint customer.nickname: source path "
        "customer.nickname is not in the contract" in found
    )
    assert "entity order_tag: tags is string, not an array to explode" in found


def test_a_root_entity_cannot_hint_into_an_array():
    answer = proposal()
    by_name(answer, "order")["columns"].append(column("first_sku", ["items[].sku"]))
    assert findings(answer) == [
        "entity order: column first_sku hint items[].sku: items[].sku reaches into an array; "
        "explode it as an entity and use @elem"
    ]


def test_primary_keys_must_exist_and_be_non_nullable():
    answer = proposal()
    by_name(answer, "order")["columns"][0]["nullable"] = True
    by_name(answer, "order_item")["primary_key"] = ["order_id", "line_no"]
    found = findings(answer)
    assert "entity order: primary key column order_id must be nullable: false" in found
    assert "entity order_item: primary key line_no is not one of its columns" in found


def test_foreign_keys_must_reference_the_parent_key_with_matching_types():
    answer = proposal()
    item = by_name(answer, "order_item")
    item["columns"][0]["type"] = "bigint"
    found = findings(answer)
    assert found == [
        "entity order_item: foreign key fk_order_item_order: order_item.order_id is bigint "
        "but order.order_id is string"
    ]
    answer = proposal()
    by_name(answer, "order_tag")["foreign_keys"][0]["ref_columns"] = ["customer_name"]
    by_name(answer, "order_tag")["foreign_keys"][0]["columns"] = ["order_id"]
    assert findings(answer) == [
        "entity order_tag: foreign key fk_order_tag_order must reference order's primary key "
        "(order_id), not customer_name"
    ]
    answer = proposal()
    by_name(answer, "order_tag")["foreign_keys"][0]["ref_entity"] = "customer"
    assert findings(answer) == [
        "entity order_tag: foreign key fk_order_tag_customer refers to customer, which is not "
        "an entity"
    ]


def test_conversion_problems_are_findings_not_crashes():
    answer = proposal()
    order = by_name(answer, "order")
    order["columns"][2]["type"] = "struct<a:int>"
    tag = by_name(answer, "order_tag")
    tag["pre_transform"] = {"op": "trim", "args_json": "{}"}
    item = by_name(answer, "order_item")
    item["explode_path"] = None
    found = findings(answer)
    assert any("unsupported column type 'struct<a:int>'" in f for f in found)
    assert "entity 'order_tag': pre_transform must be one of parse_embedded, split_to_array" in (
        found
    )
    assert "entity 'order_item': an explode entity needs explode_path ending in []" in found


def test_hints_without_backticks_resolve_to_the_one_contract_path():
    answer = proposal()
    by_name(answer, "order")["columns"][3]["source_hints"] = ["Meta"]
    assert findings(answer) == []


def test_an_empty_proposal_needs_an_entity():
    assert findings({"entities": [], "source_dispositions": []}) == ["propose at least one entity"]


def test_normalised_names():
    assert normalised("Postal_Code") == normalised("postalcode") == normalised("_postal_code_")


def test_the_converter_round_trips_through_the_proposal_form():
    known = _known_paths(FIELDS)
    design, dispositions, _ = to_design(DesignProposal.model_validate(proposal()), known, 1)
    assert design is not None
    again, again_dispositions, found = to_design(to_proposal(design, dispositions), known, 1)
    assert found == [] and again == design and again_dispositions == dispositions


def test_the_validator_works_on_spec_models_directly():
    known = _known_paths(FIELDS)
    design, dispositions, _ = to_design(DesignProposal.model_validate(proposal()), known, 1)
    assert design is not None
    assert design_findings(design, dispositions, FIELDS) == []
    data = design.model_dump(mode="json", by_alias=True)
    data["entities"][0]["columns"].append(dict(data["entities"][0]["columns"][1], name="x"))
    data["entities"][0]["columns"][-1]["name"] = "customer__name"
    planted = TargetDesign.model_validate(data)
    assert design_findings(planted, dispositions, FIELDS) == [
        "entity order: columns customer__name and customer_name collide once normalised "
        "(customername)"
    ]


def test_untyped_operators_are_validated_against_the_registry():
    call, problems = operator_call(
        OperatorProposal(op="split_to_array", args_json='{"delimiter": ";"}')
    )
    assert (
        problems == []
        and call is not None
        and call.model_dump()
        == {
            "op": "split_to_array",
            "delimiter": ";",
        }
    )
    assert operator_call(OperatorProposal(op="explode", args_json="{}"))[1][0].startswith(
        "unknown operator 'explode'"
    )
    assert operator_call(OperatorProposal(op="cast", args_json="{bad"))[1][0].startswith(
        "cast: args_json is not JSON"
    )
    assert operator_call(OperatorProposal(op="cast", args_json="[]"))[1] == [
        "cast: args_json must be a JSON object"
    ]
    problems = operator_call(OperatorProposal(op="cast", args_json=json.dumps({"to": "x"})))[1]
    assert problems and problems[0].startswith("cast: invalid arguments (to:")


# --- review remediation (PR #47) ---------------------------------------------------------------


def test_a_disposition_on_a_container_may_not_cover_a_hinted_leaf():
    answer = proposal()
    answer["source_dispositions"].append(
        {"path": "customer", "status": "excluded", "reason": "not needed"}
    )
    assert findings(answer) == [
        "source path customer is read by a column (customer.name) and also marked excluded; "
        "give it one or the other"
    ]


def test_a_disposition_below_a_hinted_array_is_rejected():
    answer = proposal()
    item = by_name(answer, "order_item")
    item["columns"] = [c for c in item["columns"] if c["name"] != "qty"]
    by_name(answer, "order")["columns"].append(column("item_list", ["items"], "array<string>"))
    answer["source_dispositions"].append(
        {"path": "items[].qty", "status": "excluded", "reason": "not needed"}
    )
    assert (
        "source path items[].qty is read by a column (items) and also marked excluded; "
        "give it one or the other"
    ) in findings(answer)


def test_an_exploded_child_needs_a_foreign_key_to_its_parent():
    answer = proposal()
    by_name(answer, "order_item")["foreign_keys"] = []
    assert findings(answer) == [
        "entity order_item explodes items[] but declares no foreign key to the entity it belongs to"
    ]


def test_a_pre_transform_explode_without_element_hints_covers_nothing():
    answer = proposal()
    tag = by_name(answer, "order_tag")
    tag["columns"] = [c for c in tag["columns"] if c["name"] != "tag"]
    tag["primary_key"] = ["order_id"]
    assert findings(answer) == [
        "source leaf tags is neither read by a column hint nor given a disposition "
        "(unmapped, excluded or unsupported, with a reason)"
    ]


@pytest.mark.parametrize(
    ("change", "finding"),
    [
        (
            lambda a: by_name(a, "order_item").update(primary_key=["order_id", "sku", "sku"]),
            "entity order_item: primary key names sku more than once",
        ),
        (
            lambda a: (
                by_name(a, "order").update(dedup=True)
                or by_name(a, "order").__setitem__("primary_key", ["order_id", "order_id"])
            ),
            "entity order: primary key names order_id more than once",
        ),
        (
            lambda a: by_name(a, "order_item")["foreign_keys"][0].update(
                columns=["order_id", "order_id"], ref_columns=["order_id", "order_id"]
            ),
            "entity order_item: foreign key fk_order_item_order names order_id more than once",
        ),
    ],
)
def test_a_key_may_not_repeat_a_column(change, finding):
    answer = proposal()
    change(answer)
    assert finding in findings(answer)


def test_dedup_keys_may_not_repeat_a_column():
    design, dispositions, found = check_proposal(
        DesignProposal.model_validate(proposal()), FIELDS, _known_paths(FIELDS), 1
    )
    assert design is not None and found == []
    order = next(e for e in design.entities if e.name == "order")
    assert order.dedup is not None
    repeated = order.model_copy(
        update={"dedup": order.dedup.model_copy(update={"keys": ("order_id", "order_id")})}
    )
    entities = tuple(repeated if e.name == "order" else e for e in design.entities)
    redesigned = design.model_copy(update={"entities": entities})
    assert "entity order: dedup keys name order_id more than once" in design_findings(
        redesigned, dispositions, FIELDS
    )


def test_generated_foreign_key_names_never_collide():
    answer = proposal()
    answer["entities"].append(
        entity(
            "customer_2",
            [column("order_id", ["order_id"], nullable=False)],
            ["order_id"],
        )
    )
    item = by_name(answer, "order_item")
    item["foreign_keys"] = [
        {"columns": ["order_id"], "ref_entity": "customer_2", "ref_columns": ["order_id"]},
        {"columns": ["order_id"], "ref_entity": "order", "ref_columns": ["order_id"]},
        {"columns": ["order_id"], "ref_entity": "customer", "ref_columns": ["order_id"]},
        {"columns": ["order_id"], "ref_entity": "customer", "ref_columns": ["order_id"]},
    ]
    design, _, _ = to_design(DesignProposal.model_validate(answer), _known_paths(FIELDS), 1)
    assert design is not None
    names = [fk.name for e in design.entities for fk in e.foreign_keys if e.name == "order_item"]
    assert len(names) == len(set(names)) == 4
