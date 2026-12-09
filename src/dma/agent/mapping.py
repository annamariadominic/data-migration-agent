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
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict

from dma.agent.operators import OperatorProposal, catalogue, operator_call
from dma.llm import LLMClient, LLMOutput, LLMOutputInvalid
from dma.llm.models import LLMResult
from dma.profile.models import SampleProfile
from dma.spec.contract import ContractPath, ContractTypes
from dma.spec.models import Alternative, Entity, ExplodeRowSource, Review
from dma.spec.operators import OperatorCall, chain_type
from dma.spec.paths import ELEMENT, SpecPath, from_record_root

MAX_REPAIRS = 2
PROMPT = "mapping/v1"
PROFILE_SLICE_CAP = 40
"""Profile lines per entity: every hinted path, then type-compatible ones while the slice has
fewer than this many."""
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
    """L4 for one entity with up to `MAX_REPAIRS` repairs; columns still invalid are blocked."""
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
    for attempt in range(MAX_REPAIRS + 1):
        variables = base | {"attempt": attempt, "findings": findings, "previous": previous}
        try:
            result = client.call_with_fallback(
                "L4", PROMPT, variables, EntityMappings, UntypedEntityMappings, inputs
            )
        except LLMOutputInvalid as exc:
            findings = [f"the answer did not match the output schema: {exc}"]
            attempts.append(MappingAttempt(None, None, False, tuple(findings)))
            previous = None
            continue
        checked, findings = check_answer(result.output, entity, types, known)
        attempts.append(_attempt(result, findings))
        if not findings:
            break
        previous = _escaped(result.output.model_dump_json(indent=1))
    columns = []
    for column in entity.columns:
        if column.name in checked:
            mapped, problems = checked[column.name]
            columns.append(_blocked(mapped, problems) if problems else mapped)
        else:
            columns.append(_missing(column.name, findings))
    return EntityResult(entity.name, tuple(columns), tuple(attempts))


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
    """Each proposed column as the spec would store it with its own findings, and every
    finding L4 must fix (per column, then the columns missing or repeated)."""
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
        mapped, problems = check_column(proposal, entity, types, known)
        checked[proposal.column] = (mapped, problems)
        findings += [f"column {proposal.column}: {p}" for p in problems]
    for name, n in sorted(counts.items()):
        if n > 1 and name in columns:
            findings.append(f"column {name} is mapped {n} times; give it one entry")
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
) -> tuple[ColumnResult, list[str]]:
    """The column's mapping and why it cannot run (empty when it can)."""
    column = next(c for c in entity.columns if c.name == proposal.column)
    problems: list[str] = []
    paths: list[SpecPath] = []
    for text in proposal.source_paths:
        path, problem = resolve(text, known)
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
    alternatives = []
    for alt in proposal.alternatives:
        alt_paths = []
        for text in alt.source_paths:
            path, problem = resolve(text, known)
            if problem is not None:
                problems.append(f"alternative path {text!r}: {problem}")
            else:
                alt_paths.append(path)
        alternatives.append(
            Alternative(source_paths=tuple(alt_paths), rationale=alt.rationale or None)
        )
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
    return mapped, problems


def _blocked(mapped: ColumnResult, problems: list[str]) -> ColumnResult:
    """A column still invalid after every repair: kept with what parsed, never run."""
    note = f"blocked after {MAX_REPAIRS} repairs: " + "; ".join(problems)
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


def known_paths(fields: Sequence[ContractPath]) -> dict[str, SpecPath]:
    """Contract paths by their display form and by it without backticks."""
    known: dict[str, SpecPath] = {}
    for f in fields:
        try:
            path = SpecPath.parse(f.path)
        except ValueError:
            continue
        known[f.path] = path
        known.setdefault(f.path.replace("`", ""), path)
    return known


def resolve(text: str, known: dict[str, SpecPath]) -> tuple[SpecPath, str | None]:
    """A source path as L4 wrote it: `@elem...` as written, any other through the contract."""
    text = text.strip()
    if text in known:
        return known[text], None
    try:
        path = SpecPath.parse(text)
    except ValueError as exc:
        found = known.get(text.replace("`", ""))
        if found is not None:
            return found, None
        return SpecPath(("?",)), f"{exc}; write paths as the profile shows them"
    return path, None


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
    """The paths L4 sees for `entity`, from the record root: every hinted path (L4 cannot map a
    column from a path it is not shown), then the leaves its rows can read whose type can
    become one of its column types, up to `PROFILE_SLICE_CAP` paths in all."""
    source = entity.row_source
    explode = source.path if isinstance(source, ExplodeRowSource) else None
    wanted = {c.type for c in entity.columns}
    chosen: list[SpecPath] = []
    for column in entity.columns:
        for hint in column.source_hints:
            path = from_record_root(hint, explode)
            if explode is not None and path.segments not in types.flat:
                path = SpecPath(explode.segments[:-1])  # the string a pre-transform splits
            if path not in chosen:
                chosen.append(path)
    for segments, kind in types.flat.items():
        if len(chosen) >= PROFILE_SLICE_CAP:
            break
        path = SpecPath(segments)
        if path in chosen or kind in ("struct", "array"):
            continue
        readable = ELEMENT not in segments
        under = explode is not None and segments[: len(explode.segments)] == explode.segments
        if (readable or under) and _compatible(kind, wanted):
            chosen.append(path)
    return chosen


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
