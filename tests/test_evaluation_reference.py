"""The reference suite's formats and record-occurrence resolution (ADR-0021)."""

from __future__ import annotations

import hashlib

import pytest
from pydantic import ValidationError

from dma.evaluation.occurrences import UnresolvedOccurrence, resolve, resolve_in_batch
from dma.evaluation.reference import (
    DriftScenarios,
    Faults,
    GoldenRecords,
    RecordOccurrence,
    ReferenceDesign,
    ReferenceMappings,
    ReferenceSuite,
    required_ops,
)
from dma.service import Upload

pytestmark = pytest.mark.unit

SHA = "a" * 64

DESIGN = {
    "origin": "reference",
    "design": {
        "design_version": 1,
        "entities": [
            {
                "name": "shop",
                "row_source": {"kind": "root"},
                "primary_key": ["shop_id"],
                "columns": [
                    {"name": "shop_id", "type": "string", "nullable": False},
                    {"name": "rating", "type": "double"},
                ],
            }
        ],
    },
}
MAPPINGS = {
    "design_version": 1,
    "mappings": [
        {
            "id": "rm-001",
            "target": "shop.shop_id",
            "source_paths": ["id"],
            "transform_class": ["identity"],
        },
        {"id": "rm-002", "target": "shop.rating", "no_match": True},
    ],
}
FAULTS = {
    "seed": 7,
    "faults": [
        {
            "id": f"f-00{i}",
            "category": c,
            "source_path": "id",
            "records": 2,
            "injection": {"kind": k, **({"value": "x"} if k == "set_value" else {})},
            "target": "shop.shop_id",
            "expected_rule": r,
            "expected_outcome": "quarantined",
        }
        for i, (c, k, r) in enumerate(
            [
                ("out_of_range", "set_value", "range"),
                ("null_required", "set_null", "not_null"),
                ("duplicate_key", "duplicate_record", "unique"),
                ("unparseable", "set_value", "parse"),
            ],
            start=1,
        )
    ],
}
DRIFT = {
    "scenarios": [
        {
            "id": "d-001",
            "kind": "added_field",
            "expected_verdict": "compatible",
            "perturbation": {"op": "add_field", "path": "extra", "value": 1},
        },
        {
            "id": "d-002",
            "kind": "renamed_field",
            "expected_verdict": "requires_remap",
            "perturbation": {"op": "rename_field", "path": "id", "to": "ident"},
            "expected_blocked_tables": ["shop"],
        },
        {
            "id": "d-003",
            "kind": "number_as_string",
            "expected_verdict": "requires_remap",
            "perturbation": {"op": "stringify", "path": "id"},
        },
    ]
}


def _suite() -> ReferenceSuite:
    return ReferenceSuite(
        design=ReferenceDesign.model_validate(DESIGN),
        mappings=ReferenceMappings.model_validate(MAPPINGS),
        faults=Faults.model_validate(FAULTS),
        drift=DriftScenarios.model_validate(DRIFT),
    )


def test_a_consistent_suite_has_no_findings():
    assert _suite().findings() == []


def test_findings_name_targets_and_tables_the_design_lacks():
    bad = {**MAPPINGS, "mappings": [{**MAPPINGS["mappings"][0], "target": "shop.nope"}]}
    suite = _suite().model_copy(update={"mappings": ReferenceMappings.model_validate(bad)})
    drift = {"scenarios": [{**s, "expected_blocked_tables": ["ghost"]} for s in DRIFT["scenarios"]]}
    suite = suite.model_copy(update={"drift": DriftScenarios.model_validate(drift)})
    findings = suite.findings()
    assert "rm-001: target shop.nope is not in the reference design" in findings
    assert any("blocked table ghost is unknown" in f for f in findings)


def test_reference_design_must_say_origin_reference():
    with pytest.raises(ValidationError):
        ReferenceDesign.model_validate({**DESIGN, "origin": "agent"})


def test_no_match_takes_no_paths_and_a_match_needs_a_class():
    with pytest.raises(ValidationError, match="no_match"):
        ReferenceMappings.model_validate(
            {
                "design_version": 1,
                "mappings": [
                    {"id": "rm-001", "target": "a.b", "no_match": True, "source_paths": ["x"]}
                ],
            }
        )
    with pytest.raises(ValidationError, match="transform class"):
        ReferenceMappings.model_validate(
            {
                "design_version": 1,
                "mappings": [{"id": "rm-001", "target": "a.b", "source_paths": ["x"]}],
            }
        )


def test_every_fault_category_and_drift_kind_is_required():
    with pytest.raises(ValidationError, match="unparseable"):
        Faults.model_validate({**FAULTS, "faults": FAULTS["faults"][:3]})
    with pytest.raises(ValidationError, match="number_as_string"):
        DriftScenarios.model_validate({"scenarios": DRIFT["scenarios"][:2]})


def test_classes_combine_their_required_operators():
    assert required_ops(["identity"]) == frozenset()
    assert required_ops(["parse_embedded", "get_field"]) == {"parse_embedded", "get_field"}


def test_golden_records_reference_one_frozen_file_by_position():
    record = {
        "occurrence": {"file_sha256": SHA, "position": "L000002"},
        "case": "c",
        "expected": {"shop": [{"disposition": "loaded", "values": {"rating": "*"}}]},
    }
    golden = GoldenRecords.model_validate(
        {
            "design_version": 1,
            "source_file": "f.jsonl",
            "source_file_sha256": SHA,
            "records": [record],
        }
    )
    assert _suite().findings([golden]) == []
    other = {**record, "occurrence": {"file_sha256": "b" * 64, "position": "L000003"}}
    with pytest.raises(ValidationError, match="another file"):
        GoldenRecords.model_validate(
            {
                "design_version": 1,
                "source_file": "f.jsonl",
                "source_file_sha256": SHA,
                "records": [record, other],
            }
        )
    with pytest.raises(ValidationError):
        RecordOccurrence(file_sha256=SHA, position="123")


# --- resolution -------------------------------------------------------------------------------

LINES = b'{"id": "s1"}\n{"id": "s1"}\n\n{"id": "s2"}\n'
FILE_SHA = hashlib.sha256(LINES).hexdigest()


def test_the_same_occurrence_resolves_in_every_migration_to_its_own_ingest_id(service):
    wanted = [RecordOccurrence(file_sha256=FILE_SHA, position=p) for p in ("L000002", "L000004")]
    ids = []
    for name in ("first", "second"):
        m = service.create_migration(name)
        batch = service.register_uploads(m.migration_id, [Upload(name="s.jsonl", data=LINES)])
        resolved = resolve_in_batch(
            wanted, service.workspace.batch_dir(m.migration_id, batch.batch_id)
        )
        assert set(resolved) == set(wanted)
        ids.append(resolved)
    assert ids[0][wanted[0]] != ids[1][wanted[0]]  # the source_id differs per migration


def test_identical_records_resolve_separately():
    rows = [
        {"_source_file": "s.jsonl", "_source_position": "L000001", "_ingest_id": "i1"},
        {"_source_file": "s.jsonl", "_source_position": "L000002", "_ingest_id": "i2"},
    ]
    occ = [RecordOccurrence(file_sha256=FILE_SHA, position=p) for p in ("L000001", "L000002")]
    resolved = resolve(occ, [{"path": "s.jsonl", "sha256": FILE_SHA}], rows)
    assert [resolved[o] for o in occ] == ["i1", "i2"]


def test_an_unresolved_occurrence_is_an_error():
    manifest = [{"path": "s.jsonl", "sha256": FILE_SHA}]
    rows = [{"_source_file": "s.jsonl", "_source_position": "L000001", "_ingest_id": "i1"}]
    with pytest.raises(UnresolvedOccurrence, match="no landing row"):
        resolve([RecordOccurrence(file_sha256=FILE_SHA, position="L000003")], manifest, rows)
    with pytest.raises(UnresolvedOccurrence, match="no file of the batch"):
        resolve([RecordOccurrence(file_sha256=SHA, position="L000001")], manifest, rows)
