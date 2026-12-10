"""L5 semantic verification (T20, ADR-0016, ADR-0018): one call per entity judges each of its
mappings from the column definition, the source profile and executed before-and-after pairs.

The verifier is never shown the proposer's rationale or confidence. It runs on the model
configured for L5 (a different provider by default); that may reduce correlated errors, but
it is a separate semantic pass, not an independent check.

A failed call leaves every mapping of the entity without a verdict, and a mapping the answer
skips has none either: the verifier signal is then not assessed, with why.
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
from dma.spec.models import Column, Mapping

PROMPT = "verification/v1"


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
    client: LLMClient, *, entity: str, items: Sequence[ToVerify], inputs: Sequence[str]
) -> EntityVerification:
    if not items:
        return EntityVerification({}, {})
    variables = {
        "entity": _escaped(entity),
        "mappings": [
            {
                "column": _escaped(item.column.name),
                "definition": _escaped(definition(item.column)),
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
        why = f"the L5 call for {entity} failed: {exc}"
        return EntityVerification({}, {item.mapping.mapping_id: why for item in items})
    answers: dict[str, ColumnVerdict] = {}
    for verdict in result.output.verdicts:
        answers.setdefault(verdict.column, verdict)
    verified, missing = {}, {}
    for item in items:
        answer = answers.get(item.column.name)
        if answer is None:
            missing[item.mapping.mapping_id] = "L5 gave no verdict for this column"
            continue
        verified[item.mapping.mapping_id] = Verification(
            verdict=answer.verdict,
            issue=None if answer.issue == "none" else answer.issue,
            suggestion=(answer.suggestion or "").strip() or None,
            explanation=answer.explanation.strip(),
            cache_key=result.cache_key,
            source=result.source,
        )
    return EntityVerification(verified, missing)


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
