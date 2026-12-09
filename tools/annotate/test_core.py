"""Tests for the annotation tool's logic. Run: uv run pytest tools/annotate/test_core.py

The draft here is synthetic test data over the synthetic fixture, not reference labels.
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import core  # noqa: E402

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
    rec = {
        "occurrence": {"file_sha256": sha, "position": "L000001"},
        "record_hash": None,
        "case": "c",
        "expected": {"shop": [{"disposition": "loaded", "values": {"shop_id": "*"}}]},
    }
    d["golden"]["yelp"] = [rec]
    d["golden"]["fixture"] = [rec]
    return d


def test_build_and_export_round_trip(tmp_path, monkeypatch):
    src = core.load_source(core.FIXTURE_FILE)
    loc = core.Locations(data_dir=tmp_path / "data", workspace=tmp_path / "ws")
    monkeypatch.setattr(core, "REPO", tmp_path)
    monkeypatch.setattr(core, "EVAL_DIR", tmp_path / "eval" / "yelp")
    monkeypatch.setattr(core, "FIXTURE_GOLDEN", tmp_path / "eval" / "fixtures" / "g.yaml")
    monkeypatch.setattr(core, "FREEZE_FILE", tmp_path / "eval" / "yelp" / "freeze.json")

    draft = synthetic_draft(src.sha256)
    built = core.build(draft, src, src)
    assert built.errors == {} and built.findings == []

    freeze = core.export(built, loc, src)
    assert (tmp_path / "eval" / "yelp" / "reference_design.json").is_file()
    assert freeze["golden_records"]["sha256"] == core.sha256_text(loc.yelp_golden.read_text())
    from dma.evaluation.reference import load_golden, load_suite

    suite = load_suite(tmp_path / "eval" / "yelp")
    assert suite.findings([load_golden(loc.yelp_golden)]) == []
    assert json.loads((tmp_path / "eval" / "yelp" / "freeze.json").read_text()) == freeze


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
