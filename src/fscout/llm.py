"""Async LLM client abstraction, structured JSON parsing, retries, and usage tracking."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from email.utils import parsedate_to_datetime
from typing import Any, Protocol, TypeVar, runtime_checkable

import httpx
import openai
from openai import AsyncAzureOpenAI, AsyncOpenAI
from pydantic import BaseModel, ValidationError
from tenacity import AsyncRetrying, RetryCallState, retry_if_exception, stop_after_attempt, wait_exponential
from tenacity.wait import wait_base

from .config import LLMConfig
from .logging_config import get_llm_logger, get_logger

T = TypeVar("T", bound=BaseModel)

_log = get_logger("llm")

DEFAULT_DEEPSEEK_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_AZURE_API_VERSION = "2024-06-01"

_THINK_BLOCK_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_TRANSIENT_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})


class TruncationError(RuntimeError):
    """Raised when an LLM completion stops because it reached the token limit."""


@runtime_checkable
class LLMClient(Protocol):
    """Unified async interface for structured and text LLM completions."""

    async def complete_json(self, prompt: str, response_model: type[T], *, system: str = "") -> T:
        """Complete a prompt and parse the response into ``response_model``."""
        ...

    async def complete_text(self, prompt: str, *, system: str = "") -> str:
        """Complete a prompt and return raw response text."""
        ...

    @property
    def token_usage(self) -> dict[str, int]:
        """Return cumulative ``prompt_tokens``, ``completion_tokens``, and ``requests``."""
        ...


def _extract_retry_after(exc: BaseException | None) -> float | None:
    """Parse ``Retry-After`` seconds from an HTTP error response if present."""
    if exc is None:
        return None
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return None

    raw_val: str | None = None
    if hasattr(headers, "get"):
        raw_val = headers.get("retry-after") or headers.get("Retry-After")
    if not raw_val:
        return None

    text = str(raw_val).strip()
    try:
        return max(0.0, float(text))
    except ValueError:
        pass

    try:
        target_dt = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    if target_dt.tzinfo is None:
        target_dt = target_dt.replace(tzinfo=UTC)
    return max(0.0, (target_dt - now).total_seconds())


class _RetryAfterWait(wait_base):
    """Honor HTTP ``Retry-After`` headers when present, otherwise exponential backoff."""

    def __init__(self, base: float = 1.0, max_wait: float = 60.0) -> None:
        self._exp = wait_exponential(multiplier=base, min=base, max=max_wait)
        self._max_wait = max_wait

    def __call__(self, retry_state: RetryCallState) -> float:
        exc = retry_state.outcome.exception() if retry_state.outcome else None
        retry_after = _extract_retry_after(exc)
        if retry_after is not None:
            return min(max(0.0, retry_after), self._max_wait)
        return float(self._exp(retry_state))


def _is_transient_llm_error(exc: BaseException) -> bool:
    """Return True for transient network/rate-limit/5xx errors; never retry truncation or 4xx auth/bad-request."""
    if isinstance(exc, (TruncationError, ValueError, TypeError, ValidationError)):
        return False

    if isinstance(
        exc,
        (
            TimeoutError,
            ConnectionError,
            OSError,
            httpx.TimeoutException,
            httpx.TransportError,
            openai.APIConnectionError,
            openai.APITimeoutError,
            openai.RateLimitError,
            openai.InternalServerError,
        ),
    ):
        return True

    status_code = getattr(exc, "status_code", None)
    if status_code is None:
        status_code = getattr(exc, "code", None)
    if isinstance(status_code, int) and status_code in _TRANSIENT_STATUS_CODES:
        return True

    response = getattr(exc, "response", None)
    resp_status = getattr(response, "status_code", None)
    return isinstance(resp_status, int) and resp_status in _TRANSIENT_STATUS_CODES


def _build_json_system_prompt(system: str, response_model: type[BaseModel]) -> str:
    schema_json = json.dumps(response_model.model_json_schema(by_alias=True), ensure_ascii=False)
    instruction = (
        "Respond ONLY with a valid JSON object that strictly conforms to this JSON Schema. "
        "Do not wrap the JSON in markdown fences or include commentary outside the JSON object.\n"
        f"{schema_json}"
    )
    if system.strip():
        return f"{system.rstrip()}\n\n{instruction}"
    return instruction


def _strip_think_blocks(text: str) -> str:
    return _THINK_BLOCK_RE.sub("", text).strip()


def _iter_json_candidates(text: str) -> list[str]:
    """Yield candidate JSON strings from raw response text, fences, and balanced braces."""
    candidates: list[str] = []
    cleaned = _strip_think_blocks(text)
    if cleaned:
        candidates.append(cleaned)

    for match in _CODE_FENCE_RE.finditer(cleaned):
        fenced = match.group(1).strip()
        if fenced:
            candidates.append(fenced)

    decoder = json.JSONDecoder()
    for idx, ch in enumerate(cleaned):
        if ch not in "{[":
            continue
        try:
            _, end_idx = decoder.raw_decode(cleaned, idx)
        except json.JSONDecodeError:
            continue
        snippet = cleaned[idx:end_idx].strip()
        if snippet and snippet not in candidates:
            candidates.append(snippet)

    return candidates


def parse_json_model[T: BaseModel](raw_text: str, response_model: type[T]) -> T:
    """Parse ``raw_text`` into ``response_model`` with resilient markdown/reasoning fallback."""
    if not raw_text or not raw_text.strip():
        raise ValueError("LLM returned empty response when JSON was expected")

    candidates = _iter_json_candidates(raw_text)
    first_validation_error: ValidationError | None = None

    for candidate in candidates:
        try:
            return response_model.model_validate_json(candidate)
        except ValidationError as exc:
            if first_validation_error is None:
                first_validation_error = exc
        except ValueError:
            continue

    # Some models escape quotes weirdly or return Python-ish JSON; try json.loads -> model_validate
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        try:
            return response_model.model_validate(parsed)
        except ValidationError as exc:
            if first_validation_error is None:
                first_validation_error = exc

    if first_validation_error is not None:
        raise first_validation_error
    raise ValueError(f"Could not extract valid JSON for {response_model.__name__} from LLM output")


def _log_llm_interaction(
    *,
    provider: str,
    model: str,
    system: str,
    prompt: str,
    response_text: str,
    finish_reason: str | None,
    prompt_tokens: int,
    completion_tokens: int,
) -> None:
    llm_log = get_llm_logger()
    if not llm_log.isEnabledFor(logging.INFO):
        return
    llm_log.info(
        "[LLM] provider=%s model=%s finish_reason=%s tokens=(%d in, %d out)\n"
        "--- SYSTEM ---\n%s\n--- PROMPT ---\n%s\n--- RESPONSE ---\n%s\n",
        provider,
        model,
        finish_reason or "",
        prompt_tokens,
        completion_tokens,
        system,
        prompt,
        response_text,
    )


async def _sleep_via_asyncio(seconds: float) -> None:
    await asyncio.sleep(seconds)


class _BaseLLMClient:
    """Shared token accounting, timeout, and tenacity retry helper for concrete clients."""

    def __init__(
        self,
        config: LLMConfig,
        *,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._config = config
        self._prompt_tokens = 0
        self._completion_tokens = 0
        self._requests = 0
        self._sleep = sleep or _sleep_via_asyncio

    @property
    def token_usage(self) -> dict[str, int]:
        return {
            "prompt_tokens": self._prompt_tokens,
            "completion_tokens": self._completion_tokens,
            "requests": self._requests,
        }

    def _record_usage(self, prompt_tokens: int, completion_tokens: int) -> None:
        self._prompt_tokens += max(0, prompt_tokens)
        self._completion_tokens += max(0, completion_tokens)
        self._requests += 1

    async def _run_with_retry(self, op: Callable[[], Awaitable[Any]]) -> Any:
        attempts = 1 + max(0, self._config.max_retries)
        async for attempt in AsyncRetrying(
            sleep=self._sleep,
            stop=stop_after_attempt(attempts),
            wait=_RetryAfterWait(),
            retry=retry_if_exception(_is_transient_llm_error),
            reraise=True,
        ):
            with attempt:
                return await asyncio.wait_for(op(), timeout=self._config.request_timeout)
        raise RuntimeError("Unreachable retry loop termination")  # pragma: no cover


class OpenAILLMClient(_BaseLLMClient):
    """Async client for OpenAI, OpenAI-compatible, DeepSeek, and Azure OpenAI."""

    def __init__(
        self,
        config: LLMConfig,
        *,
        client: Any | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__(config, sleep=sleep)
        self.base_url = self._resolve_base_url(config)
        self._client = client if client is not None else self._build_sdk_client(config, self.base_url)

    @staticmethod
    def _resolve_base_url(config: LLMConfig) -> str:
        explicit = config.base_url.strip()
        if explicit:
            return explicit
        if config.provider == "deepseek":
            return DEFAULT_DEEPSEEK_BASE_URL
        return ""

    @staticmethod
    def _build_sdk_client(config: LLMConfig, base_url: str) -> AsyncOpenAI:
        if config.provider == "azure":
            endpoint = config.azure_endpoint.strip() or base_url or os.environ.get("AZURE_OPENAI_ENDPOINT", "").strip()
            if not endpoint:
                raise ValueError("Azure OpenAI provider requires 'azure_endpoint' or 'base_url'")
            api_key = config.api_key.strip() or os.environ.get("AZURE_OPENAI_API_KEY", "").strip() or None
            api_version = config.api_version.strip() or DEFAULT_AZURE_API_VERSION
            return AsyncAzureOpenAI(
                api_key=api_key,
                azure_endpoint=endpoint,
                api_version=api_version,
                timeout=config.request_timeout,
                max_retries=0,
            )

        if config.provider == "deepseek":
            api_key = (
                config.api_key.strip()
                or os.environ.get("DEEPSEEK_API_KEY", "").strip()
                or os.environ.get("OPENAI_API_KEY", "").strip()
                or None
            )
            return AsyncOpenAI(
                api_key=api_key,
                base_url=base_url,
                timeout=config.request_timeout,
                max_retries=0,
            )

        if config.provider == "openai_compatible":
            api_key = (
                config.api_key.strip()
                or os.environ.get("OPENAI_API_KEY", "").strip()
                or "sk-not-required"
            )
            return AsyncOpenAI(
                api_key=api_key,
                base_url=base_url or None,
                timeout=config.request_timeout,
                max_retries=0,
            )

        api_key = config.api_key.strip() or os.environ.get("OPENAI_API_KEY", "").strip() or None
        return AsyncOpenAI(
            api_key=api_key,
            base_url=base_url or None,
            timeout=config.request_timeout,
            max_retries=0,
        )

    async def _invoke_chat(
        self,
        *,
        prompt: str,
        system: str,
        json_mode: bool,
    ) -> tuple[str, str | None, Any]:
        messages: list[dict[str, str]] = []
        if system.strip():
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        kwargs: dict[str, Any] = {
            "model": self._config.model,
            "messages": messages,
            "temperature": self._config.temperature,
            "max_tokens": self._config.max_tokens,
            "timeout": self._config.request_timeout,
        }
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}

        async def _call() -> Any:
            try:
                return await self._client.chat.completions.create(**kwargs)
            except openai.BadRequestError as exc:
                if json_mode and "response_format" in str(exc).lower():
                    _log.debug("Provider rejected response_format=json_object; falling back to plain JSON prompt")
                    fallback_kwargs = dict(kwargs)
                    fallback_kwargs.pop("response_format", None)
                    return await self._client.chat.completions.create(**fallback_kwargs)
                raise

        response = await self._run_with_retry(_call)

        usage = getattr(response, "usage", None)
        p_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
        c_tok = int(getattr(usage, "completion_tokens", 0) or 0)
        self._record_usage(p_tok, c_tok)

        choices = getattr(response, "choices", None) or []
        if not choices:
            raise ValueError("LLM response contained no choices")

        choice = choices[0]
        finish_reason = getattr(choice, "finish_reason", None)
        message = getattr(choice, "message", None)
        content = getattr(message, "content", None) or ""
        parsed = getattr(message, "parsed", None)

        refusal = getattr(message, "refusal", None)

        _log_llm_interaction(
            provider=self._config.provider,
            model=self._config.model,
            system=system,
            prompt=prompt,
            response_text=content,
            finish_reason=finish_reason,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
        )

        if finish_reason == "length":
            raise TruncationError(
                f"LLM output truncated at max_tokens={self._config.max_tokens} (model={self._config.model})"
            )
        if not content and refusal:
            raise ValueError(f"LLM refused request: {refusal}")

        return str(content), finish_reason, parsed

    async def complete_text(self, prompt: str, *, system: str = "") -> str:
        content, _, _ = await self._invoke_chat(prompt=prompt, system=system, json_mode=False)
        return content

    async def complete_json(self, prompt: str, response_model: type[T], *, system: str = "") -> T:
        effective_system = _build_json_system_prompt(system, response_model)
        content, _, parsed = await self._invoke_chat(prompt=prompt, system=effective_system, json_mode=True)
        if isinstance(parsed, response_model):
            return parsed
        return parse_json_model(content, response_model)


class AnthropicLLMClient(_BaseLLMClient):
    """Async client for Anthropic Claude models (lazy-imports ``anthropic``)."""

    def __init__(
        self,
        config: LLMConfig,
        *,
        client: Any | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__(config, sleep=sleep)
        if client is not None:
            self._client = client
            return

        try:
            import anthropic
        except ImportError as exc:
            raise ImportError(
                "The 'anthropic' package is required for provider='anthropic'. "
                "Install it with: pip install 'faculty-scout[anthropic]'"
            ) from exc

        api_key = config.api_key.strip() or os.environ.get("ANTHROPIC_API_KEY", "").strip() or None
        self._client = anthropic.AsyncAnthropic(
            api_key=api_key,
            base_url=config.base_url.strip() or None,
            timeout=config.request_timeout,
            max_retries=0,
        )

    @staticmethod
    def _extract_text(response: Any) -> str:
        content = getattr(response, "content", None)
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                text = getattr(block, "text", None)
                if isinstance(text, str):
                    parts.append(text)
            return "".join(parts)
        return ""

    async def _invoke_messages(self, *, prompt: str, system: str) -> str:
        kwargs: dict[str, Any] = {
            "model": self._config.model,
            "max_tokens": self._config.max_tokens,
            "temperature": self._config.temperature,
            "messages": [{"role": "user", "content": prompt}],
        }
        if system.strip():
            kwargs["system"] = system

        async def _call() -> Any:
            return await self._client.messages.create(**kwargs)

        response = await self._run_with_retry(_call)

        usage = getattr(response, "usage", None)
        p_tok = int(getattr(usage, "input_tokens", 0) or 0)
        c_tok = int(getattr(usage, "output_tokens", 0) or 0)
        self._record_usage(p_tok, c_tok)

        stop_reason = getattr(response, "stop_reason", None)
        text = self._extract_text(response)

        _log_llm_interaction(
            provider=self._config.provider,
            model=self._config.model,
            system=system,
            prompt=prompt,
            response_text=text,
            finish_reason=stop_reason,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
        )

        if stop_reason == "max_tokens":
            raise TruncationError(
                f"Anthropic output truncated at max_tokens={self._config.max_tokens} (model={self._config.model})"
            )

        return text

    async def complete_text(self, prompt: str, *, system: str = "") -> str:
        return await self._invoke_messages(prompt=prompt, system=system)

    async def complete_json(self, prompt: str, response_model: type[T], *, system: str = "") -> T:
        effective_system = _build_json_system_prompt(system, response_model)
        text = await self._invoke_messages(prompt=prompt, system=effective_system)
        return parse_json_model(text, response_model)


class GoogleLLMClient(_BaseLLMClient):
    """Async client for Google Gemini models via ``google-genai`` (lazy-imported)."""

    def __init__(
        self,
        config: LLMConfig,
        *,
        client: Any | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__(config, sleep=sleep)
        if client is not None:
            self._client = client
            return

        try:
            from google import genai
        except ImportError as exc:
            raise ImportError(
                "The 'google-genai' package is required for provider='google'. "
                "Install it with: pip install 'faculty-scout[google]'"
            ) from exc

        api_key = (
            config.api_key.strip()
            or os.environ.get("GEMINI_API_KEY", "").strip()
            or os.environ.get("GOOGLE_API_KEY", "").strip()
            or None
        )
        self._client = genai.Client(api_key=api_key)

    @staticmethod
    def _build_gen_config(
        *,
        temperature: float,
        max_tokens: int,
        system: str,
        json_mode: bool,
    ) -> Any:
        config_dict: dict[str, Any] = {
            "temperature": temperature,
            "max_output_tokens": max_tokens,
        }
        if system.strip():
            config_dict["system_instruction"] = system
        if json_mode:
            config_dict["response_mime_type"] = "application/json"

        try:
            from google.genai import types as genai_types

            return genai_types.GenerateContentConfig(**config_dict)
        except Exception:
            return config_dict

    @staticmethod
    def _extract_finish_reason(response: Any) -> str | None:
        candidates = getattr(response, "candidates", None) or []
        if not candidates:
            return None
        reason = getattr(candidates[0], "finish_reason", None)
        if reason is None:
            return None
        name = getattr(reason, "name", None)
        return str(name if name is not None else reason)

    @staticmethod
    def _extract_text(response: Any) -> str:
        direct_text = getattr(response, "text", None)
        if isinstance(direct_text, str):
            return direct_text
        candidates = getattr(response, "candidates", None) or []
        if not candidates:
            return ""
        content = getattr(candidates[0], "content", None)
        parts = getattr(content, "parts", None) or []
        return "".join(str(getattr(part, "text", "") or "") for part in parts)

    async def _invoke_generate(self, *, prompt: str, system: str, json_mode: bool) -> str:
        gen_config = self._build_gen_config(
            temperature=self._config.temperature,
            max_tokens=self._config.max_tokens,
            system=system,
            json_mode=json_mode,
        )

        async def _call() -> Any:
            return await self._client.aio.models.generate_content(
                model=self._config.model,
                contents=prompt,
                config=gen_config,
            )

        response = await self._run_with_retry(_call)

        usage = getattr(response, "usage_metadata", None)
        p_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
        c_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
        self._record_usage(p_tok, c_tok)

        finish_reason = self._extract_finish_reason(response)
        text = self._extract_text(response)

        _log_llm_interaction(
            provider=self._config.provider,
            model=self._config.model,
            system=system,
            prompt=prompt,
            response_text=text,
            finish_reason=finish_reason,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
        )

        if finish_reason and finish_reason.upper().endswith("MAX_TOKENS"):
            raise TruncationError(
                f"Google Gemini output truncated at max_tokens={self._config.max_tokens} (model={self._config.model})"
            )

        return text

    async def complete_text(self, prompt: str, *, system: str = "") -> str:
        return await self._invoke_generate(prompt=prompt, system=system, json_mode=False)

    async def complete_json(self, prompt: str, response_model: type[T], *, system: str = "") -> T:
        effective_system = _build_json_system_prompt(system, response_model)
        text = await self._invoke_generate(prompt=prompt, system=effective_system, json_mode=True)
        return parse_json_model(text, response_model)


def create_llm_client(config: LLMConfig) -> LLMClient:
    """Instantiate the appropriate ``LLMClient`` implementation for ``config.provider``."""
    if config.provider in ("openai", "openai_compatible", "deepseek", "azure"):
        return OpenAILLMClient(config)
    if config.provider == "anthropic":
        return AnthropicLLMClient(config)
    if config.provider == "google":
        return GoogleLLMClient(config)
    raise ValueError(f"Unsupported LLM provider: {config.provider!r}")
