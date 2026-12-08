"""The objective version model and what it makes critical downstream (T14, T15)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from dma.spec.models import MigrationSpec
from dma.spec.objective import MigrationObjective, critical_targets

pytestmark = pytest.mark.unit


def _objective(**overrides) -> dict:
    return {
        "objective_version": 1,
        "statement": "Compare restaurant ratings across cities",
        "inferred": False,
        "objective_text": "ratings by city",
        "use_cases": ["market scan"],
        "key_questions": [
            {"question_id": "q-001", "text": "Which cities rate best?"},
            {"question_id": "q-002", "text": "How many businesses are open?"},
        ],
        "critical_fields": [{"path": "stars", "reason": "ratings are the point"}],
        "assumptions": ["stars are on a 0-5 scale"],
        "confirmed_at": "2026-12-09T10:00:00Z",
    } | overrides


def test_an_objective_round_trips_through_canonical_json():
    objective = MigrationObjective.model_validate(_objective())
    text = objective.to_json()
    assert MigrationObjective.from_json(text).to_json() == text
    assert objective.key_question_ids == ("q-001", "q-002")
    assert str(objective.critical_fields[0].path) == "stars"


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"statement": "  "}, "statement"),
        ({"key_questions": []}, "at least 1"),
        (
            {"key_questions": [{"question_id": f"q-{n:03d}", "text": "x"} for n in range(1, 9)]},
            "at most 7",
        ),
        (
            {
                "key_questions": [
                    {"question_id": "q-001", "text": "a"},
                    {"question_id": "q-001", "text": "b"},
                ]
            },
            "duplicate question_id",
        ),
        ({"key_questions": [{"question_id": "Q1", "text": "a"}]}, "q-"),
        (
            {"critical_fields": [{"path": "a", "reason": "x"}, {"path": "a", "reason": "y"}]},
            "duplicate critical field",
        ),
        ({"critical_fields": [{"path": "@elem.x", "reason": "x"}]}, "record root"),
        ({"surprise": 1}, "surprise"),
    ],
)
def test_an_invalid_objective_is_refused(overrides, message):
    with pytest.raises(ValidationError, match=message):
        MigrationObjective.model_validate(_objective(**overrides))


def test_the_spec_refers_to_an_objective_version(hand_written_spec):
    spec = MigrationSpec.model_validate(hand_written_spec | {"objective_ref": 2})
    assert spec.objective_ref == 2
    with pytest.raises(ValidationError):
        MigrationSpec.model_validate(hand_written_spec | {"objective_ref": 0})


def test_keys_and_foreign_keys_are_always_critical(hand_written_spec):
    design = hand_written_spec["design"]
    design["entities"][1]["foreign_keys"] = [
        {
            "name": "fk_business",
            "columns": ["business_id"],
            "ref_entity": "business",
            "ref_columns": ["business_id"],
        }
    ]
    spec = MigrationSpec.model_validate(hand_written_spec)

    assert critical_targets(spec, None) == {
        "business.business_id",
        "business_category.business_id",
        "business_category.category",
    }


def test_objective_critical_fields_make_their_mapped_columns_critical(hand_written_spec):
    spec = MigrationSpec.model_validate(hand_written_spec)
    objective = MigrationObjective.model_validate(
        _objective(critical_fields=[{"path": "`Stars-Raw`", "reason": "ratings"}])
    )
    assert "business.stars" in critical_targets(spec, objective)
    assert "business.is_open" not in critical_targets(spec, objective)
