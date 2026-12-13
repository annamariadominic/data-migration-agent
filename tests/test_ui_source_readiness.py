"""The provisional UI source-readiness guardrail (dma.ui.source_readiness): pure logic."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from dma.ui import source_readiness as readiness
from dma.ui.source_readiness import MAX_SOURCE_PATHS, assess

pytestmark = pytest.mark.unit


@dataclass(frozen=True)
class F:
    type: str


def _fields(paths: int, containers: int = 0) -> list[F]:
    return [F("struct")] * containers + [F("string")] * (paths - containers)


def test_the_limit_is_the_provisional_thousand_paths():
    assert MAX_SOURCE_PATHS == 1_000


@pytest.mark.parametrize(
    ("paths", "ready"),
    [
        (0, True),
        (MAX_SOURCE_PATHS - 1, True),
        (MAX_SOURCE_PATHS, True),
        (MAX_SOURCE_PATHS + 1, False),
    ],
)
def test_below_and_at_the_limit_pass_above_it_does_not(paths, ready):
    assert assess(10, 0, _fields(paths)).ai_design_ready is ready


def test_counts_paths_leaves_records_and_parse_errors():
    r = assess(100, 3, [F("struct"), F("array"), F("string"), F("bigint"), F("double")])
    assert (r.record_count, r.parse_error_count, r.path_count, r.leaf_count) == (100, 3, 5, 3)


def test_containers_count_towards_the_limit():
    """The limit is on structural paths, containers included, not on leaves."""
    r = assess(1, 0, _fields(MAX_SOURCE_PATHS + 1, containers=500))
    assert r.leaf_count == MAX_SOURCE_PATHS + 1 - 500
    assert not r.ai_design_ready


def test_the_blocked_message_names_the_counts_and_what_to_do():
    r = assess(100, 0, _fields(3_356))
    text = r.blocked_message()
    assert "3,356 structural paths" in text and "limit of 1,000 paths" in text
    assert "narrowing the source schema" in text
    assert "AI design is unavailable for this source under the current limits." in text
    assert r.passed_message() == ""


def test_passing_never_promises_success():
    r = assess(100, 0, _fields(58))
    assert r.blocked_message() == ""
    assert "58 structural paths" in r.passed_message()
    assert "does not guarantee" in r.passed_message()


def test_the_limit_is_read_from_the_one_constant(monkeypatch):
    monkeypatch.setattr(readiness, "MAX_SOURCE_PATHS", 5)
    assert not assess(1, 0, _fields(6)).ai_design_ready
    assert assess(1, 0, _fields(5)).ai_design_ready


def test_the_note_says_it_is_a_provisional_ui_guardrail():
    note = readiness.GUARDRAIL_NOTE
    assert "Provisional UI guardrail" in note
    assert "not a token-budget assessment" in note
    assert "do not enforce it" in note
