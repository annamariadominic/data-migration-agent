"""Code generation: a deterministic, standalone, injection-safe package (ADR-0012)."""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest

from dma import runtime
from dma.codegen import CODE_HASH_EXCLUDES, RunConfig, code_hash, generate_package, render_config
from dma.spec.models import MigrationSpec

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[1]
DEV_SPEC = REPO / "examples" / "specs" / "business_dev.json"
GOLDEN = REPO / "tests" / "golden" / "generated"

SCHEMA = {
    "type": "struct",
    "fields": [
        {"name": name, "type": kind, "nullable": True, "metadata": {}}
        for name, kind in [
            ("address", "string"),
            ("business_id", "string"),
            ("categories", "string"),
            ("city", "string"),
            ("is_open", "long"),
            ("latitude", "double"),
            ("longitude", "double"),
            ("name", "string"),
            ("postal_code", "string"),
            ("review_count", "long"),
            ("stars", "double"),
            ("state", "string"),
        ]
    ],
}

PACKAGE_FILES = {
    "README.md",
    "requirements.txt",
    "run.sh",
    "contract_schema.json",
    "run_pipeline.py",
    "bronze.py",
    "silver.py",
    "gold.py",
    "reconcile.py",
    "dma_runtime/VERSION",
    *(f"dma_runtime/{p.name}" for p in Path(runtime.__file__).parent.glob("*.py")),
}


def _spec(edit=None) -> MigrationSpec:
    data = json.loads(DEV_SPEC.read_text())
    if edit:
        edit(data)
    return MigrationSpec.model_validate(data)


def _config(**changes) -> RunConfig:
    data = dict(
        run_id="20261208T120000Z-abc123",
        migration_id="dev-abc123",
        source_id="dev-abc123",
        batch_id="0123456789abcdef",
        spec_version=1,
        table_format="delta",
        landing="/ws/batches/0123456789abcdef/landing",
        sources=(("/data/a.jsonl", "a.jsonl", "0" * 64),),
        run_dir="/ws/runs/20261208T120000Z-abc123",
    )
    return RunConfig(**{**data, **changes})


def test_the_package_holds_every_file_the_plan_lists():
    assert set(generate_package(_spec(), SCHEMA)) == PACKAGE_FILES


def test_generation_is_byte_identical_and_the_hash_ignores_run_config():
    first, second = generate_package(_spec(), SCHEMA), generate_package(_spec(), SCHEMA)
    assert first == second
    with_config = {**first, "config.yaml": render_config(_config())}
    other_run = {**first, "config.yaml": render_config(_config(run_id="other"))}
    assert CODE_HASH_EXCLUDES == {"config.yaml", "parse_schema.json"}
    assert code_hash(with_config) == code_hash(other_run) == code_hash(first)
    changed = generate_package(_spec(lambda d: d.update(spec_version=2)), SCHEMA)
    assert code_hash(changed) != code_hash(first)


def test_every_generated_python_file_compiles_and_never_imports_dma():
    own = {"bronze", "silver", "gold", "reconcile"}
    allowed = {"pyspark", "delta", "dma_runtime", "yaml", *own, *sys.stdlib_module_names}
    for name, data in generate_package(_spec(), SCHEMA).items():
        if not name.endswith(".py"):
            continue
        tree = ast.parse(data.decode(), filename=name)
        compile(tree, name, "exec")
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                roots = [node.module.split(".")[0]]
            else:
                continue
            assert set(roots) <= allowed, f"{name} imports {roots}"


def test_the_runtime_is_vendored_verbatim_with_a_version_file():
    from importlib import metadata

    files = generate_package(_spec(), SCHEMA)
    for path in Path(runtime.__file__).parent.glob("*.py"):
        assert files[f"dma_runtime/{path.name}"] == path.read_bytes()
    assert files["dma_runtime/VERSION"] == (
        f"runtime {runtime.VERSION}\nruff {metadata.version('ruff')}\n".encode()
    )


def test_each_mapping_has_a_traceability_comment_and_step_columns():
    silver = generate_package(_spec(), SCHEMA)["silver.py"].decode()
    assert "# m-011  is_open -> business.is_open  [approved by hand_written, spec v1]" in silver
    assert '"_m-011_s2"' in silver and "ops.to_boolean(" in silver


def test_a_mapping_that_cannot_execute_is_not_generated():
    def park(d):
        d["mappings"][1]["review"]["status"] = "needs_review"
        d["mappings"][2].update(source_paths=[], transform=[], unsupported="none")

    silver = generate_package(_spec(park), SCHEMA)["silver.py"].decode()
    assert "m-002" not in silver and "m-003" not in silver
    assert 'quality.OutputColumn("name", "string", None)' in silver


def test_hostile_names_and_literals_reach_the_code_only_as_literals():
    hostile_key = 'x`"); import os; os.system("boom") #\n"""'
    hostile_value = "'''\"\"\"\\\nimport os"

    def hostile(d):
        m = d["mappings"][1]
        m["source_paths"] = ["`" + hostile_key.replace("`", "``") + "`"]
        m["transform"] = [{"op": "trim"}, {"op": "null_if", "values": [hostile_value]}]
        m["review"]["reviewer"] = "me\nimport os"

    silver = generate_package(_spec(hostile), SCHEMA)["silver.py"].decode()
    tree = ast.parse(silver)
    imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} | {
        n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
    }
    assert imported == {"__future__", "pyspark.sql", "dma_runtime"}
    constants = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)}
    assert hostile_key in constants and hostile_value in constants
    calls = {ast.unparse(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    assert "os.system" not in calls


def test_the_package_matches_the_golden_files(request):
    files = {
        name: data
        for name, data in generate_package(_spec(), SCHEMA).items()
        if not (name.startswith("dma_runtime/") and name.endswith(".py"))
    }
    if request.config.getoption("--update-golden"):
        for stale in [p for p in GOLDEN.rglob("*") if p.is_file()]:
            if stale.relative_to(GOLDEN).as_posix() not in files:
                stale.unlink()
        for name, data in files.items():
            (GOLDEN / name).parent.mkdir(parents=True, exist_ok=True)
            (GOLDEN / name).write_bytes(data)
    on_disk = {
        p.relative_to(GOLDEN).as_posix(): p.read_bytes() for p in GOLDEN.rglob("*") if p.is_file()
    }
    assert on_disk == files, "regenerate with: uv run pytest tests/test_codegen.py --update-golden"


def test_run_config_is_yaml_holding_the_run_settings():
    import yaml

    config = yaml.safe_load(render_config(_config(landing=None)))
    assert config["run_id"] == "20261208T120000Z-abc123"
    assert config["landing"] is None
    source = {"path": "/data/a.jsonl", "relative": "a.jsonl", "sha256": "0" * 64}
    assert config["sources"] == [source]
    assert config["parse_schema"] == "contract_schema.json"
    assert config["blocked_tables"] == {}
    assert config["staging"] == "/ws/runs/20261208T120000Z-abc123/staging"


def test_a_drift_run_config_names_its_parse_schema_and_blocked_tables():
    import yaml

    drift = _config(
        parse_schema="parse_schema.json",
        blocked_tables=(("business_category", "categories was removed: remap it"),),
    )
    config = yaml.safe_load(render_config(drift))
    assert config["parse_schema"] == "parse_schema.json"
    assert config["blocked_tables"] == {"business_category": "categories was removed: remap it"}
    files = generate_package(_spec(), SCHEMA)
    drifted = {**files, "config.yaml": render_config(drift), "parse_schema.json": b"{}"}
    assert code_hash(drifted) == code_hash(files)


def test_rules_are_generated_with_literal_params_and_a_comment():
    silver = generate_package(_spec(), SCHEMA)["silver.py"].decode()
    flat = " ".join(silver.split())
    assert "# r-002 range on business.stars [quarantine, hand_written]" in flat
    assert 'quality.in_range(F.col("stars"), min=1.0, max=5.0, allow_null=True)' in flat
    assert 'quality.not_null(F.col("business_id"), allow_null=False)' in flat
    assert 'primary_key=("business_id",)' in flat and 'dedup_keys=("business_id",)' in flat


def test_entities_build_parents_first():
    def two_entities(d):
        entity = json.loads(json.dumps(d["design"]["entities"][0]))
        entity["name"] = "aaa_child"
        entity["foreign_keys"] = [
            {
                "name": "fk_business",
                "columns": ["business_id"],
                "ref_entity": "business",
                "ref_columns": ["business_id"],
            }
        ]
        d["design"]["entities"].append(entity)
        m = json.loads(json.dumps(d["mappings"][0]))
        m.update(mapping_id="m-100", target="aaa_child.business_id")
        d["mappings"].append(m)

    silver = generate_package(_spec(two_entities), SCHEMA)["silver.py"].decode()
    assert 'ORDER = ("business", "aaa_child")' in silver
    assert '"aaa_child": ("business",)' in silver


def test_each_gold_table_is_generated_as_a_plan_of_literals(tmp_path):
    import importlib

    from dma.codegen import write_package
    from dma.runtime import aggregate

    def renamed(d):
        d["design"]["gold"][0]["group_by"][0]["as"] = "region"

    write_package(generate_package(_spec(renamed), SCHEMA), tmp_path)
    sys.path.insert(0, str(tmp_path))
    try:
        gold = importlib.import_module("gold")
        plans = {name: gold.PLANS[name] for name in gold.TABLES}
    finally:
        sys.path.remove(str(tmp_path))
        for name in [n for n in sys.modules if n == "gold" or n.startswith("dma_runtime")]:
            del sys.modules[name]

    plan = plans["open_business_by_state"]
    assert (plan.name, plan.source, plan.group_by) == (
        "open_business_by_state",
        "business",
        (("business.state", "region"),),
    )
    assert plan.join is None
    assert [(f.column, f.op, f.value) for f in plan.filters] == [("business.is_open", "eq", True)]
    assert [(m.name, m.agg, m.column) for m in plan.measures] == [
        ("businesses", "count", None),
        ("total_reviews", "sum", "business.review_count"),
        ("avg_stars", "avg", "business.stars"),
    ]
    assert type(plan).__name__ == aggregate.GoldPlan.__name__


def test_the_readme_names_the_gold_tables_the_package_builds():
    readme = generate_package(_spec(), SCHEMA)["README.md"].decode()
    assert "| `gold.py` | One plan per gold table: `open_business_by_state` |" in readme
    assert "none yet" not in readme
    empty = generate_package(_spec(lambda d: d["design"].update(gold=[])), SCHEMA)["README.md"]
    assert "| `gold.py` | No gold tables in this spec |" in empty.decode()


def test_a_spec_without_gold_generates_no_gold_tables():
    gold = generate_package(_spec(lambda d: d["design"].update(gold=[])), SCHEMA)["gold.py"]
    assert "TABLES: tuple[str, ...] = ()" in gold.decode()


ORDERS_SPEC = Path(__file__).resolve().parents[1] / "examples" / "specs" / "orders_nested_dev.json"


def _orders(edit) -> str:
    data = json.loads(ORDERS_SPEC.read_text())
    edit(data["design"]["entities"][1]["row_source"])
    return generate_package(MigrationSpec.model_validate(data), SCHEMA)["silver.py"].decode()


def test_an_explode_pre_transform_is_checked_unless_its_null_is_intended():
    def parsed(source):
        source.update(
            path="notes[]",
            pre_transform={"op": "parse_embedded", "format": "json", "ddl": "array<string>"},
        )

    def field(source):
        source.update(path="meta[]", pre_transform={"op": "get_field", "path": ["items"]})

    checked = _orders(parsed)
    assert "transform_failed:row_source:parse_embedded" in checked
    assert "input=embedded.without_null_literal(" in checked and "import embedded" in checked
    assert "transform_failed:row_source" not in _orders(field)


def _entity(name, explode=None, refs=()):
    from dma.spec.models import Entity

    return Entity.model_validate(
        {
            "name": name,
            "row_source": {"kind": "explode", "path": explode} if explode else {"kind": "root"},
            "primary_key": ["id"],
            "foreign_keys": [
                {
                    "name": f"fk_{name}_{r}",
                    "columns": ["id"],
                    "ref_entity": r,
                    "ref_columns": ["id"],
                }
                for r in refs
            ],
            "columns": [{"name": "id", "type": "string", "nullable": False}],
        }
    )


def test_an_exploded_entity_is_owned_by_the_one_root_its_foreign_keys_reach():
    from dma.spec.rules import foreign_key_findings, owner

    entities = [
        _entity("customer"),
        _entity("order", refs=("customer",)),  # root to root: never owned, never propagates
        _entity("item", "items[]", ("order",)),
        _entity("item_note", "notes[]", ("item",)),  # through an exploded parent
        _entity("tag", "tags[]", ("item_note", "item", "order")),  # one root, many paths
    ]
    assert foreign_key_findings(entities) == []
    got = {e.name: owner(e, entities) for e in entities}
    assert got == {
        "customer": None,
        "order": None,
        "item": "order",
        "item_note": "order",
        "tag": "order",
    }


def test_an_exploded_entity_reaching_two_roots_is_refused_not_guessed():
    """A foreign key is not ownership: an order's items that also reference the order's
    customer must not follow the customer's dedup, which only says the customer repeats."""
    from dma.spec.rules import foreign_key_findings, owner

    entities = [
        _entity("customer"),
        _entity("order"),
        _entity("item", "items[]", ("order", "customer")),
        _entity("note", "notes[]", ("item",)),  # inherits the ambiguity
    ]
    findings = foreign_key_findings(entities)
    assert findings == [
        "entity item: its foreign keys reach more than one root entity (customer, order), "
        "so the record occurrence it belongs to is ambiguous; an exploded entity's foreign "
        "keys must lead to exactly one root entity, directly or through exploded entities "
        "(ADR-0022)",
        "entity note: its foreign keys reach more than one root entity (customer, order), "
        "so the record occurrence it belongs to is ambiguous; an exploded entity's foreign "
        "keys must lead to exactly one root entity, directly or through exploded entities "
        "(ADR-0022)",
    ]
    for ambiguous in entities[2:]:
        with pytest.raises(ValueError, match="more than one root entity"):
            owner(ambiguous, entities)


def test_the_generated_plan_names_its_owning_parents():
    silver = generate_package(
        MigrationSpec.model_validate(json.loads(ORDERS_SPEC.read_text())), SCHEMA
    )["silver.py"].decode()
    flat = " ".join(silver.split())
    assert 'owner="order",' in flat
    assert flat.count("owner=") == 1  # the root entity has none
