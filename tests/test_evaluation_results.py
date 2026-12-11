"""Evaluation results (issue #26): counts and metadata committed, failing detail kept apart,
provenance stated, publication atomic, attempts recorded."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from dma.evaluation.results import (
    Attempt,
    EvaluationResults,
    Metric,
    StageModel,
    last_attempts,
    latest_results,
    provenance_of,
    record_attempt,
    to_markdown,
    write_results,
)

pytestmark = pytest.mark.unit

SECRET_DETAIL = "rm-007: business.latitude got stars via [cast]"


def sample_results(**kw) -> EvaluationResults:
    metrics = kw.pop(
        "metrics",
        (
            Metric(
                id="fixed_target.agent",
                title="Fixed-target mapping accuracy, agent",
                numerator=17,
                denominator=20,
                calls={"replayed provider": 4},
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
                calls={"live provider": 2, "replayed provider": 4},
                note="simulated (oracle review), assisted mode",
            ),
            Metric(id="review.flag_precision", title="Flag precision", numerator=0, denominator=0),
            Metric(
                id="golden_agent.cells",
                title="Golden-record cells, agent spec",
                numerator=0,
                denominator=0,
                status="not_executable",
                reason="the service refused approval: a required column has no mapping",
            ),
        ),
    )
    return EvaluationResults(
        **{
            "run_id": "20261211T093000Z-abcd1234",
            "kind": "canonical",
            "provenance": provenance_of(metrics),
            "suite": "eval/yelp",
            "freeze_sha256": "f" * 64,
            "profile": "fixture",
            "source_file": "yelp_like_50.jsonl",
            "source_sha256": "a" * 64,
            "golden_file": "golden_records.yaml",
            "golden_sha256": "b" * 64,
            "commit": "abc1234" + "0" * 33,
            "dirty": False,
            "started_at": datetime(2026, 12, 11, 9, 30, tzinfo=UTC),
            "finished_at": datetime(2026, 12, 11, 9, 45, tzinfo=UTC),
            "review_mode": "assisted",
            "review_policy": "automated-v1",
            "scoring_sha256": "c" * 64,
            "cache_mode": "prefer_cache",
            "models": {"L4": StageModel(provider="anthropic", model="m", resolved=("m-1",))},
            "prompt_versions": {"L4": "mapping/v1", "L5": "verification/v2"},
            "table_format": "delta",
            "runtime": {"dma": "0.1.0"},
            "specs": {"reference": "d" * 64},
            "code_hashes": {"reference": "e" * 12},
            "metrics": metrics,
            **kw,
        }
    )


def test_committed_results_hold_counts_and_metadata_and_detail_goes_elsewhere(tmp_path):
    results_dir, detail_dir = tmp_path / "eval" / "results", tmp_path / "data" / "eval"
    written = write_results(
        sample_results(), {"fixed_target.agent": [SECRET_DETAIL]}, results_dir, detail_dir
    )

    committed = [p for p in results_dir.rglob("*") if p.is_file() and p.suffix != ".lock"]
    assert sorted(p.name for p in committed) == ["fixture.json", "fixture.md"]
    for path in committed:
        assert SECRET_DETAIL not in path.read_text()
    detail = json.loads(written.detail.read_text())
    assert detail["failures"] == {"fixed_target.agent": [SECRET_DETAIL]}
    assert detail["run_id"] in written.detail.name
    assert written.detail.is_relative_to(detail_dir)
    assert EvaluationResults.model_validate_json((results_dir / "fixture.json").read_text()) == (
        sample_results().model_copy(update={"detail": written.results.detail})
    )
    assert not list(results_dir.glob(".*.tmp"))  # published by rename, nothing half-written


def test_the_markdown_reports_counts_with_their_llm_origin():
    text = to_markdown(sample_results())
    assert "| Fixed-target mapping accuracy, agent | 17 of 20 | replayed provider (4) |" in text
    assert "| Fixed-target mapping accuracy, name baseline | 9 of 20 | no LLM |" in text
    assert "| Error recall | 3 of 3 | live provider (2), replayed provider (4) |" in text
    assert "simulated (oracle review), assisted mode" in text
    assert "abc1234" in text and "mapping/v1" in text and "20261211T093000Z-abcd1234" in text
    assert "%" not in text  # counts, never bare percentages


def test_an_empty_denominator_and_an_unexecutable_metric_say_so():
    text = to_markdown(sample_results())
    assert "| Flag precision | undefined (0 of 0) |" in text
    assert "| Golden-record cells, agent spec | not executable |" in text
    assert "a required column has no mapping" in text


def test_a_dirty_tree_is_said_so():
    assert "uncommitted changes" in to_markdown(sample_results(dirty=True))


def test_the_latest_results_are_read_back_per_profile(tmp_path):
    write_results(sample_results(), {}, tmp_path / "r", tmp_path / "d")
    write_results(sample_results(profile="sample"), {}, tmp_path / "r", tmp_path / "d")
    assert [r.profile for r in latest_results(tmp_path / "r")] == ["fixture", "sample"]
    assert latest_results(tmp_path / "missing") == []


@pytest.mark.parametrize(
    ("calls", "provenance"),
    [
        ({"live provider": 2}, "provider"),
        ({"live provider": 1, "replayed provider": 1}, "provider"),
        ({"live scripted": 2}, "scripted"),
        ({"replayed scripted": 2}, "scripted"),
        ({"replayed unrecorded": 2}, "unrecorded"),
        ({"live provider": 1, "replayed scripted": 1}, "mixed"),
        ({}, "no LLM"),
    ],
)
def test_provenance_follows_where_every_output_came_from(calls, provenance):
    assert provenance_of((Metric(id="m", title="m", numerator=0, denominator=1, calls=calls),)) == (
        provenance
    )


def test_scripted_or_unfrozen_results_are_refused_as_canonical(tmp_path):
    scripted = (Metric(id="m", title="m", numerator=1, denominator=1, calls={"live scripted": 1}),)
    with pytest.raises(ValueError, match="scripted"):
        write_results(sample_results(metrics=scripted), {}, tmp_path / "r", tmp_path / "d")
    with pytest.raises(ValueError, match="unfrozen"):
        write_results(sample_results(freeze_sha256=None), {}, tmp_path / "r", tmp_path / "d")
    assert not (tmp_path / "r").exists() or not list((tmp_path / "r").glob("*.json"))


def test_every_attempt_is_recorded_and_the_last_one_kept(tmp_path):
    started = datetime(2026, 12, 11, tzinfo=UTC)
    attempt = Attempt(
        run_id="r1", profile="sample", kind="canonical", status="running", started_at=started
    )
    record_attempt(attempt, tmp_path)
    record_attempt(attempt.model_copy(update={"status": "failed", "error": "boom"}), tmp_path)
    (last,) = last_attempts(tmp_path)
    assert (last.run_id, last.status, last.error) == ("r1", "failed", "boom")
