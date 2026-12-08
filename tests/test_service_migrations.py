"""Service seam: creating and listing migrations (ADR-0001, ADR-0013)."""

import json
import re

import pytest

from dma.service import MigrationNotFound


@pytest.mark.unit
def test_create_migration_writes_the_migration_folder(service, tmp_path):
    migration = service.create_migration("Yelp businesses", objective="Which cities rate best?")

    assert re.fullmatch(r"yelp-businesses-[0-9a-f]{6}", migration.migration_id)
    folder = tmp_path / "ws" / "migrations" / migration.migration_id
    stored = json.loads((folder / "migration.json").read_text())
    assert stored["migration_id"] == migration.migration_id
    assert stored["name"] == "Yelp businesses"
    assert stored["source_id"] == migration.migration_id
    assert stored["objective_text"] == "Which cities rate best?"
    assert (folder / "batches").is_dir() and (folder / "runs").is_dir()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("name", "slug"),
    [("Yelp Businesses (2026)!", "yelp-businesses-2026"), ("  ", "migration"), ("Café ñ", "caf")],
)
def test_migration_ids_are_a_slug_plus_a_random_suffix(service, name, slug):
    first = service.create_migration(name)
    second = service.create_migration(name)

    assert re.fullmatch(rf"{slug}-[0-9a-f]{{6}}", first.migration_id)
    assert first.migration_id != second.migration_id


@pytest.mark.unit
def test_list_and_get_migrations(service):
    a = service.create_migration("first")
    b = service.create_migration("second", objective=None)

    listed = service.list_migrations()

    assert {m.migration_id for m in listed} == {a.migration_id, b.migration_id}
    assert service.get_migration(b.migration_id).objective_text is None
    assert all(m.batch_count == 0 and m.run_count == 0 for m in listed)
    with pytest.raises(MigrationNotFound):
        service.get_migration("nope-000000")


@pytest.mark.unit
def test_list_runs_reads_each_run_record(service, tmp_path):
    migration = service.create_migration("with runs")
    runs = tmp_path / "ws" / "migrations" / migration.migration_id / "runs"
    for run_id, status in (
        ("20261208T100000Z-aaaaaa", "published"),
        ("20261208T110000Z-bbbbbb", "failed"),
    ):
        (runs / run_id).mkdir()
        (runs / run_id / "run.json").write_text(json.dumps({"run_id": run_id, "status": status}))

    listed = service.list_runs(migration.migration_id)

    assert [(r.run_id, r.status) for r in listed] == [
        ("20261208T110000Z-bbbbbb", "failed"),
        ("20261208T100000Z-aaaaaa", "published"),
    ]
    assert service.list_migrations()[0].run_count == 2


def test_run_status_must_be_a_glossary_status(service, tmp_path):
    from pydantic import ValidationError

    from dma.service import RunSummary

    for status in ("published", "partially_published", "failed", None):
        assert RunSummary(run_id="r", status=status).status == status
    with pytest.raises(ValidationError):
        RunSummary(run_id="r", status="done")
