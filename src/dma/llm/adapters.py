"""Provider adapters over the official SDKs, behind one `Transport.parse` shape.

Transport retries (3, exponential backoff) live here and only cover transient failures:
connection drops, timeouts, 408/409/429 and 5xx. An answer that does not validate against
the output model is `LLMOutputInvalid`, never retried here: repairing it is the stage's job.
The SDKs' own retries are switched off so these are the only ones.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol, TypeVar

import anthropic
import openai
from pydantic import ValidationError

from dma.llm.models import LLMOutput, LLMOutputInvalid, MissingAPIKey, SchemaUnsupported

RETRIES = 3
BACKOFF_SECONDS = 1.0
# Anthropic requires max_tokens; used when the stage config leaves it null.
ANTHROPIC_DEFAULT_MAX_TOKENS = 4096
_TOOL_NAME = "emit_output"
_TRANSIENT_STATUS = {408, 409, 429}

R = TypeVar("R")


@dataclass(frozen=True)
class Request:
    model: str
    prompt: str
    output_model: type[LLMOutput]
    temperature: float | None
    max_tokens: int | None


@dataclass(frozen=True)
class Completion:
    output: LLMOutput
    resolved_model: str
    input_tokens: int
    output_tokens: int


class Transport(Protocol):
    def parse(self, request: Request) -> Completion: ...


PROVIDER = "provider"
"""`origin` of the SDK transports: answers from a real provider API. A transport without this
`origin` attribute (a scripted one, in tests) records its answers as `scripted`."""


def is_transient(exc: BaseException) -> bool:
    if isinstance(exc, anthropic.APIConnectionError | openai.APIConnectionError):
        return True  # includes timeouts
    status = getattr(exc, "status_code", None)
    if isinstance(exc, anthropic.APIStatusError | openai.APIStatusError) and status is not None:
        return status in _TRANSIENT_STATUS or status >= 500
    return False


def with_retries(request_fn: Callable[[], R], sleep: Callable[[float], None]) -> R:
    for attempt in range(RETRIES + 1):
        try:
            return request_fn()
        except Exception as exc:
            if attempt == RETRIES or not is_transient(exc):
                raise
            sleep(BACKOFF_SECONDS * 2**attempt)
    raise AssertionError("unreachable")


PROVIDER_ERRORS: tuple[type[Exception], ...] = (anthropic.APIError, openai.APIError)
"""What a provider call raises once retries are spent, so callers outside `dma.llm` can catch
it without importing an SDK."""


# Raised inside the SDKs' own parse helpers when the answer is not a valid output model.
_SDK_INVALID_OUTPUT = (
    ValidationError,
    openai.LengthFinishReasonError,
    openai.ContentFilterFinishReasonError,
)


def send(request_fn: Callable[[], R], sleep: Callable[[float], None], where: str) -> R:
    """One SDK request with transport retries; an answer the SDK itself could not parse into
    the output model becomes `LLMOutputInvalid`, like one `_validate` rejects."""
    try:
        return with_retries(request_fn, sleep)
    except _SDK_INVALID_OUTPUT as exc:
        raise LLMOutputInvalid(f"{where}: {type(exc).__name__}: {exc}") from exc


def _validate(output_model: type[LLMOutput], value: Any, where: str) -> LLMOutput:
    if isinstance(value, output_model):
        return value
    if value is None:
        raise LLMOutputInvalid(f"{where}: no structured output (refusal or truncation)")
    try:
        return output_model.model_validate(value)
    except ValidationError as exc:
        raise LLMOutputInvalid(f"{where}: {exc}") from exc


class AnthropicTransport:
    """`messages.parse` first; if the API refuses it (400), a forced tool call whose input
    schema is the output model's JSON schema. A model is remembered as needing the fallback
    only once the fallback works; if the fallback is refused too, the 400 had another cause
    (an oversized prompt, say) and the original error is raised. Callers see the same result
    either way."""

    origin = PROVIDER

    def __init__(self, client: Any, sleep: Callable[[float], None] = time.sleep) -> None:
        self.client = client
        self.sleep = sleep
        self._forced_tool_models: set[str] = set()

    def parse(self, request: Request) -> Completion:
        common: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_tokens or ANTHROPIC_DEFAULT_MAX_TOKENS,
            "messages": [{"role": "user", "content": request.prompt}],
        }
        if request.temperature is not None:
            common["temperature"] = request.temperature
        if request.model in self._forced_tool_models:
            return self._forced_tool(request, common)
        try:
            message = send(
                lambda: self.client.messages.parse(**common, output_format=request.output_model),
                self.sleep,
                "anthropic",
            )
        except anthropic.BadRequestError as refused:
            try:
                done = self._forced_tool(request, common)
            except anthropic.BadRequestError as again:
                if "schema" in str(again).lower():
                    raise SchemaUnsupported(f"anthropic: {again}") from again
                raise refused from None
            self._forced_tool_models.add(request.model)
            return done
        output = _validate(request.output_model, message.parsed_output, "anthropic")
        return _anthropic_completion(message, output)

    def _forced_tool(self, request: Request, common: dict[str, Any]) -> Completion:
        tool = {
            "name": _TOOL_NAME,
            "description": f"Return the answer as {request.output_model.__name__}.",
            "input_schema": request.output_model.model_json_schema(),
        }
        message = send(
            lambda: self.client.messages.create(
                **common, tools=[tool], tool_choice={"type": "tool", "name": _TOOL_NAME}
            ),
            self.sleep,
            "anthropic forced tool",
        )
        tool_input = next(
            (block.input for block in message.content if block.type == "tool_use"), None
        )
        output = _validate(request.output_model, tool_input, "anthropic forced tool")
        return _anthropic_completion(message, output)


def _anthropic_completion(message: Any, output: LLMOutput) -> Completion:
    return Completion(
        output=output,
        resolved_model=message.model,
        input_tokens=message.usage.input_tokens,
        output_tokens=message.usage.output_tokens,
    )


class OpenAITransport:
    origin = PROVIDER

    def __init__(self, client: Any, sleep: Callable[[float], None] = time.sleep) -> None:
        self.client = client
        self.sleep = sleep

    def parse(self, request: Request) -> Completion:
        kwargs: dict[str, Any] = {
            "model": request.model,
            "input": request.prompt,
            "text_format": request.output_model,
        }
        if request.max_tokens is not None:
            kwargs["max_output_tokens"] = request.max_tokens
        if request.temperature is not None:
            kwargs["temperature"] = request.temperature
        try:
            response = send(lambda: self.client.responses.parse(**kwargs), self.sleep, "openai")
        except openai.BadRequestError as refused:
            if "invalid schema" in str(refused).lower():
                raise SchemaUnsupported(f"openai: {refused}") from refused
            raise
        return Completion(
            output=_validate(request.output_model, response.output_parsed, "openai"),
            resolved_model=response.model,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
        )


class _MissingKey:
    origin = PROVIDER

    def __init__(self, provider: str, variable: str) -> None:
        self.provider, self.variable = provider, variable

    def parse(self, request: Request) -> Completion:
        raise MissingAPIKey(f"a live {self.provider} call needs {self.variable} in .env")


def default_transports(
    anthropic_api_key: str | None, openai_api_key: str | None
) -> dict[str, Transport]:
    """Real SDK transports; a provider without a key fails only when a live call needs it."""
    return {
        "anthropic": AnthropicTransport(
            anthropic.Anthropic(api_key=anthropic_api_key, max_retries=0)
        )
        if anthropic_api_key
        else _MissingKey("anthropic", "ANTHROPIC_API_KEY"),
        "openai": OpenAITransport(openai.OpenAI(api_key=openai_api_key, max_retries=0))
        if openai_api_key
        else _MissingKey("openai", "OPENAI_API_KEY"),
    }
