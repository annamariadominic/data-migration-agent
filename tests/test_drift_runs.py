"""Drift runs (issue #25, ADR-0019): the run-specific parse schema, readiness against the code's
contract, and the refusal of an incompatible batch."""

from __future__ import annotations

import json

import pytest

from dma.service import SpecNotReady, Upload
from dma.service.drift import parse_schema
from dma.service.models import ContractField, DriftReport, PathChange, SourceContract

pytestmark = pytest.mark.unit


def _field(name: str, kind) -> dict:
    return {"name": name, "type": kind, "nullable": True, "metadata": {}}


def _struct(*fields: dict) -> dict:
    return {"type": "struct", "fields": list(fields)}


def _array(element) -> dict:
    return {"type": "array", "elementType": element, "containsNull": True}


def _contract(batch_id: str, schema: dict) -> SourceContract:
    return SourceContract(
        batch_id=batch_id,
        spark_schema=schema,
        fields=(ContractField(path="x", type="string", all_null=False),),
        schema_fingerprint=batch_id,
        parseable_records=1,
        parse_error_records=0,
    )


def _report(*changes: tuple[str, str]) -> DriftReport:
    return DriftReport(
        batch_id="c2",
        baseline_batch_id="c1",
        spec_version=1,
        schema_fingerprint="c2",
        baseline_fingerprint="c1",
        verdict="compatible",
        changes=tuple(
            PathChange(path=p, change=c, old_type="x", new_type="y", impact="none")  # type: ignore[arg-type]
            for p, c in changes
        ),
    )


C1 = _struct(
    _field("business_id", "string"),
    _field("is_open", "long"),
    _field("legacy", "string"),  # all-null in C1
    _field("stars", "double"),
    _field("items", _array(_struct(_field("qty", "long"), _field("sku", "string")))),
)
C2 = _struct(
    _field("business_id", "string"),
    _field("is_open", "double"),
    _field("legacy", _struct(_field("code", "long"))),
    _field("new_field", "string"),
    _field("stars", "string"),
    _field("items", _array(_struct(_field("qty", "double"), _field("sku", "string")))),
)


def test_the_parse_schema_is_the_approved_contract_with_widened_types_applied():
    report = _report(
        ("is_open", "widened"),
        ("legacy", "widened"),
        ("items[].qty", "widened"),
        ("stars", "type_changed"),
        ("new_field", "added"),
    )
    schema = parse_schema(_contract("c1", C1), _contract("c2", C2), report)

    by_name = {f["name"]: f["type"] for f in schema["fields"]}
    assert list(by_name) == ["business_id", "is_open", "legacy", "stars", "items"]  # C1's paths
    assert by_name["is_open"] == "double"
    assert by_name["legacy"] == _struct(_field("code", "long"))  # all-null to a struct
    assert by_name["items"]["elementType"]["fields"][0] == _field("qty", "double")
    assert by_name["stars"] == "double"  # a type change keeps C1's type: its tables are blocked
    assert "new_field" not in by_name  # added paths are unmapped


def test_without_widened_paths_the_parse_schema_is_the_approved_contract():
    schema = parse_schema(
        _contract("c1", C1), _contract("c2", C2), _report(("stars", "type_changed"))
    )
    assert schema == C1


def test_building_the_parse_schema_leaves_both_contracts_unchanged():
    before = json.dumps(C1, sort_keys=True), json.dumps(C2, sort_keys=True)
    parse_schema(_contract("c1", C1), _contract("c2", C2), _report(("items[].qty", "widened")))
    assert (json.dumps(C1, sort_keys=True), json.dumps(C2, sort_keys=True)) == before


def test_a_quoted_key_is_found_by_its_name():
    c1 = _struct(_field("ship-to", _struct(_field("Post Code", "long"))))
    c2 = _struct(_field("ship-to", _struct(_field("Post Code", "double"))))
    schema = parse_schema(
        _contract("c1", c1), _contract("c2", c2), _report(("`ship-to`.`Post Code`", "widened"))
    )
    assert schema == c2


def test_a_widened_path_missing_from_a_schema_is_refused_not_skipped():
    with pytest.raises(ValueError, match="widened path absent"):
        parse_schema(_contract("c1", C1), _contract("c2", C2), _report(("absent", "widened")))


# --- the service: readiness and the run's config, with the package faked at the process boundary


def _lines(*records: dict) -> bytes:
    return b"".join(json.dumps(r).encode() + b"\n" for r in records)


BUSINESSES = [
    {
        "business_id": f"b{i}",
        "name": f"Shop {i}",
        "address": f"{i} Main St",
        "city": "Reno",
        "state": "NV",
        "postal_code": "89501",
        "latitude": 39.5,
        "longitude": -119.8,
        "stars": 4.5,
        "review_count": str(10 + i),
        "is_open": 1,
        "categories": "Pizza, Bars",
    }
    for i in range(5)
]


def _approved(service):
    """A migration whose approved dev spec is pinned to a batch of BUSINESSES."""
    m = service.create_migration("drift")
    first = service.register_uploads(
        m.migration_id, [Upload(name="a.jsonl", data=_lines(*BUSINESSES))]
    )
    service.use_dev_spec(m.migration_id, first.batch_id)
    assert service.check_readiness(m.migration_id, first.batch_id) == []
    return m.migration_id, first.batch_id


def _batch(service, migration_id, records) -> str:
    batch = service.register_uploads(migration_id, [Upload(name="b.jsonl", data=_lines(*records))])
    return batch.batch_id


@pytest.fixture
def fake_runs(monkeypatch):
    """Replace the package's subprocess with one that publishes nothing and reports success."""
    import subprocess

    from dma.service import runs as runs_module

    def fake(package):
        (package.parent / "report.json").write_text(
            json.dumps(
                {
                    "run_id": package.parent.name,
                    "batch_id": "x",
                    "spec_version": 1,
                    "status": "published",
                    "exit_code": 0,
                    "tables": {},
                }
            )
        )
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(runs_module, "_run_package", fake)


uses_flat_contracts = pytest.mark.usefixtures("flat_contracts")


@uses_flat_contracts
def test_an_incompatible_batch_is_refused_before_any_run_folder_exists(service):
    migration_id, _ = _approved(service)
    renamed = [
        {("rating_value" if k == "stars" else k): v for k, v in r.items()} for r in BUSINESSES
    ]
    batch_id = _batch(service, migration_id, renamed)

    findings = service.check_readiness(migration_id, batch_id)
    assert findings == [
        f"batch {batch_id} is incompatible with spec v1: root entity business is blocked"
    ]
    with pytest.raises(SpecNotReady, match="root entity business is blocked"):
        service.run_pipeline(migration_id, batch_id)
    assert service.list_runs(migration_id) == []


@uses_flat_contracts
def test_a_compatible_drift_batch_is_checked_against_the_pinned_contract(service):
    migration_id, _ = _approved(service)
    batch_id = _batch(service, migration_id, [{**r, "loyalty_tier": "gold"} for r in BUSINESSES])

    report = service.get_drift_report(migration_id, batch_id)
    assert report is not None and report.verdict == "compatible"
    assert service.check_readiness(migration_id, batch_id) == []


@uses_flat_contracts
def test_a_drift_run_reuses_the_code_with_blocked_tables_and_its_own_parse_schema(
    service, fake_runs
):
    import yaml

    migration_id, first = _approved(service)
    batch_id = _batch(service, migration_id, [{**r, "loyalty_tier": "gold"} for r in BUSINESSES])

    plain = service.run_pipeline(migration_id, first)
    drift = service.run_pipeline(migration_id, batch_id)

    assert drift.code_hash == plain.code_hash
    ws = service.workspace
    plain_pkg = ws.run_dir(migration_id, plain.run_id) / "generated"
    drift_pkg = ws.run_dir(migration_id, drift.run_id) / "generated"
    plain_config = yaml.safe_load((plain_pkg / "config.yaml").read_text())
    drift_config = yaml.safe_load((drift_pkg / "config.yaml").read_text())
    assert plain_config["blocked_tables"] == {}
    assert plain_config["parse_schema"] == "contract_schema.json"
    assert not (plain_pkg / "parse_schema.json").exists()
    assert drift_config["blocked_tables"] == {}  # compatible: nothing blocked
    assert drift_config["parse_schema"] == "parse_schema.json"
    baseline = service.get_contract(migration_id, first)
    assert json.loads((drift_pkg / "parse_schema.json").read_text()) == baseline.spark_schema
    # the code itself, contract schema included, is the approved contract's
    assert (drift_pkg / "contract_schema.json").read_bytes() == (
        plain_pkg / "contract_schema.json"
    ).read_bytes()


@uses_flat_contracts
def test_a_drift_run_uses_the_latest_approved_spec(service):
    migration_id, first = _approved(service)
    service.use_dev_spec(migration_id, first)  # v2, also approved and pinned to the same batch
    batch_id = _batch(service, migration_id, [{**r, "loyalty_tier": "gold"} for r in BUSINESSES])

    assert service.check_readiness(migration_id, batch_id, spec_version=1) == [
        f"drift is measured against the latest approved spec v2, not v1; run v2 on batch {batch_id}"
    ]
    assert service.check_readiness(migration_id, batch_id) == []
