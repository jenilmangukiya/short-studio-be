import copy
import hashlib
import logging
import math
import os
import re
import uuid
from pathlib import Path
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from sqlalchemy import func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, defer, lazyload

from .. import pipeline
from ..config import settings
from ..db import get_db
from ..deps import get_owned_channel, get_owned_video
from ..models import Channel, PipelineJob, Video
from ..queue.engine import JobConflictError, enqueue_step_job
from ..schemas import (
    AudioPlanRegenerateBody,
    AudioRegenerateBody,
    JobOut,
    ImageEditBody,
    ImageRestoreBody,
    RerunBody,
    StepApproveBody,
    StepContentUpdate,
    StepRevisionOut,
    SubtitleStyleOut,
    VideoCreate,
    VideoDetail,
    VideoListOut,
    VideoStyleUpdate,
    VideoSummary,
)
from ..steps.prompt_compose import recompute_final_prompts
from ..styles import canonical_snapshot_hash, get_style_by_id
from ..video_deletion import VideoBusyError, delete_video_completely

logger = logging.getLogger("shorts_studio.videos")

router = APIRouter(tags=["videos"])


def _serialize_job_status(job: PipelineJob, now: datetime | None = None) -> JobOut:
    """Expose attempt state and heartbeat liveness separately from legacy job.error."""
    now = now or datetime.now(timezone.utc)

    def aware(value):
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value

    def parse_datetime(value):
        if isinstance(value, datetime):
            return aware(value)
        if isinstance(value, str):
            try:
                return aware(datetime.fromisoformat(value))
            except ValueError:
                return None
        return None

    state = job.operation_state if isinstance(job.operation_state, dict) else {}
    attempt_state = state.get("attempt_state")
    if job.status == "running":
        active_deadline = parse_datetime(state.get("operation_deadline_at")) or parse_datetime(state.get("stage_deadline_at"))
        attempt_state = "deadline_exceeded" if active_deadline and active_deadline <= now else "running"
    elif job.status == "queued":
        attempt_state = "retry_scheduled" if attempt_state == "retry_scheduled" else "queued"
    elif job.status == "completed":
        attempt_state = "completed"
    elif job.status == "dead_letter":
        attempt_state = "failed"
    elif job.status == "cancelled" and attempt_state not in ("superseded", "cancelled"):
        attempt_state = "cancelled"

    operation_started_at = parse_datetime(state.get("operation_started_at"))
    attempt_started_at = parse_datetime(state.get("attempt_started_at")) or aware(job.started_at)
    deadline_at = parse_datetime(state.get("operation_deadline_at")) or parse_datetime(state.get("stage_deadline_at"))
    heartbeat_at = aware(job.last_heartbeat_at)
    lease_expires_at = aware(job.lease_expires_at)
    heartbeat_age = max(0.0, (now - heartbeat_at).total_seconds()) if heartbeat_at else None
    heartbeat_fresh = bool(
        job.status == "running"
        and heartbeat_at is not None
        and lease_expires_at is not None
        and lease_expires_at > now
    )
    retry_at = aware(job.scheduled_at) if job.status == "queued" and attempt_state == "retry_scheduled" else None
    current_operation = state.get("current_operation") if job.status == "running" and attempt_state == "running" else None
    current_attempt_error = state.get("attempt_error")
    previous_attempt_error = state.get("previous_attempt_error")
    if job.status == "running" and not previous_attempt_error and job.attempts > 1:
        previous_attempt_error = job.error
    if job.status == "dead_letter" and not current_attempt_error:
        current_attempt_error = job.error

    return JobOut.model_validate({
        "id": job.id,
        "video_id": job.video_id,
        "step_name": job.step_name,
        "status": job.status,
        "run_all": job.run_all,
        "attempts": job.attempts,
        "max_attempts": job.max_attempts,
        "scheduled_at": job.scheduled_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "worker_id": job.worker_id,
        "error": job.error,
        "attempt_state": attempt_state,
        "current_operation": current_operation,
        "attempt_started_at": attempt_started_at,
        "operation_started_at": operation_started_at,
        "attempt_elapsed_seconds": max(0.0, (now - attempt_started_at).total_seconds()) if attempt_started_at and job.status == "running" else None,
        "operation_elapsed_seconds": max(0.0, (now - operation_started_at).total_seconds()) if operation_started_at and current_operation else None,
        "remaining_deadline_seconds": max(0.0, (deadline_at - now).total_seconds()) if deadline_at and job.status == "running" else None,
        "progress_current": state.get("progress_current"),
        "progress_total": state.get("progress_total"),
        "progress_label": state.get("progress_label"),
        "last_progress_at": parse_datetime(state.get("last_progress_at")),
        "last_heartbeat_at": heartbeat_at,
        "lease_expires_at": lease_expires_at,
        "heartbeat_age_seconds": heartbeat_age,
        "heartbeat_fresh": heartbeat_fresh,
        "retry_scheduled_at": retry_at,
        "failure_code": state.get("failure_code"),
        "previous_failure_code": state.get("previous_failure_code"),
        "attempt_error": current_attempt_error,
        "previous_attempt_error": previous_attempt_error,
        "operation_kind": (job.request_payload or {}).get("kind") if isinstance(job.request_payload, dict) else None,
        "target_beat_id": (job.request_payload or {}).get("target_beat_id") if isinstance(job.request_payload, dict) else None,
    })




@router.post("/channels/{channel_id}/videos", response_model=VideoSummary, status_code=201)
def create_video(body: VideoCreate, channel: Channel = Depends(get_owned_channel), db: Session = Depends(get_db)):
    try:
        preset = get_style_by_id(body.visual_style_id)
    except KeyError:
        raise HTTPException(422, f"Unknown visual style '{body.visual_style_id}'")

    video = Video(
        channel_id=channel.id,
        topic=body.topic,
        description=body.description,
        visual_style_id=preset.id,
        visual_style_version=preset.version,
        visual_style_snapshot=preset.model_dump(),
        duration_mode=body.duration_mode,
        target_duration=body.target_duration if body.duration_mode == "manual" else None,
    )
    db.add(video)
    db.commit()
    return video


VIDEO_SORT_ORDERS = {
    "newest": Video.created_at.desc(),
    "oldest": Video.created_at.asc(),
    "title": func.lower(Video.topic).asc(),
}


@router.get("/channels/{channel_id}/videos", response_model=VideoListOut)
def list_videos(
    channel: Channel = Depends(get_owned_channel),
    db: Session = Depends(get_db),
    page: int = Query(default=1, ge=1, le=1_000_000),
    page_size: int = Query(default=12, ge=1, le=100),
    q: str = Query(default="", max_length=300, description="Text to find in the topic or description"),
    status: Literal["draft", "in_progress", "completed", "failed"] | None = None,
    sort: Literal["newest", "oldest", "title"] = "newest",
):
    """One page of the channel's videos, searched, filtered and sorted across all of them."""
    matches = [Video.channel_id == channel.id]
    if status:
        matches.append(Video.status == status)
    if text := q.strip():
        matches.append(
            or_(Video.topic.icontains(text, autoescape=True), Video.description.icontains(text, autoescape=True))
        )

    total = db.scalar(select(func.count()).select_from(Video).where(*matches))
    page_count = max(1, math.ceil(total / page_size))
    page = min(page, page_count)
    items = db.scalars(
        select(Video)
        .where(*matches)
        .order_by(VIDEO_SORT_ORDERS[sort], Video.id)  # the id keeps pages stable when values are equal
        .offset((page - 1) * page_size)
        .limit(page_size)
        # Steps and their versions hold large outputs that the list never shows.
        .options(lazyload(Video.steps), defer(Video.visual_style_snapshot))
    ).all()
    status_counts = db.execute(
        select(Video.status, func.count()).where(Video.channel_id == channel.id).group_by(Video.status)
    ).all()
    return VideoListOut(
        items=items,
        total=total,
        page=page,
        page_count=page_count,
        status_counts={name: count for name, count in status_counts},
    )


@router.get("/videos/subtitle-styles", response_model=list[SubtitleStyleOut])
def get_subtitle_styles():
    """Retrieve all registered subtitle visual styles in canonical display order."""
    from ..subtitles.styles import DEFAULT_SUBTITLE_STYLE_ID, list_subtitle_styles

    return [
        SubtitleStyleOut(
            id=s.id,
            name=s.name,
            description=s.description,
            is_default=(s.id == DEFAULT_SUBTITLE_STYLE_ID),
        )
        for s in list_subtitle_styles()
    ]


@router.get("/videos/{video_id}", response_model=VideoDetail)
def get_video(video: Video = Depends(get_owned_video)):
    return video


@router.patch("/videos/{video_id}/visual-style", response_model=VideoDetail)
def update_video_visual_style(
    body: VideoStyleUpdate,
    video: Video = Depends(get_owned_video),
    db: Session = Depends(get_db),
):
    """Update selected visual style for a video and freeze an immutable snapshot.

    Phase 4B: Deterministically recomposes storyboard prompts, invalidates downstream visual
    outputs (images, render, subtitles), cancels running jobs for invalidated steps,
    and preserves non-visual steps (creative package or legacy creative pair, video_bible, voiceover).
    """
    try:
        preset = get_style_by_id(body.visual_style_id)
    except KeyError:
        raise HTTPException(400, f"Unknown visual style '{body.visual_style_id}'")

    try:
        from ..db import acquire_video_publication_lock
        locked_vid = acquire_video_publication_lock(db, video.id)
        if locked_vid is not None:
            video = locked_vid

        # Same-Style PATCH Idempotency: no-op if style ID, version, and snapshot hash match
        if (
            video.visual_style_id == preset.id
            and video.visual_style_version == preset.version
            and video.visual_style_snapshot is not None
            and canonical_snapshot_hash(video.visual_style_snapshot) == canonical_snapshot_hash(preset.model_dump())
        ):
            return video

        video.visual_style_id = preset.id
        video.visual_style_version = preset.version
        video.visual_style_snapshot = preset.model_dump()

        steps = list(video.steps or [])
        if steps:
            # 1. Cancel any active or queued background jobs for invalidated visual steps
            active_jobs = db.scalars(
                select(PipelineJob).where(
                    PipelineJob.video_id == video.id,
                    PipelineJob.step_name.in_(["images", "render", "subtitles", "subtitle"]),
                    PipelineJob.status.in_(["queued", "running"]),
                ).with_for_update()
            ).all()
            for j in active_jobs:
                j.status = "cancelled"
                state = dict(j.operation_state or {})
                state.update(
                    attempt_state="superseded",
                    failure_code="superseded",
                    current_operation=None,
                    operation_started_at=None,
                    operation_deadline_at=None,
                    progress_current=None,
                    progress_total=None,
                    progress_label=None,
                    updated_at=datetime.now(timezone.utc).isoformat(),
                )
                j.operation_state = state
                j.finished_at = datetime.now(timezone.utc)
                j.lease_token = None
                j.lease_expires_at = None

            # 2. Deterministically recompose storyboard prompts if storyboard has output
            storyboard_step = next((s for s in steps if s.name == "storyboard"), None)
            if storyboard_step and storyboard_step.output:
                from sqlalchemy.orm.attributes import flag_modified

                vb_step = next((s for s in steps if s.name == "video_bible"), None)
                vb_data = (
                    vb_step.output.get("video_bible")
                    if vb_step and isinstance(vb_step.output, dict)
                    else None
                )
                cd_data = (pipeline.creative_direction_projection_from_steps(steps) or {}).get(
                    "creative_direction"
                )

                recomputed = copy.deepcopy(storyboard_step.output)
                recomputed = recompute_final_prompts(
                    storyboard=recomputed,
                    preset=preset,
                    video_bible=vb_data,
                    creative_direction=cd_data,
                )
                storyboard_step.output = recomputed
                flag_modified(storyboard_step, "output")
                pipeline.record_revision(
                    db=db,
                    step=storyboard_step,
                    output=storyboard_step.output,
                    change_summary=f"Recomputed visual prompts for style '{preset.id}'",
                    user_prompt=storyboard_step.user_prompt,
                )

            # 3. Invalidate visual downstream steps: images, render, subtitles
            for s in steps:
                if s.name in ("images", "render", "subtitles", "subtitle"):
                    if s.output:
                        pipeline.record_revision(
                            db=db,
                            step=s,
                            output=s.output,
                            change_summary=f"Invalidated by visual style change to '{preset.id}'",
                            user_prompt=s.user_prompt,
                        )
                        s.output = None
                    s.status = "stale"
                    s.error = None

            # 4. Clear obsolete rendered video output path
            video.output_path = None

            # 5. Transition completed videos back to in_progress
            if video.status == "completed":
                video.status = "in_progress"

        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(500, f"Failed to update visual style: {exc}") from exc

    db.refresh(video)
    return video


@router.delete("/videos/{video_id}", status_code=204)
def delete_video(video: Video = Depends(get_owned_video), db: Session = Depends(get_db)):
    """Delete the video with its steps, versions, jobs and files. Safe to repeat after a failure."""
    video_id = video.id
    try:
        delete_video_completely(db, video_id)
    except VideoBusyError:
        raise HTTPException(409, "This video is being worked on right now. Wait for it to finish, then delete it.")
    except (OSError, SQLAlchemyError) as exc:
        logger.exception("Could not delete video %s", video_id)
        raise HTTPException(500, "This video could not be fully deleted. Please try again.") from exc


@router.post("/videos/{video_id}/start", response_model=VideoDetail)
def start(video: Video = Depends(get_owned_video), db: Session = Depends(get_db)):
    """Creates the pipeline steps. Nothing runs yet; press /next (or /run-all)."""
    if video.steps:
        raise HTTPException(409, "Video already started")
    pipeline.init_steps(db, video)
    return video


@router.post("/videos/{video_id}/next", response_model=VideoDetail, status_code=202)
def next_step(video: Video = Depends(get_owned_video), db: Session = Depends(get_db)):
    """Enqueue the first non-done step for background worker execution.
    Poll GET /videos/{id} for progress."""
    if not video.steps:
        raise HTTPException(409, "Video not started yet")
    step = next((s for s in video.steps if s.status != "done"), None)
    if not step:
        raise HTTPException(409, "All steps already completed")
    try:
        enqueue_step_job(db, video.id, step.name, run_all=False)
    except JobConflictError as e:
        raise HTTPException(409, str(e))
    except pipeline.PipelineError as e:
        raise HTTPException(409, str(e))
    db.refresh(video)
    return video


@router.post("/videos/{video_id}/run-all", response_model=VideoDetail, status_code=202)
def run_all(video: Video = Depends(get_owned_video), db: Session = Depends(get_db)):
    """Enqueue the next step with run_all=True for continuous worker execution.
    Poll GET /videos/{id} for progress."""
    if not video.steps:
        raise HTTPException(409, "Video not started yet")
    step = next((s for s in video.steps if s.status != "done"), None)
    if not step:
        raise HTTPException(409, "All steps already completed")
    try:
        enqueue_step_job(db, video.id, step.name, run_all=True)
    except (JobConflictError, pipeline.PipelineError) as e:
        raise HTTPException(409, str(e))
    db.refresh(video)
    return video


@router.post("/videos/{video_id}/steps/{step_name}/rerun", response_model=VideoDetail)
def rerun(step_name: str, body: RerunBody, video: Video = Depends(get_owned_video), db: Session = Depends(get_db)):
    """Redo one step, optionally with a revision prompt. Later steps become 'stale'."""
    try:
        pipeline.validate_step_action(video, step_name, "rerun")
        pipeline.rerun_step(db, video, step_name, body.prompt, subtitle_style=body.subtitle_style)
    except pipeline.PipelineError as e:
        raise HTTPException(409, str(e))
    return video


@router.post("/videos/{video_id}/steps/{step_name}/approve", response_model=VideoDetail)
def approve_step(
    step_name: str,
    body: StepApproveBody = StepApproveBody(),
    video: Video = Depends(get_owned_video),
    db: Session = Depends(get_db),
):
    """Approve a step currently awaiting approval and mark it done.
    If auto_advance is True, enqueues the next pipeline step for background worker execution."""
    try:
        pipeline.validate_step_action(video, step_name, "approve")
        pipeline.approve_step(db, video, step_name)
    except pipeline.PipelineError as e:
        raise HTTPException(409, str(e))

    if body.auto_advance:
        next_step = next((s for s in video.steps if s.status != "done"), None)
        if next_step:
            try:
                enqueue_step_job(db, video.id, next_step.name, run_all=False)
            except (JobConflictError, pipeline.PipelineError):
                pass

    db.refresh(video)
    return video


@router.post("/videos/{video_id}/audio/plan/regenerate", response_model=VideoDetail, status_code=202)
def regenerate_video_audio_plan(
    body: AudioPlanRegenerateBody = AudioPlanRegenerateBody(),
    video: Video = Depends(get_owned_video),
    db: Session = Depends(get_db),
):
    """Enqueue dedicated AI audio-only planning regeneration on the existing storyboard.

    Regenerates ONLY canonical `audio_intentions` and local `resolved_audio_plan` from the
    current Video Bible `audio_direction`, script narration, and existing visual storyboard.
    Never modifies script, visual scenes, visual beats, image prompts, images, motion plans,
    voiceover WAV, alignment, or subtitle styling, and never automatically remuxes the video.
    """
    try:
        pipeline.request_audio_plan_regeneration(
            db,
            video,
            prompt=body.prompt,
            force_refresh=body.force_refresh,
            change_summary=body.change_summary,
        )
    except (JobConflictError, pipeline.PipelineError) as e:
        raise HTTPException(409, str(e))
    db.refresh(video)
    return video


@router.post("/videos/{video_id}/audio/regenerate", response_model=VideoDetail, status_code=202)
def regenerate_video_audio(
    body: AudioRegenerateBody = AudioRegenerateBody(),
    video: Video = Depends(get_owned_video),
    db: Session = Depends(get_db),
):
    """Enqueue lossless audio-only regeneration (Modes: remix, re_resolve, update_intentions).

    Preserves unchanged images, narration, visual motion, video frames, and valid captioned video
    streams via FFmpeg `-c:v copy` remuxing. Returns HTTP 409 with an explicit reason when the
    video is not eligible for audio-only remuxing rather than triggering visual re-rendering.
    """
    try:
        pipeline.request_audio_regeneration(
            db,
            video,
            mode=body.mode,
            audio_intentions=body.audio_intentions,
            force_refresh=body.force_refresh,
            change_summary=body.change_summary,
        )
    except (JobConflictError, pipeline.PipelineError) as e:
        raise HTTPException(409, str(e))
    db.refresh(video)
    return video


@router.get("/videos/{video_id}/jobs", response_model=list[JobOut])
def list_video_jobs(video: Video = Depends(get_owned_video), db: Session = Depends(get_db)):
    """List all background queue jobs for this video."""
    jobs = db.scalars(
        select(PipelineJob).where(PipelineJob.video_id == video.id).order_by(PipelineJob.scheduled_at.desc())
    ).all()
    now = datetime.now(timezone.utc)
    return [_serialize_job_status(job, now=now) for job in jobs]



@router.patch("/videos/{video_id}/steps/{step_name}", response_model=VideoDetail)
def update_step_content(
    step_name: str,
    body: StepContentUpdate,
    video: Video = Depends(get_owned_video),
    db: Session = Depends(get_db),
):
    """Inline editing of step output payload (e.g., narration, scene prompts).
    Automatically saves previous version to history and marks downstream steps stale."""
    try:
        pipeline.validate_step_action(video, step_name, "edit")
        pipeline.update_step_content(db, video, step_name, body.output, body.change_summary)
    except pipeline.PipelineError as e:
        raise HTTPException(409, str(e))

    db.refresh(video)
    return video


@router.get("/videos/{video_id}/steps/{step_name}/history", response_model=list[StepRevisionOut])
def get_step_history(
    step_name: str,
    video: Video = Depends(get_owned_video),
):
    """Retrieve full version history and recorded snapshots for a step."""
    step = next((s for s in video.steps if s.name == step_name), None)
    if not step:
        raise HTTPException(404, f"Step '{step_name}' not found")
    return step.revisions or []


@router.post("/videos/{video_id}/steps/{step_name}/rollback/{version}", response_model=VideoDetail)
def rollback_step(
    step_name: str,
    version: int,
    video: Video = Depends(get_owned_video),
    db: Session = Depends(get_db),
):
    """Rollback a step's output to a previous revision version."""
    try:
        pipeline.validate_step_action(video, step_name, "rollback")
        pipeline.rollback_step(db, video, step_name, version)
    except pipeline.PipelineError as e:
        raise HTTPException(409, str(e))

    db.refresh(video)
    return video



@router.get("/videos/{video_id}/download")
def download(
    video: Video = Depends(get_owned_video),
    captioned: bool = True,
):
    storage_root = getattr(settings, "resolved_storage_dir", Path(settings.storage_dir).resolve())
    video_dir = storage_root / str(video.id)
    captioned_file = None
    original_file = None

    def _safe_storage_file(raw_path: str | Path | None) -> Path | None:
        if not raw_path:
            return None
        try:
            cand = Path(str(raw_path)).resolve()
            cand.relative_to(storage_root)
            return cand if (cand.is_file() and cand.stat().st_size > 0) else None
        except (ValueError, OSError):
            return None

    steps = list(getattr(video, "steps", None) or [])
    render_step = next((s for s in steps if s.name == "render"), None)
    subtitles_step = next((s for s in steps if s.name in ("subtitles", "subtitle")), None)
    storyboard_step = next((s for s in steps if s.name == "storyboard"), None)

    sb_audio_dir_stale = bool(
        storyboard_step
        and isinstance(storyboard_step.output, dict)
        and isinstance(storyboard_step.output.get("meta"), dict)
        and storyboard_step.output["meta"].get("audio_direction_stale") is True
    )

    # Resolve authoritative original video path (preferring immutable generation artifact over convenience file)
    render_auth_path: str | None = None
    if render_step and isinstance(render_step.output, dict):
        r_inner = render_step.output.get("render") if isinstance(render_step.output.get("render"), dict) else {}
        render_auth_path = r_inner.get("video_path") or render_step.output.get("video_path")

    original_file = _safe_storage_file(render_auth_path) or _safe_storage_file(video.output_path)
    if (
        original_file is None
        and not getattr(video, "visual_style_id", None)
        and not getattr(video, "visual_style_snapshot", None)
    ):
        original_file = _safe_storage_file(video_dir / "final_video.mp4")

    # Clean topic slug for friendly filename in download header
    topic_slug = re.sub(r"[^a-zA-Z0-9]+", "-", (video.topic or "video").lower()).strip("-") or "video"

    if captioned:
        if steps:
            if any(s.status == "running" for s in steps):
                raise HTTPException(
                    404,
                    "Captioned video is currently being generated and not available yet",
                )

            if subtitles_step is not None:
                upstream_steps = [s for s in steps if s.position < subtitles_step.position]
            else:
                upstream_steps = steps

            sub_output = subtitles_step.output if (subtitles_step and isinstance(subtitles_step.output, dict)) else {}
            sub_meta = sub_output.get("meta") if isinstance(sub_output.get("meta"), dict) else {}
            captioned_burned_flag = sub_meta.get("captioned_burned")

            has_stale_step = any(s.status == "stale" for s in steps) or sb_audio_dir_stale
            has_reset_upstream_with_old_subs = bool(
                subtitles_step
                and subtitles_step.output
                and (
                    subtitles_step.status == "pending"
                    or any(s.status in ("pending", "stale", "failed") for s in upstream_steps)
                )
            )

            if has_stale_step or has_reset_upstream_with_old_subs or captioned_burned_flag is False:
                raise HTTPException(
                    409,
                    "Captioned video output is outdated because narration, render, or subtitles changed. Please regenerate the remaining pipeline steps.",
                )

            if (
                not render_step
                or render_step.status not in ("done", "awaiting_approval")
                or not subtitles_step
                or subtitles_step.status not in ("done", "awaiting_approval")
                or any(s.status not in ("done", "awaiting_approval") for s in upstream_steps)
            ):
                raise HTTPException(404, "Captioned video output not available yet")

        if subtitles_step and isinstance(subtitles_step.output, dict):
            sub_dict = subtitles_step.output.get("subtitles") or {}
            cap_cand = sub_dict.get("captioned_video_path") or subtitles_step.output.get("captioned_video_path")
            captioned_file = _safe_storage_file(cap_cand)

        # Fallback to canonical filename ONLY for legacy unconfigured videos without visual style
        if not captioned_file and not getattr(video, "visual_style_id", None) and not getattr(video, "visual_style_snapshot", None):
            captioned_file = _safe_storage_file(video_dir / "final_video_captioned.mp4")

        if captioned_file and captioned_file.is_file() and captioned_file.stat().st_size > 0:
            headers = {
                "Content-Disposition": f'attachment; filename="{topic_slug}-captioned.mp4"',
                "Cache-Control": "private, no-store",
            }
            return FileResponse(
                path=str(captioned_file),
                media_type="video/mp4",
                filename=f"{topic_slug}-captioned.mp4",
                headers=headers,
            )

        raise HTTPException(404, "Captioned video output not available yet")
    else:
        if steps and render_step is not None:
            upstream_before_render = [s for s in steps if s.position < render_step.position]
            if render_step.status == "running" or any(s.status == "running" for s in upstream_before_render):
                raise HTTPException(404, "Original uncaptioned video is currently rendering and not available yet")
            if (
                render_step.status == "stale"
                or sb_audio_dir_stale
                or any(s.status == "stale" for s in upstream_before_render)
                or (
                    render_step.output
                    and (
                        render_step.status == "pending"
                        or any(s.status in ("pending", "stale", "failed") for s in upstream_before_render)
                    )
                )
            ):
                raise HTTPException(409, "Original uncaptioned video output is outdated")
            if render_step.status not in ("done", "awaiting_approval"):
                raise HTTPException(404, "Original uncaptioned video not available yet")

        if original_file and original_file.is_file() and original_file.stat().st_size > 0:
            headers = {
                "Content-Disposition": f'attachment; filename="{topic_slug}-original.mp4"',
                "Cache-Control": "private, no-store",
            }
            return FileResponse(
                path=str(original_file),
                media_type="video/mp4",
                filename=f"{topic_slug}-original.mp4",
                headers=headers,
            )
        raise HTTPException(404, "Original uncaptioned video not available yet")


@router.get("/videos/{video_id}/images/beats/{beat_id}")
def get_beat_image(beat_id: str, video: Video = Depends(get_owned_video)):
    """Serve a specific visual beat image by exact beat identifier (e.g. 'beat_1_1', 'beat_1_2').

    Resolves:
    - Multiple distinct images within the same scene.
    - Explicit image reuse (via source_image_id or reused item).
    - Rejects missing, malformed, failed, or stale images without falling back to sibling beats.
    - Enforces user channel ownership, storage boundary checks, and cache headers.
    """
    clean_beat_id = beat_id.strip()
    if not clean_beat_id:
        raise HTTPException(400, "Beat ID cannot be empty")

    step = next((s for s in (video.steps or []) if s.name == "images"), None)
    if not step or not step.output or not isinstance(step.output, dict):
        raise HTTPException(404, f"No images found for video {video.id}")
    if step.status == "stale":
        raise HTTPException(409, "Images output is stale. Please regenerate the images step.")

    items = step.output.get("images", {}).get("items", [])
    # 1. Direct match by exact beat_id or id in image items
    target = next(
        (it for it in items if (it.get("beat_id") == clean_beat_id or it.get("id") == clean_beat_id)),
        None,
    )

    # 2. If not directly found in image items, inspect Storyboard step for explicit reuse reference
    if not target:
        sb_step = next((s for s in (video.steps or []) if s.name == "storyboard"), None)
        if sb_step and sb_step.output and isinstance(sb_step.output, dict):
            sb_data = sb_step.output.get("storyboard") if isinstance(sb_step.output.get("storyboard"), dict) else sb_step.output
            sb_scenes = sb_data.get("scenes", []) if isinstance(sb_data, dict) else []
            for sc in sb_scenes:
                for b in sc.get("visual_beats", []):
                    if b.get("id") == clean_beat_id:
                        src_id = b.get("source_image_id")
                        if src_id:
                            sid_str = str(src_id).strip()
                            target = next(
                                (
                                    it
                                    for it in items
                                    if (
                                        str(it.get("id")) == sid_str
                                        or str(it.get("beat_id")) == sid_str
                                        or str(it.get("index")) == sid_str
                                    )
                                ),
                                None,
                            )
                        break
                if target:
                    break

    if not target:
        raise HTTPException(404, f"No generated image available for beat '{clean_beat_id}'")

    if target.get("status") == "failed":
        raise HTTPException(404, f"Image generation failed for beat '{clean_beat_id}'")

    if target.get("status") != "ok" or not target.get("file"):
        raise HTTPException(404, f"No generated image available for beat '{clean_beat_id}'")

    storage_root = Path(settings.storage_dir).resolve()
    file_rel = target["file"]
    abs_path = (storage_root / file_rel).resolve()

    # Security check: Ensure the resolved path resides strictly within the storage directory
    try:
        abs_path.relative_to(storage_root)
    except ValueError:
        raise HTTPException(403, "Access to requested file path is forbidden")

    if not abs_path.is_file():
        raise HTTPException(404, f"Image file for beat '{clean_beat_id}' does not exist on disk")

    prompt_hash = target.get("prompt_hash", "")
    revision_tag = target.get("image_revision_id") or hashlib.sha256(abs_path.read_bytes()).hexdigest()
    headers = {
        "ETag": f'"{revision_tag}-{prompt_hash[:16]}"',
        "Cache-Control": "private, no-cache",
    }
    return FileResponse(path=str(abs_path), media_type="image/png", headers=headers)


@router.post("/videos/{video_id}/images/beats/{beat_id}/edit", status_code=202)
def edit_beat_image(beat_id: str, body: ImageEditBody, video: Video = Depends(get_owned_video), db: Session = Depends(get_db)):
    """Queue one isolated edit while keeping the currently published image in place."""
    from ..steps.images import _cached_png_is_usable
    from ..db import acquire_video_publication_lock
    video = acquire_video_publication_lock(db, video.id)
    if video is None:
        raise HTTPException(404, "Video not found")
    clean_id = beat_id.strip()
    if not clean_id:
        raise HTTPException(400, "Beat ID cannot be empty")
    images = next((s for s in video.steps if s.name == "images"), None)
    if not images or images.status not in ("done", "awaiting_approval") or not isinstance(images.output, dict):
        raise HTTPException(409, "Images must be successfully generated before editing a beat")
    block = images.output.get("images") if isinstance(images.output.get("images"), dict) else {}
    items = block.get("items") if isinstance(block.get("items"), list) else []
    target = next((it for it in items if it.get("beat_id") == clean_id or it.get("id") == clean_id), None)
    if not target or target.get("status") != "ok" or not target.get("file"):
        raise HTTPException(404, "Generated image beat not found")
    if body.expected_image_revision and body.expected_image_revision != (target.get("image_revision_id") or "legacy"):
        raise HTTPException(409, "Image changed; refresh before editing")
    from ..styles import resolve_visual_style_preset
    preset = resolve_visual_style_preset(video.visual_style_snapshot, video.visual_style_id, video.visual_style_version)
    if not preset:
        raise HTTPException(409, "Saved visual style is incompatible with image editing")
    root = Path(settings.storage_dir).resolve()
    source = (root / str(target["file"])).resolve()
    if not source.is_relative_to(root) or not source.is_relative_to(root / str(video.id)) or not _cached_png_is_usable(source, root):
        raise HTTPException(409, "Saved source image is missing, unsafe, or invalid")
    active = db.scalar(select(PipelineJob).where(PipelineJob.video_id == video.id, PipelineJob.status.in_(["queued", "running"])))
    if active:
        raise HTTPException(409, "Wait for the active video operation to finish before editing an image")
    revision = target.get("image_revision_id") or hashlib.sha256(source.read_bytes()).hexdigest()
    request = {
        "kind": "image_edit", "request_id": str(uuid.uuid4()), "target_beat_id": clean_id,
        "feedback": body.feedback, "source_file": target["file"], "expected_image_revision": revision,
        "disable_retries": body.disable_retries,
        "source_content_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "visual_style_id": video.visual_style_id, "visual_style_version": video.visual_style_version,
        "visual_style_snapshot_hash": canonical_snapshot_hash(video.visual_style_snapshot),
        "previous_images_status": images.status,
        "previous_video_status": video.status,
        "reused_dependents": [it.get("beat_id") or it.get("id") for it in items if it is not target and it.get("source_image_id") in (target.get("id"), target.get("beat_id"))],
    }
    try:
        job = enqueue_step_job(
            db, video.id, "images", run_all=False, allow_self_awaiting_approval=True,
            max_attempts=1 if body.disable_retries else 3,
            request_payload=request,
        )
    except (JobConflictError, pipeline.PipelineError) as exc:
        raise HTTPException(409, str(exc)) from exc
    return _serialize_job_status(job)


@router.post("/videos/{video_id}/images/beats/{beat_id}/restore", status_code=200)
def restore_beat_image(beat_id: str, body: ImageRestoreBody, video: Video = Depends(get_owned_video), db: Session = Depends(get_db)):
    """Restore a prior file revision without changing any other scene image."""
    from sqlalchemy.orm.attributes import flag_modified
    from ..db import acquire_video_publication_lock
    from ..steps.images import _cached_png_is_usable
    locked = acquire_video_publication_lock(db, video.id)
    images = next((s for s in locked.steps if s.name == "images"), None) if locked else None
    if not images or images.status not in ("done", "awaiting_approval") or not isinstance(images.output, dict):
        raise HTTPException(409, "Images are not available to restore")
    block = images.output.get("images") if isinstance(images.output.get("images"), dict) else {}
    items = list(block.get("items") or [])
    target = next((it for it in items if it.get("beat_id") == beat_id or it.get("id") == beat_id), None)
    if not target:
        raise HTTPException(404, "Generated image beat not found")
    if body.expected_image_revision and body.expected_image_revision != (target.get("image_revision_id") or "legacy"):
        raise HTTPException(409, "Image changed; refresh before restoring")
    active = db.scalar(select(PipelineJob).where(PipelineJob.video_id == video.id, PipelineJob.status.in_(["queued", "running"])))
    if active:
        raise HTTPException(409, "Wait for the active video operation to finish before restoring an image")
    revision = next((r for r in target.get("revisions", []) if r.get("image_revision_id") == body.revision_id), None)
    if not revision or not revision.get("file"):
        raise HTTPException(404, "Image revision not found")
    root = Path(settings.storage_dir).resolve()
    restore_path = (root / revision["file"]).resolve()
    if not restore_path.is_relative_to(root) or not restore_path.is_relative_to(root / str(video.id)) or not _cached_png_is_usable(restore_path, root):
        raise HTTPException(409, "Saved revision is missing, unsafe, or invalid")
    current_path = (root / str(target.get("file") or "")).resolve()
    if not current_path.is_relative_to(root) or not current_path.is_relative_to(root / str(video.id)) or not _cached_png_is_usable(current_path, root):
        raise HTTPException(409, "Current image is missing, unsafe, or invalid")
    current_revision = target.get("image_revision_id") or hashlib.sha256(current_path.read_bytes()).hexdigest()
    revisions = list(target.get("revisions") or [])
    revisions.append({**{k: v for k, v in target.items() if k != "revisions"}, "image_revision_id": current_revision, "saved_at": datetime.now(timezone.utc).isoformat()})
    dependents = [it.get("beat_id") or it.get("id") for it in items if it is not target and it.get("source_image_id") in (target.get("id"), target.get("beat_id"))]
    updated = {**target, **revision, "revisions": revisions, "edit_history": list(target.get("edit_history") or []), "reused_dependents": dependents, "image_revision_id": str(uuid.uuid4()), "restored_from_revision_id": body.revision_id}
    items[items.index(target)] = updated
    output = dict(images.output)
    output["images"] = {**block, "items": items}
    images.output = output
    flag_modified(images, "output")
    pipeline.record_revision(db=db, step=images, output=output, change_summary=f"Restored image beat {beat_id}", user_prompt=None)
    for stage in locked.steps:
        if stage.name in ("render", "subtitles", "subtitle"):
            stage.status = "stale"
    locked.output_path = None
    require_approval = (getattr(locked.channel, "settings", {}) or {}).get("require_approval", True)
    images.status = "awaiting_approval" if require_approval else "done"
    locked.status = "in_progress"
    db.commit()
    return {"status": "restored", "beat_id": beat_id, "image_revision_id": updated["image_revision_id"]}


@router.get("/videos/{video_id}/images/{index}")
def get_scene_image(index: int, video: Video = Depends(get_owned_video)):
    """Serve a scene image by integer index if it has status 'ok', regardless of overall step status."""
    step = next((s for s in video.steps if s.name == "images"), None)
    if not step or not step.output or not isinstance(step.output, dict) or step.status == "stale":
        raise HTTPException(404, f"No images found for video {video.id}")

    items = step.output.get("images", {}).get("items", [])
    # When multiple beats exist in a scene, prioritize Beat 1 (scene anchor)
    target = next(
        (it for it in items if it.get("index") == index and int(it.get("order") or 1) == 1 and it.get("status") == "ok"),
        None,
    )
    if not target:
        target = next((it for it in items if it.get("index") == index and it.get("status") == "ok"), None)
    if not target or not target.get("file"):
        raise HTTPException(404, f"No generated image available for scene {index}")

    storage_root = Path(settings.storage_dir).resolve()
    file_rel = target["file"]
    abs_path = (storage_root / file_rel).resolve()

    # Security check: Ensure the resolved path resides strictly within the storage directory
    try:
        abs_path.relative_to(storage_root)
    except ValueError:
        raise HTTPException(403, "Access to requested file path is forbidden")

    if not abs_path.is_file():
        raise HTTPException(404, f"Image file for scene {index} does not exist on disk")

    prompt_hash = target.get("prompt_hash", "")
    revision_tag = target.get("image_revision_id") or hashlib.sha256(abs_path.read_bytes()).hexdigest()
    headers = {
        "ETag": f'"{revision_tag}-{prompt_hash[:16]}"',
        "Cache-Control": "private, no-cache",
    }
    return FileResponse(path=str(abs_path), media_type="image/png", headers=headers)


@router.get("/videos/{video_id}/audio")
def get_continuous_narration_audio(video: Video = Depends(get_owned_video)):
    """Serve the complete continuous narration audio WAV for a video."""
    step = next((s for s in video.steps if s.name == "voiceover"), None)
    if not step or not step.output or not isinstance(step.output, dict):
        raise HTTPException(404, f"No voiceover found for video {video.id}")

    audio_file_rel = (
        step.output.get("audio_file")
        or step.output.get("file")
        or step.output.get("voiceover", {}).get("audio_file")
    )
    if not audio_file_rel:
        raise HTTPException(404, f"No continuous audio file recorded for video {video.id}")

    storage_root = Path(settings.storage_dir).resolve()
    abs_path = (storage_root / audio_file_rel).resolve()

    try:
        abs_path.relative_to(storage_root)
    except ValueError:
        raise HTTPException(403, "Access to requested file path is forbidden")

    if not abs_path.is_file():
        raise HTTPException(404, f"Continuous audio file does not exist on disk for video {video.id}")

    audio_hash = (
        step.output.get("audio_hash")
        or step.output.get("voiceover", {}).get("audio_hash")
        or ""
    )
    headers = {
        "ETag": f'"{audio_hash}"',
        "Cache-Control": "private, no-cache",
    }
    return FileResponse(path=str(abs_path), media_type="audio/wav", headers=headers)


@router.get("/videos/{video_id}/subtitles")
def get_video_subtitles(video: Video = Depends(get_owned_video)):
    """Retrieve the synchronized subtitle data and word-level timestamps for a video."""
    step = next((s for s in video.steps if s.name in ("subtitles", "subtitle")), None)
    if not step or not step.output or not isinstance(step.output, dict):
        raise HTTPException(404, f"No subtitles found for video {video.id}")

    subtitles_data = step.output.get("subtitles")
    if not subtitles_data:
        raise HTTPException(404, f"Subtitles data is not ready for video {video.id}")

    if isinstance(subtitles_data, dict) and not subtitles_data.get("style"):
        return {**subtitles_data, "style": "clean_cinematic"}

    return subtitles_data


