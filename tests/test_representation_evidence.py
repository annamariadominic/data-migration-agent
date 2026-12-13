"""Target quality from executed outputs (ADR-0025): clean, issues or not assessed, never
part of the evidence score. Synthetic counts only."""

from __future__ import annotations

import pytest

from dma.config import load_config
from dma.service.evidence import representation
from dma.spec.evidence import SampleStats
from dma.spec.models import Column, Entity, Mapping

pytestmark = pytest.mark.unit

ENTITY = Entity.model_validate(
    {
        "name": "item",
        "row_source": {"kind": "root"},
        "primary_key": ["item_id"],
        "columns": [{"name": "item_id", "type": "string"}],
    }
)


@pytest.fixture
def scoring(config_path):
    return load_config(config_path, env_file=None).config.scoring


def _mapping(path: str = "wifi", transform: tuple = ()) -> Mapping:
    return Mapping.model_validate(
        {
            "mapping_id": "m-001",
            "target": "item.wifi",
            "design_version": 1,
            "source_paths": [path],
            "transform": list(transform),
        }
    )


def _column(type_: str = "string", role: str | None = "category") -> Column:
    return Column.model_validate({"name": "wifi", "type": type_, "semantic_role": role})


def _stats(outputs: int = 100) -> SampleStats:
    return SampleStats(
        rows=100, non_null_inputs=outputs, failed=0, non_null_outputs=outputs, nulls_introduced=0
    )


def _counts(**found: int) -> dict[str, int]:
    keys = ("quoted", "null_literal", "boolean_literal", "number", "leading_zero")
    return {"strings": 100, **{k: found.get(k, 0) for k in keys}}


def _level(scoring, *, mapping=None, column=None, stats=None, counts=None, embedded=(), **kw):
    return representation(
        mapping or _mapping(),
        ENTITY,
        column or _column(),
        stats=stats if stats is not None else _stats(),
        counts=counts,
        not_run=kw.get("not_run", ""),
        embedded=frozenset(embedded),
        accepted=kw.get("accepted"),
        scoring=scoring,
    )


def test_plain_strings_are_clean(scoring):
    got = _level(scoring, counts=_counts())
    assert got.level == "clean" and got.findings == ()


def test_quoted_values_and_null_literals_are_issues(scoring):
    got = _level(scoring, counts=_counts(quoted=60, null_literal=5))
    assert got.level == "issues"
    assert "quoted literals" in got.findings[0] and "None or null" in got.findings[1]


def test_booleans_in_a_string_column_are_an_issue_unless_it_is_text(scoring):
    assert _level(scoring, counts=_counts(boolean_literal=97)).level == "issues"
    titled = _level(scoring, column=_column(role="name"), counts=_counts(boolean_literal=97))
    assert titled.level == "clean"


def test_numbers_are_an_issue_only_for_a_measure_without_leading_zeros(scoring):
    measure = _column(role="measure")
    assert _level(scoring, column=measure, counts=_counts(number=100)).level == "issues"
    padded = _counts(number=100, leading_zero=40)
    assert _level(scoring, column=measure, counts=padded).level == "clean"
    code = _column(role="code")
    assert _level(scoring, column=code, counts=_counts(number=100)).level == "clean"


def test_too_few_outputs_no_run_and_arrays_are_not_assessed(scoring):
    few = _level(scoring, stats=_stats(5), counts=_counts(quoted=5))
    assert few.level == "not_assessed" and "fewer than" in few.detail
    not_run = representation(
        _mapping(),
        ENTITY,
        _column(),
        stats=None,
        counts=None,
        not_run="the job failed",
        embedded=frozenset(),
        accepted=None,
        scoring=scoring,
    )
    assert not_run.level == "not_assessed" and "the job failed" in not_run.detail
    array = _level(scoring, column=_column("array<string>"), counts=_counts())
    assert array.level == "not_assessed"


def test_a_typed_column_is_clean_by_its_type(scoring):
    got = _level(scoring, column=_column("boolean", "flag"), counts=None)
    assert got.level == "clean" and "typed boolean" in got.detail


def test_an_embedded_path_read_whole_is_an_issue_and_identity_never_clears_it(scoring):
    whole = _level(scoring, counts=_counts(), embedded=["wifi"])
    assert whole.level == "issues" and "parse_embedded" in whole.findings[0]
    # even with too few outputs to measure, reading the structure whole is a finding
    sparse = _level(scoring, stats=_stats(3), counts=_counts(), embedded=["wifi"])
    assert sparse.level == "issues"
    parsed = _mapping(
        transform=(
            {"op": "parse_embedded", "format": "python_literal", "ddl": "struct<a:boolean>"},
            {"op": "get_field", "path": ["a"]},
        )
    )
    assert _level(scoring, mapping=parsed, embedded=["wifi"], counts=None).level == "clean"


def test_an_accepted_column_keeps_its_issues_with_the_acknowledgement(scoring):
    got = _level(scoring, counts=_counts(quoted=60), accepted="kept as sent (anna)")
    assert got.level == "issues" and got.accepted == "kept as sent (anna)"
