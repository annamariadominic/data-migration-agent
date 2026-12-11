"""The seeded fault injector (issue #26): the frozen `faults.yaml` applied to a JSONL batch."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from dma.evaluation.faults import inject_faults
from dma.evaluation.reference import Faults, load_suite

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
