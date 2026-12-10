"""Drift: a batch's contract C2 diffed against the approved spec's contract C1 (ADR-0019,
contract J).

Every path is classed `added`, `removed` (absent, or newly all-null), `widened` (a wider
number, or a type for a path that was all-null) or `type_changed`. A removed and an added
scalar path of compatible type are a rename candidate, ranked by how alike their profiles are;
candidates are reported, never remapped here.

The blast radius follows the spec's lineage: a path reaches the executable mappings that read
it (or a value inside it), through any of their source paths, and the entities whose rows come
from it (an explode's array, or the raw value its pre-transform turns into one). A widened path
has no impact when every reader still type-checks on the batch's contract, as readiness checks
it, on the run's parse schema, and every value it reads keeps its meaning through the chain
(a widening to double is accepted only behind a first `cast` to boolean or double, and never
for a key: a bigint above 2^53 has no exact double). Every entity left unblocked is then
checked as readiness checks it, against the parse schema the run will actually use. Each
blocked entity then blocks the entities whose foreign keys refer to it and the gold
tables built on it. The verdict is `incompatible` when a root entity is blocked, the record
format changed or more than half the records fail to parse; `requires_remap` when other tables
are blocked; `compatible_with_warnings` when a removed path only empties nullable columns;
`compatible` otherwise.

A drift run reuses the approved spec's code unchanged; only its parse schema is its own:
`parse_schema` takes C1's paths with C2's types on the widened ones, so permissive `from_json`
does not null a value only because it is wider than C1 expected.
"""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Iterable

from dma.profile.models import PathProfile, SampleProfile
from dma.service.models import (
    ContractField,
    DriftImpact,
    DriftReport,
    DriftVerdict,
    PathChange,
    RenameCandidate,
    SourceContract,
)
from dma.spec.contract import ContractTypes
from dma.spec.models import (
    Entity,
    ExplodeRowSource,
    Mapping,
    MigrationSpec,
    executable_mappings,
)
from dma.spec.operators import Cast, chain_type
from dma.spec.paths import ELEMENT, SpecPath, from_record_root

MAX_PARSE_FAILURE_RATE = 0.5
"""More than this share of unparseable records makes a batch incompatible."""
MIN_RENAME_SIMILARITY = 0.5
"""Profile similarity below which a type-compatible pair is not a rename candidate. A starting
prior, not a tuned value."""

RULES_VERSION = 2
"""The version of the rules below; a stored report made by other rules is made again."""

_INTEGRAL_ORDER = ("tinyint", "smallint", "int", "bigint")
_PRESERVING_CASTS = frozenset({"boolean", "double"})
"""First casts that read a value widened to double as they read it before: zero stays zero,
and `cast(double)` rounds a bigint exactly as the widened parse does."""
_CONTAINERS = frozenset({"struct", "array"})


def drift_report(
    spec: MigrationSpec,
    *,
    baseline: SourceContract,
    contract: SourceContract,
    record_format: str,
    baseline_profile: SampleProfile | None = None,
    profile: SampleProfile | None = None,
) -> DriftReport:
    """The drift of `contract` (C2) from `baseline` (C1, the contract `spec` is pinned to).

    Profiles, when given, rank rename candidates; without both, candidates are listed with
    their similarity not assessed."""
    lineage = _Lineage(spec)
    old = {f.path: f for f in baseline.fields}
    new = {f.path: f for f in contract.fields}
    raw_changes = [
        c for c in (_classify(p, old.get(p), new.get(p)) for p in sorted(old | new)) if c
    ]
    candidates = _rename_candidates(raw_changes, baseline_profile, profile)
    renamed = {c.removed for c in candidates}
    # the run parses with C1's paths and C2's types on the widened ones, not with C2
    types = ContractTypes(execution_fields(baseline, contract, raw_changes))

    changes: list[PathChange] = []
    blocked: dict[str, list[str]] = {}
    warnings: list[str] = []
    for change in raw_changes:
        change = _with_impact(change, lineage, types, renamed)
        changes.append(change)
        if change.impact == "blocked":
            for entity in lineage.entities_of(change):
                blocked.setdefault(entity, []).append(change.detail)
        elif change.impact == "warning":
            warnings.append(change.detail)

    before = ContractTypes(baseline.fields)
    for entity, problems in lineage.unrunnable(types, set(blocked), before=before).items():
        blocked[entity] = [f"on this batch's parse schema, {p}" for p in problems]
    blocked_tables = lineage.blast_radius(blocked)
    total = contract.parseable_records + contract.parse_error_records
    failure_rate = contract.parse_error_records / total if total else 0.0
    reasons = [f"root entity {e} is blocked" for e in lineage.roots if e in blocked_tables]
    if record_format != spec.source.record_format:
        reasons.append(
            f"the record format changed from {spec.source.record_format} to {record_format}"
        )
    if failure_rate > MAX_PARSE_FAILURE_RATE:
        reasons.append(
            f"{failure_rate:.0%} of the records failed to parse "
            f"(more than {MAX_PARSE_FAILURE_RATE:.0%})"
        )
    verdict: DriftVerdict = (
        "incompatible"
        if reasons
        else "requires_remap"
        if blocked_tables
        else "compatible_with_warnings"
        if warnings
        else "compatible"
    )
    return DriftReport(
        batch_id=contract.batch_id,
        baseline_batch_id=baseline.batch_id,
        spec_version=spec.spec_version,
        schema_fingerprint=contract.schema_fingerprint,
        baseline_fingerprint=baseline.schema_fingerprint,
        verdict=verdict,
        reasons=tuple(reasons),
        changes=tuple(changes),
        rename_candidates=tuple(candidates),
        blocked_tables=blocked_tables,
        warnings=tuple(warnings),
        parse_failure_rate=failure_rate,
        spec_sha256=spec_sha256(spec),
        rules_version=RULES_VERSION,
    )


def spec_sha256(spec: MigrationSpec) -> str:
    """The identity of the exact spec a drift report assessed."""
    return hashlib.sha256(spec.to_json().encode()).hexdigest()


def execution_fields(
    baseline: SourceContract, contract: SourceContract, changes: Iterable[PathChange]
) -> list[ContractField]:
    """The paths and types a drift run parses with, as `parse_schema` builds them: C1's fields,
    each widened path with C2's type, and below a path that was all-null and is a container
    now, C2's fields."""
    fields = {f.path: f for f in baseline.fields}
    new = {f.path: f for f in contract.fields}
    for change in changes:
        if change.change != "widened":
            continue
        fields[change.path] = new[change.path]
        if change.new_type in _CONTAINERS:
            root = SpecPath.parse(change.path).segments
            for path, field in new.items():
                if SpecPath.parse(path).segments[: len(root)] == root:
                    fields[path] = field
    return list(fields.values())


def parse_schema(baseline: SourceContract, contract: SourceContract, report: DriftReport) -> dict:
    """A drift run's parse schema: `baseline`'s Spark schema (C1's paths) with each widened
    path's node taken from `contract` (C2). A changed type keeps C1's (its tables are
    blocked), and added paths stay out (unmapped), except below a path that was all-null and
    is a struct or array now: its whole subtree comes from C2, and no mapping reads it yet.

    Raises ValueError when a widened path is missing from either schema: skipping it would
    null its values, the failure this schema exists to prevent."""
    schema = copy.deepcopy(baseline.spark_schema)
    for change in report.changes:
        if change.change != "widened":
            continue
        segments = SpecPath.parse(change.path).segments
        target = _schema_node(schema, segments)
        wider = _schema_node(contract.spark_schema, segments)
        if target is None or wider is None:
            raise ValueError(f"widened path {change.path} is not in both contracts' schemas")
        holder, key = target
        holder[key] = copy.deepcopy(_type_at(wider))
    return schema


def _type_at(node: tuple[dict, str]) -> object:
    holder, key = node
    return holder[key]


def _schema_node(schema: dict, segments: tuple) -> tuple[dict, str] | None:
    """The dict and key holding the type at `segments` in a Spark JSON schema, or None."""
    found: tuple[dict, str] | None = None
    node = schema
    for segment in segments:
        if not isinstance(node, dict):
            return None
        if segment is ELEMENT:
            if node.get("type") != "array":
                return None
            found = (node, "elementType")
        else:
            if node.get("type") != "struct":
                return None
            field = next((f for f in node["fields"] if f["name"] == segment), None)
            if field is None:
                return None
            found = (field, "type")
        node = _type_at(found)
    return found


# --- path classes ------------------------------------------------------------------------------


def _classify(path: str, old: ContractField | None, new: ContractField | None) -> PathChange | None:
    if old is None:
        assert new is not None
        return PathChange(
            path=path, change="added", old_type=None, new_type=new.type, impact="unmapped"
        )
    if new is None:
        return PathChange(
            path=path, change="removed", old_type=old.type, new_type=None, impact="none"
        )
    if new.all_null and not old.all_null:
        return PathChange(
            path=path,
            change="removed",
            old_type=old.type,
            new_type=new.type,
            newly_all_null=True,
            impact="none",
        )
    if old.type == new.type:
        return None
    kind = "widened" if old.all_null or widens(old.type, new.type) else "type_changed"
    return PathChange(
        path=path,
        change=kind,
        old_type=old.type,
        new_type=new.type,
        was_all_null=old.all_null,
        impact="none",
    )


def widens(old: str, new: str) -> bool:
    """Whether every `old` value fits `new`: a wider integer, or any number (but decimals) to
    double. Not lossless for a bigint above 2^53: impact analysis decides whether a reader may
    take the double (`_widening_problem`)."""
    if old in _INTEGRAL_ORDER and new in _INTEGRAL_ORDER:
        return _INTEGRAL_ORDER.index(old) < _INTEGRAL_ORDER.index(new)
    return new == "double" and (old in _INTEGRAL_ORDER or old == "float")


# --- rename candidates -------------------------------------------------------------------------


def _rename_candidates(
    changes: list[PathChange],
    baseline_profile: SampleProfile | None,
    profile: SampleProfile | None,
) -> list[RenameCandidate]:
    removed = [c for c in changes if c.change == "removed" and c.old_type not in _CONTAINERS]
    added = [c for c in changes if c.change == "added" and c.new_type not in _CONTAINERS]
    old_profiles = _by_path(baseline_profile)
    new_profiles = _by_path(profile)
    assessed = baseline_profile is not None and profile is not None
    candidates = []
    for gone in removed:
        for came in added:
            assert gone.old_type is not None and came.new_type is not None
            if gone.old_type != came.new_type and not widens(gone.old_type, came.new_type):
                continue
            similarity = (
                similarity_of(old_profiles.get(gone.path), new_profiles.get(came.path))
                if assessed
                else None
            )
            if similarity is not None and similarity < MIN_RENAME_SIMILARITY:
                continue
            candidates.append(
                RenameCandidate(
                    removed=gone.path,
                    added=came.path,
                    old_type=gone.old_type,
                    new_type=came.new_type,
                    similarity=similarity,
                )
            )
    return sorted(
        candidates,
        key=lambda c: (c.removed, c.similarity is None, -(c.similarity or 0.0), c.added),
    )


def _by_path(profile: SampleProfile | None) -> dict[str, PathProfile]:
    return {p.path: p for p in profile.paths} if profile is not None else {}


def similarity_of(old: PathProfile | None, new: PathProfile | None) -> float:
    """How alike two paths' values look, 0 to 1: the mean of null-rate closeness, distinct-rate
    ratio, and the overlap of their top-value and pattern shares, each where both have one.
    A path missing from either profile scores 0."""
    if old is None or new is None:
        return 0.0
    scores = [1.0 - abs(old.null_rate - new.null_rate)]
    old_rate, new_rate = _distinct_rate(old), _distinct_rate(new)
    if old_rate is not None and new_rate is not None and max(old_rate, new_rate) > 0:
        scores.append(min(old_rate, new_rate) / max(old_rate, new_rate))
    if old.top_values and new.top_values:
        old_values = _shares(((repr(v.value), v.count) for v in old.top_values), old)
        new_values = _shares(((repr(v.value), v.count) for v in new.top_values), new)
        scores.append(_overlap(old_values, new_values))
    if old.patterns and new.patterns:
        old_patterns = _shares(((p.pattern, p.count) for p in old.patterns), old)
        new_patterns = _shares(((p.pattern, p.count) for p in new.patterns), new)
        scores.append(_overlap(old_patterns, new_patterns))
    return sum(scores) / len(scores)


def _distinct_rate(p: PathProfile) -> float | None:
    values = p.count - p.null_count
    return p.distinct_count / values if p.distinct_count is not None and values > 0 else None


def _shares(counts: Iterable[tuple[str, int]], profile: PathProfile) -> dict[str, float]:
    """Each top value's share of all the path's non-null values, not of the top k alone, so
    a value common in one path and rare in the other does not look alike."""
    total = profile.count - profile.null_count
    return {k: n / total for k, n in counts} if total > 0 else {}


def _overlap(old: dict[str, float], new: dict[str, float]) -> float:
    return sum(min(share, new[k]) for k, share in old.items() if k in new)


# --- blast radius ------------------------------------------------------------------------------


class _Lineage:
    """Who reads each path in the spec: executable mappings and explode row sources."""

    def __init__(self, spec: MigrationSpec) -> None:
        self.spec = spec
        self.entities = {e.name: e for e in spec.design.entities}
        self.roots = [e.name for e in spec.design.entities if e.row_source.kind == "root"]
        self.row_sources = {
            e.name: e.row_source
            for e in spec.design.entities
            if isinstance(e.row_source, ExplodeRowSource)
        }
        self.explodes = {name: source.path for name, source in self.row_sources.items()}
        self.mappings = [
            (
                m,
                [
                    from_record_root(p, self.explodes.get(m.target.split(".")[0]))
                    for p in m.source_paths
                ],
            )
            for m in executable_mappings(spec)
        ]

    def readers(self, path: str) -> tuple[list[tuple[Mapping, SpecPath]], list[str]]:
        """Executable mappings whose source path is `path` or holds it (an ancestor: a change
        inside a struct or array changes the value read), each with that source path from the
        record root, and the entities whose rows come from `path`. A mapping reading a value
        inside `path` is reached through that value's own row: the contract lists every node."""
        segments = SpecPath.parse(path).segments
        mappings = [
            (m, p)
            for m, paths in self.mappings
            for p in paths
            if segments[: len(p.segments)] == p.segments
        ]
        explodes = [
            e for e, source in self.row_sources.items() if segments in _row_source_paths(source)
        ]
        return mappings, explodes

    def entities_of(self, change: PathChange) -> list[str]:
        targets = {m.split(".")[0] for m in self._targets(change)}
        return sorted(targets | set(change.row_source_of))

    def _targets(self, change: PathChange) -> list[str]:
        by_id = {m.mapping_id: m for m, _ in self.mappings}
        return [by_id[i].target for i in change.mappings]

    def is_key_or_required(self, target: str) -> bool:
        entity_name, column_name = target.split(".")
        entity: Entity | None = self.entities.get(entity_name)
        if entity is None:
            return False
        column = next((c for c in entity.columns if c.name == column_name), None)
        return self.is_key(target) or (column is not None and not column.nullable)

    def is_key(self, target: str) -> bool:
        """Whether the column identifies rows: a primary, foreign or deduplication key."""
        entity_name, column_name = target.split(".")
        entity: Entity | None = self.entities.get(entity_name)
        if entity is None:
            return False
        keys = (
            set(entity.primary_key)
            | {c for fk in entity.foreign_keys for c in fk.columns}
            | set(entity.dedup.keys or () if entity.dedup else ())
        )
        return column_name in keys

    def unrunnable(
        self, types: ContractTypes, blocked: set[str], *, before: ContractTypes | None = None
    ) -> dict[str, list[str]]:
        """Each entity not yet blocked whose row source or mappings do not type-check on
        `types` (the run's parse schema), as readiness checks them, with why. Problems they
        already have on `before` (the pinned contract) are readiness's to report, not drift's."""
        found: dict[str, list[str]] = {}
        for entity in self.spec.design.entities:
            if entity.name in blocked:
                continue
            problems = [
                p
                for p in self._problems(entity, types)
                if p not in (self._problems(entity, before) if before is not None else [])
            ]
            if problems:
                found[entity.name] = problems
        return found

    def _problems(self, entity: Entity, types: ContractTypes) -> list[str]:
        problems = []
        if isinstance(entity.row_source, ExplodeRowSource):
            problems += types.explode_findings(entity)
        for mapping, _ in self.mappings:
            if mapping.target.split(".")[0] != entity.name:
                continue
            problem = _type_problem(self, mapping, types)
            if problem is not None:
                problems.append(f"{mapping.mapping_id}: {problem}")
        return problems

    def column_type(self, target: str) -> str | None:
        entity_name, column_name = target.split(".")
        entity = self.entities.get(entity_name)
        if entity is None:
            return None
        return next((c.type for c in entity.columns if c.name == column_name), None)

    def blast_radius(self, blocked: dict[str, list[str]]) -> dict[str, str]:
        """Blocked entities, then the entities whose foreign keys refer to a blocked one and
        the gold tables over a blocked entity, each with why."""
        tables = {name: "; ".join(reasons) for name, reasons in blocked.items()}
        grew = True
        while grew:
            grew = False
            for entity in self.spec.design.entities:
                if entity.name in tables:
                    continue
                refs = sorted({fk.ref_entity for fk in entity.foreign_keys} & set(tables))
                if refs:
                    tables[entity.name] = f"refers to blocked {', '.join(refs)}"
                    grew = True
        for gold in self.spec.design.gold:
            sources = [gold.source] + ([gold.join.to] if gold.join else [])
            hit = [s for s in sources if s in tables]
            if hit:
                tables[gold.name] = f"built on blocked {', '.join(hit)}"
        return dict(sorted(tables.items()))


def _with_impact(
    change: PathChange, lineage: _Lineage, types: ContractTypes, renamed: set[str]
) -> PathChange:
    readers, explodes = lineage.readers(change.path)
    mappings = [m for m, _ in readers]
    change = change.model_copy(
        update={
            "mappings": tuple(sorted(m.mapping_id for m in mappings)),
            "row_source_of": tuple(sorted(explodes)),
        }
    )
    if change.change == "added":
        return change.model_copy(update={"detail": f"{change.path} is new and unmapped"})
    if not mappings and not explodes:
        return change
    path = change.path
    if change.change == "removed":
        gone = "is all-null now" if change.newly_all_null else "was removed"
        if path in renamed:
            detail = f"{path} {gone} and has a rename candidate; remap it"
            return _impact(change, "blocked", detail)
        if explodes or any(lineage.is_key_or_required(m.target) for m in mappings):
            detail = f"{path} {gone} and feeds a row source, key or non-nullable column"
            return _impact(change, "blocked", detail)
        columns = ", ".join(sorted(m.target for m in mappings))
        return _impact(change, "warning", f"{path} {gone}; {columns} will be null")
    if change.change == "widened":
        problems = {
            m.mapping_id: _type_problem(lineage, m, types)
            or _widening_problem(lineage, m, source, change)
            for m, source in readers
        }
        refusals = sorted(
            {i for i, problem in problems.items() if problem is not None}
            | {e for e in explodes if not _row_source_accepts(lineage.row_sources[e], change)}
        )
        if not refusals:
            return change
        why = sorted({p for p in problems.values() if p is not None})
        detail = f"{path} widened to {change.new_type}, which {', '.join(refusals)} cannot take"
        return _impact(change, "blocked", f"{detail} ({'; '.join(why)})" if why else detail)
    detail = f"{path} changed type from {change.old_type} to {change.new_type}"
    return _impact(change, "blocked", detail)


def _type_problem(lineage: _Lineage, mapping: Mapping, types: ContractTypes) -> str | None:
    """Why the mapping's chain no longer turns its source paths' types (every one, for a
    multi-input chain; `@elem` through its entity's explode) into its column's type on
    `types`, the run's parse schema; None when it does. The check readiness runs."""
    entity = lineage.entities[mapping.target.split(".")[0]]
    kinds = []
    for path in mapping.source_paths:
        kind, problem = types.path_type(path, entity)
        if problem is not None:
            return problem
        kinds.append(kind)
    output, findings = chain_type(kinds, mapping.transform)
    if findings:
        return "; ".join(findings)
    column = lineage.column_type(mapping.target)
    if output != column:
        return f"it produces {output}, but {mapping.target} is {column}"
    return None


def _widening_problem(
    lineage: _Lineage, mapping: Mapping, source: SpecPath, change: PathChange
) -> str | None:
    """Why a mapping that type-checks may still turn a widened value into something else than
    before; None when every value it read before reads the same. A chain that type-checks
    does not show this: `cast(string)` writes 1 as "1" but 1.0 as "1.0"."""
    old, new = change.old_type, change.new_type
    if change.was_all_null:
        return None  # no value was read before
    if old in _INTEGRAL_ORDER and new in _INTEGRAL_ORDER:
        return None  # the same integers, in a wider type
    if lineage.is_key(mapping.target):
        return f"{mapping.target} is a key, and a {old} read as {new} may lose precision"
    chain = list(mapping.transform)
    if len(mapping.source_paths) > 1:  # coalesce picks one input's value, unchanged
        if not chain or chain[0].op != "coalesce":
            return f"{mapping.mapping_id} combines {change.path} with other inputs"
        chain = chain[1:]
    if source.segments != SpecPath.parse(change.path).segments:
        return f"{mapping.mapping_id} reads {change.path} inside a larger value"
    first = chain[0] if chain else None
    if not isinstance(first, Cast) or first.to not in _PRESERVING_CASTS:
        return (
            f"{mapping.mapping_id} does not begin with a cast to boolean or double, so a "
            f"{new} may not read as the {old} did"
        )
    return None


def _row_source_paths(source: ExplodeRowSource) -> tuple[tuple, ...]:
    """The contract paths an explode reads: its array (the raw value a pre-transform turns into
    one) and that array's element."""
    array = source.path.segments[:-1] if source.path.segments[-1] is ELEMENT else ()
    return tuple(p for p in (array, source.path.segments) if p)


def _row_source_accepts(source: ExplodeRowSource, change: PathChange) -> bool:
    """Whether an explode reads a widened path as before: its pre-transform still makes the
    same array of it. Without a pre-transform the array is read as it is, so it is not."""
    if source.pre_transform is None or change.old_type is None or change.new_type is None:
        return False
    old, _ = chain_type(change.old_type, [source.pre_transform])
    new, findings = chain_type(change.new_type, [source.pre_transform])
    return not findings and new == old


def _impact(change: PathChange, impact: DriftImpact, detail: str) -> PathChange:
    return change.model_copy(update={"impact": impact, "detail": detail})
