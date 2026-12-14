"""L4 mapping (T18, ADR-0008, ADR-0016): one call per frozen entity proposes how each of its
columns is filled from the source.

L4 answers with the spec's typed operator union. A provider whose structured output cannot
take that union is asked again with the untyped `{op, args_json}` form: one that refuses the
schema, or one whose answer does not validate against it (Anthropic's constrained output, for
one, can leave `map_values.mapping` empty). `dma.agent.operators` turns the untyped form into
typed calls, with findings per column; the untyped form never reaches the spec.

Every answer goes through the spec-validity checks: the column is the entity's, the source
paths exist for the entity's rows, the operator chain type-checks from the source types, its
final type equals the column's exactly, and several paths only feed a multi-input first step.
An answer with findings goes back with them and its own previous answer, at most
`MAX_REPAIRS` times; a column still invalid after that is `blocked`. Mapping ids are assigned
in code, in entity and column order.
"""

from __future__ import annotations

import html
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Literal

from pydantic import BaseModel, ConfigDict

from dma import progress
from dma.agent.design import known_paths, resolve_path
from dma.agent.operators import OperatorProposal, catalogue, operator_call
from dma.llm import LLMClient, LLMOutput, LLMOutputInvalid
from dma.llm.models import LLMResult
from dma.profile.models import SampleProfile
from dma.spec.contract import ContractPath, ContractTypes
from dma.spec.models import Alternative, Column, Entity, ExplodeRowSource, Review
from dma.spec.operators import OperatorCall, chain_type
from dma.spec.paths import ELEMENT, SpecPath, from_record_root

MAX_REPAIRS = 2
PROMPT = "mapping/v2"
PROFILE_SLICE_BUDGET = 120
"""Profile lines per entity. Every hinted path is shown whatever the budget; the other eligible
paths are all shown when they fit beside them, and ranked against the columns when they do
not (`slice_paths`)."""
PER_COLUMN_CANDIDATES = 3
"""When the eligible paths do not fit: the best-ranked paths each column is sure to see."""
_NUMERIC = {"tinyint", "smallint", "int", "bigint", "float", "double"}


# --- Proposal models (LLM-facing; separate from the spec models, ADR-0016) -------------------


class _Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AlternativeProposal(_Proposal):
    source_paths: list[str]
    rationale: str


class _ColumnMapping(_Proposal):
    column: str
    source_paths: list[str]
    unsupported: str | None
    rationale: str
    confidence: Literal["high", "medium", "low"]
    alternatives: list[AlternativeProposal]


class ColumnMapping(_ColumnMapping):
    transform: list[OperatorCall]


class UntypedColumnMapping(_ColumnMapping):
    transform: list[OperatorProposal]


class EntityMappings(LLMOutput):
    """L4's answer with the spec's typed operator union."""

    mappings: list[ColumnMapping]


class UntypedEntityMappings(LLMOutput):
    """The same answer with `{op, args_json}` operators, for providers that refuse the union."""

    mappings: list[UntypedColumnMapping]


# --- Results ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class MappingAttempt:
    cache_key: str | None
    source: Literal["live", "replayed"] | None
    untyped: bool
    findings: tuple[str, ...]


@dataclass(frozen=True)
class ColumnResult:
    """One column's mapping as the spec stores it, without its id."""

    column: str
    source_paths: tuple[SpecPath, ...]
    transform: tuple[OperatorCall, ...]
    unsupported: str | None
    rationale: str | None
    confidence: Literal["high", "medium", "low"] | None
    alternatives: tuple[Alternative, ...]
    review: Review


@dataclass(frozen=True)
class EntityResult:
    entity: str
    columns: tuple[ColumnResult, ...]
    attempts: tuple[MappingAttempt, ...] = field(default=())
    kept_attempt: int | None = None
    """The index in `attempts` of the answer the columns come from; None when no answer
    matched the output schema, so every column is blocked."""

    @property
    def blocked(self) -> tuple[ColumnResult, ...]:
        return tuple(c for c in self.columns if c.review.status == "blocked")


# --- The stage --------------------------------------------------------------------------------


def map_entity(
    client: LLMClient,
    *,
    entity: Entity,
    profile: SampleProfile,
    fields: Sequence[ContractPath],
    inputs: Sequence[str],
) -> EntityResult:
    """L4 for one entity with up to `MAX_REPAIRS` repairs; columns still invalid are blocked.

    The columns come from the last answer that matched the output schema: each column valid
    on its own checks keeps its mapping, every other column is blocked. When a later repair
    did not match the schema, the kept columns say which answer they came from."""
    types = ContractTypes(fields)
    known = known_paths(fields)
    source = entity.row_source
    explode = source if isinstance(source, ExplodeRowSource) else None
    base = {
        "entity": _escaped(entity_block(entity)),
        "profile_slice": _escaped(profile_slice(entity, profile, types)),
        "explode": str(explode.path) if explode else None,
        "pre_transform": explode.pre_transform.op if explode and explode.pre_transform else None,
        "catalogue": catalogue(),
        "max_repairs": MAX_REPAIRS,
    }
    attempts: list[MappingAttempt] = []
    findings: list[str] = []
    previous: str | None = None
    checked: dict[str, tuple[ColumnResult, list[str]]] = {}
    kept: int | None = None
    for attempt in range(MAX_REPAIRS + 1):
        variables = base | {
            "attempt": attempt,
            "findings": [_escaped(f) for f in findings],  # they quote the model's own text
            "previous": previous,
        }
        try:
            result = client.call_with_fallback(
                "L4", PROMPT, variables, EntityMappings, UntypedEntityMappings, inputs
            )
        except LLMOutputInvalid as exc:
            findings = [f"the answer did not match the output schema: {exc}"]
            attempts.append(MappingAttempt(None, None, False, tuple(findings)))
            progress.repairing(
                f"L4 {entity.name}", progress.MAPPING, attempt, findings, MAX_REPAIRS
            )
            previous = None
            continue
        checked, findings = check_answer(result.output, entity, types, known)
        kept = attempt
        attempts.append(_attempt(result, findings))
        if not findings:
            break
        progress.repairing(f"L4 {entity.name}", progress.MAPPING, attempt, findings, MAX_REPAIRS)
        previous = _escaped(result.output.model_dump_json(indent=1))
    origin = None
    if kept is not None and kept != len(attempts) - 1:
        origin = (
            f"from L4 answer {kept + 1} of {len(attempts)}; the answers after it did not match "
            "the output schema"
        )
    columns = []
    for column in entity.columns:
        if column.name in checked:
            mapped, problems = checked[column.name]
            if problems:
                columns.append(_blocked(mapped, problems, origin))
            elif origin is not None:
                columns.append(replace(mapped, review=Review(note=origin)))
            else:
                columns.append(mapped)
        else:
            columns.append(_missing(column.name, findings))
    return EntityResult(entity.name, tuple(columns), tuple(attempts), kept)


def _attempt(result: LLMResult, findings: list[str]) -> MappingAttempt:
    return MappingAttempt(
        result.cache_key,
        result.source,
        isinstance(result.output, UntypedEntityMappings),
        tuple(findings),
    )


# --- Spec-validity checks ---------------------------------------------------------------------


def check_answer(
    answer: EntityMappings | UntypedEntityMappings,
    entity: Entity,
    types: ContractTypes,
    known: dict[str, SpecPath],
) -> tuple[dict[str, tuple[ColumnResult, list[str]]], list[str]]:
    """Each proposed column as the spec would store it with the problems that keep it from
    running, and every finding L4 must fix (per column, then the columns missing).

    A column proposed more than once is ambiguous: its first entry is kept with the
    repetition as one of its problems, so it is blocked unless a repair resolves it."""
    columns = {c.name: c for c in entity.columns}
    counts = Counter(m.column for m in answer.mappings)
    findings: list[str] = []
    checked: dict[str, tuple[ColumnResult, list[str]]] = {}
    for proposal in answer.mappings:
        if proposal.column not in columns:
            findings.append(
                f"{proposal.column} is not a column of {entity.name}; map only its columns"
            )
            continue
        if proposal.column in checked:
            continue
        mapped, problems, advice = check_column(proposal, entity, types, known)
        if counts[proposal.column] > 1:
            problems.append(f"mapped {counts[proposal.column]} times; give it one entry")
        checked[proposal.column] = (mapped, problems)
        findings += [f"column {proposal.column}: {p}" for p in problems + advice]
    for name in columns:
        if name not in counts:
            findings.append(
                f"column {name} has no entry; map it, or mark it unsupported with a reason"
            )
    return checked, findings


def check_column(
    proposal: ColumnMapping | UntypedColumnMapping,
    entity: Entity,
    types: ContractTypes,
    known: dict[str, SpecPath],
) -> tuple[ColumnResult, list[str], list[str]]:
    """The column's mapping, why it cannot run (empty when it can), and what is wrong with
    its alternatives. An alternative is only ever a note for review: one whose paths cannot be
    read for the entity's rows is left out of the result, and never blocks the column."""
    column = next(c for c in entity.columns if c.name == proposal.column)
    problems: list[str] = []
    paths: list[SpecPath] = []
    for text in proposal.source_paths:
        path, problem = resolve_path(text, known)
        if problem is not None:
            problems.append(f"source path {text!r}: {problem}")
        else:
            paths.append(path)
    calls: list[OperatorCall] = []
    for step in proposal.transform:
        if isinstance(step, OperatorProposal):
            call, call_problems = operator_call(step)
            problems += call_problems
            if call is not None:
                calls.append(call)
        else:
            calls.append(step)
    unsupported = (proposal.unsupported or "").strip() or None
    if unsupported is not None and (proposal.source_paths or proposal.transform):
        problems.append("an unsupported column takes no source paths or transform")
    elif unsupported is None and not proposal.source_paths:
        problems.append("give a source path, or say why the column is unsupported")
    elif unsupported is None and not problems:
        source_types = []
        for path in paths:
            kind, problem = types.path_type(path, entity)
            if problem is not None:
                problems.append(problem)
            source_types.append(kind)
        if not problems:
            output, chain_problems = chain_type(source_types, calls)
            problems += chain_problems
            if output is not None and output != column.type:
                problems.append(
                    f"the chain produces {output}, but the column is {column.type}; end it "
                    "with a cast"
                )
    alternatives, advice = _alternatives(proposal.alternatives, entity, types, known)
    mapped = ColumnResult(
        column=column.name,
        source_paths=tuple(paths),
        transform=tuple(calls) if unsupported is None else (),
        unsupported=unsupported,
        rationale=proposal.rationale.strip() or None,
        confidence=proposal.confidence,
        alternatives=tuple(alternatives),
        review=Review(),
    )
    return mapped, problems, advice


def _alternatives(
    proposed: Sequence[AlternativeProposal],
    entity: Entity,
    types: ContractTypes,
    known: dict[str, SpecPath],
) -> tuple[list[Alternative], list[str]]:
    """The alternatives whose every path resolves and can be read for the entity's rows, and
    a finding for each one that cannot."""
    kept: list[Alternative] = []
    advice: list[str] = []
    for n, alt in enumerate(proposed, start=1):
        paths: list[SpecPath] = []
        wrong: list[str] = []
        for text in alt.source_paths:
            path, problem = resolve_path(text, known)
            if problem is None:
                problem = types.path_type(path, entity)[1]
            if problem is not None:
                wrong.append(f"path {text!r}: {problem}")
            else:
                paths.append(path)
        if not alt.source_paths:
            wrong.append("it names no source path")
        if wrong:
            advice.append(f"alternative {n}: " + "; ".join(wrong) + "; fix it or drop it")
            continue
        kept.append(Alternative(source_paths=tuple(paths), rationale=alt.rationale or None))
    return kept, advice


def _blocked(mapped: ColumnResult, problems: list[str], origin: str | None = None) -> ColumnResult:
    """A column still invalid after every repair: kept with what parsed, never run."""
    note = f"blocked after {MAX_REPAIRS} repairs: " + "; ".join(problems)
    if origin is not None:
        note += f" ({origin})"
    unsupported = mapped.unsupported
    if not mapped.source_paths and unsupported is None:
        unsupported = "no valid source path was proposed"
    return ColumnResult(
        column=mapped.column,
        source_paths=mapped.source_paths,
        transform=() if unsupported is not None else mapped.transform,
        unsupported=unsupported,
        rationale=mapped.rationale,
        confidence=mapped.confidence,
        alternatives=mapped.alternatives,
        review=Review(status="blocked", reviewer="spec_validity", note=note),
    )


def _missing(column: str, findings: Sequence[str]) -> ColumnResult:
    note = f"blocked after {MAX_REPAIRS} repairs: L4 proposed no mapping for this column"
    mine = [f for f in findings if f.startswith(f"column {column} ")]
    if mine:
        note += " (" + "; ".join(mine) + ")"
    return ColumnResult(
        column=column,
        source_paths=(),
        transform=(),
        unsupported="L4 proposed no mapping",
        rationale=None,
        confidence=None,
        alternatives=(),
        review=Review(status="blocked", reviewer="spec_validity", note=note),
    )


# --- Paths and prompt variables ---------------------------------------------------------------


def entity_block(entity: Entity) -> str:
    source = entity.row_source
    if isinstance(source, ExplodeRowSource):
        row = f"explode {source.path}"
        if source.pre_transform is not None:
            row += f" after {source.pre_transform.op}"
    else:
        row = "root (one row per record)"
    lines = [
        f"Name: {entity.name}",
        f"Description: {entity.description}",
        f"Row source: {row}",
        f"Grain: {entity.grain}",
        f"Primary key: {', '.join(entity.primary_key)}",
    ]
    for fk in entity.foreign_keys:
        lines.append(
            f"Foreign key: ({', '.join(fk.columns)}) -> "
            f"{fk.ref_entity}({', '.join(fk.ref_columns)})"
        )
    lines.append("Columns:")
    for c in entity.columns:
        parts = [f"  {c.name}: {c.type}", "nullable" if c.nullable else "not null"]
        if c.semantic_role:
            parts.append(f"role {c.semantic_role}")
        if c.expected_domain:
            parts.append(f"domain {c.expected_domain}")
        hints = ", ".join(str(h) for h in c.source_hints) or "none"
        parts.append(f"hints {hints}")
        lines.append("; ".join(parts) + (f" -- {c.description}" if c.description else ""))
    return "\n".join(lines)


def slice_paths(entity: Entity, types: ContractTypes) -> list[SpecPath]:
    """The paths L4 sees for `entity`, from the record root.

    Every hinted path comes first (L4 cannot map a column from a path it is not shown). The
    other eligible paths are the leaves the entity's rows can read whose type can become one
    of its column types. When they fit in `PROFILE_SLICE_BUDGET` beside the hints, all are
    shown, in contract order. When they do not, each column in turn takes its next best-ranked
    path until every column has `PER_COLUMN_CANDIDATES` (or no path is left for it), then the
    best-ranked paths overall fill the budget; the chosen ones are shown in contract order. A
    path ranks by `_relevance` to the column (name, description, hints, type), then by depth,
    then by its display form, so which paths are chosen is deterministic and does not depend
    on where they sit in the contract."""
    explode = _explode(entity)
    hinted = _hinted(entity, types, explode)
    eligible = _eligible(entity, types, explode, set(hinted))
    room = PROFILE_SLICE_BUDGET - len(hinted)
    if len(eligible) <= room:
        return hinted + [path for path, _ in eligible]
    if room <= 0:
        return hinted
    scores = [
        [_relevance(column, path, kind, explode) for path, kind in eligible]
        for column in entity.columns
    ]

    names = [str(path) for path, _ in eligible]

    def ranked(relevance: Sequence[float]) -> list[int]:
        return sorted(
            range(len(eligible)),
            key=lambda i: (-relevance[i], _depth(eligible[i][0]), names[i]),
        )

    per_column = [ranked(row) for row in scores]
    chosen: set[int] = set()
    for _ in range(PER_COLUMN_CANDIDATES):
        for candidates in per_column:
            pick = next((i for i in candidates if i not in chosen), None)
            if pick is not None and len(chosen) < room:
                chosen.add(pick)
    for i in ranked([max(col) for col in zip(*scores, strict=True)]):
        if len(chosen) >= room:
            break
        chosen.add(i)
    return hinted + [path for i, (path, _) in enumerate(eligible) if i in chosen]


def candidate_count(entity: Entity, types: ContractTypes) -> int:
    """How many paths `slice_paths` chooses from: the hinted ones and every eligible one. The
    slice holds them all when this is at most `PROFILE_SLICE_BUDGET` or every one is hinted."""
    explode = _explode(entity)
    hinted = _hinted(entity, types, explode)
    return len(hinted) + len(_eligible(entity, types, explode, set(hinted)))


def _explode(entity: Entity) -> SpecPath | None:
    source = entity.row_source
    return source.path if isinstance(source, ExplodeRowSource) else None


def _hinted(entity: Entity, types: ContractTypes, explode: SpecPath | None) -> list[SpecPath]:
    """Every column's hints from the record root, in column order, each once."""
    hinted: list[SpecPath] = []
    for column in entity.columns:
        for hint in column.source_hints:
            path = from_record_root(hint, explode)
            if explode is not None and path.segments not in types.flat:
                path = SpecPath(explode.segments[:-1])  # the string a pre-transform splits
            if path not in hinted:
                hinted.append(path)
    return hinted


def _eligible(
    entity: Entity, types: ContractTypes, explode: SpecPath | None, hinted: set[SpecPath]
) -> list[tuple[SpecPath, str]]:
    """The unhinted leaves the entity's rows can read (root-readable, or under its own
    explode) whose type can become one of its column types, in contract order."""
    wanted = {c.type for c in entity.columns}
    out = []
    for segments, kind in types.flat.items():
        path = SpecPath(segments)
        if path in hinted or kind in ("struct", "array"):
            continue
        readable = ELEMENT not in segments
        under = explode is not None and segments[: len(explode.segments)] == explode.segments
        if (readable or under) and _compatible(kind, wanted):
            out.append((path, kind))
    return out


_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
_STOP = frozenset(
    "a an and are as at be by for from has have in is it its of on or the this to was with"
    " which whether each one per value values field record records".split()
)


def _words(text: str) -> frozenset[str]:
    """Words of a name or a sentence: split on separators, case changes and digits."""
    return frozenset(w.lower() for w in _WORD.findall(text)) - _STOP


def _squashed(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _keys(path: SpecPath) -> list[str]:
    return [s for s in path.segments if isinstance(s, str)]


def _depth(path: SpecPath) -> int:
    return len(path.segments)


def _relevance(column: Column, path: SpecPath, kind: str, explode: SpecPath | None) -> float:
    """How likely `path` is to fill `column`, from what the design says about the column and
    the path's own names and type; never from labels or golden records.

    The name match is 1 when the column's name equals the path's last key once case and
    separators are dropped, else the share of words they have in common, over the last key
    and over the whole path (the better of the two). Words of the column's description that
    name the path add up to 0.5; a path beside one of the column's hints (same parent) adds
    0.25; an exact type match adds 0.2, a numeric path for a numeric column 0.1."""
    keys = _keys(path)
    if not keys:
        return 0.0
    last = keys[-1]
    if _squashed(column.name) == _squashed(last):
        name = 1.0
    else:
        mine = _words(column.name)
        name = max(_jaccard(mine, _words(last)), _jaccard(mine, _words(" ".join(keys))))
    path_words = _words(" ".join(keys))
    described = _words(column.description)
    desc = 0.5 * len(path_words & described) / len(path_words) if path_words else 0.0
    beside = 0.0
    for hint in column.source_hints:
        root = from_record_root(hint, explode)
        if root.segments[:-1] == path.segments[:-1]:
            beside = 0.25
            break
    if kind == column.type:
        typed = 0.2
    elif kind in _NUMERIC and column.type.split("(")[0] in _NUMERIC | {"decimal"}:
        typed = 0.1
    else:
        typed = 0.0
    return name + desc + beside + typed


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    return len(a & b) / len(a | b) if a | b else 0.0


def _compatible(kind: str, wanted: set[str]) -> bool:
    """Whether a chain could plausibly turn a `kind` value into one of the wanted types."""
    if kind in wanted or kind == "string":
        return True
    plain = {w.split("(")[0] for w in wanted}
    return kind in _NUMERIC and bool(plain & (_NUMERIC | {"decimal", "string", "boolean"}))


def profile_slice(entity: Entity, profile: SampleProfile, types: ContractTypes) -> str:
    lines = {p.path: line for p, line in zip(profile.paths, profile.lines(), strict=True)}
    shown = []
    for path in slice_paths(entity, types):
        line = lines.get(str(path))
        if line is not None:
            shown.append(line)
        else:
            kind = types.flat.get(path.segments)
            shown.append(f"{path}: {kind} (not in the profile)")
    return "\n".join(shown)


def _escaped(text: str) -> str:
    return html.escape(text, quote=False)
