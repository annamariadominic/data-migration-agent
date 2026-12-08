"""The Streamlit app, driven with AppTest (ADR-0014)."""

from __future__ import annotations

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from dma.ui.navigation import PAGES

pytestmark = pytest.mark.unit

APP = Path(__file__).resolve().parents[1] / "src" / "dma" / "ui" / "app.py"
LINES = b'{"a": 1}\n{"a": 2}\nbad\n'


@pytest.fixture
def app(config_path, monkeypatch):
    monkeypatch.setenv("DMA_CONFIG", str(config_path))
    at = AppTest.from_file(str(APP), default_timeout=30)
    at.run()
    assert not at.exception
    return at


def _texts(at):
    return " ".join(
        e.value
        for kind in ("markdown", "caption", "info", "success", "error")
        for e in at.get(kind)
    )


def test_navigation_has_the_nine_pages():
    assert [title for _, title, _ in PAGES] == [
        "Migrations",
        "Source & Profile",
        "Objective",
        "Design",
        "Mappings & Review",
        "Code",
        "Runs & Report",
        "Drift",
        "Evaluation",
    ]
    for path, _, _ in PAGES:
        assert (APP.parent / path).is_file(), path


def test_migrations_is_the_start_page_and_starts_empty(app):
    assert app.title[0].value == "Migrations"
    assert "No migrations yet." in _texts(app)


@pytest.mark.parametrize("path", [p for p, _, _ in PAGES[1:]])
def test_unbuilt_pages_say_so(app, path):
    app.switch_page(path).run()
    assert not app.exception
    assert "not built yet" in app.info[0].value


def test_new_migration_from_the_data_directory(app, service, tmp_path):
    (tmp_path / "datadir" / "a.jsonl").write_bytes(LINES)
    app.run()  # pick up the new file
    app.text_input(key="name").input("Yelp businesses")
    app.text_area(key="objective").input("one row per business")
    app.multiselect(key="files").select("a.jsonl")
    app.button(key="create").click().run()

    assert not app.exception and not app.error
    (m,) = service.list_migrations()
    assert m.name == "Yelp businesses" and m.objective_text == "one row per business"
    assert m.batch_count == 1
    (batch,) = service.list_batches(m.migration_id)
    assert batch.files[0].origin == "referenced" and batch.record_count == 3
    assert m.migration_id in app.success[0].value and batch.batch_id in app.success[0].value
    assert f"Yelp businesses · {m.migration_id}" in [e.label for e in app.expander]


def test_new_migration_from_an_upload(app, service):
    app.radio(key="source").set_value("Upload").run()
    app.text_input(key="name").input("uploaded")
    app.file_uploader(key="uploads").set_value(("part.jsonl", LINES, "application/json")).run()
    app.button(key="create").click().run()

    assert not app.exception and not app.error
    (m,) = service.list_migrations()
    (batch,) = service.list_batches(m.migration_id)
    assert batch.files[0].path == "part.jsonl" and batch.files[0].origin == "copied"


def test_new_migration_without_files(app, service):
    app.text_input(key="name").input("no files yet")
    app.button(key="create").click().run()
    (m,) = service.list_migrations()
    assert m.batch_count == 0


def test_a_name_is_required(app, service):
    app.button(key="create").click().run()
    assert "name" in app.error[0].value
    assert service.list_migrations() == []


def test_the_listing_shows_runs(app, service, tmp_path):
    import json

    m = service.create_migration("with a run")
    run_dir = tmp_path / "ws" / "migrations" / m.migration_id / "runs" / "20261208T100000Z-aaaaaa"
    run_dir.mkdir()
    (run_dir / "run.json").write_text(
        json.dumps({"run_id": "20261208T100000Z-aaaaaa", "status": "published"})
    )
    app.run()
    assert len(app.table) == 1
    assert "20261208T100000Z-aaaaaa" in str(app.table[0].value)


def test_a_failed_batch_leaves_no_migration(app, service):
    app.radio(key="source").set_value("Upload").run()
    app.text_input(key="name").input("duplicates")
    app.file_uploader(key="uploads").set_value(
        [("a.jsonl", LINES, "application/json"), ("a.jsonl", b"{}\n", "application/json")]
    ).run()
    app.button(key="create").click().run()
    assert "appears twice" in app.error[0].value
    assert service.list_migrations() == []
