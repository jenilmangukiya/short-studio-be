"""Deterministic operation deadline, retry, cancellation and logging tests."""

import logging
import time
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from app.llm.base import BaseLLM
from app.llm.openai import OpenAILLM
from app.llm.gemini import GeminiLLM
from app.operations import (
    Deadline,
    OperationCancelled,
    OperationDeadlineExceeded,
    deadline_scope,
    current_deadline,
    ensure_active,
    execution_scope,
    operation_scope,
    report_progress,
)
from app.queue.failures import classify_failure
from app.queue.worker import HeartbeatThread
from app.queue.worker import resolve_stage_attempt_timeout
from app.llm.exceptions import LLMConfigError, LLMRateLimitError, LLMTimeoutError, LLMValidationError


class TinyOutput(BaseModel):
    value: str


class CorrectingLLM(BaseLLM):
    def __init__(self):
        super().__init__("fake", operation_timeout_seconds=60)
        self.calls = 0

    @property
    def provider_name(self):
        return "fake"

    def _execute_text(self, prompt, system_prompt):
        return "ok", 1, 1, None, "stop"

    def _execute_structured(self, prompt, response_model, system_prompt):
        self.calls += 1
        if self.calls == 1:
            return {"unexpected": True}, 1, 1, None, "stop"
        return {"value": "valid"}, 1, 1, None, "stop"


def test_openai_application_retry_is_single_owner_and_deadline_caps_retry(monkeypatch, caplog):
    llm = OpenAILLM("fake", api_key="test-only", timeout_seconds=40)
    now = [0.0]
    deadline = Deadline.after(40, clock=lambda: now[0])
    calls = []
    monkeypatch.setattr("app.llm.openai.random.random", lambda: 0.0)
    monkeypatch.setattr("app.llm.openai.sleep_with_deadline", lambda delay: now.__setitem__(0, now[0] + delay))

    def request(timeout):
        calls.append(timeout)
        if len(calls) == 1:
            now[0] += 8.4
            raise TimeoutError("fake timeout")
        return "success"

    with caplog.at_level(logging.INFO, logger="shorts_studio.operation"):
        with deadline_scope(deadline):
            assert llm._call_with_retry("fake request", request) == "success"

    assert len(calls) == 2
    assert calls[0] == 40
    assert calls[1] == pytest.approx(31.1, abs=1e-6)
    assert '"event": "retry_scheduled"' in caplog.text


def test_openai_retry_is_not_started_without_minimum_request_budget(monkeypatch):
    llm = OpenAILLM("fake", api_key="test-only", timeout_seconds=300)
    now = [0.0]
    calls = []
    monkeypatch.setattr("app.llm.openai.random.random", lambda: 0.0)
    monkeypatch.setattr("app.llm.openai.sleep_with_deadline", lambda delay: now.__setitem__(0, now[0] + delay))

    def request(timeout):
        calls.append(timeout)
        now[0] += 10.0
        raise TimeoutError("fake timeout")

    with deadline_scope(Deadline.after(40, clock=lambda: now[0])):
        with pytest.raises(LLMTimeoutError):
            llm._call_with_retry("fake request", request)

    assert calls == [40.0]


def test_storyboard_request_timeout_obeys_shorter_operation_and_stage_deadlines():
    llm = OpenAILLM("fake", api_key="test-only", timeout_seconds=300, operation_timeout_seconds=360)

    with execution_scope(video_id="v", job_id="j", stage="storyboard", attempt=1, timeout_seconds=600):
        with operation_scope("storyboard.llm", timeout_seconds=360):
            from app.operations import request_timeout_with_budget

            assert request_timeout_with_budget(llm.timeout_seconds) == 300
            assert llm.operation_timeout_seconds == 360
            with operation_scope("storyboard.llm.nested", timeout_seconds=90):
                assert request_timeout_with_budget(llm.timeout_seconds) <= 90

    with execution_scope(video_id="v", job_id="j", stage="storyboard", attempt=1, timeout_seconds=180):
        with operation_scope("storyboard.llm", timeout_seconds=360):
            from app.operations import request_timeout_with_budget

            assert request_timeout_with_budget(llm.timeout_seconds) <= 180


def test_structured_validation_correction_is_skipped_when_budget_is_exhausted(monkeypatch):
    class NearlyExpiredLLM(CorrectingLLM):
        def _execute_structured(self, prompt, response_model, system_prompt):
            self.calls += 1
            return {"unexpected": True}, 1, 1, None, "stop"

    def insufficient_budget(_seconds):
        raise OperationDeadlineExceeded("Insufficient operation/stage budget")

    monkeypatch.setattr("app.llm.base.request_timeout_with_budget", insufficient_budget)
    llm = NearlyExpiredLLM()
    with pytest.raises(OperationDeadlineExceeded, match="Insufficient operation/stage budget"):
        llm.generate_structured("safe prompt", TinyOutput)
    assert llm.calls == 1


def test_openai_timeout_error_preserves_only_sanitized_httpx_subtype():
    import httpx
    import openai

    llm = OpenAILLM("fake", api_key="test-only", timeout_seconds=300)
    wrapped = openai.APITimeoutError(request=httpx.Request("POST", "https://api.openai.com/v1/chat/completions"))
    wrapped.__cause__ = httpx.ReadTimeout("sensitive URL and transport details")

    now = [0.0]

    def timeout_request(_timeout):
        now[0] += 1.0
        raise wrapped

    with deadline_scope(Deadline.after(31, clock=lambda: now[0])):
        with pytest.raises(LLMTimeoutError) as exc_info:
            llm._call_with_retry("fake request", timeout_request)

    assert "httpx.ReadTimeout" in str(exc_info.value)
    assert "sensitive URL" not in str(exc_info.value)


def test_no_provider_request_starts_after_deadline(monkeypatch):
    llm = OpenAILLM("fake", api_key="test-only", timeout_seconds=10)
    now = [5.0]
    calls = []
    with deadline_scope(Deadline.after(0, clock=lambda: now[0])):
        with pytest.raises(OperationDeadlineExceeded):
            llm._call_with_retry("expired", lambda timeout: calls.append(timeout))
    assert calls == []


def test_operation_scope_resets_context_when_setup_expires(monkeypatch):
    def expired(_self):
        raise OperationDeadlineExceeded("expired during operation setup")

    monkeypatch.setattr(Deadline, "require_remaining", expired)
    with pytest.raises(OperationDeadlineExceeded, match="expired during operation setup"):
        with operation_scope("fake.setup", timeout_seconds=1):
            pytest.fail("operation body must not start")
    assert current_deadline() is None


def test_openai_sdk_retries_disabled(monkeypatch):
    import openai

    captured = {}

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(openai, "OpenAI", FakeClient)
    llm = OpenAILLM("fake", api_key="not-a-real-key")
    llm._get_client()
    assert captured["max_retries"] == 0


def test_gemini_sdk_retries_and_automatic_continuation_are_bounded(monkeypatch):
    import google.genai

    captured = {}

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def close(self):
            pass

    monkeypatch.setattr(google.genai, "Client", FakeClient)
    llm = GeminiLLM("fake", api_key="test-only")
    llm._get_client(timeout_seconds=2.5)
    config = llm._build_config(response_model=TinyOutput)
    assert captured["http_options"]["timeout"] == 2500
    assert captured["http_options"]["retry_options"]["attempts"] == 1
    assert config.automatic_continuation is False


def test_structured_schema_correction_stays_bounded_to_one(monkeypatch):
    llm = CorrectingLLM()
    result = llm.generate_structured("safe prompt", TinyOutput)
    assert result.output.value == "valid"
    assert llm.calls == 2


def test_cancelled_or_revoked_execution_prevents_next_operation():
    cancelled = [False]
    with execution_scope(
        video_id="video", job_id="job", stage="storyboard", attempt=1,
        timeout_seconds=30, is_cancelled=lambda: cancelled[0], wait_log_interval=0.01,
    ):
        cancelled[0] = True
        with pytest.raises(OperationCancelled):
            ensure_active()
        cancelled[0] = False


def test_waiting_log_distinguishes_unknown_provider_progress(caplog):
    with caplog.at_level(logging.INFO, logger="shorts_studio.operation"):
        with operation_scope("fake.blocking_call", timeout_seconds=1, wait_log_interval=0.01):
            time.sleep(0.03)
    assert '"event": "operation_waiting"' in caplog.text
    assert "operation progress is unknown" in caplog.text


def test_operation_failure_log_omits_exception_body(caplog):
    with caplog.at_level(logging.INFO, logger="shorts_studio.operation"):
        with pytest.raises(RuntimeError):
            with operation_scope("fake.provider_call", timeout_seconds=1):
                raise RuntimeError("private prompt and response body")
    assert '"event": "operation_failed"' in caplog.text
    assert "private prompt and response body" not in caplog.text


def test_operation_state_transitions_and_coarse_progress_counts():
    states = []
    with execution_scope(
        video_id="video",
        job_id="job",
        stage="images",
        attempt=2,
        timeout_seconds=60,
        state_sink=states.append,
    ):
        with operation_scope("images.prepare", timeout_seconds=30):
            pass
        report_progress("images.process_beats", 0, 20, force=True)
        report_progress("images.process_beats", 1, 20)
        report_progress("images.process_beats", 2, 20)
        report_progress("images.process_beats", 20, 20, force=True)

    assert any(s.get("current_operation") == "images.prepare" for s in states)
    assert any(s.get("last_operation_state") == "completed" for s in states)
    progress_states = [s for s in states if s.get("progress_total") == 20]
    assert progress_states
    assert progress_states[-1]["progress_current"] == 20
    assert progress_states[-1]["attempt"] == 2
    assert states[-1]["attempt_state"] == "running"


def test_heartbeat_stops_renewing_when_stage_deadline_expires(caplog):
    heartbeat = HeartbeatThread(
        job_id="job-id",
        lease_token="lease-token",
        interval=60,
        stage_deadline=Deadline(expires_at=1.0, clock=lambda: 2.0),
    )
    with caplog.at_level(logging.INFO, logger="shorts_studio.operation"):
        heartbeat.run()
    assert not heartbeat.is_alive()
    assert not heartbeat.lease_lost.is_set()
    assert '"event": "heartbeat_stopped_at_stage_deadline"' in caplog.text


def test_heartbeat_stops_renewing_when_shorter_operation_deadline_expires(caplog):
    stage_deadline = Deadline(expires_at=100.0, clock=lambda: 2.0)
    contexts = []
    with pytest.raises(OperationDeadlineExceeded):
        with execution_scope(
            video_id="video",
            job_id="job",
            stage="voiceover",
            attempt=1,
            timeout_seconds=30,
            deadline=stage_deadline,
        ) as context:
            contexts.append(context)
            context.active_operation_deadline = Deadline(expires_at=1.0, clock=lambda: 2.0)
            heartbeat = HeartbeatThread(
                job_id="job-id",
                lease_token="lease-token",
                interval=60,
                stage_deadline=stage_deadline,
            )
            heartbeat.set_execution_context(context)
            with caplog.at_level(logging.INFO, logger="shorts_studio.operation"):
                heartbeat.run()
            assert not heartbeat.lease_lost.is_set()
    assert contexts[0].deadline_expired is True
    assert '"event": "heartbeat_stopped_at_operation_deadline"' in caplog.text


def test_image_stage_budget_scales_to_storyboard_workload_and_respects_safety_ceilings(monkeypatch):
    from app.config import settings

    beats = [{"id": f"beat_{i}", "image_strategy": "new_image"} for i in range(1, 51)]
    video = SimpleNamespace(steps=[SimpleNamespace(
        name="storyboard", output={"storyboard": {"scenes": [{"visual_beats": beats}]}}
    )])
    monkeypatch.setattr(settings, "image_timeout_seconds", 120.0)
    monkeypatch.setattr(settings, "image_max_unique_per_video", 50)
    monkeypatch.setattr(settings, "image_max_generation_attempts", 75)
    assert resolve_stage_attempt_timeout("images", video) == 12060.0

    monkeypatch.setattr(settings, "image_max_unique_per_video", 4)
    assert resolve_stage_attempt_timeout("images", video) == 1020.0
    assert resolve_stage_attempt_timeout("render", video) == settings.pipeline_stage_attempt_timeout_seconds


@pytest.mark.parametrize(
    ("error", "kind", "retryable"),
    [
        (LLMRateLimitError("limited", retry_after_seconds=12), "rate_limited", True),
        (LLMConfigError("bad credentials"), "configuration", False),
        (LLMValidationError("invalid schema"), "validation", False),
        (OperationCancelled("lease lost"), "lease_lost", False),
    ],
)
def test_failure_categories_are_distinct(error, kind, retryable):
    result = classify_failure(error)
    assert (result.kind, result.retryable) == (kind, retryable)
