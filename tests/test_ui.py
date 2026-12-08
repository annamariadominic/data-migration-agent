"""The Streamlit app, driven with AppTest (ADR-0014)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from dma.service import Upload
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


BUILT = {
    "pages/migrations.py",
    "pages/source_profile.py",
    "pages/runs_report.py",
    "pages/generated_code.py",
}


@pytest.mark.parametrize("path", [p for p, _, _ in PAGES if p not in BUILT])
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


# --- Runs & Report and Code (issue #8) ----------------------------------------------------------

RUN_ID = "20261208T100000Z-abcdef"


def _with_batch(service):
    from dma.service import Upload

    m = service.create_migration("run me")
    batch = service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=LINES)])
    return m, batch


def _fabricate_run(service, migration_id, tables, status="partially_published"):
    import json

    run_dir = service.workspace.migration_dir(migration_id) / "runs" / RUN_ID
    (run_dir / "generated").mkdir(parents=True)
    (run_dir / "generated" / "silver.py").write_text("def build_business(parsed): ...\n")
    (run_dir / "generated" / "config.yaml").write_text("run_id: x\n")
    record = {"run_id": RUN_ID, "status": status, "exit_code": 2, "spec_version": 1}
    (run_dir / "run.json").write_text(json.dumps(record))
    report = {"run_id": RUN_ID, "batch_id": "b", "spec_version": 1, "status": status}
    report |= {"exit_code": 2, "tables": tables}
    (run_dir / "report.json").write_text(json.dumps(report))


def test_the_dev_spec_is_labelled_and_an_unready_spec_cannot_run(app, service):
    m, _ = _with_batch(service)
    app.switch_page("pages/runs_report.py").run()
    assert app.button(key="run").disabled

    app.button(key="use_dev_spec").click().run()

    assert not app.exception
    assert service.get_spec(m.migration_id).spec_version == 1
    assert "Hand-written spec (development)" in _texts(app)
    # the unit-tier contract stub has no fields, so readiness lists every missing path
    assert "business_id is not in the contract" in app.warning[0].value
    assert app.button(key="run").disabled


def test_run_pipeline_runs_behind_a_spinner_and_reports(app, service, monkeypatch):
    import subprocess

    m, batch = _with_batch(service)
    service.use_dev_spec(m.migration_id, batch.batch_id)
    monkeypatch.setattr("dma.service.core.Service.check_readiness", lambda *a, **k: [])

    def fake(package):
        import json

        report = {"run_id": package.parent.name, "batch_id": batch.batch_id, "spec_version": 1}
        report |= {"status": "published", "exit_code": 0, "tables": {}}
        (package.parent / "report.json").write_text(json.dumps(report))
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr("dma.service.runs._run_package", fake)
    app.switch_page("pages/runs_report.py").run()
    app.button(key="run").click().run()

    assert not app.exception
    (run,) = service.list_runs(m.migration_id)
    assert run.status == "published" and run.run_id in app.success[0].value


def test_the_report_shows_counts_rules_quarantine_and_previews_of_published_tables_only(
    app, service
):
    m, _ = _with_batch(service)
    preview = [{"business_id": f"b{n}"} for n in range(20)]
    rules = [
        {"rule_id": "r-002", "kind": "range", "column": "stars", "severity": "quarantine"}
        | {"level": "row", "failed": 1},
        {"rule_id": "primary_key_unique", "kind": "unique", "column": "business_id"}
        | {"severity": "fail", "level": "table", "failed": 0},
    ]
    tables = {
        "bronze": {"layer": "bronze", "status": "published", "row_count": 3, "parse_errors": 1},
        "business": {
            "layer": "silver",
            "status": "published",
            "row_count": 25,
            "preview": preview,
            "transform_failed": 0,
            "quarantined": 2,
            "deduplicated": 2,
            "rules": rules,
            "quarantine": {"row_count": 2, "reasons": {"parse_error": 1, "r-002": 1}},
        },
        "orders": {"layer": "silver", "status": "failed", "reason": "r-009 failed for 3 rows"},
        "lines": {
            "layer": "silver",
            "status": "blocked",
            "reason": "orders did not publish; not processed: 3 records",
        },
    }
    _fabricate_run(service, m.migration_id, tables)
    report = json.loads((_run_dir(service, m.migration_id) / "report.json").read_text())
    report["ledger"] = {"status": "written", "row_count": 6, "outcomes": {"all_loaded": 6}}
    (_run_dir(service, m.migration_id) / "report.json").write_text(json.dumps(report))

    app.switch_page("pages/runs_report.py").run()

    assert not app.exception
    counts = str(app.table[0].value)
    assert "business" in counts and "orders" in counts and "lines" in counts
    errors = " ".join(e.value for e in app.error)
    assert "r-009 failed for 3 rows" in errors and "not processed: 3 records" in errors
    tables_text = " ".join(str(t.value) for t in app.table)
    assert "r-002" in tables_text and "primary_key_unique" in tables_text
    assert "parse_error" in tables_text
    assert "Disposition ledger: 6 rows (all_loaded 6)" in _texts(app)
    assert len(app.dataframe) == 2  # bronze and business; failed and blocked show no data
    assert len(app.dataframe[1].value) == 20
    assert "first 20 of 25 rows" in _texts(app)


def test_the_report_shows_a_gold_table_with_its_fail_rules_and_a_preview(app, service):
    m, _ = _with_batch(service)
    rules = [
        {"rule_id": "grain_unique", "kind": "unique", "column": "state", "severity": "fail"}
        | {"level": "table", "failed": 0},
        {"rule_id": "control_total", "kind": "control_total", "column": "businesses"}
        | {"severity": "fail", "level": "table", "failed": 0},
    ]
    tables = {
        "bronze": {"layer": "bronze", "status": "published", "row_count": 3},
        "business": {"layer": "silver", "status": "published", "row_count": 3},
        "open_business_by_state": {
            "layer": "gold",
            "status": "published",
            "row_count": 2,
            "preview": [{"state": "AZ", "businesses": 2}, {"state": "NV", "businesses": 1}],
            "input": 3,
            "filtered": 3,
            "loaded": 2,
            "rules": rules,
        },
    }
    _fabricate_run(service, m.migration_id, tables)

    app.switch_page("pages/runs_report.py").run()

    assert not app.exception
    assert "filtered" in str(app.table[0].value)
    tables_text = " ".join(str(t.value) for t in app.table)
    assert "grain_unique" in tables_text and "control_total" in tables_text
    assert "first 2 of 2 rows" in _texts(app)
    assert [r["state"] for r in app.dataframe[-1].value.to_dict("records")] == ["AZ", "NV"]


def _run_dir(service, migration_id):
    return service.workspace.migration_dir(migration_id) / "runs" / RUN_ID


def test_the_code_page_shows_the_generated_package(app, service):
    m, _ = _with_batch(service)
    _fabricate_run(service, m.migration_id, {})

    app.switch_page("pages/generated_code.py").run()

    assert not app.exception
    assert app.selectbox(key="code_file").options == ["config.yaml", "silver.py"]
    assert "def build_business" in app.code[0].value
    app.selectbox(key="code_file").set_value("config.yaml").run()
    assert app.code[0].value.strip() == "run_id: x"


def test_a_run_without_a_package_says_so(app, service):
    import json

    m, _ = _with_batch(service)
    run_dir = service.workspace.migration_dir(m.migration_id) / "runs" / RUN_ID
    run_dir.mkdir(parents=True)
    record = {"run_id": RUN_ID, "status": "failed", "error": "the run could not start: boom"}
    (run_dir / "run.json").write_text(json.dumps(record))

    app.switch_page("pages/generated_code.py").run()
    assert not app.exception and "generated no package" in _texts(app)
    app.switch_page("pages/runs_report.py").run()
    assert not app.exception
    assert "the run could not start: boom" in app.code[0].value


def _register_with_contract(service, monkeypatch, data, fields):
    import json

    def infer(landing, out, batch_id):
        contract = {
            "batch_id": batch_id,
            "spark_schema": {"type": "struct", "fields": []},
            "fields": [{"path": p, "type": t, "all_null": n} for p, t, n in fields],
            "schema_fingerprint": "f" * 16,
            "parseable_records": 0,
            "parse_error_records": 0,
        }
        out.write_text(json.dumps(contract))

    monkeypatch.setattr("dma.service.batches.run_infer_schema", infer)
    m = service.create_migration("profile me")
    batch = service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=data)])
    return m, batch


def test_source_and_profile_without_migrations(app):
    app.switch_page("pages/source_profile.py").run()
    assert not app.exception
    assert app.title[0].value == "Source & Profile"
    assert "No migrations yet" in _texts(app)


def test_source_and_profile_without_a_batch(app, service):
    service.create_migration("empty")
    app.switch_page("pages/source_profile.py").run()
    assert not app.exception
    assert "no batches yet" in _texts(app)


def test_source_and_profile_shows_paths_nulls_embedded_strings_and_keys(app, service, monkeypatch):
    data = (
        b'{"id": "a", "attrs": "{\'wifi\': True}", "note": null}\n'
        b'{"id": "b", "attrs": "{\'lot\': False}", "note": null}\n'
        b"bad\n"
    )
    fields = [("attrs", "string", False), ("id", "string", False), ("note", "string", True)]
    m, batch = _register_with_contract(service, monkeypatch, data, fields)

    app.switch_page("pages/source_profile.py").run()

    assert not app.exception and not app.error
    texts = _texts(app)
    profile = service.get_profile(m.migration_id, batch.batch_id)
    assert profile.profile_id in texts and "f" * 16 in texts
    paths = app.dataframe[0].value
    rows = {r["path"]: r for r in paths.to_dict("records")}
    assert list(rows) == ["attrs", "id", "note"]
    assert rows["note"]["null rate"] == 1.0 and rows["note"]["all null"]
    assert rows["attrs"]["embedded"] == "python_literal"
    (embedded,) = app.dataframe[1].value.to_dict("records")
    assert (embedded["path"], embedded["keys"]) == ("attrs", "lot, wifi")
    keys = app.dataframe[2].value.to_dict("records")
    assert {"path": "id", "rows": "one per record"} in keys


def test_source_data_is_never_rendered_as_markdown(app, service, monkeypatch):
    data = b'{"x": "{\\"[click](https://evil.example)\\": 1}"}\n' * 2
    _register_with_contract(service, monkeypatch, data, [("x", "string", False)])
    app.switch_page("pages/source_profile.py").run()
    assert not app.exception
    assert "evil.example" not in " ".join(e.value for e in app.markdown)
    (embedded,) = app.dataframe[1].value.to_dict("records")
    assert embedded["keys"] == "[click](https://evil.example)"


def test_source_and_profile_reports_a_missing_contract(app, service, monkeypatch):
    m, batch = _register_with_contract(
        service, monkeypatch, b'{"a": 1}\n', [("a", "bigint", False)]
    )
    (service.workspace.batch_dir(m.migration_id, batch.batch_id) / "contract.json").unlink()
    app.switch_page("pages/source_profile.py").run()
    assert not app.exception
    assert "no source contract" in app.error[0].value
