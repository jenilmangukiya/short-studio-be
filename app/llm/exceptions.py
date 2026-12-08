"""Custom exceptions for the LLM layer."""


class LLMError(Exception):
    """Base exception for all LLM errors."""

    failure_kind = "permanent"
    retryable = False


class LLMConfigError(LLMError):
    """Raised when configuration is invalid or missing (e.g. unknown task, missing API key)."""


class LLMRateLimitError(LLMError):
    """Raised when an LLM provider returns a rate-limit (429) error."""

    failure_kind = "rate_limited"
    retryable = True

    def __init__(self, message: str, retry_after_seconds: float | None = None):
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class LLMTimeoutError(LLMError):
    """Raised when an LLM request exceeds the configured timeout."""

    failure_kind = "timeout"
    retryable = True


class LLMTransientError(LLMError):
    """Retryable network or server failure after provider retries are exhausted."""

    failure_kind = "transient_provider"
    retryable = True


class LLMValidationError(LLMError):
    """Structured response remained invalid after its bounded correction attempt."""

    failure_kind = "validation"
    retryable = False


class LLMProviderError(LLMError):
    """Raised when an LLM provider fails (e.g. server error, validation failure after retry)."""


class LLMTruncatedError(LLMProviderError):
    """Raised when model generation is cut off due to reaching the maximum token limit."""

