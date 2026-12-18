"""PostgreSQL-backed transactional queue engine using SKIP LOCKED.
Guarantees atomic enqueuing, exactly-once claiming, heartbeat lease tracking,
and dead-letter crash recovery.
"""
import uuid
import hashlib
import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models import PipelineJob, Video, VideoStep
from app.config import settings
from app.pipeline import HANDLERS, PipelineError, record_revision
from app.steps.creative import creative_components_from_steps
from app.styles import canonical_snapshot_hash


class QueueError(Exception):
    pass


class JobConflictError(QueueError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _set_attempt_state(job: PipelineJob, attempt_state: str, **fields: object) -> None:
    state = dict(job.operation_state or {})
    state.update(fields)
    state["attempt_state"] = attempt_state
    state["updated_at"] = _now().isoformat()
    if attempt_state not in ("running",):
        state["current_operation"] = None
        state["operation_started_at"] = None
        state["operation_deadline_at"] = None
        state["progress_current"] = None
        state["progress_total"] = None
        state["progress_label"] = None
    job.operation_state = state


def _restore_image_edit_stage(video: Video | None, step: VideoStep | None, request: dict) -> None:
    """Return a failed edit to its prior status unless style changed while it ran."""
    if video is None or step is None:
        return
    expected_style_hash = request.get("visual_style_snapshot_hash")
    if expected_style_hash is not None and canonical_snapshot_hash(getattr(video, "visual_style_snapshot", None)) != expected_style_hash:
        step.status = "stale"
        video.status = "in_progress"
        return
    previous = request.get("previous_images_status", "done")
    step.status = previous if previous in ("done", "awaiting_approval") else "done"
    video.status = request.get("previous_video_status", "in_progress")


def enqueue_step_job(
    db: Session,
    video_id: uuid.UUID,
    step_name: str,
    run_all: bool = False,
    max_attempts: int = 3,
    allow_self_awaiting_approval: bool = False,
    request_payload: dict | None = None,
) -> PipelineJob:
    """Atomically claim a step and enqueue a background execution job.
    Ensures that step status updates and job persistence commit in the exact same transaction."""
    video = db.scalar(
        select(Video).where(Video.id == video_id).with_for_update().execution_options(populate_existing=True)
    )
    if not video or not video.steps:
        raise PipelineError("Video not started yet")

    target_step = next((s for s in video.steps if s.name == step_name), None)
    if not target_step:
        raise PipelineError(f"Step '{step_name}' not found on video")

    if step_name in ("render", "subtitles", "subtitle"):
        active_image_jobs = db.scalars(select(PipelineJob).where(
            PipelineJob.video_id == video_id,
            PipelineJob.step_name == "images",
            PipelineJob.status.in_(["queued", "running"]),
        )).all()
        if any(isinstance(job.request_payload, dict) and job.request_payload.get("kind") == "image_edit" for job in active_image_jobs):
            raise PipelineError("Cannot render while an image edit is queued or running")

    # Gatekeeping check: cannot enqueue next step if any preceding step is awaiting approval
    for s in video.steps:
        if s.status == "awaiting_approval":
            if allow_self_awaiting_approval and s.position >= target_step.position:
                continue
            raise PipelineError(f"Step '{s.name}' is awaiting approval before advancing")

    # Phase 3F.1 Guard: never allow render/subtitles while storyboard audio intentions are stale
    if step_name in ("render", "subtitles", "subtitle"):
        sb_step = next((s for s in video.steps if s.name == "storyboard"), None)
        if sb_step is not None:
            sb_meta = (
                sb_step.output.get("meta")
                if isinstance(sb_step.output, dict) and isinstance(sb_step.output.get("meta"), dict)
                else {}
            )
            if sb_meta.get("audio_direction_stale") is True or sb_step.status == "stale":
                raise PipelineError(
                    "Cannot enqueue render or subtitles while storyboard audio intentions are stale "
                    "after a Video Bible audio_direction update. Regenerate audio intentions first."
                )

    # Targeted image edits serialize with every other operation on the video.
    if isinstance(request_payload, dict) and request_payload.get("kind") == "image_edit":
        active_video_job = db.scalar(select(PipelineJob).where(
            PipelineJob.video_id == video_id,
            PipelineJob.status.in_(["queued", "running"]),
        ))
        if active_video_job:
            raise JobConflictError("Another video operation is active; wait before editing an image")

    # Check for active running or queued job for this step or video
    existing_job = db.scalar(
        select(PipelineJob).where(
            PipelineJob.video_id == video_id,
            PipelineJob.step_name == step_name,
            PipelineJob.status.in_(["queued", "running"]),
        )
    )
    if existing_job:
        raise JobConflictError(f"An active job already exists for step '{step_name}' (status: {existing_job.status})")

    # Atomic state transition
    target_step.status = "running"
    target_step.error = None
    target_step.started_at = _now()
    video.status = "in_progress"

    job = PipelineJob(
        video_id=video_id,
        step_name=step_name,
        status="queued",
        run_all=run_all,
        attempts=0,
        max_attempts=max_attempts,
        scheduled_at=_now(),
        request_payload=request_payload,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def claim_next_job(
    db: Session,
    worker_id: str,
    lease_duration_seconds: int = 60,
) -> tuple[PipelineJob, uuid.UUID] | None:
    """Atomically claim the next queued job ready for execution using SELECT FOR UPDATE SKIP LOCKED.
    Returns (job, lease_token) where lease_token serves as a fencing token preventing expired
    workers from writing output after their lease has been revoked."""
    now = _now()

    # Query with skip_locked for PostgreSQL; standard with_for_update for SQLite fallback
    is_sqlite = db.bind is not None and db.bind.dialect.name == "sqlite"
    select_stmt = (
        select(PipelineJob)
        .where(
            PipelineJob.status == "queued",
            PipelineJob.scheduled_at <= now,
        )
        .order_by(PipelineJob.scheduled_at.asc())
        .limit(1)
    )

    if not is_sqlite:
        select_stmt = select_stmt.with_for_update(skip_locked=True)
    else:
        select_stmt = select_stmt.with_for_update()

    job = db.scalar(select_stmt)
    if not job:
        return None

    # Issue unique fencing token and extend lease
    lease_token = uuid.uuid4()
    previous_state = dict(job.operation_state or {})
    previous_error = previous_state.get("attempt_error") or job.error
    previous_failure_code = previous_state.get("failure_code")
    job.status = "running"
    job.attempts += 1
    job.started_at = now
    job.last_heartbeat_at = now
    job.lease_expires_at = now + timedelta(seconds=lease_duration_seconds)
    job.worker_id = worker_id
    job.lease_token = lease_token
    job.operation_state = {
        "attempt_state": "running",
        "attempt": job.attempts,
        "attempt_started_at": now.isoformat(),
        "current_operation": "stage_processing",
        "operation_started_at": now.isoformat(),
        "previous_attempt_error": previous_error,
        "previous_failure_code": previous_failure_code,
        "failure_code": None,
        "attempt_error": None,
        "updated_at": now.isoformat(),
    }
    # Keep the legacy error field clear for this active attempt. Its prior value is
    # retained above for the richer status contract.
    job.error = None

    db.commit()
    db.refresh(job)
    return job, lease_token


def renew_job_heartbeat(
    db: Session,
    job_id: uuid.UUID,
    lease_token: uuid.UUID,
    lease_duration_seconds: int = 60,
) -> bool:
    """Atomic heartbeat renewal. Verifies the fencing lease token.
    Returns True if extended; False if the lease expired and was revoked."""
    now = _now()
    stmt = (
        update(PipelineJob)
        .where(
            PipelineJob.id == job_id,
            PipelineJob.lease_token == lease_token,
            PipelineJob.status == "running",
            PipelineJob.lease_expires_at > now,
        )
        .execution_options(synchronize_session=False)
        .values(
            last_heartbeat_at=now,
            lease_expires_at=now + timedelta(seconds=lease_duration_seconds),
        )
    )
    res = db.execute(stmt)
    db.commit()
    return bool(res.rowcount and res.rowcount > 0)


def persist_job_operation_state(
    db: Session,
    job_id: uuid.UUID,
    lease_token: uuid.UUID,
    attempt: int,
    operation_state: dict,
) -> bool:
    """Persist coarse telemetry only for the currently leased attempt."""
    res = db.execute(
        update(PipelineJob)
        .where(
            PipelineJob.id == job_id,
            PipelineJob.status == "running",
            PipelineJob.lease_token == lease_token,
            PipelineJob.attempts == attempt,
            PipelineJob.lease_expires_at > _now(),
        )
        .execution_options(synchronize_session=False)
        .values(operation_state=operation_state)
    )
    db.commit()
    return bool(res.rowcount and res.rowcount > 0)


def complete_job(
    db: Session,
    job_id: uuid.UUID,
    lease_token: uuid.UUID,
    output: dict,
) -> bool:
    """Complete a job and apply step status transitions with Phase 4 gatekeeping.
    Fails safely if the worker's lease expired before completion."""
    now = _now()
    # 1. Lookup job metadata without holding locks to determine aggregate root
    target_video_id = db.scalar(
        select(PipelineJob.video_id).where(
            PipelineJob.id == job_id,
            PipelineJob.lease_token == lease_token,
            PipelineJob.status == "running",
            PipelineJob.lease_expires_at > now,
        )
    )
    if not target_video_id:
        return False

    # 2. Strict lock hierarchy: Acquire Video lock FIRST
    from ..db import acquire_video_publication_lock
    video = acquire_video_publication_lock(db, target_video_id)
    if not video:
        return False

    # 3. Acquire PipelineJob lock SECOND
    job = db.scalar(
        select(PipelineJob)
        .where(
            PipelineJob.id == job_id,
            PipelineJob.lease_token == lease_token,
            PipelineJob.status == "running",
            PipelineJob.lease_expires_at > now,
        )
        .with_for_update()
    )
    if not job:
        # Fencing token revoked! An expired lease was recovered by another worker
        return False

    step = next((s for s in video.steps if s.name == job.step_name), None)
    if not step:
        return False

    # Check if a newer job exists for this step
    newer_job = db.scalar(
        select(PipelineJob).where(
            PipelineJob.video_id == job.video_id,
            PipelineJob.step_name == job.step_name,
            PipelineJob.id != job.id,
            PipelineJob.scheduled_at >= job.scheduled_at,
            PipelineJob.status.in_(["queued", "running", "completed"]),
        )
    )

    # Unified creative output is the authority for every downstream artifact.
    # Never publish a result after that package has been invalidated or superseded.
    if job.step_name == "creative" and (step.status == "stale" or newer_job is not None):
        job.status = "cancelled"
        _set_attempt_state(job, "superseded", failure_code="superseded")
        job.finished_at = now
        job.lease_token = None
        job.lease_expires_at = None
        db.commit()
        return False

    output_meta = (
        output.get("meta")
        if isinstance(output, dict) and isinstance(output.get("meta"), dict)
        else {}
    )
    is_image_edit = bool(job.step_name == "images" and isinstance(job.request_payload, dict) and job.request_payload.get("kind") == "image_edit")
    is_audio_plan_only = bool(job.step_name == "storyboard" and output_meta.get("audio_plan_only") is True)

    # Phase 3F.1 Concurrency Protection for AI audio-only planning regeneration
    if is_audio_plan_only:
        from app.audio.ai_planner import (
            compute_audio_direction_hash,
            compute_storyboard_visual_context_hash,
        )

        vb_step = next((s for s in video.steps if s.name == "video_bible"), None)
        script_data, _ = creative_components_from_steps(video.steps)
        curr_ad_hash = compute_audio_direction_hash(
            vb_step.output if (vb_step and isinstance(vb_step.output, dict)) else None
        )
        curr_vis_hash = compute_storyboard_visual_context_hash(
            step.output if isinstance(step.output, dict) else None,
            {"script": script_data} if script_data else None,
        )
        out_ad_hash = output_meta.get("audio_direction_hash")
        out_vis_hash = output_meta.get("storyboard_visual_context_hash")

        if (
            step.status == "stale"
            or newer_job is not None
            or (out_ad_hash is not None and out_ad_hash != curr_ad_hash)
            or (out_vis_hash is not None and out_vis_hash != curr_vis_hash)
        ):
            job.status = "cancelled"
            _set_attempt_state(job, "superseded", failure_code="superseded")
            job.finished_at = now
            job.lease_token = None
            job.lease_expires_at = None
            db.commit()
            return False

    # Phase 4B Concurrency Protection: Reject stale jobs from overwriting current state
    if job.step_name in ("images", "render", "subtitles", "subtitle"):
        curr_snap_hash = canonical_snapshot_hash(getattr(video, "visual_style_snapshot", None))
        curr_style_id = getattr(video, "visual_style_id", None)

        out_snap_hash = output_meta.get("visual_style_snapshot_hash")
        out_style_id = output_meta.get("visual_style_id")

        is_stale = False
        if step.status == "stale":
            is_stale = True
        elif out_snap_hash is not None and out_snap_hash != curr_snap_hash:
            is_stale = True
        elif out_style_id is not None and out_style_id != curr_style_id:
            is_stale = True
        elif newer_job is not None:
            is_stale = True

        # Phase 3E Concurrency Protection: reject outdated render/audio job if storyboard audio plan changed concurrently
        if not is_stale and job.step_name == "render":
            expected_image_fingerprint = output_meta.get("image_revision_fingerprint")
            if expected_image_fingerprint is not None:
                images_step = next((s for s in video.steps if s.name == "images"), None)
                image_items = (((images_step.output or {}).get("images") or {}).get("items") or []) if images_step and isinstance(images_step.output, dict) else []
                current_image_fingerprint = hashlib.sha256(json.dumps(
                    sorted((str(it.get("beat_id") or it.get("id") or it.get("index")), str(it.get("image_revision_id") or it.get("file") or "")) for it in image_items if isinstance(it, dict)),
                    separators=(",", ":"),
                ).encode("utf-8")).hexdigest()
                if current_image_fingerprint != expected_image_fingerprint:
                    is_stale = True
        if not is_stale and job.step_name == "render":
            out_audio_hash = output_meta.get("audio_plan_identity_hash")
            if out_audio_hash is not None:
                from app.audio.remux import compute_audio_plan_identity_hash
                sb_step = next((s for s in video.steps if s.name == "storyboard"), None)
                curr_audio_hash = compute_audio_plan_identity_hash(
                    sb_step.output if (sb_step and isinstance(sb_step.output, dict)) else None
                )
                if curr_audio_hash != out_audio_hash:
                    is_stale = True

        if is_stale:
            job.status = "cancelled"
            _set_attempt_state(job, "superseded", failure_code="superseded")
            job.finished_at = now
            job.lease_token = None
            job.lease_expires_at = None
            db.commit()
            return False

    if is_image_edit:
        from sqlalchemy.orm.attributes import flag_modified
        current = step.output if isinstance(step.output, dict) else {}
        items_block = current.get("images") if isinstance(current.get("images"), dict) else {}
        items = list(items_block.get("items") or [])
        edit_data = output.get("_image_edit_result") if isinstance(output, dict) else None
        if not isinstance(edit_data, dict):
            return False
        target = next((it for it in items if it.get("beat_id") == job.request_payload.get("target_beat_id") or it.get("id") == job.request_payload.get("target_beat_id")), None)
        target_revision = target.get("image_revision_id") if target else None
        if target and not target_revision and target.get("file"):
            from pathlib import Path
            try:
                storage_root = Path(settings.storage_dir).resolve()
                source_path = (storage_root / target["file"]).resolve()
                if not source_path.is_relative_to(storage_root / str(video.id)):
                    raise ValueError("unsafe image path")
                target_revision = hashlib.sha256(source_path.read_bytes()).hexdigest()
            except OSError:
                target_revision = None
        if not target or target_revision != job.request_payload.get("expected_image_revision") or target.get("file") != job.request_payload.get("source_file"):
            job.status = "cancelled"
            _set_attempt_state(job, "superseded", failure_code="image_revision_changed")
            job.finished_at = now
            job.lease_token = None
            job.lease_expires_at = None
            _restore_image_edit_stage(video, step, job.request_payload)
            step.error = "Image edit superseded because the target revision changed"
            db.commit()
            return False
        if canonical_snapshot_hash(getattr(video, "visual_style_snapshot", None)) != job.request_payload.get("visual_style_snapshot_hash"):
            job.status = "cancelled"
            _set_attempt_state(job, "superseded", failure_code="visual_style_changed")
            job.finished_at = now
            job.lease_token = None
            job.lease_expires_at = None
            step.status = "stale"
            step.error = "Image edit superseded because the visual style changed"
            video.status = "in_progress"
            db.commit()
            return False
        updated = dict(edit_data["item"])
        items[items.index(target)] = updated
        new_output = dict(current)
        new_output["images"] = {**items_block, "items": items}
        new_output["meta"] = {**(current.get("meta") or {}), "image_edit_job_id": str(job.id)}
        record_revision(db=db, step=step, output=current, change_summary=f"Before editing image for {job.request_payload.get('target_beat_id')}", user_prompt=None)
        step.output = new_output
        flag_modified(step, "output")
        # Image edits change only visual deliverables. Keep storyboard, audio plan, voiceover and alignment.
        for downstream in video.steps:
            if downstream.name in ("render", "subtitles", "subtitle"):
                downstream.status = "stale"
        video.output_path = None
        step.error = None
        step.finished_at = now
        channel_settings = getattr(video.channel, "settings", {}) or {}
        require_approval = channel_settings.get("require_approval", True)
        step.status = "awaiting_approval" if require_approval else "done"
        video.status = "in_progress"
        job.status = "completed"
        _set_attempt_state(job, "completed", completed_at=now.isoformat())
        job.finished_at = now
        job.lease_token = None
        job.lease_expires_at = None
        db.commit()
        return True

    # Apply step output and save version revision
    from sqlalchemy.orm.attributes import flag_modified

    if is_audio_plan_only and isinstance(step.output, dict):
        # Snapshot previous storyboard before overwriting with newly generated audio plan
        prev_clean = {k: v for k, v in step.output.items() if k != "_pending_audio_plan_regeneration"}
        record_revision(
            db=db,
            step=step,
            output=prev_clean,
            change_summary="Snapshot before AI audio-only planning regeneration",
            user_prompt=step.user_prompt,
        )

    step.output = output
    flag_modified(step, "output")
    step.error = None
    step.finished_at = now

    if is_audio_plan_only:
        summary = (
            output_meta.get("audio_plan_change_summary")
            or "AI audio-only planning regeneration"
        )
    else:
        summary = f"Generation with prompt: {step.user_prompt}" if step.user_prompt else "Initial generation"

    record_revision(
        db=db,
        step=step,
        output=step.output,
        change_summary=summary,
        user_prompt=step.user_prompt,
    )

    if is_audio_plan_only:
        # Invalidate ONLY soundtrack-dependent downstream steps (render, subtitles) while
        # preserving images, voiceover, and subtitles visual_provenance for lossless remux!
        for s in video.steps:
            if s.name in ("render", "subtitles", "subtitle") and s.status in ("done", "awaiting_approval", "running"):
                s.status = "stale"
        sub_st = next((s for s in video.steps if s.name in ("subtitles", "subtitle")), None)
        if sub_st and isinstance(sub_st.output, dict):
            sub_out = dict(sub_st.output)
            sub_out["captioned_video_path"] = None
            if isinstance(sub_out.get("subtitles"), dict):
                sub_out["subtitles"] = {
                    **sub_out["subtitles"],
                    "captioned_file": None,
                    "captioned_video_path": None,
                }
            if isinstance(sub_out.get("meta"), dict):
                sub_out["meta"] = {
                    **sub_out["meta"],
                    "captioned_burned": False,
                }
            sub_st.output = sub_out
            flag_modified(sub_st, "output")
        video.status = "in_progress"

    # Check Phase 4 gatekeeping policy
    channel_settings = getattr(video.channel, "settings", {}) or {}
    require_approval = channel_settings.get("require_approval", True)
    pause_for_approval = require_approval and (
        is_audio_plan_only or not job.run_all or channel_settings.get("strict_approval", False)
    )

    job.status = "completed"
    _set_attempt_state(
        job,
        "completed",
        failure_code=None,
        attempt_error=None,
        completed_at=now.isoformat(),
    )
    job.error = None
    job.finished_at = now
    job.lease_token = None
    job.lease_expires_at = None

    if pause_for_approval:
        step.status = "awaiting_approval"
        video.status = "in_progress"
    else:
        step.status = "done"
        nxt = next((s for s in video.steps if s.status != "done"), None)
        video.status = "in_progress" if nxt else "completed"

        # Never auto-chain render after dedicated AI audio-only planning (Section 5 separation)
        if nxt and job.run_all and not is_audio_plan_only:
            nxt.status = "running"
            nxt.started_at = now
            nxt.error = None
            next_job = PipelineJob(
                video_id=video.id,
                step_name=nxt.name,
                status="queued",
                run_all=True,
                attempts=0,
                max_attempts=job.max_attempts,
                scheduled_at=now,
            )
            db.add(next_job)

    db.commit()
    return True


def fail_job(
    db: Session,
    job_id: uuid.UUID,
    lease_token: uuid.UUID,
    error_message: str,
    base_retry_delay_seconds: int = 5,
    retryable: bool = True,
    failure_kind: str = "transient_provider",
    max_retry_attempts: int = 2,
    retry_after_seconds: float | None = None,
    max_retry_delay_seconds: float = 300.0,
) -> bool:
    """Record job failure with exponential backoff retry or dead-letter transition."""
    now = _now()
    # 1. Lookup job metadata without holding locks
    target_video_id = db.scalar(
        select(PipelineJob.video_id).where(
            PipelineJob.id == job_id,
            PipelineJob.lease_token == lease_token,
            PipelineJob.status == "running",
            PipelineJob.lease_expires_at > now,
        )
    )
    if not target_video_id:
        return False

    # 2. Strict lock hierarchy: Acquire Video lock FIRST
    from ..db import acquire_video_publication_lock
    video = acquire_video_publication_lock(db, target_video_id) if target_video_id else None

    # 3. Acquire PipelineJob lock SECOND
    job = db.scalar(
        select(PipelineJob)
        .where(
            PipelineJob.id == job_id,
            PipelineJob.lease_token == lease_token,
            PipelineJob.status == "running",
            PipelineJob.lease_expires_at > now,
        )
        .with_for_update()
    )
    if not job:
        return False

    step = next((s for s in (video.steps if video else []) if s.name == job.step_name), None)

    if failure_kind in ("cancelled", "lease_lost"):
        is_image_edit = isinstance(job.request_payload, dict) and job.request_payload.get("kind") == "image_edit"
        job.status = "cancelled"
        _set_attempt_state(
            job,
            "superseded" if failure_kind == "lease_lost" else "cancelled",
            failure_code=failure_kind,
            attempt_error=str(error_message).strip()[:1000],
            failed_at=now.isoformat(),
        )
        job.finished_at = now
        job.lease_token = None
        job.lease_expires_at = None
        job.error = str(error_message).strip()[:1000]
        if step and step.status == "running":
            if is_image_edit:
                _restore_image_edit_stage(video, step, job.request_payload)
            else:
                step.status = "stale"
            step.error = f"[{failure_kind}]: {job.error}"
            step.finished_at = now
        if video and video.status == "in_progress" and not is_image_edit:
            video.status = "in_progress"
        db.commit()
        return True

    # Check if a newer job was scheduled for this video step
    newer_job = None
    if video:
        newer_job = db.scalar(
            select(PipelineJob).where(
                PipelineJob.video_id == job.video_id,
                PipelineJob.step_name == job.step_name,
                PipelineJob.id != job.id,
                PipelineJob.scheduled_at >= job.scheduled_at,
                PipelineJob.status.in_(["queued", "running", "completed"]),
            )
        )

    # If the step is stale or superseded by a newer job, cancel without failing the newer step
    is_pending_audio_plan = bool(
        job.step_name == "storyboard"
        and step is not None
        and isinstance(step.output, dict)
        and isinstance(step.output.get("_pending_audio_plan_regeneration"), dict)
    )
    if job.step_name in ("images", "render", "subtitles", "subtitle") or is_pending_audio_plan:
        if (step and step.status == "stale") or newer_job is not None:
            job.status = "cancelled"
            _set_attempt_state(
                job,
                "superseded",
                failure_code="superseded",
                attempt_error=str(error_message).strip()[:1000],
            )
            job.finished_at = now
            job.lease_token = None
            job.lease_expires_at = None
            db.commit()
            return False

    # Clean error summary: truncate excessive stack traces and sanitize
    clean_error = str(error_message).strip()[:1000]

    delay = max(float(base_retry_delay_seconds), float(retry_after_seconds or 0.0))
    can_retry = (
        retryable
        and job.attempts < min(job.max_attempts, max_retry_attempts)
        and delay <= max_retry_delay_seconds
    )
    if can_retry:
        # Exponential backoff: base_delay * 2^(attempts-1)
        delay = max(delay, float(base_retry_delay_seconds) * (2 ** (job.attempts - 1)))
        job.status = "queued"
        job.scheduled_at = now + timedelta(seconds=delay)
        job.lease_token = None
        job.lease_expires_at = None
        job.error = clean_error
        _set_attempt_state(
            job,
            "retry_scheduled",
            failure_code=failure_kind,
            attempt_error=clean_error,
            retry_scheduled_at=job.scheduled_at.isoformat(),
        )
        if step:
            step.error = f"[Attempt {job.attempts}/{job.max_attempts} failed ({failure_kind}), retrying in {delay:g}s]: {clean_error}"
    else:
        # Move to Dead Letter Queue
        job.status = "dead_letter"
        _set_attempt_state(
            job,
            "failed",
            failure_code=failure_kind,
            attempt_error=clean_error,
            failed_at=now.isoformat(),
        )
        job.finished_at = now
        job.lease_token = None
        job.lease_expires_at = None
        job.error = clean_error
        if step and isinstance(job.request_payload, dict) and job.request_payload.get("kind") == "image_edit":
            _restore_image_edit_stage(video, step, job.request_payload)
            outcome = "retry limit reached" if retryable else f"permanent {failure_kind} failure"
            step.error = f"[Image edit failed: {outcome}]: {clean_error}"
            step.finished_at = now
        elif step:
            if is_pending_audio_plan and isinstance(step.output, dict):
                # Preserve previous audio plan for reference without falsely marking it current!
                from sqlalchemy.orm.attributes import flag_modified

                pending_info = dict(step.output.get("_pending_audio_plan_regeneration") or {})
                restored_out = {k: v for k, v in step.output.items() if k != "_pending_audio_plan_regeneration"}
                was_stale = bool(pending_info.get("previous_audio_direction_stale"))
                if was_stale:
                    meta_copy = dict(restored_out.get("meta")) if isinstance(restored_out.get("meta"), dict) else {}
                    meta_copy["audio_direction_stale"] = True
                    restored_out["meta"] = meta_copy
                step.output = restored_out
                flag_modified(step, "output")
                step.status = "stale" if was_stale else "failed"
            else:
                step.status = "failed"
            outcome = "retry limit reached" if retryable else f"permanent {failure_kind} failure"
            if retryable and delay > max_retry_delay_seconds:
                outcome = f"retry delay {delay:g}s exceeds automatic limit"
            step.error = f"[Dead letter after {job.attempts} attempts: {outcome}]: {clean_error}"
            step.finished_at = now
        if video:
            if isinstance(job.request_payload, dict) and job.request_payload.get("kind") == "image_edit":
                video.status = job.request_payload.get("previous_video_status", "in_progress")
            else:
                video.status = "failed"

    db.commit()
    return True


def reap_dead_jobs(
    db: Session,
    grace_period_seconds: int = 15,
    retry_attempt_limit: int | None = None,
) -> int:
    """Reaper loop: find running jobs whose heartbeat lease has expired (e.g. worker was SIGKILLed or OOMed).
    Recovers the job for retry or marks as dead letter."""
    now = _now()
    cutoff = now - timedelta(seconds=grace_period_seconds)
    if retry_attempt_limit is None:
        from app.config import settings

        retry_attempt_limit = settings.queue_retryable_max_attempts

    is_sqlite = db.bind is not None and db.bind.dialect.name == "sqlite"
    select_stmt = select(PipelineJob).where(
        PipelineJob.status == "running",
        PipelineJob.lease_expires_at < cutoff,
    )
    if not is_sqlite:
        select_stmt = select_stmt.with_for_update(skip_locked=True)
    else:
        select_stmt = select_stmt.with_for_update()

    from ..db import acquire_video_publication_lock

    dead_jobs = db.scalars(select_stmt).all()
    reaped_count = 0

    for dead_job in dead_jobs:
        # Strict lock hierarchy: Video first, then Job
        video = acquire_video_publication_lock(db, dead_job.video_id) if dead_job.video_id else None
        job = db.scalar(
            select(PipelineJob)
            .where(PipelineJob.id == dead_job.id, PipelineJob.status == "running")
            .with_for_update()
        )
        if not job:
            continue
        step = next((s for s in (video.steps if video else []) if s.name == job.step_name), None)
        worker_info = job.worker_id or "unknown worker"
        previous_state = dict(job.operation_state or {})
        operation_deadline_value = previous_state.get("operation_deadline_at")
        stage_deadline_value = previous_state.get("stage_deadline_at")
        deadline_expired = False
        operation_deadline_expired = False
        if operation_deadline_value:
            try:
                deadline_at = datetime.fromisoformat(operation_deadline_value)
                if deadline_at.tzinfo is None:
                    deadline_at = deadline_at.replace(tzinfo=timezone.utc)
                operation_deadline_expired = deadline_at <= now
            except (TypeError, ValueError):
                pass
        if stage_deadline_value:
            try:
                deadline_at = datetime.fromisoformat(stage_deadline_value)
                if deadline_at.tzinfo is None:
                    deadline_at = deadline_at.replace(tzinfo=timezone.utc)
                deadline_expired = deadline_at <= now
            except (TypeError, ValueError):
                pass
        failure_code = (
            "operation_deadline_exceeded"
            if operation_deadline_expired
            else "stage_deadline_exceeded"
            if deadline_expired
            else "worker_lost"
        )
        diagnostic = (
            f"Operation deadline expired while worker {worker_info} was executing"
            if operation_deadline_expired
            else f"Stage deadline expired while worker {worker_info} was executing"
            if deadline_expired
            else f"Lease expired (worker {worker_info} stopped heartbeats at {job.last_heartbeat_at})"
        )

        if job.attempts < min(job.max_attempts, retry_attempt_limit):
            job.status = "queued"
            job.scheduled_at = now  # Requeue immediately
            job.lease_token = None
            job.lease_expires_at = None
            job.error = diagnostic
            _set_attempt_state(
                job,
                "retry_scheduled",
                failure_code=failure_code,
                attempt_error=diagnostic,
                retry_scheduled_at=now.isoformat(),
            )
            if step:
                step.error = f"[Reaped & Requeued]: {diagnostic}"
        else:
            job.status = "dead_letter"
            _set_attempt_state(
                job,
                "failed",
                failure_code=failure_code,
                attempt_error=diagnostic,
                failed_at=now.isoformat(),
            )
            job.finished_at = now
            job.lease_token = None
            job.lease_expires_at = None
            job.error = diagnostic
            if step:
                if isinstance(job.request_payload, dict) and job.request_payload.get("kind") == "image_edit":
                    _restore_image_edit_stage(video, step, job.request_payload)
                else:
                    step.status = "failed"
                step.error = f"[Dead Letter]: {diagnostic}"
                step.finished_at = now
            if video and not (isinstance(job.request_payload, dict) and job.request_payload.get("kind") == "image_edit"):
                video.status = "failed"

        reaped_count += 1

    db.commit()
    return reaped_count
