"""The committed synthetic fixtures and the planted cases their sidecar promises (ADR-0015)."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "examples" / "fixtures"
GENERATOR = REPO_ROOT / "scripts" / "make_fixtures.py"
FIXTURE_FILES = ["yelp_like_50.jsonl", "yelp_like_50.cases.yaml", "generic_nested_20.jsonl"]


def _generate(out: Path) -> None:
    proc = subprocess.run(
        [sys.executable, str(GENERATOR), "--out", str(out)], capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.unit
def test_regenerating_the_fixtures_is_byte_identical_to_the_committed_files(tmp_path):
    _generate(tmp_path)

    for name in FIXTURE_FILES:
        assert (tmp_path / name).read_bytes() == (FIXTURES / name).read_bytes(), name


REQUIRED_CASES = {
    "out_of_range_stars",
    "null_business_id",
    "exact_duplicate_line",
    "duplicate_key_different_content",
    "malformed_json",
    "extra_unknown_field",
    "malformed_python_literal",
    "empty_attributes",
    "malformed_value",
}


def _sidecar() -> dict:
    return yaml.safe_load((FIXTURES / "yelp_like_50.cases.yaml").read_text())


def _lines() -> list[str]:
    return (FIXTURES / "yelp_like_50.jsonl").read_text().splitlines()


def _parsed(lines: list[str]) -> list[dict]:
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


@pytest.mark.unit
def test_sidecar_lists_every_required_case_and_the_record_count():
    sidecar = _sidecar()

    assert {c["case"] for c in sidecar["cases"]} == REQUIRED_CASES
    assert sidecar["records"] == len(_lines()) == 50


def _only_line(marker: str) -> str:
    matches = [line for line in _lines() if marker in line]
    assert matches, f"no line contains {marker!r}"
    return matches[0]


def _check(case: dict) -> None:
    kind, marker, bid = case["case"], case["raw_contains"], case["business_id"]
    records = _parsed(_lines())
    if kind == "malformed_json":
        with pytest.raises(json.JSONDecodeError):
            json.loads(_only_line(marker))
        return
    record = json.loads(_only_line(marker))
    if kind == "out_of_range_stars":
        assert not 1.0 <= record["stars"] <= 5.0
    elif kind == "null_business_id":
        assert record["business_id"] is None
    elif kind == "extra_unknown_field":
        unique_keys = [k for k in record if sum(k in r for r in records) == 1]
        assert unique_keys, "the planted record has no field the others lack"
    elif kind == "malformed_python_literal":
        import ast

        literals = [v for v in record["attributes"].values() if v.startswith("{")]
        assert any(_fails_literal_eval(v, ast) for v in literals)
    elif kind == "malformed_value":
        assert isinstance(record["review_count"], str)
        assert sum(isinstance(r["review_count"], str) for r in records) == 1
    elif kind == "empty_attributes":
        assert record["attributes"] == {}
    elif kind == "exact_duplicate_line":
        assert sum(1 for line in _lines() if line == _only_line(marker)) == 2
    elif kind == "duplicate_key_different_content":
        same_key = [r for r in records if r["business_id"] == bid]
        assert len(same_key) == 2 and same_key[0] != same_key[1]
        assert same_key[0]["name"] != "Planted Duplicate Key Bistro", "original must come first"
    else:
        pytest.fail(f"no check for case {kind}")


def _fails_literal_eval(value: str, ast) -> bool:
    try:
        ast.literal_eval(value)
    except (SyntaxError, ValueError):
        return True
    return False


@pytest.mark.unit
@pytest.mark.parametrize("case", _sidecar()["cases"], ids=lambda c: c["case"])
def test_each_planted_case_is_present_and_true(case):
    if case["business_id"] is not None:
        assert case["business_id"].startswith("fx_biz_"), "planted ids stay obviously synthetic"
    _check(case)


def _all_keys(node, out: set[str]) -> set[str]:
    if isinstance(node, dict):
        for key, value in node.items():
            out.add(key)
            _all_keys(value, out)
    elif isinstance(node, list):
        for value in node:
            _all_keys(value, out)
    return out


@pytest.mark.unit
def test_generic_nested_fixture_has_the_shapes_that_break_naive_pipelines():
    records = [
        json.loads(line) for line in (FIXTURES / "generic_nested_20.jsonl").read_text().splitlines()
    ]
    keys = set().union(*(_all_keys(r, set()) for r in records))
    arrays = [r["items"] for r in records]

    assert len(records) == 20
    assert any(a and all(isinstance(x, dict) for x in a) for a in arrays), "array of structs"
    assert None in arrays and [] in arrays, "null and empty arrays"
    assert any("-" in k for k in keys) and any(any(c.isdigit() for c in k) for k in keys)
    assert any(k[0].isdigit() for k in keys), "a key starting with a digit"
    case_clashes = {k.lower() for k in keys if k != k.lower() and k.lower() in keys}
    assert case_clashes, "keys differing only in case"
    all_null = [k for k in records[0] if all(r.get(k) is None for r in records)]
    assert all_null, "a field that is null in every record"


def test_a_small_yelp_like_batch_still_plants_every_case():
    import importlib.util

    spec = importlib.util.spec_from_file_location("make_fixtures", GENERATOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    _, sidecar = module.yelp_like(size=17)
    assert {c["case"] for c in sidecar["cases"]} >= REQUIRED_CASES


DRIFT_GENERATOR = REPO_ROOT / "scripts" / "make_drift_batches.py"


@pytest.mark.unit
def test_regenerating_the_drift_batches_is_byte_identical_to_the_committed_files(tmp_path):
    fixture = tmp_path / "yelp_like_50.jsonl"
    fixture.write_bytes((FIXTURES / "yelp_like_50.jsonl").read_bytes())
    proc = subprocess.run(
        [sys.executable, str(DRIFT_GENERATOR), "--input", str(fixture), "--out", str(tmp_path)],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr

    committed = sorted(p.name for p in (FIXTURES / "drift").iterdir())
    batches = [n for n in committed if n.endswith(".jsonl")]
    assert len(batches) == 7 and "yelp_like_50.drift.yaml" in committed
    for name in batches:  # the sidecar is written only for the committed fixture itself
        assert (tmp_path / name).read_bytes() == (FIXTURES / "drift" / name).read_bytes(), name
    assert not (tmp_path / "yelp_like_50.drift.yaml").exists()


@pytest.mark.unit
def test_each_drift_batch_changes_only_what_its_scenario_says():
    source = [
        _record_or_line(line) for line in (FIXTURES / "yelp_like_50.jsonl").read_text().splitlines()
    ]
    sidecar = yaml.safe_load((FIXTURES / "drift" / "yelp_like_50.drift.yaml").read_text())
    changed = {
        "added_field": {"attributes"},
        "renamed_stars": {"stars", "rating_value"},
        "renamed_categories": {"categories", "category_list"},
        "review_count_as_string": {"review_count"},
        "widened_is_open": {"is_open"},
        "categories_as_array": {"categories"},
        "mixed": {"attributes", "categories", "category_list", "is_open"},
    }
    assert [s["id"] for s in sidecar["scenarios"]] == list(changed)
    for scenario in sidecar["scenarios"]:
        lines = (FIXTURES / "drift" / scenario["file"]).read_text().splitlines()
        assert len(lines) == len(source), scenario["id"]
        for before, line in zip(source, lines, strict=True):
            after = _record_or_line(line)
            if not isinstance(before, dict):  # a malformed line stays as it was
                assert after == before
                continue
            assert isinstance(after, dict)
            keys = (set(before) | set(after)) - changed[scenario["id"]]
            assert {k: before.get(k) for k in keys} == {k: after.get(k) for k in keys}


def _record_or_line(line: str):
    try:
        return json.loads(line)
    except json.JSONDecodeError:
        return line


def _drift_generator():
    import importlib.util

    spec = importlib.util.spec_from_file_location("make_drift_batches", DRIFT_GENERATOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.unit
@pytest.mark.parametrize(
    ("scenario", "record"),
    [
        ("renamed_stars", {"business_id": "b", "stars": 4.0, "rating_value": 3.0}),
        ("renamed_categories", {"business_id": "b", "categories": "A", "category_list": "B"}),
        ("added_field", {"business_id": "b", "attributes": {"EVCharging": "False"}}),
    ],
)
def test_a_drift_scenario_never_overwrites_a_field_the_record_holds(scenario, record):
    module = _drift_generator()
    _, change = module.SCENARIOS[scenario]
    with pytest.raises(module.ScenarioCollision):
        change(record)


@pytest.mark.unit
def test_drift_scenarios_leave_values_of_other_types_alone():
    module = _drift_generator()
    record = {"business_id": "b", "is_open": True, "review_count": True, "attributes": None}
    for scenario in ("widened_is_open", "review_count_as_string", "added_field"):
        _, change = module.SCENARIOS[scenario]
        assert change(record) == record, scenario


@pytest.mark.unit
def test_the_type_change_scenario_really_changes_a_mapped_type():
    rows = [
        _record_or_line(line)
        for line in (FIXTURES / "drift" / "yelp_like_50.categories_as_array.jsonl")
        .read_text()
        .splitlines()
    ]
    values = [r["categories"] for r in rows if isinstance(r, dict) and r.get("categories")]
    assert values and all(isinstance(v, list) for v in values)
