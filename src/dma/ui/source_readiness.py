"""Migration readiness: a provisional UI guardrail on how wide a source is.

A batch's source contract lists every structural path (containers and leaves). When there are
more than `MAX_SOURCE_PATHS`, the UI disables the buttons that start L1 (objective framing) and
L2 (silver design) for that batch, so a click cannot start an expensive call on a source the AI
stages are not yet built for (ADR-0024 records why: on a 3,356-path source, L1 prompts were
~224k tokens and L2 ran out of output budget three times).

This is deliberately narrow:
- it counts paths, it does not estimate tokens or prompt size;
- it lives in the UI only: the service, jobs and CLI do not enforce it;
- passing it says nothing about whether a migration will succeed.

The limit is one constant, below, so it can be changed in one place.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol

MAX_SOURCE_PATHS = 1_000
"""Provisional: most structural paths (contract fields) a batch may have for the UI to offer
L1 and L2. A source *at* the limit passes; one path more does not."""

_CONTAINERS = ("struct", "array")


class _Field(Protocol):
    @property
    def type(self) -> str: ...


@dataclass(frozen=True)
class Readiness:
    """What the UI knows about one batch before any AI stage runs."""

    record_count: int
    parse_error_count: int
    path_count: int
    leaf_count: int
    max_paths: int

    @property
    def ai_design_ready(self) -> bool:
        """True when the UI may offer L1 and L2 for this batch."""
        return self.path_count <= self.max_paths

    def blocked_message(self) -> str:
        """The body of the warning shown where L1 or L2 would start; empty when ready."""
        if self.ai_design_ready:
            return ""
        return (
            f"This dataset contains {self.path_count:,} structural paths, exceeding the current "
            f"supported limit of {self.max_paths:,} paths.\n\n"
            "Extremely wide schemas may result in expensive LLM calls or incomplete designs. "
            "Consider narrowing the source schema or selecting a representative subset of source "
            "fields before proceeding.\n\n"
            "AI design is unavailable for this source under the current limits."
        )

    def passed_message(self) -> str:
        """The body shown when the check passes; empty when it does not."""
        if not self.ai_design_ready:
            return ""
        return (
            f"{self.path_count:,} structural paths, within the provisional limit of "
            f"{self.max_paths:,}. This only checks the schema's width: it does not guarantee "
            "that the AI stages or the migration will succeed."
        )


BLOCKED_TITLE = "Source schema exceeds supported complexity"
PASSED_TITLE = "Basic readiness check passed"
GUARDRAIL_NOTE = (
    "Provisional UI guardrail: it counts the source contract's structural paths only. It is not "
    "a token-budget assessment, and the service and CLI do not enforce it."
)


def assess(record_count: int, parse_error_count: int, fields: Iterable[_Field]) -> Readiness:
    """Readiness from a batch's counts and its contract fields."""
    fields = list(fields)
    return Readiness(
        record_count=record_count,
        parse_error_count=parse_error_count,
        path_count=len(fields),
        leaf_count=sum(1 for f in fields if f.type not in _CONTAINERS),
        max_paths=MAX_SOURCE_PATHS,  # read at call time, so the one constant governs
    )
