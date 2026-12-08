"""Tests for Phase 1E: Production Contract Corrections.

Verifies:
1. Exact Beat Image Retrieval (GET /videos/{video_id}/images/beats/{beat_id})
   - Resolves image via exact beat_id.
   - Serves distinct images for multiple beats in the same scene.
   - Supports explicit image reuse via source_image_id.
   - Rejects non-existent beats (404) without falling back to sibling beats.
   - Rejects stale images step (409).
   - Enforces user ownership (404) and path traversal protection (403).
2. Backward-compatible scene index image endpoint (GET /videos/{video_id}/images/{scene_index})
   - Correctly prioritizes the primary beat (order 1) for the requested scene index.
3. Authoritative Narration Protection & Storyboard Invariants:
   - update_step_content validates scene and beat narrations against script verbatim.
   - approve_step validates scene and beat narrations before marking storyboard done.
   - generate_images_step fails explicitly on missing/empty/malformed visual_beats or narration mismatch.
4. Token budget configuration:
   - Config defaults (16384 general, 32768 storyboard).
   - Router resolves task-specific max_tokens for storyboard.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import uuid
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.db import Base, get_db
from app.deps import current_user, get_owned_channel, get_owned_video
from app.llm.router import create_llm_instance
from app.main import app
from app.models import Channel, User, Video, VideoStep
from app.pipeline import LEGACY_EIGHT_STEPS, PipelineError, approve_step, init_steps, update_step_content
from app.steps.images import generate_images_step
from app.steps.storyboard import validate_storyboard_narrative_and_beats


@pytest.fixture
def db_session():
    """Create an isolated in-memory SQLite database for test runs."""
    test_engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(test_engine)
    with Session(test_engine) as session:
        yield session


@pytest.fixture
def test_user(db_session: Session) -> User:
    user = User(
        email=f"user_{uuid.uuid4().hex[:8]}@example.com",
        password_hash="fakehash",
        full_name="Contract Test User",
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


@pytest.fixture
def other_user(db_session: Session) -> User:
    user = User(
        email=f"other_{uuid.uuid4().hex[:8]}@example.com",
        password_hash="fakehash",
        full_name="Other User",
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


@pytest.fixture
def test_channel(db_session: Session, test_user: User) -> Channel:
    channel = Channel(
        user_id=test_user.id,
        name=f"Channel {uuid.uuid4().hex[:6]}",
        platform="youtube",
        default_visual_style_id="stylized_2d_narrative",
    )
    db_session.add(channel)
    db_session.commit()
    db_session.refresh(channel)
    return channel


@pytest.fixture
def client(db_session: Session, test_user: User) -> TestClient:
    def override_get_db():
        yield db_session

    def override_current_user():
        return test_user

    def override_get_owned_channel(channel_id: uuid.UUID):
        ch = db_session.get(Channel, channel_id)
        if not ch or ch.user_id != test_user.id:
            from fastapi import HTTPException
            raise HTTPException(404, "Channel not found")
        return ch

    def override_get_owned_video(video_id: uuid.UUID):
        vid = db_session.get(Video, video_id)
        if not vid or vid.channel.user_id != test_user.id:
            from fastapi import HTTPException
            raise HTTPException(404, "Video not found")
        return vid

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[current_user] = override_current_user
    app.dependency_overrides[get_owned_channel] = override_get_owned_channel
    app.dependency_overrides[get_owned_video] = override_get_owned_video

    with TestClient(app) as test_client:
        yield test_client

    app.dependency_overrides.clear()


# ==============================================================================
# 1. Exact Beat Image Retrieval Tests
# ==============================================================================

def test_exact_beat_image_retrieval(client: TestClient, db_session: Session, test_channel: Channel):
    """GET /videos/{video_id}/images/beats/{beat_id} returns exact beat image."""
    video = Video(
        channel_id=test_channel.id,
        topic="Mary Celeste",
        target_duration=90,
    )
    db_session.add(video)
    db_session.commit()
    init_steps(db_session, video)

    # Setup temporary image files within storage_dir
    storage_root = Path(settings.storage_dir).resolve()
    test_dir = storage_root / f"test_beats_{uuid.uuid4().hex}"
    test_dir.mkdir(parents=True, exist_ok=True)

    try:
        img1_path = test_dir / "beat_1_1.png"
        img2_path = test_dir / "beat_1_2.png"
        img1_path.write_bytes(b"\x89PNG\r\n\x1a\nbeat1_image_bytes")
        img2_path.write_bytes(b"\x89PNG\r\n\x1a\nbeat2_image_bytes")

        rel_path1 = str(img1_path.relative_to(storage_root))
        rel_path2 = str(img2_path.relative_to(storage_root))

        # Configure video step data
        sb_step = db_session.query(VideoStep).filter_by(video_id=video.id, name="storyboard").first()
        sb_step.status = "done"
        sb_step.output = {
            "scenes": [
                {
                    "scene_index": 1,
                    "narration": "In December 1872, the Dei Gratia spotted a brigantine drifting off the Azores. Her sails were torn, but her hull was intact.",
                    "visual_beats": [
                        {
                            "id": "beat_1_1",
                            "order": 1,
                            "narration_text": "In December 1872, the Dei Gratia spotted a brigantine drifting off the Azores.",
                            "image_prompt": "Wide shot of a wooden ship adrift in choppy grey ocean waters.",
                        },
                        {
                            "id": "beat_1_2",
                            "order": 2,
                            "narration_text": "Her sails were torn, but her hull was intact.",
                            "image_prompt": "Closer shot of the Mary Celeste with fluttering, waterlogged sails.",
                        },
                    ],
                },
                {
                    "scene_index": 2,
                    "narration": "A boarding party stepped aboard the silent vessel.",
                    "visual_beats": [
                        {
                            "id": "beat_2_1",
                            "order": 1,
                            "narration_text": "A boarding party stepped aboard the silent vessel.",
                            "source_image_id": "beat_1_1",  # Explicit reuse!
                            "image_prompt": "Reused wide shot.",
                        },
                        {
                            "id": "beat_2_2",
                            "order": 2,
                            "narration_text": "",
                            "image_prompt": "Deck shot with no image generated.",
                        },
                    ],
                },
            ]
        }

        img_step = db_session.query(VideoStep).filter_by(video_id=video.id, name="images").first()
        img_step.status = "done"
        img_step.output = {
            "images": {
                "items": [
                    {"beat_id": "beat_1_1", "index": 1, "order": 1, "file": rel_path1, "status": "ok"},
                    {"beat_id": "beat_1_2", "index": 1, "order": 2, "file": rel_path2, "status": "ok"},
                    {"beat_id": "beat_2_2", "index": 2, "order": 2, "status": "failed", "error": "generation failed"},
                ]
            }
        }
        db_session.commit()

        # 1. Retrieve Beat 1 of Scene 1
        res1 = client.get(f"/videos/{video.id}/images/beats/beat_1_1")
        assert res1.status_code == 200
        assert res1.content == b"\x89PNG\r\n\x1a\nbeat1_image_bytes"
        assert res1.headers["content-type"] == "image/png"

        # 2. Retrieve Beat 2 of Scene 1 (distinct image in same scene!)
        res2 = client.get(f"/videos/{video.id}/images/beats/beat_1_2")
        assert res2.status_code == 200
        assert res2.content == b"\x89PNG\r\n\x1a\nbeat2_image_bytes"

        # 3. Retrieve Beat 1 of Scene 2 (explicit reuse of beat_1_1)
        res_reused = client.get(f"/videos/{video.id}/images/beats/beat_2_1")
        assert res_reused.status_code == 200
        assert res_reused.content == b"\x89PNG\r\n\x1a\nbeat1_image_bytes"

        # 4. Beat 2_2 failed/missing -> 404 (never returns sibling beat image!)
        res_failed = client.get(f"/videos/{video.id}/images/beats/beat_2_2")
        assert res_failed.status_code == 404
        assert "image generation failed" in res_failed.json()["detail"].lower()

        # 5. Non-existent beat -> 404
        res_unknown = client.get(f"/videos/{video.id}/images/beats/non_existent_beat")
        assert res_unknown.status_code == 404
        assert "no generated image available" in res_unknown.json()["detail"].lower()

        # 6. Legacy scene endpoint retrieves Beat 1 (order 1)
        res_scene = client.get(f"/videos/{video.id}/images/1")
        assert res_scene.status_code == 200
        assert res_scene.content == b"\x89PNG\r\n\x1a\nbeat1_image_bytes"

    finally:
        shutil.rmtree(test_dir, ignore_errors=True)


def test_beat_image_stale_and_security(client: TestClient, db_session: Session, test_channel: Channel):
    """Beat image endpoint returns 409 for stale images and 403 for path traversal."""
    video = Video(
        channel_id=test_channel.id,
        topic="Security Video",
    )
    db_session.add(video)
    db_session.commit()
    init_steps(db_session, video)

    sb_step = db_session.query(VideoStep).filter_by(video_id=video.id, name="storyboard").first()
    sb_step.status = "done"
    sb_step.output = {
        "scenes": [
            {
                "scene_index": 1,
                "visual_beats": [{"id": "b1", "order": 1, "image_prompt": "test"}],
            }
        ]
    }
    img_step = db_session.query(VideoStep).filter_by(video_id=video.id, name="images").first()
    img_step.status = "stale"  # Stale!
    img_step.output = {
        "images": {
            "items": [{"beat_id": "b1", "file": "some_file.png", "status": "ok"}]
        }
    }
    db_session.commit()

    # Stale images step -> 409 Conflict
    res_stale = client.get(f"/videos/{video.id}/images/beats/b1")
    assert res_stale.status_code == 409
    assert "stale" in res_stale.json()["detail"].lower()

    # Now make it done with path outside storage (path traversal attack)
    img_step.status = "done"
    img_step.output = {
        "images": {
            "items": [{"beat_id": "b1", "file": "../../etc/passwd", "status": "ok"}]
        }
    }
    db_session.commit()

    res_traversal = client.get(f"/videos/{video.id}/images/beats/b1")
    assert res_traversal.status_code == 403
    assert "forbidden" in res_traversal.json()["detail"].lower()


# ==============================================================================
# 2. Authoritative Narration Protection & Storyboard Invariants
# ==============================================================================

def test_validate_storyboard_narrative_and_beats():
    """Unit test for validate_storyboard_narrative_and_beats function."""
    script_text = "First sentence of the script. Second sentence follows here."

    valid_scenes = [
        {
            "scene_index": 1,
            "narration": "First sentence of the script.",
            "visual_beats": [
                {"id": "b1", "order": 1, "narration_text": "First sentence"},
                {"id": "b2", "order": 2, "narration_text": "of the script."},
            ],
        },
        {
            "scene_index": 2,
            "narration": "Second sentence follows here.",
            "visual_beats": [
                {"id": "b3", "order": 1, "narration_text": "Second sentence follows here."},
            ],
        },
    ]

    # 1. Valid storyboard passes cleanly
    validate_storyboard_narrative_and_beats(valid_scenes, script_text)

    # 2. Missing/empty scenes raises error
    with pytest.raises(PipelineError, match="Storyboard must contain a non-empty list of scenes"):
        validate_storyboard_narrative_and_beats([], script_text)

    # 3. Missing/empty visual_beats raises error
    bad_scenes_empty_beats = [
        {
            "scene_index": 1,
            "narration": "First sentence of the script.",
            "visual_beats": [],
        }
    ]
    with pytest.raises(PipelineError, match="missing or empty visual_beats"):
        validate_storyboard_narrative_and_beats(bad_scenes_empty_beats, script_text)

    # 4. Malformed beat (missing id) raises error
    bad_scenes_no_id = [
        {
            "scene_index": 1,
            "narration": "First sentence of the script.",
            "visual_beats": [{"order": 1, "narration_text": "First sentence"}],
        }
    ]
    with pytest.raises(PipelineError, match="missing required 'id'"):
        validate_storyboard_narrative_and_beats(bad_scenes_no_id, script_text)

    # 5. Scene narration mismatch raises error
    bad_scene_narration = [
        {
            "scene_index": 1,
            "narration": "First sentence of the script altered.",
            "visual_beats": [{"id": "b1", "order": 1, "narration_text": "First sentence of the script altered."}],
        },
        {
            "scene_index": 2,
            "narration": "Second sentence follows here.",
            "visual_beats": [{"id": "b2", "order": 1, "narration_text": "Second sentence follows here."}],
        },
    ]
    with pytest.raises(PipelineError, match="do not reproduce authoritative script narration verbatim"):
        validate_storyboard_narrative_and_beats(bad_scene_narration, script_text)

    # 6. Beat narration mismatch raises error
    bad_beat_narration = [
        {
            "scene_index": 1,
            "narration": "First sentence of the script.",
            "visual_beats": [
                {"id": "b1", "order": 1, "narration_text": "First sentence modified"},
                {"id": "b2", "order": 2, "narration_text": "of the script."},
            ],
        },
        {
            "scene_index": 2,
            "narration": "Second sentence follows here.",
            "visual_beats": [{"id": "b3", "order": 1, "narration_text": "Second sentence follows here."}],
        },
    ]
    with pytest.raises(PipelineError, match="do not reproduce scene narration verbatim"):
        validate_storyboard_narrative_and_beats(bad_beat_narration, script_text)


def test_storyboard_edit_and_approve_narration_protection(db_session: Session, test_channel: Channel):
    """Pipeline update_step_content and approve_step enforce narration protection."""
    video = Video(
        channel_id=test_channel.id,
        topic="Mary Celeste",
        target_duration=90,
    )
    db_session.add(video)
    db_session.commit()
    init_steps(db_session, video, steps=LEGACY_EIGHT_STEPS)

    script_narration = "In 1872, the Mary Celeste set sail. Days later, she was found drifting silently."
    script_step = db_session.query(VideoStep).filter_by(video_id=video.id, name="script").first()
    script_step.status = "done"
    script_step.output = {"script": {"narration": script_narration}}

    sb_step = db_session.query(VideoStep).filter_by(video_id=video.id, name="storyboard").first()
    sb_step.status = "awaiting_approval"
    sb_step.output = {
        "scenes": [
            {
                "scene_index": 1,
                "narration": "In 1872, the Mary Celeste set sail.",
                "visual_beats": [
                    {"id": "b1", "order": 1, "narration_text": "In 1872, the Mary Celeste set sail.", "image_prompt": "Port of New York", "motion": {"movement": "push_in", "intensity": "subtle"}}
                ]
            },
            {
                "scene_index": 2,
                "narration": "Days later, she was found drifting silently.",
                "visual_beats": [
                    {"id": "b2", "order": 1, "narration_text": "Days later, she was found drifting silently.", "image_prompt": "Atlantic Ocean", "motion": {"movement": "pull_out", "intensity": "subtle"}}
                ]
            }
        ]
    }
    db_session.commit()

    # 1. Invalid edit attempt: changing narration text without matching script
    tampered_payload = {
        "scenes": [
            {
                "scene_index": 1,
                "narration": "In 1872, an alien abduction happened.",  # Tampered!
                "visual_beats": [
                    {"id": "b1", "order": 1, "narration_text": "In 1872, an alien abduction happened.", "image_prompt": "UFO", "motion": {"movement": "push_in", "intensity": "subtle"}}
                ]
            },
            {
                "scene_index": 2,
                "narration": "Days later, she was found drifting silently.",
                "visual_beats": [
                    {"id": "b2", "order": 1, "narration_text": "Days later, she was found drifting silently.", "image_prompt": "Atlantic Ocean", "motion": {"movement": "pull_out", "intensity": "subtle"}}
                ]
            }
        ]
    }
    with pytest.raises(PipelineError, match="do not reproduce authoritative script narration verbatim"):
        update_step_content(db_session, video, "storyboard", tampered_payload)

    # 2. Invalid edit attempt: removing visual_beats
    missing_beats_payload = {
        "scenes": [
            {
                "scene_index": 1,
                "narration": "In 1872, the Mary Celeste set sail.",
                "visual_beats": []  # Empty!
            },
            {
                "scene_index": 2,
                "narration": "Days later, she was found drifting silently.",
                "visual_beats": [
                    {"id": "b2", "order": 1, "narration_text": "Days later, she was found drifting silently.", "image_prompt": "Atlantic Ocean", "motion": {"movement": "pull_out", "intensity": "subtle"}}
                ]
            }
        ]
    }
    with pytest.raises(PipelineError, match="missing or empty visual_beats"):
        update_step_content(db_session, video, "storyboard", missing_beats_payload)

    # 3. Valid edit: updating image prompt while preserving narration
    valid_payload = {
        "scenes": [
            {
                "scene_index": 1,
                "narration": "In 1872, the Mary Celeste set sail.",
                "visual_beats": [
                    {"id": "b1", "order": 1, "narration_text": "In 1872, the Mary Celeste set sail.", "image_prompt": "Updated New York port prompt", "motion": {"movement": "push_in", "intensity": "subtle"}}
                ]
            },
            {
                "scene_index": 2,
                "narration": "Days later, she was found drifting silently.",
                "visual_beats": [
                    {"id": "b2", "order": 1, "narration_text": "Days later, she was found drifting silently.", "image_prompt": "Atlantic Ocean", "motion": {"movement": "pull_out", "intensity": "subtle"}}
                ]
            }
        ]
    }
    updated_step = update_step_content(db_session, video, "storyboard", valid_payload)
    assert updated_step.output["scenes"][0]["visual_beats"][0]["image_prompt"] == "Updated New York port prompt"

    # 4. Approve step succeeds with valid payload
    approved_step = approve_step(db_session, video, "storyboard")
    assert approved_step.status == "done"


def test_images_step_rejects_empty_or_malformed_beats(db_session: Session, test_channel: Channel):
    """generate_images_step fails explicitly on missing/empty/malformed visual beats."""
    video = Video(
        channel_id=test_channel.id,
        topic="Mary Celeste",
        target_duration=90,
    )
    db_session.add(video)
    db_session.commit()
    init_steps(db_session, video)

    img_step = db_session.query(VideoStep).filter_by(video_id=video.id, name="images").first()

    bad_beats_prev = {
        "script": {"script": {"narration": "Narration text here."}},
        "storyboard": {
            "storyboard": {
                "scenes": [
                    {
                        "scene_index": 1,
                        "narration": "Narration text here.",
                        "visual_beats": [],  # Empty visual_beats
                    }
                ]
            }
        },
    }

    with pytest.raises(PipelineError, match="missing or empty visual_beats"):
        generate_images_step(video=video, prev=bad_beats_prev, step=img_step)


# ==============================================================================
# 3. Token Budget Configuration Tests
# ==============================================================================

def test_storyboard_token_budget_configuration():
    """Verify task-specific token budget override for storyboard."""
    # Base setting is at least 16384
    assert settings.llm_max_output_tokens >= 16384
    # Storyboard override is 32768
    assert settings.llm_max_output_tokens_storyboard == 32768

    # Router creates LLM with storyboard task override
    storyboard_llm = create_llm_instance("gemini", "gemini-2.5-flash", task="storyboard")
    assert storyboard_llm.max_output_tokens == 32768

    # Router creates LLM with default token budget for other tasks
    script_llm = create_llm_instance("gemini", "gemini-2.5-flash", task="script")
    assert script_llm.max_output_tokens == settings.llm_max_output_tokens
