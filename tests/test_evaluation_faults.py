"""The seeded fault injector (issue #26): the frozen `faults.yaml` applied to a JSONL batch."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from dma.evaluation.faults import apply_drift, inject_faults
from dma.evaluation.reference import Faults, load_suite
from dma.spec.paths import SpecPath

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[1]
FIXTURE = REPO / "examples" / "fixtures" / "yelp_like_50.jsonl"
FAULTS = load_suite(REPO / "eval" / "yelp").faults


def _lines() -> list[str]:
    return FIXTURE.read_text(encoding="utf-8").splitlines()


def test_the_same_seed_gives_the_same_batch_and_another_seed_another():
    first = inject_faults(_lines(), FAULTS)
    assert inject_faults(_lines(), FAULTS) == first
    other = inject_faults(_lines(), FAULTS.model_copy(update={"seed": FAULTS.seed + 1}))
    assert other.lines != first.lines


def test_each_fault_perturbs_its_number_of_distinct_records_as_written():
    lines = _lines()
    result = inject_faults(lines, FAULTS)
    by_fault: dict[str, list] = {}
    for injected in result.injected:
        by_fault.setdefault(injected.fault_id, []).append(injected)
    assert {f.id: len(by_fault[f.id]) for f in FAULTS.faults} == {
        f.id: f.records for f in FAULTS.faults
    }
    positions = [i.position for i in result.injected]
    assert len(set(positions)) == len(positions)  # one fault per record

    def record(position: str) -> dict:
        return json.loads(result.lines[int(position[1:]) - 1])

    for i in by_fault["f-001"]:
        assert record(i.position)["business_id"] is None
    for i in by_fault["f-002"]:
        assert record(i.position)["stars"] == 7.5
    for i in by_fault["f-004"]:
        assert record(i.position)["attributes"]["BusinessParking"] == "{'garage': False, 'street':"
    for i in by_fault["f-003"]:  # the copy is appended, identical to its original
        assert int(i.position[1:]) > len(lines)
        assert result.lines[int(i.position[1:]) - 1] == lines[int(i.original[1:]) - 1]


def test_lines_no_fault_touched_are_kept_byte_for_byte():
    lines = _lines()
    result = inject_faults(lines, FAULTS)
    touched = {i.position for i in result.injected} | {i.original for i in result.injected}
    for n, line in enumerate(lines, start=1):
        if f"L{n:06d}" not in touched:
            assert result.lines[n - 1] == line


def test_a_fault_with_too_few_eligible_records_is_refused():
    one = FAULTS.faults[0].model_copy(update={"records": 10_000})
    with pytest.raises(ValueError, match="f-001"):
        inject_faults(_lines(), Faults(seed=1, faults=(one, *FAULTS.faults[1:])))


# --- drift scenarios applied to a batch --------------------------------------------------------

DRIFT = load_suite(REPO / "eval" / "yelp").drift


def _scenario(kind: str):
    return next(s for s in DRIFT.scenarios if s.kind == kind)


def _records(lines: list[str]) -> list[dict | None]:
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            out.append(None)
    return out


def test_a_drift_scenario_changes_every_parseable_record_and_keeps_malformed_lines():
    lines = ['{"review_count": 12, "categories": "Bars", "x": 1}', "{not json", '{"x": 2}']
    added = apply_drift(lines, _scenario("added_field")).lines
    assert _records(added)[0]["loyalty_tier"] == "gold" and added[1] == "{not json"
    renamed = _records(apply_drift(lines, _scenario("renamed_field")).lines)
    assert renamed[0] == {"review_count": 12, "category_list": "Bars", "x": 1}
    assert renamed[2] == {"x": 2}  # nothing to rename
    stringified = _records(apply_drift(lines, _scenario("number_as_string")).lines)
    assert stringified[0]["review_count"] == "12"


def test_a_field_already_present_is_not_overwritten_by_add_field():
    lines = ['{"loyalty_tier": "silver"}', '{"x": 1}']
    drifted = apply_drift(lines, _scenario("added_field"))
    assert _records(drifted.lines)[0] == {"loyalty_tier": "silver"}
    assert drifted.changed == 1


def test_a_scenario_that_changes_nothing_is_refused():
    with pytest.raises(ValueError, match="changed no record"):
        apply_drift(['{"loyalty_tier": "silver"}', "{not json"], _scenario("added_field"))


def test_a_rename_that_cannot_write_its_destination_keeps_the_original_value():
    nested = _scenario("renamed_field")
    to = nested.perturbation.model_copy(update={"to": SpecPath.parse("meta.category_list")})
    nested = nested.model_copy(update={"perturbation": to})
    lines = [
        '{"categories": "Bars", "meta": "not an object"}',
        '{"categories": "Pubs", "meta": {}}',
    ]
    drifted = apply_drift(lines, nested)
    assert _records(drifted.lines)[0] == {"categories": "Bars", "meta": "not an object"}
    assert _records(drifted.lines)[1] == {"meta": {"category_list": "Pubs"}}
    assert drifted.changed == 1


# --- only genuine perturbations ----------------------------------------------------------------


def _fault(fault_id: str, **update):
    fault = next(f for f in FAULTS.faults if f.id == fault_id)
    return Faults.model_construct(seed=1, faults=(fault.model_copy(update=update),))


def test_a_record_already_holding_the_injected_value_is_never_drawn():
    lines = ['{"stars": 7.5}', '{"stars": 4.0}']
    result = inject_faults(lines, _fault("f-002", records=1))
    assert [i.position for i in result.injected] == ["L000002"]
    with pytest.raises(ValueError, match="f-002: 1 records it would change"):
        inject_faults(lines, _fault("f-002", records=2))


def test_only_a_record_with_a_unique_key_is_duplicated():
    lines = ['{"business_id": "a"}', '{"business_id": "a"}', '{"business_id": "b"}']
    result = inject_faults(lines, _fault("f-003", records=1))
    assert [(i.position, i.original) for i in result.injected] == [("L000004", "L000003")]


def test_eligible_lines_narrow_the_draw_to_records_the_clean_run_loaded():
    lines = ['{"stars": 4.0}', '{"stars": 9.0}', '{"stars": 3.0}']
    result = inject_faults(lines, _fault("f-002", records=2), eligible={1, 3})
    assert sorted(i.position for i in result.injected) == ["L000001", "L000003"]
