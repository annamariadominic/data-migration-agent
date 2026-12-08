"""Execution readiness: what must hold before a spec runs on a batch (issue #8)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from dma.service.models import Batch, ContractField, SourceContract
from dma.service.readiness import readiness_findings
from dma.spec.fingerprint import schema_fingerprint
from dma.spec.models import MigrationSpec

pytestmark = pytest.mark.unit

DEV_SPEC = Path(__file__).resolve().parents[1] / "examples" / "specs" / "business_dev.json"
FIELDS = {
    "business_id": "string",
    "name": "string",
    "address": "string",
    "city": "string",
    "state": "string",
    "postal_code": "string",
    "latitude": "double",
    "longitude": "double",
    "stars": "double",
    "review_count": "bigint",
    "is_open": "bigint",
    "categories": "string",
    "attributes": "struct",
    "tags": "array",
    "tags[]": "string",
}


def _contract(fields=FIELDS, **changes) -> SourceContract:
    entries = [ContractField(path=p, type=t, all_null=False) for p, t in sorted(fields.items())]
    data = {
        "batch_id": "0123456789abcdef",
        "spark_schema": {"type": "struct", "fields": []},
        "fields": entries,
        "schema_fingerprint": schema_fingerprint((f.path, f.type, f.all_null) for f in entries),
        "parseable_records": 9,
        "parse_error_records": 1,
    }
    return SourceContract(**{**data, **changes})


def _batch(**changes) -> Batch:
    data = {
        "migration_id": "dev-abc123",
        "batch_id": "0123456789abcdef",
        "record_format": "jsonl",
        "files": (),
        "record_count": 10,
        "parse_error_count": 1,
        "created_at": datetime(2026, 12, 8, tzinfo=UTC),
    }
    return Batch(**{**data, **changes})


def _spec(edit=None) -> MigrationSpec:
    data = json.loads(DEV_SPEC.read_text())
    data["source"] = {
        "source_id": "dev-abc123",
        "contract_id": "0123456789abcdef",
        "schema_fingerprint": _contract().schema_fingerprint,
    }
    if edit:
        edit(data)
    return MigrationSpec.model_validate(data)


def _findings(spec=None, batch=None, contract=None) -> list[str]:
    return readiness_findings(
        spec or _spec(),
        batch=batch or _batch(),
        contract=contract or _contract(),
        source_id="dev-abc123",
    )


def _mapping(data, mapping_id):
    return next(m for m in data["mappings"] if m["mapping_id"] == mapping_id)


def test_the_dev_spec_is_ready_on_a_matching_batch():
    assert _findings() == []


def _has(findings, text):
    assert any(text in f for f in findings), findings


# --- the contract and the manifest ------------------------------------------------------------


def test_the_contract_must_belong_to_the_batch():
    _has(_findings(contract=_contract(batch_id="fedcba9876543210")), "belongs to batch")


def test_contract_counts_must_match_the_manifest():
    _has(_findings(batch=_batch(record_count=11)), "record count")
    _has(_findings(batch=_batch(parse_error_count=2)), "parse error count")


def test_contract_paths_must_be_unique_and_the_fingerprint_must_match_its_fields():
    duplicated = _contract()
    duplicated = duplicated.model_copy(update={"fields": duplicated.fields * 2})
    _has(_findings(contract=duplicated), "duplicate contract path")
    _has(_findings(contract=_contract(schema_fingerprint="0" * 16)), "fingerprint")


def test_the_spec_must_be_pinned_to_this_source_and_contract():
    other_source = _spec(lambda d: d["source"].update(source_id="other-abc123"))
    _has(_findings(spec=other_source), "source")
    changed = dict(FIELDS, new_field="string")
    _has(_findings(contract=_contract(fields=changed)), "pinned to contract")


# --- the spec ---------------------------------------------------------------------------------


def test_the_spec_needs_final_approval():
    _has(_findings(spec=_spec(lambda d: d.update(status="in_review"))), "final approval")


def test_a_stale_design_version_is_rejected():
    def stale(d):
        d["design"]["design_version"] = 2

    _has(_findings(spec=_spec(stale)), "design version 1")


def test_duplicate_and_unknown_targets_are_rejected():
    def duplicate(d):
        _mapping(d, "m-002")["target"] = "business.business_id"

    def unknown(d):
        _mapping(d, "m-002")["target"] = "business.nickname"

    _has(_findings(spec=_spec(duplicate)), "business.business_id is filled by m-001, m-002")
    _has(_findings(spec=_spec(unknown)), "business.nickname is not a column of the design")


def test_source_paths_must_exist_in_the_contract():
    def missing(d):
        _mapping(d, "m-002")["source_paths"] = ["`Name`"]

    _has(_findings(spec=_spec(missing)), "`Name` is not in the contract")


def test_an_unsupported_mapping_is_never_executed():
    def unsupported(d):
        m = _mapping(d, "m-002")
        m.update(source_paths=[], transform=[], unsupported="no representable source")

    assert _findings(spec=_spec(unsupported)) == []  # it is simply not run


def test_operator_chains_must_type_check_and_end_in_the_column_type():
    def wrong_input(d):
        _mapping(d, "m-011")["transform"] = [{"op": "to_boolean"}]  # is_open is bigint

    def wrong_output(d):
        _mapping(d, "m-010")["transform"] = [{"op": "cast", "to": "string"}]  # review_count

    _has(_findings(spec=_spec(wrong_input)), "m-011: step 1: to_boolean does not accept bigint")
    _has(_findings(spec=_spec(wrong_output)), "m-010 produces string, but business.review_count")


def test_features_of_later_tickets_are_refused_not_ignored():
    def explode(d):
        d["design"]["entities"][0]["row_source"] = {"kind": "explode", "path": "tags[]"}

    def gold(d):
        d["design"]["gold"] = [
            {"name": "n", "source": "business", "measures": [{"name": "n", "agg": "count"}]}
        ]

    _has(_findings(spec=_spec(explode)), "explode")
    _has(_findings(spec=_spec(gold)), "gold")


def test_column_names_may_not_take_reserved_metadata_names():
    def reserved(d):
        d["design"]["entities"][0]["columns"].append({"name": "_ingest_id", "type": "string"})

    _has(_findings(spec=_spec(reserved)), "_ingest_id")


def test_an_entity_may_not_take_the_bronze_table_name():
    def bronze(d):
        d["design"]["entities"][0]["name"] = "bronze"
        for m in d["mappings"]:
            m["target"] = m["target"].replace("business.", "bronze.", 1)

    _has(_findings(spec=_spec(bronze)), "bronze table")


def test_an_entity_needs_an_executable_mapping_and_known_key_columns():
    def none_runs(d):
        for m in d["mappings"]:
            m["review"]["status"] = "needs_review"

    def bad_key(d):
        d["design"]["entities"][0]["dedup"] = {"keys": ["nope"]}

    _has(_findings(spec=_spec(none_runs)), "no executable mapping")
    _has(_findings(spec=_spec(bad_key)), "nope")


def test_element_paths_need_an_explode_entity():
    def element(d):
        m = _mapping(d, "m-012")
        m.update(source_paths=["tags[]"], transform=[])
        d["design"]["entities"][0]["columns"][-1]["type"] = "string"

    _has(_findings(spec=_spec(element)), "tags[] reaches into an array")


def test_key_and_non_nullable_columns_must_be_filled():
    def unmapped_key(d):
        _mapping(d, "m-001")["review"]["status"] = "needs_review"

    def unmapped_required(d):
        d["design"]["entities"][0]["columns"][1]["nullable"] = False  # name
        _mapping(d, "m-002")["review"]["status"] = "rejected"

    _has(_findings(spec=_spec(unmapped_key)), "business.business_id is a key or non-nullable")
    _has(_findings(spec=_spec(unmapped_required)), "business.name is a key or non-nullable")


def test_a_failed_design_validation_blocks_unless_overridden():
    def failed(d):
        d["design"]["validation"] = {"status": "failed", "findings": ["stars out of range"]}

    def overridden(d):
        d["design"]["validation"] = {"status": "overridden", "reason": "known", "who": "me"}

    _has(_findings(spec=_spec(failed)), "failed its data checks")
    assert _findings(spec=_spec(overridden)) == []


def test_rules_and_foreign_keys_are_refused_until_they_are_built():
    def ruled(d):
        d["rules"] = [
            {
                "rule_id": "r-001",
                "target": "business.business_id",
                "kind": "not_null",
                "severity": "quarantine",
            }
        ]

    def keyed(d):
        d["design"]["entities"][0]["foreign_keys"] = [
            {
                "name": "fk_self",
                "columns": ["business_id"],
                "ref_entity": "business",
                "ref_columns": ["business_id"],
            }
        ]

    _has(_findings(spec=_spec(ruled)), "quality rules are enforced from #9")
    _has(_findings(spec=_spec(keyed)), "foreign keys are checked from #9")
