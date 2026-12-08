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
from dma.spec.models import Entity, Mapping, MigrationSpec, QualityRule, executable_mappings
from dma.spec.operators import REGISTRY
from dma.spec.paths import SpecPath
from dma.spec.rules import RANGE_BOUNDS, ROW_RULES, TABLE_RULES, build_order, parents

CODE_HASH_EXCLUDES = frozenset({"config.yaml", "parse_schema.json"})
CONTRACT_SCHEMA = "contract_schema.json"  # the batch contract's Spark schema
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
    input: str
    output: str
    reason: str  # transform_failed:<mapping_id>:<op>
    column: str  # the target column the chain fills


@dataclass(frozen=True)
class MappingPlan:
    comment: str
    steps: tuple[Step, ...]
    checks: tuple[FailureCheck, ...]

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
class EntityPlan:
    name: str
    mappings: tuple[MappingPlan, ...]
    columns: tuple[OutputColumn, ...]
    row_rules: tuple[RulePlan, ...]
    table_rules: tuple[RulePlan, ...]
    primary_key: tuple[str, ...]
    dedup_keys: tuple[str, ...] | None
    parents: tuple[str, ...]

    @property
    def checks(self) -> tuple[FailureCheck, ...]:
        return tuple(c for m in self.mappings for c in m.checks)


def _source_expr(path: SpecPath) -> str:
    """`F.col("_parsed")[key][key]...`: indexed by segment, never a dotted string (ADR-0007)."""
    return 'F.col("_parsed")' + "".join(f"[{literal(seg)}]" for seg in path.segments)


def _mapping_plan(spec: MigrationSpec, mapping: Mapping) -> MappingPlan:
    prefix = f"_{mapping.mapping_id}_s"
    steps = [Step(f"{prefix}0", _source_expr(mapping.source_paths[0]))]
    checks = []
    for n, call in enumerate(mapping.transform, start=1):
        args = call.model_dump(exclude={"op"})
        call_args = ", ".join(
            [f"F.col({literal(steps[-1].column)})"] + [f"{k}={literal(v)}" for k, v in args.items()]
        )
        steps.append(Step(f"{prefix}{n}", f"ops.{call.op}({call_args})"))
        if not REGISTRY[call.op].intentional_null:
            reason = f"transform_failed:{mapping.mapping_id}:{call.op}"
            column = mapping.target.split(".")[1]
            checks.append(FailureCheck(steps[-2].column, steps[-1].column, reason, column))
    review = mapping.review
    note = (
        f"{mapping.mapping_id}  {', '.join(str(p) for p in mapping.source_paths)} -> "
        f"{mapping.target}  [{review.status} by {review.reviewer or 'unknown'}, "
        f"spec v{spec.spec_version}]"
    )
    return MappingPlan(comment(note), tuple(steps), tuple(checks))


def _entity_plan(spec: MigrationSpec, entity: Entity) -> EntityPlan:
    # The one spec value written as code rather than a literal: it names `build_<entity>`.
    # The spec's Name type allows only [a-z_][a-z0-9_]*; refuse anything else outright.
    if not (entity.name.isidentifier() and entity.name.isascii()):
        raise ValueError(f"entity name {entity.name!r} is not a Python identifier")
    mine = [m for m in executable_mappings(spec) if m.target.split(".")[0] == entity.name]
    plans = {m.target.split(".")[1]: _mapping_plan(spec, m) for m in mine}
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


def _column(ref: str) -> str:
    """`entity.column` to `column`: at P0-thin every reference is to the source entity."""
    return ref.split(".")[1]


def _gold_plan(table: GoldTable) -> GoldTablePlan:
    note = f"{table.name}  from {table.source}"
    if table.description:
        note += f": {table.description}"
    return GoldTablePlan(
        table.name,
        table.source,
        comment(note),
        tuple(GoldFilterPlan(_column(f.column), f.op, f.value) for f in table.filters),
        tuple((_column(g.column), g.as_ or _column(g.column)) for g in table.group_by),
        tuple(
            GoldMeasurePlan(m.name, m.agg, _column(m.column) if m.column else None)
            for m in table.measures
        ),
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
        "parse_schema": CONTRACT_SCHEMA,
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
