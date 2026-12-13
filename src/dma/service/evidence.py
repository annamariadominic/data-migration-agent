"""Evidence for each mapping from sample execution and the L5 verifier (T20, ADR-0018).

Pure functions turn what the mapping `sample_execute` measured into the five signals, each
`{state, level, points, detail}` with points from `scoring.points`; every threshold is a
`scoring` constant in `dma.yaml`, labelled a starting prior:

- **transform**: success = 1 - failed / non-null inputs; `strong` at `transform_strong_min`,
  `partial` at `transform_partial_min`, else `poor`. Not assessed when sample execution did
  not run, or no row had an input.
- **signature**: each declared facet of the column's domain is the share of non-null outputs
  that fit it; `consistent` when every facet reaches `signature_consistent_min`,
  `contradicts` when any is below `signature_contradicts_below`, else `partly`. Not assessed
  without a domain or below `signature_min_outputs` outputs.
- **competitors**: the search space (`SEARCH_OPERATORS`) is every contract leaf the entity's
  rows can read, through each registry conversion to the column type that needs no invented
  argument, plus L4's alternatives that spec validity accepts. Every candidate in it runs in
  the same Spark job and is scored on the column's facets there (Spark's own types and Java
  regex): nothing is dropped on profile top values, which say nothing about the rest of a
  distribution. A candidate is plausible when it is value-consistent (as above, on enough
  outputs) and its name tokens overlap the column's, or L4 listed it as an alternative, or the
  chosen path's own name does not overlap the column's (an opaque name earns no free pass).
  None plausible is `none`, one source `one`, more `several`. Not assessed, with every
  executed candidate kept, when the search cannot be complete: no domain, an exploded
  element whose fields come from a pre-transform, more than `competitor_search_max` to run, a
  candidate that could not be executed, a candidate tied to the column with too few outputs to
  judge, or more than `competitor_cap` value-consistent ones.
- **proposer**: L4's coarse confidence; not assessed when it gave none.
- **verifier**: the L5 verdict; not assessed when the call failed or skipped the mapping.

The verifier sees at most `l5_pairs_per_mapping` seeded before-and-after pairs per mapping:
up to `l5_max_failure_pairs` failed values, up to `l5_max_edge_pairs` edge-case values, the
rest from a draw weighted by count over every value group of the sample (bounded and
deterministic for the seed; rare values can be drawn); never the proposer's rationale.
"""

from __future__ import annotations

import json
import os
import random
import re
import signal
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from dma.config import Scoring
from dma.profile.models import SampleProfile
from dma.spec.contract import ContractPath, ContractTypes
from dma.spec.evidence import (
    Candidate,
    Evidence,
    Representation,
    SamplePair,
    SampleStats,
    Signal,
    Signals,
    SignalState,
    Verification,
    check_shares,
)
from dma.spec.models import Column, Entity, ExplodeRowSource, Mapping, MigrationSpec
from dma.spec.operators import (
    Cast,
    OperatorCall,
    ParseEmbedded,
    ParseTimestamp,
    SplitToArray,
    ToBoolean,
    chain_type,
)
from dma.spec.paths import ELEMENT, EXPLODED, SpecPath, from_record_root

DEFAULT_TIMESTAMP_FORMATS = ("yyyy-MM-dd'T'HH:mm:ss", "yyyy-MM-dd HH:mm:ss", "yyyy-MM-dd")
"""Formats a timestamp candidate is read with when the chosen mapping names none."""
_PROPOSER_STATES: dict[str, SignalState] = {
    "high": "positive",
    "medium": "partial",
    "low": "negative",
}
_VERIFIER_STATES: dict[str, SignalState] = {
    "agree": "positive",
    "uncertain": "partial",
    "disagree": "negative",
}
_GENERIC_TOKENS = frozenset(
    "a an and as at by for from id in is it its of on or the this to with value".split()
)


def _pct(share: float) -> str:
    text = f"{share * 100:.1f}".rstrip("0").rstrip(".")
    return f"{text}%"


def _missing(detail: str) -> Signal:
    return Signal(state="not_assessed", points=0, detail=detail)


# --- transform ------------------------------------------------------------------------------


def transform_signal(stats: SampleStats | None, scoring: Scoring, why: str = "") -> Signal:
    if stats is None:
        return _missing(f"sample execution did not run: {why}" if why else "not executed")
    if stats.non_null_inputs == 0:
        return _missing("no non-null input in the validation sample")
    success = 1 - stats.failed / stats.non_null_inputs
    points = scoring.points.transform
    if success >= scoring.transform_strong_min:
        state, level, earned = "positive", "strong", points.strong
    elif success >= scoring.transform_partial_min:
        state, level, earned = "partial", "partial", points.partial
    else:
        state, level, earned = "negative", "poor", points.poor
    introduced = stats.nulls_introduced / stats.non_null_inputs
    detail = (
        f"{_pct(success)} of {stats.non_null_inputs:,} non-null inputs transformed "
        f"({stats.failed:,} failed); {_pct(introduced)} nulls introduced"
    )
    return Signal(state=state, level=level, points=earned, detail=detail)


# --- value signature ------------------------------------------------------------------------


def signature_signal(
    column: Column, facets: dict[str, float], outputs: int, scoring: Scoring
) -> Signal:
    declared = column.domain.facets() if column.domain is not None else ()
    if not declared:
        return _missing("the design declared no expected domain for this column")
    if outputs < scoring.signature_min_outputs:
        return _missing(
            f"{outputs} non-null outputs, fewer than the {scoring.signature_min_outputs} "
            "a value signature needs"
        )
    scored = {f: facets.get(f, 0.0) for f in declared}
    shown = ", ".join(f"{f} {_pct(s)}" for f, s in scored.items())
    points = scoring.points.signature
    low = [f for f, s in scored.items() if s < scoring.signature_contradicts_below]
    if low:
        return Signal(
            state="negative",
            level="contradicts",
            points=points.contradicts,
            detail=f"{', '.join(low)} contradicts the domain on {outputs:,} outputs ({shown})",
        )
    if all(s >= scoring.signature_consistent_min for s in scored.values()):
        state, level, earned = "positive", "consistent", points.consistent
    else:
        state, level, earned = "partial", "partly", points.partly
    return Signal(state=state, level=level, points=earned, detail=f"{outputs:,} outputs: {shown}")


def consistent(facets: dict[str, float], declared: Sequence[str], outputs: int, s: Scoring) -> bool:
    """Whether outputs scored `facets` fit every declared facet, on enough outputs."""
    return (
        bool(declared)
        and outputs >= s.signature_min_outputs
        and all(facets.get(f, 0.0) >= s.signature_consistent_min for f in declared)
    )


# --- proposer and verifier ------------------------------------------------------------------


def proposer_signal(confidence: str | None, scoring: Scoring) -> Signal:
    points = scoring.points.proposer
    if confidence is None:
        return _missing("L4 gave no confidence")
    state = _PROPOSER_STATES[confidence]
    return Signal(
        state=state,
        level=confidence,
        points=getattr(points, confidence),
        detail=f"L4 rated its mapping {confidence}",
    )


def verifier_signal(verification: Verification | None, scoring: Scoring, why: str = "") -> Signal:
    if verification is None:
        return _missing(f"no L5 verdict: {why}" if why else "no L5 verdict")
    verdict = verification.verdict
    state = _VERIFIER_STATES[verdict]
    detail = f"L5 {verdict}s" if verdict != "uncertain" else "L5 is uncertain"
    if verification.issue:
        detail += f" ({verification.issue})"
    if verification.explanation:
        detail += f": {verification.explanation}"
    return Signal(
        state=state, level=verdict, points=getattr(scoring.points.verifier, verdict), detail=detail
    )


# --- competing candidates -------------------------------------------------------------------


def tokens(text: str) -> set[str]:
    """Lower-case word tokens of a name or description: camelCase and every non-alphanumeric
    split, generic words (`id`, `the`, `of`, ...) and single letters dropped."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    words = re.split(r"[^A-Za-z0-9]+", spaced)
    return {w.lower() for w in words if len(w) > 1 and w.lower() not in _GENERIC_TOKENS}


def _path_tokens(path: SpecPath) -> set[str]:
    return set().union(*(tokens(str(s)) for s in path.segments if isinstance(s, str)), set())


def _column_tokens(entity: Entity, column: Column) -> set[str]:
    """The column's name and description tokens, less its entity's name tokens: those are
    shared by every column of the entity (and its key), so they tell no column apart."""
    return (tokens(column.name) | tokens(column.description)) - tokens(entity.name)


def entity_and_column(spec: MigrationSpec, mapping: Mapping) -> tuple[Entity, Column]:
    entity_name, column_name = mapping.target.split(".")
    entity = next(e for e in spec.design.entities if e.name == entity_name)
    return entity, next(c for c in entity.columns if c.name == column_name)


def _readable_leaves(
    entity: Entity, fields: Sequence[ContractPath]
) -> list[tuple[SpecPath, SpecPath]]:
    """(path as a mapping reads it, path from the record root) for every contract leaf the
    entity's rows can read: root leaves outside arrays, and for an array exploded as it is,
    the element and its fields as `@elem` paths."""
    source = entity.row_source
    explode = source.path if isinstance(source, ExplodeRowSource) else None
    under = (
        explode is not None and isinstance(source, ExplodeRowSource) and not source.pre_transform
    )
    out = []
    for field in fields:
        if field.type in ("struct", "array") or getattr(field, "all_null", False):
            continue
        try:
            path = SpecPath.parse(field.path)
        except ValueError:
            continue
        if ELEMENT not in path.segments:
            out.append((path, path))
        elif (
            under
            and explode is not None
            and path.segments[: len(explode.segments)] == (explode.segments)
        ):
            rest = path.segments[len(explode.segments) :]
            if ELEMENT not in rest:
                out.append((SpecPath((EXPLODED, *rest)), path))
    return out


SEARCH_OPERATORS = ("identity", "cast", "to_boolean", "parse_timestamp", "split_to_array")
"""The candidate search space: every contract leaf the entity's rows can read, through each
registry conversion to the column type that needs no invented argument. A cast takes the
column type; `to_boolean` its default vocabulary; `parse_timestamp` the chosen mapping's
formats, else `DEFAULT_TIMESTAMP_FORMATS`; `split_to_array` the chosen delimiter, else `,`.
Operators whose arguments would have to be made up (`null_if`, `get_field`, `map_values`,
`regex_extract`, `parse_embedded`), cleaning that keeps the same values (`trim`) and
multi-input operators are outside it. L4's alternatives that spec validity accepts are run
too, with their own chains."""
OUTSIDE_SEARCH = "null_if, get_field, map_values, regex_extract, parse_embedded"


def conversions(kind: str, target: str, chosen: Sequence[OperatorCall]) -> list[list[OperatorCall]]:
    """Every chain of at most one search operator that turns a `kind` value into `target`,
    each a separate candidate (a cast and `to_boolean` read the same strings differently)."""
    options: list[list[OperatorCall]] = [[]]
    if kind != target:
        options.append([Cast(op="cast", to=target)])
    if target == "boolean":
        options.append([ToBoolean(op="to_boolean")])
    if target == "timestamp":
        formats = next((c.formats for c in chosen if isinstance(c, ParseTimestamp)), None)
        options.append(
            [ParseTimestamp(op="parse_timestamp", formats=formats or DEFAULT_TIMESTAMP_FORMATS)]
        )
    if target == "array<string>":
        delimiter = next((c.delimiter for c in chosen if isinstance(c, SplitToArray)), ",")
        options.append([SplitToArray(op="split_to_array", delimiter=delimiter)])
    found = []
    for calls in options:
        output, findings = chain_type(kind, calls)
        if output == target and not findings:
            found.append(calls)
    return found


def _calls(calls: Sequence[OperatorCall]) -> list[dict[str, Any]]:
    return [c.model_dump(mode="json") for c in calls]


def candidates(
    spec: MigrationSpec,
    mapping: Mapping,
    fields: Sequence[ContractPath],
    scoring: Scoring,
) -> tuple[list[dict[str, Any]], str | None]:
    """The competing candidates to execute (`{"source_paths", "transform", "origin"}`), or
    why the search cannot be complete: no domain to judge by, an exploded element whose
    fields the contract does not describe, or more than `competitor_search_max` to run."""
    entity, column = entity_and_column(spec, mapping)
    if column.domain is None or not column.domain.facets():
        return [], "the design declared no expected domain to judge candidates by"
    source = entity.row_source
    if isinstance(source, ExplodeRowSource) and source.pre_transform is not None:
        return [], (
            f"{entity.name}'s rows come from a pre-transform the contract does not describe, "
            "so the search cannot cover their fields"
        )
    types = ContractTypes(fields)
    chosen = (tuple(mapping.source_paths), tuple(mapping.transform))
    found: list[dict[str, Any]] = []
    for path, _ in _readable_leaves(entity, fields):
        kind, problem = types.path_type(path, entity)
        if problem is not None or kind is None:
            continue
        for calls in conversions(kind, column.type, mapping.transform):
            if ((path,), tuple(calls)) == chosen:
                continue
            found.append(
                {"source_paths": [str(path)], "transform": _calls(calls), "origin": "search"}
            )
    for alt in mapping.alternatives:
        if not alt.source_paths or (tuple(alt.source_paths), tuple(alt.transform)) == chosen:
            continue
        kinds = [types.path_type(p, entity) for p in alt.source_paths]
        if any(problem is not None or kind is None for kind, problem in kinds):
            continue
        output, findings = chain_type([k for k, _ in kinds if k is not None], alt.transform)
        if output != column.type or findings:
            continue
        found.append(
            {
                "source_paths": [str(p) for p in alt.source_paths],
                "transform": _calls(alt.transform),
                "origin": "alternative",
            }
        )
    if len(found) > scoring.competitor_search_max:
        return [], (
            f"{len(found)} candidates to run, more than competitor_search_max "
            f"({scoring.competitor_search_max})"
        )
    return found, None


def _candidate(m: dict[str, Any]) -> Candidate:
    """One executed (or failed) candidate as the evidence keeps it, before it is judged."""
    paths = tuple(SpecPath.parse(p) for p in m["source_paths"])
    transform = tuple(m.get("transform", ()))
    origin = m.get("origin", "search")
    if "error" in m:
        return Candidate(
            source_paths=paths, transform=transform, origin=origin, error=m["error"],
            why=f"not executed: {m['error']}",
        )  # fmt: skip
    try:
        return Candidate(
            source_paths=paths, transform=transform, origin=origin, outputs=m["outputs"],
            facets=m.get("facets", {}), why="",
        )  # fmt: skip
    except (KeyError, ValueError) as exc:
        return Candidate(
            source_paths=paths, transform=transform, origin=origin,
            error=f"invalid measurement: {exc}", why="not executed: invalid measurement",
        )  # fmt: skip


def competitors_signal(
    mapping: Mapping,
    entity: Entity,
    column: Column,
    measured: Sequence[dict[str, Any]],
    scoring: Scoring,
    why: str | None = None,
) -> tuple[Signal, tuple[Candidate, ...]]:
    """The signal from the executed candidates, and every candidate as the evidence keeps
    it, executed or not, judged or not.

    A candidate is plausible when it is value-consistent and something ties it to the
    column: its name overlaps the column's, L4 listed it as an alternative, or the chosen
    path's own name does not overlap the column's. Plausible candidates are counted by their
    source paths, so one leaf through two conversions is one competitor. Not assessed when
    the search was incomplete (`why`), a candidate could not be executed, a candidate tied to
    the column has too few outputs to judge, or more than `competitor_cap` are
    value-consistent (the domain does not tell sources apart)."""
    if why is not None:
        return _missing(why), ()
    declared = column.domain.facets() if column.domain is not None else ()
    target = _column_tokens(entity, column)
    opaque = not any(_path_tokens(p) & target for p in mapping.source_paths)
    listed = {tuple(alt.source_paths) for alt in mapping.alternatives}
    kept: list[Candidate] = []
    unjudged: list[str] = []
    for m in measured:
        base = _candidate(m)
        if base.error is not None:
            kept.append(base)
            continue
        assert base.outputs is not None
        reasons = []
        if any(_path_tokens(p) & target for p in base.source_paths):
            reasons.append("its name overlaps the column's")
        if base.origin == "alternative" or base.source_paths in listed:
            reasons.append("L4 listed it as an alternative")
        if opaque:
            reasons.append("the chosen path's name does not overlap the column's")
        fits = consistent(base.facets, declared, base.outputs, scoring)
        enough = base.outputs >= scoring.signature_min_outputs
        plausible = fits and bool(reasons)
        if plausible:
            text = "value-consistent, and " + "; ".join(reasons)
        elif not enough:
            text = f"{base.outputs:,} outputs, too few to judge"
            if reasons:
                unjudged.append(_paths_text(base))
        elif not fits:
            text = f"not value-consistent on {base.outputs:,} outputs"
        else:
            text = "value-consistent, but nothing ties it to the column"
        kept.append(
            base.model_copy(update={"consistent": fits, "plausible": plausible, "why": text})
        )
    kept_t = tuple(kept)
    failed = [_paths_text(c) for c in kept if c.error is not None]
    if failed:
        return _missing(f"candidates not executed: {', '.join(failed)}"), kept_t
    if unjudged:
        return _missing(
            f"too few outputs to judge (under {scoring.signature_min_outputs}) for candidates "
            f"tied to the column: {', '.join(unjudged)}"
        ), kept_t
    fitting = [c for c in kept if c.consistent]
    if len(fitting) > scoring.competitor_cap:
        return _missing(
            f"{len(fitting)} value-consistent candidates, more than the cap of "
            f"{scoring.competitor_cap}: the domain does not tell sources apart"
        ), kept_t
    plausible = list(dict.fromkeys(c.source_paths for c in kept if c.plausible))
    names = ", ".join(", ".join(str(p) for p in paths) for paths in plausible)
    points = scoring.points.competitors
    if not plausible:
        signal = Signal(
            state="positive",
            level="none",
            points=points.none,
            detail=(
                f"no plausible competitor among {len(kept)} executed (contract leaves through "
                f"argument-free conversions, and L4's alternatives; {OUTSIDE_SEARCH} not "
                "searched)"
            ),
        )
    elif len(plausible) == 1:
        signal = Signal(
            state="partial", level="one", points=points.one, detail=f"one plausible: {names}"
        )
    else:
        signal = Signal(
            state="negative",
            level="several",
            points=points.several,
            detail=f"{len(plausible)} plausible: {names}",
        )
    return signal, kept_t


def _paths_text(candidate: Candidate) -> str:
    chain = " | ".join(c.op for c in candidate.transform) or "identity"
    return f"{', '.join(str(p) for p in candidate.source_paths)} ({chain})"


# --- the verifier's pairs -------------------------------------------------------------------


def select_pairs(
    groups: Sequence[dict[str, Any]], scoring: Scoring, seed: str
) -> tuple[SamplePair, ...]:
    """The before-and-after pairs L5 sees, `l5_pairs_per_mapping` at most in all: up to
    `l5_max_failure_pairs` failed values (most frequent first), up to `l5_max_edge_pairs`
    edge-case values (a seeded choice), then the job's frequency-weighted draw over every
    value group, in draw order. A value seen both in the design sample and as an edge case
    is one pair, counted once with both counts."""
    total = scoring.l5_pairs_per_mapping
    distinct: dict[str, dict[str, Any]] = {}
    sampled_rank: dict[str, int] = {}
    for g in groups:
        ident = json.dumps([g["input"], g["output"], g["failed"], g["edge"]], sort_keys=True)
        distinct.setdefault(ident, g)
        key = json.dumps([g["input"], g["output"], g["failed"]], sort_keys=True)
        if g.get("pool") == "sampled":
            sampled_rank[key] = min(sampled_rank.get(key, g.get("rank", 0)), g.get("rank", 0))
    merged: dict[str, dict[str, Any]] = {}
    for g in distinct.values():
        key = json.dumps([g["input"], g["output"], g["failed"]], sort_keys=True)
        if key in merged:
            merged[key]["count"] += g["count"]
            merged[key]["edge"] = merged[key]["edge"] or g["edge"]
        else:
            merged[key] = {k: g[k] for k in ("input", "output", "failed", "edge", "count")}
    by_count = sorted(merged.items(), key=lambda kv: (-kv[1]["count"], kv[0]))
    rng = random.Random(seed)
    chosen: list[tuple[str, str]] = []
    failures = [k for k, g in by_count if g["failed"]]
    chosen += [(k, "failure") for k in failures[: min(scoring.l5_max_failure_pairs, total)]]
    room = min(scoring.l5_max_edge_pairs, total - len(chosen))
    edges = [k for k, g in by_count if g["edge"] and not g["failed"]]
    if len(edges) > room:
        edges = sorted(rng.sample(edges, room), key=edges.index)
    chosen += [(k, "edge") for k in edges]
    taken = {k for k, _ in chosen}
    drawn = sorted(
        (k for k in sampled_rank if k not in taken and not merged[k]["failed"]),
        key=lambda k: (sampled_rank[k], k),
    )
    chosen += [(k, "frequent") for k in drawn[: max(0, total - len(chosen))]]
    return tuple(
        SamplePair(
            input=tuple(merged[k]["input"]),
            output=merged[k]["output"],
            kind=kind,  # type: ignore[arg-type]
            count=merged[k]["count"],
        )
        for k, kind in chosen
    )


# --- the sample_execute subprocess ----------------------------------------------------------


class SampleExecuteFailed(Exception):
    """The mapping sample_execute subprocess failed."""


SAMPLE_EXECUTE_TIMEOUT_SECONDS = 30 * 60
"""A mapping sample execution that hangs fails instead of holding the mapping job."""


def run_bounded(command: list[str], env: dict[str, str], timeout: float) -> tuple[int, str]:
    """Run `command` in its own process group; its exit code and stderr. Past `timeout`
    seconds the whole group (the Spark JVM with it) is killed and SampleExecuteFailed
    raised."""
    proc = subprocess.Popen(
        command,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        _, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
        proc.communicate()
        raise SampleExecuteFailed(
            f"mapping sample execution timed out after {timeout:g}s and was stopped"
        ) from None
    return proc.returncode, err


def run_sample_execute(
    raws: list[str],
    edge_positions: Sequence[int],
    spark_schema: dict,
    spec: MigrationSpec,
    requests: Sequence[dict[str, Any]],
    scoring: Scoring,
    *,
    timeout: float = SAMPLE_EXECUTE_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """`python -m dma.jobs.sample_execute mappings` on `raws`; its measurements by mapping
    id. `requests` are `{"mapping_id", "candidates", "seed"}`. The job runs in its own process
    group, so a timeout stops the Spark JVM with it."""
    with tempfile.TemporaryDirectory(prefix="dma-sample-execute-") as tmp:
        folder = Path(tmp)
        sample = folder / "sample.jsonl"
        sample.write_text("\n".join(raws) + "\n", encoding="utf-8")
        request = {
            "sample": str(sample),
            "edge_positions": list(edge_positions),
            "spark_schema": spark_schema,
            "spec": spec.model_dump(mode="json", by_alias=True),
            "requests": list(requests),
            "cardinality": {
                "low_top_values": scoring.cardinality_low_top_values,
                "low_top_share": scoring.cardinality_low_top_share,
                "high_distinct_share": scoring.cardinality_high_distinct_share,
            },
            "screening": {
                "consistent_min": scoring.signature_consistent_min,
                "min_outputs": scoring.signature_min_outputs,
            },
        }
        (folder / "input.json").write_text(json.dumps(request), encoding="utf-8")
        out = folder / "measurements.json"
        command = [sys.executable, "-m", "dma.jobs.sample_execute", "mappings"]
        command += ["--input", str(folder / "input.json"), "--out", str(out)]
        env = {**os.environ, "PYSPARK_PYTHON": sys.executable}
        returncode, err = run_bounded(command, env, timeout)
        if returncode != 0 or not out.is_file():
            raise SampleExecuteFailed(
                f"mapping sample execution failed (exit {returncode}):\n" + err[-2000:]
            )
        return json.loads(out.read_text(encoding="utf-8"))


# --- assembling the evidence ----------------------------------------------------------------


def sample_stats(measured: dict[str, Any]) -> SampleStats:
    return SampleStats(
        rows=measured["rows"],
        non_null_inputs=measured["non_null_inputs"],
        failed=measured["failed"],
        non_null_outputs=measured["non_null_outputs"],
        nulls_introduced=measured["nulls_introduced"],
    )


def mapping_evidence(
    spec: MigrationSpec,
    mapping: Mapping,
    *,
    measured: dict[str, Any] | None,
    not_run: str,
    candidates_why: str | None,
    verification: Verification | None,
    unverified: str,
    pairs: tuple[SamplePair, ...],
    scoring: Scoring,
    embedded: frozenset[str] = frozenset(),
    accepted: str | None = None,
) -> Evidence:
    """One mapping's evidence from what its sample execution measured (None when the job did
    not run, `not_run` saying why; a measurement with `error` when Spark could not analyse
    it), its competitor search and its L5 verdict."""
    entity, column = entity_and_column(spec, mapping)
    stats = None
    facets: dict[str, float] = {}
    if measured is not None and "error" in measured:
        not_run = f"Spark could not run the mapping: {measured['error']}"
        measured = None
    if measured is not None:
        try:
            stats = sample_stats(measured)
            facets = check_shares(dict(measured["facets"]))
        except (KeyError, TypeError, ValueError) as exc:
            not_run = f"the measurement is not consistent: {exc}"
            stats, facets, measured = None, {}, None
    if measured is None:
        signature = _missing(f"sample execution did not run: {not_run}")
        competitors, kept = _missing(f"sample execution did not run: {not_run}"), ()
    else:
        assert stats is not None
        signature = signature_signal(column, facets, stats.non_null_outputs, scoring)
        competitors, kept = competitors_signal(
            mapping, entity, column, measured.get("candidates", []), scoring, candidates_why
        )
    return Evidence(
        signals=Signals(
            verifier=verifier_signal(verification, scoring, unverified),
            signature=signature,
            competitors=competitors,
            proposer=proposer_signal(mapping.proposer_confidence, scoring),
            transform=transform_signal(stats, scoring, not_run),
        ),
        sample=stats,
        facets=facets,
        candidates=kept,
        verification=verification,
        pairs=pairs,
        representation=representation(
            mapping,
            entity,
            column,
            stats=stats,
            counts=None if measured is None else measured.get("representation"),
            not_run=not_run,
            embedded=embedded,
            accepted=accepted,
            scoring=scoring,
        ),
    )


TEXT_ROLES = frozenset({"name", "text"})
TYPED_ROLES = frozenset({"measure", "flag"})


def representation(
    mapping: Mapping,
    entity: Entity,
    column: Column,
    *,
    stats: SampleStats | None,
    counts: dict[str, int] | None,
    not_run: str,
    embedded: frozenset[str],
    accepted: str | None,
    scoring: Scoring,
) -> Representation:
    """Target quality from the executed outputs (ADR-0025): clean values, or outputs that
    still spell the source. Never folded into the score; routing needs it clean."""
    findings: list[str] = []
    reads_embedded = [
        str(p) for p in mapping.source_paths if str(record_root(entity, p)) in embedded
    ]
    first = mapping.transform[0] if mapping.transform else None
    if reads_embedded and not isinstance(first, ParseEmbedded):
        findings.append(
            f"reads the embedded object at {', '.join(reads_embedded)} whole, as its source "
            "text: parse it with parse_embedded (then get_field for a key)"
        )
    if stats is None:
        return _represented(findings, f"sample execution did not run: {not_run}", {}, accepted)
    if column.type.startswith("array"):
        return _represented(findings, "array columns are not measured", {}, accepted)
    outputs = stats.non_null_outputs
    if outputs < scoring.signature_min_outputs:
        return _represented(
            findings,
            f"{outputs} non-null outputs, fewer than {scoring.signature_min_outputs}",
            {},
            accepted,
        )
    if counts is None:
        detail = f"typed {column.type}: {outputs} outputs"
        return _represented(findings, detail, {}, accepted, assessed=True)
    strings = counts.get("strings", 0)
    if strings:

        def share(key: str) -> float:
            return counts.get(key, 0) / strings

        issue = scoring.representation_issue_min
        if share("quoted") > issue:
            findings.append(
                f"{_pct(share('quoted'))} of outputs are still quoted literals (u'x', 'x'): "
                "parse_embedded with a string ddl, or map_values when quoted and bare mix"
            )
        if share("null_literal") > issue:
            findings.append(
                f"{_pct(share('null_literal'))} of outputs are the text None or null: "
                "null_if, or parse_embedded, makes them null"
            )
        encoded = scoring.representation_encoded_min
        if share("boolean_literal") >= encoded and column.semantic_role not in TEXT_ROLES:
            findings.append(
                f"{_pct(share('boolean_literal'))} of outputs are boolean literals in a string "
                "column: the design should type it boolean"
            )
        if (
            share("number") >= encoded
            and not counts.get("leading_zero")
            and column.semantic_role in TYPED_ROLES
        ):
            findings.append(
                f"{_pct(share('number'))} of outputs are numbers in a string "
                f"{column.semantic_role} column: the design should type it numeric"
            )
    detail = f"{outputs} outputs measured"
    return _represented(findings, detail, dict(counts), accepted, assessed=True)


def _represented(
    findings: list[str],
    detail: str,
    counts: dict[str, int],
    accepted: str | None,
    *,
    assessed: bool = False,
) -> Representation:
    if findings:
        return Representation(
            level="issues",
            detail=detail,
            findings=tuple(findings),
            counts=counts,
            accepted=accepted,
        )
    if not assessed:
        return Representation(level="not_assessed", detail=detail, counts=counts)
    return Representation(level="clean", detail=detail, counts=counts)


def profile_lines(spec: MigrationSpec, mapping: Mapping, profile: SampleProfile) -> str:
    """The profile lines of the mapping's source paths, read from the record root."""
    entity, _ = entity_and_column(spec, mapping)
    lines = {p.path: line for p, line in zip(profile.paths, profile.lines(), strict=True)}
    shown = []
    for path in mapping.source_paths:
        root = str(record_root(entity, path))
        shown.append(lines.get(root, f"{path}: (not in the profile)"))
    return "\n".join(shown)


def record_root(entity: Entity, path: SpecPath) -> SpecPath:
    source = entity.row_source
    explode = source.path if isinstance(source, ExplodeRowSource) else None
    root = from_record_root(path, explode)
    if explode is not None and isinstance(source, ExplodeRowSource) and source.pre_transform:
        if root.segments[: len(explode.segments)] == explode.segments:
            return SpecPath(explode.segments[:-1])  # the string a pre-transform splits
    return root
