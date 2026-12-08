"""Eligibility to execute: one model-level rule, no special cases (ADR-0006)."""

import json

import pytest

from dma.spec.models import MigrationSpec, eligible_to_execute

_REVIEW_STATUSES = [
    "needs_review",
    "provisionally_accepted",
    "approved",
    "edited",
    "rejected",
    "blocked",
]
_EXECUTABLE = {"approved", "provisionally_accepted", "edited"}
_SPEC_STATUSES = ["draft", "in_review", "approved", "superseded"]


@pytest.mark.unit
@pytest.mark.parametrize("spec_status", _SPEC_STATUSES)
@pytest.mark.parametrize("review_status", _REVIEW_STATUSES)
def test_a_mapping_executes_only_when_reviewed_ok_and_the_spec_has_final_approval(
    hand_written_spec, spec_status, review_status
):
    hand_written_spec["status"] = spec_status
    hand_written_spec["mappings"][0]["review"]["status"] = review_status
    spec = MigrationSpec.from_json(json.dumps(hand_written_spec))

    expected = review_status in _EXECUTABLE and spec_status == "approved"
    assert eligible_to_execute(spec, spec.mappings[0]) is expected
