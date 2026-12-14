"""The one LLM call path every agent stage uses (ADR-0016).

    client.call(stage, prompt, variables, output_model, input_artifact_ids) -> LLMResult[T]

The stage's provider, model, temperature and token limit come from config. Every call, live
or replayed, appends a record to the migration's call log. The cache key is the call's full
identity (see `cache_identity`), so a replay is the same call, never a near miss.

Each cache entry records the `origin` of its answer: `provider` when a real SDK transport
produced it, `scripted` when a test transport did. The call log carries it for replayed calls
too (`unrecorded` for an entry written before origins were kept), so an evaluation can tell
live provider output, replayed provider output and scripted output apart.

`call_with_fallback` takes a second, simpler form of the same answer. When the provider
refuses the first form's schema (`SchemaUnsupported`), the call is made again in the simpler
form, and that provider and model go straight to it for the rest of the client's life. When
the provider accepts the schema but its answer does not validate against it (structured
output that cannot express part of it, such as a free-form object inside a union), that one
call is made again in the simpler form. Answers that do not validate are never cached, so a
replay finds whichever form was.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any, TypeVar

from pydantic import ValidationError

from dma import progress
from dma.config import Config, Stage
from dma.llm.adapters import Completion, Request, Transport
from dma.llm.models import (
    CacheMiss,
    LLMOutput,
    LLMOutputInvalid,
    LLMResult,
    SchemaUnsupported,
    Source,
    T,
)
from dma.llm.prompts import Prompt, PromptStore
from dma.workspace import LLMCache, Workspace

CACHE_FORMAT = 1
SCRIPTED = "scripted"
UNRECORDED = "unrecorded"
A = TypeVar("A")
B = TypeVar("B")


def _sha256_json(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def cache_identity(
    *,
    provider: str,
    model: str,
    prompt: Prompt,
    output_model: type[LLMOutput],
    settings: Mapping[str, Any],
    input_artifact_ids: Iterable[str],
    rendered_prompt: str,
) -> dict[str, Any]:
    """Everything that makes two calls the same call; `cache_key` is its sha256.

    The variables are hashed as rendered into the prompt, so any value the template can render
    works, and a prompt edited in place without a version bump misses the cache rather than
    replaying answers to the old text."""
    return {
        "provider": provider,
        "model": model,
        "prompt": {"name": prompt.name, "version": prompt.version},
        "output": {
            "name": output_model.__name__,
            "version": output_model.schema_version,
            "schema_sha256": _sha256_json(output_model.model_json_schema()),
        },
        "settings": dict(settings),
        "input_artifact_ids": sorted(input_artifact_ids),
        "rendered_prompt_sha256": hashlib.sha256(rendered_prompt.encode("utf-8")).hexdigest(),
    }


def cache_key(identity: Mapping[str, Any]) -> str:
    return _sha256_json(dict(identity))


def parallel_map(fn: Callable[[A], B], items: Iterable[A], max_parallel: int) -> list[B]:
    """`fn` over `items` with at most `max_parallel` running at once; results come back in
    input order whatever order they finish in. The first failure (in input order) is raised."""
    with ThreadPoolExecutor(max_workers=max(1, max_parallel)) as pool:
        return list(pool.map(fn, items))


class LLMClient:
    def __init__(
        self,
        config: Config,
        *,
        workspace: Workspace,
        migration_id: str,
        transports: Mapping[str, Transport],
        prompts: PromptStore | None = None,
        cache: LLMCache | None = None,
    ) -> None:
        self.config = config
        self.workspace = workspace
        self.migration_id = migration_id
        self.transports = transports
        self.prompts = prompts or PromptStore()
        self.cache = cache or workspace.llm_cache
        self.mode = config.cache_mode
        self.clock: Callable[[], float] = time.perf_counter
        self._schema_refused: set[tuple[str, str, str]] = set()
        self._lock = threading.Lock()

    def call(
        self,
        stage: Stage,
        prompt: str,
        variables: Mapping[str, Any],
        output_model: type[T],
        input_artifact_ids: Sequence[str] = (),
    ) -> LLMResult[T]:
        stage_config = self.config.llm[stage]
        identity, key, template, rendered = self._identity(
            stage, prompt, variables, output_model, input_artifact_ids
        )

        started = self.clock()
        entry = self.cache.read(key) if self.mode != "live" else None
        source: Source = "replayed"
        if entry is None:
            if self.mode == "replay_only":
                miss = CacheMiss(
                    f"no cached answer for {stage} {template.ref} "
                    f"(cache key {key}) and cache_mode is replay_only"
                )
                latency_ms = (self.clock() - started) * 1000
                self._log(stage, identity, key, None, "replayed", latency_ms, error=miss)
                raise miss
            request = Request(
                model=stage_config.model,
                prompt=rendered,
                output_model=output_model,
                temperature=stage_config.temperature,
                max_tokens=stage_config.max_tokens,
            )
            transport = self.transports[stage_config.provider]
            try:
                done = transport.parse(request)
            except Exception as exc:
                latency_ms = (self.clock() - started) * 1000
                self._log(stage, identity, key, None, "live", latency_ms, error=exc)
                raise
            latency_ms = (self.clock() - started) * 1000
            entry = self._cache_entry(key, identity, template, done, latency_ms)
            entry["origin"] = getattr(transport, "origin", SCRIPTED)
            self.cache.write(key, entry)
            source = "live"
        else:
            latency_ms = (self.clock() - started) * 1000

        try:
            output = output_model.model_validate(entry["output"])
        except ValidationError as exc:
            invalid = LLMOutputInvalid(f"cached answer {key} no longer validates: {exc}")
            self._log(stage, identity, key, entry, source, latency_ms, error=invalid)
            raise invalid from exc
        record = self._log(stage, identity, key, entry, source, latency_ms)
        return LLMResult(output=output, source=source, cache_key=key, record=record)

    def call_with_fallback(
        self,
        stage: Stage,
        prompt: str,
        variables: Mapping[str, Any],
        output_model: type[LLMOutput],
        fallback_model: type[LLMOutput],
        input_artifact_ids: Sequence[str] = (),
    ) -> LLMResult[Any]:
        """`call` with `output_model`, or with `fallback_model` when the provider refuses the
        first one's schema or answers it with output that does not validate. A replay returns
        whichever of the two was cached and still validates, the first form first; a cached
        answer that no longer validates falls back exactly as a live one does."""
        stage_config = self.config.llm[stage]
        refused = (stage_config.provider, stage_config.model, output_model.__name__)
        if refused not in self._schema_refused:
            if self.mode != "live":
                for model in (output_model, fallback_model):
                    key = self._identity(stage, prompt, variables, model, input_artifact_ids)[1]
                    if self.cache.read(key) is None:
                        continue
                    try:
                        return self.call(stage, prompt, variables, model, input_artifact_ids)
                    except LLMOutputInvalid:
                        continue  # logged by `call`; the other form may be cached and valid
            try:
                return self.call(stage, prompt, variables, output_model, input_artifact_ids)
            except SchemaUnsupported:
                with self._lock:
                    self._schema_refused.add(refused)
            except LLMOutputInvalid:
                pass  # this answer could not be read in the first form: ask in the second
        return self.call(stage, prompt, variables, fallback_model, input_artifact_ids)

    def _identity(
        self,
        stage: Stage,
        prompt: str,
        variables: Mapping[str, Any],
        output_model: type[LLMOutput],
        input_artifact_ids: Sequence[str],
    ) -> tuple[dict[str, Any], str, Prompt, str]:
        stage_config = self.config.llm[stage]
        template = self.prompts.get(prompt)
        rendered = template.render(dict(variables))
        settings = {"temperature": stage_config.temperature, "max_tokens": stage_config.max_tokens}
        identity = cache_identity(
            provider=stage_config.provider,
            model=stage_config.model,
            prompt=template,
            output_model=output_model,
            settings=settings,
            input_artifact_ids=input_artifact_ids,
            rendered_prompt=rendered,
        )
        return identity, cache_key(identity), template, rendered

    def parallel_map(self, fn: Callable[[A], B], items: Iterable[A]) -> list[B]:
        return parallel_map(fn, items, self.config.max_parallel_calls)

    def _cache_entry(
        self, key: str, identity: dict, prompt: Prompt, done: Completion, latency_ms: float
    ) -> dict[str, Any]:
        return {
            "format": CACHE_FORMAT,
            "key": key,
            "identity": identity,
            "prompt_sha256": prompt.sha256,
            "resolved_model": done.resolved_model,
            "output": done.output.model_dump(mode="json"),
            "input_tokens": done.input_tokens,
            "output_tokens": done.output_tokens,
            "cost_usd": self._cost(identity["model"], done.input_tokens, done.output_tokens),
            "latency_ms": latency_ms,
            "recorded_at": _now(),
        }

    def _cost(self, model: str, input_tokens: int, output_tokens: int) -> float | None:
        price = self.config.prices.get(model)
        if price is None or price.input_per_mtok is None or price.output_per_mtok is None:
            return None  # unknown, never estimated
        return (input_tokens * price.input_per_mtok + output_tokens * price.output_per_mtok) / 1e6

    def _log(
        self,
        stage: Stage,
        identity: dict,
        key: str,
        entry: dict | None,
        source: Source,
        latency_ms: float,
        error: Exception | None = None,
    ) -> dict[str, Any]:
        """Append one call-log record. A failed call (a live call that raised, or a replay_only
        cache miss) has no entry: its record carries the error, with model, tokens and cost
        unknown. A cached answer that no longer validates is logged with its entry and error."""
        replayed = source == "replayed"
        origin = None if entry is None else entry.get("origin", UNRECORDED)
        entry = entry or {
            "resolved_model": None,
            "input_tokens": None,
            "output_tokens": None,
            "cost_usd": None,
            "latency_ms": None,
        }
        record: dict[str, Any] = {
            "at": _now(),
            "stage": stage,
            "source": source,
            "origin": origin,
            "cache_key": key,
            "provider": identity["provider"],
            "requested_model": identity["model"],
            "resolved_model": entry["resolved_model"],
            "prompt_name": identity["prompt"]["name"],
            "prompt_version": identity["prompt"]["version"],
            "output_model": identity["output"]["name"],
            "output_version": identity["output"]["version"],
            "settings": identity["settings"],
            "input_artifact_ids": identity["input_artifact_ids"],
            "input_tokens": entry["input_tokens"],
            "output_tokens": entry["output_tokens"],
            "cost_usd": 0 if replayed else entry["cost_usd"],
            "latency_ms": latency_ms,
        }
        if replayed:
            record["original_cost_usd"] = entry["cost_usd"]
            record["original_latency_ms"] = entry["latency_ms"]
        if error is not None:
            record["error"] = f"{type(error).__name__}: {error}"
        self.workspace.append_llm_call(self.migration_id, record)
        seconds = f"{latency_ms / 1000:.1f} s"
        progress.event(
            "llm_call",
            f"{stage} {identity['prompt']['name']}: {source} ({seconds})"
            + (f", failed: {record['error']}" if error is not None else ""),
            stage=stage,
            level="error" if error is not None else "info",
            source=source,
            latency_ms=round(latency_ms),
        )
        return record


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
