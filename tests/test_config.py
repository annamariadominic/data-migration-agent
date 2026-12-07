from pathlib import Path

import pytest

from dma.config import load_config

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.unit
def test_committed_dma_yaml_loads_with_the_plan_defaults():
    settings = load_config(REPO_ROOT / "dma.yaml", env_file=None)
    cfg = settings.config

    assert cfg.table_format == "delta"
    assert cfg.review_mode == "assisted"
    assert cfg.cache_mode == "prefer_cache"
    assert cfg.max_parallel_calls == 4
    assert cfg.sampling.design_sample_size == 2000
    assert cfg.sampling.seed == 42
    assert cfg.llm["L2"].provider == "anthropic"
    assert cfg.llm["L2"].model == "claude-sonnet-5-5"
    assert cfg.llm["L5"].provider == "openai"
    assert cfg.llm["L5"].model == "gpt-6.2-sol"
    assert cfg.scoring.provisional_accept_min_score == 75


def _write_config(tmp_path: Path, extra: str = "", table_format: str = "delta") -> Path:
    base = (
        (REPO_ROOT / "dma.yaml")
        .read_text()
        .replace("table_format: delta", f"table_format: {table_format}")
    )
    path = tmp_path / "dma.yaml"
    path.write_text(base + extra)
    return path


@pytest.mark.unit
def test_relative_paths_resolve_against_the_config_folder(tmp_path):
    cfg = load_config(_write_config(tmp_path), env_file=None).config

    assert cfg.workspace == tmp_path.resolve() / "workspace"
    assert cfg.data_dir == tmp_path.resolve() / "data"


@pytest.mark.unit
@pytest.mark.parametrize(
    "key", ["anthropic_api_key", "OPENAI_APIKEY", "auth_token", "db_password", "client_secret"]
)
def test_a_secret_in_dma_yaml_is_refused(tmp_path, key):
    path = _write_config(tmp_path, extra=f"\n{key}: sk-123\n")

    with pytest.raises(ValueError, match="put secrets in .env"):
        load_config(path, env_file=None)


@pytest.mark.unit
@pytest.mark.parametrize("key", ["key_columns", "primary_key", "max_tokens", "auth_mode"])
def test_ordinary_settings_are_not_mistaken_for_secrets(tmp_path, key):
    path = _write_config(tmp_path, extra=f"\n{key}: 1\n")

    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        load_config(path, env_file=None)


@pytest.mark.unit
def test_an_unknown_setting_is_refused(tmp_path):
    with pytest.raises(ValueError, match="review_modes"):
        load_config(_write_config(tmp_path, extra="\nreview_modes: strict\n"), env_file=None)


@pytest.mark.unit
def test_table_format_must_be_delta_or_parquet(tmp_path):
    assert (
        load_config(_write_config(tmp_path, table_format="parquet"), None).config.table_format
        == "parquet"
    )
    with pytest.raises(ValueError, match="table_format"):
        load_config(_write_config(tmp_path, table_format="csv"), env_file=None)


@pytest.mark.unit
def test_secrets_come_from_the_env_file(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    env = tmp_path / ".env"
    env.write_text("ANTHROPIC_API_KEY=sk-ant-test\nOPENAI_API_KEY=\n")

    secrets = load_config(_write_config(tmp_path), env_file=env).secrets

    assert secrets.anthropic_api_key is not None
    assert secrets.anthropic_api_key.get_secret_value() == "sk-ant-test"
    assert secrets.openai_api_key is None
    assert "sk-ant-test" not in repr(secrets)
