"""Execution readiness: what must hold before a spec runs on a batch (issue #8)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from dma.service.models import Batch, ContractField, SourceContract
from dma.service.readiness import readiness_findings
from dma.spec.fingerprint import schema_fingerprint
from dma.spec.models import MigrationSpec

pytestmark = pytest.mark.unit

DEV_SPEC = Path(__file__).resolve().parents[1] / "examples" / "specs" / "business_dev.json"
FIELDS = {
    "business_id": "string",
    "name": "string",
    "address": "string",
    "city": "string",
    "state": "string",
    "postal_code": "string",
    "latitude": "double",
    "longitude": "double",
    "stars": "double",
    "review_count": "bigint",
    "is_open": "bigint",
    "categories": "string",
    "attributes": "struct",
    "tags": "array",
    "tags[]": "string",
}


def _contract(fields=FIELDS, **changes) -> SourceContract:
    entries = [ContractField(path=p, type=t, all_null=False) for p, t in sorted(fields.items())]
    data = {
        "batch_id": "0123456789abcdef",
        "spark_schema": {"type": "struct", "fields": []},
        "fields": entries,
        "schema_fingerprint": schema_fingerprint((f.path, f.type, f.all_null) for f in entries),
        "parseable_records": 9,
        "parse_error_records": 1,
    }
    return SourceContract(**{**data, **changes})


def _batch(**changes) -> Batch:
    data = {
        "migration_id": "dev-abc123",
        "batch_id": "0123456789abcdef",
        "record_format": "jsonl",
        "files": (),
        "record_count": 10,
        "parse_error_count": 1,
        "created_at": datetime(2026, 12, 8, tzinfo=UTC),
    }
    return Batch(**{**data, **changes})


def _spec(edit=None) -> MigrationSpec:
    data = json.loads(DEV_SPEC.read_text())
    data["source"] = {
        "source_id": "dev-abc123",
        "contract_id": "0123456789abcdef",
        "schema_fingerprint": _contract().schema_fingerprint,
    }
    if edit:
        edit(data)
    return MigrationSpec.model_validate(data)


def _findings(spec=None, batch=None, contract=None) -> list[str]:
    return readiness_findings(
        spec or _spec(),
        batch=batch or _batch(),
        contract=contract or _contract(),
        source_id="dev-abc123",
    )


def _mapping(data, mapping_id):
    return next(m for m in data["mappings"] if m["mapping_id"] == mapping_id)


def test_the_dev_spec_is_ready_on_a_matching_batch():
    assert _findings() == []


def _has(findings, text):
    assert any(text in f for f in findings), findings


# --- the contract and the manifest ------------------------------------------------------------


def test_the_contract_must_belong_to_the_batch():
    _has(_findings(contract=_contract(batch_id="fedcba9876543210")), "belongs to batch")


def test_contract_counts_must_match_the_manifest():
    _has(_findings(batch=_batch(record_count=11)), "record count")
    _has(_findings(batch=_batch(parse_error_count=2)), "parse error count")


def test_contract_paths_must_be_unique_and_the_fingerprint_must_match_its_fields():
    duplicated = _contract()
    duplicated = duplicated.model_copy(update={"fields": duplicated.fields * 2})
    _has(_findings(contract=duplicated), "duplicate contract path")
    _has(_findings(contract=_contract(schema_fingerprint="0" * 16)), "fingerprint")


def test_the_spec_must_be_pinned_to_this_source_and_contract():
    other_source = _spec(lambda d: d["source"].update(source_id="other-abc123"))
    _has(_findings(spec=other_source), "source")
    changed = dict(FIELDS, new_field="string")
    _has(_findings(contract=_contract(fields=changed)), "pinned to contract")


# --- the spec ---------------------------------------------------------------------------------


def test_the_spec_needs_final_approval():
    _has(_findings(spec=_spec(lambda d: d.update(status="in_review"))), "final approval")


def test_a_stale_design_version_is_rejected():
    def stale(d):
        d["design"]["design_version"] = 2

    _has(_findings(spec=_spec(stale)), "design version 1")


def test_duplicate_and_unknown_targets_are_rejected():
    def duplicate(d):
        _mapping(d, "m-002")["target"] = "business.business_id"

    def unknown(d):
        _mapping(d, "m-002")["target"] = "business.nickname"

    _has(_findings(spec=_spec(duplicate)), "business.business_id is filled by m-001, m-002")
    _has(_findings(spec=_spec(unknown)), "business.nickname is not a column of the design")


def test_source_paths_must_exist_in_the_contract():
    def missing(d):
        _mapping(d, "m-002")["source_paths"] = ["`Name`"]

    _has(_findings(spec=_spec(missing)), "`Name` is not in the contract")


def test_an_unsupported_mapping_is_never_executed():
    def unsupported(d):
        m = _mapping(d, "m-002")
        m.update(source_paths=[], transform=[], unsupported="no representable source")

    assert _findings(spec=_spec(unsupported)) == []  # it is simply not run


def test_operator_chains_must_type_check_and_end_in_the_column_type():
    def wrong_input(d):
        _mapping(d, "m-011")["transform"] = [{"op": "to_boolean"}]  # is_open is bigint

    def wrong_output(d):
        _mapping(d, "m-010")["transform"] = [{"op": "cast", "to": "string"}]  # review_count

    _has(_findings(spec=_spec(wrong_input)), "m-011: step 1: to_boolean does not accept bigint")
    _has(_findings(spec=_spec(wrong_output)), "m-010 produces string, but business.review_count")


def _tag_entity(row_source, *mappings):
    """An exploded `business_tag` entity, a child of business, with the given mappings."""

    def edit(d):
        d["design"]["entities"].append(
            {
                "name": "business_tag",
                "row_source": row_source,
                "primary_key": ["business_id", "tag"],
                "foreign_keys": [
                    {
                        "name": "fk_business",
                        "columns": ["business_id"],
                        "ref_entity": "business",
                        "ref_columns": ["business_id"],
                    }
                ],
                "columns": [
                    {"name": "business_id", "type": "string", "nullable": False},
                    {"name": "tag", "type": "string", "nullable": False},
                ],
            }
        )
        defaults = [
            ("business_tag.business_id", ["business_id"], []),
            ("business_tag.tag", ["@elem"], []),
        ]
        for n, (target, paths, transform) in enumerate(mappings or defaults, start=100):
            d["mappings"].append(
                {
                    "mapping_id": f"m-{n}",
                    "target": target,
                    "design_version": 1,
                    "source_paths": paths,
                    "transform": transform,
                    "review": {"status": "approved", "reviewer": "hand_written"},
                }
            )

    return edit


def test_an_exploded_entity_reads_its_element_as_elem():
    explode = {"kind": "explode", "path": "tags[]"}
    assert _findings(spec=_spec(_tag_entity(explode))) == []


def test_a_pre_transform_can_make_the_array_to_explode():
    split = {
        "kind": "explode",
        "path": "categories[]",
        "pre_transform": {"op": "split_to_array", "delimiter": ","},
    }
    assert _findings(spec=_spec(_tag_entity(split))) == []

    no_array = {**split, "pre_transform": {"op": "trim"}}
    _has(_findings(spec=_spec(_tag_entity(no_array))), "categories is string, not an array")


@pytest.mark.parametrize(
    ("row_source", "finding"),
    [
        ({"kind": "explode", "path": "tags"}, "must end in []"),
        ({"kind": "explode", "path": "nope[]"}, "nope is not in the contract"),
        ({"kind": "explode", "path": "categories[]"}, "categories is string, not an array"),
        ({"kind": "explode", "path": "tags[][]"}, "nested explodes come later"),
    ],
)
def test_explode_paths_are_checked(row_source, finding):
    _has(_findings(spec=_spec(_tag_entity(row_source))), finding)


def test_elem_paths_need_an_exploded_entity_and_a_known_field():
    explode = {"kind": "explode", "path": "tags[]"}
    in_root = ("business.categories", ["@elem"], [])
    _has(_findings(spec=_spec(_tag_entity(explode, in_root))), "business is not exploded")
    no_field = ("business_tag.tag", ["@elem.name"], [])
    _has(_findings(spec=_spec(_tag_entity(explode, no_field))), "string has no field name")


def test_several_source_paths_run_through_a_multi_input_first_step():
    def coalesced(d):
        _mapping(d, "m-003").update(
            source_paths=["address", "city"], transform=[{"op": "coalesce"}]
        )

    def not_first(d):
        _mapping(d, "m-003").update(source_paths=["address", "city"], transform=[{"op": "trim"}])

    assert _findings(spec=_spec(coalesced)) == []
    _has(_findings(spec=_spec(not_first)), "multi-input first step")


def test_get_field_reads_a_struct_the_contract_spells_out():
    contract = _contract({**FIELDS, "attributes.`WiFi`": "string"})

    def wifi(d):
        _mapping(d, "m-012").update(
            source_paths=["attributes"], transform=[{"op": "get_field", "path": ["WiFi"]}]
        )

    spec = _spec(wifi)
    spec = spec.model_copy(
        update={
            "source": spec.source.model_copy(
                update={"schema_fingerprint": contract.schema_fingerprint}
            )
        }
    )
    assert _findings(spec=spec, contract=contract) == []


def test_column_names_may_not_take_reserved_metadata_names():
    def reserved(d):
        d["design"]["entities"][0]["columns"].append({"name": "_ingest_id", "type": "string"})

    _has(_findings(spec=_spec(reserved)), "_ingest_id")


def test_an_entity_may_not_take_the_bronze_table_name():
    def bronze(d):
        d["design"]["entities"][0]["name"] = "bronze"
        for m in d["mappings"]:
            m["target"] = m["target"].replace("business.", "bronze.", 1)

    _has(_findings(spec=_spec(bronze)), "bronze table")


def test_an_entity_needs_an_executable_mapping_and_known_key_columns():
    def none_runs(d):
        for m in d["mappings"]:
            m["review"]["status"] = "needs_review"

    def bad_key(d):
        d["design"]["entities"][0]["dedup"] = {"keys": ["nope"]}

    _has(_findings(spec=_spec(none_runs)), "no executable mapping")
    _has(_findings(spec=_spec(bad_key)), "nope")


def test_element_paths_need_an_explode_entity():
    def element(d):
        m = _mapping(d, "m-012")
        m.update(source_paths=["tags[]"], transform=[])
        d["design"]["entities"][0]["columns"][-1]["type"] = "string"

    _has(_findings(spec=_spec(element)), "tags[] reaches into an array; explode it")


def test_key_and_non_nullable_columns_must_be_filled():
    def unmapped_key(d):
        _mapping(d, "m-001")["review"]["status"] = "needs_review"

    def unmapped_required(d):
        d["design"]["entities"][0]["columns"][1]["nullable"] = False  # name
        _mapping(d, "m-002")["review"]["status"] = "rejected"

    _has(_findings(spec=_spec(unmapped_key)), "business.business_id is a key or non-nullable")
    _has(_findings(spec=_spec(unmapped_required)), "business.name is a key or non-nullable")


def test_a_failed_design_validation_blocks_unless_overridden():
    def failed(d):
        d["design"]["validation"] = {"status": "failed", "findings": ["stars out of range"]}

    def overridden(d):
        d["design"]["validation"] = {"status": "overridden", "reason": "known", "who": "me"}

    _has(_findings(spec=_spec(failed)), "failed its data checks")
    assert _findings(spec=_spec(overridden)) == []


def _rule(rule_id="r-001", target="business.stars", kind="range", **extra):
    severity = extra.pop("severity", "quarantine")
    return {"rule_id": rule_id, "target": target, "kind": kind, "severity": severity, **extra}


def _with_rules(*rules):
    def edit(d):
        d["rules"] = list(rules)

    return _spec(edit)


def test_supported_rules_with_valid_params_are_ready():
    spec = _with_rules(
        _rule("r-001", "business.business_id", "not_null"),
        _rule("r-002", params={"min": 1, "max": 5.0}, allow_null=True),
        _rule("r-003", "business.name", "unique", severity="warn"),
        _rule("r-004", "business.state", "accepted_values", params={"values": ["AZ", "NV"]}),
        _rule("r-005", "business.postal_code", "regex", params={"pattern": r"\d{5}"}),
        _rule("r-006", "business.stars", "accepted_values", params={"values": [1, 1.5, 2]}),
    )
    assert _findings(spec=spec) == []


@pytest.mark.parametrize(
    ("rule", "finding"),
    [
        (_rule(kind="grain"), "only accepted_values, not_null, range, regex, unique rules run"),
        (_rule(kind="accepted_values"), "needs a non-empty list of values"),
        (_rule(kind="accepted_values", params={"values": ["4"]}), "must be finite numbers"),
        (
            _rule(target="business.name", kind="accepted_values", params={"values": [1]}),
            "must be strings",
        ),
        (
            _rule(kind="accepted_values", params={"values": list(range(51))}),
            "at most 50 values",
        ),
        (_rule(target="business.name", kind="regex"), "regex needs a pattern"),
        (
            _rule(target="business.name", kind="regex", params={"pattern": "("}),
            "does not compile",
        ),
        (
            _rule(target="business.name", kind="regex", params={"pattern": "(?P<n>x)"}),
            "Python-only",
        ),
        (_rule(kind="regex", params={"pattern": "x"}), "regex needs a string column"),
        (_rule(target="business.nope", kind="not_null"), "business.nope is not a column"),
        (_rule(target="business", kind="not_null"), "business is not a column"),
        (_rule(params={}), "range needs a min, a max or both"),
        (_rule(params={"min": "1"}), "range min must be a number"),
        (_rule(params={"min": 5, "max": 1}), "range min is above its max"),
        (_rule(params={"max": 10**400}), "range max must be finite"),
        (_rule(params={"low": 1}), "range takes min and max, not low"),
        (_rule(target="business.name", params={"min": 1}), "range needs a numeric column"),
        (_rule(kind="not_null", params={"x": 1}), "takes no params"),
        (_rule(kind="unique"), "unique is judged on the whole table"),
        (_rule(kind="not_null", allow_null=True), "can never fail"),
    ],
)
def test_rules_that_cannot_run_are_refused(rule, finding):
    _has(_findings(spec=_with_rules(rule)), finding)


def test_foreign_keys_need_known_entities_and_columns_and_no_cycle():
    from dma.spec.models import Entity
    from dma.spec.rules import build_order, foreign_key_findings

    def entity(name, *fks):
        return Entity.model_validate(
            {
                "name": name,
                "grain": "one row per id",
                "primary_key": ["id"],
                "row_source": {"kind": "root"},
                "columns": [{"name": "id", "type": "string"}, {"name": "ref", "type": "string"}],
                "foreign_keys": [
                    {"name": f"fk_{p}", "columns": [c], "ref_entity": p, "ref_columns": [rc]}
                    for p, c, rc in fks
                ],
            }
        )

    good = [entity("child", ("parent", "ref", "id")), entity("parent")]
    assert foreign_key_findings(good) == []
    assert build_order(good) == ["parent", "child"]

    assert "not an entity" in foreign_key_findings([entity("a", ("ghost", "ref", "id"))])[0]
    assert (
        "nope is not one of its columns"
        in foreign_key_findings([entity("a", ("b", "nope", "id")), entity("b")])[0]
    )
    assert (
        "b.nope does not exist"
        in foreign_key_findings([entity("a", ("b", "ref", "nope")), entity("b")])[0]
    )
    cycle = [entity("a", ("b", "ref", "id")), entity("b", ("a", "ref", "id"))]
    assert foreign_key_findings(cycle) == ["entities' foreign keys form a cycle"]
    assert build_order(cycle) is None


def _gold(**changes):
    table = {
        "name": "business_by_state",
        "source": "business",
        "filters": [{"column": "business.stars", "op": "ge", "value": 1.0}],
        "group_by": [{"column": "business.state"}],
        "measures": [
            {"name": "businesses", "agg": "count"},
            {"name": "reviews", "agg": "sum", "column": "business.review_count"},
            {"name": "avg_stars", "agg": "avg", "column": "business.stars"},
        ],
    }
    return {**table, **changes}


def _with_gold(*tables):
    def edit(d):
        d["design"]["gold"] = list(tables)

    return _spec(edit)


def test_a_single_entity_gold_table_is_ready():
    grouped = _gold(group_by=[{"column": "business.state", "as": "region"}])
    whole = _gold(name="all_businesses", group_by=[], filters=[])
    assert _findings(spec=_with_gold(grouped, whole)) == []


@pytest.mark.parametrize(
    ("table", "finding"),
    [
        (_gold(source="nope"), "source nope is not an entity"),
        (_gold(name="business"), "business collides with entity business once normalised"),
        (_gold(name="bronze"), "bronze clashes with the reserved table name bronze"),
        (_gold(group_by=[{"column": "review.stars"}]), "review.stars is not a column of business"),
        (
            _gold(group_by=[{"column": "business.nope"}]),
            "business.nope is not a column of business",
        ),
        (
            _gold(measures=[{"name": "s", "agg": "sum", "column": "business.name"}]),
            "measure s: sum needs a numeric column; business.name is string",
        ),
        (
            _gold(filters=[{"column": "business.stars", "op": "gt", "value": "high"}]),
            "filter on business.stars: a double column compares with a number",
        ),
        (
            _gold(filters=[{"column": "business.name", "op": "eq", "value": 1}]),
            "filter on business.name: a string column compares with text",
        ),
        (
            _gold(filters=[{"column": "business.is_open", "op": "eq", "value": 1}]),
            "filter on business.is_open: a boolean column compares with true or false",
        ),
        (
            _gold(measures=[{"name": "state", "agg": "count"}]),
            "output column state appears twice",
        ),
        (
            _gold(measures=[{"name": "_run_id", "agg": "count"}]),
            "output column _run_id starts with '_'",
        ),
    ],
)
def test_gold_tables_that_cannot_run_are_refused(table, finding):
    _has(_findings(spec=_with_gold(table)), finding)


@pytest.mark.parametrize(
    ("kind", "value", "ready"),
    [
        ("date", "2026-01-31", True),
        ("date", "last year", False),
        ("date", "2026-W05-6", False),  # an ISO week date Spark's cast cannot read
        ("date", "20260131", False),
        ("date", "2026-02-30", False),
        ("timestamp", "2026-01-31 08:30:00", True),
        ("timestamp", "2026-01-31T08:30:00.123Z", True),
        ("timestamp", "2026-W05-6T08:30", False),
    ],
)
def test_a_date_or_timestamp_filter_needs_a_value_spark_can_cast(kind, value, ready):
    def edit(d):
        d["design"]["entities"][0]["columns"].append({"name": "opened", "type": kind})
        flt = {"column": "business.opened", "op": "ge", "value": value}
        d["design"]["gold"] = [_gold(filters=[flt])]

    findings = [
        f
        for f in _findings(spec=_spec(edit))
        if "opened" in f and "gold" in f and "no runnable mapping" not in f  # unmapped here
    ]
    assert findings == (
        []
        if ready
        else [
            f"gold table business_by_state: filter on business.opened: {value!r} is not an "
            f"ISO {kind}"
        ]
    )


def test_approved_gold_reading_a_column_no_executable_mapping_fills_is_refused():
    def edit(d):
        d["design"]["gold"] = [_gold()]
        _mapping(d, "m-010")["review"] = {"status": "rejected", "reviewer": "anna"}

    findings = [f for f in _findings(spec=_spec(edit)) if f.startswith("gold table")]
    assert findings == [
        "gold table business_by_state: it reads business.review_count, which no runnable "
        "mapping fills, so it would be all null; approval moves such a table to rejected_gold"
    ]


def test_gold_tables_whose_names_collide_once_normalised_are_refused():
    findings = _findings(spec=_with_gold(_gold(), _gold(name="businessby_state")))
    assert (
        "gold table names business_by_state and businessby_state collide once normalised "
        "(businessbystate); give each table its own name"
    ) in findings
