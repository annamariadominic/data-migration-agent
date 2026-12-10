"""Drift at batch registration: path classes, blast radius and verdicts (issue #24, contract J).

Every test diffs a hand-built contract C2 against a hand-built approved contract C1, for one
hand-built spec: a root `business` entity, a `business_category` entity exploding
`categories[]` with a foreign key to `business`, and a gold table over each.
"""

from __future__ import annotations

import pytest

from dma.profile.models import PathProfile, SampleProfile, ValueCount
from dma.service.drift import drift_report
from dma.service.models import ContractField, SourceContract
from dma.spec.fingerprint import schema_fingerprint
from dma.spec.models import MigrationSpec

pytestmark = pytest.mark.unit

C1 = {
    "business_id": "string",
    "name": "string",
    "city": "string",
    "stars": "double",
    "review_count": "bigint",
    "is_open": "bigint",
    "categories": "array",
    "categories[]": "string",
}


def _mapping(mapping_id, target, path, transform=()):
    return {
        "mapping_id": mapping_id,
        "target": target,
        "design_version": 1,
        "source_paths": [path],
        "transform": list(transform),
        "review": {"status": "approved", "reviewer": "hand_written"},
    }


def _spec(**changes) -> MigrationSpec:
    data = {
        "spec_version": 3,
        "status": "approved",
        "origin": "hand_written",
        "source": {
            "source_id": "fixture",
            "contract_id": "1111111111111111",
            "schema_fingerprint": "abc",
        },
        "design": {
            "design_version": 1,
            "entities": [
                {
                    "name": "business",
                    "row_source": {"kind": "root"},
                    "primary_key": ["business_id"],
                    "columns": [
                        {"name": "business_id", "type": "string", "nullable": False},
                        {"name": "city", "type": "string"},
                        {"name": "stars", "type": "double"},
                        {"name": "review_count", "type": "bigint"},
                        {"name": "is_open", "type": "bigint", "nullable": False},
                    ],
                },
                {
                    "name": "business_category",
                    "row_source": {"kind": "explode", "path": "categories[]"},
                    "primary_key": ["business_id", "category"],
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
                        {"name": "category", "type": "string", "nullable": False},
                    ],
                },
            ],
            "gold": [
                {
                    "name": "businesses_by_city",
                    "source": "business",
                    "group_by": [{"column": "business.city"}],
                    "measures": [{"name": "n", "agg": "count"}],
                },
                {
                    "name": "businesses_by_category",
                    "source": "business_category",
                    "group_by": [{"column": "business_category.category"}],
                    "measures": [{"name": "n", "agg": "count"}],
                },
            ],
        },
        "mappings": [
            _mapping("m-001", "business.business_id", "business_id"),
            _mapping("m-002", "business.city", "city"),
            _mapping("m-003", "business.stars", "stars"),
            _mapping("m-004", "business.review_count", "review_count"),
            _mapping("m-005", "business.is_open", "is_open"),
            _mapping("m-006", "business_category.business_id", "business_id"),
            _mapping("m-007", "business_category.category", "@elem"),
        ],
    }
    data.update(changes)
    return MigrationSpec.model_validate(data)


def _contract(
    fields: dict[str, str],
    batch_id: str = "2222222222222222",
    all_null: frozenset[str] = frozenset(),
    parse_errors: int = 0,
) -> SourceContract:
    entries = [
        ContractField(path=p, type=t, all_null=p in all_null) for p, t in sorted(fields.items())
    ]
    return SourceContract(
        batch_id=batch_id,
        spark_schema={"type": "struct", "fields": []},
        fields=tuple(entries),
        schema_fingerprint=schema_fingerprint((f.path, f.type, f.all_null) for f in entries),
        parseable_records=100 - parse_errors,
        parse_error_records=parse_errors,
    )


def _report(c2_fields=C1, spec=None, **options):
    options.setdefault("record_format", "jsonl")
    return drift_report(
        spec or _spec(),
        baseline=_contract(C1, batch_id="1111111111111111"),
        contract=_contract(c2_fields, **options.pop("contract", {})),
        **options,
    )


def _without(*paths):
    return {p: t for p, t in C1.items() if p not in paths}


def _change(report, path):
    (change,) = [c for c in report.changes if c.path == path]
    return change


# --- path classes ------------------------------------------------------------------------------


def test_the_same_contract_has_no_changes_and_is_compatible():
    report = _report()
    assert report.changes == ()
    assert report.verdict == "compatible"
    assert report.blocked_tables == {}


def test_an_added_path_is_reported_as_unmapped():
    report = _report({**C1, "attributes": "struct", "attributes.`EVCharging`": "string"})
    change = _change(report, "attributes.`EVCharging`")
    assert (change.change, change.old_type, change.new_type) == ("added", None, "string")
    assert change.impact == "unmapped"
    assert report.verdict == "compatible"


def test_a_removed_path_is_classed_removed():
    change = _change(_report(_without("name")), "name")
    assert (change.change, change.old_type, change.new_type) == ("removed", "string", None)
    assert not change.newly_all_null


def test_a_path_that_is_now_all_null_is_classed_removed():
    report = _report(contract={"all_null": frozenset({"city"})})
    change = _change(report, "city")
    assert change.change == "removed"
    assert change.newly_all_null


@pytest.mark.parametrize(
    ("old", "new"),
    [("int", "bigint"), ("bigint", "double"), ("int", "double"), ("smallint", "int")],
)
def test_numeric_widenings_are_classed_widened(old, new):
    report = drift_report(
        _spec(),
        baseline=_contract({**C1, "name": old}, batch_id="1111111111111111"),
        contract=_contract({**C1, "name": new}),
        record_format="jsonl",
    )
    change = _change(report, "name")
    assert (change.change, change.old_type, change.new_type) == ("widened", old, new)


def test_a_path_that_was_all_null_widens_to_any_type():
    report = drift_report(
        _spec(),
        baseline=_contract(C1, batch_id="1111111111111111", all_null=frozenset({"name"})),
        contract=_contract({**C1, "name": "struct"}),
        record_format="jsonl",
    )
    assert _change(report, "name").change == "widened"


@pytest.mark.parametrize(("old", "new"), [("double", "bigint"), ("bigint", "string")])
def test_any_other_type_change_is_type_changed(old, new):
    report = drift_report(
        _spec(),
        baseline=_contract({**C1, "name": old}, batch_id="1111111111111111"),
        contract=_contract({**C1, "name": new}),
        record_format="jsonl",
    )
    assert _change(report, "name").change == "type_changed"


# --- rename candidates -------------------------------------------------------------------------


def _profile(**paths: tuple) -> SampleProfile:
    """Path -> (type, null rate, top values as (value, count)[, distinct count])."""
    return SampleProfile(
        record_count=100,
        paths=tuple(
            PathProfile(
                path=path,
                type=kind,
                all_null=False,
                count=100,
                null_count=int(null_rate * 100),
                null_rate=null_rate,
                distinct_count=distinct[0] if distinct else len(top),
                top_values=tuple(ValueCount(value=v, count=n) for v, n in top),
                patterns=(),
                embedded=None,
                element_paths=(),
            )
            for path, (kind, null_rate, top, *distinct) in paths.items()
        ),
        candidate_keys=(),
    )


STARS = [(4.5, 40), (4.0, 30), (3.5, 30)]


def test_a_removed_and_an_added_path_of_the_same_type_are_a_rename_candidate():
    report = _report({**_without("stars"), "rating_value": "double"})
    (candidate,) = report.rename_candidates
    assert (candidate.removed, candidate.added) == ("stars", "rating_value")
    assert candidate.similarity is None  # no profiles: not assessed


def test_a_widening_type_is_compatible_but_a_narrowing_one_is_not():
    widening = _report({**_without("review_count"), "reviews": "double"})
    assert [(c.removed, c.added) for c in widening.rename_candidates] == [
        ("review_count", "reviews")
    ]
    narrowing = _report({**_without("stars"), "rating_value": "bigint"})
    assert narrowing.rename_candidates == ()


def test_rename_candidates_are_ranked_by_profile_similarity_and_dissimilar_ones_dropped():
    c2 = {**_without("stars"), "rating_value": "double", "score": "double", "lat": "double"}
    report = _report(
        c2,
        baseline_profile=_profile(stars=("double", 0.0, STARS)),
        profile=_profile(
            rating_value=("double", 0.0, STARS),
            score=("double", 0.1, [(4.5, 40), (2.0, 30), (1.0, 30)]),
            lat=("double", 0.9, [(36.1, 5), (40.4, 5)]),
        ),
    )
    ranked = [(c.added, c.similarity) for c in report.rename_candidates]
    assert [added for added, _ in ranked] == ["rating_value", "score"]
    assert ranked[0][1] == pytest.approx(1.0)
    assert ranked[1][1] is not None and 0.5 <= ranked[1][1] < 1.0


def test_top_values_are_compared_as_shares_of_all_values_not_of_the_top_k():
    # 1.0 is half of the removed path's values but a twentieth of the added path's
    report = _report(
        {**_without("stars"), "rating_value": "double"},
        baseline_profile=_profile(stars=("double", 0.0, [(1.0, 50)], 20)),
        profile=_profile(rating_value=("double", 0.0, [(1.0, 5)], 100)),
    )
    assert report.rename_candidates == ()


def test_containers_are_not_rename_candidates():
    report = _report({**_without("categories", "categories[]"), "tags": "array"})
    assert [c.added for c in report.rename_candidates] == []


# --- blast radius and impact -------------------------------------------------------------------


def test_a_type_change_on_a_used_path_blocks_its_entity_and_dependants():
    report = _report({**C1, "city": "bigint"})
    change = _change(report, "city")
    assert change.mappings == ("m-002",)
    assert change.impact == "blocked"
    assert set(report.blocked_tables) == {
        "business",
        "business_category",  # foreign key to business
        "businesses_by_city",  # gold over business
        "businesses_by_category",  # gold over business_category
    }


def test_a_type_change_on_an_unused_path_has_no_impact():
    report = _report({**C1, "name": "bigint"})
    assert _change(report, "name").impact == "none"
    assert report.verdict == "compatible"


def test_a_widening_the_chain_accepts_has_no_impact():
    spec = _spec()
    mappings = [
        _mapping("m-004", "business.stars", "review_count", [{"op": "cast", "to": "double"}])
        if m.mapping_id == "m-004"
        else m.model_dump(mode="json")
        for m in spec.mappings
        if m.mapping_id != "m-003"
    ]
    report = _report({**C1, "review_count": "double"}, spec=_spec(mappings=mappings))
    change = _change(report, "review_count")
    assert (change.change, change.impact) == ("widened", "none")
    assert report.verdict == "compatible"


def test_a_widening_the_chain_does_not_accept_is_treated_as_a_type_change():
    report = _report({**C1, "review_count": "double"})  # identity into a bigint column
    change = _change(report, "review_count")
    assert (change.change, change.impact) == ("widened", "blocked")
    assert "business" in report.blocked_tables


def test_a_removed_path_with_a_rename_candidate_blocks_its_entity():
    report = _report({**_without("stars"), "rating_value": "double"})
    assert _change(report, "stars").impact == "blocked"
    assert "rename" in report.blocked_tables["business"]


def test_a_removed_path_feeding_a_nullable_column_is_a_warning():
    report = _report(_without("city"))
    assert _change(report, "city").impact == "warning"
    assert report.blocked_tables == {}
    assert report.verdict == "compatible_with_warnings"
    assert any("city" in w for w in report.warnings)


def test_a_removed_path_feeding_a_non_nullable_column_blocks():
    report = _report(_without("is_open"))
    assert _change(report, "is_open").impact == "blocked"


def test_a_removed_path_feeding_a_key_blocks_every_entity_it_feeds():
    report = _report(_without("business_id"))
    assert _change(report, "business_id").mappings == ("m-001", "m-006")
    assert {"business", "business_category"} <= set(report.blocked_tables)


def test_a_removed_row_source_path_blocks_its_entity_and_its_gold():
    report = _report(_without("categories", "categories[]"))
    assert _change(report, "categories[]").impact == "blocked"
    assert set(report.blocked_tables) == {"business_category", "businesses_by_category"}
    assert report.verdict == "requires_remap"


def test_every_source_path_of_a_mapping_is_in_its_blast_radius():
    spec = _spec()
    mappings = [m.model_dump(mode="json") for m in spec.mappings]
    for m in mappings:
        if m["mapping_id"] == "m-002":
            m["source_paths"] = ["city", "name"]
    report = _report(_without("name"), spec=_spec(mappings=mappings))
    change = _change(report, "name")
    assert change.mappings == ("m-002",)
    assert change.impact == "warning"


def _split_categories_spec():
    """business_category explodes the raw `categories` string through split_to_array, so the
    contract has no `categories[]`."""
    spec = _spec().model_dump(mode="json")
    category = spec["design"]["entities"][1]
    category["row_source"]["pre_transform"] = {"op": "split_to_array", "delimiter": ","}
    return MigrationSpec.model_validate(spec)


SPLIT_C1 = {**_without("categories", "categories[]"), "categories": "string"}


@pytest.mark.parametrize(
    ("c2", "change"),
    [
        ({**SPLIT_C1, "categories": "bigint"}, "type_changed"),
        ({k: t for k, t in SPLIT_C1.items() if k != "categories"}, "removed"),
    ],
)
def test_a_change_to_the_raw_field_a_pre_transform_explodes_blocks_the_entity(c2, change):
    report = drift_report(
        _split_categories_spec(),
        baseline=_contract(SPLIT_C1, batch_id="1111111111111111"),
        contract=_contract(c2),
        record_format="jsonl",
    )
    found = _change(report, "categories")
    assert (found.change, found.row_source_of, found.impact) == (
        change,
        ("business_category",),
        "blocked",
    )
    assert set(report.blocked_tables) == {"business_category", "businesses_by_category"}


def _coalesce_spec():
    """business.stars is coalesce(stars, rating) cast to double."""
    spec = _spec()
    mappings = [m.model_dump(mode="json") for m in spec.mappings]
    for m in mappings:
        if m["mapping_id"] == "m-003":
            m["source_paths"] = ["stars", "rating"]
            m["transform"] = [{"op": "coalesce"}, {"op": "cast", "to": "double"}]
    return _spec(mappings=mappings)


COALESCE_C1 = {**C1, "stars": "bigint", "rating": "bigint"}


def _coalesce_report(c2):
    return drift_report(
        _coalesce_spec(),
        baseline=_contract(COALESCE_C1, batch_id="1111111111111111"),
        contract=_contract(c2),
        record_format="jsonl",
    )


def test_a_multi_input_chain_accepts_inputs_that_widen_together():
    report = _coalesce_report({**COALESCE_C1, "stars": "double", "rating": "double"})
    assert {c.path: c.impact for c in report.changes} == {"rating": "none", "stars": "none"}
    assert report.verdict == "compatible"


def test_a_multi_input_chain_refuses_inputs_that_no_longer_share_a_type():
    report = _coalesce_report({**COALESCE_C1, "rating": "double"})
    change = _change(report, "rating")
    assert (change.change, change.mappings, change.impact) == ("widened", ("m-003",), "blocked")


def test_mappings_that_do_not_run_are_outside_the_blast_radius():
    spec = _spec()
    mappings = [m.model_dump(mode="json") for m in spec.mappings]
    for m in mappings:
        if m["mapping_id"] == "m-002":
            m["review"] = {"status": "rejected"}
    report = _report({**C1, "city": "bigint"}, spec=_spec(mappings=mappings))
    assert _change(report, "city").impact == "none"


# --- verdicts ----------------------------------------------------------------------------------


def test_a_blocked_root_entity_is_incompatible():
    report = _report({**C1, "city": "bigint"})
    assert report.verdict == "incompatible"
    assert any("business" in r for r in report.reasons)


def test_blocked_non_root_tables_require_a_remap():
    report = _report({**C1, "categories[]": "bigint"})
    assert set(report.blocked_tables) == {"business_category", "businesses_by_category"}
    assert report.verdict == "requires_remap"


def test_a_changed_record_format_is_incompatible():
    report = _report(record_format="csv")
    assert report.verdict == "incompatible"
    assert any("record format" in r for r in report.reasons)


def test_more_than_half_parse_failures_is_incompatible():
    assert _report(contract={"parse_errors": 50}).verdict == "compatible"
    report = _report(contract={"parse_errors": 51})
    assert report.verdict == "incompatible"
    assert report.parse_failure_rate == pytest.approx(0.51)
    assert any("parse" in r for r in report.reasons)


def test_the_report_names_both_contracts_and_the_spec_version():
    report = _report({**C1, "name": "bigint"})
    assert report.batch_id == "2222222222222222"
    assert report.baseline_batch_id == "1111111111111111"
    assert report.spec_version == 3
    assert report.schema_fingerprint != report.baseline_fingerprint


# --- widening keeps meaning (review of #51) ----------------------------------------------------


def _with_mapping(mapping_id, target, path, transform, *, columns=None, dedup=None):
    """The spec with one mapping replaced, and optionally business's columns or dedup."""
    spec = _spec()
    data = spec.model_dump(mode="json", by_alias=True)
    data["mappings"] = [
        _mapping(mapping_id, target, path, transform) if m["mapping_id"] == mapping_id else m
        for m in data["mappings"]
    ]
    business = data["design"]["entities"][0]
    if columns:
        business["columns"] = [{**c, **columns.get(c["name"], {})} for c in business["columns"]]
    if dedup is not None:
        business["dedup"] = dedup
    return MigrationSpec.model_validate(data)


def test_a_bigint_widened_to_double_behind_cast_boolean_is_accepted():
    spec = _with_mapping(
        "m-005",
        "business.is_open",
        "is_open",
        [{"op": "cast", "to": "boolean"}],
        columns={"is_open": {"type": "boolean"}},
    )
    report = _report({**C1, "is_open": "double"}, spec=spec)
    change = _change(report, "is_open")
    assert (change.change, change.impact) == ("widened", "none")
    assert report.verdict == "compatible"


def test_a_chain_that_type_checks_but_reads_the_double_differently_is_blocked():
    # bigint 1 -> "1" -> true, but double 1.0 -> "1.0" -> null: same types, different values
    spec = _with_mapping(
        "m-005",
        "business.is_open",
        "is_open",
        [{"op": "cast", "to": "string"}, {"op": "to_boolean"}],
        columns={"is_open": {"type": "boolean"}},
    )
    report = _report({**C1, "is_open": "double"}, spec=spec)
    change = _change(report, "is_open")
    assert (change.change, change.impact) == ("widened", "blocked")
    assert "does not begin with a cast to boolean or double" in change.detail
    assert report.verdict == "incompatible"  # is_open feeds the root entity


def test_a_bigint_key_widened_to_double_is_blocked_for_precision():
    # a bigint id above 2^53 has no exact double: a key may not be read through one
    spec = _with_mapping(
        "m-001",
        "business.business_id",
        "business_id",
        [{"op": "cast", "to": "double"}, {"op": "cast", "to": "string"}],
    )
    c1 = {**C1, "business_id": "bigint"}
    report = drift_report(
        spec,
        baseline=_contract(c1, batch_id="1111111111111111"),
        contract=_contract({**c1, "business_id": "double"}),
        record_format="jsonl",
    )
    change = _change(report, "business_id")
    assert change.impact == "blocked"
    assert "business.business_id is a key" in change.detail
    assert "may lose precision" in change.detail


def test_a_dedup_key_widened_to_double_is_blocked_for_precision():
    spec = _with_mapping(
        "m-004",
        "business.review_count",
        "review_count",
        [{"op": "cast", "to": "double"}, {"op": "cast", "to": "bigint"}],
        dedup={"keys": ["business_id", "review_count"], "keep": "first_by_src_ordinal"},
    )
    report = _report({**C1, "review_count": "double"}, spec=spec)
    change = _change(report, "review_count")
    assert change.impact == "blocked"
    assert "business.review_count is a key" in change.detail


def test_a_removed_path_feeding_a_dedup_key_blocks():
    spec = _with_mapping(
        "m-002",
        "business.city",
        "city",
        [],
        dedup={"keys": ["business_id", "city"], "keep": "first_by_src_ordinal"},
    )
    report = _report(_without("city"), spec=spec)
    assert _change(report, "city").impact == "blocked"
    assert "business" in report.blocked_tables


def test_an_integer_widening_keeps_any_chain_that_type_checks():
    spec = _with_mapping(
        "m-004",
        "business.review_count",
        "review_count",
        [{"op": "cast", "to": "string"}, {"op": "cast", "to": "bigint"}],
    )
    c1 = {**C1, "review_count": "int"}
    report = drift_report(
        spec,
        baseline=_contract(c1, batch_id="1111111111111111"),
        contract=_contract({**c1, "review_count": "bigint"}),
        record_format="jsonl",
    )
    assert _change(report, "review_count").impact == "none"
    assert report.verdict == "compatible"


# --- the run's parse schema, not C2 ------------------------------------------------------------

NESTED_C1 = {**C1, "hours": "struct", "hours.open": "bigint", "hours.code": "string"}


def _nested_spec(transform):
    spec = _spec()
    data = spec.model_dump(mode="json", by_alias=True)
    data["design"]["entities"][0]["columns"].append({"name": "open_flag", "type": "boolean"})
    data["mappings"].append(_mapping("m-008", "business.open_flag", "hours", transform))
    return MigrationSpec.model_validate(data)


def test_a_mapping_reading_a_struct_with_a_widened_leaf_is_blocked():
    spec = _nested_spec(
        [{"op": "get_field", "path": ["open"]}, {"op": "cast", "to": "boolean"}],
    )
    report = drift_report(
        spec,
        baseline=_contract(NESTED_C1, batch_id="1111111111111111"),
        contract=_contract({**NESTED_C1, "hours.open": "double"}),
        record_format="jsonl",
    )
    change = _change(report, "hours.open")
    assert (change.change, change.impact) == ("widened", "blocked")
    assert "inside a larger value" in change.detail


def test_mixed_drift_inside_one_struct_blocks_its_reader():
    # hours.code changes type (the run keeps C1's string) while hours.open widens: m-008 reads
    # the struct, so neither change can be shown to leave its value as it was
    spec = _nested_spec([{"op": "get_field", "path": ["code"]}, {"op": "cast", "to": "boolean"}])
    report = drift_report(
        spec,
        baseline=_contract(NESTED_C1, batch_id="1111111111111111"),
        contract=_contract({**NESTED_C1, "hours.open": "double", "hours.code": "bigint"}),
        record_format="jsonl",
    )
    assert (_change(report, "hours.code").change, _change(report, "hours.code").impact) == (
        "type_changed",
        "blocked",
    )
    assert (_change(report, "hours.open").change, _change(report, "hours.open").impact) == (
        "widened",
        "blocked",
    )
    assert report.verdict == "incompatible"  # both feed the root entity


def test_an_added_struct_child_does_not_reach_the_run_or_its_readers():
    spec = _nested_spec([{"op": "get_field", "path": ["code"]}, {"op": "cast", "to": "boolean"}])
    report = drift_report(
        spec,
        baseline=_contract(NESTED_C1, batch_id="1111111111111111"),
        contract=_contract({**NESTED_C1, "hours.extra": "string"}),
        record_format="jsonl",
    )
    assert _change(report, "hours.extra").impact == "unmapped"
    assert report.verdict == "compatible"


def test_unblocked_entities_are_rechecked_on_the_parse_schema():
    from dma.service.drift import _Lineage
    from dma.spec.contract import ContractTypes

    # the run's schema lacks city: business's m-002 cannot run on it, whatever C2 says
    lineage = _Lineage(_spec())
    types = ContractTypes(_contract(_without("city")).fields)
    found = lineage.unrunnable(types, blocked=set())
    assert list(found) == ["business"]
    assert found["business"] == ["m-002: source path city is not in the contract"]
    assert lineage.unrunnable(types, blocked={"business"}) == {}


def test_execution_fields_are_c1_with_widened_types_and_new_containers():
    from dma.service.drift import execution_fields

    c1 = _contract({**C1, "legacy": "string"}, all_null=frozenset({"legacy"}))
    c2 = _contract(
        {
            **C1,
            "is_open": "double",
            "city": "bigint",
            "legacy": "struct",
            "legacy.code": "bigint",
            "extra": "string",
        }
    )
    report = drift_report(_spec(), baseline=c1, contract=c2, record_format="jsonl")
    fields = {f.path: f.type for f in execution_fields(c1, c2, report.changes)}
    assert fields == {
        **C1,
        "is_open": "double",  # widened
        "city": "string",  # type changed: C1's, its readers are blocked
        "legacy": "struct",  # all-null in C1, a struct now: C2's subtree
        "legacy.code": "bigint",
    }  # extra was added: not parsed


def test_a_report_records_the_exact_spec_and_rules_it_was_made_from():
    from dma.service.drift import RULES_VERSION, spec_sha256

    report = _report()
    assert report.spec_sha256 == spec_sha256(_spec())
    assert report.rules_version == RULES_VERSION


def test_problems_the_pinned_contract_already_has_are_not_drift():
    from dma.service.drift import _Lineage
    from dma.spec.contract import ContractTypes

    lineage = _Lineage(_spec())
    without_city = ContractTypes(_contract(_without("city")).fields)
    assert lineage.unrunnable(without_city, blocked=set(), before=without_city) == {}
