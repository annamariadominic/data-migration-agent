"""Spec versions in a migration, and the hand-written development spec (issue #8)."""

from __future__ import annotations

import pytest

from dma.service import InvalidSpec, SpecNotFound, Upload

pytestmark = pytest.mark.unit

LINES = b'{"business_id": "a"}\n{"business_id": "b"}\nbad\n'


def _migration_with_batch(service):
    m = service.create_migration("dev")
    batch = service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=LINES)])
    return m, batch


def test_the_dev_spec_is_pinned_to_the_batch_contract_and_versioned(service):
    m, batch = _migration_with_batch(service)
    contract = service.get_contract(m.migration_id, batch.batch_id)

    first = service.use_dev_spec(m.migration_id, batch.batch_id)
    second = service.use_dev_spec(m.migration_id, batch.batch_id)

    assert (first.spec_version, second.spec_version) == (1, 2)
    assert second.parent_version == 1
    assert first.origin == "hand_written" and first.status == "approved"
    assert first.source.source_id == m.migration_id
    assert first.source.contract_id == batch.batch_id
    assert first.source.schema_fingerprint == contract.schema_fingerprint
    assert service.get_spec(m.migration_id) == second
    assert service.get_spec(m.migration_id, 1) == first
    assert [s.spec_version for s in service.list_specs(m.migration_id)] == [1, 2]


def test_readiness_reports_what_the_batch_lacks(service):
    m, batch = _migration_with_batch(service)
    service.use_dev_spec(m.migration_id, batch.batch_id)
    findings = service.check_readiness(m.migration_id, batch.batch_id)
    # the unit-tier stub contract has no fields, so every source path is missing
    assert any("business_id is not in the contract" in f for f in findings)


def test_a_migration_without_a_spec(service):
    m, _ = _migration_with_batch(service)
    with pytest.raises(SpecNotFound):
        service.get_spec(m.migration_id)
    assert service.list_specs(m.migration_id) == []


def test_an_invalid_dev_spec_file_is_a_service_error(service, tmp_path):
    m, batch = _migration_with_batch(service)
    bad = tmp_path / "bad.json"
    bad.write_text('{"spec_version": 1}')
    service.settings = service.settings.__class__(
        config=service.settings.config.model_copy(update={"dev_spec": bad}),
        secrets=service.settings.secrets,
    )
    with pytest.raises(InvalidSpec, match="bad.json"):
        service.use_dev_spec(m.migration_id, batch.batch_id)
