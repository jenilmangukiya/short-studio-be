"""OpenAI image provider using the official openai SDK."""

import base64
import random
from typing import Any
import httpx

from .base import BaseImageProvider
from .exceptions import (
    ImageConfigError,
    ImageContentBlockedError,
    ImageError,
    ImageProviderError,
    ImageRateLimitError,
    ImageTimeoutError,
    ImageTransientError,
)
from app.operations import ensure_active, remaining_timeout, retry_scheduled, set_operation_request_id, sleep_with_deadline


class OpenAIImageProvider(BaseImageProvider):
    """OpenAI Image generation provider using client.images.generate."""

    def __init__(
        self,
        model: str | None = None,
        api_key: str | None = None,
        timeout_seconds: float = 120.0,
        est_cost_usd: float | None = None,
        allow_reference_fallback: bool = False,
        max_retries: int = 1,
    ):
        super().__init__(
            model=model or "",
            timeout_seconds=timeout_seconds,
            est_cost_usd=est_cost_usd,
        )
        self.api_key = api_key
        self.allow_reference_fallback = allow_reference_fallback
        self.max_retries = max(0, int(max_retries))
        self._client = None

    @property
    def provider_name(self) -> str:
        return "openai"

    def _get_client(self):
        """Lazily initialize OpenAI client with strict key and model separation."""
        if self._client is None:
            if not self.api_key:
                raise ImageConfigError(
                    "Missing OPENAI_IMAGE_API_KEY. Set OPENAI_IMAGE_API_KEY in your .env file or environment."
                )
            if not self.model or not self.model.strip():
                raise ImageConfigError(
                    "Missing OPENAI_IMAGE_MODEL. Set OPENAI_IMAGE_MODEL in your .env file or environment."
                )
            try:
                from openai import OpenAI

                self._client = OpenAI(
                    api_key=self.api_key,
                    timeout=self.timeout_seconds,
                    max_retries=0,
                )
            except Exception as exc:
                raise ImageConfigError(f"Failed to initialize OpenAI client: {exc}") from None
        return self._client

    def _is_content_policy_violation(self, exc: Any) -> bool:
        """Check whether an exception or its payload indicates a content-policy violation."""
        code = getattr(exc, "code", None)
        if code == "content_policy_violation":
            return True
        msg = (getattr(exc, "message", None) or str(exc)).lower()
        if "content policy" in msg or "safety system" in msg or "safety violation" in msg:
            return True
        body = getattr(exc, "body", None)
        if isinstance(body, dict):
            err_dict = body.get("error", {})
            if isinstance(err_dict, dict):
                err_code = err_dict.get("code")
                if err_code == "content_policy_violation":
                    return True
                err_msg = str(err_dict.get("message", "")).lower()
                if "content policy" in err_msg or "safety system" in err_msg:
                    return True
        return False

    @staticmethod
    def _retry_after_seconds(exc: Exception) -> float | None:
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", {}) or {}
        for name, divisor in (("retry-after-ms", 1000.0), ("retry-after", 1.0)):
            value = headers.get(name) if hasattr(headers, "get") else None
            if value is not None:
                try:
                    return max(0.0, float(value) / divisor)
                except (TypeError, ValueError):
                    return None
        return None

    @staticmethod
    def _capture_request_id(exc: Exception) -> None:
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", {}) or {}
        set_operation_request_id(
            getattr(exc, "request_id", None)
            or (headers.get("x-request-id") if hasattr(headers, "get") else None)
        )

    def _call_with_retry(self, action_desc: str, func):
        """Execute one optional application retry; the OpenAI SDK retry loop is disabled."""
        import openai

        max_retries = self.max_retries

        for attempt in range(max_retries + 1):
            ensure_active()
            request_timeout = remaining_timeout(self.timeout_seconds)
            try:
                response = func(request_timeout)
                set_operation_request_id(getattr(response, "_request_id", None))
                ensure_active()
                return response
            except openai.AuthenticationError as exc:
                self._capture_request_id(exc)
                raise ImageConfigError(
                    f"OpenAI image authentication failed: {exc.message}. Check OPENAI_IMAGE_API_KEY."
                ) from None
            except openai.PermissionDeniedError as exc:
                self._capture_request_id(exc)
                raise ImageConfigError(
                    f"OpenAI image permission denied / organization verification required: {exc.message}. "
                    "Verify your organization at https://platform.openai.com/settings/organization/general."
                ) from None
            except openai.BadRequestError as exc:
                self._capture_request_id(exc)
                if self._is_content_policy_violation(exc):
                    raise ImageContentBlockedError(
                        f"Image prompt rejected by OpenAI safety policy: {exc.message}"
                    ) from exc
                raise ImageProviderError(f"OpenAI invalid image request: {exc.message}") from exc
            except openai.RateLimitError as exc:
                self._capture_request_id(exc)
                retry_after = self._retry_after_seconds(exc)
                delay = retry_after if retry_after is not None else 0.5 + random.random() * 0.5
                if attempt < max_retries and delay < remaining_timeout(self.timeout_seconds):
                    retry_scheduled(delay_seconds=delay, retry=attempt + 1, max_retries=max_retries,
                                    provider=self.provider_name, model=self.model)
                    sleep_with_deadline(delay)
                    continue
                raise ImageRateLimitError(
                    f"OpenAI image rate limit exceeded (429): {exc.message}. Please rerun later to resume.",
                    retry_after_seconds=retry_after,
                ) from None
            except (openai.APITimeoutError, TimeoutError, httpx.TimeoutException) as exc:
                self._capture_request_id(exc)
                if attempt < max_retries:
                    delay = 0.5 + random.random() * 0.5
                    if delay < remaining_timeout(self.timeout_seconds):
                        retry_scheduled(delay_seconds=delay, retry=attempt + 1, max_retries=max_retries,
                                        provider=self.provider_name, model=self.model)
                        sleep_with_deadline(delay)
                        continue
                raise ImageTimeoutError(
                    f"OpenAI image request timed out after {request_timeout:.1f}s: {exc}"
                ) from None
            except (openai.InternalServerError, openai.APIConnectionError) as exc:
                self._capture_request_id(exc)
                if attempt < max_retries:
                    delay = 0.5 + random.random() * 0.5
                    if delay < remaining_timeout(self.timeout_seconds):
                        retry_scheduled(delay_seconds=delay, retry=attempt + 1, max_retries=max_retries,
                                        provider=self.provider_name, model=self.model)
                        sleep_with_deadline(delay)
                        continue
                raise ImageTransientError(
                    f"OpenAI server error ({action_desc}): {exc}"
                ) from None
            except ImageError:
                raise
            except Exception as exc:
                raise ImageProviderError(
                    f"Unexpected OpenAI error ({action_desc}): {exc}"
                ) from None

    def _is_model_compatibility_error(self, exc: Any) -> bool:
        """Check whether an exception indicates the model does not support image edits."""
        code = getattr(exc, "code", None)
        if code in ("model_not_supported", "unsupported_model", "endpoint_not_supported"):
            return True
        body = getattr(exc, "body", None)
        if isinstance(body, dict):
            err_dict = body.get("error", {})
            if isinstance(err_dict, dict):
                err_code = err_dict.get("code")
                if err_code in ("model_not_supported", "unsupported_model", "endpoint_not_supported"):
                    return True
                err_param = err_dict.get("param")
                err_msg = str(err_dict.get("message", "")).lower()
                if err_param in ("model", "image") and "not supported" in err_msg:
                    return True
        msg = str(getattr(exc, "message", exc)).lower()
        if "does not support image edits" in msg or "edit endpoint is not supported" in msg:
            return True
        return False

    def _parse_response_image(self, response: Any) -> tuple[bytes, int | None, int | None, int | None]:
        """Extract image bytes and token usage from OpenAI images response."""
        if not response.data:
            raise ImageProviderError("OpenAI returned no image data in response.")

        first_data = response.data[0]

        # Read b64_json if present in the response, otherwise download from url
        if getattr(first_data, "b64_json", None):
            image_bytes = base64.b64decode(first_data.b64_json)
        elif getattr(first_data, "url", None):
            try:
                resp = httpx.get(first_data.url, timeout=remaining_timeout(self.timeout_seconds))
                resp.raise_for_status()
                image_bytes = resp.content
            except Exception as exc:
                if isinstance(exc, httpx.TimeoutException):
                    raise ImageTimeoutError(f"OpenAI image download timed out: {exc}") from exc
                if isinstance(exc, httpx.RequestError):
                    raise ImageTransientError(f"OpenAI image download failed transiently: {exc}") from exc
                raise ImageProviderError(f"Failed to download image from OpenAI url: {exc}") from exc
        else:
            raise ImageProviderError("OpenAI image response contains neither b64_json nor url.")

        # Extract token usage if provided
        in_tokens = None
        out_tokens = None
        tot_tokens = None
        usage = getattr(response, "usage", None)
        if usage:
            in_tokens = getattr(usage, "input_tokens", None)
            out_tokens = getattr(usage, "output_tokens", None)
            tot_tokens = getattr(usage, "total_tokens", None)

        return image_bytes, in_tokens, out_tokens, tot_tokens

    def _execute_generate(
        self,
        prompt: str,
        size: str,
        quality: str,
        reference_images: list[bytes] | None = None,
    ) -> tuple[bytes, int | None, int | None, int | None]:
        client = self._get_client()

        # 1. Text-only generation path (when no references are provided)
        if not reference_images:
            response = self._call_with_retry(
                "generate image",
                lambda timeout: client.images.generate(
                    prompt=prompt,
                    model=self.model,
                    size=size,
                    quality=quality,
                    timeout=timeout,
                ),
            )
            return self._parse_response_image(response)

        # 2. Reference-conditioned edit path
        formatted_images: Any
        if len(reference_images) == 1:
            formatted_images = ("ref_0.png", reference_images[0], "image/png")
        else:
            formatted_images = [
                (f"ref_{i}.png", img_bytes, "image/png")
                for i, img_bytes in enumerate(reference_images)
            ]

        def _do_edit(timeout: float):
            # For gpt-image-2, do NOT pass input_fidelity; preserve configured size and quality
            return client.images.edit(
                image=formatted_images,
                prompt=prompt,
                model=self.model,
                size=size,
                quality=quality,
                timeout=timeout,
            )

        try:
            response = self._call_with_retry("edit image with references", _do_edit)
            return self._parse_response_image(response)
        except ImageProviderError as exc:
            # Fallback is disabled by default; only allow if explicitly configured and specifically recognized
            cause = getattr(exc, "__cause__", None)
            if self.allow_reference_fallback and cause and self._is_model_compatibility_error(cause):
                response = self._call_with_retry(
                    "generate image (fallback)",
                    lambda timeout: client.images.generate(
                        prompt=prompt,
                        model=self.model,
                        size=size,
                        quality=quality,
                        timeout=timeout,
                    ),
                )
                return self._parse_response_image(response)
            raise
