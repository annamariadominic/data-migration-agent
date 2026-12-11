"""Evaluation results (issue #26): counts and metadata committed, failing detail kept apart."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from dma.evaluation.results import (
    EvaluationResults,
    Metric,
    latest_results,
    to_markdown,
    write_results,
)

pytestmark = pytest.mark.unit

SECRET_DETAIL = "rm-007: business.latitude got stars via [cast]"


def _results(**kw) -> EvaluationResults:
    return EvaluationResults(
        **{
            "suite": "eval/yelp",
            "profile": "fixture",
            "source_file": "yelp_like_50.jsonl",
            "source_sha256": "a" * 64,
            "commit": "abc1234",
            "dirty": False,
            "created_at": datetime(2026, 12, 11, 9, 30, tzinfo=UTC),
            "review_mode": "assisted",
            "prompt_versions": {"L4": "mapping/v1", "L5": "verification/v2"},
            "metrics": (
                Metric(
                    id="fixed_target.agent",
                    title="Fixed-target mapping accuracy, agent",
                    numerator=17,
                    denominator=20,
                    live_calls=0,
                    replayed_calls=4,
                ),
                Metric(
                    id="fixed_target.baseline",
                    title="Fixed-target mapping accuracy, name baseline",
                    numerator=9,
                    denominator=20,
                ),
                Metric(
                    id="review.error_recall",
                    title="Error recall",
                    numerator=3,
                    denominator=3,
                    live_calls=2,
                    replayed_calls=4,
                    note="simulated (oracle review), assisted mode",
                ),
            ),
            **kw,
        }
    )


def test_committed_results_hold_counts_and_metadata_and_detail_goes_elsewhere(tmp_path):
    results_dir, detail_dir = tmp_path / "eval" / "results", tmp_path / "data" / "eval"
    written = write_results(
        _results(), {"fixed_target.agent": [SECRET_DETAIL]}, results_dir, detail_dir
    )

    committed = [p for p in results_dir.rglob("*") if p.is_file()]
    assert sorted(p.name for p in committed) == ["fixture.json", "fixture.md"]
    for path in committed:
        assert SECRET_DETAIL not in path.read_text()
    detail = json.loads(written.detail.read_text())
    assert detail["failures"] == {"fixed_target.agent": [SECRET_DETAIL]}
    assert written.detail.is_relative_to(detail_dir)
    assert EvaluationResults.model_validate_json((results_dir / "fixture.json").read_text()) == (
        _results().model_copy(update={"detail": written.results.detail})
    )


def test_the_markdown_reports_counts_with_their_llm_source():
    text = to_markdown(_results())
    assert "| Fixed-target mapping accuracy, agent | 17 of 20 | replayed (4) |" in text
    assert "| Fixed-target mapping accuracy, name baseline | 9 of 20 | no LLM |" in text
    assert "| Error recall | 3 of 3 | live (2), replayed (4) |" in text
    assert "simulated (oracle review), assisted mode" in text
    assert "abc1234" in text and "mapping/v1" in text
    assert "%" not in text  # counts, never bare percentages


def test_a_dirty_tree_is_said_so():
    assert "uncommitted changes" in to_markdown(_results(dirty=True))


def test_the_latest_results_are_read_back_per_profile(tmp_path):
    write_results(_results(), {}, tmp_path / "r", tmp_path / "d")
    write_results(_results(profile="sample"), {}, tmp_path / "r", tmp_path / "d")
    assert [r.profile for r in latest_results(tmp_path / "r")] == ["fixture", "sample"]
    assert latest_results(tmp_path / "missing") == []
