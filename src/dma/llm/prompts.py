"""Versioned prompt files: `prompts/<name>/v<N>.md`, Jinja templates of the user message.

A prompt is referenced as `name/vN`, always with its version. Changing a prompt means adding
the next version file; the cassette guard fails when a recorded prompt was edited in place.
Prompts render with a loader that refuses every file, so a prompt sees nothing but its
variables: no include, import or extends can reach another file (the evaluation suite
included).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jinja2 import BaseLoader, Environment, StrictUndefined, TemplateError

PROMPTS_DIR = Path(__file__).parent / "prompts"
_REF = re.compile(r"([a-z][a-z0-9_]*)/v([1-9][0-9]*)")


class _NoFiles(BaseLoader):
    def get_source(self, environment, template):
        raise TemplateError(f"prompt templates cannot include other files ({template!r})")


_ENV = Environment(
    loader=_NoFiles(), undefined=StrictUndefined, keep_trailing_newline=True, autoescape=False
)


@dataclass(frozen=True)
class Prompt:
    name: str
    version: int
    text: str

    @property
    def ref(self) -> str:
        return f"{self.name}/v{self.version}"

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()

    def render(self, variables: dict[str, Any]) -> str:
        try:
            return _ENV.from_string(self.text).render(variables)
        except TemplateError as exc:
            raise ValueError(f"prompt {self.ref}: {exc}") from exc


class PromptStore:
    def __init__(self, root: Path = PROMPTS_DIR) -> None:
        self.root = Path(root)

    def get(self, ref: str) -> Prompt:
        match = _REF.fullmatch(ref)
        if match is None:
            raise ValueError(f"prompt reference {ref!r} must be name/vN, e.g. objective/v1")
        name, version = match.group(1), int(match.group(2))
        path = self.root / name / f"v{version}.md"
        if not path.is_file():
            raise FileNotFoundError(f"no prompt {ref} (expected {path})")
        return Prompt(name, version, path.read_text(encoding="utf-8"))
