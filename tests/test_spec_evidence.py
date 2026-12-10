"""Expected-domain facets and mapping evidence in the spec (T14, T20, ADR-0018)."""

import json

import pytest
from pydantic import ValidationError

from dma.spec.models import Column, MigrationSpec

pytestmark = pytest.mark.unit


def _column(type_: str, **domain) -> Column:
    return Column.model_validate({"name": "c", "type": type_, "domain": domain})


def test_a_column_declares_expected_domain_facets():
    column = _column("double", min=1.0, max=5.0, cardinality="low")
    assert column.domain is not None
    assert column.domain.facets() == ("range", "cardinality")


def test_a_domain_with_no_facet_declares_none():
    column = _column("string")
    assert column.domain is not None and column.domain.facets() == ()


@pytest.mark.parametrize(
    ("type_", "domain", "message"),
    [
        ("string", {"min": 1}, "range"),
        ("double", {"pattern": "^[0-9]+$"}, "pattern"),
        ("string", {"accepted_values": [str(n) for n in range(51)]}, "at most 50"),
        ("string", {"pattern": "(unclosed"}, "pattern"),
        ("double", {"min": 5, "max": 1}, "min"),
    ],
)
def test_facets_that_cannot_hold_for_the_column_type_are_refused(type_, domain, message):
    with pytest.raises(ValidationError, match=message):
        _column(type_, **domain)


def test_mapping_evidence_round_trips_through_the_spec(hand_written_spec):
    signal = {"state": "positive", "level": "agree", "points": 40, "detail": "agrees"}
    missing = {"state": "not_assessed", "level": None, "points": 0, "detail": "no domain"}
    hand_written_spec["mappings"][1]["evidence"] = {
        "signals": {
            "verifier": signal,
            "signature": missing,
            "competitors": missing,
            "proposer": missing,
            "transform": missing,
        },
        "sample": {
            "rows": 40,
            "non_null_inputs": 38,
            "failed": 1,
            "non_null_outputs": 37,
            "nulls_introduced": 1,
        },
        "pairs": [{"input": ["4.5"], "output": 4.5, "kind": "frequent", "count": 3}],
    }
    spec = MigrationSpec.from_json(json.dumps(hand_written_spec))
    evidence = spec.mappings[1].evidence
    assert evidence is not None
    assert evidence.signals.verifier.points == 40
    assert evidence.assessed == ("verifier",)
    assert MigrationSpec.from_json(spec.to_json()) == spec


def test_a_signal_not_assessed_earns_no_points():
    from dma.spec.evidence import Signal

    with pytest.raises(ValidationError, match="not assessed"):
        Signal(state="not_assessed", points=5, detail="x")
