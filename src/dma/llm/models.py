"""What goes in and out of an LLM call (ADR-0016)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict

Source = Literal["live", "replayed"]


class LLMOutput(BaseModel):
    """Base for every LLM-facing output model. These are proposal models, kept separate from
    the spec models: ids are assigned in code, never by the LLM.

    Bump `schema_version` whenever the model's meaning changes; the JSON-schema hash in the
    cache key catches shape changes even when nobody bumps it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: ClassVar[int] = 1


T = TypeVar("T", bound=LLMOutput)


class LLMError(Exception):
    """Base for errors raised by the LLM layer."""


class CacheMiss(LLMError):
    """`replay_only` asked for a call that has no cached answer."""


class MissingAPIKey(LLMError):
    """A live call needs a provider whose API key is not in `.env`."""


class SchemaUnsupported(LLMError):
    """The provider refused the output model's JSON schema (a union it cannot express, say).
    A stage that offers a simpler fallback model is asked again with it (ADR-0016)."""


class LLMOutputInvalid(LLMError):
    """The provider answered, but not with a valid output model. Not a transport error: the
    stage decides whether to repair (ADR-0016)."""


@dataclass(frozen=True)
class LLMResult(Generic[T]):
    output: T
    source: Source
    cache_key: str
    record: dict  # the call-log record written for this call
