"""The demo's fail-closed checks (issue #27): what it refuses to delete, which cassettes it
accepts, the one design-check failure it overrides, and the runs it accepts."""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from pathlib import Path

import pytest
import yaml

from dma.evaluation.reference import load_suite
from dma.service.models import RunReport, RunSummary
from dma.spec.design import DesignCheck

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("demo_script", REPO / "scripts" / "demo.py")
assert _spec is not None and _spec.loader is not None
demo = importlib.util.module_from_spec(_spec)
sys.modules["demo_script"] = demo
_spec.loader.exec_module(demo)

DESIGN = load_suite(REPO / "eval" / "yelp").design.design
CASSETTE = next((REPO / "tests" / "cassettes").rglob("*.json"))


# --- the workspace it deletes ----------------------------------------------------------------


def _protected(tmp_path: Path) -> dict[str, Path]:
    return {"the configured workspace": tmp_path / "ws", "the repository": REPO}


def test_a_new_an_empty_or_a_marked_workspace_may_be_reset(tmp_path):
    workspace = tmp_path / "data" / "demo" / "workspace"
    demo.check_workspace(workspace, _protected(tmp_path))  # not there yet
    workspace.mkdir(parents=True)
    demo.check_workspace(workspace, _protected(tmp_path))  # empty
    (workspace / demo.MARKER).write_text("")
    (workspace / "migrations").mkdir()
    demo.check_workspace(workspace, _protected(tmp_path))  # the demo's own


def test_a_folder_the_demo_did_not_make_is_never_deleted(tmp_path):
    workspace = tmp_path / "demo" / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "precious.txt").write_text("keep me")
    with pytest.raises(demo.DemoFailed, match="marker"):
        demo.check_workspace(workspace, _protected(tmp_path))


def test_a_symlinked_workspace_or_parent_is_refused(tmp_path):
    real = tmp_path / "elsewhere"
    real.mkdir()
    (real / demo.MARKER).write_text("")
    (tmp_path / "demo").mkdir()
    (tmp_path / "demo" / "workspace").symlink_to(real)
    with pytest.raises(demo.DemoFailed, match="symlink"):
        demo.check_workspace(tmp_path / "demo" / "workspace", _protected(tmp_path))
    (tmp_path / "linked").symlink_to(tmp_path / "demo")
    with pytest.raises(demo.DemoFailed, match="symlink"):
        demo.check_workspace(tmp_path / "linked" / "workspace", _protected(tmp_path))


@pytest.mark.parametrize(
    ("protected", "message"),
    [
        ("workspace/cassettes", "would hold the cassettes"),
        ("workspace", "would hold the cassettes"),
        ("", "lies inside the cassettes"),
    ],
)
def test_a_workspace_overlapping_data_it_must_keep_is_refused(tmp_path, protected, message):
    workspace = tmp_path / "workspace"
    with pytest.raises(demo.DemoFailed, match=message):
        demo.check_workspace(workspace, {"the cassettes": tmp_path / protected})


def test_the_repository_may_hold_the_workspace_but_not_lie_inside_it(tmp_path):
    with pytest.raises(demo.DemoFailed, match="would hold the repository"):
        demo.check_workspace(REPO.parent, {"the repository": REPO})


# --- cassettes -------------------------------------------------------------------------------


def test_committed_cassettes_validate():
    demo.check_cassettes(tuple(sorted((REPO / "tests" / "cassettes").rglob("*.json"))))


def test_a_cassette_whose_name_is_not_its_key_is_refused(tmp_path):
    renamed = tmp_path / ("0" * 64 + ".json")
    shutil.copy(CASSETTE, renamed)
    with pytest.raises(demo.DemoFailed, match="hashes to"):
        demo.check_cassettes((renamed,))


@pytest.mark.parametrize("content", ["not json", "{}", '{"identity": 3}'])
def test_a_file_that_is_not_a_cache_entry_is_refused(tmp_path, content):
    path = tmp_path / CASSETTE.name
    path.write_text(content)
    with pytest.raises(demo.DemoFailed, match="not a cache entry"):
        demo.check_cassettes((path,))


def test_a_cassette_without_output_is_refused(tmp_path):
    entry = json.loads(CASSETTE.read_text())
    del entry["output"]
    path = tmp_path / CASSETTE.name
    path.write_text(json.dumps(entry))
    with pytest.raises(demo.DemoFailed, match="no output"):
        demo.check_cassettes((path,))


def test_two_different_cassettes_with_one_name_collide(tmp_path):
    first, second = tmp_path / "L1" / CASSETTE.name, tmp_path / "L2" / CASSETTE.name
    for path in (first, second):
        path.parent.mkdir()
        shutil.copy(CASSETTE, path)
    demo.check_cassettes((first, second))  # the same answer twice is fine
    entry = json.loads(CASSETTE.read_text())
    entry["output"] = {"changed": True}
    second.write_text(json.dumps(entry))
    with pytest.raises(demo.DemoFailed, match="two different cassettes"):
        demo.check_cassettes((first, second))


def test_a_replay_refuses_every_live_call():
    with pytest.raises(demo.DemoFailed, match="live call"):
        demo.RefuseLiveCalls().parse(_Request())


class _Request:
    model = "any-model"


def test_a_failed_llm_call_fails_the_demo():
    class _Workspace:
        log = [{"stage": "L2", "source": "replayed", "origin": "provider"}]

        def read_llm_calls(self, _):
            return self.log

    class _Service:
        workspace = _Workspace()

    shown = demo.Demo(_Service())  # type: ignore[arg-type]
    assert shown.llm_calls("m") == "1 L2 replayed provider"
    _Workspace.log = [
        *_Workspace.log,
        {"stage": "L5", "provider": "openai", "requested_model": "m", "error": "429 no credits"},
    ]
    with pytest.raises(demo.DemoFailed, match="1 LLM call.*L5 openai/m: 429 no credits"):
        shown.llm_calls("m")


# --- the one override ------------------------------------------------------------------------


def _check(entity: str, check: str) -> DesignCheck:
    return DesignCheck.model_validate(
        {"entity": entity, "check": check, "target": "k", "status": "failed", "detail": "d"}
    )


def test_only_duplicate_keys_on_a_deduplicating_entity_are_overridden():
    assert demo.unexpected_failures(DESIGN, (_check("business", "primary_key_unique"),)) == []
    business = DESIGN.entities[0].model_copy(update={"dedup": None})
    no_dedup = DESIGN.model_copy(update={"entities": (business, *DESIGN.entities[1:])})
    assert len(demo.unexpected_failures(no_dedup, (_check("business", "primary_key_unique"),)))


@pytest.mark.parametrize(
    "failed",
    [
        ("business", "row_source_complete"),
        ("business_category", "foreign_key_containment"),
        ("business", "type_consistent"),
        ("no_such_entity", "primary_key_unique"),
    ],
)
def test_any_other_failed_check_stops_the_demo(failed):
    checks = (_check("business", "primary_key_unique"), _check(*failed))
    assert len(demo.unexpected_failures(DESIGN, checks)) == 1


# --- the runs it accepts ---------------------------------------------------------------------


def _run(status: str = "published", **changes) -> tuple[RunSummary, RunReport]:
    table = {"layer": "silver", "status": "published", "path": "/x"}
    tables = {"business": dict(table), "business_by_state": dict(table, layer="gold")}
    report = {
        "run_id": "r",
        "batch_id": "b",
        "spec_version": 1,
        "status": status,
        "exit_code": 0 if status == "published" else 2,
        "tables": tables,
        "ledger": {"status": "written"},
    }
    for key, value in changes.items():
        if key.startswith("table_"):
            tables[key.removeprefix("table_")].update(value)
        else:
            report[key] = value
    run = RunSummary.model_validate(
        {"run_id": "r", "status": status, "spec_version": 1, "code_hash": "abc"}
    )
    return run, RunReport.model_validate(report)


def test_a_clean_run_is_accepted():
    assert demo.run_problems(*_run(), "published", set()) == []


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"status": "partially_published"}, "status partially_published"),
        ({"exit_code": 1}, "exit code 1"),
        ({"table_business": {"status": "failed", "reason": "boom"}}, "business failed"),
        ({"table_business": {"path": None}}, "published without a path"),
        ({"ledger": {"status": "failed"}}, "ledger not written"),
        ({"ledger": None}, "ledger not written"),
    ],
)
def test_a_run_short_of_published_fails_the_demo(changes, problem):
    problems = demo.run_problems(*_run(**changes), "published", set())
    assert any(problem in p for p in problems), problems


def test_no_report_fails_the_demo():
    run = RunSummary(run_id="r", status="failed", error="spark died")
    assert demo.run_problems(run, None, "published", set()) == ["no report (spark died)"]


def test_a_drift_run_must_block_exactly_the_blocked_tables():
    blocked = {"table_business_by_state": {"status": "blocked", "path": None}}
    run, report = _run("partially_published", **blocked)
    assert demo.run_problems(run, report, "partially_published", {"business_by_state"}) == []
    problems = demo.run_problems(run, report, "partially_published", set())
    assert any("business_by_state blocked, want published" in p for p in problems)
    run, report = _run("partially_published")
    problems = demo.run_problems(run, report, "partially_published", {"business_by_state"})
    assert any("business_by_state published, want blocked" in p for p in problems)


# --- config and preflight --------------------------------------------------------------------


def test_the_demo_config_is_yaml_with_absolute_paths(tmp_path):
    raw = {
        "workspace": "ws",
        "data_dir": "./data",
        "eval_results": "eval/results",
        "eval_suite": None,
        "note": "a: colon, # not a comment",
    }
    plan = _plan(tmp_path, raw)
    config = demo.demo_config(plan)
    assert config["workspace"] == str(plan.workspace)
    assert config["data_dir"] == str((tmp_path / "data").resolve())
    assert config["eval_results"] == str((tmp_path / "eval" / "results").resolve())
    assert config["eval_suite"] is None
    assert config["cache_mode"] == "replay_only"
    assert yaml.safe_load(yaml.safe_dump(config)) == config
    assert raw["workspace"] == "ws", "the user's config is not changed"


def _plan(tmp_path: Path, raw: dict):
    return demo.Plan(
        raw=raw,
        base=tmp_path,
        demo_dir=tmp_path / "data" / "demo",
        workspace=tmp_path / "data" / "demo" / "workspace",
        source=tmp_path / "s.jsonl",
        drift=tmp_path / "d.jsonl",
        cassettes=tmp_path / "c",
        cassette_files=(),
        mode="replay_only",
    )


def test_java_older_than_17_or_missing_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("JAVA_HOME", str(tmp_path / "no-jdk"))
    with pytest.raises(demo.DemoFailed, match="Java 17"):
        demo.check_java()
    java = tmp_path / "jdk8" / "bin" / "java"
    java.parent.mkdir(parents=True)
    java.write_text("#!/bin/sh\necho 'openjdk version \"1.8.0_392\"' >&2\n")
    java.chmod(0o755)
    monkeypatch.setenv("JAVA_HOME", str(tmp_path / "jdk8"))
    with pytest.raises(demo.DemoFailed, match="reports 8"):
        demo.check_java()


def test_a_replay_without_cassettes_fails_before_anything_is_deleted(tmp_path, config_path):
    data_dir = yaml.safe_load(config_path.read_text())["data_dir"]
    workspace = (config_path.parent / data_dir / "demo" / "workspace").resolve()
    workspace.mkdir(parents=True)
    (workspace / demo.MARKER).write_text("")
    (workspace / "kept.txt").write_text("")
    source = REPO / "examples" / "fixtures" / "yelp_like_50.jsonl"
    code = demo.main(
        [
            "--config",
            str(config_path),
            "--source",
            str(source),
            "--drift",
            str(source),
            "--cassettes",
            str(tmp_path / "none"),
        ]
    )
    assert code == 1
    assert (workspace / "kept.txt").exists()
