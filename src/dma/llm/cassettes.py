"""Guard: a cassette replays only the prompt text it was recorded with (docs/cassettes.md)."""

from __future__ import annotations

from dma.llm.prompts import Prompt, PromptStore
from dma.workspace import LLMCache


def stale_cassettes(cache: LLMCache, prompts: PromptStore) -> list[str]:
    """One problem per cassette whose prompt version file is gone or was edited in place."""
    problems = []
    for key, entry in cache.entries():
        recorded = entry["identity"]["prompt"]
        ref = Prompt(recorded["name"], recorded["version"], "").ref
        try:
            current = prompts.get(ref)
        except FileNotFoundError:
            problems.append(f"{key}: prompt {ref} no longer exists")
            continue
        if current.sha256 != entry["prompt_sha256"]:
            problems.append(
                f"{key}: prompt {ref} changed since this cassette was recorded; "
                "bump the prompt version and re-record"
            )
    return problems
