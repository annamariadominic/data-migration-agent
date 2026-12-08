"""Live smoke tests of native structured outputs (M0). Real API calls; run with `make live`.

Each test skips when its key is missing from .env. If OpenAI structured output fails on the
configured L5 model, the plan's fallback is Claude Sonnet 5.5 for L5: note that in the
limitations log.
"""

from pathlib import Path

import pytest
from pydantic import BaseModel

from dma.config import load_config

REPO_ROOT = Path(__file__).resolve().parents[1]
PROMPT = "Return the capital of France and its country code (ISO 3166-1 alpha-2)."


class Capital(BaseModel):
    city: str
    country_code: str


@pytest.fixture(scope="module")
def settings():
    return load_config(REPO_ROOT / "dma.yaml", env_file=REPO_ROOT / ".env")


@pytest.mark.live_llm
def test_anthropic_messages_parse_returns_the_pydantic_model(settings):
    key = settings.secrets.anthropic_api_key
    if key is None:
        pytest.skip("ANTHROPIC_API_KEY not set")
    import anthropic

    stage = settings.config.llm["L1"]
    client = anthropic.Anthropic(api_key=key.get_secret_value())
    message = client.messages.parse(
        model=stage.model,
        max_tokens=256,
        messages=[{"role": "user", "content": PROMPT}],
        output_format=Capital,
    )

    print(f"anthropic requested={stage.model} resolved={message.model}")
    assert isinstance(message.parsed_output, Capital)
    assert message.parsed_output.country_code.upper() == "FR"


@pytest.mark.live_llm
def test_openai_responses_parse_returns_the_pydantic_model(settings):
    key = settings.secrets.openai_api_key
    if key is None:
        pytest.skip("OPENAI_API_KEY not set")
    import openai

    stage = settings.config.llm["L5"]
    client = openai.OpenAI(api_key=key.get_secret_value())
    response = client.responses.parse(
        model=stage.model, input=PROMPT, text_format=Capital, max_output_tokens=256
    )

    print(f"openai requested={stage.model} resolved={response.model}")
    assert isinstance(response.output_parsed, Capital)
    assert response.output_parsed.country_code.upper() == "FR"
