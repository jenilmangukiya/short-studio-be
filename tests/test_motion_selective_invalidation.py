"""Tests for Phase 2E.1: Motion-Only Editing & Selective Invalidation.

Verifies:
1. Canonical change classification (no_op, motion_only, non_motion).
2. Strict validation of BeatMotionPlan during storyboard edits.
3. Selective downstream invalidation (preserving images and voiceover).
4. Safety against promoting stale/failed upstream steps.
5. Active job supersession and publishing fence protection against outdated workers.
6. Rollback behavior with selective invalidation.
"""

from __future__ import annotations

import copy
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db import Base
from app.models import Channel, PipelineJob, User, Video, VideoStep
from app.pipeline import (
    LEGACY_EIGHT_STEPS,
    PipelineError,
    init_steps,
    record_revision,
    rollback_step,
    update_step_content,
)
from app.queue.engine import complete_job
from app.schemas import BeatMotionPlan
from app.steps.storyboard import (
    classify_storyboard_changes,
    validate_storyboard_narrative_and_beats,
)


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def _sample_storyboard_output() -> dict[str, Any]:
    return {
        "storyboard": {
            "scenes": [
                {
                    "id": "scene_1",
                    "scene_id": "1",
                    "order": 1,
                    "narration": "In the middle of the Atlantic, a ship sails on silent waters.",
                    "visual_beats": [
                        {
                            "id": "beat_1_1",
                            "scene_id": "1",
                            "order": 1,
                            "narration_text": "In the middle of the Atlantic, a ship sails on silent waters.",
                            "start_time": 0.0,
                            "end_time": 3.0,
                            "duration_seconds": 3.0,
                            "visual_description": "A merchant brigantine sailing on calm Atlantic waters under cloudy skies.",
                            "image_prompt": "A merchant brigantine sailing on calm Atlantic waters under cloudy skies.",
                            "visual_intent": "establishing",
                            "visual_purpose": "Establish setting and isolation",
                            "shot_type": "wide",
                            "camera_angle": "eye-level",
                            "focal_point": "merchant ship",
                            "visual_technique": "cinematic_illustration",
                            "image_strategy": "new_image",
                            "source_image_id": None,
                            "final_prompt": "Cinematic illustration of merchant brigantine, wide shot, overcast sky",
                            "motion": {
                                "movement": "push_in",
                                "intensity": "subtle",
                                "focal_x": 0.5,
                                "focal_y": 0.42,
                                "motion_scale": 1.0,
                            },
                        }
                    ],
                },
                {
                    "id": "scene_2",
                    "scene_id": "2",
                    "order": 2,
                    "narration": "No crew stands at the helm. Everything is intact.",
                    "visual_beats": [
                        {
                            "id": "beat_2_1",
                            "scene_id": "2",
                            "order": 1,
                            "narration_text": "No crew stands at the helm.",
                            "start_time": 3.0,
                            "end_time": 5.0,
                            "duration_seconds": 2.0,
                            "visual_description": "The wooden helm of the ship unattended and spinning slowly in the breeze.",
                            "image_prompt": "The wooden helm of the ship unattended and spinning slowly in the breeze.",
                            "visual_intent": "detail_focus",
                            "visual_purpose": "Show abandonment",
                            "shot_type": "medium",
                            "camera_angle": "eye-level",
                            "focal_point": "wooden wheel",
                            "visual_technique": "cinematic_illustration",
                            "image_strategy": "new_image",
                            "source_image_id": None,
                            "final_prompt": "Wooden helm spinning slowly, deserted ship deck, misty afternoon",
                            "motion": {
                                "movement": "drift",
                                "intensity": "subtle",
                                "focal_x": 0.5,
                                "focal_y": 0.42,
                                "motion_scale": 1.0,
                            },
                        },
                        {
                            "id": "beat_2_2",
                            "scene_id": "2",
                            "order": 2,
                            "narration_text": "Everything is intact.",
                            "start_time": 5.0,
                            "end_time": 7.0,
                            "duration_seconds": 2.0,
                            "visual_description": "Ship cargo hold with barrels undisturbed and intact.",
                            "image_prompt": "Ship cargo hold with barrels undisturbed and intact.",
                            "visual_intent": "environmental_context",
                            "visual_purpose": "Emphasize mystery of untouched cargo",
                            "shot_type": "medium",
                            "camera_angle": "low-angle",
                            "focal_point": "cargo barrels",
                            "visual_technique": "cinematic_illustration",
                            "image_strategy": "new_image",
                            "source_image_id": None,
                            "final_prompt": "Cargo barrels stacked neatly in dimly lit wooden hold",
                            "motion": {
                                "movement": "pan_right",
                                "intensity": "moderate",
                                "focal_x": 0.5,
                                "focal_y": 0.42,
                                "motion_scale": 1.0,
                            },
                        },
                    ],
                },
            ],
            "total_visual_beats": 3,
            "visual_style_id": "oil-painting",
            "visual_style_snapshot": {"id": "oil-painting", "name": "Oil Painting"},
        },
        "meta": {"task": "storyboard"},
        "warnings": [],
    }


def _create_video_with_pipeline(session: Session) -> Video:
    user = User(email=f"user_{uuid.uuid4().hex[:8]}@example.com", password_hash="hash")
    session.add(user)
    session.flush()

    channel = Channel(
        user_id=user.id,
        name="Test Studio",
        settings={"require_approval": False},
    )
    session.add(channel)
    session.flush()

    video = Video(
        channel_id=channel.id,
        topic="Mary Celeste Mystery",
        description="The mystery of the deserted ship",
    )
    session.add(video)
    session.flush()

    init_steps(session, video, steps=LEGACY_EIGHT_STEPS)

    # Populate upstream script step
    script_step = next(s for s in video.steps if s.name == "script")
    script_step.status = "done"
    script_step.output = {
        "script": {
            "narration": "In the middle of the Atlantic, a ship sails on silent waters. No crew stands at the helm. Everything is intact."
        }
    }

    # Populate storyboard step
    sb_step = next(s for s in video.steps if s.name == "storyboard")
    sb_step.status = "done"
    sb_step.output = _sample_storyboard_output()

    # Populate downstream images step
    img_step = next(s for s in video.steps if s.name == "images")
    img_step.status = "done"
    img_step.output = {
        "images": [
            {"image_id": "beat_1_1", "path": "/data/images/beat_1_1.png", "prompt_hash": "hash1"},
            {"image_id": "beat_2_1", "path": "/data/images/beat_2_1.png", "prompt_hash": "hash2"},
            {"image_id": "beat_2_2", "path": "/data/images/beat_2_2.png", "prompt_hash": "hash3"},
        ]
    }

    # Populate downstream voiceover step
    vo_step = next(s for s in video.steps if s.name == "voiceover")
    vo_step.status = "done"
    vo_step.output = {
        "audio_path": "/data/audio/voiceover.wav",
        "alignment": {"words": []},
    }

    # Populate downstream render step
    rnd_step = next(s for s in video.steps if s.name == "render")
    rnd_step.status = "done"
    rnd_step.output = {"video_path": "/data/renders/final_video.mp4"}

    # Populate downstream subtitles step
    sub_step = next(s for s in video.steps if s.name == "subtitles")
    sub_step.status = "done"
    sub_step.output = {
        "captioned_video_path": "/data/renders/captioned_video.mp4",
        "subtitles": {"captioned_file": "captioned_video.mp4"},
    }

    video.output_path = "/data/renders/captioned_video.mp4"
    video.status = "completed"
    session.commit()
    return video


# ==============================================================================
# 1. Change Classification Unit Tests
# ==============================================================================

def test_classify_storyboard_changes_no_op():
    old_output = _sample_storyboard_output()
    new_output = copy.deepcopy(old_output)
    assert classify_storyboard_changes(old_output, new_output) == "no_op"


def test_classify_storyboard_changes_motion_only_movement():
    old_output = _sample_storyboard_output()
    new_output = copy.deepcopy(old_output)
    # Change movement of first beat
    new_output["storyboard"]["scenes"][0]["visual_beats"][0]["motion"]["movement"] = "pan_left"
    assert classify_storyboard_changes(old_output, new_output) == "motion_only"


def test_classify_storyboard_changes_motion_only_intensity():
    old_output = _sample_storyboard_output()
    new_output = copy.deepcopy(old_output)
    # Change intensity
    new_output["storyboard"]["scenes"][0]["visual_beats"][0]["motion"]["intensity"] = "dramatic"
    assert classify_storyboard_changes(old_output, new_output) == "motion_only"


def test_classify_storyboard_changes_motion_only_focal_coords():
    old_output = _sample_storyboard_output()
    new_output = copy.deepcopy(old_output)
    # Change focal coordinates
    new_output["storyboard"]["scenes"][1]["visual_beats"][0]["motion"]["focal_x"] = 0.75
    new_output["storyboard"]["scenes"][1]["visual_beats"][0]["motion"]["focal_y"] = 0.35
    assert classify_storyboard_changes(old_output, new_output) == "motion_only"


def test_classify_storyboard_changes_motion_only_multiple_beats():
    old_output = _sample_storyboard_output()
    new_output = copy.deepcopy(old_output)
    new_output["storyboard"]["scenes"][0]["visual_beats"][0]["motion"]["movement"] = "pan_up"
    new_output["storyboard"]["scenes"][1]["visual_beats"][1]["motion"]["movement"] = "static"
    assert classify_storyboard_changes(old_output, new_output) == "motion_only"


def test_classify_storyboard_changes_motion_only_omitted_final_prompt():
    """If client omits final_prompt but visual_description is unchanged, it remains motion_only."""
    old_output = _sample_storyboard_output()
    new_output = copy.deepcopy(old_output)
    new_output["storyboard"]["scenes"][0]["visual_beats"][0]["motion"]["movement"] = "pull_out"
    new_output["storyboard"]["scenes"][0]["visual_beats"][0]["final_prompt"] = None
    assert classify_storyboard_changes(old_output, new_output) == "motion_only"


def test_classify_storyboard_changes_non_motion_narration():
    old_output = _sample_storyboard_output()
    new_output = copy.deepcopy(old_output)
    new_output["storyboard"]["scenes"][0]["narration"] = "A ghost ship floats on silent seas."
    assert classify_storyboard_changes(old_output, new_output) == "non_motion"


def test_classify_storyboard_changes_non_motion_prompt():
    old_output = _sample_storyboard_output()
    new_output = copy.deepcopy(old_output)
    new_output["storyboard"]["scenes"][0]["visual_beats"][0]["visual_description"] = "A modern steel cargo ship."
    assert classify_storyboard_changes(old_output, new_output) == "non_motion"


def test_classify_storyboard_changes_non_motion_shot_type():
    old_output = _sample_storyboard_output()
    new_output = copy.deepcopy(old_output)
    new_output["storyboard"]["scenes"][0]["visual_beats"][0]["shot_type"] = "close-up"
    assert classify_storyboard_changes(old_output, new_output) == "non_motion"


def test_classify_storyboard_changes_non_motion_camera_angle():
    old_output = _sample_storyboard_output()
    new_output = copy.deepcopy(old_output)
    new_output["storyboard"]["scenes"][0]["visual_beats"][0]["camera_angle"] = "top-down"
    assert classify_storyboard_changes(old_output, new_output) == "non_motion"


def test_classify_storyboard_changes_non_motion_focal_point_text():
    old_output = _sample_storyboard_output()
    new_output = copy.deepcopy(old_output)
    new_output["storyboard"]["scenes"][0]["visual_beats"][0]["focal_point"] = "storm clouds"
    assert classify_storyboard_changes(old_output, new_output) == "non_motion"


def test_classify_storyboard_changes_non_motion_timing():
    old_output = _sample_storyboard_output()
    new_output = copy.deepcopy(old_output)
    new_output["storyboard"]["scenes"][0]["visual_beats"][0]["duration_seconds"] = 4.5
    assert classify_storyboard_changes(old_output, new_output) == "non_motion"


def test_classify_storyboard_changes_non_motion_structure_beat_count():
    old_output = _sample_storyboard_output()
    new_output = copy.deepcopy(old_output)
    # Remove a beat
    new_output["storyboard"]["scenes"][1]["visual_beats"].pop()
    assert classify_storyboard_changes(old_output, new_output) == "non_motion"


def test_classify_storyboard_changes_non_motion_visual_style():
    old_output = _sample_storyboard_output()
    new_output = copy.deepcopy(old_output)
    new_output["storyboard"]["visual_style_id"] = "anime-vibrant"
    assert classify_storyboard_changes(old_output, new_output) == "non_motion"


def test_classify_storyboard_changes_mixed_prompt_and_motion():
    old_output = _sample_storyboard_output()
    new_output = copy.deepcopy(old_output)
    new_output["storyboard"]["scenes"][0]["visual_beats"][0]["motion"]["movement"] = "pan_left"
    new_output["storyboard"]["scenes"][0]["visual_beats"][0]["visual_description"] = "Different description"
    assert classify_storyboard_changes(old_output, new_output) == "non_motion"


# ==============================================================================
# 2. Strict Validation of Motion Plans
# ==============================================================================

def test_validation_rejects_malformed_motion():
    old_output = _sample_storyboard_output()
    scenes = old_output["storyboard"]["scenes"]
    narration = "In the middle of the Atlantic, a ship sails on silent waters. No crew stands at the helm. Everything is intact."

    # Invalid movement name
    invalid_scenes = copy.deepcopy(scenes)
    invalid_scenes[0]["visual_beats"][0]["motion"] = {"movement": "barrel_roll", "intensity": "subtle"}
    with pytest.raises(PipelineError, match="invalid motion plan"):
        validate_storyboard_narrative_and_beats(invalid_scenes, narration)

    # Invalid intensity
    invalid_scenes2 = copy.deepcopy(scenes)
    invalid_scenes2[0]["visual_beats"][0]["motion"] = {"movement": "push_in", "intensity": "hyper"}
    with pytest.raises(PipelineError, match="invalid motion plan"):
        validate_storyboard_narrative_and_beats(invalid_scenes2, narration)

    # Out-of-bounds focal coordinate
    invalid_scenes3 = copy.deepcopy(scenes)
    invalid_scenes3[0]["visual_beats"][0]["motion"] = {"movement": "push_in", "intensity": "subtle", "focal_x": 1.5}
    with pytest.raises(PipelineError, match="invalid motion plan"):
        validate_storyboard_narrative_and_beats(invalid_scenes3, narration)


# ==============================================================================
# 3. Pipeline Inline Edit & Selective Invalidation Tests
# ==============================================================================

def test_inline_edit_motion_only_preserves_images_and_voiceover(db_session):
    video = _create_video_with_pipeline(db_session)
    sb_step = next(s for s in video.steps if s.name == "storyboard")
    img_step = next(s for s in video.steps if s.name == "images")
    vo_step = next(s for s in video.steps if s.name == "voiceover")
    rnd_step = next(s for s in video.steps if s.name == "render")
    sub_step = next(s for s in video.steps if s.name == "subtitles")

    # Snapshot images and voiceover outputs
    orig_img_output = copy.deepcopy(img_step.output)
    orig_vo_output = copy.deepcopy(vo_step.output)

    # Apply motion-only edit
    updated_output = copy.deepcopy(sb_step.output)
    updated_output["storyboard"]["scenes"][0]["visual_beats"][0]["motion"]["movement"] = "pan_left"
    updated_output["storyboard"]["scenes"][0]["visual_beats"][0]["motion"]["intensity"] = "dramatic"

    update_step_content(
        db=db_session,
        video=video,
        step_name="storyboard",
        updated_payload=updated_output,
        change_summary="Adjusted camera to dramatic pan_left on establishing shot",
    )

    db_session.refresh(video)
    db_session.refresh(img_step)
    db_session.refresh(vo_step)
    db_session.refresh(rnd_step)
    db_session.refresh(sub_step)

    # Images and Voiceover MUST remain done and untouched
    assert img_step.status == "done"
    assert img_step.output == orig_img_output
    assert vo_step.status == "done"
    assert vo_step.output == orig_vo_output

    # Render and Subtitles MUST be invalidated to stale
    assert rnd_step.status == "stale"
    assert sub_step.status == "stale"
    assert sub_step.output.get("captioned_video_path") is None

    # Video output path must be cleared and status in_progress
    assert video.output_path is None
    assert video.status == "in_progress"


def test_inline_edit_motion_only_does_not_promote_stale_images(db_session):
    """If Images was previously stale, a motion-only edit must NOT promote it to done."""
    video = _create_video_with_pipeline(db_session)
    img_step = next(s for s in video.steps if s.name == "images")
    img_step.status = "stale"
    db_session.commit()

    sb_step = next(s for s in video.steps if s.name == "storyboard")
    updated_output = copy.deepcopy(sb_step.output)
    updated_output["storyboard"]["scenes"][0]["visual_beats"][0]["motion"]["movement"] = "pan_down"

    update_step_content(
        db=db_session,
        video=video,
        step_name="storyboard",
        updated_payload=updated_output,
    )

    db_session.refresh(img_step)
    assert img_step.status == "stale"


def test_inline_edit_non_motion_invalidates_all_downstream(db_session):
    video = _create_video_with_pipeline(db_session)
    sb_step = next(s for s in video.steps if s.name == "storyboard")
    img_step = next(s for s in video.steps if s.name == "images")
    vo_step = next(s for s in video.steps if s.name == "voiceover")
    rnd_step = next(s for s in video.steps if s.name == "render")
    sub_step = next(s for s in video.steps if s.name == "subtitles")

    # Change visual description (non-motion)
    updated_output = copy.deepcopy(sb_step.output)
    updated_output["storyboard"]["scenes"][0]["visual_beats"][0]["visual_description"] = "A stormy sea with towering waves."

    update_step_content(
        db=db_session,
        video=video,
        step_name="storyboard",
        updated_payload=updated_output,
    )

    db_session.refresh(img_step)
    db_session.refresh(vo_step)
    db_session.refresh(rnd_step)
    db_session.refresh(sub_step)

    # All downstream steps must be stale
    assert img_step.status == "stale"
    assert vo_step.status == "stale"
    assert rnd_step.status == "stale"
    assert sub_step.status == "stale"


def test_inline_edit_no_op_preserves_everything(db_session):
    video = _create_video_with_pipeline(db_session)
    sb_step = next(s for s in video.steps if s.name == "storyboard")
    rnd_step = next(s for s in video.steps if s.name == "render")
    sub_step = next(s for s in video.steps if s.name == "subtitles")

    orig_output_path = video.output_path

    # Apply identical payload
    identical_output = copy.deepcopy(sb_step.output)
    update_step_content(
        db=db_session,
        video=video,
        step_name="storyboard",
        updated_payload=identical_output,
    )

    db_session.refresh(video)
    db_session.refresh(rnd_step)
    db_session.refresh(sub_step)

    assert rnd_step.status == "done"
    assert sub_step.status == "done"
    assert video.output_path == orig_output_path


# ==============================================================================
# 4. Active Job Supersession & Publishing Safety
# ==============================================================================

def test_inline_edit_motion_only_supersedes_active_render_jobs(db_session):
    video = _create_video_with_pipeline(db_session)
    now = datetime.now(timezone.utc)

    # Enqueue a render background job
    render_job = PipelineJob(
        video_id=video.id,
        step_name="render",
        status="running",
        lease_token=uuid.uuid4(),
        lease_expires_at=now,
        scheduled_at=now,
    )
    db_session.add(render_job)
    db_session.commit()

    sb_step = next(s for s in video.steps if s.name == "storyboard")
    updated_output = copy.deepcopy(sb_step.output)
    updated_output["storyboard"]["scenes"][0]["visual_beats"][0]["motion"]["movement"] = "pan_right"

    # Edit storyboard while render job is running
    update_step_content(
        db=db_session,
        video=video,
        step_name="storyboard",
        updated_payload=updated_output,
    )

    db_session.refresh(render_job)
    assert render_job.status == "cancelled"
    assert render_job.lease_token is None


def test_inline_edit_motion_only_rejects_if_upstream_job_running(db_session):
    video = _create_video_with_pipeline(db_session)
    now = datetime.now(timezone.utc)

    # An upstream images job is running
    images_job = PipelineJob(
        video_id=video.id,
        step_name="images",
        status="running",
        lease_token=uuid.uuid4(),
        scheduled_at=now,
    )
    db_session.add(images_job)
    db_session.commit()

    sb_step = next(s for s in video.steps if s.name == "storyboard")
    updated_output = copy.deepcopy(sb_step.output)
    updated_output["storyboard"]["scenes"][0]["visual_beats"][0]["motion"]["movement"] = "pan_right"

    with pytest.raises(PipelineError, match="upstream generation"):
        update_step_content(
            db=db_session,
            video=video,
            step_name="storyboard",
            updated_payload=updated_output,
        )


def test_concurrency_fencing_prevents_stale_render_worker_publishing(db_session):
    video = _create_video_with_pipeline(db_session)
    now = datetime.now(timezone.utc)
    lease = uuid.uuid4()

    rnd_step = next(s for s in video.steps if s.name == "render")
    rnd_step.status = "running"

    render_job = PipelineJob(
        video_id=video.id,
        step_name="render",
        status="running",
        lease_token=lease,
        scheduled_at=now,
    )
    db_session.add(render_job)
    db_session.commit()

    # Storyboard motion edit invalidates render step to stale
    sb_step = next(s for s in video.steps if s.name == "storyboard")
    updated_output = copy.deepcopy(sb_step.output)
    updated_output["storyboard"]["scenes"][0]["visual_beats"][0]["motion"]["movement"] = "pan_down"

    update_step_content(
        db=db_session,
        video=video,
        step_name="storyboard",
        updated_payload=updated_output,
    )

    db_session.refresh(rnd_step)
    assert rnd_step.status == "stale"

    # Outdated worker attempts to publish completed render output
    stale_output = {"video_path": "/data/renders/outdated_render.mp4"}
    published = complete_job(
        db=db_session,
        job_id=render_job.id,
        lease_token=lease,
        output=stale_output,
    )

    assert published is False
    db_session.refresh(render_job)
    assert render_job.status == "cancelled"
    # Ensure step output was NOT overwritten by outdated worker
    db_session.refresh(rnd_step)
    assert rnd_step.output.get("video_path") != "/data/renders/outdated_render.mp4"


# ==============================================================================
# 5. Rollback with Selective Invalidation
# ==============================================================================

def test_rollback_storyboard_motion_only_preserves_images_and_voiceover(db_session):
    video = _create_video_with_pipeline(db_session)
    sb_step = next(s for s in video.steps if s.name == "storyboard")
    img_step = next(s for s in video.steps if s.name == "images")
    rnd_step = next(s for s in video.steps if s.name == "render")

    # Initial revision snapshot
    record_revision(
        db=db_session,
        step=sb_step,
        output=sb_step.output,
        change_summary="Version 1",
    )

    # Edit motion to version 2
    v2_output = copy.deepcopy(sb_step.output)
    v2_output["storyboard"]["scenes"][0]["visual_beats"][0]["motion"]["movement"] = "drift"
    update_step_content(
        db=db_session,
        video=video,
        step_name="storyboard",
        updated_payload=v2_output,
        change_summary="Version 2: drift",
    )

    # Restore render to done (simulating successful re-render of version 2)
    rnd_step.status = "done"
    db_session.commit()

    # Now roll back to version 1 (which only differs by motion: push_in vs drift)
    rollback_step(
        db=db_session,
        video=video,
        step_name="storyboard",
        target_version=1,
    )

    db_session.refresh(img_step)
    db_session.refresh(rnd_step)

    # Images must stay done
    assert img_step.status == "done"
    # Render must be invalidated to stale
    assert rnd_step.status == "stale"
    assert video.output_path is None


# ==============================================================================
# 6. Additional Strict Non-Motion & Concurrency Verification Tests
# ==============================================================================

def test_classify_storyboard_changes_non_motion_beat_id():
    old_output = _sample_storyboard_output()
    new_output = copy.deepcopy(old_output)
    new_output["storyboard"]["scenes"][0]["visual_beats"][0]["id"] = "beat_different_id"
    assert classify_storyboard_changes(old_output, new_output) == "non_motion"


def test_classify_storyboard_changes_non_motion_beat_order():
    old_output = _sample_storyboard_output()
    new_output = copy.deepcopy(old_output)
    new_output["storyboard"]["scenes"][1]["visual_beats"][0]["order"] = 2
    new_output["storyboard"]["scenes"][1]["visual_beats"][1]["order"] = 1
    assert classify_storyboard_changes(old_output, new_output) == "non_motion"


def test_classify_storyboard_changes_non_motion_image_strategy():
    old_output = _sample_storyboard_output()
    new_output = copy.deepcopy(old_output)
    new_output["storyboard"]["scenes"][0]["visual_beats"][0]["image_strategy"] = "reuse_scene_image"
    assert classify_storyboard_changes(old_output, new_output) == "non_motion"


def test_classify_storyboard_changes_non_motion_source_image_id():
    old_output = _sample_storyboard_output()
    new_output = copy.deepcopy(old_output)
    new_output["storyboard"]["scenes"][0]["visual_beats"][0]["source_image_id"] = "custom_image_asset_123"
    assert classify_storyboard_changes(old_output, new_output) == "non_motion"


def test_classify_storyboard_changes_non_motion_entity_bindings():
    old_output = _sample_storyboard_output()
    new_output = copy.deepcopy(old_output)
    new_output["storyboard"]["scenes"][0]["visual_beats"][0]["entity_bindings"] = {
        "character_id": "char_captain",
        "environment_id": "env_ocean",
    }
    assert classify_storyboard_changes(old_output, new_output) == "non_motion"


def test_classify_storyboard_changes_non_motion_character_state():
    old_output = _sample_storyboard_output()
    new_output = copy.deepcopy(old_output)
    new_output["storyboard"]["scenes"][0]["visual_beats"][0]["character_state"] = {
        "pose_description": "standing at the rail looking out to sea",
    }
    assert classify_storyboard_changes(old_output, new_output) == "non_motion"


def test_classify_storyboard_changes_non_motion_environment_override():
    old_output = _sample_storyboard_output()
    new_output = copy.deepcopy(old_output)
    new_output["storyboard"]["scenes"][0]["visual_beats"][0]["environment_state_override"] = "stormy night with lightning"
    assert classify_storyboard_changes(old_output, new_output) == "non_motion"


def test_classify_storyboard_changes_non_motion_final_prompt_when_explicitly_changed():
    old_output = _sample_storyboard_output()
    new_output = copy.deepcopy(old_output)
    # Even if visual_description is untouched, an explicit different final_prompt must trigger non_motion
    new_output["storyboard"]["scenes"][0]["visual_beats"][0]["final_prompt"] = "Completely different composed prompt"
    assert classify_storyboard_changes(old_output, new_output) == "non_motion"


def test_classify_storyboard_changes_focal_coords_omitted_vs_none_is_no_op():
    old_output = _sample_storyboard_output()
    # old has explicit focal_x: 0.5, focal_y: 0.42
    # Create comparison where focal_x and focal_y are None vs omitted
    new_output1 = copy.deepcopy(old_output)
    new_output1["storyboard"]["scenes"][0]["visual_beats"][0]["motion"] = {
        "movement": "push_in",
        "intensity": "subtle",
        "focal_x": None,
        "focal_y": None,
    }
    new_output2 = copy.deepcopy(old_output)
    new_output2["storyboard"]["scenes"][0]["visual_beats"][0]["motion"] = {
        "movement": "push_in",
        "intensity": "subtle",
    }
    # Comparing null focal coords to omitted focal coords must be no_op (both normalize to identical dicts)
    assert classify_storyboard_changes(new_output1, new_output2) == "no_op"


def test_normalize_scene_visual_beats_rejects_missing_motion():
    from app.steps.storyboard import normalize_scene_visual_beats

    raw_beats_without_motion = [
        {
            "id": "beat_1",
            "order": 1,
            "visual_description": "A boat on water",
            "shot_type": "wide",
            "visual_intent": "establishing",
        }
    ]
    with pytest.raises(PipelineError, match="missing required 'motion' plan"):
        normalize_scene_visual_beats(raw_beats_without_motion, scene_index=1, require_motion=True)


def test_render_step_rejects_missing_motion(tmp_path, db_session):
    from app.animation.planner import resolve_beat_motion_plan

    # resolve_beat_motion_plan must fail closed with ValueError when motion is None
    with pytest.raises(ValueError, match="motion plan is required"):
        resolve_beat_motion_plan(motion=None)


def test_build_ffmpeg_zoompan_filter_rejects_none_plan():
    from app.animation.renderer import build_ffmpeg_zoompan_filter

    # build_ffmpeg_zoompan_filter must fail closed with ValueError when plan is None
    with pytest.raises(ValueError, match="AnimationPlan is required"):
        build_ffmpeg_zoompan_filter(plan=None, scene_dur=2.5)


def test_inline_edit_rejects_missing_motion_on_beat(db_session):
    video = _create_video_with_pipeline(db_session)
    sb_step = next(s for s in video.steps if s.name == "storyboard")

    # Strip motion from first beat
    bad_output = copy.deepcopy(sb_step.output)
    del bad_output["storyboard"]["scenes"][0]["visual_beats"][0]["motion"]

    with pytest.raises(PipelineError, match="missing required 'motion' plan"):
        update_step_content(
            db=db_session,
            video=video,
            step_name="storyboard",
            updated_payload=bad_output,
        )


def test_concurrency_fencing_worker_a_worker_b_replacement_scenario(db_session):
    """Scenario:
    1. Render worker A starts (claims job A with lease token A).
    2. A motion-only edit supersedes worker A.
    3. Replacement render worker B starts (claims job B with lease token B).
    4. Worker A finishes while worker B is running or completed.
    5. Worker A must NOT overwrite authoritative outputs or published files.
    """
    video = _create_video_with_pipeline(db_session)
    now = datetime.now(timezone.utc)
    lease_a = uuid.uuid4()
    lease_b = uuid.uuid4()

    rnd_step = next(s for s in video.steps if s.name == "render")
    rnd_step.status = "running"

    # 1. Worker A starts with job A
    job_a = PipelineJob(
        video_id=video.id,
        step_name="render",
        status="running",
        lease_token=lease_a,
        lease_expires_at=now + timedelta(minutes=5),
        scheduled_at=now,
    )
    db_session.add(job_a)
    db_session.commit()

    # 2. Motion-only edit supersedes worker A
    sb_step = next(s for s in video.steps if s.name == "storyboard")
    v2_output = copy.deepcopy(sb_step.output)
    v2_output["storyboard"]["scenes"][0]["visual_beats"][0]["motion"]["movement"] = "pan_left"

    update_step_content(
        db=db_session,
        video=video,
        step_name="storyboard",
        updated_payload=v2_output,
        change_summary="Motion edit during active render",
    )

    db_session.refresh(job_a)
    db_session.refresh(rnd_step)
    assert job_a.status == "cancelled"
    assert job_a.lease_token is None
    assert rnd_step.status == "stale"

    # 3. Replacement worker B starts with job B
    rnd_step.status = "running"
    job_b = PipelineJob(
        video_id=video.id,
        step_name="render",
        status="running",
        lease_token=lease_b,
        lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        scheduled_at=datetime.now(timezone.utc),
    )
    db_session.add(job_b)
    db_session.commit()

    # 4. Outdated Worker A attempts to finish with lease token A
    worker_a_output = {"video_path": "/data/renders/worker_a_outdated.mp4"}
    published_a = complete_job(
        db=db_session,
        job_id=job_a.id,
        lease_token=lease_a,
        output=worker_a_output,
    )
    assert published_a is False
    db_session.refresh(rnd_step)
    assert rnd_step.output.get("video_path") != "/data/renders/worker_a_outdated.mp4"

    # 5. Worker B finishes successfully with lease token B
    worker_b_output = {"video_path": "/data/renders/worker_b_authoritative.mp4"}
    published_b = complete_job(
        db=db_session,
        job_id=job_b.id,
        lease_token=lease_b,
        output=worker_b_output,
    )
    assert published_b is True
    db_session.refresh(rnd_step)
    assert rnd_step.output.get("video_path") == "/data/renders/worker_b_authoritative.mp4"
    assert rnd_step.status in ("done", "awaiting_approval")

