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
- **competitors**: the candidate set is every contract leaf the entity's rows can read that
  reaches the column type through at most one registry operator, other than the chosen path.
  Profile statistics drop candidates whose values cannot fit the domain; the rest run in the
  same job. A candidate is plausible when it is value-consistent (as above, on enough outputs)
  and its name tokens overlap the column's, or L4 listed it as an alternative, or the chosen
  path's own name does not overlap the column's (an opaque name earns no free pass). None
  plausible is `none`, one `one`, more `several`. Not assessed without a domain to judge by,
  with more candidates than `competitor_cap`, or when a candidate could not be executed.
- **proposer**: L4's coarse confidence; not assessed when it gave none.
- **verifier**: the L5 verdict; not assessed when the call failed or skipped the mapping.

The verifier sees `l5_pairs_per_mapping` seeded before-and-after pairs per mapping: up to
`l5_max_failure_pairs` failed rows, up to `l5_max_edge_pairs` edge-case rows, the rest drawn
by frequency; never the proposer's rationale.
"""

from __future__ import annotations

import json
import os
import random
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from dma.config import Scoring
from dma.profile.models import PathProfile, SampleProfile
from dma.spec.contract import ContractPath, ContractTypes
from dma.spec.evidence import (
    Candidate,
    Evidence,
    SamplePair,
    SampleStats,
    Signal,
    Signals,
    SignalState,
    Verification,
)
from dma.spec.models import Column, Entity, ExplodeRowSource, Mapping, MigrationSpec
from dma.spec.operators import (
    Cast,
    OperatorCall,
    ParseTimestamp,
    SplitToArray,
    ToBoolean,
    chain_type,
    compile_pattern,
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


def _reach(kind: str, target: str, chosen: Sequence[OperatorCall]) -> list[OperatorCall] | None:
    """The chain of at most one registry operator that turns a `kind` value into `target`,
    or None. A timestamp or array step reuses the chosen mapping's formats or delimiter."""
    options: list[list[OperatorCall]] = [[]]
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
    for calls in options:
        output, findings = chain_type(kind, calls)
        if output == target and not findings:
            return calls
    return None


def _prefiltered(column: Column, stats: PathProfile | None, calls: Sequence[OperatorCall]) -> bool:
    """Whether the profile shows the candidate's values cannot fit the column's domain:
    none of its most frequent values fits a declared range, accepted values or pattern. Raw
    values stand for outputs only as they are: through a cast, only the range is judged (a
    number parses the same either way); through any other operator nothing is. A candidate
    the profile says nothing about is kept."""
    domain = column.domain
    if stats is None or domain is None:
        return False
    if calls and not (len(calls) == 1 and isinstance(calls[0], Cast)):
        return False
    as_is = not calls
    if stats.count - stats.null_count == 0:
        return True
    top = [v.value for v in stats.top_values if v.value is not None]
    if not top:
        return False
    if "range" in domain.facets():
        numbers = [n for n in (_number(v) for v in top) if n is not None]
        low = domain.min if domain.min is not None else float("-inf")
        high = domain.max if domain.max is not None else float("inf")
        if not any(low <= n <= high for n in numbers):
            return True
    if as_is and domain.accepted_values:
        accepted = set(domain.accepted_values)
        if not any(_printed(v) in accepted for v in top):
            return True
    if as_is and domain.pattern is not None:
        try:
            pattern = compile_pattern(f"^(?:{domain.pattern})$")
        except re.error:
            return False
        if not any(pattern.match(_printed(v)) for v in top):
            return True
    return False


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        return float(str(value).strip())
    except ValueError:
        return None


def _printed(value: Any) -> str:
    """A value written the way Spark casts it to a string (`true`, not `True`)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return value if isinstance(value, str) else json.dumps(value)


def candidates(
    spec: MigrationSpec,
    mapping: Mapping,
    fields: Sequence[ContractPath],
    profile: SampleProfile,
    scoring: Scoring,
) -> tuple[list[dict[str, Any]], str | None]:
    """The competing candidates to execute (`{"path", "transform"}`), or why the search is
    not assessed (no domain, an exploded element the contract does not describe, or more
    survivors than `competitor_cap`)."""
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
    stats = {p.path: p for p in profile.paths}
    chosen = set(mapping.source_paths)
    found: list[dict[str, Any]] = []
    for path, root in _readable_leaves(entity, fields):
        if path in chosen:
            continue
        kind, problem = types.path_type(path, entity)
        if problem is not None:
            continue
        calls = _reach(kind, column.type, mapping.transform)
        if calls is None or _prefiltered(column, stats.get(str(root)), calls):
            continue
        found.append({"path": str(path), "transform": [c.model_dump(mode="json") for c in calls]})
    if len(found) > scoring.competitor_cap:
        return [], (
            f"{len(found)} candidates survive the profile pre-filter, more than the cap of "
            f"{scoring.competitor_cap}"
        )
    return found, None


def competitors_signal(
    mapping: Mapping,
    entity: Entity,
    column: Column,
    measured: Sequence[dict[str, Any]],
    scoring: Scoring,
    why: str | None = None,
) -> tuple[Signal, tuple[Candidate, ...]]:
    """The signal from the executed candidates, and each one as the evidence keeps it."""
    if why is not None:
        return _missing(why), ()
    failed = [m["path"] for m in measured if "error" in m]
    if failed:
        return _missing(f"candidates not executed: {', '.join(failed)}"), ()
    sparse = [m["path"] for m in measured if m["outputs"] < scoring.signature_min_outputs]
    if sparse:
        return _missing(
            f"too few outputs to judge (under {scoring.signature_min_outputs}): {', '.join(sparse)}"
        ), ()
    declared = column.domain.facets() if column.domain is not None else ()
    target = _column_tokens(entity, column)
    opaque = not any(_path_tokens(p) & target for p in mapping.source_paths)
    listed = {p for alt in mapping.alternatives for p in alt.source_paths}
    kept: list[Candidate] = []
    for m in measured:
        path = SpecPath.parse(m["path"])
        fits = consistent(m["facets"], declared, m["outputs"], scoring)
        reasons = []
        if _path_tokens(path) & target:
            reasons.append("its name overlaps the column's")
        if path in listed:
            reasons.append("L4 listed it as an alternative")
        if opaque:
            reasons.append("the chosen path's name does not overlap the column's")
        plausible = fits and bool(reasons)
        if plausible:
            why_text = "value-consistent, and " + "; ".join(reasons)
        elif not fits:
            why_text = f"not value-consistent on {m['outputs']:,} outputs"
        else:
            why_text = "value-consistent, but nothing ties it to the column"
        kept.append(
            Candidate(
                path=path,
                transform=tuple(m.get("transform", ())),
                outputs=m["outputs"],
                consistent=fits,
                plausible=plausible,
                why=why_text,
            )
        )
    plausible = [c for c in kept if c.plausible]
    points = scoring.points.competitors
    names = ", ".join(str(c.path) for c in plausible)
    if not plausible:
        signal = Signal(
            state="positive",
            level="none",
            points=points.none,
            detail=f"no plausible competitor among {len(kept)} executed",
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
    return signal, tuple(kept)


# --- the verifier's pairs -------------------------------------------------------------------


def select_pairs(
    groups: Sequence[dict[str, Any]], scoring: Scoring, seed: str
) -> tuple[SamplePair, ...]:
    """The before-and-after pairs L5 sees: failures first (most frequent first), then edge
    rows, then values drawn by frequency, `l5_pairs_per_mapping` in all. A value seen both in
    the design sample and as an edge case is one pair, counted once with both counts."""
    merged: dict[str, dict[str, Any]] = {}
    for g in groups:
        key = json.dumps([g["input"], g["output"], g["failed"]], sort_keys=True)
        if key in merged:
            merged[key]["count"] += g["count"]
            merged[key]["edge"] = merged[key]["edge"] or g["edge"]
        else:
            merged[key] = {**g}
    pool = sorted(merged.items(), key=lambda kv: (-kv[1]["count"], kv[0]))
    rng = random.Random(seed)
    chosen: list[tuple[str, str]] = []
    failures = [k for k, g in pool if g["failed"]][: scoring.l5_max_failure_pairs]
    chosen += [(k, "failure") for k in failures]
    edges = [k for k, g in pool if g["edge"] and not g["failed"]]
    if len(edges) > scoring.l5_max_edge_pairs:
        edges = sorted(rng.sample(edges, scoring.l5_max_edge_pairs), key=edges.index)
    chosen += [(k, "edge") for k in edges]
    taken = {k for k, _ in chosen}
    rest = [(k, g["count"]) for k, g in pool if k not in taken and not g["failed"]]
    want = max(0, scoring.l5_pairs_per_mapping - len(chosen))
    drawn: list[str] = []
    while rest and len(drawn) < want:
        n = rng.choices(range(len(rest)), weights=[c for _, c in rest])[0]
        drawn.append(rest.pop(n)[0])
    chosen += [(k, "frequent") for k in sorted(drawn, key=lambda k: -merged[k]["count"])]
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


def run_sample_execute(
    raws: list[str],
    edge_positions: Sequence[int],
    spark_schema: dict,
    spec: MigrationSpec,
    requests: Sequence[dict[str, Any]],
    scoring: Scoring,
) -> dict[str, Any]:
    """`python -m dma.jobs.sample_execute mappings` on `raws`; its measurements by mapping
    id. `requests` are `{"mapping_id", "candidates"}`."""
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
        }
        (folder / "input.json").write_text(json.dumps(request), encoding="utf-8")
        out = folder / "measurements.json"
        command = [sys.executable, "-m", "dma.jobs.sample_execute", "mappings"]
        command += ["--input", str(folder / "input.json"), "--out", str(out)]
        env = {**os.environ, "PYSPARK_PYTHON": sys.executable}
        proc = subprocess.run(command, env=env, capture_output=True, text=True)
        if proc.returncode != 0 or not out.is_file():
            raise SampleExecuteFailed(
                f"mapping sample execution failed (exit {proc.returncode}):\n" + proc.stderr[-2000:]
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
        stats = sample_stats(measured)
        facets = measured["facets"]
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
    )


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
