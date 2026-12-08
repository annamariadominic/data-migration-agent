"""A scripted transport for tests: no network, no keys (ADR-0014)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from dma.llm.adapters import Completion, Request
from dma.llm.models import LLMOutputInvalid


class ScriptedTransport:
    """Answers from a script: a list consumed in call order, or a mapping from the rendered
    prompt to its answer. An answer is the output as a dict (validated against the request's
    output model) or an exception to raise. Every request is kept in `requests`."""

    def __init__(
        self,
        script: Sequence[Any] | Mapping[str, Any],
        *,
        resolved_model: str | None = None,
        input_tokens: int = 100,
        output_tokens: int = 20,
    ) -> None:
        self.script = dict(script) if isinstance(script, Mapping) else list(script)
        self.resolved_model = resolved_model
        self.input_tokens, self.output_tokens = input_tokens, output_tokens
        self.requests: list[Request] = []

    def parse(self, request: Request) -> Completion:
        self.requests.append(request)
        if isinstance(self.script, dict):
            if request.prompt not in self.script:
                raise AssertionError(f"no scripted answer for prompt {request.prompt!r}")
            answer = self.script[request.prompt]
        else:
            if not self.script:
                raise AssertionError("the script has no answers left")
            answer = self.script.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        try:
            output = request.output_model.model_validate(answer)
        except ValueError as exc:
            raise LLMOutputInvalid(str(exc)) from exc
        return Completion(
            output=output,
            resolved_model=self.resolved_model or request.model,
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
        )
