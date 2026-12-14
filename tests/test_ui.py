"""The Streamlit app, driven with AppTest (ADR-0014)."""

from __future__ import annotations

import json
import os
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
        "Runs & Report",  # a run generates the code, so Code follows it
        "Code",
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
    "pages/objective.py",
    "pages/drift.py",
    "pages/design.py",
    "pages/mappings_review.py",
    "pages/evaluation.py",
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


def _fabricate_run(service, migration_id, tables, status="partially_published", spec_version=1):
    import json

    run_dir = service.workspace.migration_dir(migration_id) / "runs" / RUN_ID
    (run_dir / "generated").mkdir(parents=True)
    (run_dir / "generated" / "silver.py").write_text("def build_business(parsed): ...\n")
    (run_dir / "generated" / "config.yaml").write_text("run_id: x\n")
    record = {"run_id": RUN_ID, "status": status, "exit_code": 2, "spec_version": spec_version}
    (run_dir / "run.json").write_text(json.dumps(record))
    report = {"run_id": RUN_ID, "batch_id": "b", "spec_version": spec_version, "status": status}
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
    monkeypatch.setattr("dma.service.core.readiness_findings", lambda *a, **k: [])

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


def _parquet_table(folder, rows):
    """A one-file Delta table the report reads without Spark."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    (folder / "_delta_log").mkdir(parents=True)
    pq.write_table(pa.table(rows), folder / "p.parquet")
    (folder / "_delta_log" / f"{0:020d}.json").write_text('{"add": {"path": "p.parquet"}}\n')


def test_the_report_summarizes_charts_gold_and_pairs_duplicates(app, service):
    m, _ = _with_batch(service)
    mid = m.migration_id
    gold = {"city": ["a", "b", "c"] * 10, "open": [True, False] * 15, "n": list(range(30))}
    dedup = {"id": ["k1"], "_reason": ["duplicate: key held by the kept row"], "_src_pos": [6]}
    tables = {
        "bronze": {"layer": "bronze", "status": "published", "row_count": 40},
        "item": {
            "layer": "silver", "status": "published", "row_count": 37, "input": 40,
            "quarantined": 2, "deduplicated": 1, "transform_failed": 2,
            "dedup_log": {"row_count": 1, "reasons": {"duplicate": 1}, "path": "x"},
        },
        "per_city": {"layer": "gold", "status": "published", "row_count": 30,
                     "preview": [{"city": "a", "open": True, "n": 0}]},
    }  # fmt: skip
    _fabricate_run(service, mid, tables, status="published")
    staging = _run_dir(service, mid) / "staging"
    _parquet_table(staging / "gold" / "per_city", gold)
    _parquet_table(staging / "silver" / "item", {"id": ["k1"], "_src_pos": [1]})
    _parquet_table(staging / "dedup_log" / "item", dedup)

    app.switch_page("pages/runs_report.py").run()
    assert not app.exception
    assert "3 of 3 tables published" in app.success[0].value
    metrics = {x.label: x.value for x in app.metric}
    assert metrics["Retention"] == "95.0%" and metrics["Tables published"] == "3 / 3"
    assert metrics["Transformation failures"] == "2" and metrics["Duplicates removed"] == "1"
    (pairs,) = _frames_with(app, "row")
    assert list(pairs["row"]) == ["1 · discarded", "1 · kept"]
    assert list(pairs["_src_pos"]) == [6, 1]
    (rows,) = [d.value for d in app.dataframe if len(d.value) == 30]  # the whole gold table
    assert sorted(rows["n"]) == list(range(30))
    assert app.selectbox(key="gold_measure").value == "n"
    assert app.selectbox(key="gold_how:n").value == "sum"


def test_the_code_page_shows_the_generated_package(app, service):
    m, _ = _with_batch(service)
    _fabricate_run(service, m.migration_id, {})

    app.switch_page("pages/generated_code.py").run()

    assert not app.exception
    assert app.selectbox(key="code_file").options == ["config.yaml", "silver.py"]
    assert "def build_business" in app.code[0].value
    app.selectbox(key="code_file").set_value("config.yaml").run()
    assert app.code[0].value.strip() == "run_id: x"


def test_the_code_page_separates_runtime_files_and_offers_the_package(app, service):
    m, _ = _with_batch(service)
    _fabricate_run(service, m.migration_id, {})
    runtime = _run_dir(service, m.migration_id) / "generated" / "dma_runtime"
    runtime.mkdir()
    (runtime / "ops.py").write_text("def trim(c): ...\n")

    app.switch_page("pages/generated_code.py").run()
    assert not app.exception
    assert app.selectbox(key="code_file").options == ["config.yaml", "silver.py"]
    app.segmented_control(key="code_group").set_value("Reusable runtime").run()
    assert app.selectbox(key="code_file").options == ["dma_runtime/ops.py"]
    assert "def trim" in app.code[0].value
    assert "2 generated file(s), 1 runtime file(s)" in _texts(app)
    assert any(e.type == "download_button" for e in app.get("download_button"))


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
    """Register `data` with a stubbed contract of `fields`, consistent with the manifest."""
    import json

    from dma.spec.fingerprint import schema_fingerprint

    def parses(line):
        try:
            json.loads(line)
        except ValueError:
            return False
        return True

    lines = [line for line in data.splitlines() if line.strip()]
    good = sum(parses(line) for line in lines)

    def infer(landing, out, batch_id):
        contract = {
            "batch_id": batch_id,
            "spark_schema": {"type": "struct", "fields": []},
            "fields": [{"path": p, "type": t, "all_null": n} for p, t, n in fields],
            "schema_fingerprint": schema_fingerprint(fields),
            "parseable_records": good,
            "parse_error_records": len(lines) - good,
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
    assert profile.profile_id in texts and profile.schema_fingerprint in texts
    paths = app.dataframe[0].value
    rows = {r["path"]: r for r in paths.to_dict("records")}
    assert list(rows) == ["attrs", "id", "note"]
    assert rows["note"]["null rate"] == 1.0 and rows["note"]["all null"]
    assert rows["attrs"]["embedded"] == "python_literal"
    (embedded,) = app.dataframe[1].value.to_dict("records")
    assert (embedded["path"], embedded["keys"]) == ("attrs", "lot, wifi")
    keys = app.dataframe[2].value.to_dict("records")
    assert {"path": "id", "rows": "one per record"} in keys


def test_source_and_profile_shows_how_strings_spell_scalars(app, service, monkeypatch):
    data = b"".join(
        b'{"flag": "%s", "code": "%s"}\n' % (flag, code)
        for flag, code in [(b"True", b"007"), (b"False", b"012"), (b"None", b"345")] * 4
    )
    fields = [("code", "string", False), ("flag", "string", False)]
    _register_with_contract(service, monkeypatch, data, fields)
    app.switch_page("pages/source_profile.py").run()
    assert not app.exception
    (encoding,) = _frames_with(app, "spelled as")
    rows = {r["path"]: r for r in encoding.to_dict("records")}
    assert rows["flag"]["spelled as"] == "boolean literal"
    assert rows["flag"]["null literal"] == pytest.approx(1 / 3, abs=1e-4)  # shares are rounded
    assert "leading zeros" in rows["code"]["signals"]
    app.segmented_control(key="encoding_view").set_value("Observations").run()
    (encoding,) = _frames_with(app, "spelled as")
    flag = next(r for r in encoding.to_dict("records") if r["path"] == "flag")
    assert (flag["boolean literal"], flag["null literal"]) == (8, 4)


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


# --- Objective (issue #13) --------------------------------------------------------------------


def _objective_proposal(statement):
    return {
        "statement": statement,
        "use_cases": ["scan"],
        "key_questions": ["Which city rates best?", "How many per city?", "Spread?"],
        "critical_fields": [{"path": "stars", "reason": "ratings"}],
        "assumptions": [f"{statement}: stars are 0-5"],
    }


@pytest.fixture
def framed(service, monkeypatch, inline_jobs):
    """A migration with a profiled batch, and L1 answering from a script."""
    from dma.llm import ScriptedTransport

    def make(script, objective=None):
        transport = ScriptedTransport(script)
        monkeypatch.setattr(
            "dma.service.core.default_transports", lambda *_: {"anthropic": transport}
        )
        fields = [("city", "string", False), ("id", "string", False), ("stars", "double", False)]
        data = b'{"id": "a", "stars": 4.5, "city": "X"}\n{"id": "b", "stars": 3.0, "city": "Y"}\n'
        m, batch = _register_with_contract(service, monkeypatch, data, fields)
        if objective is not None:
            path = service.workspace.migration_dir(m.migration_id) / "migration.json"
            record = json.loads(path.read_text()) | {"objective_text": objective}
            path.write_text(json.dumps(record))
        return m, batch, transport

    return make


def _editor(widgets, label):
    """The objective editor's widget whose label starts with `label` (keys change per framing)."""
    (widget,) = [w for w in widgets if w.label.startswith(label)]
    return widget


def test_reframing_replaces_the_edited_proposal(app, service, framed):
    m, _, _ = framed(
        [_objective_proposal("First"), _objective_proposal("Second")], objective="ratings"
    )
    app.switch_page("pages/objective.py").run()
    app.button(key="frame").click().run()
    _editor(app.text_area, "Statement").input("First, edited").run()

    app.text_area(key=f"objective_text_{m.migration_id}").input("something else").run()
    app.button(key="frame").click().run()

    assert _editor(app.text_area, "Statement").value == "Second"
    app.button(key="confirm").click().run()
    assert service.get_objective(m.migration_id).statement == "Second"


def test_the_objective_text_follows_the_selected_migration(app, service, framed):
    first, _, _ = framed([], objective="first text")
    second, _, _ = framed([], objective="second text")
    app.switch_page("pages/objective.py").run()
    app.selectbox(key="migration").set_value(first.migration_id).run()
    assert app.text_area(key=f"objective_text_{first.migration_id}").value == "first text"
    app.selectbox(key="migration").set_value(second.migration_id).run()
    assert app.text_area(key=f"objective_text_{second.migration_id}").value == "second text"


def test_candidate_labels_never_render_llm_text_as_markdown(app, framed):
    answer = {
        "candidates": [_objective_proposal(f"[Goal {n}](https://evil.example)") for n in (1, 2, 3)]
    }
    framed([answer])
    app.switch_page("pages/objective.py").run()
    app.button(key="frame").click().run()
    assert app.radio(key="candidate").options == [  # AppTest lists the formatted labels
        "Candidate 1",
        "Candidate 2",
        "Candidate 3",
    ]
    assert "evil.example" not in " ".join(e.value for e in app.markdown)


def _fresh_session():
    """A new browser session on the app: nothing carried over in session state."""
    at = AppTest.from_file(str(APP), default_timeout=30)
    at.run()
    return at.switch_page("pages/objective.py").run()


def test_a_framing_that_ended_unwatched_is_recovered_without_calling_l1(app, service, framed):
    m, batch, transport = framed([_objective_proposal("Ratings by city")], objective="ratings")
    job = service.start_frame_objective(m.migration_id, batch.batch_id, "ratings")
    assert job.status == "succeeded"  # it ended before any page followed it
    calls = len(transport.requests)

    page = _fresh_session()

    assert not page.exception and not page.error
    assert page.selectbox(key="batch").value == batch.batch_id
    assert _editor(page.text_area, "Statement").value == "Ratings by city"
    assert len(transport.requests) == calls
    page.button(key="confirm").click().run()
    assert service.get_objective(m.migration_id).statement == "Ratings by city"

    again = _fresh_session()  # confirmed drafts never come back

    assert not again.exception
    assert not [w for w in again.text_area if w.label.startswith("Statement")]
    assert again.subheader[0].value == "Confirmed objective v001"


def test_objective_page_without_migrations(app):
    app.switch_page("pages/objective.py").run()
    assert not app.exception
    assert "No migrations yet" in _texts(app)


def test_the_objective_text_is_framed_edited_and_confirmed(app, service, framed):
    m, _, transport = framed([_objective_proposal("Ratings by city")], objective="ratings by city")
    app.switch_page("pages/objective.py").run()
    assert app.text_area(key=f"objective_text_{m.migration_id}").value == "ratings by city"
    assert "No objective confirmed yet" in _texts(app)

    app.button(key="frame").click().run()

    assert not app.exception and not app.error
    assert "ratings by city" in transport.requests[0].prompt
    assert "Live" in _texts(app)
    assert _editor(app.text_area, "Statement").value == "Ratings by city"
    assert _editor(app.multiselect, "Critical fields").value == ["stars"]
    assert "Ratings by city: stars are 0-5" in _editor(app.text_area, "Assumptions").value

    _editor(app.text_area, "Key questions").input(
        "Which city rates best?\nWhat is open late?"
    ).run()
    _editor(app.multiselect, "Critical fields").select("city").run()
    app.button(key="confirm").click().run()

    assert not app.exception and not app.error
    objective = service.get_objective(m.migration_id)
    assert objective.edited and objective.objective_version == 1
    assert [q.text for q in objective.key_questions] == [
        "Which city rates best?",
        "What is open late?",
    ]
    assert [str(f.path) for f in objective.critical_fields] == ["stars", "city"]
    assert "v001" in app.success[0].value


def test_without_text_the_user_picks_one_of_three_candidates(app, service, framed):
    answer = {"candidates": [_objective_proposal(f"Goal {n}") for n in (1, 2, 3)]}
    m, _, _ = framed([answer])
    app.switch_page("pages/objective.py").run()

    app.button(key="frame").click().run()
    assert not app.exception and not app.error
    assert len(app.radio(key="candidate").options) == 3

    app.radio(key="candidate").set_value(2).run()
    assert _editor(app.text_area, "Statement").value == "Goal 3"
    app.button(key="confirm").click().run()

    objective = service.get_objective(m.migration_id)
    assert objective.statement == "Goal 3" and objective.inferred and not objective.edited


def test_a_replayed_framing_is_marked_and_the_confirmed_objective_shown(app, service, framed):
    m, batch, _ = framed([_objective_proposal("Ratings by city")], objective="ratings")
    (draft,) = service.frame_objective(m.migration_id, batch.batch_id, "ratings")
    service.confirm_objective(m.migration_id, draft)

    app.switch_page("pages/objective.py").run()
    assert not app.exception
    assert app.subheader[0].value == "Confirmed objective v001" and "Live" in _texts(app)
    assert "Which city rates best?" in str(app.table[0].value)

    app.button(key="frame").click().run()
    assert "Replayed" in _texts(app)


def test_an_invalid_edit_is_refused_and_nothing_is_confirmed(app, service, framed):
    m, _, _ = framed([_objective_proposal("Ratings by city")], objective="ratings")
    app.switch_page("pages/objective.py").run()
    app.button(key="frame").click().run()
    _editor(app.text_area, "Key questions").input("").run()
    app.button(key="confirm").click().run()
    assert not app.exception
    assert "not valid" in app.error[0].value
    assert service.list_objectives(m.migration_id) == []


def test_a_framing_failure_is_shown(app, framed):
    framed([_objective_proposal("x") | {"key_questions": []}] * 3, objective="ratings")
    app.switch_page("pages/objective.py").run()
    app.button(key="frame").click().run()
    assert not app.exception
    assert "3 to 7 key questions" in app.error[0].value


def test_framing_runs_as_a_job_the_page_polls(app, service, framed, monkeypatch):
    m, _, _ = framed([_objective_proposal("Ratings by city")], objective="ratings")
    monkeypatch.setattr("dma.service.jobs.spawn_runner", lambda *_: os.getpid())  # still busy
    app.switch_page("pages/objective.py").run()

    app.button(key="frame").click().run()

    assert not app.exception
    (job,) = service.list_jobs(m.migration_id)
    assert job.status == "queued" and job.job_id in _texts(app)
    assert not [w for w in app.text_area if w.label.startswith("Statement")]
    assert app.button(key="frame").disabled

    service.run_job(m.migration_id, job.job_id)  # the runner finishes between two polls
    app.run()

    assert not app.exception and not app.error
    assert _editor(app.text_area, "Statement").value == "Ratings by city"
    assert not app.button(key="frame").disabled


def test_a_running_job_is_shown_after_a_reload(app, service, framed, config_path, monkeypatch):
    m, batch, _ = framed([], objective="ratings")
    monkeypatch.setattr("dma.service.jobs.spawn_runner", lambda *_: os.getpid())
    job = service.start_frame_objective(m.migration_id, batch.batch_id, "ratings")

    fresh = AppTest.from_file(str(APP), default_timeout=30)
    fresh.run()
    fresh.switch_page("pages/objective.py").run()

    assert not fresh.exception
    assert job.job_id in _texts(fresh) and fresh.button(key="frame").disabled


def test_a_job_on_another_batch_shows_its_drafts_on_that_batch(app, service, framed, monkeypatch):
    m, first, _ = framed([_objective_proposal("On the second batch")], objective="ratings")
    second = service.register_uploads(
        m.migration_id, [Upload(name="b.jsonl", data=b'{"id": "c", "stars": 1.0, "city": "Z"}\n')]
    )
    monkeypatch.setattr("dma.service.jobs.spawn_runner", lambda *_: os.getpid())
    job = service.start_frame_objective(m.migration_id, second.batch_id, "ratings")
    app.switch_page("pages/objective.py").run()
    assert app.selectbox(key="batch").value == second.batch_id

    service.run_job(m.migration_id, job.job_id)
    app.selectbox(key="batch").set_value(first.batch_id).run()  # chosen while it ran

    assert not app.exception
    assert app.selectbox(key="batch").value == second.batch_id
    assert _editor(app.text_area, "Statement").value == "On the second batch"


# --- Drift -------------------------------------------------------------------------------------

BUSINESS = {"business_id": "a", "name": "A", "city": "Reno", "stars": 4.5, "is_open": 1}


def _jsonl(record: dict) -> bytes:
    return json.dumps(record).encode() + b"\n"


def test_drift_without_an_approved_spec_says_so(app, service):
    m = service.create_migration("drift")
    service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=_jsonl(BUSINESS))])
    app.switch_page("pages/drift.py").run()
    assert not app.exception
    assert "has none yet" in _texts(app)


@pytest.mark.usefixtures("flat_contracts")
def test_drift_shows_the_verdict_changes_renames_and_blocked_tables(app, service):
    m = service.create_migration("drift")
    first = service.register_uploads(
        m.migration_id, [Upload(name="a.jsonl", data=_jsonl(BUSINESS))]
    )
    service.use_dev_spec(m.migration_id, first.batch_id)
    renamed = {**{k: v for k, v in BUSINESS.items() if k != "stars"}, "rating_value": 4.5}
    service.register_uploads(m.migration_id, [Upload(name="b.jsonl", data=_jsonl(renamed))])

    app.switch_page("pages/drift.py").run()  # the newest batch is selected first

    assert not app.exception
    assert app.error[0].value == "The batch cannot run on the approved spec."

    def frame(*columns):  # the one table with exactly these columns
        (found,) = [d.value for d in app.dataframe if list(d.value.columns) == list(columns)]
        return found.to_dict("records")

    reasons, blocked = frame("reason"), frame("table", "reason")
    changed = frame("path", "change", "old type", "new type", "impact", "mappings", "detail")
    renames = frame("removed", "added", "types", "similarity")
    changes = {r["path"]: r for r in changed}
    assert changes["stars"]["change"] == "removed" and changes["stars"]["impact"] == "blocked"
    assert changes["rating_value"]["impact"] == "unmapped"
    (rename,) = renames
    assert (rename["removed"], rename["added"]) == ("stars", "rating_value")
    assert "business" in {r["table"] for r in blocked}
    assert any("business" in r["reason"] for r in reasons)
    affected = frame("mapping", "target", "reads", "change", "impact")
    assert any(r["reads"] == "stars" and r["impact"] == "blocked" for r in affected)
    assert all(r["target"] for r in affected)  # named from the approved spec
    options = " ".join(m.value for m in app.markdown)
    assert "Correct the source files" in options
    assert "Remap a renamed field" in options and "not built yet" in options
    assert _metric(app, "Removed fields") == "1" and _metric(app, "Added fields") == "1"


@pytest.mark.usefixtures("flat_contracts")
def test_a_later_batch_is_registered_and_compared_on_the_drift_page(app, service, config_path):
    m = service.create_migration("drift")
    first = service.register_uploads(
        m.migration_id, [Upload(name="a.jsonl", data=_jsonl(BUSINESS))]
    )
    service.use_dev_spec(m.migration_id, first.batch_id)
    data_dir = service.settings.config.data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "later.jsonl").write_bytes(_jsonl({**BUSINESS, "extra": 1}))

    app.switch_page("pages/drift.py").run()
    assert app.button(key="drift_register").disabled  # nothing chosen yet
    app.multiselect(key="drift_files").set_value(["later.jsonl"]).run()
    app.button(key="drift_register").click().run()

    assert not app.exception
    (later,) = [b for b in service.list_batches(m.migration_id) if b.batch_id != first.batch_id]
    assert app.selectbox(key="batch").value == later.batch_id  # shown at once
    assert f"Registered batch {later.batch_id}: 1 records" in app.success[0].value
    assert _metric(app, "Added fields") == "1"
    assert "Ignore the added fields" in " ".join(m.value for m in app.markdown)


@pytest.mark.usefixtures("flat_contracts")
def test_drift_for_the_batch_the_spec_is_pinned_to(app, service):
    m = service.create_migration("drift")
    first = service.register_uploads(
        m.migration_id, [Upload(name="a.jsonl", data=_jsonl(BUSINESS))]
    )
    service.use_dev_spec(m.migration_id, first.batch_id)
    app.switch_page("pages/drift.py").run()
    assert not app.exception
    assert "pinned to this batch" in _texts(app)


@pytest.mark.usefixtures("flat_contracts")
def test_drift_shows_the_batch_runs_partially_published_tables(app, service):
    m = service.create_migration("drift")
    first = service.register_uploads(
        m.migration_id, [Upload(name="a.jsonl", data=_jsonl(BUSINESS))]
    )
    service.use_dev_spec(m.migration_id, first.batch_id)
    second = service.register_uploads(
        m.migration_id, [Upload(name="b.jsonl", data=_jsonl({**BUSINESS, "extra": 1}))]
    )
    why = "categories was removed and has a rename candidate; remap it"
    _fabricate_run(
        service,
        m.migration_id,
        {
            "business": {"layer": "silver", "status": "published", "row_count": 1},
            "business_category": {
                "layer": "silver",
                "status": "blocked",
                "reason": f"{why}; not processed: 1 records",
            },
        },
    )
    run_json = service.workspace.migration_dir(m.migration_id) / "runs" / RUN_ID / "run.json"
    run_json.write_text(
        json.dumps({**json.loads(run_json.read_text()), "batch_id": second.batch_id})
    )

    app.switch_page("pages/drift.py").run()

    assert not app.exception
    assert "partially published" in _texts(app)
    tables = {r["table"]: r for r in app.dataframe[-1].value.to_dict("records")}
    assert tables["business"]["status"] == "published"
    assert tables["business_category"]["status"] == "blocked"
    assert tables["business_category"]["reason"] == f"{why}; not processed: 1 records"

    app.selectbox(key="batch").set_value(first.batch_id).run()
    assert not app.exception


@pytest.mark.usefixtures("flat_contracts")
def test_drift_tells_a_runs_kept_report_from_the_current_assessment(app, service):
    import hashlib

    m = service.create_migration("drift")
    first = service.register_uploads(
        m.migration_id, [Upload(name="a.jsonl", data=_jsonl(BUSINESS))]
    )
    service.use_dev_spec(m.migration_id, first.batch_id)
    second = service.register_uploads(
        m.migration_id, [Upload(name="b.jsonl", data=_jsonl({**BUSINESS, "extra": 1}))]
    )
    _fabricate_run(service, m.migration_id, {})
    run_dir = service.workspace.migration_dir(m.migration_id) / "runs" / RUN_ID
    current = service.get_drift_report(m.migration_id, second.batch_id)
    # the run used an older assessment: another verdict and a blocked table
    used = current.model_copy(
        update={"verdict": "requires_remap", "blocked_tables": {"business_category": "old"}}
    )
    kept = (json.dumps(used.model_dump(mode="json"), indent=2, sort_keys=True) + "\n").encode()
    (run_dir / "drift_report.json").write_bytes(kept)
    record = json.loads((run_dir / "run.json").read_text())
    record |= {"batch_id": second.batch_id}
    record |= {"drift_report_sha256": hashlib.sha256(kept).hexdigest()}
    (run_dir / "run.json").write_text(json.dumps(record))

    app.switch_page("pages/drift.py").run()

    assert not app.exception
    assert "Ran with drift report: requires remap" in _texts(app)
    warnings = {w.value for w in app.warning}
    assert any("differs from the one this run used" in w for w in warnings)
    assert "History: each run kept the drift report it ran with" in _texts(app)


# --- Design (issue #16) -----------------------------------------------------------------------


@pytest.fixture
def designing(service, monkeypatch, inline_jobs):
    """A migration with a nested batch and a confirmed objective; L2 answers from a script."""
    from design_helpers import FIELDS

    from dma.llm import ScriptedTransport
    from dma.spec.objective import ObjectiveDraft

    def make(script, confirm=True):
        transport = ScriptedTransport(script)
        monkeypatch.setattr(
            "dma.service.core.default_transports", lambda *_: {"anthropic": transport}
        )
        fields = [(f.path, f.type, f.all_null) for f in FIELDS]
        m, _ = _register_with_contract(service, monkeypatch, b'{"order_id": "o1"}\n', fields)
        if confirm:
            draft = ObjectiveDraft(statement="Orders", inferred=False, key_questions=("How many?",))
            service.confirm_objective(m.migration_id, draft)
        return m, transport

    return make


def test_design_page_without_migrations(app):
    app.switch_page("pages/design.py").run()
    assert not app.exception
    assert "No migrations yet" in _texts(app)


def test_design_needs_a_confirmed_objective(app, designing):
    designing([], confirm=False)
    app.switch_page("pages/design.py").run()
    assert not app.exception
    assert app.button(key="design").disabled
    assert "Confirm an objective on the Objective page first" in _texts(app)


def test_design_runs_l2_and_shows_entities_keys_and_dispositions(app, service, designing):
    from design_helpers import column, proposal

    bad = proposal()
    bad["entities"][0]["columns"].append(column("customername", ["customer.name"]))
    m, _ = designing([bad, proposal()])
    app.switch_page("pages/design.py").run()

    app.button(key="design").click().run()

    assert not app.exception and not app.error
    assert "Froze design v001: data checks passed." in _texts(app)
    assert "Live" in _texts(app)
    assert "Static validation passed after 1 repair(s)." in _texts(app)
    tables = [t.value for t in app.dataframe]
    every_check, entities = tables[1], tables[2]
    assert set(every_check["status"]) == {"passed"}
    assert list(entities["entity"]) == ["order", "order_item", "order_tag"]
    assert list(entities["row source"]) == [
        "root",
        "explode items[]",
        "explode tags[] after split_to_array",
    ]
    assert list(entities["primary key"]) == ["order_id", "order_id, sku", "order_id, tag"]
    assert entities["foreign keys"][1] == "order_id -> order(order_id)"
    assert "collide once normalised" in tables[0]["finding"][0]  # the repaired finding
    dispositions = tables[-1]
    assert list(dispositions["path"]) == ["customer.tier"]
    assert list(dispositions["status"]) == ["excluded"]
    assert service.get_design(m.migration_id).design_version == 1


def test_a_design_invalid_failure_is_shown_with_its_findings(app, designing):
    from design_helpers import proposal

    bad = proposal()
    bad["source_dispositions"] = []
    designing([bad] * 3)
    app.switch_page("pages/design.py").run()
    app.button(key="design").click().run()
    assert not app.exception
    assert "The last design attempt" in app.error[0].value
    assert "design_invalid" in app.code[0].value and "customer.tier" in app.code[0].value
    assert "No design yet." in _texts(app)


def test_a_replayed_design_is_marked_and_older_versions_can_be_picked(app, service, designing):
    from design_helpers import proposal

    m, _ = designing([proposal()])
    service.design_silver(m.migration_id)
    service.design_silver(m.migration_id)  # the same call again: replayed from the cache
    app.switch_page("pages/design.py").run()
    assert not app.exception
    assert "Replayed" in _texts(app) and "Live" not in _texts(app)
    picker = app.selectbox(key=f"design_version:{m.migration_id}")
    assert picker.options == ["v002 (latest)", "v001"]
    picker.select(1).run()
    assert "Live" in _texts(app) and "Replayed" not in _texts(app)


def test_design_runs_as_a_job_the_page_polls(app, service, designing, monkeypatch):
    from design_helpers import proposal

    m, _ = designing([proposal()])
    monkeypatch.setattr("dma.service.jobs.spawn_runner", lambda *_: os.getpid())
    app.switch_page("pages/design.py").run()
    app.button(key="design").click().run()
    (job,) = [j for j in service.list_jobs(m.migration_id) if j.kind == "design_silver"]
    assert job.job_id in _texts(app) and app.button(key="design").disabled
    service.run_job(m.migration_id, job.job_id)
    app.run()
    assert not app.exception and "Froze design v001: data checks passed." in _texts(app)


def test_design_text_is_never_rendered_as_markdown(app, designing):
    from design_helpers import proposal

    answer = proposal()
    answer["entities"][0]["description"] = "[click](https://evil.example)"
    answer["entities"][0]["grain"] = "one row per **order** [x](https://evil.example)"
    answer["source_dispositions"][0]["reason"] = "[y](https://evil.example)"
    designing([answer])
    app.switch_page("pages/design.py").run()
    app.button(key="design").click().run()
    assert not app.exception
    assert "evil.example" not in " ".join(e.value for e in app.markdown)
    assert not app.table  # st.table renders cells as Markdown


def test_a_new_design_is_shown_once_frozen_whatever_was_picked(app, service, designing):
    from design_helpers import proposal

    m, _ = designing([proposal()])
    service.design_silver(m.migration_id)
    app.switch_page("pages/design.py").run()
    app.selectbox(key=f"design_version:{m.migration_id}").select(1).run()  # v001 picked
    app.button(key="design").click().run()  # replays the same answer as v002
    assert not app.exception and "Froze design v002: data checks passed." in _texts(app)
    assert app.selectbox(key=f"design_version:{m.migration_id}").value == 2
    assert "design v002" in _texts(app) and "Replayed" in _texts(app)


# --- Design data checks (issue #17) -----------------------------------------------------------


@pytest.fixture
def failing_checks(monkeypatch):
    """Design v001 measures duplicate order keys; later versions pass."""
    from design_helpers import measurements

    def run(raws, contract, design, skip):
        if design.design_version > 1:
            return measurements(design)
        dupes = {"rows": 10, "primary_key": {"complete_rows": 10, "distinct_keys": 7}}
        return measurements(design, order=dupes)

    monkeypatch.setattr("dma.service.design_validation.run_sample_execute", run)


def test_a_passing_design_says_l3_and_l4_may_run(app, designing):
    from design_helpers import proposal

    designing([proposal()])
    app.switch_page("pages/design.py").run()
    app.button(key="design").click().run()
    assert not app.exception
    assert "data checks passed on 1 sample records" in _texts(app)
    assert "L3 and L4 may run on this version (validation: passed)" in _texts(app)
    assert not any(
        b.key in ("rerun_design", "abandon_design", "override_design") for b in app.button
    )


@pytest.mark.usefixtures("failing_checks")
def test_a_failed_check_offers_the_three_choices(app, designing):
    from design_helpers import proposal

    designing([proposal()])
    app.switch_page("pages/design.py").run()
    app.button(key="design").click().run()
    assert not app.exception
    assert "Froze design v001: data checks failed." in _texts(app)
    assert "1 of" in app.error[0].value and "data checks failed" in app.error[0].value
    failures = app.dataframe[0].value
    assert list(failures["entity"]) == ["order"]
    assert "primary key (order_id) is unique on 70%" in failures["detail"][0]
    assert "L3 and L4 wait for your decision" in app.warning[0].value
    for key in ("rerun_design", "abandon_design", "override_design"):
        assert app.button(key=key)


@pytest.mark.usefixtures("failing_checks")
def test_rerun_from_the_page_shows_the_next_version_and_its_findings(app, service, designing):
    from design_helpers import proposal

    m, transport = designing([proposal(), proposal()])
    app.switch_page("pages/design.py").run()
    app.button(key="design").click().run()
    app.button(key="rerun_design").click().run()
    assert not app.exception
    assert "Froze design v002: data checks passed." in _texts(app)
    assert app.selectbox(key=f"design_version:{m.migration_id}").value == 2
    assert "Re-run of design v001" in _texts(app)
    assert service.design_state(m.migration_id, 1).decision.action == "rerun"
    assert len(transport.requests) == 2
    app.selectbox(key=f"design_version:{m.migration_id}").select(1).run()
    assert "Re-run as design v002 by user" in _texts(app)


@pytest.mark.usefixtures("failing_checks")
def test_abandon_from_the_page(app, service, designing):
    from design_helpers import proposal

    m, _ = designing([proposal()])
    app.switch_page("pages/design.py").run()
    app.button(key="design").click().run()
    app.button(key="abandon_design").click().run()
    assert not app.exception
    assert "Abandoned by user" in _texts(app)
    assert "design v001 was abandoned by user" in _texts(app)
    assert service.design_state(m.migration_id).decision.action == "abandon"


@pytest.mark.usefixtures("failing_checks")
def test_proceeding_from_the_page_needs_a_reason(app, service, designing):
    from design_helpers import proposal

    m, _ = designing([proposal()])
    app.switch_page("pages/design.py").run()
    app.button(key="design").click().run()
    app.button(key="override_design").click().run()
    assert "needs a reason" in " ".join(e.value for e in app.error)
    assert service.design_state(m.migration_id).decision is None
    app.text_input(key=f"override_reason:{m.migration_id}:1").input("*dupes* fixed in L4").run()
    app.button(key="override_design").click().run()
    assert not app.exception
    assert "Proceeding past the failed checks by user" in _texts(app)
    assert "*dupes* fixed in L4" in [t.value for t in app.text]  # plain text, not Markdown
    assert "validation: overridden" in _texts(app)
    state = service.design_state(m.migration_id)
    assert (
        state.validation.status == "overridden" and state.validation.reason == "*dupes* fixed in L4"
    )


def test_an_unchecked_design_can_be_checked_from_the_page(app, service, designing):
    from design_helpers import proposal

    m, _ = designing([proposal()])
    service.design_silver(m.migration_id)  # frozen, never checked
    app.switch_page("pages/design.py").run()
    assert "Not checked against the data yet" in app.warning[0].value
    app.button(key="check_design").click().run()
    assert not app.exception
    assert "Checked design v001: data checks passed." in _texts(app)


def test_the_run_report_shows_an_overridden_design(app, service, hand_written_spec):
    m, batch = _with_batch(service)
    service.use_dev_spec(m.migration_id, batch.batch_id)
    path = service.workspace.migration_dir(m.migration_id) / "specs"
    (spec_file,) = path.glob("*.json")
    import json

    spec = json.loads(spec_file.read_text())
    spec["design"]["validation"] = {
        "status": "overridden",
        "findings": ["entity business: primary key (business_id) is unique on 97%"],
        "reason": "known _dupes_ upstream",
        "who": "anna",
    }
    spec_file.write_text(json.dumps(spec))
    _fabricate_run(service, m.migration_id, {})
    app.switch_page("pages/runs_report.py").run()
    assert not app.exception
    assert any("anna chose to proceed" in w.value for w in app.warning)
    assert "known _dupes_ upstream" in [t.value for t in app.text]
    assert "unique on 97%" in app.dataframe[0].value["failed check"][0]


def _override_spec(service, migration_id):
    import json

    (spec_file,) = (service.workspace.migration_dir(migration_id) / "specs").glob("*.json")
    spec = json.loads(spec_file.read_text())
    spec["design"]["validation"] = {
        "status": "overridden",
        "findings": ["entity business: primary key (business_id) is unique on 97%"],
        "reason": "a later override",
        "who": "anna",
    }
    spec_file.write_text(json.dumps(spec))


def test_a_run_without_a_spec_version_is_not_given_the_latest_spec(app, service, hand_written_spec):
    m, batch = _with_batch(service)
    service.use_dev_spec(m.migration_id, batch.batch_id)
    _override_spec(service, m.migration_id)
    _fabricate_run(service, m.migration_id, {}, spec_version=None)
    app.switch_page("pages/runs_report.py").run()
    assert not app.exception
    assert not any("chose to proceed" in w.value for w in app.warning)
    assert "a later override" not in [t.value for t in app.text]


def test_an_override_reason_belongs_to_one_design_version(app, service, designing, monkeypatch):
    from design_helpers import measurements, proposal

    def always_failing(raws, contract, design, skip):
        dupes = {"rows": 10, "primary_key": {"complete_rows": 10, "distinct_keys": 7}}
        return measurements(design, order=dupes)

    monkeypatch.setattr("dma.service.design_validation.run_sample_execute", always_failing)
    m, _ = designing([proposal(), proposal()])
    mid = m.migration_id
    for _ in range(2):
        service.check_design(mid, service.design_silver(mid).design_version)
    app.switch_page("pages/design.py").run()
    app.selectbox(key=f"design_version:{mid}").select(1).run()
    app.text_input(key=f"override_reason:{mid}:1").input("only true of v001").run()
    app.selectbox(key=f"design_version:{mid}").select(2).run()
    assert app.text_input(key=f"override_reason:{mid}:2").value == ""
    app.button(key="override_design").click().run()
    assert "needs a reason" in " ".join(e.value for e in app.error)
    assert service.design_state(mid, 2).decision is None


def test_an_unassessed_design_is_shown_as_unverified(app, designing, monkeypatch):
    from design_helpers import measurements, proposal

    def nothing_assessed(raws, contract, design, skip):
        counts = measurements(design)
        for e in design.entities:
            c = counts["entities"][e.name]
            c["primary_key"] = {"not_assessed": "x"}
            c["foreign_keys"] = [{"name": fk.name, "not_assessed": "x"} for fk in e.foreign_keys]
            c["types"] = [t | {"not_assessed": "x"} for t in c["types"]]
        return counts

    monkeypatch.setattr("dma.service.design_validation.run_sample_execute", nothing_assessed)
    designing([proposal()])
    app.switch_page("pages/design.py").run()
    app.button(key="design").click().run()
    assert not app.exception
    warnings = " ".join(w.value for w in app.warning)
    assert "data checks not assessed (none could be measured; unverified)" in warnings
    assert not any("data checks" in s.value for s in app.success)
    assert any("the design is unverified, not validated" in w.value for w in app.warning)


# --- Mappings (issue #19) ---------------------------------------------------------------------


@pytest.fixture
def mapping(service, monkeypatch, inline_jobs):
    """A migration whose design (v001) is frozen and checked; L4 answers by entity."""
    from design_helpers import FIELDS, ByEntityTransport, WithVerifier, mapping_answer, proposal

    from dma.spec.objective import ObjectiveDraft

    def make(mappings=None, checked=True):
        answers = mappings or {e: mapping_answer(e) for e in ("order", "order_item", "order_tag")}
        transport = WithVerifier(ByEntityTransport([proposal()], answers))
        monkeypatch.setattr(
            "dma.service.core.default_transports",
            lambda *_: {"anthropic": transport, "openai": transport},
        )
        fields = [(f.path, f.type, f.all_null) for f in FIELDS]
        m, _ = _register_with_contract(service, monkeypatch, b'{"order_id": "o1"}\n', fields)
        draft = ObjectiveDraft(statement="Orders", inferred=False, key_questions=("How many?",))
        service.confirm_objective(m.migration_id, draft)
        service.design_silver(m.migration_id)
        if checked:
            service.check_design(m.migration_id)
        return m, transport

    return make


def test_mappings_wait_for_a_checked_design(app, mapping):
    mapping(checked=False)
    app.switch_page("pages/mappings_review.py").run()
    assert not app.exception
    assert "L4 waits for the design" in app.warning[0].value
    assert app.button(key="map_design").disabled


def test_l4_maps_the_design_and_lists_each_mapping(app, service, mapping):
    m, transport = mapping()
    app.switch_page("pages/mappings_review.py").run()
    app.button(key="map_design").click().run()
    assert not app.exception
    assert "Saved spec v001: 9 mappings, 0 blocked, 0 execution blocker(s)." in _texts(app)
    order = next(f for f in _frames_with(app, "confidence") if "column" in f.columns)
    assert list(order["mapping"]) == ["m-001", "m-002", "m-003", "m-004"]
    assert list(order["transform"])[2] == "parse_timestamp"
    assert list(order["confidence"])[3] == "low"
    assert list(order["status"]) == ["needs review"] * 4
    assert service.get_spec(m.migration_id).origin == "agent"


def test_blocked_mappings_are_shown_with_why(app, mapping):
    from design_helpers import mapping_answer

    bad = mapping_answer("order")
    bad["mappings"][3]["transform"] = [{"op": "trim"}]
    answers = {"order": bad} | {e: mapping_answer(e) for e in ("order_item", "order_tag")}
    mapping(answers)
    app.switch_page("pages/mappings_review.py").run()
    app.button(key="map_design").click().run()
    assert not app.exception
    assert "1 mapping(s) are blocked" in app.error[0].value
    (blocked,) = [f for f in _frames_with(app, "why") if "transform" not in f.columns
                  and "pile" not in f.columns]  # fmt: skip
    assert list(blocked["target"]) == ["order.meta_flag"]
    assert "the chain produces string" in blocked["why"][0]


def test_a_failed_mapping_job_is_shown(app, mapping):
    from dma.llm import MissingAPIKey

    mapping({e: MissingAPIKey("no key") for e in ("order", "order_item", "order_tag")})
    app.switch_page("pages/mappings_review.py").run()
    app.button(key="map_design").click().run()
    assert not app.exception
    assert "The last mapping attempt failed" in app.error[0].value
    assert "mapping (L4) failed: no key" in app.code[0].value


def test_the_mappings_page_says_a_draft_with_blockers_is_not_ready_to_run(app, mapping):
    from design_helpers import mapping_answer

    bad = mapping_answer("order")
    bad["mappings"][0]["source_paths"] = ["order_number"]  # the key column
    answers = {"order": bad} | {e: mapping_answer(e) for e in ("order_item", "order_tag")}
    mapping(answers)
    app.switch_page("pages/mappings_review.py").run()
    app.button(key="map_design").click().run()
    assert not app.exception
    assert any("Not ready to run: 1 required column(s)" in w.value for w in app.warning)
    (blockers,) = _frames_with(app, "blocker")
    assert list(blockers["blocker"]) == [
        "order.order_id: a key column with m-001 is blocked by spec validity, so order cannot run"
    ]


# --- Review (issue #23) -----------------------------------------------------------------------


@pytest.fixture
def reviewing(service, mapping):
    """A migration with a draft agent spec v001 to review."""
    m, _ = mapping()
    spec = service.map_design(m.migration_id)
    return m.migration_id, spec


def _queue(app):
    (queue,) = [d.value for d in app.dataframe if "evidence" in d.value.columns]
    return queue


def test_the_review_queue_shows_status_score_coverage_and_reasons(app, reviewing):
    _, spec = reviewing
    app.switch_page("pages/mappings_review.py").run()
    assert not app.exception
    queue = _queue(app)
    keys = [
        m.mapping_id
        for m in spec.mappings
        if m.mandatory_review and m.mandatory_review[0].condition == 1
    ]
    assert list(queue["mapping"])[: len(keys)] == keys  # mandatory key mappings first
    first = queue.iloc[0]
    assert first["status"] == "needs review"
    assert "signals assessed" in first["evidence"]
    assert first["mandatory review"].startswith("(1) ")
    assert app.button(key="save_review").disabled
    assert app.button(key="approve_spec").disabled
    assert any("Final approval is refused" in w.value for w in app.warning)


def test_review_actions_save_and_final_approval_from_the_page(app, service, reviewing):
    mid, spec = reviewing
    name = next(m.mapping_id for m in spec.mappings if m.target == "order.customer_name")
    rest = [m.mapping_id for m in spec.mappings if m.mapping_id != name]
    app.switch_page("pages/mappings_review.py").run()

    app.multiselect(key=f"review_ids:{mid}:v1").set_value([name]).run()
    app.text_input(key=f"review_note:{mid}:v1").input("wrong field").run()
    app.button(key="review_reject").click().run()
    app.multiselect(key=f"review_ids:{mid}:v1").set_value(rest).run()
    app.button(key="review_approve").click().run()
    assert not app.exception
    (pending,) = [d.value for d in app.dataframe if "approval" in d.value.columns]
    assert list(pending["approval"]) == ["a-0001", "a-0002"]
    assert list(pending["action"]) == ["reject", "approve"]
    assert service.get_spec(mid).spec_version == 1  # pending until saved

    app.button(key="save_review").click().run()
    assert not app.exception
    assert "Saved the review as spec v002 (a-0001, a-0002)." in _texts(app)
    assert service.get_spec(mid).status == "in_review"
    assert service.review_state(mid).final_approval_findings == ()

    app.button(key="approve_spec").click().run()
    assert not app.exception
    assert "Spec v003 approved (a-0003): it can run." in _texts(app)
    assert service.get_spec(mid).status == "approved"
    assert not any(b.key == "approve_spec" for b in app.button)


def test_a_refused_review_action_is_shown(app, reviewing):
    app.switch_page("pages/mappings_review.py").run()
    app.button(key="review_approve_provisional").click().run()
    assert not app.exception
    assert "no provisionally accepted mapping" in app.error[0].value


def test_a_stale_page_cannot_save_actions_it_did_not_show(app, service, reviewing):
    mid, spec = reviewing
    name = next(m.mapping_id for m in spec.mappings if m.target == "order.customer_name")
    app.switch_page("pages/mappings_review.py").run()
    app.multiselect(key=f"review_ids:{mid}:v1").set_value([name]).run()
    app.button(key="review_reject").click().run()  # the page now shows revision 1.1
    service.approve_mappings(mid, [name], who="ben", expected="1.1")  # another reviewer
    app.button(key="save_review").click().run()  # still showing 1.1
    assert not app.exception
    assert "stale review" in app.error[0].value
    assert service.get_spec(mid).spec_version == 1


def test_selections_do_not_carry_over_to_a_new_spec_version(app, service, reviewing):
    mid, spec = reviewing
    name = next(m.mapping_id for m in spec.mappings if m.target == "order.customer_name")
    app.switch_page("pages/mappings_review.py").run()
    app.multiselect(key=f"review_ids:{mid}:v1").set_value([name]).run()
    app.button(key="review_reject").click().run()
    app.button(key="save_review").click().run()
    assert app.multiselect(key=f"review_ids:{mid}:v2").value == []


def test_evidence_can_be_inspected_read_only(app, reviewing):
    mid, spec = reviewing
    app.switch_page("pages/mappings_review.py").run()
    first = spec.mappings[0].mapping_id
    app.selectbox(key=f"review_inspect:{mid}:v1").set_value(first).run()
    assert not app.exception
    assert any("verifier:" in t.value for t in app.text)


def test_the_review_shows_the_ledger_and_quarantine_of_the_latest_run(app, service, reviewing):
    mid, _ = reviewing
    tables = {
        "order": {
            "layer": "silver", "status": "published", "row_count": 5, "quarantined": 2,
            "quarantine": {"row_count": 2, "reasons": {"r-001": 2}},
        },
    }  # fmt: skip
    _fabricate_run(service, mid, tables)
    report = json.loads((_run_dir(service, mid) / "report.json").read_text())
    report["ledger"] = {"status": "written", "row_count": 7, "outcomes": {"all_loaded": 7}}
    (_run_dir(service, mid) / "report.json").write_text(json.dumps(report))

    app.switch_page("pages/mappings_review.py").run()
    assert not app.exception
    text = _texts(app)
    assert f"Latest run {RUN_ID} (spec v001, partially_published)" in text
    assert "disposition ledger: 7 rows (all_loaded 7)" in text
    (quarantine,) = [d.value for d in app.dataframe if "quarantined" in d.value.columns]
    assert list(quarantine["table"]) == ["order"] and list(quarantine["quarantined"]) == [2]


def _metric(app, label):
    return next(m.value for m in app.metric if m.label == label)


def test_the_review_sorts_mappings_into_piles_as_the_guide_does(app, service, reviewing):
    from collections import Counter

    from dma.service import review_guide as guide

    mid, spec = reviewing
    app.switch_page("pages/mappings_review.py").run()
    assert not app.exception
    counts = Counter(p.category for p in guide.placements(spec, service.deferred_checks(mid, spec)))
    for category in ("bulk", "individual", "quality", "blocked"):
        assert _metric(app, guide.CATEGORY_TITLES[category]) == str(counts[category])
    (attention,) = _frames_with(app, "pile")
    assert len(attention) == counts["individual"] + counts["quality"] + counts["blocked"]
    assert all(attention["why"])  # every mapping that needs attention says why


def test_a_mapping_is_inspected_and_approved_on_its_card(app, service, reviewing):
    mid, spec = reviewing
    name = next(m.mapping_id for m in spec.mappings if m.target == "order.customer_name")
    app.switch_page("pages/mappings_review.py").run()
    app.selectbox(key=f"review_inspect:{mid}:v1").set_value(name).run()
    assert not app.exception
    assert any(name in md.value and "order.customer_name" in md.value for md in app.markdown)
    assert _frames_with(app, "why shown")  # input and output examples
    app.text_input(key=f"card_note:{mid}:v1:{name}").input("matches the source").run()
    app.button(key="card_approve").click().run()
    assert not app.exception
    (entry,) = service.review_state(mid).pending
    assert (entry.action, entry.mapping_ids, entry.note) == (
        "approve",
        (name,),
        "matches the source",
    )


def test_select_shown_takes_only_the_filtered_pile(app, service, reviewing):
    from dma.service import review_guide as guide

    mid, spec = reviewing
    placed = guide.placements(spec, service.deferred_checks(mid, spec))
    pile = next(c for c in ("bulk", "individual") if any(p.category == c for p in placed))
    app.switch_page("pages/mappings_review.py").run()
    app.segmented_control(key=f"review_pile:{mid}:v1").set_value(pile).run()
    app.multiselect(key=f"review_entities:{mid}:v1").set_value(["order"]).run()
    app.button(key="review_select_shown").click().run()
    assert not app.exception
    by_id = {m.mapping_id: m for m in spec.mappings}
    expected = [
        p.mapping_id
        for p in placed
        if p.category == pile and by_id[p.mapping_id].target.startswith("order.")
    ]
    selected = app.multiselect(key=f"review_ids:{mid}:v1").value
    assert expected and sorted(selected) == sorted(expected)


def test_final_approval_blockers_are_grouped_by_root_cause(app, reviewing):
    app.switch_page("pages/mappings_review.py").run()
    warning = next(w.value for w in app.warning if "Final approval is refused" in w.value)
    assert "root cause(s)" in warning
    assert "Mappings still awaiting a decision" in _texts(app)


@pytest.fixture
def quoted(service, mapping, monkeypatch):
    """A draft spec whose order.customer_name outputs are still quoted: a quality exception."""
    from design_helpers import mapping_measurements

    def measure(raws, edges, schema, spec, requests, scoring):
        out = mapping_measurements(spec, requests)
        for m in spec.mappings:
            if m.target == "order.customer_name" and m.mapping_id in out:
                out[m.mapping_id]["representation"] |= {"quoted": 30}
        return out

    monkeypatch.setattr("dma.service.evidence.run_sample_execute", measure)
    m, _ = mapping()
    spec = service.map_design(m.migration_id)
    name = next(x.mapping_id for x in spec.mappings if x.target == "order.customer_name")
    return m.migration_id, name


def test_a_quality_exception_needs_a_justification_drafted_from_evidence(app, service, quoted):
    mid, name = quoted
    app.switch_page("pages/mappings_review.py").run()
    app.selectbox(key=f"review_inspect:{mid}:v1").set_value(name).run()
    assert not app.exception
    assert any("Explicit acknowledgement required" in md.value for md in app.markdown)
    assert not any(b.key == "card_approve" for b in app.button)  # no plain approve
    box = app.text_area(key=f"card_justification:{mid}:v1:{name}")
    assert "Accepted as proposed on this recorded evidence" in box.value
    assert "inspected" not in box.value

    box.set_value(" ").run()
    assert app.button(key="card_accept").disabled  # an empty justification cannot be sent
    app.text_area(key=f"card_justification:{mid}:v1:{name}").set_value("quotes kept as sent").run()
    app.button(key="card_accept").click().run()
    assert not app.exception
    (entry,) = service.review_state(mid).pending
    assert entry.action == "accept_representation" and entry.mapping_ids == (name,)
    assert entry.note == "quotes kept as sent"


def test_bulk_approve_never_approves_a_quality_exception(app, service, quoted):
    mid, name = quoted
    app.switch_page("pages/mappings_review.py").run()
    everything = [m.mapping_id for m in service.review_state(mid).preview.mappings]
    app.multiselect(key=f"review_ids:{mid}:v1").set_value(everything).run()
    assert any("quality exceptions: Approve skips them" in w.value for w in app.warning)
    app.button(key="review_approve").click().run()
    assert not app.exception
    (entry,) = service.review_state(mid).pending
    assert name not in entry.mapping_ids


# --- Gold design (issue #20) ------------------------------------------------------------------


def _frames_with(app, column):
    return [d.value for d in app.dataframe if column in d.value.columns]


def test_l3_designs_gold_from_the_design_page(app, designing):
    from design_helpers import gold_answer, proposal

    designing([proposal(), gold_answer()])
    app.switch_page("pages/design.py").run()
    app.button(key="design").click().run()
    app.button(key="design_gold").click().run()

    assert not app.exception
    assert "Designed gold for v001: 1 table(s), 0 rejected, 0 unanswered." in _texts(app)
    (tables,) = _frames_with(app, "plan")
    assert list(tables["table"]) == ["items_by_customer"]
    assert list(tables["answers"]) == ["q-001"]
    assert tables["plan"][0].startswith("order_item join order; where order.meta_flag eq True")
    assert not any(b.key == "design_gold" for b in app.button)  # designed once


def test_the_silver_design_stays_on_view_while_gold_is_designed(
    app, service, designing, monkeypatch
):
    from design_helpers import gold_answer, proposal

    m, _ = designing([proposal(), gold_answer()])
    app.switch_page("pages/design.py").run()
    app.button(key="design").click().run()
    monkeypatch.setattr("dma.service.jobs.spawn_runner", lambda *_: os.getpid())  # still busy
    app.button(key="design_gold").click().run()

    assert not app.exception
    (job,) = [j for j in service.list_jobs(m.migration_id) if j.kind == "design_gold"]
    assert not job.done and job.job_id in _texts(app)
    assert "Designing gold" in _texts(app)  # the job's panel
    (entities,) = _frames_with(app, "row source")  # the frozen design is still shown
    assert list(entities["entity"]) == ["order", "order_item", "order_tag"]
    assert app.button(key="design_gold").disabled  # no second job while one runs

    service.run_job(m.migration_id, job.job_id)
    app.run()
    assert "Designed gold for v001: 1 table(s), 0 rejected, 0 unanswered." in _texts(app)
    assert _frames_with(app, "row source")


def test_rejected_gold_and_unanswered_questions_are_shown(app, designing):
    from design_helpers import gold_answer, gold_table, proposal

    bad = gold_table(measures=[{"name": "s", "agg": "sum", "column": "order.customer_name"}])
    designing([proposal(), *[gold_answer(bad)] * 3])
    app.switch_page("pages/design.py").run()
    app.button(key="design").click().run()
    app.button(key="design_gold").click().run()

    assert not app.exception
    warnings = [w.value for w in app.warning]
    assert "No gold table passed the gold validator." in warnings
    assert "Unanswered questions (1):" in warnings
    assert any("Rejected gold (1)" in e.value for e in app.error)
    (rejected,) = _frames_with(app, "finding")[-1:]
    assert list(rejected["table"]) == ["items_by_customer"]
    assert "sum needs a numeric column" in rejected["finding"][0]
    (unanswered,) = _frames_with(app, "why")
    assert list(unanswered["question"]) == ["q-001"]
    assert list(unanswered["text"]) == ["How many?"]
    assert list(unanswered["why"]) == ["its gold table items_by_customer was rejected"]


@pytest.mark.usefixtures("failing_checks")
def test_l3_waits_for_a_decision_on_failed_checks(app, designing):
    from design_helpers import proposal

    designing([proposal()])
    app.switch_page("pages/design.py").run()
    app.button(key="design").click().run()
    assert not app.exception
    assert "L3 waits until this version's data checks pass or are overridden." in _texts(app)
    assert not any(b.key == "design_gold" for b in app.button)


# --- Evaluation (issue #26) --------------------------------------------------------------------


def test_evaluation_without_results_says_how_to_make_them(app):
    app.switch_page("pages/evaluation.py").run()
    assert not app.exception
    (empty,) = [i.value for i in app.info if "No evaluation results yet" in i.value]
    assert "dma eval run" in empty
    assert "not an accuracy measurement of any individual migration" in app.info[0].value


def _evaluation_results(**kw):
    from datetime import UTC, datetime

    from dma.evaluation.results import EvaluationResults, Metric, provenance_of

    metrics = kw.pop(
        "metrics",
        (
            Metric(
                id="fixed_target.agent",
                title="Fixed-target mapping accuracy, agent",
                numerator=19,
                denominator=20,
                calls={"replayed provider": 2},
            ),
            Metric(
                id="review.error_recall",
                title="Error recall",
                numerator=0,
                denominator=1,
                calls={"replayed provider": 4},
                note="simulated (oracle review), assisted mode",
            ),
            Metric(id="review.flag_precision", title="Flag precision", numerator=0, denominator=0),
        ),
    )
    values = {
        "run_id": "20261211T000000Z-abcd1234",
        "kind": "canonical",
        "provenance": provenance_of(metrics),
        "suite": "eval/yelp",
        "freeze_sha256": "f" * 64,
        "profile": "fixture",
        "source_file": "yelp_like_50.jsonl",
        "source_sha256": "a" * 64,
        "golden_file": "golden_records.yaml",
        "golden_sha256": "b" * 64,
        "commit": "abc1234" + "0" * 33,
        "dirty": True,
        "started_at": datetime(2026, 12, 11, tzinfo=UTC),
        "finished_at": datetime(2026, 12, 11, 0, 10, tzinfo=UTC),
        "review_mode": "assisted",
        "review_policy": "automated-v1",
        "scoring_sha256": "c" * 64,
        "cache_mode": "replay_only",
        "models": {},
        "prompt_versions": {"L4": "mapping/v1"},
        "table_format": "delta",
        "runtime": {},
        "specs": {},
        "code_hashes": {},
        "metrics": metrics,
    }
    return EvaluationResults(**(values | kw))


def test_evaluation_shows_the_latest_counts_with_their_provenance(app, config_path):
    from dma.evaluation.results import write_results

    write_results(
        _evaluation_results(),
        {"x": ["secret"]},
        config_path.parent / "eval" / "results",
        config_path.parent / "d",
    )

    app.switch_page("pages/evaluation.py").run()

    assert not app.exception
    (frame,) = _frames_with(app, "result")
    assert list(frame["result"]) == ["19 of 20", "0 of 1", "undefined (0 of 0)"]
    assert list(frame["LLM outputs"]) == [
        "replayed provider (2)",
        "replayed provider (4)",
        "no LLM",
    ]
    assert "simulated (oracle review), assisted mode" in list(frame["note"])
    text = _texts(app)
    assert "abc1234" in text and "uncommitted changes" in text
    assert "heuristic" in text and any("Replayed" in i.value for i in app.info)
    assert "Stale" in app.warning[0].value  # the test freeze and scoring hashes are not these


def test_evaluation_compares_only_comparable_runs_and_shows_failures(app, config_path):
    from dma.evaluation.results import Metric, write_results

    results = config_path.parent / "eval" / "results"
    details = config_path.parent / "datadir" / "eval" / "results"
    write_results(_evaluation_results(), {"fixed_target.agent": ["rm-007: wrong path"]}, results,
                  details)  # fmt: skip
    before = _evaluation_results(
        run_id="20261210T000000Z-00000000",
        metrics=(
            Metric(id="fixed_target.agent", title="Fixed-target mapping accuracy, agent",
                   numerator=15, denominator=20, calls={"replayed provider": 2}),
            Metric(id="review.error_recall", title="Error recall", numerator=0, denominator=1,
                   calls={"replayed provider": 4}),
        ),
    )  # fmt: skip
    (results / "baselines" / "before").mkdir(parents=True)
    (results / "baselines" / "before" / "fixture.json").write_text(before.to_json())
    other = before.model_copy(
        update={"run_id": "20261209T000000Z-11111111", "scoring_sha256": "d" * 64}
    )
    (results / "baselines" / "old-rules").mkdir(parents=True)
    (results / "baselines" / "old-rules" / "fixture.json").write_text(other.to_json())

    app.switch_page("pages/evaluation.py").run()
    assert not app.exception
    assert app.selectbox(key="eval_compare:fixture").options == ["nothing", "baselines/before"]
    accuracy = next(m for m in app.metric if m.label == "Fixed-target mapping accuracy, agent")
    assert accuracy.value == "19 of 20" and accuracy.delta == "+4 vs 15 of 20"
    assert accuracy.proto.direction == accuracy.proto.MetricDirection.UP
    recall = next(m for m in app.metric if m.label == "Error recall")
    assert recall.delta == "unchanged"  # no arrow: an unchanged count is not an improvement
    assert recall.proto.direction == recall.proto.MetricDirection.NONE
    (frame,) = _frames_with(app, "before")
    assert list(frame["before"])[0] == "15 of 20"
    (excluded,) = _frames_with(app, "why not")
    assert list(excluded["result"]) == ["baselines/old-rules"]
    assert "different scoring rules" in excluded["why not"][0]
    (failures,) = _frames_with(app, "why it failed")
    assert list(failures["why it failed"]) == ["rm-007: wrong path"]


def test_evaluation_marks_scripted_results_and_a_failed_later_attempt(app, config_path):
    from datetime import UTC, datetime

    from dma.evaluation.results import Attempt, Metric, record_attempt, write_results

    scripted = _evaluation_results(
        metrics=(
            Metric(
                id="fixed_target.agent",
                title="Fixed-target mapping accuracy, agent",
                numerator=20,
                denominator=20,
                calls={"live scripted": 2},
            ),
        ),
        kind="noncanonical",
    )
    write_results(scripted, {}, config_path.parent / "eval" / "results", config_path.parent / "d")
    record_attempt(
        Attempt(
            run_id="later",
            profile="fixture",
            kind="canonical",
            status="failed",
            started_at=datetime(2026, 12, 12, tzinfo=UTC),
            error="EvaluationError: reference run did not publish cleanly",
        ),
        config_path.parent / "datadir" / "eval" / "results",
    )

    app.switch_page("pages/evaluation.py").run()

    assert not app.exception
    assert "did not publish cleanly" in app.error[0].value
    assert "earlier run" in app.error[0].value
    assert any("Not a benchmark result" in w.value and "scripted" in w.value for w in app.warning)


# --- Source readiness: capabilities panel and the provisional UI guardrail ----------------

WIDE = [(f"f{i:04d}", "string", False) for i in range(1_001)]  # MAX_SOURCE_PATHS + 1
WIDE_DATA = b'{"f0000": "a"}\n{"f0000": "b"}\nbad\n'
BLOCKED = "Source schema exceeds supported complexity"


def _titles(alerts):
    return [a.proto.title for a in alerts]


def test_migrations_page_states_capabilities_and_limitations(app):
    panel = app.get_by_key("capabilities")
    text = " ".join(m.value for m in panel.markdown)
    for phrase in (
        "What it supports",
        "JSONL and NDJSON",
        "PySpark pipeline generation",
        "Confidence-scored mapping review and human approval",
        "Current limitations",
        "1,000 structural paths",
        "Arrays nested inside other arrays",
        "operator registry",
        "proof of concept",
    ):
        assert phrase in text, phrase


def test_profile_shows_readiness_that_passed_for_a_narrow_source(app, service, monkeypatch):
    fields = [("a", "struct", False), ("a.b", "string", False), ("c", "bigint", False)]
    _register_with_contract(service, monkeypatch, b'{"a": {"b": "x"}, "c": 1}\nbad\n', fields)
    app.switch_page("pages/source_profile.py").run()

    assert not app.exception and not app.error
    metrics = {m.label: m.value for m in app.get_by_key("readiness").metric}
    assert metrics == {
        "Records": "2",
        "Parse errors": "1",
        "Source paths": "3",
        "Source leaves": "2",
        "AI design": "Ready",
    }
    assert _titles(app.success) == ["Basic readiness check passed"]
    assert "does not guarantee" in app.success[0].value
    assert not app.warning
    assert "Provisional UI guardrail" in _texts(app)


def test_profile_of_a_wide_source_says_ai_design_is_unavailable_and_keeps_the_profile(
    app, service, monkeypatch
):
    _register_with_contract(service, monkeypatch, WIDE_DATA, WIDE)
    app.switch_page("pages/source_profile.py").run()

    assert not app.exception and not app.error
    metrics = {m.label: m.value for m in app.get_by_key("readiness").metric}
    assert metrics["Source paths"] == "1,001" and metrics["AI design"] == "Unavailable"
    assert _titles(app.warning) == [BLOCKED]
    assert "1,001 structural paths, exceeding the current supported limit of 1,000" in (
        app.warning[0].value
    )
    assert len(app.dataframe[0].value) == 1_001  # every path is still listed


def test_objective_framing_stays_available_for_a_narrow_source(app, framed):
    framed([])
    app.switch_page("pages/objective.py").run()
    assert not app.exception
    assert not app.button(key="frame").disabled
    assert BLOCKED not in _titles(app.warning)


def test_a_wide_source_cannot_start_l1_from_the_objective_page(app, service, monkeypatch):
    m, _ = _register_with_contract(service, monkeypatch, WIDE_DATA, WIDE)
    app.switch_page("pages/objective.py").run()

    assert not app.exception
    assert app.button(key="frame").disabled
    assert _titles(app.warning) == [BLOCKED]
    assert service.list_jobs(m.migration_id) == []


def test_a_wide_source_keeps_its_confirmed_objective_on_view(app, service, monkeypatch):
    from dma.spec.objective import ObjectiveDraft

    m, _ = _register_with_contract(service, monkeypatch, WIDE_DATA, WIDE)
    draft = ObjectiveDraft(statement="Wide things", inferred=False, key_questions=("How many?",))
    service.confirm_objective(m.migration_id, draft)
    app.switch_page("pages/objective.py").run()

    assert not app.exception
    assert "Confirmed objective v001" in [s.value for s in app.subheader]
    assert app.button(key="frame").disabled


def test_a_wide_source_cannot_start_l2_from_the_design_page(app, service, monkeypatch):
    from dma.spec.objective import ObjectiveDraft

    m, _ = _register_with_contract(service, monkeypatch, WIDE_DATA, WIDE)
    draft = ObjectiveDraft(statement="Wide things", inferred=False, key_questions=("How many?",))
    service.confirm_objective(m.migration_id, draft)
    app.switch_page("pages/design.py").run()

    assert not app.exception
    assert app.button(key="design").disabled
    assert _titles(app.warning) == [BLOCKED]
    assert service.list_jobs(m.migration_id) == []


def test_design_silver_stays_available_for_a_narrow_source(app, designing):
    designing([])
    app.switch_page("pages/design.py").run()
    assert not app.exception
    assert not app.button(key="design").disabled
    assert BLOCKED not in _titles(app.warning)


@pytest.mark.usefixtures("failing_checks")
def test_past_the_limit_a_design_stays_on_view_but_cannot_rerun_l2(
    app, service, designing, monkeypatch
):
    """A design made before the source counted as too wide: it is still shown, abandon and
    override still work, but neither L2 button starts a call."""
    from design_helpers import FIELDS, proposal

    m, _ = designing([proposal()])
    service.start_design_silver(m.migration_id)  # runs inline; the service is not guarded
    jobs_before = [j.job_id for j in service.list_jobs(m.migration_id)]
    monkeypatch.setattr("dma.ui.source_readiness.MAX_SOURCE_PATHS", len(FIELDS) - 1)
    app.switch_page("pages/design.py").run()

    assert not app.exception
    assert app.button(key="design").disabled and app.button(key="rerun_design").disabled
    assert not app.button(key="abandon_design").disabled
    assert BLOCKED in _titles(app.warning)
    entities = [t.value for t in app.dataframe if "entity" in t.value.columns]
    assert any("order" in list(t["entity"]) for t in entities)  # the frozen design is shown
    assert [j.job_id for j in service.list_jobs(m.migration_id)] == jobs_before
