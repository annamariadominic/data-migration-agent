"""L2 silver design (T16, ADR-0020): the confirmed objective and the profile become reusable
silver entities, checked by the static design validator before they are frozen.

L2 answers with proposal models (plain strings, untyped operators); a deterministic converter
turns them into spec models and assigns the ids (foreign-key names). Every answer goes through
`dma.spec.design_checks`; an answer that fails to parse, convert or validate goes back to L2
with the findings and its own previous answer, at most `MAX_REPAIRS` times. After that the
design is `design_invalid` and nothing is frozen.

A re-run after failed data checks (#17) is the same call with the frozen design and the data
findings, scoped to the entities they name.
"""

from __future__ import annotations

import html
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from dma import progress
from dma.agent.operators import OperatorProposal, brief_catalogue, catalogue, operator_call
from dma.llm import LLMClient, LLMError, LLMOutput, LLMOutputInvalid
from dma.profile.models import SampleProfile
from dma.spec.contract import ContractPath
from dma.spec.design import DesignAttempt, DesignGeneration
from dma.spec.design_checks import RESERVED_COLUMNS, RESERVED_TABLES, design_findings
from dma.spec.models import (
    Column,
    Dedup,
    Entity,
    ExpectedDomain,
    ExplodeRowSource,
    ForeignKey,
    RootRowSource,
    SourceDisposition,
    TargetDesign,
)
from dma.spec.names import _NAME
from dma.spec.objective import MigrationObjective
from dma.spec.paths import SpecPath, from_record_root

MAX_REPAIRS = 2
PROMPT = "design/v4"
PRE_TRANSFORM_OPS = ("parse_embedded", "split_to_array")
"""Registry operators that can make an explode's array out of a string."""
COLUMN_TYPES = (
    "string, boolean, int, bigint, double, decimal(p,s), date, timestamp, or array<one of these>"
)


# --- Proposal models (LLM-facing; separate from the spec models, ADR-0016) -------------------


class _Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DomainProposal(_Proposal):
    min: float | None
    max: float | None
    accepted_values: list[str] | None
    pattern: str | None
    cardinality: Literal["unique", "low", "high"] | None


class ColumnProposal(_Proposal):
    name: str
    type: str
    nullable: bool
    description: str
    semantic_role: str | None
    expected_domain: str | None
    domain: DomainProposal | None
    source_hints: list[str]


class ForeignKeyProposal(_Proposal):
    columns: list[str]
    ref_entity: str
    ref_columns: list[str]


class EntityProposal(_Proposal):
    name: str
    description: str
    row_source: Literal["root", "explode"]
    explode_path: str | None
    pre_transform: OperatorProposal | None
    grain: str
    primary_key: list[str]
    dedup: bool
    foreign_keys: list[ForeignKeyProposal]
    columns: list[ColumnProposal]


class DispositionProposal(_Proposal):
    path: str
    status: Literal["unmapped", "excluded", "unsupported"]
    reason: str


class DesignProposal(LLMOutput):
    entities: list[EntityProposal]
    source_dispositions: list[DispositionProposal]


# --- Errors and results -----------------------------------------------------------------------


class DesignInvalid(LLMError):
    """`design_invalid`: L2 still broke the rules after every repair. `findings` are the last
    answer's."""

    def __init__(self, findings: Sequence[str], generation: DesignGeneration) -> None:
        self.findings = tuple(findings)
        self.generation = generation
        super().__init__(
            f"design_invalid: L2 silver design failed static validation after {MAX_REPAIRS} "
            "repairs:\n" + "\n".join(f"  - {f}" for f in self.findings)
        )


@dataclass(frozen=True)
class DesignRerun:
    """A scoped re-run: the frozen design, its data-check findings and the entities they
    affect, which are the only ones L2 may change."""

    design_version: int
    design: TargetDesign
    dispositions: tuple[SourceDisposition, ...]
    findings: tuple[str, ...]
    entities: tuple[str, ...]


@dataclass(frozen=True)
class DesignResult:
    design: TargetDesign
    dispositions: tuple[SourceDisposition, ...]
    generation: DesignGeneration


# --- The stage --------------------------------------------------------------------------------


def design_silver(
    client: LLMClient,
    *,
    objective: MigrationObjective,
    profile: SampleProfile,
    fields: Sequence[ContractPath],
    batch_id: str,
    profile_id: str,
    design_version: int,
    rerun: DesignRerun | None = None,
) -> DesignResult:
    """L2 with up to `MAX_REPAIRS` repairs; raises DesignInvalid when none passes."""
    known = known_paths(fields)
    inputs = [batch_id, profile_id, f"objective:v{objective.objective_version:03d}"]
    if rerun is not None:
        inputs.append(f"design:v{rerun.design_version:03d}")
    base = {
        "objective": _objective_block(objective),
        "profile_summary": _escaped(profile.summary()),
        "candidate_keys": _escaped(
            "\n".join(f"{k.row_level}: {k.path}" for k in profile.candidate_keys)
        ),
        "leaves": _escaped("\n".join(f.path for f in fields if f.type not in ("struct", "array"))),
        "pre_transforms": catalogue(PRE_TRANSFORM_OPS),
        "operators": brief_catalogue(),
        "column_types": COLUMN_TYPES,
        "reserved_tables": ", ".join(RESERVED_TABLES),
        "reserved_columns": ", ".join(RESERVED_COLUMNS),
        "max_repairs": MAX_REPAIRS,
        "rerun": _rerun_block(rerun),
    }
    attempts: list[DesignAttempt] = []
    findings: list[str] = []
    previous: str | None = None
    for attempt in range(MAX_REPAIRS + 1):
        variables = base | {
            "attempt": attempt,
            "findings": [_escaped(f) for f in findings],  # they quote the model's own names
            "previous": previous,
        }
        try:
            result = client.call("L2", PROMPT, variables, DesignProposal, inputs)
        except LLMOutputInvalid as exc:
            findings = [f"the answer did not match the output schema: {exc}"]
            attempts.append(DesignAttempt(findings=tuple(findings)))
            progress.repairing("L2", progress.SILVER, attempt, findings, MAX_REPAIRS)
            previous = None
            continue
        design, dispositions, findings = check_proposal(
            result.output, fields, known, design_version, rerun
        )
        attempts.append(
            DesignAttempt(
                cache_key=result.cache_key, source=result.source, findings=tuple(findings)
            )
        )
        if not findings:
            assert design is not None
            generation = DesignGeneration(
                prompt=PROMPT, batch_id=batch_id, profile_id=profile_id, attempts=tuple(attempts)
            )
            return DesignResult(design, dispositions, generation)
        progress.repairing("L2", progress.SILVER, attempt, findings, MAX_REPAIRS)
        previous = _escaped(result.output.model_dump_json(indent=1))
    generation = DesignGeneration(
        prompt=PROMPT, batch_id=batch_id, profile_id=profile_id, attempts=tuple(attempts)
    )
    raise DesignInvalid(findings, generation)


def check_proposal(
    proposal: DesignProposal,
    fields: Sequence[ContractPath],
    known: dict[str, SpecPath],
    design_version: int,
    rerun: DesignRerun | None = None,
) -> tuple[TargetDesign | None, tuple[SourceDisposition, ...], list[str]]:
    """Convert the proposal and run the static validator: the design and its dispositions,
    or every finding L2 must fix."""
    design, dispositions, findings = to_design(proposal, known, design_version)
    if design is None:
        return None, dispositions, findings
    findings = design_findings(design, dispositions, fields)
    if rerun is not None:
        findings += _scope_findings(design, dispositions, rerun)
    return (None if findings else design), dispositions, findings


# --- The converter ----------------------------------------------------------------------------


def to_design(
    proposal: DesignProposal, known: dict[str, SpecPath], design_version: int
) -> tuple[TargetDesign | None, tuple[SourceDisposition, ...], list[str]]:
    """Spec models from the proposal, ids assigned here; findings instead when a part does
    not form a valid spec model."""
    findings: list[str] = []
    entities: list[Entity] = []
    if not proposal.entities:
        findings.append("propose at least one entity")
    for proposed in proposal.entities:
        entity, problems = _entity(proposed, known)
        findings += problems
        if entity is not None:
            entities.append(entity)
    dispositions: list[SourceDisposition] = []
    for proposed in proposal.source_dispositions:
        path, problem = resolve_path(proposed.path, known)
        if problem is not None:
            findings.append(f"disposition {proposed.path!r}: {problem}")
            continue
        if not proposed.reason.strip():
            findings.append(f"disposition {proposed.path}: give a reason")
            continue
        try:
            dispositions.append(
                SourceDisposition(path=path, status=proposed.status, reason=proposed.reason)
            )
        except ValidationError as exc:
            findings.append(f"disposition {proposed.path}: {_messages(exc)}")
    if findings:
        return None, tuple(dispositions), findings
    try:
        design = TargetDesign(design_version=design_version, entities=tuple(entities))
    except ValidationError as exc:
        return None, tuple(dispositions), [_messages(exc)]
    return design, tuple(dispositions), []


def _entity(
    proposed: EntityProposal, known: dict[str, SpecPath]
) -> tuple[Entity | None, list[str]]:
    where = f"entity {proposed.name!r}"
    findings = _name_problems(where, proposed.name)
    row_source: RootRowSource | ExplodeRowSource | None = RootRowSource()
    if proposed.row_source == "explode":
        row_source = None
        if not proposed.explode_path:
            findings.append(f"{where}: an explode entity needs explode_path ending in []")
        else:
            try:
                path = SpecPath.parse(proposed.explode_path)
            except ValueError as exc:
                findings.append(f"{where}: explode_path: {exc}")
            else:
                pre = None
                if proposed.pre_transform is not None:
                    pre, problems = operator_call(proposed.pre_transform)
                    findings += [f"{where}: pre_transform: {p}" for p in problems]
                    if pre is not None and pre.op not in PRE_TRANSFORM_OPS:
                        findings.append(
                            f"{where}: pre_transform must be one of {', '.join(PRE_TRANSFORM_OPS)}"
                        )
                try:
                    row_source = ExplodeRowSource(path=path, pre_transform=pre)
                except ValidationError as exc:
                    findings.append(f"{where}: explode_path: {_messages(exc)}")
    elif proposed.explode_path or proposed.pre_transform:
        findings.append(f"{where}: a root entity takes no explode_path or pre_transform")
    columns: list[Column] = []
    for col in proposed.columns:
        cwhere = f"{where} column {col.name!r}"
        problems = _name_problems(cwhere, col.name)
        hints = []
        for hint in col.source_hints:
            path, problem = resolve_path(hint, known)
            if problem is not None:
                problems.append(f"{cwhere}: hint {hint!r}: {problem}")
            else:
                hints.append(path)
        findings += problems
        if problems:
            continue
        try:
            columns.append(
                Column(
                    name=col.name,
                    type=col.type.strip().lower().replace(" ", ""),
                    nullable=col.nullable,
                    description=col.description,
                    semantic_role=col.semantic_role or None,
                    expected_domain=col.expected_domain or None,
                    domain=_domain(col.domain),
                    source_hints=tuple(hints),
                )
            )
        except ValidationError as exc:
            findings.append(f"{cwhere}: {_messages(exc)}")
    foreign_keys = []
    taken: set[str] = set()
    for fk in proposed.foreign_keys:
        name = base = f"fk_{proposed.name}_{fk.ref_entity}"
        n = 1
        while name in taken:  # `customer_2` and a second `customer` must not meet
            n += 1
            name = f"{base}_{n}"
        taken.add(name)
        try:
            foreign_keys.append(
                ForeignKey(
                    name=name,
                    columns=tuple(fk.columns),
                    ref_entity=fk.ref_entity,
                    ref_columns=tuple(fk.ref_columns),
                )
            )
        except ValidationError as exc:
            findings.append(f"{where} foreign key to {fk.ref_entity!r}: {_messages(exc)}")
    if findings or row_source is None:
        return None, findings
    try:
        entity = Entity(
            name=proposed.name,
            description=proposed.description,
            row_source=row_source,
            grain=proposed.grain,
            primary_key=tuple(proposed.primary_key),
            dedup=Dedup() if proposed.dedup else None,
            foreign_keys=tuple(foreign_keys),
            columns=tuple(columns),
        )
    except ValidationError as exc:
        return None, [f"{where}: {_messages(exc)}"]
    return entity, []


def _name_problems(where: str, name: str) -> list[str]:
    if re.fullmatch(_NAME, name):
        return []
    return [f"{where}: names are snake_case, matching {_NAME}"]


def known_paths(fields: Sequence[ContractPath]) -> dict[str, SpecPath]:
    """Contract paths by their display form with backticks dropped, so a hint written without
    the quoting the profile shows still resolves to the one path it can mean."""
    plain: dict[str, list[SpecPath]] = {}
    for field in fields:
        try:
            path = SpecPath.parse(field.path)
        except ValueError:
            continue
        plain.setdefault(field.path.replace("`", ""), []).append(path)
    return {text: paths[0] for text, paths in plain.items() if len(paths) == 1}


def resolve_path(text: str, known: dict[str, SpecPath]) -> tuple[SpecPath, str | None]:
    """The path `text` names; a root path missing its backticks is looked up among the
    contract's paths. The problem when it is no path at all."""
    text = text.strip()
    try:
        return SpecPath.parse(text), None
    except ValueError as exc:
        found = known.get(text.replace("`", ""))
        if found is not None:
            return found, None
        return SpecPath(("?",)), f"{exc}; write paths as the profile shows them"


def _scope_findings(
    design: TargetDesign, dispositions: Sequence[SourceDisposition], rerun: DesignRerun
) -> list[str]:
    """A scoped re-run may change only the affected entities: the others must come back as
    they were, no entity may be added, and a disposition may change only on a path one of the
    affected entities reads, before or after."""
    before = {e.name: e for e in rerun.design.entities}
    after = {e.name: e for e in design.entities}
    allowed = ", ".join(rerun.entities)
    findings = []
    for name, entity in sorted(before.items()):
        if name in rerun.entities:
            continue
        if after.get(name) != entity:
            findings.append(f"entity {name} is not affected by the findings; return it unchanged")
    for name in sorted(set(after) - set(before)):
        findings.append(f"entity {name} is new, but only {allowed} may change; drop it")
    read = _paths_read(
        [e for e in (*rerun.design.entities, *design.entities) if e.name in rerun.entities]
    )
    old = {d.path.segments: d for d in rerun.dispositions}
    new = {d.path.segments: d for d in dispositions}
    for segments in sorted(set(old) | set(new), key=lambda p: str(SpecPath(p))):
        if old.get(segments) == new.get(segments):
            continue
        if any(r[: len(segments)] == segments or segments[: len(r)] == r for r in read):
            continue
        findings.append(
            f"the disposition of {SpecPath(segments)} changed, but no entity allowed to change "
            "reads it; return it as it was"
        )
    return findings


def _paths_read(entities: Sequence[Entity]) -> set[tuple]:
    """The record-root paths the entities read: their hints and their explodes' arrays."""
    read: set[tuple] = set()
    for entity in entities:
        explode = (
            entity.row_source.path if isinstance(entity.row_source, ExplodeRowSource) else None
        )
        if explode is not None:
            read.add(explode.segments[:-1])
        for column in entity.columns:
            for hint in column.source_hints:
                read.add(from_record_root(hint, explode).segments)
    return read


def _messages(exc: ValidationError) -> str:
    return "; ".join(e["msg"].removeprefix("Value error, ") for e in exc.errors())


# --- Prompt variables -------------------------------------------------------------------------


def _escaped(text: str) -> str:
    """Source values and user text go inside tags in the prompt; escaping `<`, `>` and `&`
    keeps them from closing their tag and passing as instructions."""
    return html.escape(text, quote=False)


def _objective_block(objective: MigrationObjective) -> str:
    lines = [f"Statement: {objective.statement}", "Key questions:"]
    lines += [f"  {q.question_id}: {q.text}" for q in objective.key_questions]
    lines.append("Critical fields:")
    lines += [f"  {f.path}: {f.reason}" for f in objective.critical_fields] or ["  none"]
    if objective.assumptions:
        lines.append("Assumptions:")
        lines += [f"  - {a}" for a in objective.assumptions]
    return _escaped("\n".join(lines))


def to_proposal(design: TargetDesign, dispositions: Sequence[SourceDisposition]) -> DesignProposal:
    """The inverse of `to_design`: a frozen design in the form L2 answers in, so a re-run can
    return the entities it must keep exactly as they were."""
    entities = []
    for entity in design.entities:
        source = entity.row_source
        explode = isinstance(source, ExplodeRowSource)
        pre = source.pre_transform if isinstance(source, ExplodeRowSource) else None
        entities.append(
            EntityProposal(
                name=entity.name,
                description=entity.description,
                row_source="explode" if explode else "root",
                explode_path=str(source.path) if isinstance(source, ExplodeRowSource) else None,
                pre_transform=None
                if pre is None
                else OperatorProposal(
                    op=pre.op,
                    args_json=json.dumps(
                        pre.model_dump(mode="json", exclude={"op"}), sort_keys=True
                    ),
                ),
                grain=entity.grain,
                primary_key=list(entity.primary_key),
                dedup=entity.dedup is not None,
                foreign_keys=[
                    ForeignKeyProposal(
                        columns=list(fk.columns),
                        ref_entity=fk.ref_entity,
                        ref_columns=list(fk.ref_columns),
                    )
                    for fk in entity.foreign_keys
                ],
                columns=[
                    ColumnProposal(
                        name=c.name,
                        type=c.type,
                        nullable=c.nullable,
                        description=c.description,
                        semantic_role=c.semantic_role,
                        expected_domain=c.expected_domain,
                        domain=(
                            None
                            if c.domain is None
                            else DomainProposal.model_validate(c.domain.model_dump())
                        ),
                        source_hints=[str(h) for h in c.source_hints],
                    )
                    for c in entity.columns
                ],
            )
        )
    return DesignProposal(
        entities=entities,
        source_dispositions=[
            DispositionProposal(path=str(d.path), status=d.status, reason=d.reason)
            for d in dispositions
        ],
    )


def _domain(proposed: DomainProposal | None) -> ExpectedDomain | None:
    """The facets L2 declared, or None when it declared none: an empty domain says nothing."""
    if proposed is None:
        return None
    domain = ExpectedDomain.model_validate(proposed.model_dump())
    return domain if domain.facets() else None


def _rerun_block(rerun: DesignRerun | None) -> dict | None:
    if rerun is None:
        return None
    previous = to_proposal(rerun.design, rerun.dispositions)
    return {
        "design_version": rerun.design_version,
        "design": _escaped(previous.model_dump_json(indent=1)),
        "findings": [_escaped(f) for f in rerun.findings],
        "entities": ", ".join(rerun.entities),
    }
