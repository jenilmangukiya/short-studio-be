"""Classification of handler exceptions for bounded queue retry policy."""

from dataclasses import dataclass
import subprocess

from app.operations import OperationCancelled, OperationDeadlineExceeded


@dataclass(frozen=True)
class FailureClassification:
    kind: str
    retryable: bool
    retry_after_seconds: float | None = None


def classify_failure(exc: BaseException) -> FailureClassification:
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        chain.append(current)
        seen.add(id(current))
        current = current.__cause__ or current.__context__

    # A revoked/stale execution is intentionally discarded, never retried.
    for item in chain:
        if isinstance(item, OperationCancelled):
            kind = "lease_lost" if "lease" in str(item).lower() else "cancelled"
            return FailureClassification(kind, False)

    from app.llm.exceptions import (
        LLMConfigError, LLMRateLimitError, LLMTimeoutError, LLMTransientError, LLMValidationError,
    )
    from app.images.exceptions import ImageConfigError, ImageRateLimitError, ImageTimeoutError, ImageTransientError
    from app.voiceover.exceptions import VoiceoverConfigError, VoiceoverRateLimitError, VoiceoverTimeoutError

    for item in chain:
        if isinstance(item, (LLMConfigError, ImageConfigError, VoiceoverConfigError)):
            return FailureClassification("configuration", False)
        if isinstance(item, LLMValidationError):
            return FailureClassification("validation", False)
    for item in chain:
        if isinstance(item, (LLMRateLimitError, ImageRateLimitError, VoiceoverRateLimitError)):
            return FailureClassification("rate_limited", True, getattr(item, "retry_after_seconds", None))
        if isinstance(item, (LLMTimeoutError, ImageTimeoutError, VoiceoverTimeoutError, OperationDeadlineExceeded, TimeoutError, subprocess.TimeoutExpired)):
            return FailureClassification("timeout", True)
        if isinstance(item, (LLMTransientError, ImageTransientError)):
            return FailureClassification("transient_provider", True)
    return FailureClassification("permanent", False)
