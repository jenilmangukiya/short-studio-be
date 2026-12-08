"""Deterministic integrity and ownership tests for private Storyboard recovery data."""
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest
import logging

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db import Base
from app.models import Channel, PipelineJob, User, Video, VideoStep
from app.schemas import StepOut
from app.steps.storyboard_checkpoints import (
    CHECKPOINTS_KEY,
    checkpoint_identity,
    read_checkpoint,
    save_checkpoint,
)


def test_storyboard_retry_reuses_visual_and_audio_plan_checkpoints(tmp_path, monkeypatch, caplog):
    """Fault after validated audio planning; neither successful LLM result is requested twice."""
    caplog.set_level(logging.INFO, logger="shorts_studio.operation")
    monkeypatch.syspath_prepend(str(Path(__file__).parent))
    from test_phase3g1c_canonical_audio_planning import (
        _build_isolated_catalog, _endurance_video_bible_dict, _make_valid_audio_output,
        _make_valid_visual_output, _ScriptedTwoStageLLM,
    )
    from app.steps.storyboard import generate_storyboard_step
    from app.audio.resolver import AudioResolver

    with Session(_db()) as db:
        user = User(email=f"{uuid.uuid4()}@example.test", password_hash="x")
        db.add(user)
        db.flush()
        channel = Channel(user_id=user.id, name="test", settings={})
        db.add(channel)
        db.flush()
        video = Video(channel_id=channel.id, topic="The Ship That Was Crushed by Ice",
                      description="Endurance expedition", duration_mode="manual", target_duration=30)
        db.add(video)
        db.flush()
        step = VideoStep(video_id=video.id, name="storyboard", position=3, status="running")
        lease = uuid.uuid4()
        job = PipelineJob(video_id=video.id, step_name="storyboard", status="running", attempts=1,
                          max_attempts=3, scheduled_at=datetime.now(timezone.utc), lease_token=lease,
                          lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=10))
        db.add_all([step, job])
        db.flush()
        step._job_id, step._lease_token = job.id, lease

        narration, visual = _make_valid_visual_output(omit_beat_ids=True)
        llm = _ScriptedTwoStageLLM([visual], [_make_valid_audio_output()])
        import app.steps.storyboard as sb_mod
        monkeypatch.setattr(sb_mod, "get_llm", lambda task="storyboard": llm)
        monkeypatch.setattr(AudioResolver, "resolve_plan", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("injected resolver failure")))
        catalog = _build_isolated_catalog(tmp_path)
        prev = {
            "script": {"script": {"title": "Ice", "hook": narration.split(".")[0], "narration": narration}},
            "video_bible": {"video_bible": _endurance_video_bible_dict()},
            "creative_direction": {"creative_direction": {"resolved_target_duration": 30}},
        }
        for attempt in range(2):
            if attempt:
                job.attempts = 2
                job.lease_token = uuid.uuid4()
                job.lease_expires_at = datetime.now(timezone.utc) + timedelta(minutes=10)
                step._lease_token = job.lease_token
                db.flush()
            with pytest.raises(Exception, match="injected resolver failure"):
                generate_storyboard_step(video, prev, step, audio_catalog=catalog)

        assert llm.call_order == ["visual", "audio"]
        assert "checkpoint_saved" in caplog.text
        assert "checkpoint_hit" in caplog.text
        assert read_checkpoint(step, "visual", step.output[CHECKPOINTS_KEY]["visual"]["identity"])
        assert read_checkpoint(step, "audio_plan", step.output[CHECKPOINTS_KEY]["audio_plan"]["identity"])


def test_storyboard_retry_after_visual_checkpoint_skips_visual_llm(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parent))
    from test_phase3g1c_canonical_audio_planning import (
        _endurance_video_bible_dict, _make_valid_visual_output, _ScriptedTwoStageLLM,
    )
    from app.steps.storyboard import generate_storyboard_step

    with Session(_db()) as db:
        user = User(email=f"{uuid.uuid4()}@example.test", password_hash="x")
        db.add(user); db.flush()
        channel = Channel(user_id=user.id, name="test", settings={})
        db.add(channel); db.flush()
        video = Video(channel_id=channel.id, topic="The Ship That Was Crushed by Ice",
                      description="Endurance expedition", duration_mode="manual", target_duration=30)
        db.add(video); db.flush()
        step = VideoStep(video_id=video.id, name="storyboard", position=3, status="running")
        lease = uuid.uuid4()
        job = PipelineJob(video_id=video.id, step_name="storyboard", status="running", attempts=1,
                          max_attempts=3, scheduled_at=datetime.now(timezone.utc), lease_token=lease,
                          lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=10))
        db.add_all([step, job]); db.flush()
        step._job_id, step._lease_token = job.id, lease
        narration, visual = _make_valid_visual_output(omit_beat_ids=True)
        llm = _ScriptedTwoStageLLM([visual], [])
        import app.steps.storyboard as sb_mod
        monkeypatch.setattr(sb_mod, "get_llm", lambda task="storyboard": llm)
        import app.audio.ai_planner as planner_mod
        monkeypatch.setattr(planner_mod, "plan_and_resolve_audio_for_storyboard",
                            lambda **kw: (_ for _ in ()).throw(RuntimeError("injected audio-stage failure")))
        prev = {
            "script": {"script": {"title": "Ice", "hook": narration.split(".")[0], "narration": narration}},
            "video_bible": {"video_bible": _endurance_video_bible_dict()},
            "creative_direction": {"creative_direction": {"resolved_target_duration": 30}},
        }
        for attempt in range(2):
            if attempt:
                job.attempts = 2
                job.lease_token = uuid.uuid4()
                step._lease_token = job.lease_token
                db.flush()
            with pytest.raises(RuntimeError, match="injected audio-stage failure"):
                generate_storyboard_step(video, prev, step)
        assert llm.call_order == ["visual"]


def _db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return engine


def _owned_step(db):
    user = User(email=f"{uuid.uuid4()}@example.test", password_hash="x")
    db.add(user)
    db.flush()
    channel = Channel(user_id=user.id, name="test", settings={})
    db.add(channel)
    db.flush()
    video = Video(channel_id=channel.id, topic="topic")
    db.add(video)
    db.flush()
    step = VideoStep(video_id=video.id, name="storyboard", position=3, status="running", output=None)
    db.add(step)
    job = PipelineJob(video_id=video.id, step_name="storyboard", status="running", attempts=1, max_attempts=3,
                      lease_token=uuid.uuid4(), lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=1))
    db.add_all([step, job])
    db.flush()
    step._job_id = job.id
    step._lease_token = job.lease_token
    return video, step, job


def test_checkpoint_roundtrip_is_private_and_identity_bound():
    with Session(_db()) as db:
        video, step, _ = _owned_step(db)
        ident = checkpoint_identity("visual", {"prompt": "p", "style": "s"})
        payload = {"raw_output": {"scenes": [{"narration": "exact"}]}}
        assert save_checkpoint(video=video, step=step, kind="visual", identity=ident, payload=payload)
        assert read_checkpoint(step, "visual", ident) == payload
        response = StepOut.model_validate({
            "name": "storyboard", "position": 3, "status": "running", "output": step.output,
            "user_prompt": None, "error": None, "started_at": None, "finished_at": None,
        })
        assert CHECKPOINTS_KEY not in response.output


def test_checkpoint_rejects_changed_identity_corruption_and_lost_lease():
    with Session(_db()) as db:
        video, step, job = _owned_step(db)
        ident = checkpoint_identity("audio_plan", {"narration": "one"})
        assert ident != checkpoint_identity("audio_plan", {"narration": "one", "execution_job": "new-job"})
        payload = {"plan": {"audio_intentions": []}}
        assert save_checkpoint(video=video, step=step, kind="audio_plan", identity=ident, payload=payload)
        assert read_checkpoint(step, "audio_plan", checkpoint_identity("audio_plan", {"narration": "two"})) is None

        # Corruption fails closed even if the identity still matches.
        step.output[CHECKPOINTS_KEY]["audio_plan"]["payload"]["plan"]["audio_intentions"].append({"bad": True})
        assert read_checkpoint(step, "audio_plan", ident) is None

        job.lease_token = uuid.uuid4()
        db.flush()
        step._lease_token = uuid.uuid4()
        assert not save_checkpoint(video=video, step=step, kind="audio_plan", identity=ident, payload=payload)


def test_checkpoint_write_rejects_expired_lease():
    with Session(_db()) as db:
        video, step, job = _owned_step(db)
        job.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.flush()
        identity = checkpoint_identity("visual", {"input": "current"})
        assert not save_checkpoint(
            video=video, step=step, kind="visual", identity=identity,
            payload={"raw_output": {"scenes": []}},
        )


def test_image_recovery_rejects_truncated_or_corrupt_png(tmp_path):
    from app.images.mock import create_solid_png
    from app.steps.images import _cached_png_is_usable

    image_path = tmp_path / "images" / "image.png"
    image_path.parent.mkdir()
    image_path.write_bytes(create_solid_png(8, 8, 10, 20, 30))
    assert _cached_png_is_usable(image_path, tmp_path)
    image_path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"broken")
    assert not _cached_png_is_usable(image_path, tmp_path)
    assert not _cached_png_is_usable(tmp_path.parent / "outside.png", tmp_path)
