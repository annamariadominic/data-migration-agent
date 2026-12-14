"""L1 objective framing (T15): the user's objective text, or none, plus the profile summary,
become proposals the user confirms (ADR-0017).

With text, L1 structures it into one proposal. Without text, it proposes exactly three
candidates and the user picks one. Every proposal is checked in code; an answer that fails
to parse or breaks a rule goes back to L1 with the findings, at most `MAX_REPAIRS` times.
"""

from __future__ import annotations

import html
from collections.abc import Iterable, Sequence

from pydantic import BaseModel, ConfigDict, ValidationError

from dma import progress
from dma.llm import LLMClient, LLMError, LLMOutput, LLMOutputInvalid, LLMResult
from dma.spec.objective import MAX_KEY_QUESTIONS, CriticalField, Framing, ObjectiveDraft
from dma.spec.paths import SpecPath

MAX_REPAIRS = 2
MIN_KEY_QUESTIONS = 3
CANDIDATES = 3
FRAME_PROMPT = "objective/v1"
CANDIDATES_PROMPT = "objective_candidates/v1"


class ProposedField(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    reason: str


class ObjectiveProposal(LLMOutput):
    statement: str
    use_cases: list[str]
    key_questions: list[str]
    critical_fields: list[ProposedField]
    assumptions: list[str]


class ObjectiveCandidates(LLMOutput):
    candidates: list[ObjectiveProposal]


class ObjectiveFramingFailed(LLMError):
    """L1 kept breaking the rules after every repair; the message lists the last findings."""


def frame_objective(
    client: LLMClient,
    *,
    profile_summary: str,
    known_paths: Iterable[str],
    objective_text: str | None,
    batch_id: str,
    profile_id: str,
) -> tuple[ObjectiveDraft, ...]:
    """One draft for objective text; three inferred candidates when the text is blank."""
    text = (objective_text or "").strip() or None
    paths = {str(SpecPath.parse(p)) for p in known_paths}
    prompt, output_model = (
        (FRAME_PROMPT, ObjectiveProposal) if text else (CANDIDATES_PROMPT, ObjectiveCandidates)
    )
    findings: list[str] = []
    for attempt in range(MAX_REPAIRS + 1):
        variables = {
            "profile_summary": _escaped(profile_summary),
            "objective_text": _escaped(text) if text else None,
            "findings": findings,
            "attempt": attempt,
            "max_repairs": MAX_REPAIRS,
            "candidates": CANDIDATES,
            "min_questions": MIN_KEY_QUESTIONS,
            "max_questions": MAX_KEY_QUESTIONS,
        }
        try:
            result: LLMResult = client.call(
                "L1", prompt, variables, output_model, [batch_id, profile_id]
            )
        except LLMOutputInvalid as exc:
            findings = [f"the answer did not match the output schema: {exc}"]
            progress.repairing("L1", progress.OBJECTIVE, attempt, findings, MAX_REPAIRS)
            continue
        proposals = (
            [result.output]
            if isinstance(result.output, ObjectiveProposal)
            else result.output.candidates
        )
        findings = check_proposals(proposals, paths, inferred=text is None)
        if not findings:
            framing = Framing(
                source=result.source,
                prompt=prompt,
                cache_key=result.cache_key,
                batch_id=batch_id,
                profile_id=profile_id,
                repairs=attempt,
            )
            return tuple(_draft(p, text, framing, paths) for p in proposals)
        progress.repairing("L1", progress.OBJECTIVE, attempt, findings, MAX_REPAIRS)
    raise ObjectiveFramingFailed(
        f"L1 objective framing failed after {MAX_REPAIRS} repairs:\n"
        + "\n".join(f"  - {f}" for f in findings)
    )


def _escaped(text: str) -> str:
    """Source values and user text go inside tags in the prompt; escaping `<`, `>` and `&`
    keeps them from closing their tag and passing as instructions."""
    return html.escape(text, quote=False)


def check_proposals(
    proposals: Sequence[ObjectiveProposal], known_paths: set[str], *, inferred: bool
) -> list[str]:
    """Every rule the proposals break, as findings L1 can act on."""
    if not inferred:
        return _check(proposals[0], known_paths, inferred=False)
    findings = []
    if len(proposals) != CANDIDATES:
        findings.append(f"propose exactly {CANDIDATES} candidates, not {len(proposals)}")
    statements = [p.statement.strip().lower() for p in proposals]
    if len(set(statements)) != len(statements):
        findings.append("candidates must have different statements")
    for n, proposal in enumerate(proposals, start=1):
        findings += [f"candidate {n}: {f}" for f in _check(proposal, known_paths, inferred=True)]
    return findings


def _check(proposal: ObjectiveProposal, known_paths: set[str], *, inferred: bool) -> list[str]:
    findings = []
    if not proposal.statement.strip():
        findings.append("the statement is empty")
    questions = [q.strip() for q in proposal.key_questions]
    if not MIN_KEY_QUESTIONS <= len(questions) <= MAX_KEY_QUESTIONS:
        findings.append(
            f"give {MIN_KEY_QUESTIONS} to {MAX_KEY_QUESTIONS} key questions, not {len(questions)}"
        )
    if any(not q for q in questions):
        findings.append("a key question is empty")
    if len({" ".join(q.lower().split()) for q in questions}) != len(questions):
        findings.append("key questions repeat")
    seen: set[str] = set()
    for field in proposal.critical_fields:
        path = _known(field.path, known_paths)
        if path is None:
            findings.append(f"critical field {field.path!r} is not a path of the source")
        elif path in seen:
            findings.append(f"critical field {path!r} is listed twice")
        else:
            seen.add(path)
        if not field.reason.strip():
            findings.append(f"critical field {field.path!r} has no reason")
    if inferred and not any(a.strip() for a in proposal.assumptions):
        findings.append("state at least one assumption")
    return findings


def _known(path: str, known_paths: set[str]) -> str | None:
    """The path in display form when it is a source path; the model may omit backticks."""
    for text in (path, f"`{path}`"):
        try:
            display = str(SpecPath.parse(text))
        except ValueError:
            continue
        if display in known_paths:
            return display
    return None


def _draft(
    proposal: ObjectiveProposal, text: str | None, framing: Framing, known_paths: set[str]
) -> ObjectiveDraft:
    try:
        return ObjectiveDraft(
            statement=proposal.statement,
            inferred=text is None,
            objective_text=text,
            use_cases=tuple(u for u in proposal.use_cases if u.strip()),
            key_questions=tuple(q.strip() for q in proposal.key_questions),
            critical_fields=tuple(
                CriticalField(path=SpecPath.parse(path), reason=f.reason)
                for f in proposal.critical_fields
                if (path := _known(f.path, known_paths)) is not None
            ),
            assumptions=tuple(a for a in proposal.assumptions if a.strip()),
            framing=framing,
        )
    except ValidationError as exc:  # check_proposals should have caught it
        raise ObjectiveFramingFailed(f"L1 proposal does not form an objective: {exc}") from exc
