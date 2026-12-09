"""The annotation tool's logic (tools/annotate): the draft store, cells, browse filters and the
all-or-nothing export. Runs with `make test`.

The draft here is synthetic test data over the synthetic fixture, not reference labels.
"""

import json
import sys
import threading
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "annotate"))
import browse  # noqa: E402
import core  # noqa: E402

from dma.evaluation.freeze import FreezeError, verify_freeze  # noqa: E402
from dma.spec.paths import SpecPath  # noqa: E402

pytestmark = pytest.mark.unit


def synthetic_draft(sha: str) -> dict:
    d = core.empty_draft()
    d["design"]["entities"] = [
        {
            "_uid": "e1",
            "name": "shop",
            "description": "",
            "grain": "one shop",
            "row_source": {"kind": "root"},
            "primary_key": ["shop_id"],
            "foreign_keys": [],
            "columns": [{"name": "shop_id", "type": "string", "nullable": False}]
            + [{"name": f"c{i}", "type": "bigint"} for i in range(25)],
        }
    ]
    d["mappings"] = [
        {
            "_uid": f"m{i}",
            "id": f"rm-{i + 1:03d}",
            "target": f"shop.c{i}",
            "no_match": i == 0,
            "source_paths": [] if i == 0 else ["stars"],
            "transform_class": [] if i == 0 else ["cast"],
            "alternatives": [],
            "note": "",
        }
        for i in range(21)
    ]
    d["faults"]["faults"] = [
        {
            "id": f"f-00{i}",
            "category": c,
            "source_path": "stars",
            "injection": {"kind": "set_null"},
            "records": 1,
            "target": "shop.c1",
            "expected_rule": "not_null",
            "expected_outcome": "quarantined",
            "expected_blocked_tables": [],
            "note": "",
        }
        for i, c in enumerate(core.FAULT_CATEGORIES, start=1)
    ]
    d["drift"] = [
        {
            "id": f"d-00{i}",
            "kind": k,
            "description": "",
            "share": 1.0,
            "perturbation": {"op": op, "path": "stars", **extra},
            "expected_verdict": "compatible",
            "expected_changes": [],
            "expected_rename_candidates": [],
            "expected_blocked_tables": ["shop"],
            "note": "",
        }
        for i, (k, op, extra) in enumerate(
            [
                ("added_field", "add_field", {"value": 1}),
                ("renamed_field", "rename_field", {"to": "rating"}),
                ("number_as_string", "stringify", {}),
            ],
            start=1,
        )
    ]
    d["golden"]["yelp"] = [_record(sha, i) for i in range(1, 11)]
    d["golden"]["fixture"] = [_record(sha, 1)]
    return d


def _record(sha: str, line: int) -> dict:
    return {
        "occurrence": {"file_sha256": sha, "position": f"L{line:06d}"},
        "record_hash": None,
        "case": "c",
        "expected": {"shop": [{"disposition": "loaded", "values": {"shop_id": "*"}}]},
    }


PREREQUISITES = {
    "chains": {f"rm-{i + 1:03d}": [{"op": "cast", "to": "bigint"}] for i in range(1, 21)},
    "rules": [
        {"rule_id": "r-001", "target": "shop.c1", "kind": "not_null", "severity": "quarantine"}
    ],
    "profiles": {"sample": {}},
}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A scratch repo and data dir for exports, with the fixture standing in for the sample."""
    root = tmp_path / "repo"
    monkeypatch.setattr(core, "REPO", root)
    monkeypatch.setattr(core, "EVAL_DIR", root / "eval" / "yelp")
    monkeypatch.setattr(core, "FIXTURE_GOLDEN", root / "eval" / "fixtures" / "g.yaml")
    monkeypatch.setattr(core, "FREEZE_FILE", root / "eval" / "yelp" / "freeze.json")
    monkeypatch.setattr(
        core, "PREREQUISITES", root / "eval" / "yelp" / "benchmark_prerequisites.yaml"
    )
    core.PREREQUISITES.parent.mkdir(parents=True)
    core.PREREQUISITES.write_text(yaml.safe_dump(PREREQUISITES))
    src = core.load_source(core.FIXTURE_FILE)
    loc = core.Locations(data_dir=tmp_path / "data", workspace=tmp_path / "ws")
    return root, loc, src


def _verify(root, loc, src):
    return verify_freeze(
        root,
        core.FREEZE_FILE,
        also_required=["eval/fixtures/g.yaml"],
        data_dir=loc.data_dir,
        sample_dir=src.path.parent,
    )


def test_build_and_export_round_trip(repo):
    root, loc, src = repo
    draft = synthetic_draft(src.sha256)
    built = core.build(draft, src, src)
    assert built.errors == {} and built.findings == []
    assert core.export_problems(draft, built, src) == []

    freeze = core.export(draft, built, loc, src)
    assert (root / "eval" / "yelp" / "reference_design.json").is_file()
    assert freeze.golden_records.sha256 == core.sha256_text(loc.yelp_golden.read_text())
    assert "eval/yelp/benchmark_prerequisites.yaml" in freeze.committed_files
    from dma.evaluation.reference import load_golden, load_suite

    suite = load_suite(root / "eval" / "yelp")
    assert suite.findings([load_golden(loc.yelp_golden)]) == []
    assert _verify(root, loc, src) == freeze
    assert not list(root.rglob("*.tmp")) and not list(loc.data_dir.rglob("*.tmp"))


def test_export_writes_nothing_while_criteria_are_unmet(repo):
    root, loc, src = repo
    draft = synthetic_draft(src.sha256)
    draft["golden"]["yelp"] = draft["golden"]["yelp"][:3]  # under the 10 the issue asks for
    built = core.build(draft, src, src)
    assert built.yelp_golden is not None  # it validates, yet the criterion is unmet
    with pytest.raises(core.ExportRefused, match="Yelp golden"):
        core.export(draft, built, loc, src)
    assert not (root / "eval" / "yelp" / "reference_design.json").exists()
    assert not loc.yelp_golden.exists()


def test_export_needs_prerequisites_that_agree_with_the_suite(repo):
    root, loc, src = repo
    core.PREREQUISITES.write_text(yaml.safe_dump({**PREREQUISITES, "rules": []}))
    draft = synthetic_draft(src.sha256)
    problems = core.export_problems(draft, core.build(draft, src, src), src)
    assert any("no not_null rule on shop.c1" in p for p in problems)


def test_a_frozen_suite_is_replaced_only_by_a_corrective_freeze(repo):
    root, loc, src = repo
    draft = synthetic_draft(src.sha256)
    first = core.export(draft, core.build(draft, src, src), loc, src)
    assert core.export(draft, core.build(draft, src, src), loc, src) == first  # unchanged: no-op

    draft["mappings"][1]["note"] = "changed"
    built = core.build(draft, src, src)
    with pytest.raises(core.ExportRefused, match="corrective freeze"):
        core.export(draft, built, loc, src)
    assert _verify(root, loc, src) == first  # nothing was touched

    second = core.export(draft, built, loc, src, corrects="abc1234", corrections=("a note",))
    assert second.corrects == "abc1234" and second.corrections == ("a note",)
    assert second.committed_files != first.committed_files


def test_an_interrupted_export_leaves_a_freeze_that_no_longer_verifies(repo, monkeypatch):
    root, loc, src = repo
    draft = synthetic_draft(src.sha256)
    core.export(draft, core.build(draft, src, src), loc, src)
    draft["mappings"][1]["note"] = "changed"
    built = core.build(draft, src, src)
    real_replace = core.os.replace

    def crash_before_freeze(a, b):  # every suite file renamed, the freeze record not yet
        if Path(b) == core.FREEZE_FILE:
            raise OSError("disk full")
        real_replace(a, b)

    monkeypatch.setattr(core.os, "replace", crash_before_freeze)
    with pytest.raises(OSError):
        core.export(draft, built, loc, src, corrects="abc1234", corrections=("x",))
    monkeypatch.setattr(core.os, "replace", real_replace)
    with pytest.raises(FreezeError, match="differs from the frozen"):
        _verify(root, loc, src)
    assert not list(root.rglob(".*.tmp"))


def test_draft_saves_and_resumes(tmp_path):
    loc = core.Locations(data_dir=tmp_path, workspace=tmp_path)
    d = core.empty_draft()
    d["mappings"].append({"id": "rm-001"})
    core.save_draft(loc, d)
    assert core.load_draft(loc)["mappings"] == [{"id": "rm-001"}]
    assert list(loc.backups.glob("annotation_draft.*.json"))


def test_positions_come_from_the_production_reader():
    src = core.load_source(core.FIXTURE_FILE)
    assert src.records[0].position == "L000001"
    assert any(r.parse_error for r in src.records)  # the planted malformed line is kept


@pytest.mark.parametrize(
    ("text", "typ", "value"),
    [
        ("*", "bigint", "*"),
        ("null", "string", None),
        ('"null"', "string", "null"),
        ("3", "bigint", 3),
        ("3.5", "double", 3.5),
        ("true", "boolean", True),
        ('["a"]', "array<string>", ["a"]),
        ("x y", "string", "x y"),
    ],
)
def test_cells_round_trip(text, typ, value):
    assert core.parse_cell(text, typ) == value
    assert core.parse_cell(core.format_cell(value), typ) == value


def test_blank_and_mistyped_cells_are_refused():
    for text, typ in (("", "string"), ("abc", "bigint"), ("yes", "boolean")):
        with pytest.raises(core.CellError):
            core.parse_cell(text, typ)


def test_hygiene_flags_identifiers_from_the_sample(tmp_path):
    rid = "Q" * 22
    f = tmp_path / "s.jsonl"
    f.write_text(json.dumps({"business_id": rid}) + "\n")
    src = core.load_source(f)
    assert core.hygiene_problems({"a.yaml": f"x: {rid}"}, src)
    assert core.hygiene_problems({"a.yaml": "x: 1"}, src) == []


def test_elem_paths_for_exploded_entities():
    opts = core.mapping_path_options(["items", "items[].sku", "name"], "items")
    assert opts[:2] == ["@elem", "@elem.sku"]


def test_a_stale_copy_never_overwrites_a_newer_save(tmp_path):
    loc = core.Locations(data_dir=tmp_path, workspace=tmp_path)
    tab_a, tab_b = core.load_draft(loc), core.load_draft(loc)
    tab_a["mappings"].append({"id": "rm-001"})
    core.save_draft(loc, tab_a)
    tab_b["mappings"].append({"id": "rm-999"})
    with pytest.raises(core.DraftConflict):
        core.save_draft(loc, tab_b)
    assert core.load_draft(loc)["mappings"] == [{"id": "rm-001"}]


def test_revisions_count_up_and_the_previous_file_is_kept(tmp_path):
    loc = core.Locations(data_dir=tmp_path, workspace=tmp_path)
    d = core.load_draft(loc)
    core.save_draft(loc, d)
    d = core.load_draft(loc)
    d["drift"].append({"id": "d-001"})
    core.save_draft(loc, d)
    assert core.load_draft(loc)["meta"]["revision"] == 2
    previous = json.loads((loc.backups / "annotation_draft.previous.json").read_text())
    assert previous["meta"]["revision"] == 1 and previous["drift"] == []
    assert not list(loc.draft.parent.glob(".*.tmp"))


def test_an_unreadable_draft_is_reported_and_left_alone(tmp_path):
    loc = core.Locations(data_dir=tmp_path, workspace=tmp_path)
    loc.draft.parent.mkdir(parents=True)
    loc.draft.write_text('{"design": ')
    with pytest.raises(core.DraftUnreadable):
        core.load_draft(loc)
    assert loc.draft.read_text() == '{"design": '


def test_an_old_draft_without_a_revision_still_loads_and_saves(tmp_path):
    loc = core.Locations(data_dir=tmp_path, workspace=tmp_path)
    old = core.empty_draft()
    del old["meta"]["revision"]
    loc.draft.parent.mkdir(parents=True)
    loc.draft.write_text(json.dumps(old))
    d = core.load_draft(loc)
    core.save_draft(loc, d)
    assert core.load_draft(loc)["meta"]["revision"] == 1


def test_incomplete_golden_records_are_saved_but_block_export(tmp_path):
    src = core.load_source(core.FIXTURE_FILE)
    d = synthetic_draft(src.sha256)
    d["golden"]["yelp"][0]["_problems"] = ["shop row 1, shop_id: blank"]
    d["golden"]["yelp"][0]["_cells"] = {"shop": [{"disposition": "loaded", "shop_id": ""}]}
    built = core.build(d, src, src)
    assert built.yelp_golden is None
    assert "incomplete" in built.errors["yelp_golden"][0]


def test_two_simultaneous_saves_cannot_both_pass_the_revision_check(tmp_path):
    loc = core.Locations(data_dir=tmp_path, workspace=tmp_path)
    core.save_draft(loc, core.empty_draft())
    copies = [core.load_draft(loc), core.load_draft(loc)]
    start, outcomes = threading.Barrier(2), []

    def save(d):
        start.wait()
        try:
            core.save_draft(loc, d)
            outcomes.append("saved")
        except core.DraftConflict:
            outcomes.append("conflict")

    threads = [threading.Thread(target=save, args=(d,)) for d in copies]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(outcomes) == ["conflict", "saved"]
    assert core.load_draft(loc)["meta"]["revision"] == 2


def test_partial_drafts_still_get_golden_and_design_checks():
    src = core.load_source(core.FIXTURE_FILE)
    d = synthetic_draft(src.sha256)
    d["faults"]["faults"] = []  # unfinished: the suite cannot be built yet
    d["golden"]["yelp"][0]["expected"]["shop"][0]["values"] = {"c1": "x"}
    built = core.build(d, src, src)
    assert built.faults is None
    assert any("c1 (bigint)" in f and "not a whole number" in f for f in built.findings)


@pytest.mark.parametrize(
    ("text", "typ", "problem"),
    [
        ('"bad\\q"', "string", "not a valid quoted string"),
        ('[1, "a"]', "array<int>", "element 1"),
        ("99999999999", "int", "out of range"),
        ("1.25", "decimal(2,1)", "decimal places"),
    ],
)
def test_cells_are_checked_against_the_column_type(text, typ, problem):
    with pytest.raises(core.CellError, match=problem):
        core.parse_cell(text, typ)


def test_equals_and_contains_match_values_as_the_record_shows_them():
    record = core.Record("L000001", "{}", "h", None, {"open": True, "note": None, "n": 4.5})
    assert browse._matches(record, SpecPath.parse("open"), "equals", "true")
    assert browse._matches(record, SpecPath.parse("note"), "equals", "null")
    assert browse._matches(record, SpecPath.parse("n"), "contains", "4.5")
    assert not browse._matches(record, SpecPath.parse("open"), "equals", "True")


def test_a_fanned_out_path_previews_every_value():
    record = core.Record("L000001", "{}", "h", None, {"tags": ["a", "b"]})
    assert browse._preview(record, SpecPath.parse("tags[]")) == '["a", "b"]'


def test_several_profiles_of_a_batch_are_reported_not_guessed(tmp_path):
    batch = tmp_path / "migrations" / "m" / "batches" / "b1"
    batch.mkdir(parents=True)
    (batch / "manifest.json").write_text(
        json.dumps({"files": [{"sha256": "s"}], "created_at": "t"})
    )
    (batch / "contract.json").write_text("{}")
    profiles = tmp_path / "migrations" / "m" / "profiles"
    profiles.mkdir()
    for pid in ("p1", "p2"):
        (profiles / f"{pid}.json").write_text(json.dumps({"batch_id": "b1", "profile_id": pid}))
    contract, profile, where = core.find_batch_artifacts(tmp_path, "s")
    assert contract == {} and profile is None and "2 profiles" in where
