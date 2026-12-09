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
    ReferenceMapping,
    ReferenceMappings,
    ReferenceSuite,
    class_matches,
    golden_findings,
    required_ops,
    value_problem,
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


def test_identity_matches_only_a_chain_that_changes_nothing():
    assert class_matches(["identity"], [])
    assert class_matches(["identity"], ["identity"])
    assert not class_matches(["identity"], ["cast"])
    assert not class_matches(["identity"], ["trim", "null_if"])
    assert class_matches(["cast"], ["trim", "cast"])  # other classes allow extra operators
    assert not class_matches(["cast"], ["trim"])
    assert not class_matches([], [])  # a no_match label matches no chain
    with pytest.raises(ValidationError, match="identity means no transform"):
        ReferenceMapping.model_validate(
            {
                "id": "rm-001",
                "target": "shop.shop_id",
                "source_paths": ["id"],
                "transform_class": ["identity", "cast"],
            }
        )


def test_a_cast_alternative_can_depend_on_the_source_type():
    m = ReferenceMapping.model_validate(
        {
            "id": "rm-001",
            "target": "shop.rating",
            "source_paths": ["n"],
            "transform_class": ["identity"],
            "alternatives": [
                {
                    "source_paths": ["n"],
                    "transform_class": ["cast"],
                    "when_source_types": ["string"],
                }
            ],
        }
    )
    assert [c for _, c in m.accepted({"n": "string"})] == [("identity",), ("cast",)]
    assert [c for _, c in m.accepted({"n": "bigint"})] == [("identity",)]
    assert [c for _, c in m.accepted({})] == [("identity",)]  # unknown type: not applicable


def test_a_deduplicated_fault_is_evidenced_by_dedup_not_by_a_uniqueness_failure():
    def faults(rule, outcome):
        data = {**FAULTS, "faults": [dict(f) for f in FAULTS["faults"]]}
        data["faults"][2].update(expected_rule=rule, expected_outcome=outcome)
        return Faults.model_validate(data)

    assert faults("dedup", "deduplicated").faults[2].expected_rule == "dedup"
    assert faults("unique", "table_failed").faults[2].expected_rule == "unique"
    with pytest.raises(ValidationError, match="deduplicated outcome comes from dedup"):
        faults("unique", "deduplicated")
    with pytest.raises(ValidationError, match="deduplicated outcome comes from dedup"):
        faults("dedup", "quarantined")


def test_a_drift_kind_takes_its_own_perturbation():
    data = {"scenarios": [dict(x) for x in DRIFT["scenarios"]]}
    data["scenarios"][0]["perturbation"] = {"op": "stringify", "path": "id"}
    with pytest.raises(ValidationError, match="added_field"):
        DriftScenarios.model_validate(data)


def test_an_explode_path_must_name_the_element():
    design = {
        **DESIGN,
        "design": {
            **DESIGN["design"],
            "entities": [
                *DESIGN["design"]["entities"],
                {
                    "name": "tag",
                    "row_source": {"kind": "explode", "path": "tags"},
                    "primary_key": ["shop_id", "tag"],
                    "columns": [
                        {"name": "shop_id", "type": "string", "nullable": False},
                        {"name": "tag", "type": "string", "nullable": False},
                    ],
                },
            ],
        },
    }
    suite = _suite().model_copy(update={"design": ReferenceDesign.model_validate(design)})
    assert any("must end in []" in f for f in suite.findings())
    design["design"]["entities"][1]["row_source"]["path"] = "tags[]"
    suite = _suite().model_copy(update={"design": ReferenceDesign.model_validate(design)})
    assert suite.findings() == []


def _golden(expected: dict) -> GoldenRecords:
    return GoldenRecords.model_validate(
        {
            "design_version": 1,
            "source_file": "f.jsonl",
            "source_file_sha256": SHA,
            "records": [
                {
                    "occurrence": {"file_sha256": SHA, "position": "L000001"},
                    "case": "c",
                    "expected": expected,
                }
            ],
        }
    )


def test_golden_records_must_list_every_entity_explicitly():
    design = ReferenceDesign.model_validate(DESIGN)
    assert any("no expectation for shop" in f for f in golden_findings(design, _golden({})))
    assert golden_findings(design, _golden({"shop": []})) == []  # explicitly no rows


@pytest.mark.parametrize(
    ("values", "problem"),
    [
        ({"rating": "4.5"}, "not a number"),
        ({"shop_id": 7}, "not a string"),
        ({"shop_id": None}, "non-nullable"),
        ({"nope": 1}, "not in the reference design"),
    ],
)
def test_golden_values_must_fit_the_declared_types(values, problem):
    design = ReferenceDesign.model_validate(DESIGN)
    golden = _golden({"shop": [{"disposition": "loaded", "values": values}]})
    assert any(problem in f for f in golden_findings(design, golden))
    # the same check runs on a suite built in code, not only on loaded YAML
    assert any(problem in f for f in _suite().findings([golden]))


@pytest.mark.parametrize(
    ("typ", "value", "ok"),
    [
        ("decimal(2,1)", "4.5", True),
        ("decimal(2,1)", 4.5, False),
        ("decimal(2,1)", "4.55", False),
        ("decimal(2,1)", "10.5", False),
        ("decimal(13,10)", "-112.1234567890", True),
        ("int", 2**31, False),
        ("bigint", 2**31, True),
        ("boolean", 1, False),
        ("int", True, False),
        ("array<string>", ["a", None], True),
        ("array<string>", ["a", 1], False),
        ("date", "2026-12-10", True),
        ("date", "10/12/2026", False),
        ("string", "*", True),
        ("bigint", None, True),
    ],
)
def test_value_types(typ, value, ok):
    assert (value_problem(typ, value) is None) == ok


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


def test_a_sha256_naming_two_files_of_the_batch_is_ambiguous():
    manifest = [{"path": "a.jsonl", "sha256": FILE_SHA}, {"path": "b.jsonl", "sha256": FILE_SHA}]
    rows = [
        {"_source_file": f, "_source_position": "L000001", "_ingest_id": f}
        for f in ("a.jsonl", "b.jsonl")
    ]
    with pytest.raises(UnresolvedOccurrence, match="2 files of the batch"):
        resolve([RecordOccurrence(file_sha256=FILE_SHA, position="L000001")], manifest, rows)


def test_two_landing_rows_at_one_position_are_ambiguous():
    manifest = [{"path": "s.jsonl", "sha256": FILE_SHA}]
    rows = [
        {"_source_file": "s.jsonl", "_source_position": "L000001", "_ingest_id": i}
        for i in ("i1", "i2")
    ]
    with pytest.raises(UnresolvedOccurrence, match="2 landing rows"):
        resolve([RecordOccurrence(file_sha256=FILE_SHA, position="L000001")], manifest, rows)


def test_an_unresolved_occurrence_is_an_error():
    manifest = [{"path": "s.jsonl", "sha256": FILE_SHA}]
    rows = [{"_source_file": "s.jsonl", "_source_position": "L000001", "_ingest_id": "i1"}]
    with pytest.raises(UnresolvedOccurrence, match="no landing row"):
        resolve([RecordOccurrence(file_sha256=FILE_SHA, position="L000003")], manifest, rows)
    with pytest.raises(UnresolvedOccurrence, match="no file of the batch"):
        resolve([RecordOccurrence(file_sha256=SHA, position="L000001")], manifest, rows)
