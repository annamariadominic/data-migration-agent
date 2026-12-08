"""Versioned prompt files and their guards (ADR-0014, ADR-0016)."""

from pathlib import Path

import pytest

from dma.llm import LLMCache, PromptStore, stale_cassettes
from dma.llm.prompts import PROMPTS_DIR

REPO_ROOT = Path(__file__).resolve().parents[1]
CASSETTES = REPO_ROOT / "tests" / "cassettes"


@pytest.fixture
def store(tmp_path):
    (tmp_path / "frame" / "v1.md").parent.mkdir(parents=True)
    (tmp_path / "frame" / "v1.md").write_text("Frame {{ thing }}.")
    return PromptStore(tmp_path)


@pytest.mark.unit
def test_a_prompt_is_named_with_an_explicit_version(store):
    prompt = store.get("frame/v1")

    assert (prompt.name, prompt.version) == ("frame", 1)
    assert prompt.render({"thing": "orders"}) == "Frame orders."
    assert len(prompt.sha256) == 64


@pytest.mark.unit
@pytest.mark.parametrize("ref", ["frame", "frame/1", "frame/v0", "Frame/v1", "../x/v1"])
def test_a_prompt_reference_without_a_version_is_refused(store, ref):
    with pytest.raises(ValueError, match="name/vN"):
        store.get(ref)


@pytest.mark.unit
def test_a_prompt_cannot_include_any_other_file(tmp_path):
    (tmp_path / "eval").mkdir()
    (tmp_path / "eval" / "answers.md").write_text("the answers")
    (tmp_path / "sneaky").mkdir()
    (tmp_path / "sneaky" / "v1.md").write_text('{% include "eval/answers.md" %}')

    with pytest.raises(ValueError, match="include"):
        PromptStore(tmp_path).get("sneaky/v1").render({})


def _record(tmp_path, store, ref):
    prompt = store.get(ref)
    cache = LLMCache(tmp_path / "cassettes")
    cache.write(
        "a" * 64,
        {
            "format": 1,
            "identity": {"prompt": {"name": prompt.name, "version": prompt.version}},
            "prompt_sha256": prompt.sha256,
        },
    )
    return cache


@pytest.mark.unit
def test_the_cassette_guard_passes_while_prompts_are_unchanged(tmp_path, store):
    assert stale_cassettes(_record(tmp_path, store, "frame/v1"), store) == []


@pytest.mark.unit
def test_the_cassette_guard_flags_a_prompt_edited_without_a_version_bump(tmp_path, store):
    cache = _record(tmp_path, store, "frame/v1")
    (store.root / "frame" / "v1.md").write_text("Frame {{ thing }} carefully.")

    (problem,) = stale_cassettes(cache, store)
    assert "frame/v1" in problem and "bump" in problem


@pytest.mark.unit
def test_the_cassette_guard_flags_a_cassette_whose_prompt_is_gone(tmp_path, store):
    cache = _record(tmp_path, store, "frame/v1")
    (store.root / "frame" / "v1.md").unlink()

    (problem,) = stale_cassettes(cache, store)
    assert "frame/v1" in problem


@pytest.mark.unit
def test_committed_cassettes_match_their_prompt_versions():
    folders = sorted({p.parent for p in CASSETTES.rglob("*.json")}) if CASSETTES.exists() else []
    problems = [p for folder in folders for p in stale_cassettes(LLMCache(folder), PromptStore())]
    assert problems == []


@pytest.mark.unit
def test_no_prompt_mentions_the_evaluation_suite():
    """Prompts never see reference designs, mappings or golden records (ADR-0021)."""
    offenders = [
        str(path.relative_to(PROMPTS_DIR))
        for path in sorted(PROMPTS_DIR.rglob("*"))
        if path.is_file() and ("eval/" in (text := path.read_text()) or "golden" in text)
    ]
    assert offenders == []
