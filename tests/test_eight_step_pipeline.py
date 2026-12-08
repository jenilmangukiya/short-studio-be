"""Pipeline state machine tests for unified creative and legacy workflow compatibility."""
import uuid
from contextlib import contextmanager
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.db import Base
from app.models import Channel, User, Video, VideoStep
from app.pipeline import (
    LEGACY_STEPS,
    STEPS,
    PipelineError,
    approve_step,
    claim_next_step,
    execute,
    init_steps,
    rerun_step,
)
from app.schemas import (
    CreativeDirectionOutput,
    EntityCatalog,
    StoryboardBeat,
    VideoBibleOutput,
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


def _create_test_video(session: Session, require_approval: bool = True, steps: list[str] | None = None) -> Video:
    user = User(email=f"user_{uuid.uuid4().hex[:8]}@example.com", password_hash="hash")
    session.add(user)
    session.flush()

    channel = Channel(
        user_id=user.id,
        name=f"Channel {uuid.uuid4().hex[:6]}",
        settings={"require_approval": require_approval},
    )
    session.add(channel)
    session.flush()

    video = Video(
        channel_id=channel.id,
        topic="Why Bridges Don't Collapse",
        description="Explaining bridge mechanics and load distribution",
    )
    session.add(video)
    session.flush()

    init_steps(session, video, steps=steps)
    return video


def test_new_video_pipeline_initializes_seven_stages(db_session):
    """New videos initialize with one creative stage followed by six production stages."""
    video = _create_test_video(db_session)
    assert len(video.steps) == 7
    expected_steps = [
        "creative",
        "video_bible",
        "storyboard",
        "images",
        "voiceover",
        "render",
        "subtitles",
    ]
    for idx, expected_name in enumerate(expected_steps):
        assert video.steps[idx].name == expected_name
        assert video.steps[idx].position == idx
        assert video.steps[idx].status == "pending"
    assert video.status == "in_progress"


def test_unified_creative_execution_and_gatekeeping(db_session, monkeypatch):
    """One package gets one approval and advances directly to Video Bible."""
    video = _create_test_video(db_session, require_approval=True)

    from app.pipeline import HANDLERS
    from app.schemas import CreativeDirectionOutput, ProtagonistConfig
    from app.steps.script import ScriptOutput
    synthetic_package = {
        "script": ScriptOutput(
            title="A synthetic test story",
            hook="A blue door opened at noon.",
            narration="A blue door opened at noon. The town gathered to see what would happen next.",
            claims_to_verify=[],
        ).model_dump(),
        "creative_direction": CreativeDirectionOutput(
            format_archetype="narrative_story",
            storytelling_angle="A town responds to a strange discovery.",
            central_thesis="A discovery changes the town.",
            tone="curious",
            protagonist_config=ProtagonistConfig(human_presence="contextual"),
            recommended_duration_seconds=30,
            resolved_target_duration=30,
        ).model_dump(),
        "warnings": [],
        "meta": {"provider": "mock", "model": "synthetic", "attempts": 1},
    }
    monkeypatch.setitem(HANDLERS, "creative", lambda video, prev, step: synthetic_package)

    @contextmanager
    def _mock_session_local():
        yield db_session

    monkeypatch.setattr("app.pipeline.SessionLocal", _mock_session_local)

    # 1. The first stage is the single creative package.
    step0 = claim_next_step(db_session, video.id)
    assert step0.name == "creative"
    assert step0.status == "running"

    execute(video.id, "creative", run_all=False)
    db_session.refresh(video)

    assert video.steps[0].status == "awaiting_approval"
    assert "script" in video.steps[0].output
    assert "creative_direction" in video.steps[0].output
    assert video.steps[0].output["script"]["narration"].startswith(
        video.steps[0].output["script"]["hook"]
    )
    assert video.steps[0].revisions_count == 1

    # 2. Cannot claim next step until step0 is approved
    with pytest.raises(PipelineError, match="awaiting approval"):
        claim_next_step(db_session, video.id)

    approve_step(db_session, video, "creative")
    assert video.steps[0].status == "done"

    # 3. Next stage is directly Video Bible.
    step1 = claim_next_step(db_session, video.id)
    assert step1.name == "video_bible"
    assert step1.status == "running"


def test_creative_rerun_invalidates_every_downstream_stage(db_session):
    """Rerunning the unified package marks all production stages stale."""
    video = _create_test_video(db_session, require_approval=True)

    # Mark the first 4 stages done.
    for idx in range(4):
        video.steps[idx].status = "done"
        video.steps[idx].output = {f"step_{idx}": True}
    video.output_path = "/storage/test/final.mp4"
    db_session.commit()

    # Rerun the creative package as one indivisible revision.
    rerun_step(db_session, video, "creative", prompt="Make the hook more punchy")

    assert video.steps[0].status == "pending"
    assert video.steps[0].user_prompt == "Make the hook more punchy"

    assert all(step.status == "stale" for step in video.steps[1:])
    assert video.output_path is None


def test_legacy_six_step_video_compatibility(db_session, monkeypatch):
    """Existing 6-step videos continue executing from their current steps without errors."""
    video = _create_test_video(db_session, require_approval=True, steps=LEGACY_STEPS)
    assert len(video.steps) == 6
    assert [s.name for s in video.steps] == LEGACY_STEPS

    # First step on legacy video is script
    step0 = claim_next_step(db_session, video.id)
    assert step0.name == "script"
    assert step0.status == "running"

    # Mark script done and storyboard done
    video.steps[0].status = "done"
    video.steps[0].output = {"script": {"narration": "Legacy script text"}}
    video.steps[1].status = "done"
    video.steps[1].output = {"storyboard": {"scenes": []}}
    db_session.commit()

    # Next step on legacy video is images (pos 2)
    next_step = claim_next_step(db_session, video.id)
    assert next_step.name == "images"
    assert next_step.status == "running"
    next_step.status = "done"
    db_session.commit()

    # Historical creative outputs remain readable, but no legacy script-only
    # generation path is exposed after cutover.
    with pytest.raises(PipelineError, match="cannot be regenerated independently"):
        rerun_step(db_session, video, "script", prompt="Rewrite script")
    assert video.steps[0].output["script"]["narration"] == "Legacy script text"


def test_schemas_instantiation():
    """Verify that all new Phase 1 Pydantic models instantiate and validate correctly."""
    cd = CreativeDirectionOutput(
        format_archetype="explainer_myth_bust",
        storytelling_angle="why sleep fall occurs",
        central_thesis="Hypnic jerk is a motor transition twitch",
        tone="conversational",
        protagonist_config={"human_presence": "single", "archetype_summary": "Alex the sleeper"},
        emotional_progression=[{"phase": "hook", "target_emotion": "curiosity", "visual_intent": "dark bedroom"}],
        creative_constraints=["Keep in bedroom"],
    )
    assert cd.format_archetype == "explainer_myth_bust"
    assert cd.protagonist_config.human_presence == "single"

    vb = VideoBibleOutput(
        bible_id="bible_123",
        topic_summary="Hypnic jerk explanation",
        entities=EntityCatalog(
            characters=[{
                "id": "char_alex",
                "name": "Alex",
                "role": "Sleeper",
                "visual_anchor": "Young adult with tousled black hair",
                "apparel_anchor": "Charcoal hoodie",
                "forbidden_mutations": ["no glasses"],
            }],
            environments=[{
                "id": "env_bedroom",
                "name": "Bedroom",
                "spatial_layout": "Platform bed",
                "lighting_setup": "Amber salt lamp 2700K",
                "persistent_props": ["amber lamp"],
                "time_of_day": "night",
            }],
        ),
    )
    assert len(vb.entities.characters) == 1
    assert vb.entities.characters[0].id == "char_alex"
    assert len(vb.entities.environments) == 1

    beat = StoryboardBeat(
        beat_id="beat_01",
        scene_index=1,
        order=1,
        narration_slice="Why do we fall",
        duration_est_seconds=2.5,
        visual_intent="establishing",
        entity_bindings={"character_id": "char_alex", "environment_id": "env_bedroom"},
        transition_from_previous="establishing",
        continuity_intent="Opening establishing shot",
        camera={"shot_type": "medium_close_up", "camera_angle": "high_angle", "focal_point_description": "face on pillow", "movement_type": "push_in"},
        character_state={"pose_description": "lying on side", "expression_description": "drowsy", "action_in_progress": "blinking"},
    )
    assert beat.transition_from_previous == "establishing"
    assert beat.entity_bindings.character_id == "char_alex"
    assert not hasattr(beat, "foley_cues")


def test_rerun_step_with_long_prompt(db_session):
    """Verify that rerun_step handles arbitrarily long prompts (> 255 chars) without truncating or failing."""
    video = _create_test_video(db_session, require_approval=False)

    step = video.steps[0]
    step.status = "done"
    step.output = {"data": "initial output"}
    db_session.commit()

    long_prompt = "⚠️ Generation Warnings (8):\n" + ("Scene 1 final prompt length is 1544 chars (target: at most 1500 chars).\n" * 5)
    assert len(long_prompt) > 300

    rerun_step(db_session, video, step.name, prompt=long_prompt)
    db_session.commit()

    assert step.status == "pending"
    assert step.user_prompt == long_prompt
    assert len(step.revisions) == 1
    rev = step.revisions[0]
    assert rev.change_summary.startswith("Archived before rerun with prompt:")
    assert len(rev.change_summary) > 300

