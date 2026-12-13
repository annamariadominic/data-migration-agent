"""The evaluation harness's guards (issue #26 remediation): what it will read is verified at the
moment of use, whoever calls it, and a run that did not publish cleanly is never scored as one
that did. No Spark: every refusal here comes before any run."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

import pytest

from dma.evaluation.harness import (
    EvaluationError,
    EvaluationInputs,
    _report_problems,
    _require_answers,
    candidate_coverage,
    check_inputs,
    default_inputs,
    omitted_gold_note,
    run_evaluation,
    unshown_labels,
)
from dma.evaluation.reference import load_suite
from dma.evaluation.results import last_attempts
from dma.service.models import LedgerReport, RunReport, RunSummary, TableReport

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def repo(tmp_path):
    """A checkout holding just the frozen suite and the fixtures it names."""
    root = tmp_path / "repo"
    shutil.copytree(REPO / "eval" / "yelp", root / "eval" / "yelp")
    shutil.copytree(REPO / "eval" / "fixtures", root / "eval" / "fixtures")
    shutil.copytree(REPO / "examples" / "fixtures", root / "examples" / "fixtures")
    return root


def _inputs(repo: Path, tmp_path: Path, **kw) -> EvaluationInputs:
    return default_inputs(
        repo / "eval" / "yelp",
        "fixture",
        tmp_path / "data",
        results_dir=tmp_path / "results",
        **kw,
    )


def test_the_default_fixture_inputs_are_frozen_and_verify(repo, tmp_path):
    inputs = _inputs(repo, tmp_path)
    assert inputs.frozen
    checked = check_inputs(inputs)
    assert (
        checked.golden_sha256 == checked.record.committed_files["eval/fixtures/golden_records.yaml"]
    )


def test_golden_labels_changed_after_the_inputs_were_chosen_are_refused(repo, tmp_path):
    inputs = _inputs(repo, tmp_path)
    golden = repo / "eval" / "fixtures" / "golden_records.yaml"
    golden.write_text(golden.read_text().replace("loaded", "quarantined", 1))
    with pytest.raises(EvaluationError, match="golden_records.yaml: sha256"):
        check_inputs(inputs)


def test_frozen_inputs_pointing_at_another_golden_file_are_refused(repo, tmp_path):
    other = tmp_path / "golden_copy.yaml"
    shutil.copy(repo / "eval" / "fixtures" / "golden_records.yaml", other)
    inputs = EvaluationInputs(
        **{**_inputs(repo, tmp_path).__dict__, "golden": other}  # frozen=True kept
    )
    with pytest.raises(EvaluationError, match="frozen fixture inputs read"):
        check_inputs(inputs)


def test_custom_inputs_are_labelled_unfrozen(repo, tmp_path):
    other = tmp_path / "golden_copy.yaml"
    shutil.copy(repo / "eval" / "fixtures" / "golden_records.yaml", other)
    inputs = _inputs(repo, tmp_path, golden=other)
    assert not inputs.frozen
    check_inputs(inputs)  # consistent with its source, so allowed, but never canonical


def test_a_source_the_golden_records_were_not_written_for_is_refused(repo, tmp_path):
    source = tmp_path / "other.jsonl"
    source.write_text('{"business_id": "x"}\n')
    with pytest.raises(EvaluationError, match="not the file the golden records were written for"):
        check_inputs(_inputs(repo, tmp_path, source=source))


def test_a_missing_frozen_artifact_is_refused(repo, tmp_path):
    inputs = _inputs(repo, tmp_path)
    (repo / "eval" / "yelp" / "benchmark_prerequisites.yaml").unlink()
    with pytest.raises(EvaluationError, match="benchmark_prerequisites.yaml: missing"):
        check_inputs(inputs)


def test_the_sample_profile_without_its_data_is_refused(repo, tmp_path):
    with pytest.raises(EvaluationError, match="missing"):
        default_inputs(
            repo / "eval" / "yelp", "sample", tmp_path / "data", results_dir=tmp_path / "r"
        )


def test_calling_the_harness_directly_cannot_skip_verification(repo, tmp_path, service):
    """`run_evaluation` checks its inputs itself: a caller that built frozen inputs and then
    swapped the labels gets an error, a failed attempt on record, and nothing published."""
    inputs = _inputs(repo, tmp_path)
    golden = repo / "eval" / "fixtures" / "golden_records.yaml"
    golden.write_text(golden.read_text() + "\n# edited\n")
    with pytest.raises(EvaluationError, match="does not verify"):
        run_evaluation(service, inputs)
    (attempt,) = last_attempts(inputs.detail_dir)
    assert attempt.status == "failed" and "does not verify" in (attempt.error or "")
    assert not (tmp_path / "results").exists()
    assert service.list_migrations() == []


# --- what counts as a clean run ----------------------------------------------------------------


def _summary(**kw) -> RunSummary:
    values = {
        "run_id": "r1",
        "status": "published",
        "exit_code": 0,
        "started_at": datetime(2026, 12, 11, tzinfo=UTC),
    }
    return RunSummary(**(values | kw))


def _report(status="published", exit_code=0, tables=None, ledger="written") -> RunReport:
    return RunReport(
        run_id="r1",
        batch_id="b1",
        spec_version=1,
        status=status,
        exit_code=exit_code,
        tables=tables
        if tables is not None
        else {"business": TableReport(layer="silver", status="published", path="/t/business")},
        ledger=LedgerReport(status=ledger, path="/t/ledger" if ledger == "written" else None),
    )


def test_a_published_run_with_its_ledger_is_clean():
    assert _report_problems(_summary(), _report()) == []


@pytest.mark.parametrize(
    ("summary", "report", "problem"),
    [
        (_summary(status="failed", error="timed out"), None, "no report (timed out)"),
        (_summary(status="failed"), _report(status="failed", exit_code=2), "status failed"),
        (
            _summary(status="partially_published"),
            _report(
                status="partially_published",
                exit_code=1,
                tables={
                    "business": TableReport(layer="silver", status="published", path="/b"),
                    "by_state": TableReport(layer="gold", status="failed", reason="boom"),
                },
            ),
            "by_state failed: boom",
        ),
        (_summary(), _report(ledger="failed"), "ledger not written"),
        (
            _summary(),
            _report(tables={"business": TableReport(layer="silver", status="published")}),
            "published without a path",
        ),
        (_summary(status="failed"), _report(), "run.json says failed"),
    ],
)
def test_anything_short_of_a_clean_publication_is_named(summary, report, problem):
    assert any(problem in p for p in _report_problems(summary, report))


def test_a_failed_table_is_a_data_outcome_not_an_unreadable_run():
    from dma.evaluation.harness import _infrastructure_problems, _publication, _table_problems

    report = _report(
        status="partially_published",
        exit_code=2,
        tables={
            "business": TableReport(layer="silver", status="published", path="/b"),
            "business_category": TableReport(
                layer="silver", status="failed", reason="primary_key_unique failed for 2 rows"
            ),
        },
    )
    summary = _summary(status="partially_published", exit_code=2)
    assert _infrastructure_problems(summary, report) == []
    assert "business_category failed: primary_key_unique failed for 2 rows" in _table_problems(
        report
    )
    published = _publication(report)
    assert (published.numerator, published.denominator) == (1, 2)


def test_a_run_whose_record_disagrees_with_itself_is_unreadable():
    from dma.evaluation.harness import _infrastructure_problems

    assert _infrastructure_problems(_summary(), _report(exit_code=2))  # published, exit 2
    assert _infrastructure_problems(_summary(), None)


def test_an_evaluation_in_which_an_llm_call_failed_measures_nothing():
    answered = {"stage": "L4", "source": "live", "origin": "provider"}
    _require_answers([answered])
    failed = {
        "stage": "L5",
        "provider": "openai",
        "requested_model": "m",
        "error": "RateLimitError: no credits",
    }
    with pytest.raises(EvaluationError, match="1 LLM call.* failed.*L5 openai/m: RateLimitError"):
        _require_answers([answered, failed])
    # an answer that did not match the schema is the agent's to repair, and is measured
    invalid = {"stage": "L4", "error": "LLMOutputInvalid: anthropic: ValidationError: …"}
    _require_answers([answered, invalid])
    with pytest.raises(EvaluationError, match="1 LLM call"):
        _require_answers([answered, invalid, failed])


class _Field(NamedTuple):
    path: str
    type: str


def test_labels_whose_paths_fall_outside_the_l4_profile_slice_are_named():
    suite = load_suite(REPO / "eval" / "yelp")
    design, labels = suite.design.design, suite.mappings.mappings
    roots = ["business_id", "name", "address", "city", "state", "postal_code", "categories"]
    narrow = [_Field(p, "string") for p in roots]
    shown = unshown_labels(design, labels, narrow)
    assert not [h for h in shown if h.startswith(("rm-002 ", "rm-020 "))]  # @elem → categories
    assert "rm-004 (business.city): city" not in shown
    # 45 attribute strings before `name` fit in the budget: nothing is left out for them
    wide = [_Field(f"attributes.`A{n:02d}`", "string") for n in range(45)] + narrow
    hidden = unshown_labels(design, labels, wide)
    assert not [h for h in hidden if h.startswith(("rm-002 ", "rm-004 ", "rm-020 "))]
    # past the budget the slice is ranked: the root fields named like the columns stay in
    wider = [_Field(f"attributes.`A{n:03d}`", "string") for n in range(400)] + narrow
    hidden = unshown_labels(design, labels, wider)
    assert not [h for h in hidden if h.startswith(("rm-002 ", "rm-004 ", "rm-005 "))]
    # a label whose path the contract does not hold is named, and marked so
    assert "rm-009 (business.stars): stars (not in the source contract)" in hidden
    # a missing key under a struct the contract does hold is absent too
    nested = [_Field("attributes", "struct"), _Field("attributes.`WiFi`", "string"), *narrow]
    hidden = unshown_labels(design, labels, nested)
    assert "rm-013 (business.alcohol): attributes.`Alcohol` (not in the source contract)" in hidden


def test_candidate_coverage_counts_only_labels_the_contract_can_show():
    suite = load_suite(REPO / "eval" / "yelp")
    design, labels = suite.design.design, suite.mappings.mappings
    roots = ["business_id", "name", "address", "city", "state", "postal_code", "categories"]
    fields = [_Field("attributes", "struct"), *(_Field(p, "string") for p in roots)]
    score, note = candidate_coverage(design, labels, fields)
    absent = unshown_labels(design, labels, fields)
    assert absent and all("(not in the source contract)" in h for h in absent)
    assert score.denominator == len(labels) - len(absent)
    assert score.numerator == score.denominator  # every path the contract holds was shown
    assert "all shown" in note and "ranked" not in note
    assert f"not counted, {len(absent)} label(s)" in note and "not shown:" not in note
    wide = [_Field(f"attributes.`A{n:03d}`", "string") for n in range(400)] + fields[1:]
    _, note = candidate_coverage(design, labels, wide)
    assert "ranked past the budget of 120" in note


def test_the_omitted_gold_note_gives_each_table_its_own_findings():
    from dma.spec.gold import RejectedGold

    l3 = RejectedGold(proposal={"name": "by_city"}, findings=("unknown column city",))
    unfilled = RejectedGold(proposal={"name": "by_state"}, findings=("reads state, unfilled",))
    bare = RejectedGold(proposal={"name": "open_by_state"})
    note = omitted_gold_note([unfilled, l3, bare])
    assert note == (
        "; of the design's gold, not generated: by_city (unknown column city), "
        "by_state (reads state, unfilled), open_by_state (no finding recorded)"
    )
    assert omitted_gold_note([]) == ""
