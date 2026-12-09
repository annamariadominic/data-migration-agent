"""Provider adapters: native structured outputs, the Anthropic forced-tool fallback, and
transport retries kept apart from output validation. The SDK clients are stubs."""

from types import SimpleNamespace

import anthropic
import httpx2 as httpx
import openai
import pytest
from pydantic import ValidationError

from dma.llm import LLMOutput, LLMOutputInvalid
from dma.llm.adapters import AnthropicTransport, OpenAITransport, Request


class Capital(LLMOutput):
    schema_version = 1
    city: str


REQUEST = Request(
    model="m", prompt="Capital?", output_model=Capital, temperature=None, max_tokens=50
)
_HTTP = httpx.Request("POST", "https://example.invalid")


def _status_error(cls, code):
    return cls("boom", response=httpx.Response(code, request=_HTTP), body=None)


def _anthropic_message(*, parsed=None, tool_input=None, model="m-2026"):
    content = []
    if tool_input is not None:
        content.append(SimpleNamespace(type="tool_use", name="emit", input=tool_input))
    return SimpleNamespace(
        model=model,
        parsed_output=parsed,
        content=content,
        usage=SimpleNamespace(input_tokens=11, output_tokens=7),
    )


class StubAnthropic:
    """Answers `messages.parse` and `messages.create` from scripted outcomes."""

    def __init__(self, parse=(), create=()):
        self.parse_outcomes, self.create_outcomes = list(parse), list(create)
        self.parse_calls, self.create_calls = [], []
        self.messages = SimpleNamespace(parse=self._parse, create=self._create)

    @staticmethod
    def _next(outcomes):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def _parse(self, **kwargs):
        self.parse_calls.append(kwargs)
        return self._next(self.parse_outcomes)

    def _create(self, **kwargs):
        self.create_calls.append(kwargs)
        return self._next(self.create_outcomes)


def no_sleep(_):
    pass


@pytest.mark.unit
def test_anthropic_uses_messages_parse_with_the_output_model():
    sdk = StubAnthropic(parse=[_anthropic_message(parsed=Capital(city="Paris"))])

    done = AnthropicTransport(sdk, sleep=no_sleep).parse(REQUEST)

    assert done.output == Capital(city="Paris")
    assert (done.resolved_model, done.input_tokens, done.output_tokens) == ("m-2026", 11, 7)
    (kwargs,) = sdk.parse_calls
    assert kwargs["output_format"] is Capital
    assert kwargs["max_tokens"] == 50
    assert kwargs["messages"] == [{"role": "user", "content": "Capital?"}]
    assert "temperature" not in kwargs  # None means the provider default


@pytest.mark.unit
def test_anthropic_falls_back_to_a_forced_tool_call_when_parse_is_refused():
    refused = _status_error(anthropic.BadRequestError, 400)
    sdk = StubAnthropic(
        parse=[refused],
        create=[_anthropic_message(tool_input={"city": "Paris"})] * 2,
    )
    transport = AnthropicTransport(sdk, sleep=no_sleep)

    first = transport.parse(REQUEST)
    second = transport.parse(REQUEST)

    assert first.output == second.output == Capital(city="Paris")
    assert len(sdk.parse_calls) == 1  # the model is remembered as needing the fallback
    kwargs = sdk.create_calls[0]
    (tool,) = kwargs["tools"]
    assert tool["input_schema"] == Capital.model_json_schema()
    assert kwargs["tool_choice"] == {"type": "tool", "name": tool["name"]}


@pytest.mark.unit
def test_a_fallback_answer_that_does_not_validate_is_an_invalid_output_not_a_retry():
    refused = _status_error(anthropic.BadRequestError, 400)
    sdk = StubAnthropic(parse=[refused], create=[_anthropic_message(tool_input={"town": "P"})])

    with pytest.raises(LLMOutputInvalid):
        AnthropicTransport(sdk, sleep=no_sleep).parse(REQUEST)
    assert len(sdk.create_calls) == 1


@pytest.mark.unit
def test_anthropic_retries_transient_errors_three_times_with_backoff():
    overloaded = _status_error(anthropic.InternalServerError, 529)
    dropped = anthropic.APIConnectionError(request=_HTTP)
    limited = _status_error(anthropic.RateLimitError, 429)
    ok = _anthropic_message(parsed=Capital(city="Paris"))
    sdk = StubAnthropic(parse=[overloaded, dropped, limited, ok])
    waits = []

    done = AnthropicTransport(sdk, sleep=waits.append).parse(REQUEST)

    assert done.output.city == "Paris"
    assert waits == [1.0, 2.0, 4.0]


@pytest.mark.unit
def test_a_transient_error_after_three_retries_is_raised():
    errors = [_status_error(anthropic.InternalServerError, 500) for _ in range(4)]
    sdk = StubAnthropic(parse=errors)

    with pytest.raises(anthropic.InternalServerError):
        AnthropicTransport(sdk, sleep=no_sleep).parse(REQUEST)
    assert len(sdk.parse_calls) == 4


@pytest.mark.unit
def test_a_non_transient_error_is_not_retried():
    sdk = StubAnthropic(parse=[_status_error(anthropic.AuthenticationError, 401)])

    with pytest.raises(anthropic.AuthenticationError):
        AnthropicTransport(sdk, sleep=no_sleep).parse(REQUEST)
    assert len(sdk.parse_calls) == 1


class StubOpenAI:
    def __init__(self, outcomes):
        self.outcomes, self.calls = list(outcomes), []
        self.responses = SimpleNamespace(parse=self._parse)

    def _parse(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _openai_response(parsed):
    return SimpleNamespace(
        model="gpt-dated",
        output_parsed=parsed,
        usage=SimpleNamespace(input_tokens=5, output_tokens=3),
    )


@pytest.mark.unit
def test_openai_uses_responses_parse_and_retries_transient_errors():
    timeout = openai.APITimeoutError(request=_HTTP)
    sdk = StubOpenAI([timeout, _openai_response(Capital(city="Rome"))])
    request = Request(model="g", prompt="Q", output_model=Capital, temperature=0.2, max_tokens=9)

    done = OpenAITransport(sdk, sleep=no_sleep).parse(request)

    assert done.output == Capital(city="Rome")
    assert (done.resolved_model, done.input_tokens, done.output_tokens) == ("gpt-dated", 5, 3)
    kwargs = sdk.calls[-1]
    assert kwargs == {
        "model": "g",
        "input": "Q",
        "text_format": Capital,
        "max_output_tokens": 9,
        "temperature": 0.2,
    }


@pytest.mark.unit
def test_an_openai_answer_with_no_parsed_output_is_invalid():
    sdk = StubOpenAI([_openai_response(None)])

    with pytest.raises(LLMOutputInvalid):
        OpenAITransport(sdk, sleep=no_sleep).parse(REQUEST)


@pytest.mark.unit
def test_a_bad_request_the_fallback_cannot_fix_raises_the_original_and_is_not_remembered():
    too_long = _status_error(anthropic.BadRequestError, 400)
    also = _status_error(anthropic.BadRequestError, 400)
    ok = _anthropic_message(parsed=Capital(city="Paris"))
    sdk = StubAnthropic(parse=[too_long, ok], create=[also])
    transport = AnthropicTransport(sdk, sleep=no_sleep)

    with pytest.raises(anthropic.BadRequestError) as raised:
        transport.parse(REQUEST)
    assert raised.value is too_long

    assert transport.parse(REQUEST).output.city == "Paris"  # native parse is still tried
    assert len(sdk.parse_calls) == 2


def _validation_error():
    try:
        Capital.model_validate({"town": "P"})
    except ValidationError as exc:
        return exc
    raise AssertionError("expected a ValidationError")


@pytest.mark.unit
def test_an_sdk_side_validation_failure_is_an_invalid_output_for_both_providers():
    anthropic_sdk = StubAnthropic(parse=[_validation_error()])
    openai_sdk = StubOpenAI([_validation_error()])

    with pytest.raises(LLMOutputInvalid):
        AnthropicTransport(anthropic_sdk, sleep=no_sleep).parse(REQUEST)
    with pytest.raises(LLMOutputInvalid):
        OpenAITransport(openai_sdk, sleep=no_sleep).parse(REQUEST)
    assert len(anthropic_sdk.parse_calls) == len(openai_sdk.calls) == 1  # not retried


@pytest.mark.unit
def test_an_openai_answer_cut_off_by_the_token_limit_is_an_invalid_output():
    sdk = StubOpenAI([openai.LengthFinishReasonError(completion=SimpleNamespace(usage=None))])

    with pytest.raises(LLMOutputInvalid, match="Length"):
        OpenAITransport(sdk, sleep=no_sleep).parse(REQUEST)


def test_a_provider_without_a_key_fails_with_an_llm_error_naming_the_variable():
    from dma.llm import MissingAPIKey, default_transports

    transports = default_transports(None, None)
    with pytest.raises(MissingAPIKey, match="ANTHROPIC_API_KEY"):
        transports["anthropic"].parse(REQUEST)


def _refusal(cls, message):
    return cls(message, response=httpx.Response(400, request=_HTTP), body=None)


@pytest.mark.unit
def test_openai_refusing_the_schema_is_schema_unsupported():
    from dma.llm import SchemaUnsupported

    refused = _refusal(openai.BadRequestError, "Invalid schema for response_format 'Answer'")
    with pytest.raises(SchemaUnsupported, match="openai: Invalid schema"):
        OpenAITransport(StubOpenAI([refused]), sleep=no_sleep).parse(REQUEST)
    other = _refusal(openai.BadRequestError, "prompt too long")
    with pytest.raises(openai.BadRequestError):
        OpenAITransport(StubOpenAI([other]), sleep=no_sleep).parse(REQUEST)


@pytest.mark.unit
def test_anthropic_refusing_the_schema_in_both_forms_is_schema_unsupported():
    from dma.llm import SchemaUnsupported

    sdk = StubAnthropic(
        parse=[_refusal(anthropic.BadRequestError, "output_format not supported")],
        create=[_refusal(anthropic.BadRequestError, "tools.0.input_schema: unsupported")],
    )
    with pytest.raises(SchemaUnsupported, match="anthropic: tools.0.input_schema"):
        AnthropicTransport(sdk, sleep=no_sleep).parse(REQUEST)
