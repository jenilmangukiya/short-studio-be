"""Small execution context for bounded pipeline operations and safe structured logs."""

from __future__ import annotations

import contextvars
import json
import logging
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from math import ceil
from typing import Callable, Iterator


logger = logging.getLogger("shorts_studio.operation")
WAIT_LOG_INTERVAL_SECONDS = 30.0
MIN_LLM_REQUEST_BUDGET_SECONDS = 30.0


class OperationDeadlineExceeded(TimeoutError):
    """The current operation or stage has exhausted its monotonic time budget."""


class OperationCancelled(RuntimeError):
    """The current execution has been cancelled or its lease has been revoked."""


@dataclass(frozen=True)
class Deadline:
    expires_at: float
    clock: Callable[[], float] = time.monotonic

    @classmethod
    def after(cls, seconds: float, clock: Callable[[], float] = time.monotonic) -> "Deadline":
        return cls(clock() + max(0.0, float(seconds)), clock)

    def remaining(self) -> float:
        return max(0.0, self.expires_at - self.clock())

    def require_remaining(self) -> float:
        remaining = self.remaining()
        if remaining <= 0:
            raise OperationDeadlineExceeded("Operation deadline exceeded")
        return remaining

    def cap(self, timeout_seconds: float) -> float:
        return min(max(0.0, float(timeout_seconds)), self.require_remaining())


@dataclass
class ExecutionContext:
    video_id: str | None
    job_id: str | None
    stage: str | None
    attempt: int | None
    stage_deadline: Deadline
    is_cancelled: Callable[[], bool | str | None] | None = None
    wait_log_interval: float = WAIT_LOG_INTERVAL_SECONDS
    state_sink: Callable[[dict[str, object]], None] | None = None
    state: dict[str, object] = field(default_factory=dict)
    last_progress_monotonic: float = 0.0
    last_progress_value: int = 0
    active_operation_deadline: Deadline | None = None
    deadline_expired: bool = False


_execution: contextvars.ContextVar[ExecutionContext | None] = contextvars.ContextVar(
    "shorts_studio_execution", default=None
)
_operation_deadline: contextvars.ContextVar[Deadline | None] = contextvars.ContextVar(
    "shorts_studio_operation_deadline", default=None
)
_operation_name: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "shorts_studio_operation_name", default=None
)
_request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("shorts_studio_request_id", default=None)


def current_execution() -> ExecutionContext | None:
    return _execution.get()


def current_deadline() -> Deadline | None:
    return _operation_deadline.get() or (_execution.get().stage_deadline if _execution.get() else None)


def ensure_active() -> None:
    execution = _execution.get()
    cancellation = execution.is_cancelled() if execution and execution.is_cancelled else None
    if cancellation:
        reason = cancellation if isinstance(cancellation, str) else "cancelled"
        raise OperationCancelled(f"Job execution {reason}")
    if execution and execution.deadline_expired:
        raise OperationDeadlineExceeded("Operation or stage deadline exceeded")
    deadline = current_deadline()
    if deadline:
        deadline.require_remaining()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _persist_state(**changes: object) -> None:
    execution = _execution.get()
    if execution is None or execution.state_sink is None:
        return
    execution.state.update(changes)
    execution.state["attempt"] = execution.attempt
    execution.state["updated_at"] = _utc_now().isoformat()
    try:
        execution.state_sink(dict(execution.state))
    except Exception as exc:  # observability must not fail generation
        logger.warning(
            "operation_state_persist_failed %s",
            json.dumps(
                {
                    "job_id": execution.job_id,
                    "stage": execution.stage,
                    "attempt": execution.attempt,
                    "failure_type": type(exc).__name__,
                },
                sort_keys=True,
            ),
        )


def report_progress(
    operation: str,
    current: int,
    total: int,
    *,
    label: str | None = None,
    force: bool = False,
    minimum_interval_seconds: float = 10.0,
) -> None:
    """Persist coarse, deterministic work counts without writing for every unit."""
    execution = _execution.get()
    if execution is None or execution.state_sink is None or total <= 0:
        return
    current = max(0, min(int(current), int(total)))
    now = time.monotonic()
    increment = max(1, ceil(total * 0.1))
    if not force and current < total:
        if current - execution.last_progress_value < increment and now - execution.last_progress_monotonic < minimum_interval_seconds:
            return
    execution.last_progress_value = current
    execution.last_progress_monotonic = now
    completed = current >= total
    changes: dict[str, object] = {
        "progress_current": current,
        "progress_total": int(total),
        "progress_label": label or operation,
        "last_progress_at": _utc_now().isoformat(),
    }
    if completed:
        changes.update(
            current_operation=None,
            operation_started_at=None,
            operation_deadline_at=None,
            last_operation=operation,
            last_operation_state="completed",
            last_operation_at=_utc_now().isoformat(),
        )
    elif execution.state.get("current_operation") in (None, "stage_processing"):
        changes.update(
            current_operation=operation,
            operation_started_at=_utc_now().isoformat(),
            operation_deadline_at=(
                _utc_now() + timedelta(seconds=execution.stage_deadline.remaining())
            ).isoformat(),
        )
    _persist_state(
        **changes,
    )


def remaining_timeout(configured_seconds: float) -> float:
    ensure_active()
    deadline = current_deadline()
    return deadline.cap(configured_seconds) if deadline else float(configured_seconds)


def request_timeout_with_budget(configured_seconds: float) -> float:
    """Return a bounded request timeout only when a meaningful request can still start."""
    effective = remaining_timeout(configured_seconds)
    if effective < MIN_LLM_REQUEST_BUDGET_SECONDS:
        raise OperationDeadlineExceeded(
            "Insufficient operation/stage budget to start an LLM request "
            f"(minimum {MIN_LLM_REQUEST_BUDGET_SECONDS:.0f}s)"
        )
    return effective


def retry_fits_request_budget(delay_seconds: float, configured_seconds: float) -> bool:
    """Whether retry delay plus a minimum useful request window fits remaining time."""
    return (
        max(0.0, float(delay_seconds)) + MIN_LLM_REQUEST_BUDGET_SECONDS
        <= remaining_timeout(configured_seconds)
    )


def _record(event: str, *, operation: str | None = None, **fields: object) -> None:
    execution = _execution.get()
    payload: dict[str, object] = {"event": event}
    if execution:
        payload.update(
            video_id=execution.video_id,
            job_id=execution.job_id,
            stage=execution.stage,
            attempt=execution.attempt,
        )
    op = operation or _operation_name.get()
    if op:
        payload["operation"] = op
    if _request_id.get() and "request_id" not in fields:
        payload["request_id"] = _request_id.get()
    payload.update({k: v for k, v in fields.items() if v is not None})
    logger.info("operation_event %s", json.dumps(payload, sort_keys=True, default=str))


def log_operation_event(
    event: str,
    *,
    video_id: object = None,
    job_id: object = None,
    stage: str | None = None,
    attempt: int | None = None,
    operation: str | None = None,
    **fields: object,
) -> None:
    """Emit a structured event when queue finalization occurs outside the stage context."""
    payload: dict[str, object] = {"event": event, "video_id": str(video_id) if video_id is not None else None,
                                  "job_id": str(job_id) if job_id is not None else None,
                                  "stage": stage, "attempt": attempt, "operation": operation}
    payload.update({k: v for k, v in fields.items() if v is not None})
    logger.info("operation_event %s", json.dumps(payload, sort_keys=True, default=str))


@contextmanager
def execution_scope(
    *,
    video_id: object,
    job_id: object,
    stage: str,
    attempt: int,
    timeout_seconds: float,
    is_cancelled: Callable[[], bool | str | None] | None = None,
    wait_log_interval: float = WAIT_LOG_INTERVAL_SECONDS,
    state_sink: Callable[[dict[str, object]], None] | None = None,
    deadline: Deadline | None = None,
) -> Iterator[ExecutionContext]:
    stage_deadline = deadline or Deadline.after(timeout_seconds)
    started_at = _utc_now()
    context = ExecutionContext(
        video_id=str(video_id) if video_id is not None else None,
        job_id=str(job_id) if job_id is not None else None,
        stage=stage,
        attempt=attempt,
        stage_deadline=stage_deadline,
        is_cancelled=is_cancelled,
        wait_log_interval=max(0.01, wait_log_interval),
        state_sink=state_sink,
    )
    context.state.update({
        "attempt_state": "running",
        "attempt": attempt,
        "attempt_started_at": started_at.isoformat(),
        "stage_deadline_at": (started_at + timedelta(seconds=stage_deadline.remaining())).isoformat(),
        "current_operation": "stage_processing",
        "operation_started_at": started_at.isoformat(),
        "operation_timeout_seconds": timeout_seconds,
    })
    token = _execution.set(context)
    start = time.monotonic()
    _record("stage_started", operation="stage_handler", timeout_seconds=timeout_seconds)
    _persist_state()
    try:
        yield context
        ensure_active()
    except BaseException as exc:
        _record(
            "stage_failed",
            operation="stage_handler",
            elapsed_seconds=round(time.monotonic() - start, 3),
            failure_type=type(exc).__name__,
        )
        raise
    else:
        _persist_state(
            attempt_state="running",
            current_operation=None,
            operation_started_at=None,
            last_operation="stage_handler",
            last_operation_state="completed",
            last_operation_at=_utc_now().isoformat(),
        )
        _record("stage_completed", operation="stage_handler", elapsed_seconds=round(time.monotonic() - start, 3))
    finally:
        _execution.reset(token)


@contextmanager
def operation_scope(
    name: str,
    *,
    timeout_seconds: float,
    provider: str | None = None,
    model: str | None = None,
    request_id: str | None = None,
    wait_log_interval: float | None = None,
    persist_state: bool = True,
) -> Iterator[Deadline]:
    ensure_active()
    parent = current_deadline()
    now = time.monotonic()
    child_expiry = now + max(0.0, float(timeout_seconds))
    if parent:
        child_expiry = min(child_expiry, parent.expires_at)
    deadline = Deadline(child_expiry)
    execution = _execution.get()
    previous_active_deadline = execution.active_operation_deadline if execution else None
    if execution:
        execution.active_operation_deadline = deadline
    token_deadline = _operation_deadline.set(deadline)
    token_name = _operation_name.set(name)
    token_request_id = _request_id.set(request_id)
    perf_start = time.perf_counter()
    stop_waiter: threading.Event | None = None
    watcher: threading.Thread | None = None

    try:
        remaining = deadline.require_remaining()
        _record("operation_started", timeout_seconds=round(remaining, 3), provider=provider, model=model, request_id=request_id)
        if persist_state:
            _persist_state(
                attempt_state="running",
                current_operation=name,
                operation_started_at=_utc_now().isoformat(),
                operation_timeout_seconds=round(remaining, 3),
                operation_deadline_at=(_utc_now() + timedelta(seconds=remaining)).isoformat(),
                progress_current=None,
                progress_total=None,
                progress_label=None,
            )

        stop_waiter = threading.Event()
        interval = wait_log_interval or (execution.wait_log_interval if execution else WAIT_LOG_INTERVAL_SECONDS)

        def report_waiting() -> None:
            while not stop_waiter.wait(max(0.01, interval)):
                _record(
                    "operation_waiting",
                    elapsed_seconds=round(time.perf_counter() - perf_start, 3),
                    remaining_seconds=round(deadline.remaining(), 3),
                    provider=provider,
                    model=model,
                    request_id=request_id,
                    meaning="waiting; operation progress is unknown",
                )

        log_context = contextvars.copy_context()
        watcher = threading.Thread(
            target=log_context.run, args=(report_waiting,), name="operation-wait-log", daemon=True
        )
        watcher.start()
        yield deadline
        ensure_active()
    except (OperationDeadlineExceeded, TimeoutError, subprocess.TimeoutExpired) as exc:
        _record("operation_timeout", elapsed_seconds=round(time.perf_counter() - perf_start, 3), provider=provider, model=model, request_id=request_id)
        if persist_state:
            _persist_state(
                current_operation=None,
                operation_started_at=None,
                operation_deadline_at=None,
                last_operation=name,
                last_operation_state="timeout",
                last_operation_at=_utc_now().isoformat(),
                progress_current=None,
                progress_total=None,
                progress_label=None,
            )
        raise
    except BaseException as exc:
        if getattr(exc, "failure_kind", None) == "timeout":
            _record("operation_timeout", elapsed_seconds=round(time.perf_counter() - perf_start, 3),
                    failure_type=type(exc).__name__, provider=provider, model=model, request_id=request_id)
            if persist_state:
                _persist_state(
                    current_operation=None,
                    operation_started_at=None,
                    operation_deadline_at=None,
                    last_operation=name,
                    last_operation_state="timeout",
                    last_operation_at=_utc_now().isoformat(),
                )
            raise
        _record(
            "operation_failed",
            elapsed_seconds=round(time.perf_counter() - perf_start, 3),
            failure_type=type(exc).__name__,
            provider=provider,
            model=model,
            request_id=request_id,
        )
        if persist_state:
            _persist_state(
                current_operation=None,
                operation_started_at=None,
                operation_deadline_at=None,
                last_operation=name,
                last_operation_state="failed",
                last_operation_at=_utc_now().isoformat(),
            )
        raise
    else:
        if persist_state:
            _persist_state(
                current_operation=None,
                operation_started_at=None,
                operation_deadline_at=None,
                last_operation=name,
                last_operation_state="completed",
                last_operation_at=_utc_now().isoformat(),
                progress_current=None,
                progress_total=None,
                progress_label=None,
            )
        _record("operation_completed", elapsed_seconds=round(time.perf_counter() - perf_start, 3), provider=provider, model=model, request_id=request_id)
    finally:
        if stop_waiter is not None:
            stop_waiter.set()
        if watcher is not None and watcher.ident is not None:
            watcher.join(timeout=0.1)
        if execution:
            execution.active_operation_deadline = previous_active_deadline
        _operation_name.reset(token_name)
        _operation_deadline.reset(token_deadline)
        _request_id.reset(token_request_id)


def retry_scheduled(*, delay_seconds: float, retry: int, max_retries: int, provider: str | None = None, model: str | None = None) -> None:
    _record("retry_scheduled", delay_seconds=round(delay_seconds, 3), retry=retry, max_retries=max_retries, provider=provider, model=model)


def set_operation_request_id(request_id: str | None) -> None:
    _request_id.set(request_id)


@contextmanager
def deadline_scope(deadline: Deadline) -> Iterator[Deadline]:
    """Install a deterministic deadline (also useful to provider adapters and tests)."""
    token = _operation_deadline.set(deadline)
    try:
        yield deadline
    finally:
        _operation_deadline.reset(token)


def sleep_with_deadline(seconds: float, *, sleep: Callable[[float], None] = time.sleep) -> None:
    ensure_active()
    deadline = current_deadline()
    if deadline and seconds >= deadline.require_remaining():
        raise OperationDeadlineExceeded("Retry delay would exceed operation deadline")
    sleep(max(0.0, seconds))
    ensure_active()


def run_subprocess(
    command: list[str],
    *,
    operation: str,
    timeout_seconds: float,
    persist_state: bool = True,
    **kwargs,
):
    """Run a blocking media subprocess within the remaining stage budget and log its wait."""
    with operation_scope(operation, timeout_seconds=timeout_seconds, persist_state=persist_state):
        effective_timeout = remaining_timeout(timeout_seconds)
        return subprocess.run(command, timeout=effective_timeout, **kwargs)
