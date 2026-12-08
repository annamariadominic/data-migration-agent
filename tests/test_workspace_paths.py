"""Identifiers and manifest paths never lead outside the workspace or the batch folder."""

from __future__ import annotations

import os

import pytest
from pydantic import ValidationError

from dma.service import BatchNotFound, MigrationNotFound, Upload
from dma.service.models import BatchFile
from dma.workspace import Workspace

pytestmark = pytest.mark.unit

ESCAPES = ["../outside-abc123", "/tmp/elsewhere-abc123", "a/../../b-abc123", "", "."]


@pytest.mark.parametrize(
    "migration_id",
    ESCAPES + ["Upper-abc123", "no-suffix", "a--b-abc123", "-a-abc123", "a" * 41 + "-abc123"],
)
def test_a_malformed_migration_id_has_no_folder(tmp_path, migration_id):
    workspace = Workspace(tmp_path / "ws")
    with pytest.raises(ValueError, match="migration id"):
        workspace.migration_dir(migration_id)
    assert not workspace.migration_exists(migration_id)


@pytest.mark.parametrize("batch_id", ["../" * 5 + "x", "/etc", "0" * 15, "G" * 16, ""])
def test_a_malformed_batch_id_has_no_folder(tmp_path, batch_id):
    workspace = Workspace(tmp_path / "ws")
    with pytest.raises(ValueError, match="batch id"):
        workspace.batch_dir("orders-abc123", batch_id)
    assert not workspace.batch_exists("orders-abc123", batch_id)


def test_the_service_never_opens_a_migration_outside_the_workspace(service):
    outside = service.workspace.root / "evil-abc123"  # a sibling of migrations/
    outside.mkdir(parents=True)
    (outside / "migration.json").write_text("{}")
    with pytest.raises(MigrationNotFound):
        service.get_migration("../evil-abc123")


def test_the_service_never_opens_a_batch_outside_its_migration(service):
    m = service.create_migration("paths")
    batch = service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=b"{}\n")])
    with pytest.raises(BatchNotFound):
        service.get_batch(m.migration_id, f"../../{m.migration_id}/batches/{batch.batch_id}")


def test_folders_with_other_names_are_not_listed(service):
    m = service.create_migration("listing")
    stray = service.workspace.migrations_dir / "Not A Migration"
    stray.mkdir()
    (stray / "migration.json").write_text("{}")
    staging = service.workspace.migration_dir(m.migration_id) / "batches" / ".registering-x"
    staging.mkdir()
    (staging / "manifest.json").write_text("{}")
    assert [s.migration_id for s in service.list_migrations()] == [m.migration_id]
    assert service.list_batches(m.migration_id) == []


@pytest.mark.parametrize(
    "path",
    [
        "../a.jsonl",
        "/abs/a.jsonl",
        "x/../../a.jsonl",
        "",
        "a\\..\\b.jsonl",
        "./a.jsonl",
        "C:/outside.jsonl",
        "c:outside.jsonl",
    ],
)
def test_a_manifest_file_path_must_stay_inside_the_batch(path):
    with pytest.raises(ValidationError, match="relative"):
        BatchFile(path=path, size=1, sha256="0" * 64, mtime_ns=0, origin="copied")


def test_nested_relative_manifest_paths_are_fine():
    f = BatchFile(path="2026/part-1.jsonl", size=1, sha256="0" * 64, mtime_ns=0, origin="copied")
    assert f.path == "2026/part-1.jsonl"


@pytest.mark.skipif(os.name == "nt", reason="a backslash cannot be part of a Windows file name")
def test_a_picked_file_with_a_backslash_in_its_name_is_refused(service, tmp_path):
    from dma.service import InvalidBatch

    path = tmp_path / "datadir" / "odd\\name.jsonl"
    path.write_bytes(b"{}\n")
    m = service.create_migration("odd")
    with pytest.raises(InvalidBatch, match="backslash"):
        service.register_files(m.migration_id, [path])


def test_the_longest_generated_migration_id_is_valid(service):
    m = service.create_migration("x" * 100)
    assert len(m.migration_id) == 47 and service.workspace.migration_exists(m.migration_id)
