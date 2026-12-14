"""L3 gold design (T19, ADR-0020, contract F): one to three gold tables over a ready silver
design, each answering at least one confirmed question.

L3 answers with proposal models (plain strings, filter values as JSON); a deterministic
converter turns each table into a `GoldTable`, taking the join's `relationship_ref` from the
foreign key the source declares to the dimension. Each table then goes through the gold
validator (`dma.spec.gold_checks`) with the confirmed questions and the entities whose primary
key was unique on the validation sample. Findings go back to L3 with its previous answer, at
most `MAX_REPAIRS` times; a table still failing after that is rejected, and silver goes on
without it. Every confirmed question no kept table cites is unanswered.
"""

from __future__ import annotations

import html
import json
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from dma import progress
from dma.agent.mapping import entity_block
from dma.llm import LLMClient, LLMOutput, LLMOutputInvalid
from dma.spec.design import DesignAttempt, GoldGeneration
from dma.spec.design_checks import RESERVED_TABLES
from dma.spec.gold import GoldTable, RejectedGold, UnansweredQuestion
from dma.spec.gold_checks import gold_findings, gold_name_findings
from dma.spec.models import Entity
from dma.spec.objective import MigrationObjective

MAX_REPAIRS = 2
MAX_TABLES = 3
PROMPT = "gold/v1"


# --- Proposal models (LLM-facing; separate from the spec models, ADR-0016) -------------------


class _Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class JoinPairProposal(_Proposal):
    source_column: str
    dimension_column: str


class JoinProposal(_Proposal):
    to: str
    on: list[JoinPairProposal]


class FilterProposal(_Proposal):
    column: str
    op: Literal["eq", "ne", "lt", "le", "gt", "ge", "in", "is_null", "is_not_null"]
    value_json: str


class GroupByProposal(_Proposal):
    column: str
    as_: str | None


class MeasureProposal(_Proposal):
    name: str
    agg: Literal["count", "sum", "avg", "count_distinct", "min", "max"]
    column: str | None


class GoldTableProposal(_Proposal):
    name: str
    description: str
    serves_questions: list[str]
    source: str
    join: JoinProposal | None
    filters: list[FilterProposal]
    group_by: list[GroupByProposal]
    measures: list[MeasureProposal]


class UnansweredProposal(_Proposal):
    question_id: str
    reason: str


class GoldProposal(LLMOutput):
    tables: list[GoldTableProposal]
    unanswered_questions: list[UnansweredProposal]


# --- Results ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class GoldResult:
    gold: tuple[GoldTable, ...]
    rejected: tuple[RejectedGold, ...]
    unanswered: tuple[UnansweredQuestion, ...]
    generation: GoldGeneration


@dataclass(frozen=True)
class _Checked:
    """One proposed table: the spec table when it converted, and what is wrong with it."""

    proposal: GoldTableProposal
    table: GoldTable | None
    findings: tuple[str, ...]

    @property
    def name(self) -> str:
        return self.proposal.name

    def rejected(self) -> RejectedGold:
        """The record kept of it when it is rejected: the table when it converted, else the
        proposal as L3 wrote it."""
        if self.table is not None:
            return RejectedGold(table=self.table, findings=self.findings)
        return RejectedGold(proposal=self.proposal.model_dump(mode="json"), findings=self.findings)


# --- The stage --------------------------------------------------------------------------------


def design_gold(
    client: LLMClient,
    *,
    objective: MigrationObjective,
    entities: Sequence[Entity],
    unique_on_sample: Collection[str],
    inputs: Sequence[str],
) -> GoldResult:
    """L3 with up to `MAX_REPAIRS` repairs; tables still invalid after them are rejected.

    The tables come from the last answer that matched the output schema: each one valid on
    its own and not sharing a name keeps its place, every other proposal of that answer is
    rejected with its findings, converted or not."""
    questions = set(objective.key_question_ids)
    base = {
        "objective": _escaped(_objective_block(objective)),
        "entities": _escaped("\n\n".join(entity_block(e) for e in entities)),
        "max_repairs": MAX_REPAIRS,
        "not_joinable": ", ".join(e.name for e in entities if e.name not in unique_on_sample),
        "reserved_tables": ", ".join(RESERVED_TABLES),
    }
    attempts: list[DesignAttempt] = []
    findings: list[str] = []
    previous: str | None = None
    answer: GoldProposal | None = None
    checked: list[_Checked] = []
    for attempt in range(MAX_REPAIRS + 1):
        variables = base | {
            "attempt": attempt,
            "findings": [_escaped(f) for f in findings],  # they quote the model's own text
            "previous": previous,
        }
        try:
            result = client.call("L3", PROMPT, variables, GoldProposal, inputs)
        except LLMOutputInvalid as exc:
            findings = [f"the answer did not match the output schema: {exc}"]
            attempts.append(DesignAttempt(findings=tuple(findings)))
            progress.repairing("L3", progress.GOLD, attempt, findings, MAX_REPAIRS)
            previous = None
            continue
        answer = result.output
        checked = check_answer(answer, entities, questions, unique_on_sample)
        findings = answer_findings(answer, checked)
        attempts.append(
            DesignAttempt(
                cache_key=result.cache_key, source=result.source, findings=tuple(findings)
            )
        )
        if not findings:
            break
        progress.repairing("L3", progress.GOLD, attempt, findings, MAX_REPAIRS)
        previous = _escaped(answer.model_dump_json(indent=1))
    kept = tuple(c.table for c in checked if not c.findings and c.table is not None)
    rejected = tuple(c.rejected() for c in checked if c.findings or c.table is None)
    return GoldResult(
        gold=kept,
        rejected=rejected,
        unanswered=unanswered(objective, kept, rejected, answer),
        generation=GoldGeneration(prompt=PROMPT, attempts=tuple(attempts)),
    )


def check_answer(
    answer: GoldProposal,
    entities: Sequence[Entity],
    questions: Collection[str],
    unique_on_sample: Collection[str],
) -> list[_Checked]:
    """Each proposed table converted and validated, in the answer's order; past the third,
    tables are refused. Tables whose names collide once normalised are each refused, so
    neither can overwrite the other."""
    collisions = gold_name_findings([t.name for t in answer.tables[:MAX_TABLES]])
    checked = []
    for n, proposal in enumerate(answer.tables):
        where = f"gold table {proposal.name}"
        if n >= MAX_TABLES:
            checked.append(_Checked(proposal, None, (f"{where}: at most three",)))
            continue
        table, problems = to_table(proposal, entities)
        if table is not None:
            problems += gold_findings(
                table, entities, questions=questions, unique_on_sample=unique_on_sample
            )
        problems += collisions.get(proposal.name, [])
        checked.append(_Checked(proposal, table, tuple(f"{where}: {p}" for p in problems)))
    return checked


def answer_findings(answer: GoldProposal, checked: Sequence[_Checked]) -> list[str]:
    findings = [f for c in checked for f in c.findings]
    if not answer.tables:
        findings.append("propose at least one gold table that answers a key question")
    return findings


def to_table(
    proposal: GoldTableProposal, entities: Sequence[Entity]
) -> tuple[GoldTable | None, list[str]]:
    """The spec table for a proposal, or None with why it does not convert."""
    problems: list[str] = []
    filters = []
    for flt in proposal.filters:
        try:
            value = json.loads(flt.value_json) if flt.value_json.strip() else None
        except json.JSONDecodeError:
            problems.append(f"filter on {flt.column}: value_json {flt.value_json!r} is not JSON")
            continue
        filters.append({"column": flt.column, "op": flt.op, "value": value})
    join = None
    if proposal.join is not None:
        on = [(p.source_column, p.dimension_column) for p in proposal.join.on]
        join = {
            "to": proposal.join.to,
            "on": on,
            "relationship_ref": _relationship(proposal.source, proposal.join.to, on, entities),
        }
    data = {
        "name": proposal.name,
        "description": proposal.description,
        "serves_questions": proposal.serves_questions,
        "source": proposal.source,
        "join": join,
        "filters": filters,
        "group_by": [{"column": g.column, "as": g.as_} for g in proposal.group_by],
        "measures": [m.model_dump() for m in proposal.measures],
    }
    try:
        table = GoldTable.model_validate(data)
    except ValidationError as exc:
        problems += [
            f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" if e["loc"] else e["msg"]
            for e in exc.errors(include_url=False)
        ]
        return None, problems
    return (None, problems) if problems else (table, [])


def _relationship(
    source: str, to: str, on: Sequence[tuple[str, str]], entities: Sequence[Entity]
) -> str:
    """`source.fk` for the source's foreign key to `to`, the one whose columns match `on` when
    there are several; `source.` (no key, which the validator refuses) when there is none."""
    fact = next((e for e in entities if e.name == source), None)
    keys = [fk for fk in (fact.foreign_keys if fact else ()) if fk.ref_entity == to]
    pairs = set(on)
    match = next(
        (fk for fk in keys if set(zip(fk.columns, fk.ref_columns, strict=True)) == pairs), None
    )
    chosen = match or (keys[0] if keys else None)
    return f"{source}.{chosen.name}" if chosen else f"{source}."


def unanswered(
    objective: MigrationObjective,
    kept: Sequence[GoldTable],
    rejected: Sequence[RejectedGold],
    answer: GoldProposal | None,
) -> tuple[UnansweredQuestion, ...]:
    """Every confirmed question no kept table cites, with L3's reason or why its table went."""
    served = {q for t in kept for q in t.serves_questions}
    said = {u.question_id: u.reason for u in (answer.unanswered_questions if answer else ())}
    by_rejected: dict[str, str] = {}
    for r in rejected:
        for q in r.serves_questions:
            by_rejected.setdefault(q, r.name)
    out = []
    for q in objective.key_question_ids:
        if q in served:
            continue
        if q in by_rejected:
            reason = f"its gold table {by_rejected[q]} was rejected"
        elif said.get(q, "").strip():
            reason = said[q].strip()
        elif rejected:
            reason = "no valid gold table answers it"
        else:
            reason = "no gold table answers it"
        out.append(UnansweredQuestion(question_id=q, reason=reason))
    return tuple(out)


def _objective_block(objective: MigrationObjective) -> str:
    lines = [f"Statement: {objective.statement}", "Key questions:"]
    lines += [f"  {q.question_id}: {q.text}" for q in objective.key_questions]
    if objective.use_cases:
        lines.append("Use cases:")
        lines += [f"  - {u}" for u in objective.use_cases]
    if objective.assumptions:
        lines.append("Assumptions:")
        lines += [f"  - {a}" for a in objective.assumptions]
    return "\n".join(lines)


def _escaped(text: str) -> str:
    return html.escape(text, quote=False)
