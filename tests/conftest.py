import json

import pytest
from design_helpers import mapping_measurements, measurements

from dma.spec.objective import ObjectiveDraft


def _stub_infer_schema(landing, out, batch_id):
    """Stands in for the infer_schema subprocess outside the spark tier: a contract with no
    fields, but counts and fingerprint consistent with the landing, as readiness checks."""
    import pyarrow.parquet as pq

    from dma.spec.fingerprint import schema_fingerprint
    from dma.workspace import write_json

    errors = pq.read_table(landing, columns=["_parse_error"]).column(0).to_pylist()
    unparseable = sum(e is not None for e in errors)
    write_json(
        out,
        {
            "batch_id": batch_id,
            "spark_schema": {"type": "struct", "fields": []},
            "fields": [],
            "schema_fingerprint": schema_fingerprint([]),
            "parseable_records": len(errors) - unparseable,
            "parse_error_records": unparseable,
        },
    )


@pytest.fixture(autouse=True)
def _no_spark_subprocess_outside_the_spark_tier(request, monkeypatch):
    """Registering a batch starts a JVM to infer its contract, and checking a design one to
    measure it; unit tests use stubs instead (every design check passes on 10 rows). Tests
    marked spark, e2e or live_llm run the real jobs."""
    if any(request.node.get_closest_marker(m) for m in ("spark", "e2e", "live_llm")):
        return
    monkeypatch.setattr("dma.service.batches.run_infer_schema", _stub_infer_schema)
    monkeypatch.setattr(
        "dma.service.design_validation.run_sample_execute",
        lambda raws, contract, design, skip: measurements(design),
    )
    monkeypatch.setattr(
        "dma.service.evidence.run_sample_execute",
        lambda raws, edges, schema, spec, requests, scoring: mapping_measurements(spec, requests),
    )
    # The stub stands for the Spark checks alone; representation_fit reads the profile, and
    # on these few-record sources it would report most columns too sparse. Tests of it call
    # it directly, or opt in at service level with the representation_fit marker.
    if request.node.get_closest_marker("representation_fit") is None:
        monkeypatch.setattr("dma.service.core.representation_fit", lambda *_: ())


_TYPES = {bool: "boolean", int: "bigint", float: "double", str: "string"}


def _flat_infer_schema(landing, out, batch_id):
    """A contract from flat records' top-level keys: enough lineage for drift, no Spark."""
    import json

    import pyarrow.parquet as pq

    from dma.spec.fingerprint import schema_fingerprint
    from dma.workspace import write_json

    rows = pq.read_table(landing, columns=["_raw", "_parse_error"]).to_pylist()
    records = [json.loads(r["_raw"]) for r in rows if r["_parse_error"] is None]
    types: dict[str, str] = {}
    holding: set[str] = set()
    for record in records:
        for key, value in record.items():
            if value is not None:
                types[key] = _TYPES[type(value)]
                holding.add(key)
            types.setdefault(key, "string")
    fields = [
        {"path": k, "type": t, "all_null": k not in holding} for k, t in sorted(types.items())
    ]
    write_json(
        out,
        {
            "batch_id": batch_id,
            "spark_schema": {"type": "struct", "fields": []},
            "fields": fields,
            "schema_fingerprint": schema_fingerprint(
                (f["path"], f["type"], f["all_null"]) for f in fields
            ),
            "parseable_records": len(records),
            "parse_error_records": len(rows) - len(records),
        },
    )


@pytest.fixture
def flat_contracts(monkeypatch):
    """Contracts from flat records' top-level keys in place of the unit-tier stub's empty ones."""
    monkeypatch.setattr("dma.service.batches.run_infer_schema", _flat_infer_schema)


@pytest.fixture(scope="session")
def spark():
    """One Spark session for the whole run, built by the runtime factory (ADR-0014)."""
    from dma.runtime.session import build_session

    session = build_session(app_name="dma-tests", master="local[2]", table_format="delta")
    yield session
    session.stop()


@pytest.fixture(autouse=True)
def _released_spark_cache(request):
    """Unpersist what a test cached in the shared session, as the generated runner releases
    each build: frames left cached across hundreds of tests slow every later query."""
    yield
    if "spark" in request.fixturenames:
        request.getfixturevalue("spark").catalog.clearCache()


@pytest.fixture
def hand_written_spec() -> dict:
    """A minimal hand-written spec: only the P0-thin fields, everything else defaulted."""
    return {
        "spec_version": 1,
        "origin": "hand_written",
        "source": {
            "source_id": "fixture",
            "record_format": "jsonl",
            "contract_id": "c-1",
            "schema_fingerprint": "abc123",
        },
        "design": {
            "design_version": 1,
            "entities": [
                {
                    "name": "business",
                    "row_source": {"kind": "root"},
                    "grain": "one row per business",
                    "primary_key": ["business_id"],
                    "dedup": {},
                    "columns": [
                        {"name": "business_id", "type": "string", "nullable": False},
                        {"name": "stars", "type": "double"},
                        {"name": "is_open", "type": "boolean"},
                        {"name": "city", "type": "string"},
                    ],
                },
                {
                    "name": "business_category",
                    "row_source": {"kind": "explode", "path": "categories[]"},
                    "primary_key": ["business_id", "category"],
                    "columns": [
                        {"name": "business_id", "type": "string", "nullable": False},
                        {"name": "category", "type": "string", "nullable": False},
                    ],
                },
            ],
            "gold": [
                {
                    "name": "stars_by_city",
                    "source": "business",
                    "filters": [{"column": "business.is_open", "op": "eq", "value": True}],
                    "group_by": [{"column": "business.city"}],
                    "measures": [{"name": "n", "agg": "count"}],
                }
            ],
        },
        "mappings": [
            {
                "mapping_id": "m-001",
                "target": "business.business_id",
                "design_version": 1,
                "source_paths": ["business_id"],
                "review": {"status": "approved", "reviewer": "hand_written"},
            },
            {
                "mapping_id": "m-002",
                "target": "business.stars",
                "design_version": 1,
                "source_paths": ["`Stars-Raw`"],
                "transform": [{"op": "trim"}, {"op": "cast", "to": "double"}],
                "review": {"status": "approved", "reviewer": "hand_written"},
            },
            {
                "mapping_id": "m-003",
                "target": "business.is_open",
                "design_version": 1,
                "source_paths": ["is_open"],
                "transform": [{"op": "null_if", "values": ["", "n/a"]}, {"op": "to_boolean"}],
                "review": {"status": "approved", "reviewer": "hand_written"},
            },
        ],
        "rules": [
            {
                "rule_id": "r-001",
                "target": "business.stars",
                "kind": "range",
                "params": {"min": 0, "max": 5},
                "severity": "quarantine",
                "allow_null": True,
            }
        ],
        "source_dispositions": [
            {"path": "hours", "status": "unsupported", "reason": "struct-to-rows is P1"}
        ],
    }


@pytest.fixture
def config_path(tmp_path):
    """A dma.yaml whose workspace and data_dir point into a temp folder."""
    import re
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "dma.yaml").read_text()
    for key, folder in (("workspace", "ws"), ("data_dir", "datadir")):
        line = f"{key}: {tmp_path / folder}"  # inserted literally: Windows paths hold backslashes
        text, swaps = re.subn(rf"^{key}:.*$", lambda _, line=line: line, text, flags=re.M)
        assert swaps == 1, f"dma.yaml has no single top-level {key} line"
    dev_spec = Path(__file__).resolve().parents[1] / "examples" / "specs" / "business_dev.json"
    line = f"dev_spec: {dev_spec}"
    text, swaps = re.subn(r"^dev_spec:.*$", lambda _: line, text, flags=re.M)
    assert swaps == 1, "dma.yaml has no single top-level dev_spec line"
    (tmp_path / "datadir").mkdir()
    path = tmp_path / "dma.yaml"
    path.write_text(text)
    return path


@pytest.fixture
def service(config_path):
    from dma.service import open_service

    return open_service(config_path)


def pytest_addoption(parser):
    parser.addoption(
        "--update-golden",
        action="store_true",
        default=False,
        help="rewrite tests/golden/ from the current code generator",
    )


def run_job_inline(settings, migration_id, job_id):
    """Stands in for the detached runner: runs the job in this process, so monkeypatched
    transports answer it, and returns this process's PID."""
    import os

    from dma.service import Service

    Service(settings).run_job(migration_id, job_id)
    return os.getpid()


@pytest.fixture
def inline_jobs(monkeypatch):
    """Jobs run to the end inside `start_job`, as if the runner were instant."""
    monkeypatch.setattr("dma.service.jobs.spawn_runner", run_job_inline)


# --- a designed migration, for L3 and L4 service tests ------------------------------------

DESIGN_DATA = (
    b'{"order_id": "o1", "customer": {"name": "A", "tier": null}, "placed_at": "2026-01-01",'
    b' "tags": "x,y", "items": [{"sku": "s1", "qty": 2}], "Meta": "{}"}\n'
)
DESIGN_DRAFT = ObjectiveDraft(
    statement="Track orders", inferred=False, key_questions=("How many items per customer?",)
)


@pytest.fixture
def designed_migration(config_path, monkeypatch):
    """A migration with one upload, a confirmed objective and an L2 design (checked unless
    `checked=False`); `script` answers the LLM calls after L2. `.build` makes the service."""
    from design_helpers import FIELDS, WithVerifier, proposal

    from dma.config import Settings, load_config
    from dma.llm import ScriptedTransport
    from dma.service import Service, Upload
    from dma.spec.fingerprint import schema_fingerprint

    def infer(landing, out, batch_id):
        contract = {
            "batch_id": batch_id,
            "spark_schema": {"type": "struct", "fields": []},
            "fields": [{"path": f.path, "type": f.type, "all_null": f.all_null} for f in FIELDS],
            "schema_fingerprint": schema_fingerprint((f.path, f.type, f.all_null) for f in FIELDS),
            "parseable_records": 1,
            "parse_error_records": 0,
        }
        out.write_text(json.dumps(contract))

    monkeypatch.setattr("dma.service.batches.run_infer_schema", infer)

    def build(script, *, mode="prefer_cache", counts=None, checked=True, verdicts=None):
        transport = WithVerifier(ScriptedTransport(script), verdicts)
        transports = {"anthropic": transport, "openai": transport}
        loaded = load_config(config_path, env_file=None)
        # one L4 call at a time, so the scripted answers meet the entities in order
        config = loaded.config.model_copy(update={"cache_mode": mode, "max_parallel_calls": 1})
        settings = Settings(config=config, secrets=loaded.secrets)
        service = Service(settings, transports=transports)
        monkeypatch.setattr("dma.service.core.default_transports", lambda *_: transports)
        if counts is not None:
            monkeypatch.setattr(
                "dma.service.design_validation.run_sample_execute",
                lambda raws, contract, design, skip: counts(design),
            )
        return service, transport

    def migration(script, *, design=None, **kwargs):
        service, transport = build([design or proposal(), *script], **kwargs)
        m = service.create_migration("map")
        service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=DESIGN_DATA)])
        service.confirm_objective(m.migration_id, DESIGN_DRAFT)
        service.design_silver(m.migration_id)
        if kwargs.get("checked", True):
            service.check_design(m.migration_id)
        return service, m.migration_id, transport

    migration.build = build
    return migration
