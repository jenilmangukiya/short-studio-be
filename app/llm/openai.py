"""OpenAI LLM provider using the official openai SDK."""

import random
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
from typing import Any, Type, TypeVar
from pydantic import BaseModel

from .base import BaseLLM
from .exceptions import (
    LLMConfigError,
    LLMProviderError,
    LLMRateLimitError,
    LLMTimeoutError,
    LLMTransientError,
)
from app.operations import (
    ensure_active,
    request_timeout_with_budget,
    retry_fits_request_budget,
    retry_scheduled,
    set_operation_request_id,
    sleep_with_deadline,
)

T = TypeVar("T", bound=BaseModel)


class OpenAILLM(BaseLLM):
    """OpenAI LLM implementation supporting native structured outputs and reasoning controls."""

    def __init__(
        self,
        model: str,
        api_key: str | None = None,
        reasoning_effort: str | None = None,
        timeout_seconds: float = 30.0,
        max_output_tokens: int = 4096,
        temperature: float = 0.7,
        operation_timeout_seconds: float | None = None,
    ):
        super().__init__(
            model=model,
            timeout_seconds=timeout_seconds,
            max_output_tokens=max_output_tokens,
            temperature=temperature,
            operation_timeout_seconds=operation_timeout_seconds,
        )
        self.api_key = api_key
        self.reasoning_effort = reasoning_effort
        self._client = None

    @property
    def provider_name(self) -> str:
        return "openai"

    def _get_client(self):
        """Lazily initialize OpenAI client to avoid import-time key errors."""
        if self._client is None:
            if not self.api_key:
                raise LLMConfigError(
                    "Missing OPENAI_API_KEY. Please set OPENAI_API_KEY in your .env file or environment."
                )
            try:
                from openai import OpenAI
                self._client = OpenAI(
                    api_key=self.api_key,
                    timeout=self.timeout_seconds,
                    max_retries=0,
                )
            except Exception as exc:
                raise LLMConfigError(f"Failed to initialize OpenAI client: {exc}") from None
        return self._client

    def _build_kwargs(self) -> dict[str, Any]:
        """Construct common arguments for OpenAI chat completions."""
        kwargs: dict[str, Any] = {
            "max_completion_tokens": self.max_output_tokens,
        }

        if self.reasoning_effort:
            kwargs["reasoning_effort"] = self.reasoning_effort

        return kwargs

    @staticmethod
    def _retry_after_seconds(exc: Exception) -> float | None:
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", {}) or {}
        for key, divisor in (("retry-after-ms", 1000.0), ("retry-after", 1.0)):
            value = headers.get(key) if hasattr(headers, "get") else None
            if value is None:
                continue
            try:
                return max(0.0, float(value) / divisor)
            except (TypeError, ValueError):
                if key == "retry-after":
                    try:
                        when = parsedate_to_datetime(str(value))
                        if when.tzinfo is None:
                            when = when.replace(tzinfo=timezone.utc)
                        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
                    except (TypeError, ValueError, OverflowError):
                        pass
        return None

    @staticmethod
    def _capture_request_id(exc: Exception) -> None:
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", {}) or {}
        set_operation_request_id(
            getattr(exc, "request_id", None)
            or (headers.get("x-request-id") if hasattr(headers, "get") else None)
        )

    @staticmethod
    def _underlying_http_timeout_type(exc: BaseException) -> str | None:
        """Return only the sanitized HTTPX/httpcore timeout class, never exception text."""
        seen: set[int] = set()
        pending = [getattr(exc, "__cause__", None), getattr(exc, "__context__", None)]
        while pending:
            cause = pending.pop(0)
            if cause is None or id(cause) in seen:
                continue
            seen.add(id(cause))
            module = type(cause).__module__
            if module == "httpx" or module.startswith("httpx.") or module.startswith("httpcore."):
                return f"{module}.{type(cause).__name__}"
            pending.extend((getattr(cause, "__cause__", None), getattr(cause, "__context__", None)))
        return None

    def _call_with_retry(self, action_desc: str, func):
        """Single retry owner: at most one app retry; SDK retries are disabled."""
        import openai

        max_retries = 1

        for attempt in range(max_retries + 1):
            ensure_active()
            request_timeout = request_timeout_with_budget(self.timeout_seconds)
            try:
                response = func(request_timeout)
                set_operation_request_id(getattr(response, "_request_id", None))
                ensure_active()
                return response
            except openai.AuthenticationError as exc:
                self._capture_request_id(exc)
                raise LLMConfigError(f"OpenAI authentication failed: {exc.message}") from None
            except openai.BadRequestError as exc:
                self._capture_request_id(exc)
                raise LLMProviderError(f"OpenAI invalid request: {exc.message}") from None
            except openai.RateLimitError as exc:
                self._capture_request_id(exc)
                retry_after = self._retry_after_seconds(exc)
                delay = retry_after if retry_after is not None else 0.5 + random.random() * 0.5
                if attempt < max_retries and retry_fits_request_budget(delay, self.timeout_seconds):
                    retry_scheduled(delay_seconds=delay, retry=attempt + 1, max_retries=max_retries,
                                    provider=self.provider_name, model=self.model)
                    sleep_with_deadline(delay)
                    continue
                raise LLMRateLimitError(f"OpenAI rate limit exceeded: {exc.message}", retry_after_seconds=retry_after) from None
            except (openai.APITimeoutError, TimeoutError) as exc:
                self._capture_request_id(exc)
                if attempt < max_retries:
                    delay = 0.5 + random.random() * 0.5
                    if retry_fits_request_budget(delay, self.timeout_seconds):
                        retry_scheduled(delay_seconds=delay, retry=attempt + 1, max_retries=max_retries,
                                        provider=self.provider_name, model=self.model)
                        sleep_with_deadline(delay)
                        continue
                subtype = self._underlying_http_timeout_type(exc)
                diagnostic = f" (underlying {subtype})" if subtype else ""
                raise LLMTimeoutError(
                    f"OpenAI request timed out after {request_timeout:.1f}s{diagnostic}"
                ) from None
            except (openai.InternalServerError, openai.APIConnectionError) as exc:
                self._capture_request_id(exc)
                if attempt < max_retries:
                    delay = 0.5 + random.random() * 0.5
                    if retry_fits_request_budget(delay, self.timeout_seconds):
                        retry_scheduled(delay_seconds=delay, retry=attempt + 1, max_retries=max_retries,
                                        provider=self.provider_name, model=self.model)
                        sleep_with_deadline(delay)
                        continue
                raise LLMTransientError(f"OpenAI transient server/network failure ({action_desc}): {exc}") from None
            except openai.APIError as exc:
                self._capture_request_id(exc)
                raise LLMProviderError(f"OpenAI API error ({action_desc}): {exc.message}") from None
            except Exception as exc:
                if isinstance(exc, (LLMConfigError, LLMRateLimitError, LLMTimeoutError, LLMProviderError)):
                    raise
                raise LLMProviderError(f"Unexpected OpenAI error ({action_desc}): {exc}") from None

    def _extract_metadata(self, completion) -> tuple[int, int, int | None, str | None]:
        """Extract prompt tokens, completion tokens, reasoning tokens, and finish reason."""
        in_tokens = 0
        out_tokens = 0
        thinking_tokens = None
        finish_reason = None

        if hasattr(completion, "usage") and completion.usage:
            in_tokens = completion.usage.prompt_tokens or 0
            out_tokens = completion.usage.completion_tokens or 0
            details = getattr(completion.usage, "completion_tokens_details", None)
            if details:
                thinking_tokens = getattr(details, "reasoning_tokens", None)

        if completion.choices:
            finish_reason = completion.choices[0].finish_reason

        return in_tokens, out_tokens, thinking_tokens, finish_reason

    def _execute_text(
        self, prompt: str, system_prompt: str | None
    ) -> tuple[str, int, int, int | None, str | None]:
        client = self._get_client()
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        kwargs = self._build_kwargs()

        completion = self._call_with_retry(
            "generate text",
                lambda timeout: client.chat.completions.create(
                model=self.model,
                messages=messages,
                    timeout=timeout,
                **kwargs,
            ),
        )

        choice = completion.choices[0]
        text = choice.message.content or ""
        in_tokens, out_tokens, thinking_tokens, finish = self._extract_metadata(completion)
        return text, in_tokens, out_tokens, thinking_tokens, finish

    def _execute_structured(
        self, prompt: str, response_model: Type[T], system_prompt: str | None
    ) -> tuple[Any, int, int, int | None, str | None]:
        client = self._get_client()
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        kwargs = self._build_kwargs()

        completion = self._call_with_retry(
            f"generate structured {response_model.__name__}",
                lambda timeout: client.beta.chat.completions.parse(
                model=self.model,
                messages=messages,
                response_format=response_model,
                    timeout=timeout,
                **kwargs,
            ),
        )

        message = completion.choices[0].message
        if getattr(message, "refusal", None):
            raise LLMProviderError(f"OpenAI refused structured output: {message.refusal}")

        parsed_or_raw = getattr(message, "parsed", None) or message.content or ""
        in_tokens, out_tokens, thinking_tokens, finish = self._extract_metadata(completion)
        return parsed_or_raw, in_tokens, out_tokens, thinking_tokens, finish
