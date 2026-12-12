"""Code generation: a spec version becomes a standalone PySpark package (ADR-0012).

Jinja templates give the package its structure; the helpers in this module turn each mapping
chain into step-column code. Every value that comes from the spec reaches the code through
`literal` (a Python literal of a plain value) or `comment` (escaped onto one line), never by
pasting text, so no source key, operator argument or reviewer name can change the code's
meaning. Output is byte-identical for the same spec and runtime version: iteration is sorted,
nothing holds a timestamp, and the pinned ruff formats every Python file.

The run-specific `config.yaml` (and a drift run's `parse_schema.json`) are not part of the
code: `code_hash` leaves them out, so the same code runs on any batch.
"""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from ruff.__main__ import find_ruff_bin

from dma import runtime
from dma.spec.gold import GoldTable
from dma.spec.models import (
    Entity,
    ExplodeRowSource,
    Mapping,
    MigrationSpec,
    QualityRule,
    executable_mappings,
)
from dma.spec.operators import REGISTRY, OperatorCall, ParseEmbedded
from dma.spec.paths import EXPLODED, SpecPath
from dma.spec.rules import RANGE_BOUNDS, ROW_RULES, TABLE_RULES, build_order, owner, parents

DRIFT_PARSE_SCHEMA = "parse_schema.json"  # a drift run's parse schema (ADR-0019)
CODE_HASH_EXCLUDES = frozenset({"config.yaml", DRIFT_PARSE_SCHEMA})
CONTRACT_SCHEMA = "contract_schema.json"  # the Spark schema of the contract the spec is pinned to
SPARK_PACKAGES = ("pyspark", "delta-spark", "pyyaml")

_TEMPLATES = Path(__file__).parent / "templates"
_RUNTIME = Path(runtime.__file__).parent
_env = Environment(
    loader=FileSystemLoader(_TEMPLATES),
    undefined=StrictUndefined,
    keep_trailing_newline=True,
    trim_blocks=True,
    lstrip_blocks=True,
    autoescape=False,  # Python, not HTML: every spec value goes through `literal` or `comment`
)


def literal(value: Any) -> str:
    """A Python literal for a plain spec value; anything else is refused."""
    if value is None or isinstance(value, bool | int | str):
        return repr(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"cannot write the non-finite number {value} into code")
        return repr(value)
    if isinstance(value, list | tuple):
        items = [literal(v) for v in value]
        return "(" + ", ".join(items) + ("," if len(items) == 1 else "") + ")"
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        return "{" + ", ".join(f"{literal(k)}: {literal(value[k])}" for k in sorted(value)) + "}"
    raise TypeError(f"cannot write a {type(value).__name__} into generated code")


def comment(text: str) -> str:
    """Text for a `#` comment: one line, every control character escaped."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in text)


_env.filters["literal"] = literal
_env.filters["comment"] = comment


# --- the plan the silver template renders -----------------------------------------------------


@dataclass(frozen=True)
class Step:
    column: str  # the step column's name
    expr: str  # Python code for its value


@dataclass(frozen=True)
class FailureCheck:
    input: str  # Python code for the step's input, null where a null output is expected
    output: str  # the step column
    reason: str  # transform_failed:<mapping_id>:<op>
    column: str  # the target column the chain fills


@dataclass(frozen=True)
class DiagnosticPlan:
    mapping_id: str
    expr: str  # Python code for the keys a parse_embedded step left out


@dataclass(frozen=True)
class MappingPlan:
    comment: str
    steps: tuple[Step, ...]
    checks: tuple[FailureCheck, ...]
    diagnostics: tuple[DiagnosticPlan, ...] = ()

    @property
    def result(self) -> str:
        return self.steps[-1].column


@dataclass(frozen=True)
class OutputColumn:
    name: str
    type: str
    source: str | None  # the step column holding its value; None when nothing fills it


@dataclass(frozen=True)
class RulePlan:
    rule_id: str
    kind: str
    column: str
    severity: str
    expr: str  # Python code for the rule's always-true-or-false expression
    comment: str


@dataclass(frozen=True)
class ExplodePlan:
    array: str  # Python code for the array to explode
    input: str | None  # the pre-transform's input, when there is one
    reason: str | None  # transform_failed:row_source:<op>


@dataclass(frozen=True)
class EntityPlan:
    name: str
    mappings: tuple[MappingPlan, ...]
    columns: tuple[OutputColumn, ...]
    row_rules: tuple[RulePlan, ...]
    table_rules: tuple[RulePlan, ...]
    primary_key: tuple[str, ...]
    dedup_keys: tuple[str, ...] | None
    parents: tuple[str, ...]
    explode: ExplodePlan | None = None
    owner: str | None = None  # the root whose row disposition its rows follow (ADR-0022)

    @property
    def checks(self) -> tuple[FailureCheck, ...]:
        return tuple(c for m in self.mappings for c in m.checks)

    @property
    def diagnostics(self) -> tuple[DiagnosticPlan, ...]:
        return tuple(d for m in self.mappings for d in m.diagnostics)

    @property
    def uses_embedded(self) -> bool:
        """Whether its code calls the `embedded` runtime module (parse_embedded's helpers)."""
        exprs = [c.input for c in self.checks] + [d.expr for d in self.diagnostics]
        if self.explode is not None and self.explode.input is not None:
            exprs.append(self.explode.input)
        return any(e.startswith("embedded.") for e in exprs)


def source_expr(path: SpecPath) -> str:
    """`F.col("_parsed")[key][key]...`: indexed by segment, never a dotted string (ADR-0007).
    An `@elem` path starts at the exploded element instead."""
    if path.segments[0] is EXPLODED:
        return 'F.col("_elem")' + "".join(f"[{literal(seg)}]" for seg in path.segments[1:])
    return 'F.col("_parsed")' + "".join(f"[{literal(seg)}]" for seg in path.segments)


def call_expr(call: OperatorCall, inputs: list[str]) -> str:
    """`ops.<op>(<inputs>, <arg>=<literal>, ...)`: the call's arguments as literals."""
    args = call.model_dump(exclude={"op"})
    return (
        f"ops.{call.op}(" + ", ".join(inputs + [f"{k}={literal(v)}" for k, v in args.items()]) + ")"
    )


def _checked(call: OperatorCall, input_expr: str) -> str:
    """A step's input as its failure check sees it: text holding a null literal is null, since
    parsing it to null is what it asks for."""
    if isinstance(call, ParseEmbedded):
        return f"embedded.without_null_literal({input_expr}, {literal(call.format)})"
    return input_expr


def mapping_plan(spec: MigrationSpec, mapping: Mapping) -> MappingPlan:
    prefix = f"_{mapping.mapping_id}_s"
    steps = [Step(f"{prefix}0", source_expr(mapping.source_paths[0]))]
    checks = []
    diagnostics = []
    for n, call in enumerate(mapping.transform, start=1):
        entry = REGISTRY[call.op]
        inputs = [f"F.col({literal(steps[-1].column)})"]
        if entry.multi_input:
            inputs += [source_expr(p) for p in mapping.source_paths[1:]]
        steps.append(Step(f"{prefix}{n}", call_expr(call, inputs)))
        if not entry.produces_null_on_purpose(call):
            reason = f"transform_failed:{mapping.mapping_id}:{call.op}"
            column = mapping.target.split(".")[1]
            checks.append(FailureCheck(_checked(call, inputs[0]), steps[-1].column, reason, column))
        if isinstance(call, ParseEmbedded):
            keys = (
                f"embedded.unknown_keys({inputs[0]}, {literal(call.format)}, {literal(call.ddl)})"
            )
            diagnostics.append(DiagnosticPlan(mapping.mapping_id, keys))
    review = mapping.review
    note = (
        f"{mapping.mapping_id}  {', '.join(str(p) for p in mapping.source_paths)} -> "
        f"{mapping.target}  [{review.status} by {review.reviewer or 'unknown'}, "
        f"spec v{spec.spec_version}]"
    )
    return MappingPlan(comment(note), tuple(steps), tuple(checks), tuple(diagnostics))


def _explode_plan(entity: Entity) -> ExplodePlan | None:
    """The array an exploded entity's rows come from: its path without the last `[]`,
    through its pre-transform when it has one."""
    source = entity.row_source
    if not isinstance(source, ExplodeRowSource):
        return None
    array = source_expr(SpecPath(source.path.segments[:-1]))
    if source.pre_transform is None:
        return ExplodePlan(array, None, None)
    if REGISTRY[source.pre_transform.op].produces_null_on_purpose(source.pre_transform):
        return ExplodePlan(call_expr(source.pre_transform, [array]), None, None)
    reason = f"transform_failed:row_source:{source.pre_transform.op}"
    return ExplodePlan(
        call_expr(source.pre_transform, [array]), _checked(source.pre_transform, array), reason
    )


def _entity_plan(spec: MigrationSpec, entity: Entity) -> EntityPlan:
    # The one spec value written as code rather than a literal: it names `build_<entity>`.
    # The spec's Name type allows only [a-z_][a-z0-9_]*; refuse anything else outright.
    if not (entity.name.isidentifier() and entity.name.isascii()):
        raise ValueError(f"entity name {entity.name!r} is not a Python identifier")
    mine = [m for m in executable_mappings(spec) if m.target.split(".")[0] == entity.name]
    plans = {m.target.split(".")[1]: mapping_plan(spec, m) for m in mine}
    columns = tuple(
        OutputColumn(c.name, c.type, plans[c.name].result if c.name in plans else None)
        for c in entity.columns
    )
    dedup = None
    if entity.dedup is not None:
        dedup = tuple(entity.dedup.keys or entity.primary_key)
    rules = sorted(
        (r for r in spec.rules if r.target.split(".")[0] == entity.name), key=lambda r: r.rule_id
    )
    return EntityPlan(
        entity.name,
        tuple(plans.values()),  # mapping_id order
        columns,
        tuple(_rule_plan(r) for r in rules if r.kind in ROW_RULES),
        tuple(_rule_plan(r) for r in rules if r.kind in TABLE_RULES),
        tuple(entity.primary_key),
        dedup,
        parents(entity),
        _explode_plan(entity),
        owner(entity, spec.design.entities),
    )


def _rule_plan(rule: QualityRule) -> RulePlan:
    column = rule.target.split(".")[1]
    value = f"F.col({literal(column)})"
    allow = f"allow_null={literal(rule.allow_null)}"
    if rule.kind == "not_null":
        expr = f"quality.not_null({value}, {allow})"
    elif rule.kind == "range":
        bounds = [f"{b}={literal(rule.params[b])}" for b in RANGE_BOUNDS if b in rule.params]
        expr = f"quality.in_range({value}, {', '.join(bounds)}, {allow})"
    elif rule.kind == "accepted_values":
        expr = f"quality.accepted_values({value}, {literal(rule.params['values'])}, {allow})"
    elif rule.kind == "regex":
        expr = f"quality.matches({value}, {literal(rule.params['pattern'])}, {allow})"
    elif rule.kind == "unique":
        expr = f"quality.unique(({literal(column)},), {allow})"
    else:  # readiness refuses every other kind before code is generated
        raise ValueError(f"rule {rule.rule_id}: no code for {rule.kind} rules")
    note = f"{rule.rule_id}  {rule.kind} on {rule.target}  [{rule.severity}, {rule.origin}]"
    return RulePlan(rule.rule_id, rule.kind, column, rule.severity, expr, comment(note))


# --- the plan the gold template renders -------------------------------------------------------


@dataclass(frozen=True)
class GoldFilterPlan:
    column: str
    op: str
    value: Any


@dataclass(frozen=True)
class GoldMeasurePlan:
    name: str
    agg: str
    column: str | None


@dataclass(frozen=True)
class GoldTablePlan:
    name: str
    source: str
    comment: str
    filters: tuple[GoldFilterPlan, ...]
    group_by: tuple[tuple[str, str], ...]  # (silver column, output column)
    measures: tuple[GoldMeasurePlan, ...]
    join_to: str | None  # the dimension entity of the one many-to-one join
    join_on: tuple[tuple[str, str], ...]  # (source column, dimension column)


def _gold_plan(table: GoldTable) -> GoldTablePlan:
    note = f"{table.name}  from {table.source}"
    if table.join is not None:
        note += f" join {table.join.to} ({table.join.relationship_ref})"
    if table.serves_questions:
        note += f" [{', '.join(table.serves_questions)}]"
    if table.description:
        note += f": {table.description}"
    return GoldTablePlan(
        table.name,
        table.source,
        comment(note),
        tuple(GoldFilterPlan(f.column, f.op, f.value) for f in table.filters),
        tuple((g.column, g.output) for g in table.group_by),
        tuple(GoldMeasurePlan(m.name, m.agg, m.column) for m in table.measures),
        table.join.to if table.join else None,
        table.join.on if table.join else (),
    )


# --- the package ------------------------------------------------------------------------------


def generate_package(spec: MigrationSpec, contract_schema: dict) -> dict[str, bytes]:
    """Every file of the package except `config.yaml`, keyed by its path in the package."""
    order = build_order(spec.design.entities)
    if order is None:  # readiness refuses this before code is generated
        raise ValueError("entities' foreign keys form a cycle")
    by_name = {e.name: e for e in spec.design.entities}
    entities = [_entity_plan(spec, by_name[name]) for name in order]  # parents first
    context = {
        "spec_version": spec.spec_version,
        "origin": spec.origin,
        "entities": entities,
        "gold": [_gold_plan(t) for t in sorted(spec.design.gold, key=lambda t: t.name)],
        "parse_schema": CONTRACT_SCHEMA,
        "versions": {name: metadata.version(name) for name in SPARK_PACKAGES},
    }
    files: dict[str, bytes] = {}
    for template in sorted(p.name for p in _TEMPLATES.glob("*.j2")):
        name = template.removesuffix(".j2")
        text = _env.get_template(template).render(context)
        files[name] = (_format(name, text) if name.endswith(".py") else text).encode()
    files[CONTRACT_SCHEMA] = (json.dumps(contract_schema, indent=2, sort_keys=True) + "\n").encode()
    for path in sorted(_RUNTIME.glob("*.py")):
        files[f"dma_runtime/{path.name}"] = path.read_bytes()
    files["dma_runtime/VERSION"] = (
        f"runtime {runtime.VERSION}\nruff {metadata.version('ruff')}\n".encode()
    )
    return dict(sorted(files.items()))


def code_hash(files: dict[str, bytes]) -> str:
    """16 hex chars over the package's code: every file but the run-specific ones."""
    digest = hashlib.sha256()
    for name in sorted(files):
        if name in CODE_HASH_EXCLUDES:
            continue
        digest.update(name.encode() + b"\0" + hashlib.sha256(files[name]).digest())
    return digest.hexdigest()[:16]


@dataclass(frozen=True)
class RunConfig:
    """What one run of the package needs to know: its ids, its inputs and where to write."""

    run_id: str
    migration_id: str
    source_id: str
    batch_id: str
    spec_version: int
    table_format: str
    landing: str | None  # the batch's landing folder; None makes bronze rebuild it
    sources: tuple[tuple[str, str, str], ...]  # (absolute path, manifest-relative path, sha256)
    run_dir: str
    blocked_tables: tuple[tuple[str, str], ...] = ()  # (table, why): drift blocks them
    parse_schema: str = CONTRACT_SCHEMA  # DRIFT_PARSE_SCHEMA on a drift run

    @property
    def staging(self) -> str:
        return str(PurePosixPath(self.run_dir) / "staging")


def render_config(config: RunConfig) -> bytes:
    """`config.yaml`, written with yaml.safe_dump so no value can break its structure."""
    data = {
        "run_id": config.run_id,
        "migration_id": config.migration_id,
        "source_id": config.source_id,
        "batch_id": config.batch_id,
        "spec_version": config.spec_version,
        "table_format": config.table_format,
        "landing": config.landing,
        "sources": [{"path": p, "relative": r, "sha256": s} for p, r, s in config.sources],
        "parse_schema": config.parse_schema,
        "blocked_tables": dict(config.blocked_tables),
        "run_dir": config.run_dir,
        "staging": config.staging,
    }
    return yaml.safe_dump(data, sort_keys=True, allow_unicode=True).encode()


def write_package(files: dict[str, bytes], target: Path) -> None:
    for name, data in files.items():
        path = target / name
        if not path.resolve().is_relative_to(target.resolve()):
            raise ValueError(f"package file {name} would land outside {target}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    run_sh = target / "run.sh"
    if run_sh.exists():
        run_sh.chmod(0o755)


def _format(name: str, text: str) -> str:
    """Format with the pinned ruff, isolated from any project configuration."""
    proc = subprocess.run(
        [find_ruff_bin(), "format", "--isolated", "--line-length", "100", "--stdin-filename", name],
        input=text,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ruff could not format generated {name}:\n{proc.stderr}\n{text}")
    return proc.stdout
