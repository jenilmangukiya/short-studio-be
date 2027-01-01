"""Durable background worker for pipeline job execution with heartbeats,
crash recovery, and signal handling.
"""
import logging
import os
import signal
import socket
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Callable

from sqlalchemy import select

from app.db import SessionLocal
from app.models import PipelineJob, Video
from app.operations import Deadline, ExecutionContext, OperationCancelled
from app.pipeline import HANDLERS
from app.config import settings
from app.operations import execution_scope, log_operation_event
from app.steps.creative import project_pipeline_outputs
from app.video_deletion import remove_files_if_video_deleted
from .engine import (
    claim_next_job,
    complete_job,
    fail_job,
    persist_job_operation_state,
    reap_dead_jobs,
    renew_job_heartbeat,
)
from .failures import classify_failure

logger = logging.getLogger("shorts_studio.worker")


def resolve_stage_attempt_timeout(step_name: str, video: Video | None = None) -> float:
    """Select a bounded attempt budget; image work scales with its persisted storyboard."""
    if step_name == "storyboard":
        return float(settings.storyboard_stage_attempt_timeout_seconds)

    base = float(settings.pipeline_stage_attempt_timeout_seconds)
    if step_name != "images" or video is None:
        return base

    storyboard_step = next((step for step in (video.steps or []) if step.name == "storyboard"), None)
    output = storyboard_step.output if storyboard_step is not None else None
    storyboard = output.get("storyboard", output) if isinstance(output, dict) else {}
    scenes = storyboard.get("scenes", []) if isinstance(storyboard, dict) else []
    image_keys: set[str] = set()
    for scene in scenes if isinstance(scenes, list) else []:
        if not isinstance(scene, dict):
            continue
        for beat in scene.get("visual_beats") or []:
            if not isinstance(beat, dict):
                continue
            beat_id = str(beat.get("id") or "").strip()
            strategy = beat.get("image_strategy", "new_image")
            source_id = str(beat.get("source_image_id") or "").strip()
            key = source_id if strategy != "new_image" and source_id else beat_id
            if key:
                image_keys.add(key)

    max_work = min(
        max(0, int(getattr(settings, "image_max_unique_per_video", 50))),
        max(0, int(getattr(settings, "image_max_generation_attempts", 75))),
    )
    bounded_work = min(len(image_keys), max_work)
    per_image_seconds = float(settings.image_timeout_seconds) * 2.0
    return max(base, bounded_work * per_image_seconds + 60.0)


class HeartbeatThread(threading.Thread):
    """Background thread that periodically sends heartbeats to renew lease duration."""

    def __init__(
        self,
        job_id: uuid.UUID,
        lease_token: uuid.UUID,
        lease_duration: int = 60,
        interval: float = 15.0,
        stage_deadline: Deadline | None = None,
    ):
        super().__init__(daemon=True)
        self.job_id = job_id
        self.lease_token = lease_token
        self.lease_duration = lease_duration
        self.interval = interval
        self.stage_deadline = stage_deadline
        self.execution_context: ExecutionContext | None = None
        self._stop_event = threading.Event()
        self.lease_lost = threading.Event()

    def stop(self):
        self._stop_event.set()

    def set_execution_context(self, context: ExecutionContext) -> None:
        self.execution_context = context

    def run(self):
        while True:
            active_operation_deadline = (
                self.execution_context.active_operation_deadline
                if self.execution_context is not None
                else None
            )
            deadlines = [d for d in (self.stage_deadline, active_operation_deadline) if d is not None]
            wait_seconds = min([self.interval, *(d.remaining() for d in deadlines)])
            if self._stop_event.wait(max(0.0, wait_seconds)):
                break
            expired_operation = bool(
                active_operation_deadline is not None
                and active_operation_deadline.remaining() <= 0
            )
            expired_stage = bool(self.stage_deadline is not None and self.stage_deadline.remaining() <= 0)
            if expired_operation or expired_stage:
                if self.execution_context is not None:
                    self.execution_context.deadline_expired = True
                log_operation_event(
                    "heartbeat_stopped_at_operation_deadline" if expired_operation else "heartbeat_stopped_at_stage_deadline",
                    job_id=self.job_id,
                    operation="lease_heartbeat",
                    reason=(
                        "active operation deadline reached; no further lease renewal"
                        if expired_operation
                        else "stage attempt deadline reached; no further lease renewal"
                    ),
                )
                break
            try:
                with SessionLocal() as db:
                    renewed = renew_job_heartbeat(
                        db=db,
                        job_id=self.job_id,
                        lease_token=self.lease_token,
                        lease_duration_seconds=self.lease_duration,
                    )
                    if not renewed:
                        logger.warning(
                            "Heartbeat rejected for job %s: lease was lost or revoked", self.job_id
                        )
                        self.lease_lost.set()
                        break
            except Exception as e:
                logger.error("Error extending heartbeat for job %s: %s", self.job_id, e)


class QueueWorker:
    """Production worker claiming jobs transactionally via SKIP LOCKED, executing pipeline
    handlers outside DB transactions, and providing crash recovery."""

    def __init__(
        self,
        worker_id: str | None = None,
        lease_duration_seconds: int = 60,
        poll_interval_seconds: float = 1.0,
        reaper_interval_seconds: float = 30.0,
    ):
        self.worker_id = worker_id or f"worker-{socket.gethostname()}-{os.getpid()}"
        self.lease_duration = lease_duration_seconds
        self.poll_interval = poll_interval_seconds
        self.reaper_interval = reaper_interval_seconds
        self._stop_event = threading.Event()
        self._last_reap = 0.0

    def stop(self):
        """Signal worker to gracefully stop after completing current in-flight task."""
        logger.info("Worker %s stopping gracefully...", self.worker_id)
        self._stop_event.set()

    def install_signal_handlers(self):
        """Install SIGINT/SIGTERM handlers for graceful shutdown."""
        def _handle_sig(sig, frame):
            logger.info("Received shutdown signal %s", sig)
            self.stop()

        try:
            signal.signal(signal.SIGINT, _handle_sig)
            signal.signal(signal.SIGTERM, _handle_sig)
        except (ValueError, AttributeError):
            # Not in main thread or unsupported platform
            pass

    def run_once(self) -> bool:
        """Attempt to claim and execute one queued job.
        Returns True if a job was processed; False if queue was empty."""
        claim_result = None
        workload_video = None
        with SessionLocal() as db:
            claim_result = claim_next_job(
                db=db,
                worker_id=self.worker_id,
                lease_duration_seconds=self.lease_duration,
            )
            if claim_result:
                workload_video = db.scalar(
                    select(Video).where(Video.id == claim_result[0].video_id)
                )

        if not claim_result:
            return False

        job, lease_token = claim_result
        job_id = job.id
        step_name = job.step_name
        video_id = job.video_id
        attempt_timeout = resolve_stage_attempt_timeout(step_name, workload_video)
        stage_deadline = Deadline.after(attempt_timeout)
        logger.info("Worker %s claimed job %s (step: %s, attempt: %d)", self.worker_id, job_id, step_name, job.attempts)

        # 1. Start heartbeat thread to extend lease during long-running tasks
        heartbeat = HeartbeatThread(
            job_id=job_id,
            lease_token=lease_token,
            lease_duration=self.lease_duration,
            interval=max(5.0, self.lease_duration / 4),
            stage_deadline=stage_deadline,
        )
        heartbeat_started = False

        # 2. Execute step handler outside the DB transaction
        output = None
        error_msg = None
        error_exc: Exception | None = None
        try:
            with SessionLocal() as db:
                video = db.scalar(
                    select(Video).where(Video.id == video_id).execution_options(populate_existing=True)
                )
                step = next((s for s in (video.steps if video else []) if s.name == step_name), None)
                if not video or not step:
                    raise RuntimeError(f"Video {video_id} or step {step_name} not found")

                step._job_id = job_id
                step._lease_token = lease_token
                step._request_payload = job.request_payload

                prev_outputs = project_pipeline_outputs({
                    s.name: s.output for s in video.steps if s.status in ("done", "awaiting_approval") and s.output
                })

                handler = HANDLERS.get(step_name)
                if not handler:
                    raise RuntimeError(f"No handler registered for step '{step_name}'")

                def execution_was_revoked() -> str | None:
                    if heartbeat.lease_lost.is_set():
                        return "lease_lost"
                    with SessionLocal() as check_db:
                        active_job = check_db.scalar(select(PipelineJob).where(PipelineJob.id == job_id))
                        lease_expiry = active_job.lease_expires_at if active_job else None
                        if lease_expiry is not None and lease_expiry.tzinfo is None:
                            lease_expiry = lease_expiry.replace(tzinfo=timezone.utc)
                        if active_job is None or active_job.status == "cancelled":
                            return "cancelled"
                        if (
                            active_job.status != "running"
                            or active_job.lease_token != lease_token
                            or lease_expiry is None
                            or lease_expiry <= datetime.now(timezone.utc)
                        ):
                            return "lease_lost"
                        return None

                def persist_operation_state(state: dict[str, object]) -> None:
                    with SessionLocal() as state_db:
                        persisted = persist_job_operation_state(
                            state_db,
                            job_id=job_id,
                            lease_token=lease_token,
                            attempt=job.attempts,
                            operation_state=state,
                        )
                        if not persisted:
                            log_operation_event(
                                "operation_state_update_rejected",
                                video_id=video_id,
                                job_id=job_id,
                                stage=step_name,
                                attempt=job.attempts,
                                operation="operation_state_persist",
                                reason="lease or attempt changed",
                            )

                with execution_scope(
                    video_id=video_id,
                    job_id=job_id,
                    stage=step_name,
                    attempt=job.attempts,
                    timeout_seconds=attempt_timeout,
                    is_cancelled=execution_was_revoked,
                    state_sink=persist_operation_state,
                    deadline=stage_deadline,
                ) as execution_context:
                    heartbeat.set_execution_context(execution_context)
                    heartbeat.start()
                    heartbeat_started = True
                    output = handler(video, prev_outputs, step)
        except Exception as exc:  # noqa: BLE001
            error_exc = exc
            error_msg = str(exc)
            # Exception messages can contain provider payload details. Keep routine logs
            # body-free; the classified queue event and bounded job error retain context.
            logger.error(
                "Step handler failed for job %s (stage=%s, failure_type=%s)",
                job_id,
                step_name,
                type(exc).__name__,
            )
        finally:
            heartbeat.stop()
            if heartbeat_started:
                heartbeat.join(timeout=2.0)

        # 3. Finalize in short atomic transaction
        with SessionLocal() as db:
            if error_msg is not None:
                classification = classify_failure(error_exc or RuntimeError(error_msg))
                failed = fail_job(
                    db=db,
                    job_id=job_id,
                    lease_token=lease_token,
                    error_message=error_msg,
                    retryable=classification.retryable,
                    failure_kind=classification.kind,
                    max_retry_attempts=settings.queue_retryable_max_attempts,
                    retry_after_seconds=classification.retry_after_seconds,
                    max_retry_delay_seconds=settings.queue_retry_max_delay_seconds,
                )
                current_job = db.scalar(select(PipelineJob).where(PipelineJob.id == job_id))
                event = "retry_scheduled" if current_job and current_job.status == "queued" else "job_failed"
                log_operation_event(
                    event,
                    video_id=video_id,
                    job_id=job_id,
                    stage=step_name,
                    attempt=job.attempts,
                    operation="queue_finalize",
                    failure_kind=classification.kind,
                    retryable=classification.retryable,
                    retry_after_seconds=classification.retry_after_seconds,
                    persisted=failed,
                )
            else:
                completed = complete_job(
                    db=db,
                    job_id=job_id,
                    lease_token=lease_token,
                    output=output or {},
                )
                if not completed:
                    logger.warning("Job %s could not be marked completed: lease expired or revoked", job_id)
                    log_operation_event(
                        "late_result_discarded",
                        video_id=video_id,
                        job_id=job_id,
                        stage=step_name,
                        attempt=job.attempts,
                        operation="queue_finalize",
                        reason="lease fencing rejected result",
                    )
            remove_files_if_video_deleted(db, video_id)

        return True

    def run(self):
        """Continuous execution loop."""
        logger.info("Worker %s started. Polling for jobs...", self.worker_id)
        self.install_signal_handlers()

        while not self._stop_event.is_set():
            # Periodic dead-job reaper check
            now = time.time()
            if now - self._last_reap >= self.reaper_interval:
                self._last_reap = now
                try:
                    with SessionLocal() as db:
                        reaped = reap_dead_jobs(db)
                        if reaped > 0:
                            logger.info("Reaper recovered %d dead jobs", reaped)
                except Exception as e:
                    logger.error("Error running dead-job reaper: %s", e)

            # Process job
            try:
                processed = self.run_once()
                if not processed:
                    # Queue is empty, pause briefly
                    self._stop_event.wait(self.poll_interval)
            except Exception as e:
                logger.error("Worker loop exception: %s", e)
                self._stop_event.wait(self.poll_interval)

        logger.info("Worker %s stopped cleanly.", self.worker_id)
