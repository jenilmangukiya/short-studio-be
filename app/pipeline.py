"""Pipeline engine for queued creative and production stages.

Handlers receive ``(video, prev_outputs, step)`` and return JSON-serialisable
outputs. New videos use the unified Creative handler; the former Script and
Creative Direction handlers remain registered to finish persisted legacy jobs.
"""
import copy
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import func, inspect as sa_inspect, select
from sqlalchemy.orm import Session

from .config import settings
from .db import SessionLocal
from .models import PipelineJob, Video, VideoStep, VideoStepRevision
from .styles import canonical_snapshot_hash

STEPS = [
    "creative",
    "video_bible",
    "storyboard",
    "images",
    "voiceover",
    "render",
    "subtitles",
]

LEGACY_STEPS = ["script", "storyboard", "images", "voiceover", "render", "subtitles"]
LEGACY_CREATIVE_STEPS = ("creative_direction", "script")
LEGACY_EIGHT_STEPS = ["creative_direction", "script", *STEPS[1:]]


from .exceptions import PipelineError


def _now():
    return datetime.now(timezone.utc)


def _normalize_dt(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _mark_job_superseded(job: PipelineJob) -> None:
    state = dict(job.operation_state or {})
    state.update(
        attempt_state="superseded",
        failure_code="superseded",
        current_operation=None,
        operation_started_at=None,
        operation_deadline_at=None,
        progress_current=None,
        progress_total=None,
        progress_label=None,
        updated_at=_now().isoformat(),
    )
    job.operation_state = state
    job.finished_at = _now()
    job.lease_token = None
    job.lease_expires_at = None


def _dir(video: Video) -> Path:
    p = Path(settings.storage_dir) / str(video.id)
    p.mkdir(parents=True, exist_ok=True)
    return p


from .steps.creative_direction import generate_creative_direction_step
from .steps.script import generate_script_step
from .steps.creative import (
    creative_components_from_steps,
    generate_creative_package,
    project_pipeline_outputs,
    validate_and_refresh_package,
)
from .steps.video_bible import generate_video_bible_step
from .steps.storyboard import generate_storyboard_step
from .steps.images import generate_images_step
from .steps.voiceover import generate_voiceover_step
from .steps.render import generate_render_step
from .steps.subtitles import generate_subtitles_step


# ---------- handlers ----------
def h_creative_direction(video, prev, step):
    return generate_creative_direction_step(video, prev, step)


def h_video_bible(video, prev, step):
    return generate_video_bible_step(video, prev, step)


def h_script(video, prev, step):
    return generate_script_step(video, prev, step)


def h_creative(video, prev, step):
    channel = getattr(video, "channel", None)
    settings = getattr(channel, "settings", None) if channel else None
    previous = step.output if isinstance(step.output, dict) and step.output.get("script") else None
    return generate_creative_package(
        topic=getattr(video, "topic", ""),
        description=getattr(video, "description", None),
        channel_name=getattr(channel, "name", None) if channel else None,
        channel_niche=getattr(channel, "niche", None) if channel else None,
        channel_settings=settings,
        visual_style_id=getattr(video, "visual_style_id", None),
        visual_style_snapshot=getattr(video, "visual_style_snapshot", None),
        duration_mode=getattr(video, "duration_mode", "auto"),
        target_duration=getattr(video, "target_duration", None),
        previous_package=previous,
        revision_instruction=getattr(step, "user_prompt", None),
    ).model_dump(mode="json")


def h_storyboard(video, prev, step):
    return generate_storyboard_step(video, prev, step)


def h_images(video, prev, step):
    edit_request = getattr(step, "_request_payload", None)
    if isinstance(edit_request, dict) and edit_request.get("kind") == "image_edit":
        from .steps.images import edit_single_image_step
        return edit_single_image_step(video, prev, step, edit_request)
    return generate_images_step(video, prev, step)


def h_voiceover(video, prev, step):
    return generate_voiceover_step(video, prev, step)


def h_render(video, prev, step):
    return generate_render_step(video, prev, step)


def h_subtitles(video, prev, step):
    return generate_subtitles_step(video, prev, step)


HANDLERS = {
    "creative": h_creative,
    "creative_direction": h_creative_direction,
    "script": h_script,
    "video_bible": h_video_bible,
    "storyboard": h_storyboard,
    "images": h_images,
    "voiceover": h_voiceover,
    "render": h_render,
    "subtitles": h_subtitles,
    "subtitle": h_subtitles,
}


def script_projection_from_steps(steps) -> dict[str, Any] | None:
    script_data, _ = creative_components_from_steps(steps)
    return {"script": script_data} if script_data else None


def creative_direction_projection_from_steps(steps) -> dict[str, Any] | None:
    _, direction_data = creative_components_from_steps(steps)
    return {"creative_direction": direction_data} if direction_data else None


def validate_step_action(video: Video, step_name: str, action: str) -> None:
    """Validate an API operation against persisted rows and legacy safety rules."""
    step = next((s for s in (video.steps or []) if s.name == step_name), None)
    if step is None:
        raise PipelineError(f"Step '{step_name}' not found on video")
    if step_name in LEGACY_CREATIVE_STEPS and action != "approve":
        raise PipelineError(
            "Legacy Creative Direction and Script may be read and approved to finish an existing job, "
            "but cannot be independently regenerated, edited, or rolled back."
        )


# ---------- engine ----------
def record_revision(
    db: Session,
    step: VideoStep,
    output: dict | None,
    change_summary: str | None = None,
    user_prompt: str | None = None,
) -> VideoStepRevision | None:
    """Save an immutable revision snapshot for a step's output with concurrency-safe monotonic numbering.

    Locks the parent `VideoStep` row (`FOR UPDATE`, subordinate to `Video` publication lock) so
    concurrent transactions serialize before reading the authoritative transaction-visible
    `MAX(version)`, and synchronizes any already-loaded `step.revisions` ORM collection.
    """
    if not output:
        return None

    # Serialize revision version allocation on this VideoStep row across concurrent transactions
    if step.id is not None:
        db.execute(
            select(VideoStep.id).where(VideoStep.id == step.id).with_for_update()
        ).first()
        db_max_ver = (
            db.scalar(
                select(func.coalesce(func.max(VideoStepRevision.version), 0)).where(
                    VideoStepRevision.step_id == step.id
                )
            )
            or 0
        )
    else:
        db_max_ver = 0

    step_state = sa_inspect(step)
    revs_loaded = "revisions" not in step_state.unloaded
    mem_max_ver = max((r.version for r in (step.revisions or [])), default=0) if revs_loaded else 0
    next_ver = max(int(db_max_ver), int(mem_max_ver)) + 1

    rev = VideoStepRevision(
        step_id=step.id,
        version=next_ver,
        output=output,
        user_prompt=user_prompt,
        change_summary=change_summary,
    )
    db.add(rev)
    db.flush()

    if revs_loaded and rev not in step.revisions:
        step.revisions.append(rev)
    return rev


def init_steps(db: Session, video: Video, steps: list[str] | None = None):
    step_names = steps if steps is not None else STEPS
    for i, name in enumerate(step_names):
        db.add(VideoStep(video_id=video.id, name=name, position=i, status="pending"))
    video.status = "in_progress"
    db.commit()
    db.refresh(video)


def claim_next_step(db: Session, video_id) -> VideoStep:
    """Lock the video row, pick the first non-done step, mark it running.
    Prevents advancing if any step is currently awaiting approval."""
    video = db.scalar(
        select(Video).where(Video.id == video_id).with_for_update().execution_options(populate_existing=True)
    )
    if not video.steps:
        raise PipelineError("Video not started yet")
    if any(s.status == "running" for s in video.steps):
        raise PipelineError("A step is already running")
    for s in video.steps:
        if s.status == "awaiting_approval":
            raise PipelineError(f"Step '{s.name}' is awaiting approval before advancing")
    step = next((s for s in video.steps if s.status != "done"), None)
    if not step:
        raise PipelineError("All steps already completed")
    step.status, step.error, step.started_at = "running", None, _now()
    video.status = "in_progress"
    db.commit()
    return step


def execute(video_id, step_name: str, run_all: bool = False):
    """Runs in a background task with its own session (later: move to a worker queue)."""
    with SessionLocal() as db:
        name = step_name
        while name:
            video = db.scalar(
                select(Video).where(Video.id == video_id).execution_options(populate_existing=True)
            )
            step = next(s for s in video.steps if s.name == name)
            prev = project_pipeline_outputs({
                s.name: s.output for s in video.steps
                if s.status in ("done", "awaiting_approval") and s.output
            })
            if step.status != "running" or step.started_at is None:
                step.status = "running"
                step.started_at = _now()
                step.error = None
                db.commit()
            start_started_at = _normalize_dt(step.started_at)
            start_snapshot_hash = canonical_snapshot_hash(getattr(video, "visual_style_snapshot", None))
            start_style_id = getattr(video, "visual_style_id", None)
            try:
                step.output = HANDLERS[name](video, prev, step)
                step.error = None
            except Exception as exc:  # noqa: BLE001
                db.rollback()
                video = db.scalar(
                    select(Video).where(Video.id == video_id).execution_options(populate_existing=True)
                )
                step = next((s for s in (video.steps if video else []) if s.name == name), None)
                if not video or not step:
                    return

                curr_snapshot_hash = canonical_snapshot_hash(getattr(video, "visual_style_snapshot", None))
                curr_style_id = getattr(video, "visual_style_id", None)
                curr_started_at = _normalize_dt(step.started_at)
                is_superseded = (
                    step.status != "running"
                    or (start_started_at is not None and curr_started_at != start_started_at)
                    or (start_snapshot_hash and curr_snapshot_hash != start_snapshot_hash)
                    or (start_style_id and curr_style_id != start_style_id)
                )
                if is_superseded:
                    return

                step.status, step.error, step.finished_at = "failed", str(exc)[:2000], _now()
                video.status = "failed"
                db.commit()
                return

            # Concurrency Protection: verify step hasn't become stale or execution superseded
            step_state = db.execute(
                select(VideoStep.status, VideoStep.started_at).where(VideoStep.id == step.id)
            ).first()
            video_state = db.execute(
                select(Video.visual_style_snapshot, Video.visual_style_id).where(Video.id == video_id)
            ).first()
            curr_status = step_state[0] if step_state else None
            curr_started_at = _normalize_dt(step_state[1]) if step_state else None
            curr_snapshot_hash = canonical_snapshot_hash(video_state[0] if video_state else None)
            curr_style_id = video_state[1] if video_state else None

            if (
                curr_status != "running"
                or (start_started_at is not None and curr_started_at != start_started_at)
                or (start_snapshot_hash and curr_snapshot_hash != start_snapshot_hash)
                or (start_style_id and curr_style_id != start_style_id)
            ):
                return

            step.finished_at = _now()

            # Record version snapshot for this generation
            summary = f"Generation with prompt: {step.user_prompt}" if step.user_prompt else "Initial generation"
            record_revision(
                db=db,
                step=step,
                output=step.output,
                change_summary=summary,
                user_prompt=step.user_prompt,
            )

            # Gatekeeping policy check
            channel_settings = getattr(video.channel, "settings", {}) or {}
            require_approval = channel_settings.get("require_approval", True)
            pause_for_approval = require_approval and (not run_all or channel_settings.get("strict_approval", False))

            if pause_for_approval:
                step.status = "awaiting_approval"
                video.status = "in_progress"
                db.commit()
                break

            step.status = "done"
            nxt = next((s for s in video.steps if s.status != "done"), None)
            video.status = "in_progress" if nxt else "completed"
            if nxt and run_all:
                nxt.status, nxt.error, nxt.started_at = "running", None, _now()
                name = nxt.name
            else:
                name = None
            db.commit()


def approve_step(db: Session, video: Video, step_name: str) -> VideoStep:
    """Approve a step currently awaiting approval and transition it to done."""
    from .db import acquire_video_publication_lock
    video = acquire_video_publication_lock(db, video.id)
    if video is None:
        raise PipelineError("Video not found")
    step = next((s for s in video.steps if s.name == step_name), None)
    if not step:
        raise PipelineError(f"Step '{step_name}' not found")
    if step.status != "awaiting_approval":
        raise PipelineError(f"Step '{step_name}' is not awaiting approval (status: {step.status})")

    # Strict validation of Storyboard before approval
    if step.name == "storyboard":
        if isinstance(step.output, dict) and isinstance(step.output.get("meta"), dict):
            if step.output["meta"].get("audio_direction_stale") is True:
                raise PipelineError(
                    "Cannot approve storyboard: audio intentions are stale after a Video Bible "
                    "audio_direction update. Regenerate audio intentions first."
                )
        from .steps.storyboard import validate_storyboard_narrative_and_beats
        script_data, _ = creative_components_from_steps(video.steps)
        script_narration = (script_data or {}).get("narration", "")
        if script_narration and step.output and isinstance(step.output, dict):
            sb_content = step.output.get("storyboard") if isinstance(step.output.get("storyboard"), dict) else step.output
            scenes = sb_content.get("scenes") if isinstance(sb_content, dict) else None
            if scenes is None and isinstance(step.output.get("scenes"), list):
                scenes = step.output.get("scenes")
            if scenes is None or not isinstance(scenes, list) or len(scenes) == 0:
                raise PipelineError("Cannot approve storyboard: missing or empty 'scenes'.")
            try:
                validate_storyboard_narrative_and_beats(scenes, script_narration)
            except Exception as e:
                raise PipelineError(f"Cannot approve storyboard: {e}") from e

    step.status = "done"
    all_done = all(s.status == "done" for s in video.steps)
    video.status = "completed" if all_done else "in_progress"
    db.commit()
    db.refresh(step)
    return step


def _validate_images_ready_for_downstream(video: Video, target_step_name: str, action: str = "rerun") -> None:
    """Validate that the upstream images step is ready before rerun or rollback of downstream steps.

    Downstream steps (render, subtitles, subtitle) require completed images.
    If the images step is missing, or not in 'done' status (e.g. stale, pending, running, failed),
    a PipelineError is raised so callers return HTTP 409 Conflict.
    """
    if target_step_name in ("render", "subtitles", "subtitle"):
        images_step = next((s for s in (video.steps or []) if s.name == "images"), None)
        if not images_step:
            raise PipelineError(f"Cannot {action} '{target_step_name}': images step is missing")
        if images_step.status != "done":
            raise PipelineError(
                f"Cannot {action} '{target_step_name}': images step is not ready (status: {images_step.status})"
            )


def rerun_step(
    db: Session,
    video: Video,
    step_name: str,
    prompt: str | None,
    subtitle_style: str | None = None,
):
    """Reset one step (with optional revision prompt) and mark downstream steps stale.
    Cancels any queued jobs and ensures no worker is actively executing."""
    if step_name in LEGACY_CREATIVE_STEPS:
        raise PipelineError(
            "Legacy Creative Direction and Script cannot be regenerated independently; "
            "existing paired outputs are retained for compatibility."
        )
    from .db import acquire_video_publication_lock
    locked_video = acquire_video_publication_lock(db, video.id)
    if locked_video is None:
        raise PipelineError("Video not found")
    video = locked_video
    _validate_images_ready_for_downstream(video, step_name, action="rerun")

    if any(s.status == "running" for s in video.steps):
        raise PipelineError("A step is running; wait for it to finish")

    # Check for active worker jobs
    active_jobs = db.scalars(
        select(PipelineJob).where(
            PipelineJob.video_id == video.id,
            PipelineJob.status.in_(["queued", "running"]),
        )
    ).all()
    if any(j.status == "running" for j in active_jobs):
        raise PipelineError("A step is actively executing; wait for worker to finish before rerunning")
    for j in active_jobs:
        j.status = "cancelled"
        _mark_job_superseded(j)

    target = next((s for s in video.steps if s.name == step_name), None)
    if not target:
        raise PipelineError("Video not started yet")

    if target.output:
        record_revision(
            db=db,
            step=target,
            output=target.output,
            change_summary=f"Archived before rerun with prompt: '{prompt}'" if prompt else "Archived before rerun",
            user_prompt=target.user_prompt,
        )

    for s in video.steps:
        if s.position == target.position:
            s.status, s.user_prompt, s.error = "pending", prompt, None
            if s.name in ("subtitles", "subtitle") and subtitle_style:
                if isinstance(s.output, dict):
                    new_out = dict(s.output)
                    sub_dict = dict(new_out.get("subtitles") or {})
                    sub_dict["style"] = subtitle_style
                    new_out["subtitles"] = sub_dict
                    s.output = new_out
                else:
                    s.output = {"subtitles": {"style": subtitle_style}}
        elif s.position > target.position and (
            target.name == "creative" or s.status in ("done", "awaiting_approval")
        ):
            s.status = "stale"
    video.status = "in_progress"
    if target.name not in ("subtitles", "subtitle"):
        video.output_path = None
    db.commit()


def _validate_storyboard_beats_directly(scenes: list[Any]) -> None:
    """Validate visual beat structure and canonical motion plans directly when present."""
    from .schemas import BeatMotionPlan
    from .steps.storyboard import SceneInput, VisualBeat

    for idx, raw_scene in enumerate(scenes, start=1):
        if not isinstance(raw_scene, (dict, SceneInput)):
            raise PipelineError(f"Scene {idx} is malformed (expected dict or SceneInput).")
        sc_dict = raw_scene.model_dump() if hasattr(raw_scene, "model_dump") else raw_scene
        beats = sc_dict.get("visual_beats") or sc_dict.get("beats")
        if not beats:
            continue
        if not isinstance(beats, list):
            raise PipelineError(f"Scene {idx} visual_beats must be a list.")
        for b_idx, raw_beat in enumerate(beats, start=1):
            if not isinstance(raw_beat, (dict, VisualBeat)):
                raise PipelineError(f"Scene {idx} beat {b_idx} is malformed (expected dict or VisualBeat).")
            b_dict = raw_beat.model_dump() if hasattr(raw_beat, "model_dump") else raw_beat
            b_id = b_dict.get("id")
            if not b_id or not str(b_id).strip():
                raise PipelineError(f"Scene {idx} beat {b_idx} is missing required 'id'.")
            raw_motion = b_dict.get("motion")
            if raw_motion is None:
                raise PipelineError(
                    f"Scene {idx} beat {b_idx} is missing required 'motion' plan. "
                    "Every visual beat must explicitly specify movement and intensity."
                )
            if not isinstance(raw_motion, (dict, BeatMotionPlan)):
                raise PipelineError(
                    f"Scene {idx} beat {b_idx} has invalid motion plan (expected dict or BeatMotionPlan)."
                )
            try:
                BeatMotionPlan.model_validate(raw_motion)
            except Exception as e:
                raise PipelineError(
                    f"Scene {idx} beat {b_idx} has invalid motion plan: {e}"
                ) from e


def _preserve_beat_final_prompts(old_output: dict[str, Any], new_output: dict[str, Any]) -> None:
    """Preserve authoritative final_prompt when caller payload omits it during motion-only edits."""
    def _extract(out: dict[str, Any]) -> list[dict[str, Any]] | None:
        if not isinstance(out, dict):
            return None
        sb = out.get("storyboard")
        if isinstance(sb, dict) and isinstance(sb.get("scenes"), list):
            return sb["scenes"]
        if isinstance(out.get("scenes"), list):
            return out["scenes"]
        return None

    old_scenes = _extract(old_output)
    new_scenes = _extract(new_output)
    if not old_scenes or not new_scenes or len(old_scenes) != len(new_scenes):
        return
    for s_old, s_new in zip(old_scenes, new_scenes):
        if not isinstance(s_old, dict) or not isinstance(s_new, dict):
            continue
        b_old_list = s_old.get("visual_beats") or s_old.get("beats") or []
        b_new_list = s_new.get("visual_beats") or s_new.get("beats") or []
        if len(b_old_list) != len(b_new_list):
            continue
        for bo, bn in zip(b_old_list, b_new_list):
            if isinstance(bo, dict) and isinstance(bn, dict):
                if bn.get("final_prompt") is None and bo.get("final_prompt") is not None:
                    if bn.get("visual_description") == bo.get("visual_description"):
                        bn["final_prompt"] = bo["final_prompt"]


def _reconcile_storyboard_audio_plan(
    old_output: dict | None,
    candidate_output: dict,
    video: Video,
    *,
    force_refresh: bool = False,
    reuse_source_plan: dict | None = None,
    is_rollback: bool = False,
) -> None:
    """Re-resolve storyboard resolved_audio_plan and reconcile audio metadata authoritatively on the server.

    Ensures:
    - Client-supplied `resolved_audio_plan` data can never bypass server-side eligibility,
      contextual suitability, or SHA-256 disk integrity checks.
    - Explicit `intentional_silence` decisions are preserved across motion-only edits,
      re-resolution, force refresh, and rollback when intentions are unchanged, while
      adding active intentions or removing all previous active intentions to `[]` never
      falsely retains or infers `intentional_silence=True`.
    - Pure motion-only / no-op edits with unchanged intentions and untampered server plans
      skip unnecessary re-resolution while keeping `classify_storyboard_changes` accurate.
    - Canonical planning metadata and `audio_plan_identity_hash` stay consistent with the
      authoritative plan across PATCH, rollback, and audio regeneration operations.
    - Legacy storyboards with no audio planning fields remain untouched.
    """
    from .audio.ai_planner import reconcile_storyboard_audio_metadata
    from .audio.planning import AudioIntention, ResolvedAudioPlan
    from .audio.resolver import AudioResolver
    from .audio.variety import load_recent_music_usage

    old_sb = (
        old_output.get("storyboard")
        if isinstance(old_output, dict) and isinstance(old_output.get("storyboard"), dict)
        else (old_output if isinstance(old_output, dict) else {})
    )
    cand_sb = (
        candidate_output.get("storyboard")
        if isinstance(candidate_output.get("storyboard"), dict)
        else candidate_output
    )
    if not isinstance(cand_sb, dict):
        return

    # Always strip any client-provided resolved_audio_plan before server-side reconciliation
    had_client_plan = "resolved_audio_plan" in cand_sb
    client_plan_raw = cand_sb.pop("resolved_audio_plan", None)

    has_audio_state = (
        "audio_intentions" in cand_sb
        or "audio_intentions" in old_sb
        or "resolved_audio_plan" in old_sb
        or had_client_plan
        or force_refresh
    )
    if not has_audio_state:
        return

    raw_old_intentions = old_sb.get("audio_intentions") or []
    old_intentions = [
        it if isinstance(it, AudioIntention) else AudioIntention.model_validate(it)
        for it in raw_old_intentions
    ]

    raw_new_intentions = cand_sb.get("audio_intentions")
    if raw_new_intentions is None:
        raw_new_intentions = raw_old_intentions
    new_intentions = [
        it if isinstance(it, AudioIntention) else AudioIntention.model_validate(it)
        for it in raw_new_intentions
    ]

    old_intentions_dump = [it.model_dump(mode="json") for it in old_intentions]
    new_intentions_dump = [it.model_dump(mode="json") for it in new_intentions]
    intentions_changed = old_intentions_dump != new_intentions_dump

    # Collect global context constraints from authoritative Video Bible step (if present)
    global_constraints: list[str] = []
    vb_step = next((s for s in (video.steps or []) if s.name == "video_bible"), None)
    vb_dict = None
    if vb_step and isinstance(vb_step.output, dict):
        vb_dict = vb_step.output.get("video_bible") if isinstance(vb_step.output.get("video_bible"), dict) else vb_step.output
    elif isinstance(cand_sb.get("video_bible"), dict):
        vb_dict = cand_sb.get("video_bible")
    if isinstance(vb_dict, dict) and isinstance(vb_dict.get("audio_direction"), dict):
        raw_c = vb_dict["audio_direction"].get("context_constraints") or []
        global_constraints = [str(c).strip() for c in raw_c if c and str(c).strip()]

    prev_plan_raw = reuse_source_plan if reuse_source_plan is not None else old_sb.get("resolved_audio_plan")
    prev_plan_obj: ResolvedAudioPlan | None = None
    if isinstance(prev_plan_raw, dict):
        try:
            prev_plan_obj = ResolvedAudioPlan.model_validate(prev_plan_raw)
        except Exception:
            prev_plan_obj = None

    def _norm_plan_cmp(raw_p: Any) -> Any:
        if not isinstance(raw_p, dict):
            return raw_p
        norm = {k: v for k, v in raw_p.items() if k != "resolved_at"}
        if isinstance(norm.get("items"), list):
            norm["items"] = [
                {
                    ik: iv
                    for ik, iv in item.items()
                    if ik not in ("reused_previous_selection", "selection_rationale", "selected_asset_summary")
                }
                if isinstance(item, dict)
                else item
                for item in norm["items"]
            ]
        return norm

    client_plan_tampered = False
    if had_client_plan:
        if prev_plan_raw is None:
            client_plan_tampered = True
        elif _norm_plan_cmp(client_plan_raw) != _norm_plan_cmp(prev_plan_raw):
            client_plan_tampered = True

    constraints_unchanged = (
        prev_plan_obj is not None
        and sorted(prev_plan_obj.context_constraints) == sorted(global_constraints)
    )

    if (
        not is_rollback
        and not force_refresh
        and not intentions_changed
        and not client_plan_tampered
        and prev_plan_obj is not None
        and constraints_unchanged
    ):
        # Unchanged audio intentions and untampered authoritative plan (e.g. motion-only or no-op PATCH):
        # avoid unnecessary re-resolution and preserve authoritative plan + intentional_silence verbatim.
        rebuilt = prev_plan_obj
        cand_sb["audio_intentions"] = new_intentions_dump
        cand_sb["resolved_audio_plan"] = copy.deepcopy(prev_plan_raw)
    else:
        # Determine authoritative intentional_silence flag without ever inferring silence from bare `[]`
        has_active_non_silent = any(it.playback.behavior != "silence" for it in new_intentions)
        if has_active_non_silent:
            target_intentional_silence = False
        elif new_intentions:
            # All explicit intentions have playback.behavior == "silence"
            target_intentional_silence = True
        elif not intentions_changed and prev_plan_obj is not None:
            # Unchanged empty intentions [] -> [] (re-resolve, force_refresh, rollback, or spoof cleanup):
            # preserve prior explicit creative silence decision cleanly.
            target_intentional_silence = bool(prev_plan_obj.intentional_silence)
        else:
            # User removed previously active intentions to bare [] -> NEVER assume intentional silence.
            target_intentional_silence = False

        # Synchronous HTTP reconciliation (PATCH / rollback / re_resolve / update_intentions)
        # holds the Video publication lock and MUST remain strictly local-only (zero external network I/O).
        resolver = AudioResolver(
            auto_discovery_enabled=False,
            discovery_provider=None,
            recent_music_usage=load_recent_music_usage(video),
        )
        rebuilt = resolver.resolve_plan(
            intentions=new_intentions,
            global_constraints=global_constraints,
            previous_plan=prev_plan_raw,
            force_refresh=force_refresh,
            intentional_silence=target_intentional_silence,
        )
        cand_sb["audio_intentions"] = new_intentions_dump
        cand_sb["resolved_audio_plan"] = rebuilt.model_dump(mode="json")

    visual_changed = old_sb.get("scenes") != cand_sb.get("scenes")
    reconcile_storyboard_audio_metadata(
        candidate_output=candidate_output,
        old_intentions=old_intentions,
        new_intentions=new_intentions,
        resolved_plan=rebuilt,
        intentions_changed=intentions_changed,
        is_rollback=is_rollback,
        script_output=script_projection_from_steps(video.steps),
        visual_changed=visual_changed,
    )


def update_step_content(
    db: Session,
    video: Video,
    step_name: str,
    updated_payload: dict,
    change_summary: str | None = None,
) -> VideoStep:
    """Inline revision of a step's output payload (e.g. script narration, scene image prompts).
    Automatically saves revision history, updates output, and selectively marks downstream steps stale."""
    if step_name in LEGACY_CREATIVE_STEPS:
        raise PipelineError(
            "Legacy Creative Direction and Script cannot be edited independently; "
            "their persisted outputs are retained unchanged."
        )
    target = next((s for s in video.steps if s.name == step_name), None)
    if not target:
        raise PipelineError(f"Step '{step_name}' not found")

    # Transactional publication locking
    from .db import acquire_video_publication_lock
    locked_video = acquire_video_publication_lock(db, video.id)
    if locked_video is None:
        raise PipelineError("Video not found")
    video = locked_video
    target = next((s for s in video.steps if s.name == step_name), None)
    if not target:
        raise PipelineError(f"Step '{step_name}' not found")
    if not target.output:
        raise PipelineError("Cannot edit step without existing output")

    # Construct candidate new output in memory for validation and change classification
    audio_force_refresh = False
    new_output = dict(target.output)
    if target.name == "creative":
        if not isinstance(updated_payload.get("script"), dict) or not isinstance(
            updated_payload.get("creative_direction"), dict
        ):
            raise PipelineError(
                "Creative package edits must include both 'script' and 'creative_direction' "
                "so narration and production guidance are revised together."
            )
        if not updated_payload["script"] or not updated_payload["creative_direction"]:
            raise PipelineError(
                "Creative package edits must include non-empty Script and Creative Direction updates."
            )
        for key in ("script", "creative_direction"):
            new_output[key] = {**(new_output.get(key) or {}), **updated_payload[key]}
        # Generation metadata and warnings are server-owned; preserve model provenance.
        new_output["meta"] = copy.deepcopy(target.output.get("meta") or {})
        try:
            new_output = validate_and_refresh_package(new_output, video, mark_content_edited=True)
        except (ValueError, TypeError) as exc:
            raise PipelineError(f"Cannot update creative package: {exc}") from exc
    else:
        for k, v in updated_payload.items():
            if k == "audio_force_refresh":
                audio_force_refresh = bool(v)
                continue
            if isinstance(v, dict) and isinstance(new_output.get(k), dict):
                merged_sub = {**new_output[k], **v}
                if k == "storyboard" and "audio_force_refresh" in merged_sub:
                    audio_force_refresh = bool(merged_sub.pop("audio_force_refresh"))
                new_output[k] = merged_sub
            else:
                new_output[k] = v

    # Never trust client-supplied server-owned metadata or warnings on storyboard PATCH
    if target.name == "storyboard":
        from .audio.ai_planner import SERVER_OWNED_STORYBOARD_META_KEYS

        prev_meta = target.output.get("meta") if isinstance(target.output.get("meta"), dict) else {}
        if isinstance(new_output.get("meta"), dict):
            cleaned_meta = {
                k: v for k, v in new_output["meta"].items()
                if k not in SERVER_OWNED_STORYBOARD_META_KEYS
            }
            for k in SERVER_OWNED_STORYBOARD_META_KEYS:
                if k in prev_meta:
                    cleaned_meta[k] = copy.deepcopy(prev_meta[k])
            new_output["meta"] = cleaned_meta
        elif prev_meta:
            new_output["meta"] = copy.deepcopy(prev_meta)

        if "warnings" in target.output:
            new_output["warnings"] = copy.deepcopy(target.output["warnings"])
        elif "warnings" in updated_payload:
            new_output.pop("warnings", None)

    change_type: str = "non_motion"
    vb_change_type: str = "non_audio"
    if target.name == "video_bible":
        from .steps.video_bible import classify_video_bible_changes
        vb_change_type = classify_video_bible_changes(target.output, new_output)
    elif target.name == "storyboard":
        from .audio.planning import validate_audio_intentions
        from .steps.storyboard import classify_storyboard_changes, validate_storyboard_narrative_and_beats

        sb_content = new_output.get("storyboard") if isinstance(new_output.get("storyboard"), dict) else new_output
        scenes = sb_content.get("scenes") if isinstance(sb_content, dict) else None
        if scenes is None and isinstance(new_output.get("scenes"), list):
            scenes = new_output.get("scenes")
        if scenes is None or not isinstance(scenes, list) or len(scenes) == 0:
            raise PipelineError("Cannot update storyboard: missing or empty 'scenes'.")

        script_data, _ = creative_components_from_steps(video.steps)
        script_narration = (script_data or {}).get("narration", "")
        if script_narration:
            try:
                validate_storyboard_narrative_and_beats(scenes, script_narration, require_motion=True)
            except Exception as e:
                raise PipelineError(f"Cannot update storyboard: {e}") from e
        else:
            _validate_storyboard_beats_directly(scenes)

        edited_audio_intentions = sb_content.get("audio_intentions") if isinstance(sb_content, dict) else None
        if edited_audio_intentions is not None:
            if not isinstance(edited_audio_intentions, list):
                raise PipelineError("Cannot update storyboard: 'audio_intentions' must be a list.")
            audio_errors = validate_audio_intentions(
                edited_audio_intentions,
                scenes=scenes,
                script_narration=script_narration,
            )
            if audio_errors:
                raise PipelineError(
                    "Cannot update storyboard: invalid audio intention(s): " + "; ".join(audio_errors)
                )

        _preserve_beat_final_prompts(target.output, new_output)

        # Authoritatively rebuild resolved_audio_plan & metadata server-side (ignoring any client-supplied plan/meta)
        _reconcile_storyboard_audio_plan(
            old_output=target.output,
            candidate_output=new_output,
            video=video,
            force_refresh=audio_force_refresh,
        )

        change_type = classify_storyboard_changes(target.output, new_output)

    # Active jobs and running steps handling
    active_jobs = db.scalars(
        select(PipelineJob).where(
            PipelineJob.video_id == video.id,
            PipelineJob.status.in_(["queued", "running"]),
        )
    ).all()

    if target.name == "storyboard" and change_type in ("motion_only", "audio_only", "motion_and_audio_only"):
        upstream_step_names = ("creative", "script", "storyboard", "images", "voiceover")
        upstream_running = [s for s in video.steps if s.name in upstream_step_names and s.status == "running"]
        upstream_jobs = [j for j in active_jobs if j.step_name in upstream_step_names]
        if upstream_running or upstream_jobs:
            kind_label = {
                "motion_only": "motion",
                "audio_only": "audio",
                "motion_and_audio_only": "motion and audio",
            }[change_type]
            raise PipelineError(f"Cannot modify storyboard {kind_label} while upstream generation jobs are active")

        # Safely cancel/supersede downstream render/subtitle jobs
        now = _now()
        for job in active_jobs:
            if job.step_name in ("render", "subtitles", "subtitle"):
                job.status = "cancelled"
                _mark_job_superseded(job)
                job.finished_at = now
                job.lease_token = None
                job.lease_expires_at = None
    elif target.name == "storyboard" and change_type == "no_op":
        pass
    else:
        if any(s.status == "running" for s in video.steps):
            raise PipelineError("A step is running; wait for it to finish")
        if active_jobs:
            raise PipelineError("Cannot modify step while background jobs are queued or executing")

    # 1. Snapshot the current output into revisions before overwriting
    record_revision(
        db=db,
        step=target,
        output=target.output,
        change_summary="Previous version before inline edit",
        user_prompt=target.user_prompt,
    )

    if target.name in ("subtitles", "subtitle"):
        new_output["captioned_video_path"] = None
        if isinstance(new_output.get("subtitles"), dict):
            new_output["subtitles"] = {
                **new_output["subtitles"],
                "captioned_file": None,
                "captioned_video_path": None,
            }
        if isinstance(new_output.get("meta"), dict):
            new_output["meta"] = {
                **new_output["meta"],
                "captioned_burned": False,
            }
        else:
            new_output["meta"] = {"captioned_burned": False}

    target.output = new_output
    if target.name == "creative":
        target.status = "awaiting_approval"

    # 3. Snapshot new output
    record_revision(
        db=db,
        step=target,
        output=target.output,
        change_summary=change_summary or "Inline content revision",
        user_prompt=target.user_prompt,
    )

    # 4. Invalidate downstream steps
    if target.name == "creative":
        # Every production artifact derives from the narration or its creative guidance.
        for s in video.steps:
            if s.position > target.position:
                s.status = "stale"
        video.output_path = None
        video.status = "in_progress"
    elif target.name == "storyboard":
        if change_type == "no_op":
            # No-op: keep all downstream steps and outputs untouched
            pass
        elif change_type in ("motion_only", "audio_only", "motion_and_audio_only"):
            # Motion-only, audio-only, or combined motion+audio edit: preserve Script, Images, Voiceover, and alignment.
            # Invalidate ONLY render and subtitles.
            for s in video.steps:
                if s.name in ("render", "subtitles", "subtitle") and s.status in ("done", "awaiting_approval", "running"):
                    s.status = "stale"

            video.output_path = None
            video.status = "in_progress"

            subtitles_step = next((s for s in video.steps if s.name in ("subtitles", "subtitle")), None)
            if subtitles_step and isinstance(subtitles_step.output, dict):
                sub_out = dict(subtitles_step.output)
                sub_out["captioned_video_path"] = None
                if isinstance(sub_out.get("subtitles"), dict):
                    sub_inner_upd = {
                        **sub_out["subtitles"],
                        "captioned_file": None,
                        "captioned_video_path": None,
                    }
                    # Preserve subtitles["visual_provenance"] on audio_only edits so Phase 3E can
                    # losslessly remux the unchanged captioned video stream without re-burning ASS!
                    if change_type != "audio_only":
                        sub_inner_upd["visual_provenance"] = None
                    sub_out["subtitles"] = sub_inner_upd
                if isinstance(sub_out.get("meta"), dict):
                    sub_out["meta"] = {
                        **sub_out["meta"],
                        "captioned_burned": False,
                    }
                subtitles_step.output = sub_out
        else:  # non_motion
            for s in video.steps:
                if s.position > target.position and s.status in ("done", "awaiting_approval", "running"):
                    s.status = "stale"
            video.output_path = None
            video.status = "in_progress"
    elif target.name == "video_bible" and vb_change_type == "no_op":
        pass
    elif target.name == "video_bible" and vb_change_type == "audio_direction_only":
        # Phase 3E Section 9: audio_direction-only edits preserve creative_direction, script, images,
        # and voiceover, while invalidating storyboard audio intentions, render, and subtitles so
        # stale plans are never silently treated as authoritative.
        for s in video.steps:
            if s.name in ("storyboard", "render", "subtitles", "subtitle") and s.status in ("done", "awaiting_approval", "running"):
                s.status = "stale"
            if s.name == "storyboard" and isinstance(s.output, dict):
                sb_out = dict(s.output)
                sb_meta = dict(sb_out.get("meta")) if isinstance(sb_out.get("meta"), dict) else {}
                sb_meta["audio_direction_stale"] = True
                sb_out["meta"] = sb_meta
                s.output = sb_out
        video.status = "in_progress"
    else:
        for s in video.steps:
            if s.position > target.position and (
                target.name == "creative" or s.status in ("done", "awaiting_approval", "running")
            ):
                s.status = "stale"

        if target.name in ("subtitles", "subtitle"):
            target.status = "stale"
        else:
            video.output_path = None

        video.status = "in_progress"

    db.commit()
    db.refresh(target)
    return target


def rollback_step(db: Session, video: Video, step_name: str, target_version: int) -> VideoStep:
    """Roll back a step's output to a previously recorded revision version."""
    if step_name in LEGACY_CREATIVE_STEPS:
        raise PipelineError(
            "Legacy Creative Direction and Script cannot be rolled back independently; "
            "their persisted paired outputs are retained unchanged."
        )
    _validate_images_ready_for_downstream(video, step_name, action="roll back")

    target = next((s for s in video.steps if s.name == step_name), None)
    if not target:
        raise PipelineError(f"Step '{step_name}' not found")

    # Transactional publication locking
    from .db import acquire_video_publication_lock
    video = acquire_video_publication_lock(db, video.id)
    if video is None:
        raise PipelineError("Video not found")
    target = next((s for s in video.steps if s.name == step_name), None)
    if not target:
        raise PipelineError(f"Step '{step_name}' not found")

    revision = next((r for r in target.revisions if r.version == target_version), None)
    if not revision:
        raise PipelineError(f"Revision version {target_version} not found for step '{step_name}'")

    restored_output = copy.deepcopy(revision.output) if isinstance(revision.output, dict) else revision.output
    if target.name == "creative":
        try:
            restored_output = validate_and_refresh_package(restored_output, video)
        except (ValueError, TypeError) as exc:
            raise PipelineError(f"Cannot roll back creative package: {exc}") from exc

    change_type: str = "non_motion"
    vb_change_type: str = "non_audio"
    if target.name == "video_bible":
        from .steps.video_bible import classify_video_bible_changes
        vb_change_type = classify_video_bible_changes(target.output, restored_output)
    elif target.name == "storyboard":
        from .steps.storyboard import classify_storyboard_changes

        if isinstance(restored_output, dict):
            restored_sb = (
                restored_output.get("storyboard")
                if isinstance(restored_output.get("storyboard"), dict)
                else restored_output
            )
            restored_plan_snapshot = (
                copy.deepcopy(restored_sb.get("resolved_audio_plan"))
                if isinstance(restored_sb, dict)
                else None
            )
            _reconcile_storyboard_audio_plan(
                old_output=restored_output,
                candidate_output=restored_output,
                video=video,
                force_refresh=False,
                reuse_source_plan=restored_plan_snapshot,
                is_rollback=True,
            )

        change_type = classify_storyboard_changes(target.output, restored_output)
        # Preserve server-authoritative audio_direction_stale if restored revision doesn't match current Video Bible
        if isinstance(restored_output, dict):
            from .audio.ai_planner import compute_audio_direction_hash
            vb_st = next((s for s in (video.steps or []) if s.name == "video_bible"), None)
            prev_meta = target.output.get("meta") if isinstance(target.output, dict) and isinstance(target.output.get("meta"), dict) else {}
            rest_meta = dict(restored_output.get("meta")) if isinstance(restored_output.get("meta"), dict) else {}
            curr_ad_hash = compute_audio_direction_hash(vb_st.output if (vb_st and isinstance(vb_st.output, dict)) else None)
            if prev_meta.get("audio_direction_stale") is True and rest_meta.get("audio_direction_hash") != curr_ad_hash:
                rest_meta["audio_direction_stale"] = True
                restored_output["meta"] = rest_meta

    active_jobs = db.scalars(
        select(PipelineJob).where(
            PipelineJob.video_id == video.id,
            PipelineJob.status.in_(["queued", "running"]),
        )
    ).all()

    if target.name == "storyboard" and change_type in ("motion_only", "audio_only", "motion_and_audio_only"):
        upstream_step_names = ("creative", "script", "storyboard", "images", "voiceover")
        upstream_running = [s for s in video.steps if s.name in upstream_step_names and s.status == "running"]
        upstream_jobs = [j for j in active_jobs if j.step_name in upstream_step_names]
        if upstream_running or upstream_jobs:
            kind_label = {
                "motion_only": "motion",
                "audio_only": "audio",
                "motion_and_audio_only": "motion and audio",
            }[change_type]
            raise PipelineError(f"Cannot roll back storyboard {kind_label} while upstream generation jobs are active")

        now = _now()
        for job in active_jobs:
            if job.step_name in ("render", "subtitles", "subtitle"):
                job.status = "cancelled"
                _mark_job_superseded(job)
                job.finished_at = now
                job.lease_token = None
                job.lease_expires_at = None
    elif target.name == "storyboard" and change_type == "no_op":
        pass
    else:
        if any(s.status == "running" for s in video.steps):
            raise PipelineError("A step is running; wait for it to finish")
        if active_jobs:
            raise PipelineError("Cannot roll back while background jobs are queued or executing")

    # 1. Snapshot current before rollback
    if target.output:
        record_revision(
            db=db,
            step=target,
            output=target.output,
            change_summary=f"Snapshot before rollback to version {target_version}",
            user_prompt=target.user_prompt,
        )

    # 2. Restore revision
    if target.name in ("subtitles", "subtitle") and isinstance(restored_output, dict):
        restored_output["captioned_video_path"] = None
        if isinstance(restored_output.get("subtitles"), dict):
            restored_output["subtitles"] = {
                **restored_output["subtitles"],
                "captioned_file": None,
                "captioned_video_path": None,
            }
        if isinstance(restored_output.get("meta"), dict):
            restored_output["meta"] = {
                **restored_output["meta"],
                "captioned_burned": False,
            }
        else:
            restored_output["meta"] = {"captioned_burned": False}

    target.output = restored_output
    target.user_prompt = revision.user_prompt
    if target.name == "creative":
        target.status = "awaiting_approval"

    # 3. Snapshot rollback action
    record_revision(
        db=db,
        step=target,
        output=target.output,
        change_summary=f"Rolled back to version {target_version}",
        user_prompt=target.user_prompt,
    )

    # 4. Invalidate downstream steps
    if target.name == "storyboard":
        if change_type == "no_op":
            pass
        elif change_type in ("motion_only", "audio_only", "motion_and_audio_only"):
            for s in video.steps:
                if s.name in ("render", "subtitles", "subtitle") and s.status in ("done", "awaiting_approval", "running"):
                    s.status = "stale"
            video.output_path = None
            video.status = "in_progress"

            subtitles_step = next((s for s in video.steps if s.name in ("subtitles", "subtitle")), None)
            if subtitles_step and isinstance(subtitles_step.output, dict):
                sub_out = dict(subtitles_step.output)
                sub_out["captioned_video_path"] = None
                if isinstance(sub_out.get("subtitles"), dict):
                    sub_inner_upd = {
                        **sub_out["subtitles"],
                        "captioned_file": None,
                        "captioned_video_path": None,
                    }
                    if change_type != "audio_only":
                        sub_inner_upd["visual_provenance"] = None
                    sub_out["subtitles"] = sub_inner_upd
                if isinstance(sub_out.get("meta"), dict):
                    sub_out["meta"] = {
                        **sub_out["meta"],
                        "captioned_burned": False,
                    }
                subtitles_step.output = sub_out
        else:
            for s in video.steps:
                if s.position > target.position and s.status in ("done", "awaiting_approval", "running"):
                    s.status = "stale"
            video.output_path = None
            video.status = "in_progress"
    elif target.name == "video_bible" and vb_change_type == "no_op":
        pass
    elif target.name == "video_bible" and vb_change_type == "audio_direction_only":
        for s in video.steps:
            if s.name in ("storyboard", "render", "subtitles", "subtitle") and s.status in ("done", "awaiting_approval", "running"):
                s.status = "stale"
            if s.name == "storyboard" and isinstance(s.output, dict):
                sb_out = dict(s.output)
                sb_meta = dict(sb_out.get("meta")) if isinstance(sb_out.get("meta"), dict) else {}
                sb_meta["audio_direction_stale"] = True
                sb_out["meta"] = sb_meta
                s.output = sb_out
        video.status = "in_progress"
    else:
        for s in video.steps:
            if s.position > target.position and (
                target.name == "creative" or s.status in ("done", "awaiting_approval", "running")
            ):
                s.status = "stale"

        if target.name in ("subtitles", "subtitle"):
            target.status = "stale"
        else:
            video.output_path = None

        video.status = "in_progress"

    db.commit()
    db.refresh(target)
    return target


def request_audio_regeneration(
    db: Session,
    video: Video,
    *,
    mode: str = "remix",
    audio_intentions: list[dict[str, Any]] | None = None,
    force_refresh: bool = False,
    change_summary: str | None = None,
) -> PipelineJob:
    """Validate eligibility, reconcile audio plan for mode A/B/C, and enqueue audio-only render job.

    Modes:
    - "remix": Re-mix existing storyboard audio intentions using existing valid resolved assets.
    - "re_resolve": Re-resolve existing storyboard audio intentions with fresh local asset selection.
    - "update_intentions": Update storyboard audio_intentions and resolve changed intentions
      (preserving unchanged selections unless force_refresh=True).

    Raises PipelineError (mapped to HTTP 409) if the video is not eligible for lossless audio-only
    remuxing — never silently triggers image generation, TTS, or full visual re-encoding.
    """
    from sqlalchemy.orm.attributes import flag_modified
    from .audio.planning import validate_audio_intentions
    from .audio.remux import compute_audio_plan_identity_hash
    from .db import acquire_video_publication_lock
    from .queue.engine import enqueue_step_job
    from .steps.render import check_video_audio_remux_eligibility

    if mode not in ("remix", "re_resolve", "update_intentions"):
        raise PipelineError(f"Unsupported audio regeneration mode '{mode}'.")
    if mode == "update_intentions" and audio_intentions is None:
        raise PipelineError("audio_intentions is required when mode='update_intentions'.")

    acquire_video_publication_lock(db, video.id)

    # Reject if any upstream generation step is running or queued
    active_jobs = db.scalars(
        select(PipelineJob).where(
            PipelineJob.video_id == video.id,
            PipelineJob.status.in_(["queued", "running"]),
        )
    ).all()
    if any(j.step_name in ("creative", "creative_direction", "video_bible", "script", "storyboard", "images", "voiceover") for j in active_jobs):
        raise PipelineError("Cannot regenerate audio while upstream generation jobs are active.")
    if any(j.step_name == "render" for j in active_jobs):
        raise PipelineError("A render/audio regeneration job is already queued or running for this video.")
    if any(s.status == "running" for s in (video.steps or [])):
        raise PipelineError("A pipeline step is currently running; wait for it to finish.")

    sb_step = next((s for s in (video.steps or []) if s.name == "storyboard"), None)
    render_step = next((s for s in (video.steps or []) if s.name == "render"), None)
    sub_step = next((s for s in (video.steps or []) if s.name in ("subtitles", "subtitle")), None)
    images_step = next((s for s in (video.steps or []) if s.name == "images"), None)
    vo_step = next((s for s in (video.steps or []) if s.name == "voiceover"), None)

    if not sb_step or not isinstance(sb_step.output, dict):
        raise PipelineError("Audio-only regeneration unavailable: storyboard output is missing.")
    sb_meta_check = sb_step.output.get("meta") if isinstance(sb_step.output.get("meta"), dict) else {}
    if sb_step.status == "stale" or sb_meta_check.get("audio_direction_stale") is True:
        raise PipelineError(
            "Audio-only regeneration unavailable: storyboard audio intentions are stale after a Video Bible "
            "audio_direction update. Regenerate AI audio intentions first."
        )
    if sb_step.status != "done":
        raise PipelineError(
            f"Audio-only regeneration unavailable: storyboard must be approved and done (status: {sb_step.status})."
        )
    if not images_step or images_step.status != "done" or not isinstance(images_step.output, dict):
        raise PipelineError("Audio-only regeneration unavailable: completed images step is required.")
    if not vo_step or vo_step.status != "done" or not isinstance(vo_step.output, dict):
        raise PipelineError("Audio-only regeneration unavailable: completed voiceover step is required.")
    if not render_step or not isinstance(render_step.output, dict):
        raise PipelineError("Audio-only regeneration unavailable: no existing render output to reuse.")

    # Verify visual stream reuse eligibility BEFORE mutating storyboard or enqueuing!
    prev_map = {
        "storyboard": sb_step.output,
        "images": images_step.output,
        "voiceover": vo_step.output,
    }
    elig = check_video_audio_remux_eligibility(
        video=video,
        prev=prev_map,
        previous_render_output=render_step.output,
        previous_subtitles_output=(sub_step.output if (sub_step and isinstance(sub_step.output, dict)) else None),
    )
    if not elig.eligible:
        raise PipelineError(f"Audio-only regeneration unavailable: {elig.reason}")

    # Reconcile storyboard audio plan for Modes A / B / C
    sb_candidate = copy.deepcopy(sb_step.output)
    sb_inner = sb_candidate.get("storyboard") if isinstance(sb_candidate.get("storyboard"), dict) else sb_candidate
    scenes = sb_inner.get("scenes") if isinstance(sb_inner, dict) else []
    script_data, _ = creative_components_from_steps(video.steps)
    script_narration = (script_data or {}).get("narration", "")

    if mode == "update_intentions":
        if not isinstance(audio_intentions, list):
            raise PipelineError("audio_intentions must be a list.")
        errs = validate_audio_intentions(audio_intentions, scenes=scenes or [], script_narration=script_narration)
        if errs:
            raise PipelineError("Invalid audio intention(s): " + "; ".join(errs))
        sb_inner["audio_intentions"] = audio_intentions

    eff_force_refresh = bool(force_refresh or mode == "re_resolve")
    if mode in ("re_resolve", "update_intentions") or eff_force_refresh:
        record_revision(
            db=db,
            step=sb_step,
            output=sb_step.output,
            change_summary=f"Snapshot before audio regeneration ({mode})",
            user_prompt=sb_step.user_prompt,
        )
        _reconcile_storyboard_audio_plan(
            old_output=sb_step.output,
            candidate_output=sb_candidate,
            video=video,
            force_refresh=eff_force_refresh,
        )
        sb_step.output = sb_candidate
        flag_modified(sb_step, "output")
        record_revision(
            db=db,
            step=sb_step,
            output=sb_step.output,
            change_summary=change_summary or f"Audio-only regeneration ({mode})",
            user_prompt=sb_step.user_prompt,
        )

    audio_plan_hash = compute_audio_plan_identity_hash(sb_step.output)

    # Stamp ephemeral audio-only regeneration request onto render_step.output (zero DB migrations!)
    render_out = copy.deepcopy(render_step.output)
    render_out["_pending_audio_regeneration"] = {
        "mode": mode,
        "strict_audio_only": True,
        "audio_plan_identity_hash": audio_plan_hash,
        "requested_at": _now().isoformat(),
    }
    render_step.output = render_out
    flag_modified(render_step, "output")

    # Cancel any queued subtitle jobs while keeping existing valid MP4 files untouched until promotion
    now = _now()
    for j in active_jobs:
        if j.step_name in ("subtitles", "subtitle"):
            j.status = "cancelled"
            _mark_job_superseded(j)
            j.finished_at = now
            j.lease_token = None
            j.lease_expires_at = None

    # Enqueue strictly through the existing PostgreSQL queue worker!
    return enqueue_step_job(db, video.id, "render", run_all=False)


def request_audio_plan_regeneration(
    db: Session,
    video: Video,
    *,
    prompt: str | None = None,
    force_refresh: bool = False,
    change_summary: str | None = None,
) -> PipelineJob:
    """Validate preconditions and enqueue a dedicated AI audio-only planning job on the storyboard step.

    Never regenerates or modifies script, scenes, visual beats, image prompts, generated images,
    motion plans, narration WAV, alignment, or subtitle styling, and never automatically remuxes
    the video upon completion.
    """
    from sqlalchemy.orm.attributes import flag_modified
    from .audio.ai_planner import (
        compute_audio_direction_hash,
        compute_storyboard_visual_context_hash,
    )
    from .db import acquire_video_publication_lock
    from .queue.engine import enqueue_step_job

    acquire_video_publication_lock(db, video.id)

    active_jobs = db.scalars(
        select(PipelineJob).where(
            PipelineJob.video_id == video.id,
            PipelineJob.status.in_(["queued", "running"]),
        )
    ).all()
    if any(
        j.step_name in ("creative", "creative_direction", "video_bible", "script", "storyboard", "images", "voiceover")
        for j in active_jobs
    ):
        raise PipelineError(
            "Cannot regenerate AI audio plan while upstream or storyboard jobs are queued or running."
        )
    if any(j.step_name == "render" and j.status == "running" for j in active_jobs):
        raise PipelineError(
            "Cannot regenerate AI audio plan while a render job is actively executing."
        )
    if any(s.status == "running" for s in (video.steps or [])):
        raise PipelineError("A pipeline step is currently running; wait for it to finish.")

    sb_step = next((s for s in (video.steps or []) if s.name == "storyboard"), None)
    vb_step = next((s for s in (video.steps or []) if s.name == "video_bible"), None)

    creative_source_step = next(
        (s for s in (video.steps or []) if s.name in ("creative", "script")), None
    )
    script_data, _ = creative_components_from_steps(video.steps)
    if not creative_source_step or creative_source_step.status != "done" or not script_data:
        raise PipelineError("AI audio planning unavailable: completed creative narration is required.")
    if vb_step is not None and vb_step.status not in ("done", "awaiting_approval"):
        raise PipelineError(
            f"AI audio planning unavailable: video_bible step is not ready (status: {vb_step.status})."
        )
    if not sb_step or not isinstance(sb_step.output, dict):
        raise PipelineError("AI audio planning unavailable: existing storyboard output is required.")
    sb_inner = (
        sb_step.output.get("storyboard")
        if isinstance(sb_step.output.get("storyboard"), dict)
        else sb_step.output
    )
    if not isinstance(sb_inner, dict) or not sb_inner.get("scenes"):
        raise PipelineError("AI audio planning unavailable: existing storyboard has no scenes.")

    expected_audio_dir_hash = compute_audio_direction_hash(
        vb_step.output if (vb_step and isinstance(vb_step.output, dict)) else None
    )
    expected_visual_ctx_hash = compute_storyboard_visual_context_hash(
        sb_step.output, {"script": script_data}
    )
    prev_meta = sb_step.output.get("meta") if isinstance(sb_step.output.get("meta"), dict) else {}

    sb_out = copy.deepcopy(sb_step.output)
    sb_out["_pending_audio_plan_regeneration"] = {
        "mode": "ai_audio_plan",
        "prompt": prompt,
        "force_refresh": bool(force_refresh),
        "change_summary": change_summary,
        "expected_audio_direction_hash": expected_audio_dir_hash,
        "expected_storyboard_visual_context_hash": expected_visual_ctx_hash,
        "previous_status": sb_step.status,
        "previous_audio_direction_stale": bool(prev_meta.get("audio_direction_stale") or sb_step.status == "stale"),
        "requested_at": _now().isoformat(),
    }
    sb_step.output = sb_out
    flag_modified(sb_step, "output")

    # Cancel any queued render/subtitles jobs while leaving existing MP4s untouched until user explicitly remuxes
    now = _now()
    for j in active_jobs:
        if j.step_name in ("render", "subtitles", "subtitle") and j.status == "queued":
            j.status = "cancelled"
            _mark_job_superseded(j)
            j.finished_at = now
            j.lease_token = None
            j.lease_expires_at = None

    return enqueue_step_job(
        db,
        video.id,
        "storyboard",
        run_all=False,
        allow_self_awaiting_approval=True,
    )



