"""L5 semantic verification (T20, ADR-0016, ADR-0018): one call per entity judges each of its
mappings from the column definition, the source profile and executed before-and-after pairs.

The verifier is never shown the proposer's rationale or confidence. It runs on the model
configured for L5 (a different provider by default); that may reduce correlated errors, but
it is a separate semantic pass, not an independent check.

Each mapping is shown its source paths in order, the transform as the generated code applies
it, and the table's grain and row source (an exploded array, through its pre-transform), so
the pairs can be read as they were produced.

The answer must cover each column exactly once. A failed call leaves every mapping of the
entity without a verdict. An answer that names a column that was not asked about is not
trusted for any column (it no longer lines up with the request); a column answered twice
differently, or not at all, or with a verdict its issue contradicts (`agree` with an issue,
`disagree` with none) has no verdict either. Those mappings' verifier signal is then not
assessed, with why: an ambiguous answer never earns agreement points.
"""

from __future__ import annotations

import html
import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict

from dma.llm import PROVIDER_ERRORS, LLMClient, LLMError, LLMOutput
from dma.spec.evidence import SamplePair, Verification
from dma.spec.models import Column, Entity, ExplodeRowSource, Mapping

PROMPT = "verification/v2"


class _Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ColumnVerdict(_Proposal):
    column: str
    verdict: Literal["agree", "uncertain", "disagree"]
    issue: Literal["wrong_source", "wrong_transform", "lossy", "format", "unit", "none"]
    suggestion: str | None
    explanation: str


class EntityVerdicts(LLMOutput):
    verdicts: list[ColumnVerdict]


@dataclass(frozen=True)
class ToVerify:
    mapping: Mapping
    column: Column
    profile: str
    """The profile lines of the mapping's source paths."""
    pairs: tuple[SamplePair, ...]


@dataclass(frozen=True)
class EntityVerification:
    verified: dict[str, Verification]
    """By mapping id."""
    missing: dict[str, str]
    """Mapping ids with no verdict, and why."""


def verify_entity(
    client: LLMClient, *, entity: Entity, items: Sequence[ToVerify], inputs: Sequence[str]
) -> EntityVerification:
    if not items:
        return EntityVerification({}, {})
    variables = {
        "entity": _escaped(entity.name),
        "grain": _escaped(entity.grain or "(not stated)"),
        "row_source": _escaped(row_source_text(entity)),
        "mappings": [
            {
                "column": _escaped(item.column.name),
                "definition": _escaped(definition(item.column)),
                "source_paths": _escaped(
                    "\n".join(f"{n}. {p}" for n, p in enumerate(item.mapping.source_paths, 1))
                ),
                "profile": _escaped(item.profile or "(no profile lines)"),
                "transform": _escaped(
                    json.dumps([c.model_dump(mode="json") for c in item.mapping.transform])
                ),
                "pairs": _escaped(pair_lines(item.pairs)),
            }
            for item in items
        ],
    }
    try:
        result = client.call("L5", PROMPT, variables, EntityVerdicts, inputs)
    except (LLMError, *PROVIDER_ERRORS) as exc:
        why = f"the L5 call for {entity.name} failed: {exc}"
        return EntityVerification({}, {item.mapping.mapping_id: why for item in items})
    asked = {item.column.name for item in items}
    answers: dict[str, list[ColumnVerdict]] = {}
    for verdict in result.output.verdicts:
        answers.setdefault(verdict.column, []).append(verdict)
    unknown = sorted(set(answers) - asked)
    if unknown:
        why = (
            f"L5 answered for columns it was not asked about ({', '.join(unknown)}), so its "
            "answer for this table is not trusted"
        )
        return EntityVerification({}, {item.mapping.mapping_id: why for item in items})
    verified, missing = {}, {}
    for item in items:
        given = answers.get(item.column.name, [])
        distinct = list(dict.fromkeys(given))
        if not distinct:
            missing[item.mapping.mapping_id] = "L5 gave no verdict for this column"
            continue
        if len(distinct) > 1:
            missing[item.mapping.mapping_id] = (
                f"L5 gave {len(distinct)} different verdicts for this column: "
                + ", ".join(sorted({v.verdict for v in distinct}))
            )
            continue
        (answer,) = distinct
        contradiction = _contradiction(answer)
        if contradiction is not None:
            missing[item.mapping.mapping_id] = f"L5's verdict contradicts itself: {contradiction}"
            continue
        verified[item.mapping.mapping_id] = Verification(
            verdict=answer.verdict,
            issue=None if answer.issue == "none" else answer.issue,
            suggestion=(answer.suggestion or "").strip() or None,
            explanation=answer.explanation.strip(),
            cache_key=result.cache_key,
        )
    return EntityVerification(verified, missing)


def _contradiction(answer: ColumnVerdict) -> str | None:
    if answer.verdict == "agree" and answer.issue != "none":
        return f"agree with issue {answer.issue}"
    if answer.verdict == "disagree" and answer.issue == "none":
        return "disagree with no issue"
    return None


def row_source_text(entity: Entity) -> str:
    source = entity.row_source
    if not isinstance(source, ExplodeRowSource):
        return "each source record (root rows)"
    array = str(source.path)
    if source.pre_transform is None:
        return f"each element of the array {array} (exploded; `@elem` is the element)"
    call = json.dumps(source.pre_transform.model_dump(mode="json"), sort_keys=True)
    return (
        f"each element of {array}, read through the pre-transform {call} (exploded; `@elem` "
        "is the element)"
    )


def definition(column: Column) -> str:
    parts = [f"{column.name}: {column.type}", "nullable" if column.nullable else "not null"]
    if column.semantic_role:
        parts.append(f"role {column.semantic_role}")
    if column.expected_domain:
        parts.append(f"domain {column.expected_domain}")
    if column.domain is not None and column.domain.facets():
        facets = column.domain.model_dump(exclude_none=True)
        parts.append("facets " + json.dumps(facets, sort_keys=True))
    text = "; ".join(parts)
    return f"{text} -- {column.description}" if column.description else text


def pair_lines(pairs: Sequence[SamplePair]) -> str:
    if not pairs:
        return "(no rows in the sample)"
    return "\n".join(
        f"{json.dumps(list(p.input), ensure_ascii=False)} -> "
        f"{json.dumps(p.output, ensure_ascii=False)}  [{p.kind}] x {p.count}"
        for p in pairs
    )


def _escaped(text: str) -> str:
    return html.escape(text, quote=False)
