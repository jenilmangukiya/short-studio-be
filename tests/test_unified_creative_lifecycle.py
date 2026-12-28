"""Synthetic in-memory lifecycle tests for unified creative pipeline integration."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db import Base
from app.models import Channel, PipelineJob, User, Video
from app.pipeline import (
    HANDLERS,
    LEGACY_STEPS,
    PipelineError,
    STEPS,
    approve_step,
    claim_next_step,
    init_steps,
    record_revision,
    rerun_step,
    rollback_step,
    update_step_content,
)
from app.queue.engine import (
    JobConflictError,
    claim_next_job,
    complete_job,
    enqueue_step_job,
)
from app.schemas import CreativeDirectionOutput, ProtagonistConfig
from app.steps.creative import project_pipeline_outputs
from app.steps.duration import resolve_video_target_duration
from app.steps.script import ScriptOutput, estimate_spoken_duration_seconds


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


def _create_video(
    db: Session, *, duration_mode: str = "auto", target: int | None = None,
    approval=True, steps: list[str] | None = None,
):
    user = User(email=f"creative-{uuid.uuid4().hex}@example.test", password_hash="test")
    db.add(user)
    db.flush()
    channel = Channel(
        user_id=user.id,
        name="Synthetic Channel",
        settings={"require_approval": approval, "strict_approval": approval, "voice_speed": 1.0},
    )
    db.add(channel)
    db.flush()
    video = Video(
        channel_id=channel.id,
        topic="A synthetic story about a silver door",
        description="A fictional town discovers a strange door.",
        duration_mode=duration_mode,
        target_duration=target,
    )
    db.add(video)
    db.flush()
    init_steps(db, video, steps=steps)
    return video


def _script(word_count: int = 160, hook: str = "At noon, the silver door opened.") -> dict:
    remainder = max(0, word_count - len(hook.split()))
    narration = hook + " " + " ".join(f"detail{n}" for n in range(remainder))
    return ScriptOutput(
        title="The Silver Door",
        hook=hook,
        narration=narration,
        claims_to_verify=[],
    ).model_dump()


def _package(*, word_count: int = 160, description: str = "A curious resident follows the clue.") -> dict:
    script = _script(word_count)
    estimate = estimate_spoken_duration_seconds(script["narration"])
    resolved = min(180, max(30, round(estimate)))
    direction = CreativeDirectionOutput(
        format_archetype="mystery_investigation",
        storytelling_angle=description,
        central_thesis="A small clue changes what the resident believes.",
        tone="curious",
        protagonist_config=ProtagonistConfig(
            human_presence="single", archetype_summary="A curious resident following the clue."
        ),
        creative_constraints=["Keep the production guidance consistent with the narration."],
        recommended_duration_seconds=resolved,
        resolved_target_duration=resolved,
        duration_rationale="Synthetic fixture duration.",
    ).model_dump()
    return {
        "script": script,
        "creative_direction": direction,
        "warnings": [],
        "meta": {
            "provider": "mock",
            "model": "synthetic-fixture",
            "attempts": 1,
            "duration_mode": "auto",
            "estimated_duration_seconds": estimate,
            "resolved_duration_seconds": resolved,
        },
    }


def _mark_downstream_done(video, from_position=1):
    for step in video.steps[from_position:]:
        step.status = "done"
        step.output = {step.name: {"fixture": True}}


def test_new_videos_have_seven_steps_and_legacy_rows_are_not_rewritten(db_session):
    video = _create_video(db_session)
    assert [step.name for step in video.steps] == STEPS
    assert len(STEPS) == 7
    assert STEPS[0] == "creative"

    legacy = _create_video(db_session, steps=["creative_direction", "script", *STEPS[1:]])
    old_names = [step.name for step in legacy.steps]
    assert old_names[0:2] == ["creative_direction", "script"]
    assert len(old_names) == 8
    assert LEGACY_STEPS[0] == "script"


def test_one_creative_job_persists_one_package_revision_and_approval(db_session):
    video = _create_video(db_session, duration_mode="manual", target=60)
    package = _package()
    package["creative_direction"]["resolved_target_duration"] = 60
    step = video.steps[0]
    assert step.name == "creative"

    job = enqueue_step_job(db_session, video.id, "creative")
    with pytest.raises(JobConflictError):
        enqueue_step_job(db_session, video.id, "creative")

    claimed = claim_next_job(db_session, worker_id="creative-test-worker")
    assert claimed is not None
    claimed_job, lease = claimed
    assert claimed_job.id == job.id
    assert complete_job(db_session, job.id, lease, package)

    db_session.refresh(step)
    assert step.status == "awaiting_approval"
    assert step.output == package
    assert step.revisions_count == 1
    assert not any(s.name in ("creative_direction", "script") for s in video.steps)

    approve_step(db_session, video, "creative")
    assert step.status == "done"


def test_creative_is_registered_and_run_all_queues_video_bible_after_package(db_session):
    video = _create_video(db_session, approval=False)
    assert "creative" in HANDLERS
    package = _package()
    job = enqueue_step_job(db_session, video.id, "creative", run_all=True)
    claimed = claim_next_job(db_session, worker_id="creative-run-all-worker")
    assert claimed is not None
    _, lease = claimed
    assert complete_job(db_session, job.id, lease, package)

    next_job = db_session.query(PipelineJob).filter_by(video_id=video.id, step_name="video_bible").one()
    assert next_job.status == "queued"
    assert next_job.run_all is True
    assert video.steps[0].status == "done"
    assert video.steps[1].status == "running"


def test_creative_rerun_and_rollback_are_atomic_and_stale_every_downstream_step(db_session):
    video = _create_video(db_session, duration_mode="manual", target=60)
    original = _package(description="Original concept: the resident follows the light.")
    original["creative_direction"]["resolved_target_duration"] = 60
    creative = video.steps[0]
    creative.output = original
    creative.status = "done"
    _mark_downstream_done(video)
    record_revision(db_session, creative, original, change_summary="Initial synthetic package")
    video.output_path = "/preserved/final.mp4"
    db_session.commit()

    rerun_step(db_session, video, "creative", prompt="Make the discovery more personal.")
    assert creative.status == "pending"
    assert creative.user_prompt == "Make the discovery more personal."
    assert all(step.status == "stale" for step in video.steps[1:])
    assert video.output_path is None
    assert creative.revisions_count == 2  # Existing revision plus pre-rerun snapshot.

    # A newly completed package gets one revision and one approval state.
    revised = _package(description="Revised concept: the resident recognizes a family clue.")
    revised["creative_direction"]["resolved_target_duration"] = 60
    creative.output = revised
    creative.status = "awaiting_approval"
    record_revision(db_session, creative, revised, change_summary="Synthetic unified rerun")
    db_session.commit()
    assert creative.revisions_count == 3

    rollback_step(db_session, video, "creative", target_version=1)
    assert creative.output["creative_direction"]["storytelling_angle"] == original[
        "creative_direction"
    ]["storytelling_angle"]
    assert creative.output["script"]["narration"] == original["script"]["narration"]
    assert creative.status == "awaiting_approval"
    assert all(step.status == "stale" for step in video.steps[1:])


def test_package_edit_requires_both_parts_recomputes_auto_duration_and_stales_outputs(db_session):
    video = _create_video(db_session)
    creative = video.steps[0]
    old = _package(word_count=130)
    creative.output = old
    creative.status = "done"
    _mark_downstream_done(video)
    video.steps[1].status = "failed"
    video.steps[2].status = "pending"
    db_session.commit()

    with pytest.raises(PipelineError, match="include both 'script' and 'creative_direction'"):
        update_step_content(db_session, video, "creative", {"script": {"narration": "changed"}})

    new_script = _script(word_count=185)
    edited = update_step_content(
        db_session,
        video,
        "creative",
        {
            "script": new_script,
            "creative_direction": {
                "storytelling_angle": "The resident follows a clue that changes the town.",
                "central_thesis": "A discovery changes the resident's understanding.",
            },
            "warnings": ["forged warning"],
            "meta": {"provider": "forged"},
        },
        change_summary="Synthetic package edit",
    )
    assert edited.status == "awaiting_approval"
    assert edited.output["script"]["narration"] == new_script["narration"]
    assert edited.output["creative_direction"]["resolved_target_duration"] == round(
        edited.output["meta"]["estimated_duration_seconds"]
    )
    assert edited.output["meta"]["estimated_duration_seconds"] != old["meta"][
        "estimated_duration_seconds"
    ]
    assert edited.output["meta"]["content_edited"] is True
    assert edited.output["meta"]["provider"] == "mock"
    assert "forged warning" not in edited.output["warnings"]
    assert all(step.status == "stale" for step in video.steps[1:])
    assert edited.revisions_count == 2


def test_over_180_second_auto_package_can_be_approved_and_pipeline_can_advance(db_session):
    video = _create_video(db_session)
    video.steps[0].output = _package()
    video.steps[0].status = "done"
    db_session.commit()
    package = _package(word_count=500)
    creative = update_step_content(
        db_session, video, "creative", package, change_summary="Keep complete longer story"
    )

    assert creative.status == "awaiting_approval"
    assert creative.output["script"]["narration"] == package["script"]["narration"]
    assert creative.output["meta"]["estimated_duration_seconds"] > 180
    assert any("recommended 180-second limit" in warning for warning in creative.output["warnings"])

    approve_step(db_session, video, "creative")
    next_step = next(step for step in video.steps if step.status != "done")
    assert next_step.name == "video_bible"

    claimed = claim_next_step(db_session, video.id)
    assert claimed.name == "video_bible"


def test_edit_rejects_out_of_range_auto_narration_and_hook_mismatch(db_session):
    video = _create_video(db_session)
    creative = video.steps[0]
    creative.output = _package()
    creative.status = "done"
    db_session.commit()

    with pytest.raises(PipelineError, match="non-empty Script and Creative Direction"):
        update_step_content(
            db_session,
            video,
            "creative",
            {"script": _script(), "creative_direction": {}},
        )

    with pytest.raises(PipelineError, match="below the supported 30-second minimum"):
        update_step_content(
            db_session,
            video,
            "creative",
            {"script": _script(word_count=20), "creative_direction": {"tone": "curious"}},
        )
    with pytest.raises(PipelineError, match="begin with the complete hook"):
        update_step_content(
            db_session,
            video,
            "creative",
            {
                "script": {**_script(), "narration": "A different opening."},
                "creative_direction": {"storytelling_angle": "A different opening."},
            },
        )


def test_stale_creative_job_cannot_publish_and_output_projection_preserves_narration(db_session):
    video = _create_video(db_session, duration_mode="manual", target=60)
    step = video.steps[0]
    old_package = _package()
    step.output = old_package
    job = enqueue_step_job(db_session, video.id, "creative")
    claimed = claim_next_job(db_session, worker_id="stale-creative-worker")
    assert claimed is not None
    _, lease = claimed
    step.status = "stale"
    db_session.commit()

    new_package = _package(description="Should never replace the preserved package.")
    assert complete_job(db_session, job.id, lease, new_package) is False
    db_session.refresh(step)
    assert step.output["script"]["narration"] == old_package["script"]["narration"]
    assert db_session.get(PipelineJob, job.id).status == "cancelled"

    projected = project_pipeline_outputs({"creative": old_package})
    assert projected["script"]["script"]["narration"] == old_package["script"]["narration"]
    assert projected["creative_direction"]["creative_direction"]["storytelling_angle"] == old_package[
        "creative_direction"
    ]["storytelling_angle"]
    assert resolve_video_target_duration(video, old_package) == 60
