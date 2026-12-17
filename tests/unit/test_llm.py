"""Offline unit tests for fscout.llm."""

from __future__ import annotations

import asyncio
import builtins
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast

import httpx
import openai
import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from fscout.config import LLMConfig
from fscout.llm import (
    DEFAULT_DEEPSEEK_BASE_URL,
    AnthropicLLMClient,
    GoogleLLMClient,
    LLMClient,
    OpenAILLMClient,
    TruncationError,
    create_llm_client,
    parse_json_model,
)
from fscout.logging_config import configure


class _FacultySample(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    english_full_name: str = Field(alias="English Full Name")
    email: str = ""
    rank: int = 0


class _FakeCompletions:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        result = self._handler(kwargs)
        if asyncio.iscoroutine(result):
            return await result
        return result


class _FakeOpenAIClient:
    def __init__(self, handler: Any) -> None:
        self.completions = _FakeCompletions(handler)
        self.chat = SimpleNamespace(completions=self.completions)


def _openai_response(
    content: str | None = None,
    *,
    finish_reason: str = "stop",
    prompt_tokens: int = 12,
    completion_tokens: int = 8,
    parsed: Any = None,
) -> Any:
    message = SimpleNamespace(content=content, parsed=parsed)
    choice = SimpleNamespace(finish_reason=finish_reason, message=message)
    usage = SimpleNamespace(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
    return SimpleNamespace(choices=[choice], usage=usage)


def test_create_llm_client_routing_and_deepseek_default_base_url() -> None:
    openai_client = create_llm_client(LLMConfig(provider="openai", api_key="sk-test"))
    assert isinstance(openai_client, OpenAILLMClient)
    assert isinstance(openai_client, LLMClient)

    compat_client = create_llm_client(
        LLMConfig(provider="openai_compatible", base_url="http://localhost:11434/v1", api_key="")
    )
    assert isinstance(compat_client, OpenAILLMClient)

    ds_client = create_llm_client(LLMConfig(provider="deepseek", api_key="sk-ds"))
    assert isinstance(ds_client, OpenAILLMClient)
    assert ds_client.base_url == DEFAULT_DEEPSEEK_BASE_URL

    ds_custom = create_llm_client(
        LLMConfig(provider="deepseek", api_key="sk-ds", base_url="https://custom.deepseek.example/v1")
    )
    assert isinstance(ds_custom, OpenAILLMClient)
    assert ds_custom.base_url == "https://custom.deepseek.example/v1"

    azure_client = create_llm_client(
        LLMConfig(
            provider="azure",
            api_key="az-key",
            azure_endpoint="https://my-resource.openai.azure.com",
            api_version="2024-06-01",
        )
    )
    assert isinstance(azure_client, OpenAILLMClient)

    with pytest.raises(ValueError, match="azure_endpoint"):
        OpenAILLMClient(LLMConfig(provider="azure", api_key="az-key"))

    with pytest.raises(ValueError, match="Unsupported LLM provider"):
        create_llm_client(LLMConfig.model_construct(provider="unknown"))


def test_parse_json_model_handles_fences_think_blocks_and_prose() -> None:
    fenced = '```json\n{"English Full Name": "Alice Smith", "email": "alice@mit.edu", "rank": 1}\n```'
    parsed = parse_json_model(fenced, _FacultySample)
    assert parsed.english_full_name == "Alice Smith"
    assert parsed.email == "alice@mit.edu"
    assert parsed.rank == 1

    reasoning = (
        '<think>Scratchpad {"English Full Name": "WRONG"} ignore this</think>\n'
        "Here is the extracted JSON payload (note: {braces} in prose):\n"
        '```json\n{"English Full Name": "Bob Chen", "email": "bob@hku.hk"}\n```\n'
        "Done!"
    )
    parsed2 = parse_json_model(reasoning, _FacultySample)
    assert parsed2.english_full_name == "Bob Chen"
    assert parsed2.email == "bob@hku.hk"

    with pytest.raises(ValueError, match="empty response"):
        parse_json_model("   ", _FacultySample)

    with pytest.raises(ValidationError):
        parse_json_model('{"wrong_field": 123}', _FacultySample)


async def test_openai_client_complete_json_text_and_usage(tmp_path: Path) -> None:
    configure(debug=True, logs_dir=tmp_path)
    try:
        fake = _FakeOpenAIClient(
            lambda kw: (
                _openai_response(
                    '{"English Full Name": "Dr. Jane Doe", "email": "jane@ox.ac.uk"}',
                    prompt_tokens=20,
                    completion_tokens=10,
                )
                if "response_format" in kw
                else _openai_response("Plain text answer", prompt_tokens=5, completion_tokens=3)
            )
        )
        client = OpenAILLMClient(LLMConfig(provider="openai", model="gpt-4o-mini"), client=fake)

        model_out = await client.complete_json("Extract Jane", _FacultySample, system="Be concise.")
        assert model_out.english_full_name == "Dr. Jane Doe"
        assert model_out.email == "jane@ox.ac.uk"
        assert fake.completions.calls[0]["response_format"] == {"type": "json_object"}
        assert "English Full Name" in fake.completions.calls[0]["messages"][0]["content"]

        text_out = await client.complete_text("Say hi", system="Friendly")
        assert text_out == "Plain text answer"

        usage = client.token_usage
        assert usage == {"prompt_tokens": 25, "completion_tokens": 13, "requests": 2}
        usage["requests"] = 999
        assert client.token_usage["requests"] == 2

        llm_logs = list(tmp_path.glob("llm_*.log"))
        assert len(llm_logs) == 1
        log_text = llm_logs[0].read_text(encoding="utf-8")
        assert "Extract Jane" in log_text
        assert "Dr. Jane Doe" in log_text
    finally:
        configure(debug=False)


async def test_openai_client_response_format_fallback_and_parsed_shortcut() -> None:
    attempt = 0

    def handler(kw: dict[str, Any]) -> Any:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            req = httpx.Request("POST", "https://local.llm/v1/chat/completions")
            resp = httpx.Response(400, request=req)
            raise openai.BadRequestError(
                "response_format is not supported by this model",
                response=cast(Any, resp),
                body=None,
            )
        return _openai_response('{"English Full Name": "Local User", "email": "local@edu"}')

    fake = _FakeOpenAIClient(handler)
    client = OpenAILLMClient(LLMConfig(provider="openai_compatible", max_retries=0), client=fake)
    out = await client.complete_json("Extract", _FacultySample)
    assert out.english_full_name == "Local User"
    assert "response_format" in fake.completions.calls[0]
    assert "response_format" not in fake.completions.calls[1]

    pre_parsed = _FacultySample.model_validate({"English Full Name": "Pre Parsed", "email": "p@edu"})
    fake_parsed = _FakeOpenAIClient(lambda _kw: _openai_response("", parsed=pre_parsed))
    client2 = OpenAILLMClient(LLMConfig(provider="openai"), client=fake_parsed)
    out2 = await client2.complete_json("Extract", _FacultySample)
    assert out2.english_full_name == "Pre Parsed"


async def test_openai_client_truncation_raises_without_retry() -> None:
    fake = _FakeOpenAIClient(
        lambda _kw: _openai_response('{"English Full Name": "Trunc', finish_reason="length")
    )
    client = OpenAILLMClient(LLMConfig(provider="openai", max_retries=3), client=fake)

    with pytest.raises(TruncationError, match="truncated"):
        await client.complete_json("Extract", _FacultySample)
    assert len(fake.completions.calls) == 1

    with pytest.raises(TruncationError, match="truncated"):
        await client.complete_text("Long text")
    assert len(fake.completions.calls) == 2


async def test_openai_client_retries_429_with_retry_after_and_5xx_and_timeout() -> None:
    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    attempt = 0

    async def handler(_kw: dict[str, Any]) -> Any:
        nonlocal attempt
        attempt += 1
        req = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
        if attempt == 1:
            resp = httpx.Response(429, headers={"Retry-After": "2.5"}, request=req)
            raise openai.RateLimitError("Rate limited", response=cast(Any, resp), body=None)
        if attempt == 2:
            resp = httpx.Response(503, request=req)
            raise openai.InternalServerError("Server unavailable", response=cast(Any, resp), body=None)
        return _openai_response('{"English Full Name": "Recovered", "email": "ok@mit.edu"}')

    fake = _FakeOpenAIClient(handler)
    client = OpenAILLMClient(
        LLMConfig(provider="openai", max_retries=3, request_timeout=5.0),
        client=fake,
        sleep=fake_sleep,
    )
    result = await client.complete_json("Extract", _FacultySample)
    assert result.english_full_name == "Recovered"
    assert len(fake.completions.calls) == 3
    assert sleep_calls[0] == pytest.approx(2.5)
    assert sleep_calls[1] >= 1.0

    # Non-transient 401 should NOT retry
    def auth_fail(_kw: dict[str, Any]) -> Any:
        req = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
        resp = httpx.Response(401, request=req)
        raise openai.AuthenticationError("Invalid API key", response=cast(Any, resp), body=None)

    fake_auth = _FakeOpenAIClient(auth_fail)
    auth_client = OpenAILLMClient(
        LLMConfig(provider="openai", max_retries=3),
        client=fake_auth,
        sleep=fake_sleep,
    )
    with pytest.raises(openai.AuthenticationError):
        await auth_client.complete_text("hi")
    assert len(fake_auth.completions.calls) == 1

    # Timeout enforcement
    async def slow_handler(_kw: dict[str, Any]) -> Any:
        await asyncio.sleep(0.2)
        return _openai_response("late")

    fake_slow = _FakeOpenAIClient(slow_handler)
    slow_client = OpenAILLMClient(
        LLMConfig(provider="openai", max_retries=1, request_timeout=0.02),
        client=fake_slow,
        sleep=fake_sleep,
    )
    with pytest.raises(TimeoutError):
        await slow_client.complete_text("hi")
    assert len(fake_slow.completions.calls) == 2


async def test_anthropic_client_lazy_import_and_behavior(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = builtins.__import__

    def block_anthropic(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "anthropic" or name.startswith("anthropic."):
            raise ImportError("No module named 'anthropic'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", block_anthropic)
    with pytest.raises(ImportError, match="faculty-scout\\[anthropic\\]"):
        AnthropicLLMClient(LLMConfig(provider="anthropic", model="claude-3-5-sonnet-latest", api_key="k"))
    monkeypatch.setattr(builtins, "__import__", real_import)

    # Test injected fake Anthropic client
    sleep_calls: list[float] = []

    async def fake_sleep(s: float) -> None:
        sleep_calls.append(s)

    attempts = 0

    class _RateLimitError(Exception):
        def __init__(self) -> None:
            self.status_code = 429
            self.response = SimpleNamespace(headers={"Retry-After": "1.2"})

    async def create_msg(**kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _RateLimitError()
        if kwargs["messages"][0]["content"] == "truncate":
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text="partial")],
                stop_reason="max_tokens",
                usage=SimpleNamespace(input_tokens=4, output_tokens=10),
            )
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text='```json\n{"English Full Name": "Ada Lovelace"}\n```')],
            stop_reason="end_turn",
            usage=SimpleNamespace(input_tokens=15, output_tokens=7),
        )

    fake_anthropic = SimpleNamespace(messages=SimpleNamespace(create=create_msg))
    client = AnthropicLLMClient(
        LLMConfig(provider="anthropic", model="claude-3-5-sonnet-latest", max_retries=2),
        client=fake_anthropic,
        sleep=fake_sleep,
    )
    res = await client.complete_json("Extract Ada", _FacultySample)
    assert res.english_full_name == "Ada Lovelace"
    assert sleep_calls == [pytest.approx(1.2)]
    assert client.token_usage == {"prompt_tokens": 15, "completion_tokens": 7, "requests": 1}

    with pytest.raises(TruncationError):
        await client.complete_text("truncate")

    # Test lazy-import wiring via sys.modules
    fake_mod = ModuleType("anthropic")
    fake_mod.AsyncAnthropic = lambda **kw: SimpleNamespace(init_kwargs=kw)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "anthropic", fake_mod)
    constructed = create_llm_client(LLMConfig(provider="anthropic", model="claude", api_key="ant-key"))
    assert isinstance(constructed, AnthropicLLMClient)
    assert constructed._client.init_kwargs["api_key"] == "ant-key"


async def test_google_client_lazy_import_and_behavior(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = builtins.__import__

    def block_google(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "google" or name.startswith("google."):
            raise ImportError("No module named 'google.genai'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", block_google)
    with pytest.raises(ImportError, match="faculty-scout\\[google\\]"):
        GoogleLLMClient(LLMConfig(provider="google", model="gemini-2.5-flash", api_key="g-key"))
    monkeypatch.setattr(builtins, "__import__", real_import)

    sleep_calls: list[float] = []

    async def fake_sleep(s: float) -> None:
        sleep_calls.append(s)

    attempts = 0

    class _ServerError(Exception):
        status_code = 503

    async def generate_content(**kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _ServerError("overloaded")
        if kwargs["contents"] == "truncate":
            return SimpleNamespace(
                text="{partial",
                candidates=[SimpleNamespace(finish_reason="MAX_TOKENS")],
                usage_metadata=SimpleNamespace(prompt_token_count=9, candidates_token_count=9),
            )
        return SimpleNamespace(
            text='{"English Full Name": "Alan Turing", "email": "alan@cam.ac.uk"}',
            candidates=[SimpleNamespace(finish_reason="STOP")],
            usage_metadata=SimpleNamespace(prompt_token_count=11, candidates_token_count=6),
        )

    fake_genai_client = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    )
    client = GoogleLLMClient(
        LLMConfig(provider="google", model="gemini-2.5-flash", max_retries=2),
        client=fake_genai_client,
        sleep=fake_sleep,
    )
    res = await client.complete_json("Extract Alan", _FacultySample)
    assert res.english_full_name == "Alan Turing"
    assert res.email == "alan@cam.ac.uk"
    assert len(sleep_calls) == 1
    assert client.token_usage == {"prompt_tokens": 11, "completion_tokens": 6, "requests": 1}

    with pytest.raises(TruncationError):
        await client.complete_text("truncate")

    # Test lazy-import wiring via sys.modules
    fake_genai_pkg = ModuleType("google.genai")
    fake_genai_pkg.Client = lambda **kw: SimpleNamespace(init_kwargs=kw)  # type: ignore[attr-defined]
    fake_google_pkg = ModuleType("google")
    fake_google_pkg.genai = fake_genai_pkg  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "google", fake_google_pkg)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai_pkg)

    constructed = create_llm_client(LLMConfig(provider="google", model="gemini-2.5-flash", api_key="gem-key"))
    assert isinstance(constructed, GoogleLLMClient)
    assert constructed._client.init_kwargs["api_key"] == "gem-key"


async def test_openai_refusal_and_http_date_retry_after() -> None:
    from datetime import UTC, datetime, timedelta
    from email.utils import format_datetime

    future_header = format_datetime(datetime.now(UTC) + timedelta(seconds=5))
    sleep_calls: list[float] = []

    async def fake_sleep(s: float) -> None:
        sleep_calls.append(s)

    attempts = 0

    def handler(_kw: dict[str, Any]) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            req = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
            resp = httpx.Response(429, headers={"Retry-After": future_header}, request=req)
            raise openai.RateLimitError("Rate limited", response=cast(Any, resp), body=None)
        msg = SimpleNamespace(content="", parsed=None, refusal="Safety policy refusal")
        return SimpleNamespace(
            choices=[SimpleNamespace(finish_reason="stop", message=msg)],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=0),
        )

    fake = _FakeOpenAIClient(handler)
    client = OpenAILLMClient(LLMConfig(provider="openai", max_retries=1), client=fake, sleep=fake_sleep)
    with pytest.raises(ValueError, match="Safety policy refusal"):
        await client.complete_json("Extract", _FacultySample)
    assert len(sleep_calls) == 1
    assert 2.0 <= sleep_calls[0] <= 6.0

