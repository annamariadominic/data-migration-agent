"""Batch registration: uploads copied, picked files referenced, landing written, ids stable."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from dma.runtime.reader import LANDING_COLUMNS
from dma.service import BatchFilesChanged, InvalidBatch, MigrationNotFound, Upload

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).resolve().parents[1] / "examples" / "fixtures"
LINES = b'{"a": 1}\n{"a": 1}\nnot json\n'


def _landing(service, migration_id, batch_id):
    folder = service.workspace.batch_dir(migration_id, batch_id) / "landing"
    return pq.read_table(folder).to_pylist()


def _manifest(service, migration_id, batch_id):
    return service.workspace.read_manifest(migration_id, batch_id)


def test_upload_is_copied_into_raw_and_landed(service):
    m = service.create_migration("uploads")
    batch = service.register_uploads(m.migration_id, [Upload(name="part1.jsonl", data=LINES)])

    assert re.fullmatch(r"[0-9a-f]{16}", batch.batch_id)
    assert batch.created and batch.record_count == 3 and batch.parse_error_count == 1
    folder = service.workspace.batch_dir(m.migration_id, batch.batch_id)
    assert (folder / "raw" / "part1.jsonl").read_bytes() == LINES
    (file,) = batch.files
    assert file.path == "part1.jsonl" and file.origin == "copied" and file.location is None
    assert file.sha256 == hashlib.sha256(LINES).hexdigest() and file.size == len(LINES)

    rows = _landing(service, m.migration_id, batch.batch_id)
    assert [list(r) for r in rows] == [list(LANDING_COLUMNS)] * 3
    assert [r["_source_file"] for r in rows] == ["part1.jsonl"] * 3
    assert [r["_source_position"] for r in rows] == ["L000001", "L000002", "L000003"]
    # identical records share a record hash but not an ingest id
    assert rows[0]["_record_hash"] == rows[1]["_record_hash"]
    assert rows[0]["_ingest_id"] != rows[1]["_ingest_id"]
    assert rows[2]["_parse_error"] and rows[2]["_raw"] == "not json"


def test_landing_ids_use_the_migration_id_as_source_id(service):
    from dma.runtime.reader import ingest_id

    m = service.create_migration("ids")
    batch = service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=LINES)])
    row = _landing(service, m.migration_id, batch.batch_id)[0]
    assert row["_ingest_id"] == ingest_id(m.migration_id, batch.files[0].sha256, "L000001")


def test_batch_id_is_the_hash_of_the_manifest_files(service):
    m = service.create_migration("ids")
    batch = service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=LINES)])
    manifest = _manifest(service, m.migration_id, batch.batch_id)
    identity = {
        "record_format": "jsonl",
        "files": [{"path": "a.jsonl", "size": len(LINES), "sha256": batch.files[0].sha256}],
    }
    expected = hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:16]
    assert batch.batch_id == expected == manifest["batch_id"]
    assert manifest["record_format"] == "jsonl"


def test_registering_the_same_files_twice_is_idempotent(service):
    m = service.create_migration("twice")
    first = service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=LINES)])
    second = service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=LINES)])
    assert second.batch_id == first.batch_id
    assert first.created and not second.created
    assert service.workspace.list_batch_ids(m.migration_id) == [first.batch_id]
    batches = service.workspace.migration_dir(m.migration_id) / "batches"
    assert not [p for p in batches.iterdir() if p.name.startswith(".registering-")]
    assert service.list_migrations()[0].batch_count == 1


def test_different_content_gives_a_different_batch(service):
    m = service.create_migration("two")
    a = service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=LINES)])
    b = service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=b'{"b": 2}\n')])
    assert a.batch_id != b.batch_id
    assert [x.batch_id for x in service.list_batches(m.migration_id)] == sorted(
        [a.batch_id, b.batch_id]
    )


def test_picked_files_are_referenced_not_copied(service, tmp_path):
    source = tmp_path / "datadir" / "export"
    (source / "2026").mkdir(parents=True)
    (source / "one.jsonl").write_bytes(LINES)
    (source / "2026" / "two.jsonl").write_bytes(b'{"x": 1}\n')
    m = service.create_migration("picked")

    batch = service.register_files(
        m.migration_id, [source / "2026" / "two.jsonl", source / "one.jsonl"]
    )

    folder = service.workspace.batch_dir(m.migration_id, batch.batch_id)
    assert not (folder / "raw").exists()
    # the root is the files' common parent; files are ordered by relative path
    assert [f.path for f in batch.files] == ["2026/two.jsonl", "one.jsonl"]
    for f in batch.files:
        assert f.origin == "referenced"
        assert f.location == str((source / f.path).resolve())
        assert f.sha256 == hashlib.sha256((source / f.path).read_bytes()).hexdigest()
        assert f.mtime_ns == (source / f.path).stat().st_mtime_ns
    rows = _landing(service, m.migration_id, batch.batch_id)
    assert [r["_source_file"] for r in rows] == ["2026/two.jsonl"] + ["one.jsonl"] * 3
    assert [r["_src_ordinal"] for r in rows] == [0, 1, 2, 3]


def test_picked_files_can_be_copied(service, tmp_path):
    path = tmp_path / "datadir" / "one.jsonl"
    path.write_bytes(LINES)
    m = service.create_migration("copied")
    batch = service.register_files(m.migration_id, [path], copy=True)
    folder = service.workspace.batch_dir(m.migration_id, batch.batch_id)
    assert (folder / "raw" / "one.jsonl").read_bytes() == LINES
    assert batch.files[0].origin == "copied" and batch.files[0].location is None


def test_verify_fails_loudly_when_a_referenced_file_changes(service, tmp_path):
    path = tmp_path / "datadir" / "one.jsonl"
    path.write_bytes(LINES)
    m = service.create_migration("verify")
    batch = service.register_files(m.migration_id, [path])
    assert service.verify_batch(m.migration_id, batch.batch_id).batch_id == batch.batch_id

    path.write_bytes(LINES + b'{"a": 2}\n')
    with pytest.raises(BatchFilesChanged, match="one.jsonl"):
        service.verify_batch(m.migration_id, batch.batch_id)

    path.unlink()
    with pytest.raises(BatchFilesChanged, match="one.jsonl"):
        service.verify_batch(m.migration_id, batch.batch_id)


def test_full_rehash_catches_a_same_size_edit_with_restored_mtime(service, tmp_path):
    path = tmp_path / "datadir" / "one.jsonl"
    path.write_bytes(LINES)
    m = service.create_migration("rehash")
    batch = service.register_files(m.migration_id, [path])
    stat = path.stat()

    path.write_bytes(LINES.replace(b"1", b"2"))
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    assert service.verify_batch(m.migration_id, batch.batch_id)  # size+mtime cannot see it
    with pytest.raises(BatchFilesChanged, match="one.jsonl"):
        service.verify_batch(m.migration_id, batch.batch_id, full_rehash=True)


def test_verify_checks_copied_files_too(service):
    m = service.create_migration("copied verify")
    batch = service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=LINES)])
    raw = service.workspace.batch_dir(m.migration_id, batch.batch_id) / "raw" / "a.jsonl"
    raw.write_bytes(b"{}\n")
    with pytest.raises(BatchFilesChanged, match="a.jsonl"):
        service.verify_batch(m.migration_id, batch.batch_id)


@pytest.mark.parametrize(
    "uploads",
    [
        [],
        [Upload(name="a.jsonl", data=LINES), Upload(name="a.jsonl", data=b"{}\n")],
        [Upload(name="", data=LINES)],
        [Upload(name=".hidden.jsonl", data=LINES)],
    ],
    ids=["none", "duplicate-name", "empty-name", "hidden-name"],
)
def test_invalid_uploads_are_refused(service, uploads):
    m = service.create_migration("invalid")
    with pytest.raises(InvalidBatch):
        service.register_uploads(m.migration_id, uploads)
    assert service.list_batches(m.migration_id) == []


def test_upload_names_lose_any_folders(service):
    m = service.create_migration("names")
    batch = service.register_uploads(m.migration_id, [Upload(name="../../x/a.jsonl", data=LINES)])
    assert batch.files[0].path == "a.jsonl"


def test_invalid_picked_files_are_refused(service, tmp_path):
    m = service.create_migration("invalid")
    with pytest.raises(InvalidBatch):
        service.register_files(m.migration_id, [])
    with pytest.raises(InvalidBatch, match="missing.jsonl"):
        service.register_files(m.migration_id, [tmp_path / "missing.jsonl"])
    path = tmp_path / "datadir" / "a.jsonl"
    path.write_bytes(LINES)
    with pytest.raises(InvalidBatch):
        service.register_files(m.migration_id, [path, path])


def test_batch_calls_need_an_existing_migration(service):
    with pytest.raises(MigrationNotFound):
        service.register_uploads("nope", [Upload(name="a.jsonl", data=LINES)])
    with pytest.raises(MigrationNotFound):
        service.list_batches("nope")


def test_a_failed_registration_leaves_nothing_behind(service, monkeypatch):
    m = service.create_migration("fails")

    def boom(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(service.workspace, "write_landing", boom)
    with pytest.raises(RuntimeError, match="disk full"):
        service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=LINES)])
    batches = service.workspace.migration_dir(m.migration_id) / "batches"
    assert list(batches.iterdir()) == []


def test_list_datasets_shows_jsonl_files_in_the_data_dir(service, tmp_path):
    data = tmp_path / "datadir"
    (data / "sub").mkdir()
    (data / "a.jsonl").write_bytes(LINES)
    (data / "sub" / "b.ndjson").write_bytes(LINES)
    (data / "notes.txt").write_text("skip")
    (data / ".hidden.jsonl").write_bytes(LINES)
    datasets = service.list_datasets()
    assert [d.relative for d in datasets] == ["a.jsonl", "sub/b.ndjson"]
    assert datasets[0].path == str((data / "a.jsonl").resolve())
    assert datasets[0].size == len(LINES)


def test_the_fixture_registers_cleanly(service):
    m = service.create_migration("fixture")
    batch = service.register_files(m.migration_id, [FIXTURES / "generic_nested_20.jsonl"])
    assert batch.record_count == 20 and batch.parse_error_count == 0


def test_start_migration_creates_it_with_its_first_batch(service, tmp_path):
    path = tmp_path / "datadir" / "a.jsonl"
    path.write_bytes(LINES)
    m, batch = service.start_migration("both", objective="goal", paths=[path])
    assert batch is not None and batch.created
    assert service.get_migration(m.migration_id).objective_text == "goal"
    assert [b.batch_id for b in service.list_batches(m.migration_id)] == [batch.batch_id]

    m2, batch2 = service.start_migration("uploaded", uploads=[Upload(name="a.jsonl", data=LINES)])
    assert batch2 is not None and batch2.files[0].origin == "copied"

    m3, none = service.start_migration("no files")
    assert none is None and service.list_batches(m3.migration_id) == []


def test_start_migration_refuses_invalid_files_before_creating_anything(service, tmp_path):
    uploads = [Upload(name="a.jsonl", data=LINES), Upload(name="a.jsonl", data=b"{}\n")]
    with pytest.raises(InvalidBatch):
        service.start_migration("dupes", uploads=uploads)
    with pytest.raises(InvalidBatch):
        service.start_migration("missing", paths=[tmp_path / "missing.jsonl"])
    with pytest.raises(InvalidBatch):
        service.start_migration(
            "both", paths=[FIXTURES / "generic_nested_20.jsonl"], uploads=uploads
        )
    assert service.list_migrations() == []


def test_start_migration_removes_the_migration_if_registration_fails(service, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(service.workspace, "write_landing", boom)
    with pytest.raises(RuntimeError, match="disk full"):
        service.start_migration("fails", uploads=[Upload(name="a.jsonl", data=LINES)])
    assert service.list_migrations() == []
    assert list((service.workspace.migrations_dir).iterdir()) == []


def test_files_with_identical_content_are_refused(service, tmp_path):
    """_ingest_id hashes the file's content, so two equal files would share every id."""
    m = service.create_migration("same bytes")
    with pytest.raises(InvalidBatch, match="same content"):
        service.register_uploads(
            m.migration_id,
            [Upload(name="a.jsonl", data=LINES), Upload(name="b.jsonl", data=LINES)],
        )
    (tmp_path / "datadir" / "a.jsonl").write_bytes(LINES)
    (tmp_path / "datadir" / "b.jsonl").write_bytes(LINES)
    with pytest.raises(InvalidBatch, match="a.jsonl, b.jsonl"):
        service.register_files(
            m.migration_id, [tmp_path / "datadir" / "a.jsonl", tmp_path / "datadir" / "b.jsonl"]
        )
    assert service.list_batches(m.migration_id) == []


def test_losing_a_publish_race_returns_the_existing_batch(service, monkeypatch):
    """Two registrations can both see no batch yet; the second rename must not fail."""
    m = service.create_migration("race")
    upload = [Upload(name="a.jsonl", data=LINES)]
    first = service.register_uploads(m.migration_id, upload)
    seen = {"n": 0}
    real = service.workspace.batch_exists

    def not_yet_once(migration_id, batch_id):  # the second caller checks before the first wins
        seen["n"] += 1
        return False if seen["n"] == 1 else real(migration_id, batch_id)

    monkeypatch.setattr(service.workspace, "batch_exists", not_yet_once)
    monkeypatch.setattr("pathlib.Path.exists", lambda self: False)  # and before the rename
    second = service.register_uploads(m.migration_id, upload)
    assert second.batch_id == first.batch_id and not second.created
    batches = service.workspace.migration_dir(m.migration_id) / "batches"
    assert [p.name for p in batches.iterdir()] == [first.batch_id]


def test_a_failed_contract_inference_leaves_nothing_behind(service, monkeypatch):
    from dma.service import ContractInferenceFailed

    def fails(*args, **kwargs):
        raise ContractInferenceFailed("spark died")

    monkeypatch.setattr("dma.service.batches.run_infer_schema", fails)
    m = service.create_migration("no contract")
    with pytest.raises(ContractInferenceFailed, match="spark died"):
        service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=LINES)])
    assert list((service.workspace.migration_dir(m.migration_id) / "batches").iterdir()) == []


def test_every_registered_batch_has_a_contract(service):
    m = service.create_migration("contract")
    batch = service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=LINES)])
    assert service.get_contract(m.migration_id, batch.batch_id).batch_id == batch.batch_id


def test_a_batch_without_a_contract_is_a_clear_error(service):
    from dma.service import ContractNotFound

    m = service.create_migration("old batch")
    batch = service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=LINES)])
    (service.workspace.batch_dir(m.migration_id, batch.batch_id) / "contract.json").unlink()
    with pytest.raises(ContractNotFound, match=batch.batch_id):
        service.get_contract(m.migration_id, batch.batch_id)


# --- reusing an already registered batch ---------------------------------------------------


def test_registering_a_moved_file_again_is_an_error_naming_the_old_place(service, tmp_path):
    first_dir, second_dir = tmp_path / "datadir" / "a", tmp_path / "datadir" / "b"
    first_dir.mkdir()
    second_dir.mkdir()
    (first_dir / "one.jsonl").write_bytes(LINES)
    m = service.create_migration("moved")
    service.register_files(m.migration_id, [first_dir / "one.jsonl"])

    (first_dir / "one.jsonl").rename(second_dir / "one.jsonl")
    with pytest.raises(BatchFilesChanged, match="new migration") as error:
        service.register_files(m.migration_id, [second_dir / "one.jsonl"])
    assert str((first_dir / "one.jsonl").resolve()) in str(error.value)


def test_a_copy_cannot_reuse_a_batch_whose_files_are_referenced(service, tmp_path):
    path = tmp_path / "datadir" / "one.jsonl"
    path.write_bytes(LINES)
    m = service.create_migration("modes")
    service.register_files(m.migration_id, [path])
    with pytest.raises(InvalidBatch, match="referenced"):
        service.register_files(m.migration_id, [path], copy=True)
    with pytest.raises(InvalidBatch, match="referenced"):
        service.register_uploads(m.migration_id, [Upload(name="one.jsonl", data=LINES)])


def test_a_reference_can_reuse_a_batch_whose_files_are_copied(service, tmp_path):
    path = tmp_path / "datadir" / "one.jsonl"
    path.write_bytes(LINES)
    m = service.create_migration("modes")
    copied = service.register_files(m.migration_id, [path], copy=True)
    again = service.register_files(m.migration_id, [path])
    assert again.batch_id == copied.batch_id and not again.created
    assert again.files[0].origin == "copied"


@pytest.mark.parametrize("artifact", ["contract.json", "landing"])
def test_a_batch_missing_an_artifact_is_not_reused(service, artifact):
    import shutil

    from dma.service import BatchIncomplete

    m = service.create_migration("incomplete")
    batch = service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=LINES)])
    target = service.workspace.batch_dir(m.migration_id, batch.batch_id) / artifact
    shutil.rmtree(target) if target.is_dir() else target.unlink()
    with pytest.raises(BatchIncomplete, match="new migration"):
        service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=LINES)])


def test_losing_a_publish_race_still_checks_the_storage_mode(service, tmp_path, monkeypatch):
    """The winner referenced the files; a copy request that lost the race must not get it."""
    path = tmp_path / "datadir" / "one.jsonl"
    path.write_bytes(LINES)
    m = service.create_migration("race modes")
    service.register_files(m.migration_id, [path])
    seen = {"n": 0}
    real = service.workspace.batch_exists

    def not_yet_once(migration_id, batch_id):
        seen["n"] += 1
        return False if seen["n"] == 1 else real(migration_id, batch_id)

    monkeypatch.setattr(service.workspace, "batch_exists", not_yet_once)
    monkeypatch.setattr("pathlib.Path.exists", lambda self: False)
    with pytest.raises(InvalidBatch, match="referenced"):
        service.register_files(m.migration_id, [path], copy=True)


def test_the_unit_tier_stub_contract_agrees_with_the_manifest(service):
    m = service.create_migration("stub")
    batch = service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=LINES)])
    contract = service.get_contract(m.migration_id, batch.batch_id)
    assert contract.parseable_records + contract.parse_error_records == batch.record_count
    assert contract.parse_error_records == batch.parse_error_count == 1
