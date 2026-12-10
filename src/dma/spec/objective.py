"""The migration objective: an immutable, versioned document confirmed by the user (ADR-0017).

L1 proposes it from the user's text (or proposes candidates when there is none); confirming
writes `objectives/v<NNN>.json`. A spec points at the version it was designed for through
`objective_ref`. Question ids (`q-001`, ...) are assigned in code, never by the LLM.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable
from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from dma.spec.base import StrictModel
from dma.spec.models import Entity, ExplodeRowSource, MigrationSpec
from dma.spec.paths import RootPath, SpecPath, from_record_root

MAX_KEY_QUESTIONS = 7

QuestionId = Annotated[str, StringConstraints(pattern=r"^q-\d{3,}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class KeyQuestion(StrictModel):
    question_id: QuestionId
    text: Text


class CriticalField(StrictModel):
    """A source path the objective depends on; its mapped columns get mandatory review."""

    path: RootPath
    reason: Text


class Framing(StrictModel):
    """Where the confirmed text came from: the L1 call whose answer was shown."""

    stage: Literal["L1"] = "L1"
    source: Literal["live", "replayed"]
    prompt: str  # name/vN
    cache_key: str
    batch_id: str
    profile_id: str
    repairs: int = Field(default=0, ge=0)


class ObjectiveDraft(StrictModel):
    """An objective before confirmation: what L1 proposes and the user may edit. Confirming
    numbers its questions in order and writes it as the next objective version."""

    statement: Text
    inferred: bool
    objective_text: str | None = None
    use_cases: tuple[Text, ...] = ()
    key_questions: tuple[Text, ...] = Field(min_length=1, max_length=MAX_KEY_QUESTIONS)
    critical_fields: tuple[CriticalField, ...] = ()
    assumptions: tuple[Text, ...] = ()
    framing: Framing | None = None


class MigrationObjective(StrictModel):
    model_version: Literal[1] = 1
    objective_version: int = Field(ge=1)
    parent_version: int | None = Field(default=None, ge=1)
    statement: Text
    inferred: bool
    """True when L1 proposed it without objective text from the user."""
    objective_text: str | None = None
    """What the user typed, if anything."""
    use_cases: tuple[Text, ...] = ()
    key_questions: tuple[KeyQuestion, ...] = Field(min_length=1, max_length=MAX_KEY_QUESTIONS)
    critical_fields: tuple[CriticalField, ...] = ()
    assumptions: tuple[Text, ...] = ()
    framing: Framing | None = None
    """None for an objective written by hand."""
    edited: bool = False
    """The user changed L1's proposal before confirming it."""
    confirmed_by: str = "user"
    confirmed_at: datetime

    @model_validator(mode="after")
    def _ids_and_paths_are_unique(self) -> Self:
        _refuse_duplicates("question_id", (q.question_id for q in self.key_questions))
        _refuse_duplicates("key question", (_normalised(q.text) for q in self.key_questions))
        _refuse_duplicates("critical field", (str(f.path) for f in self.critical_fields))
        return self

    @property
    def key_question_ids(self) -> tuple[str, ...]:
        return tuple(q.question_id for q in self.key_questions)

    @classmethod
    def from_json(cls, text: str | bytes) -> MigrationObjective:
        return cls.model_validate_json(text)

    def to_json(self) -> str:
        data = self.model_dump(mode="json")
        return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def question_id(number: int) -> str:
    return f"q-{number:03d}"


def key_columns(entity: Entity) -> set[str]:
    """The entity's key columns: its primary key, its dedup keys and its foreign-key
    columns."""
    dedup = entity.dedup.keys if entity.dedup is not None and entity.dedup.keys else ()
    return {
        *entity.primary_key,
        *dedup,
        *(c for fk in entity.foreign_keys for c in fk.columns),
    }


def _lineage(path: SpecPath) -> tuple[str, ...]:
    """A path's field names from the record root, array markers dropped: `items[].qty` and
    `items.qty` both read under `items`."""
    return tuple(seg for seg in path.segments if isinstance(seg, str))


def related(a: SpecPath, b: SpecPath) -> bool:
    """Whether one path is the other or lies under it: a column reading a critical field, a
    field of it, or a container holding it carries that field's values."""
    x, y = _lineage(a), _lineage(b)
    n = min(len(x), len(y))
    return x[:n] == y[:n]


def critical_targets(spec: MigrationSpec, objective: MigrationObjective | None) -> set[str]:
    """The `entity.column` targets that are critical: every primary-key, dedup-key and
    foreign-key column, always, plus every column whose lineage touches one of the
    objective's critical fields: a mapping source path (from the record root, so an exploded
    element through its row source and pre-transform) that is the field, lies under it or
    holds it, or a design source hint of the column that does."""
    targets = {
        f"{entity.name}.{column}"
        for entity in spec.design.entities
        for column in key_columns(entity)
    }
    if objective is None or not objective.critical_fields:
        return targets
    critical = [f.path for f in objective.critical_fields]
    explodes = {
        e.name: e.row_source.path
        for e in spec.design.entities
        if isinstance(e.row_source, ExplodeRowSource)
    }

    def touches(paths: Iterable[SpecPath], entity: str) -> bool:
        return any(
            related(from_record_root(p, explodes.get(entity)), c) for p in paths for c in critical
        )

    targets |= {m.target for m in spec.mappings if touches(m.source_paths, m.target.split(".")[0])}
    targets |= {
        f"{e.name}.{c.name}"
        for e in spec.design.entities
        for c in e.columns
        if touches(c.source_hints, e.name)
    }
    return targets


def _normalised(text: str) -> str:
    return " ".join(text.lower().split())


def _refuse_duplicates(field: str, values: Iterable[str]) -> None:
    repeated = sorted(v for v, n in Counter(values).items() if n > 1)
    if repeated:
        raise ValueError(f"duplicate {field}: {', '.join(repeated)}")
