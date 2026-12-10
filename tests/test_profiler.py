"""The profiler: stats on the design sample, on the contract's paths and types (T11)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from dma.profile import ContractPath, design_sample, profile_id, profile_records

pytestmark = pytest.mark.unit

FIXTURE = Path(__file__).resolve().parents[1] / "examples" / "fixtures" / "generic_nested_20.jsonl"
GENERIC = [json.loads(line) for line in FIXTURE.read_text().splitlines()]

# The generic fixture's contract, as infer_schema writes it (paths, Spark simple types, all_null).
GENERIC_PATHS = [
    ContractPath(path, kind, all_null)
    for path, kind, all_null in [
        ("`3d_model`", "string", False),
        ("`Status`", "string", False),
        ("id", "string", False),
        ("items", "array", False),
        ("items[]", "struct", False),
        ("items[].qty", "bigint", False),
        ("items[].sku", "string", False),
        ("items[].tags", "array", False),
        ("items[].tags[]", "string", False),
        ("items[].unit_price", "double", False),
        ("legacy_code", "string", True),
        ("meta", "struct", False),
        ("meta.`created-at`", "string", False),
        ("meta.source", "struct", False),
        ("meta.source.region_code", "string", True),
        ("meta.source.system", "string", False),
        ("notes", "string", True),
        ("`ship-to`", "struct", False),
        ("`ship-to`.line1", "string", False),
        ("`ship-to`.line2", "string", False),
        ("`ship-to`.`post-code`", "string", False),
        ("status", "string", False),
        ("v2_score", "double", False),
    ]
]


def _by_path(records, paths=GENERIC_PATHS, top_k=5):
    profile = profile_records(records, paths, top_k=top_k)
    return profile, {p.path: p for p in profile.paths}


def test_every_contract_path_gets_a_profile_with_its_contract_type():
    _, paths = _by_path(GENERIC)
    assert list(paths) == [p.path for p in GENERIC_PATHS]
    assert paths["items[].qty"].type == "bigint"
    assert paths["notes"].all_null and not paths["id"].all_null


def test_a_root_path_counts_one_value_per_record():
    _, paths = _by_path(GENERIC)
    ident = paths["id"]
    assert (ident.count, ident.null_count, ident.null_rate) == (20, 0, 0.0)
    assert ident.distinct_count == 20
    notes = paths["notes"]
    assert (notes.count, notes.null_count, notes.null_rate, notes.distinct_count) == (
        20,
        20,
        1.0,
        0,
    )


def test_keys_differing_only_in_case_are_separate_paths():
    _, paths = _by_path(GENERIC)
    upper = {v.value for v in paths["`Status`"].top_values}
    lower = {v.value for v in paths["status"].top_values}
    assert upper <= {"ACTIVE", "PAUSED"} and lower <= {"active", "paused", "closed"}


def test_element_paths_count_one_value_per_array_element():
    records = [
        {"items": [{"sku": "A"}, {"sku": None}]},
        {"items": []},
        {"items": None},
        {},
        {"items": [{"sku": "A"}]},
    ]
    paths = [
        ContractPath("items", "array", False),
        ContractPath("items[]", "struct", False),
        ContractPath("items[].sku", "string", False),
    ]
    _, by_path = _by_path(records, paths)
    assert (by_path["items"].count, by_path["items"].null_count) == (5, 2)
    assert by_path["items[]"].count == 3  # elements of the non-null arrays
    sku = by_path["items[].sku"]
    assert (sku.count, sku.null_count, sku.distinct_count) == (3, 1, 1)
    assert [(v.value, v.count) for v in sku.top_values] == [("A", 2)]


def test_a_struct_child_under_a_null_struct_is_null():
    records = [{"s": {"a": 1}}, {"s": None}, {}]
    paths = [ContractPath("s", "struct", False), ContractPath("s.a", "bigint", False)]
    _, by_path = _by_path(records, paths)
    assert (by_path["s.a"].count, by_path["s.a"].null_count) == (3, 2)


def test_top_values_are_most_frequent_first_ties_in_value_order_and_capped():
    records = [{"c": c} for c in ["b", "a", "b", "c", "a", "b", "d", None]]
    _, by_path = _by_path(records, [ContractPath("c", "string", False)], top_k=2)
    assert [(v.value, v.count) for v in by_path["c"].top_values] == [("b", 3), ("a", 2)]
    assert by_path["c"].distinct_count == 4


def test_values_of_different_json_types_stay_distinct():
    records = [{"v": 1}, {"v": "1"}, {"v": True}, {"v": 1.5}]
    _, by_path = _by_path(records, [ContractPath("v", "string", False)])
    assert by_path["v"].distinct_count == 4


def test_containers_have_no_value_stats():
    _, paths = _by_path(GENERIC)
    for path in ("items", "items[]", "meta", "`ship-to`"):
        assert paths[path].distinct_count is None and paths[path].top_values == ()


def test_string_patterns_map_letters_and_digits_to_classes():
    _, paths = _by_path(GENERIC)
    assert [(p.pattern, p.count) for p in paths["`ship-to`.`post-code`"].patterns] == [
        ("99999", 20)
    ]
    created = paths["meta.`created-at`"].patterns
    assert created[0].pattern == "9999-99-99A99:99:99A"
    sku = paths["items[].sku"].patterns
    assert [p.pattern for p in sku] == ["AAA-999"]


def test_array_paths_list_their_element_paths():
    _, paths = _by_path(GENERIC)
    assert paths["items"].element_paths == (
        "items[].qty",
        "items[].sku",
        "items[].tags",
        "items[].unit_price",
    )
    assert paths["items[].tags"].element_paths == ("items[].tags[]",)
    assert paths["id"].element_paths == ()


def test_candidate_keys_are_unique_non_null_scalar_paths_per_row_level():
    profile, _ = _by_path(GENERIC)
    keys = {(k.row_level, k.path) for k in profile.candidate_keys}
    assert ("root", "id") in keys
    # all-null, low-cardinality, floating-point and container paths are never keys
    for path in ("notes", "status", "v2_score", "meta", "items"):
        assert ("root", path) not in keys
    assert all(k.row_level in ("root", "items[]", "items[].tags[]") for k in profile.candidate_keys)


def test_element_level_candidate_keys():
    records = [
        {"id": 1, "lines": [{"n": 1, "x": "a"}, {"n": 2, "x": "a"}]},
        {"id": 2, "lines": [{"n": 3, "x": "b"}]},
    ]
    paths = [
        ContractPath("id", "bigint", False),
        ContractPath("lines", "array", False),
        ContractPath("lines[]", "struct", False),
        ContractPath("lines[].n", "bigint", False),
        ContractPath("lines[].x", "string", False),
    ]
    profile, _ = _by_path(records, paths)
    assert [(k.row_level, k.path) for k in profile.candidate_keys] == [
        ("root", "id"),
        ("lines[]", "lines[].n"),
    ]


def test_a_single_record_has_no_candidate_keys():
    profile, _ = _by_path([{"id": "x"}], [ContractPath("id", "string", False)])
    assert profile.candidate_keys == ()


def test_json_strings_holding_objects_are_flagged_embedded_with_their_keys():
    records = [{"e": json.dumps({"a": i, "b": [1]})} for i in range(3)] + [{"e": "plain"}]
    _, by_path = _by_path(records, [ContractPath("e", "string", False)])
    embedded = by_path["e"].embedded
    assert embedded is not None
    assert (embedded.format, embedded.share, embedded.keys) == ("json", 0.75, ("a", "b"))


def test_python_literal_strings_are_flagged_embedded():
    records = [
        {"e": "{'garage': False, 'street': True}"},
        {"e": "{'lot': None}"},
        {"e": "{'garage': False, 'street':"},  # truncated: does not parse
        {"e": None},
    ]
    _, by_path = _by_path(records, [ContractPath("e", "string", False)])
    embedded = by_path["e"].embedded
    assert embedded is not None
    assert embedded.format == "python_literal"
    assert embedded.share == pytest.approx(2 / 3, abs=1e-4)
    assert embedded.keys == ("garage", "lot", "street")


def test_scalars_and_plain_text_are_not_embedded():
    records = [{"e": v} for v in ["True", "u'free'", "1", "[not a list", "hello", "{"]]
    _, by_path = _by_path(records, [ContractPath("e", "string", False)])
    assert by_path["e"].embedded is None


def test_a_python_literal_is_never_evaluated():
    records = [{"e": "[__import__('os').getcwd()]"}, {"e": "[1 + 1]"}]
    _, by_path = _by_path(records, [ContractPath("e", "string", False)])
    assert by_path["e"].embedded is None


def test_the_generic_fixture_has_no_embedded_strings():
    _, paths = _by_path(GENERIC)
    assert all(p.embedded is None for p in paths.values())


def test_the_design_sample_is_seeded_and_kept_in_batch_order():
    raws = [json.dumps({"n": i}) for i in range(100)]
    first = design_sample(raws, size=10, seed=7)
    assert first == design_sample(raws, size=10, seed=7)
    assert first != design_sample(raws, size=10, seed=8)
    ns = [r["n"] for r in first]
    assert len(ns) == 10 and ns == sorted(ns)


def test_a_batch_smaller_than_the_sample_is_taken_whole():
    raws = [json.dumps({"n": i}) for i in range(5)]
    assert design_sample(raws, size=2000, seed=1) == [{"n": i} for i in range(5)]


def test_the_profile_id_changes_with_batch_and_config():
    base = profile_id("a" * 16, sample_size=2000, seed=42, top_k=5)
    assert len(base) == 16 and base == profile_id("a" * 16, 2000, 42, 5)
    others = {
        profile_id("b" * 16, 2000, 42, 5),
        profile_id("a" * 16, 1000, 42, 5),
        profile_id("a" * 16, 2000, 1, 5),
        profile_id("a" * 16, 2000, 42, 10),
    }
    assert base not in others and len(others) == 4


def test_the_summary_has_one_line_per_path():
    profile, _ = _by_path(GENERIC)
    lines = profile.summary().splitlines()
    assert len(lines) == len(GENERIC_PATHS)
    by_path = dict(line.split(": ", 1) for line in lines)
    assert by_path["id"].startswith("string | nulls 0% | distinct 20 | top ")
    assert "all_null" in by_path["notes"] and "nulls 100%" in by_path["notes"]
    assert "patterns '99999'" in by_path["`ship-to`.`post-code`"]
    assert by_path["items"].endswith(
        "elements items[].qty, items[].sku, items[].tags, items[].unit_price"
    )


def test_the_summary_shows_at_most_five_top_values_and_the_embedded_flag():
    records = [{"c": str(i)} for i in range(10)] + [{"e": '{"k": 1}'}]
    paths = [ContractPath("c", "string", False), ContractPath("e", "string", False)]
    profile = profile_records(records, paths, top_k=10)
    c_line, e_line = profile.summary().splitlines()
    assert c_line.count("(1)") == 5
    assert "embedded json (100%) keys k" in e_line


def test_the_embedded_share_counts_every_non_null_value_not_only_strings():
    # Spark widens a field holding a number and a string to string; the number counts too.
    records = [{"e": '{"k": 1}'}, {"e": 7}, {"e": 8}, {"e": None}]
    _, by_path = _by_path(records, [ContractPath("e", "string", False)])
    assert by_path["e"].embedded is None  # 1 of 3 non-null values


def test_the_summary_keeps_a_rare_null_visible():
    records = [{"c": "x"}] * 299 + [{"c": None}]
    profile = profile_records(records, [ContractPath("c", "string", False)])
    assert "nulls 0.3%" in profile.summary()


def test_a_deeply_nested_string_is_not_embedded_and_does_not_abort_the_profile():
    deep = "[" * 100_000 + "]" * 100_000
    records = [{"e": deep}, {"e": "x"}]
    _, by_path = _by_path(records, [ContractPath("e", "string", False)])
    assert by_path["e"].embedded is None


@pytest.mark.parametrize(
    ("rate", "shown"),
    [(0.0004, "<0.1%"), (0.9996, ">99.9%"), (0.003, "0.3%"), (0.5, "50%"), (0.0, "0%")],
)
def test_the_summary_never_rounds_a_rate_to_its_bound(rate, shown):
    nulls = round(rate * 10_000)
    records = [{"c": None}] * nulls + [{"c": "x"}] * (10_000 - nulls)
    profile = profile_records(records, [ContractPath("c", "string", False)])
    assert f"nulls {shown} " in profile.summary()


def test_newlines_in_keys_never_split_a_summary_line():
    records = [{"a\nb": json.dumps({"k\nx": 1})}, {"a\nb": json.dumps({"k\nx": 2})}]
    profile = profile_records(records, [ContractPath("`a\nb`", "string", False)])
    (line,) = profile.summary().splitlines()
    assert line.startswith("`a\\nb`: string") and "keys k\\nx" in line


def test_validation_edge_cases_keep_extremes_of_numbers_and_strings_apart():
    import json

    from dma.profile import validation_sample
    from dma.spec.paths import SpecPath

    rows = [{"n": i} for i in range(10)]
    rows[6]["n"] = "zzz"  # a string among numbers: what the type check must see
    rows[8]["n"] = "aaa"
    raws = [json.dumps(r) for r in rows]
    picked, edges = validation_sample(lambda: iter(raws), 1, 3, [], [SpecPath.parse("n")])
    values = [json.loads(r)["n"] for r in picked]
    assert "zzz" in values and "aaa" in values
    assert any(isinstance(v, int) for v in values) and edges >= 3


def test_the_validation_sample_can_say_where_its_edge_cases_are():
    import json

    from dma.profile import validation_sample
    from dma.spec.paths import SpecPath

    raws = [json.dumps({"n": i}) for i in range(10)]
    positions: list[int] = []
    picked, edges = validation_sample(
        lambda: iter(raws), 2, 3, [], [SpecPath.parse("n")], positions=positions
    )
    assert len(positions) == edges and edges > 0
    design = set(validation_sample(lambda: iter(raws), 2, 3, [], [], 0)[0])
    assert {picked[p] for p in positions}.isdisjoint(design)
    assert {r for n, r in enumerate(picked) if n not in positions} == design
