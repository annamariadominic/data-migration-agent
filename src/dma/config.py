"""Load `dma.yaml` (all settings) and `.env` (secrets only).

Relative paths in `dma.yaml` are resolved against the folder holding it. A secret-looking
key in `dma.yaml` is refused: API keys live only in `.env`.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, Self

import yaml
from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, SecretStr, model_validator

from dma.runtime.io import TableFormat

Stage = Literal["L1", "L2", "L3", "L4", "L5"]

# Deliberately narrow, so ordinary settings such as `key_columns` or `max_tokens` pass.
_SECRET_SUBSTRINGS = ("api_key", "apikey", "secret", "password", "private_key")
_SECRET_SEGMENTS = ("token",)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class StageLLM(_Strict):
    provider: Literal["anthropic", "openai"]
    model: str
    temperature: float | None = None
    max_tokens: int | None = None


class Price(_Strict):
    """USD per million tokens; None means not filled in, so cost is unknown."""

    input_per_mtok: float | None = None
    output_per_mtok: float | None = None


class Sampling(_Strict):
    design_sample_size: PositiveInt = 2000
    seed: int = 42
    top_k: PositiveInt = 5


Share = Annotated[float, Field(ge=0, le=1)]
Points = Annotated[int, Field(ge=0, le=100)]


class _Levels(_Strict):
    @model_validator(mode="after")
    def _best_first(self) -> Self:
        values = list(self.model_dump().values())
        if values != sorted(values, reverse=True):
            raise ValueError(f"{type(self).__name__}: points must not rise as evidence weakens")
        return self


class VerifierPoints(_Levels):
    agree: Points
    uncertain: Points
    disagree: Points


class SignaturePoints(_Levels):
    consistent: Points
    partly: Points
    contradicts: Points


class CompetitorPoints(_Levels):
    none: Points
    one: Points
    several: Points


class ProposerPoints(_Levels):
    high: Points
    medium: Points
    low: Points


class TransformPoints(_Levels):
    strong: Points
    partial: Points
    poor: Points


class SignalPoints(_Strict):
    verifier: VerifierPoints
    signature: SignaturePoints
    competitors: CompetitorPoints
    proposer: ProposerPoints
    transform: TransformPoints

    @model_validator(mode="after")
    def _at_most_100(self) -> Self:
        best = sum(next(iter(levels.model_dump().values())) for levels in self.__dict__.values())
        if best > 100:
            raise ValueError(f"the best level of every signal sums to {best}, above 100")
        return self


class Scoring(_Strict):
    """Starting priors (ADR-0018), to be checked against labelled results."""

    points: SignalPoints
    provisional_accept_min_score: Points
    signature_min_outputs: PositiveInt
    signature_consistent_min: Share
    signature_contradicts_below: Share
    competitor_cap: PositiveInt
    """Not assessed when more candidates than this are value-consistent."""
    competitor_search_max: PositiveInt = 300
    """Not assessed when the search space holds more candidates than this to run."""
    cardinality_low_top_values: PositiveInt = 50
    cardinality_low_top_share: Share = 0.1
    """`low` cardinality: the share of outputs covered by the most frequent values, at most
    `cardinality_low_top_values` of them and at most this share of the outputs."""
    cardinality_high_distinct_share: Share = 0.5
    """`high` cardinality: distinct outputs over outputs, scored relative to this share."""
    transform_strong_min: Share
    transform_partial_min: Share
    lossy_nulls_introduced_max: Share
    impact_key: PositiveInt = 3
    impact_critical: PositiveInt = 2
    impact_other: PositiveInt = 1
    """Review priority, for all three impact fields: (100 - score) x impact; keys and
    relationships, then business-critical fields, then the rest."""
    refinement_max_failed_share: Share = 0.1
    representation_issue_min: Share = 0.02
    """Representation (ADR-0025): more than this share of a string column's outputs still
    quoted, or still the text None or null, is an issue."""
    representation_encoded_min: Share = 0.95
    """Representation: at least this share of boolean literals (or, for a measure or flag,
    numbers without leading zeros) in a string column is an issue for the design."""
    """A refinement is suggested only when at most this share of non-null inputs failed."""
    l5_pairs_per_mapping: int
    l5_max_failure_pairs: int
    l5_max_edge_pairs: int

    def fingerprint(self) -> str:
        """SHA-256 of the policy's canonical JSON: which scoring a spec's evidence used."""
        canonical = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @model_validator(mode="after")
    def _thresholds_in_order(self) -> Self:
        if self.signature_contradicts_below > self.signature_consistent_min:
            raise ValueError("signature_contradicts_below must not exceed signature_consistent_min")
        if self.transform_partial_min > self.transform_strong_min:
            raise ValueError("transform_partial_min must not exceed transform_strong_min")
        if not self.impact_key >= self.impact_critical >= self.impact_other:
            raise ValueError("impact weights must not rise from keys to critical to other columns")
        return self

    @model_validator(mode="after")
    def _pair_budget(self) -> Self:
        if self.l5_pairs_per_mapping < 1:
            raise ValueError("l5_pairs_per_mapping must be at least 1")
        if self.l5_max_failure_pairs < 0 or self.l5_max_edge_pairs < 0:
            raise ValueError("l5_max_failure_pairs and l5_max_edge_pairs cannot be negative")
        if self.l5_max_failure_pairs + self.l5_max_edge_pairs > self.l5_pairs_per_mapping:
            raise ValueError(
                "l5_max_failure_pairs + l5_max_edge_pairs must not exceed l5_pairs_per_mapping"
            )
        return self


class DesignChecks(_Strict):
    """Design data-check thresholds (ADR-0020); starting priors."""

    pk_unique_min_with_dedup: float
    fk_containment_min: float
    type_contradiction_max: float
    pre_transform_failure_max: float = 0.01
    """Records whose array the explode pre-transform cannot read: their elements never become
    rows. At most this share of the records holding a value there."""
    encoded_scalar_min: float = 0.95
    """`representation_fit`: the share of a string path's values spelled as boolean or numeric
    literals (with bare null literals) from which a typed column is expected (ADR-0025)."""
    representation_min_values: int = 10
    """`representation_fit`: fewer values in the profile sample and the check is not
    assessed."""


class Config(_Strict):
    workspace: Path
    data_dir: Path
    dev_spec: Path = Path("examples/specs/business_dev.json")
    eval_suite: Path | None = None
    """The frozen reference suite `dma eval run` scores against."""
    eval_results: Path = Path("eval/results")
    """Count-only evaluation results, committed; failing examples go to the data dir."""
    table_format: TableFormat = "delta"
    review_mode: Literal["assisted", "strict"] = "assisted"
    cache_mode: Literal["live", "prefer_cache", "replay_only"] = "prefer_cache"
    max_parallel_calls: int = 4
    llm: dict[Stage, StageLLM]
    prices: dict[str, Price] = {}
    sampling: Sampling = Sampling()
    scoring: Scoring
    design_checks: DesignChecks


class Secrets(_Strict):
    anthropic_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None


@dataclass(frozen=True)
class Settings:
    config: Config
    secrets: Secrets
    # Where they were read from, so a detached job's process can load the same settings.
    config_path: Path | None = None
    env_file: Path | None = None


def load_config(path: Path | str = "dma.yaml", env_file: Path | str | None = ".env") -> Settings:
    """Read settings from `path` and secrets from `env_file` (then the process environment).

    `env_file=None` skips the file and reads secrets from the environment only.
    """
    path = Path(path)
    raw = yaml.safe_load(path.read_text()) or {}
    _refuse_secrets(raw, where=str(path))
    config = Config.model_validate(raw)
    base = path.resolve().parent
    config = config.model_copy(
        update={
            "workspace": base / config.workspace,
            "data_dir": base / config.data_dir,
            "dev_spec": base / config.dev_spec,
            "eval_results": base / config.eval_results,
            "eval_suite": base / config.eval_suite if config.eval_suite else None,
        }
    )
    return Settings(
        config=config,
        secrets=_load_secrets(env_file),
        config_path=path.resolve(),
        env_file=Path(env_file).resolve() if env_file is not None else None,
    )


def _refuse_secrets(node: Any, where: str, trail: str = "") -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            name = f"{trail}.{key}" if trail else str(key)
            if _looks_secret(str(key)):
                raise ValueError(f"{where}: '{name}' looks like a secret; put secrets in .env")
            _refuse_secrets(value, where, name)


def _looks_secret(key: str) -> bool:
    lowered = key.lower().replace("-", "_")
    segments = lowered.split("_")
    return any(s in lowered for s in _SECRET_SUBSTRINGS) or any(
        s in segments for s in _SECRET_SEGMENTS
    )


def _load_secrets(env_file: Path | str | None) -> Secrets:
    values: dict[str, str | None] = {}
    if env_file is not None and Path(env_file).exists():
        values.update(dotenv_values(env_file))
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        if os.environ.get(name):
            values[name] = os.environ[name]
    return Secrets.model_validate(
        {
            "anthropic_api_key": values.get("ANTHROPIC_API_KEY") or None,
            "openai_api_key": values.get("OPENAI_API_KEY") or None,
        }
    )
