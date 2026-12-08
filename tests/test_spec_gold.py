"""Gold vocabulary gated by implementation tier (ADR-0011, contract F)."""

import json

import pytest
from pydantic import ValidationError

from dma.spec.gold import GoldTable, validate_gold
from dma.spec.models import MigrationSpec


def _thin_table(**changes) -> dict:
    table = {
        "name": "reviews_by_city",
        "source": "business",
        "filters": [{"column": "business.is_open", "op": "eq", "value": True}],
        "group_by": [{"column": "business.city", "as": "city"}],
        "measures": [
            {"name": "n", "agg": "count"},
            {"name": "total", "agg": "sum", "column": "business.review_count"},
            {"name": "mean", "agg": "avg", "column": "business.stars"},
        ],
    }
    table.update(changes)
    return table


@pytest.mark.unit
def test_p0_thin_vocabulary_passes_the_p0_thin_gate():
    assert validate_gold(GoldTable.model_validate(_thin_table()), tier="P0-thin") == []


_JOIN = {"to": "city", "on": [["city_id", "city_id"]], "relationship_ref": "business.fk_city"}
_TWO_FILTERS = [
    {"column": "business.is_open", "op": "eq", "value": True},
    {"column": "business.stars", "op": "ge", "value": 3},
]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("changes", "named"),
    [
        ({"join": _JOIN}, "join"),
        (
            {"measures": [{"name": "n", "agg": "count_distinct", "column": "business.city"}]},
            "count_distinct",
        ),
        ({"measures": [{"name": "lo", "agg": "min", "column": "business.stars"}]}, "min"),
        ({"measures": [{"name": "hi", "agg": "max", "column": "business.stars"}]}, "max"),
        ({"filters": _TWO_FILTERS}, "filter"),
        ({"filters": [{"column": "business.city", "op": "in", "value": ["a", "b"]}]}, "in"),
        ({"filters": [{"column": "business.city", "op": "is_null"}]}, "is_null"),
    ],
)
def test_p0_core_vocabulary_is_rejected_at_p0_thin_and_accepted_at_p0_core(changes, named):
    table = GoldTable.model_validate(_thin_table(**changes))

    findings = validate_gold(table, tier="P0-thin")

    assert len(findings) == 1 and named in findings[0]
    assert validate_gold(table, tier="P0-core") == []


@pytest.mark.unit
def test_a_spec_using_gated_gold_vocabulary_does_not_validate(hand_written_spec):
    raw = hand_written_spec
    raw["design"]["gold"] = [_thin_table(join=_JOIN)]

    with pytest.raises(ValidationError, match="join"):
        MigrationSpec.from_json(json.dumps(raw))


@pytest.mark.unit
@pytest.mark.parametrize(
    "bad",
    [
        {"filters": [{"column": "business.city", "op": "is_null", "value": "x"}]},
        {"filters": [{"column": "business.city", "op": "eq"}]},
        {"filters": [{"column": "city", "op": "eq", "value": "x"}]},
        {"measures": [{"name": "s", "agg": "sum"}]},
        {"measures": []},
    ],
)
def test_malformed_gold_tables_are_refused(bad):
    with pytest.raises(ValidationError):
        GoldTable.model_validate(_thin_table(**bad))
