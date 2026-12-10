"""The LLM layer: one call path, versioned prompts, a full-identity cache (ADR-0016)."""

from dma.llm.adapters import (
    PROVIDER_ERRORS,
    Completion,
    Request,
    Transport,
    default_transports,
)
from dma.llm.cassettes import stale_cassettes
from dma.llm.client import LLMClient, cache_identity, cache_key, parallel_map
from dma.llm.fake import ScriptedTransport
from dma.llm.models import (
    CacheMiss,
    LLMError,
    LLMOutput,
    LLMOutputInvalid,
    LLMResult,
    MissingAPIKey,
    SchemaUnsupported,
)
from dma.llm.prompts import Prompt, PromptStore
from dma.workspace import LLMCache

__all__ = [
    "PROVIDER_ERRORS",
    "CacheMiss",
    "Completion",
    "LLMCache",
    "LLMClient",
    "LLMError",
    "LLMOutput",
    "LLMOutputInvalid",
    "LLMResult",
    "MissingAPIKey",
    "Prompt",
    "PromptStore",
    "Request",
    "SchemaUnsupported",
    "ScriptedTransport",
    "Transport",
    "cache_identity",
    "cache_key",
    "default_transports",
    "parallel_map",
    "stale_cassettes",
]
