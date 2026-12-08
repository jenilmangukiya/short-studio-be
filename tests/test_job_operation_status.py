"""Serialization and freshness contract for the jobs polling endpoint."""

import uuid
from datetime import datetime, timedelta, timezone

from app.models import PipelineJob
from app.routers.videos import _serialize_job_status


def _job(now: datetime, **overrides) -> PipelineJob:
    fields = {
        "id": uuid.uuid4(),
        "video_id": uuid.uuid4(),
        "step_name": "render",
        "status": "running",
        "run_all": False,
        "attempts": 2,
        "max_attempts": 3,
        "scheduled_at": now - timedelta(seconds=12),
        "started_at": now - timedelta(seconds=12),
        "worker_id": "worker-test",
        "lease_token": uuid.uuid4(),
        "last_heartbeat_at": now - timedelta(seconds=3),
        "lease_expires_at": now + timedelta(seconds=30),
        "error": "previous attempt timed out",
        "operation_state": {
            "attempt_state": "running",
            "attempt": 2,
            "attempt_started_at": (now - timedelta(seconds=12)).isoformat(),
            "stage_deadline_at": (now + timedelta(seconds=18)).isoformat(),
            "current_operation": "render.encode_scenes",
            "operation_started_at": (now - timedelta(seconds=6)).isoformat(),
            "operation_deadline_at": (now + timedelta(seconds=14)).isoformat(),
            "progress_current": 4,
            "progress_total": 10,
            "progress_label": "rendered scenes",
            "last_progress_at": (now - timedelta(seconds=2)).isoformat(),
            "previous_attempt_error": "previous attempt timed out",
            "previous_failure_code": "timeout",
            "attempt_error": None,
        },
    }
    fields.update(overrides)
    return PipelineJob(**fields)


def test_running_job_serialization_separates_operation_from_heartbeat():
    now = datetime.now(timezone.utc)
    result = _serialize_job_status(_job(now), now=now)

    assert result.attempt_state == "running"
    assert result.current_operation == "render.encode_scenes"
    assert result.operation_elapsed_seconds == 6
    assert result.remaining_deadline_seconds == 14
    assert (result.progress_current, result.progress_total) == (4, 10)
    assert result.heartbeat_fresh is True
    assert result.heartbeat_age_seconds == 3
    assert result.attempt_error is None
    assert result.previous_attempt_error == "previous attempt timed out"
    assert result.previous_failure_code == "timeout"


def test_expired_deadline_and_heartbeat_are_visible_independently():
    now = datetime.now(timezone.utc)
    job = _job(now)
    job.operation_state["operation_deadline_at"] = (now - timedelta(seconds=1)).isoformat()
    job.lease_expires_at = now - timedelta(seconds=1)
    result = _serialize_job_status(job, now=now)

    assert result.attempt_state == "deadline_exceeded"
    assert result.heartbeat_fresh is False
    assert result.remaining_deadline_seconds == 0


def test_retry_and_terminal_failures_serialize_classified_attempt_state():
    now = datetime.now(timezone.utc)
    queued = _job(now, status="queued")
    queued.operation_state.update(
        attempt_state="retry_scheduled",
        failure_code="rate_limited",
        attempt_error="provider requested a delay",
    )
    queued_result = _serialize_job_status(queued, now=now)
    assert queued_result.attempt_state == "retry_scheduled"
    assert queued_result.retry_scheduled_at == queued.scheduled_at
    assert queued_result.failure_code == "rate_limited"
    assert queued_result.attempt_error == "provider requested a delay"

    failed = _job(now, status="dead_letter")
    failed.operation_state.update(
        attempt_state="failed",
        failure_code="configuration",
        attempt_error="provider credentials are invalid",
    )
    failed_result = _serialize_job_status(failed, now=now)
    assert failed_result.attempt_state == "failed"
    assert failed_result.failure_code == "configuration"
    assert failed_result.attempt_error == "provider credentials are invalid"


def test_cancelled_and_superseded_attempt_states_are_distinct():
    now = datetime.now(timezone.utc)
    cancelled = _job(now, status="cancelled")
    cancelled.operation_state.update(attempt_state="cancelled", failure_code="cancelled")
    superseded = _job(now, status="cancelled")
    superseded.operation_state.update(attempt_state="superseded", failure_code="superseded")

    assert _serialize_job_status(cancelled, now=now).attempt_state == "cancelled"
    assert _serialize_job_status(superseded, now=now).attempt_state == "superseded"
