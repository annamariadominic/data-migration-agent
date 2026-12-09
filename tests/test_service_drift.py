"""The drift report written at batch registration (issue #24)."""

from __future__ import annotations

import json

import pytest

from dma.service import Upload
from dma.workspace import DRIFT_REPORT_FILE

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("flat_contracts")]


def _lines(*records: dict) -> bytes:
    return b"".join(json.dumps(r).encode() + b"\n" for r in records)


BUSINESSES = [
    {"business_id": f"b{i}", "name": f"Shop {i}", "city": "Reno", "stars": 4.5, "is_open": 1}
    for i in range(5)
]


def _approved(service):
    m = service.create_migration("drift")
    first = service.register_uploads(
        m.migration_id, [Upload(name="a.jsonl", data=_lines(*BUSINESSES))]
    )
    service.use_dev_spec(m.migration_id, first.batch_id)  # the dev spec is approved
    return m.migration_id, first.batch_id


def test_without_an_approved_spec_a_batch_has_no_drift_report(service):
    m = service.create_migration("drift")
    batch = service.register_uploads(
        m.migration_id, [Upload(name="a.jsonl", data=_lines(*BUSINESSES))]
    )
    assert service.get_drift_report(m.migration_id, batch.batch_id) is None
    assert service.workspace.read_drift_report(m.migration_id, batch.batch_id) is None


def test_the_batch_the_spec_is_pinned_to_has_no_drift_report(service):
    migration_id, first = _approved(service)
    assert service.get_drift_report(migration_id, first) is None


def test_registering_a_batch_writes_its_drift_report_into_the_batch_folder(service):
    migration_id, first = _approved(service)
    renamed = [{k if k != "stars" else "rating_value": v for k, v in r.items()} for r in BUSINESSES]
    batch = service.register_uploads(migration_id, [Upload(name="b.jsonl", data=_lines(*renamed))])
    folder = service.workspace.batch_dir(migration_id, batch.batch_id)
    assert (folder / DRIFT_REPORT_FILE).is_file()

    report = service.get_drift_report(migration_id, batch.batch_id)
    assert report is not None
    assert (report.batch_id, report.baseline_batch_id) == (batch.batch_id, first)
    (candidate,) = report.rename_candidates
    assert (candidate.removed, candidate.added) == ("stars", "rating_value")
    assert candidate.similarity == pytest.approx(1.0)
    assert "business" in report.blocked_tables
    assert report.verdict == "incompatible"  # business is the root entity


def test_an_unchanged_batch_is_compatible(service):
    migration_id, _ = _approved(service)
    batch = service.register_uploads(
        migration_id, [Upload(name="b.jsonl", data=_lines(*BUSINESSES[:3]))]
    )
    report = service.get_drift_report(migration_id, batch.batch_id)
    assert report is not None
    assert report.verdict == "compatible"
    assert report.changes == ()


def test_a_report_from_other_profiles_is_made_again(service):
    migration_id, _ = _approved(service)
    batch = service.register_uploads(
        migration_id, [Upload(name="b.jsonl", data=_lines(*BUSINESSES[:3]))]
    )
    report = service.get_drift_report(migration_id, batch.batch_id)
    assert report is not None and report.profile_id is not None
    stale = report.model_copy(update={"profile_id": "0" * 16, "verdict": "incompatible"})
    service.workspace.write_drift_report(
        migration_id, batch.batch_id, stale.model_dump(mode="json")
    )

    again = service.get_drift_report(migration_id, batch.batch_id)
    assert again is not None
    assert (again.profile_id, again.verdict) == (report.profile_id, "compatible")
