import base64
import hashlib
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.images import ImageProviderError, ImageResult, OpenAIImageProvider
from app.images.mock import create_solid_png
from app.styles.registry import LEGACY_DEFAULT_PRESET
from app.steps.images import edit_single_image_step
from app.steps.render import PipelineError as RenderPipelineError
from app.db import Base, get_db
from app.db import _image_revision_fingerprint, atomic_promote_file
from app.deps import get_owned_video
from app.main import app
from app.models import Channel, PipelineJob, User, Video, VideoStep
from app.queue.engine import claim_next_job, complete_job, enqueue_step_job, fail_job, PipelineError
from app.pipeline import init_steps, LEGACY_STEPS


class FakeProvider:
    provider_name = "fake"
    model = "fake-model"

    def __init__(self, result=None, error=None):
        self.result = result or ImageResult(create_solid_png(16, 16, 2, 3, 4), "fake", "fake-model", "1024x1536", "low", 0.1, est_cost_usd=0.02)
        self.error = error
        self.calls = []

    def generate(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.result


def _fixture(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    video_id = uuid.uuid4()
    source_rel = f"{video_id}/images/source.png"
    source = tmp_path / source_rel
    source.parent.mkdir(parents=True)
    source.write_bytes(create_solid_png(16, 16, 1, 1, 1))
    revision = hashlib.sha256(source.read_bytes()).hexdigest()
    item = {"id": "beat_1_1", "beat_id": "beat_1_1", "index": 1, "order": 1, "status": "ok", "file": source_rel, "prompt": "Resolved saved prompt", "prompt_hash": "original-hash", "reused": False}
    video = SimpleNamespace(id=video_id, visual_style_id="legacy_default", visual_style_version=1, visual_style_snapshot=LEGACY_DEFAULT_PRESET.model_dump())
    step = SimpleNamespace(name="images", video_id=video_id, output={"images": {"items": [item], "complete": True}})
    prev = {"storyboard": {"storyboard": {"scenes": [{"index": 1, "visual_beats": [{"id": "beat_1_1", "entity_bindings": {}}]}]}}}
    request = {"kind": "image_edit", "request_id": "req1", "target_beat_id": "beat_1_1", "feedback": "Make the character look left", "source_file": source_rel, "expected_image_revision": revision, "visual_style_snapshot_hash": __import__("app.styles", fromlist=["canonical_snapshot_hash"]).canonical_snapshot_hash(video.visual_style_snapshot)}
    return video, step, prev, request, item, source


def test_single_edit_uses_original_prompt_source_and_keeps_revision(monkeypatch, tmp_path):
    video, step, prev, request, original, source = _fixture(monkeypatch, tmp_path)
    provider = FakeProvider()
    result = edit_single_image_step(video, prev, step, request, image_provider=provider)
    updated = result["_image_edit_result"]["item"]
    assert provider.calls[0]["reference_images"][0] == source.read_bytes()
    assert "Resolved saved prompt" in provider.calls[0]["prompt"]
    assert "Make the character look left" in provider.calls[0]["prompt"]
    assert updated["prompt"] == original["prompt"]
    assert updated["file"] != original["file"]
    assert updated["revisions"][0]["file"] == original["file"]
    assert step.output["images"]["items"][0]["file"] == original["file"]


def test_successive_edits_include_prior_successful_feedback(monkeypatch, tmp_path):
    video, step, prev, request, original, source = _fixture(monkeypatch, tmp_path)
    first = edit_single_image_step(video, prev, step, request, image_provider=FakeProvider())["_image_edit_result"]["item"]
    step.output["images"]["items"][0] = first
    second_request = {**request, "request_id": "req2", "source_file": first["file"], "expected_image_revision": first["image_revision_id"], "feedback": "Keep the new pose and change the coat to red"}
    provider = FakeProvider()
    second = edit_single_image_step(video, prev, step, second_request, image_provider=provider)
    updated = second["_image_edit_result"]["item"]
    assert updated["prompt"] == original["prompt"]
    assert request["feedback"] in provider.calls[0]["prompt"]
    assert second_request["feedback"] in provider.calls[0]["prompt"]
    assert [entry["feedback"] for entry in updated["edit_history"]] == [request["feedback"], second_request["feedback"]]
    assert len(updated["revisions"]) == 2


def test_failed_edit_preserves_existing_image(monkeypatch, tmp_path):
    video, step, prev, request, original, source = _fixture(monkeypatch, tmp_path)
    with pytest.raises(ImageProviderError):
        edit_single_image_step(video, prev, step, request, image_provider=FakeProvider(error=ImageProviderError("offline")))
    assert step.output["images"]["items"][0] == original
    assert source.is_file()


def test_openai_adapter_calls_edit_with_current_and_optional_references():
    png = create_solid_png(16, 16, 1, 2, 3)
    class Images:
        def __init__(self): self.kwargs = None
        def edit(self, **kwargs):
            self.kwargs = kwargs
            return SimpleNamespace(data=[SimpleNamespace(b64_json=base64.b64encode(png).decode())], usage=None)
        def generate(self, **kwargs): raise AssertionError("edit must not call generation")
    images = Images()
    provider = OpenAIImageProvider(api_key="mock", model="gpt-image-2")
    provider._get_client = lambda: SimpleNamespace(images=images)
    result = provider._execute_generate("preserve everything", "1024x1536", "low", [b"source", b"optional"])
    assert images.kwargs["image"] == [("ref_0.png", b"source", "image/png"), ("ref_1.png", b"optional", "image/png")]
    assert images.kwargs["model"] == "gpt-image-2"
    assert images.kwargs["quality"] == "low"
    assert "input_fidelity" not in images.kwargs
    assert result[0] == png


def test_openai_image_edit_single_attempt_mode_disables_application_retry():
    from app.images import ImageTimeoutError
    provider = OpenAIImageProvider(model="gpt-image-2", api_key="test-only", max_retries=0)
    calls = []

    def fail_once(timeout):
        calls.append(timeout)
        raise TimeoutError("test timeout")

    with pytest.raises(ImageTimeoutError):
        provider._call_with_retry("image edit", fail_once)
    assert len(calls) == 1


def test_queue_edit_publishes_only_target_and_invalidates_visual_deliverables(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        user = User(email="edit-test@example.com", password_hash="hash")
        db.add(user); db.flush()
        channel = Channel(user_id=user.id, name="Edit test", settings={"require_approval": True})
        db.add(channel); db.flush()
        video = Video(channel_id=channel.id, topic="edit", status="completed", output_path="final.mp4")
        db.add(video); db.flush()
        init_steps(db, video, steps=LEGACY_STEPS)
        images = next(s for s in video.steps if s.name == "images")
        image_items = [
            {"id": "b1", "beat_id": "b1", "index": 1, "status": "ok", "file": "old1.png", "image_revision_id": "rev1", "prompt": "original"},
            {"id": "b2", "beat_id": "b2", "index": 2, "status": "ok", "file": "old2.png", "image_revision_id": "revA", "prompt": "other"},
        ]
        images.output = {"images": {"items": image_items, "complete": True}}
        images.status = "done"
        for name in ("creative", "video_bible", "storyboard", "voiceover", "render", "subtitles"):
            stage = next((s for s in video.steps if s.name == name), None)
            if stage:
                stage.status = "done"
                stage.output = {"existing": name}
        video.output_path = "final.mp4"
        db.commit()
        request = {"kind": "image_edit", "target_beat_id": "b1", "expected_image_revision": "rev1", "source_file": "old1.png", "previous_images_status": "done", "previous_video_status": "completed", "visual_style_snapshot_hash": __import__("app.styles", fromlist=["canonical_snapshot_hash"]).canonical_snapshot_hash(video.visual_style_snapshot)}
        job = enqueue_step_job(db, video.id, "images", request_payload=request, allow_self_awaiting_approval=True)
        job, lease = claim_next_job(db, "test-worker")
        published = complete_job(db, job.id, lease, {"_image_edit_result": {"item": {**image_items[0], "file": "new1.png", "image_revision_id": "rev2", "revisions": [{**image_items[0]}]}}})
        assert published
        db.refresh(video)
        by_id = {it["id"]: it for it in next(s for s in video.steps if s.name == "images").output["images"]["items"]}
        assert by_id["b1"]["file"] == "new1.png"
        assert by_id["b1"]["revisions"][0]["file"] == "old1.png"
        assert by_id["b2"]["file"] == "old2.png"
        assert next(s for s in video.steps if s.name == "voiceover").status == "done"
        assert next(s for s in video.steps if s.name == "render").status == "stale"
        assert next(s for s in video.steps if s.name == "subtitles").status == "stale"
        assert next(s for s in video.steps if s.name == "images").status == "awaiting_approval"
        assert video.output_path is None
    engine.dispose()


def test_final_edit_failure_restores_approved_image_and_final_video(monkeypatch, tmp_path):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        user = User(email="edit-fail@example.com", password_hash="hash")
        db.add(user); db.flush()
        channel = Channel(user_id=user.id, name="Edit fail", settings={"require_approval": False})
        db.add(channel); db.flush()
        video = Video(channel_id=channel.id, topic="edit", status="completed", output_path="old-final.mp4")
        db.add(video); db.flush(); init_steps(db, video, steps=LEGACY_STEPS)
        images = next(s for s in video.steps if s.name == "images")
        images.status = "done"; images.output = {"images": {"items": [{"id": "b", "beat_id": "b", "status": "ok", "file": "old.png", "image_revision_id": "r1"}]}}
        db.commit()
        job = enqueue_step_job(db, video.id, "images", allow_self_awaiting_approval=True, request_payload={"kind": "image_edit", "target_beat_id": "b", "previous_images_status": "done", "previous_video_status": "completed"})
        job, lease = claim_next_job(db, "test-worker")
        fail_job(db, job.id, lease, "provider failed", retryable=False)
        db.refresh(video)
        assert images.output["images"]["items"][0]["file"] == "old.png"
        assert images.status == "done"
        assert video.status == "completed"
        assert video.output_path == "old-final.mp4"
    engine.dispose()


def test_restore_revision_endpoint_and_invalid_beat(monkeypatch, tmp_path):
    from fastapi import HTTPException
    from fastapi.testclient import TestClient
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = Session(engine)
    user = User(email="restore-test@example.com", password_hash="hash")
    db.add(user); db.flush()
    channel = Channel(user_id=user.id, name="Restore test", settings={"require_approval": False})
    db.add(channel); db.flush()
    video = Video(channel_id=channel.id, topic="restore", status="completed", output_path="final.mp4")
    db.add(video); db.flush(); init_steps(db, video, steps=LEGACY_STEPS)
    images = next(s for s in video.steps if s.name == "images")
    old_rel = f"{video.id}/images/old.png"; current_rel = f"{video.id}/images/current.png"
    for rel, color in ((old_rel, 1), (current_rel, 2)):
        path = tmp_path / rel; path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(create_solid_png(16, 16, color, color, color))
    images.output = {"images": {"items": [{"id": "b", "beat_id": "b", "index": 1, "status": "ok", "file": current_rel, "image_revision_id": "new", "prompt": "saved", "prompt_hash": "p", "revisions": [{"image_revision_id": "old", "file": old_rel, "prompt": "saved", "prompt_hash": "p", "status": "ok"}]}]}}
    images.status = "done"
    for name in ("voiceover", "render", "subtitles"):
        stage = next(s for s in video.steps if s.name == name); stage.status = "done"; stage.output = {"existing": True}
    db.commit()
    def override_db(): yield db
    def owned(video_id: uuid.UUID):
        obj = db.get(Video, video_id)
        if not obj: raise HTTPException(404, "Video not found")
        return obj
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_owned_video] = owned
    try:
        with TestClient(app) as client:
            bad = client.post(f"/videos/{video.id}/images/beats/missing/restore", json={"revision_id": "old"})
            assert bad.status_code == 404
            bad_edit = client.post(f"/videos/{video.id}/images/beats/missing/edit", json={"feedback": "move the character"})
            assert bad_edit.status_code == 404
            response = client.post(f"/videos/{video.id}/images/beats/b/restore", json={"revision_id": "old", "expected_image_revision": "new"})
            assert response.status_code == 200, response.text
            db.refresh(video)
            restored = next(s for s in video.steps if s.name == "images").output["images"]["items"][0]
            assert restored["file"] == old_rel
            assert restored["restored_from_revision_id"] == "old"
            assert next(s for s in video.steps if s.name == "voiceover").status == "done"
            assert next(s for s in video.steps if s.name == "render").status == "stale"
            assert next(s for s in video.steps if s.name == "subtitles").status == "stale"
            assert video.output_path is None
            served = client.get(f"/videos/{video.id}/images/beats/b")
            assert served.status_code == 200, served.text
            assert restored["image_revision_id"] in served.headers["etag"]
    finally:
        app.dependency_overrides.clear(); db.close(); engine.dispose()


def test_unauthorized_beat_edit_request_is_rejected():
    from fastapi.testclient import TestClient
    with TestClient(app) as client:
        response = client.post(f"/videos/{uuid.uuid4()}/images/beats/b/edit", json={"feedback": "change this"})
    assert response.status_code == 401


def test_edit_endpoint_persists_structured_target_and_style_snapshot(monkeypatch, tmp_path):
    from fastapi import HTTPException
    from fastapi.testclient import TestClient
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = Session(engine)
    user = User(email="edit-route@example.com", password_hash="hash"); db.add(user); db.flush()
    channel = Channel(user_id=user.id, name="Edit route", settings={"require_approval": False}); db.add(channel); db.flush()
    video = Video(channel_id=channel.id, topic="route", visual_style_id=LEGACY_DEFAULT_PRESET.id, visual_style_version=1, visual_style_snapshot=LEGACY_DEFAULT_PRESET.model_dump())
    db.add(video); db.flush(); init_steps(db, video, steps=LEGACY_STEPS)
    images = next(s for s in video.steps if s.name == "images")
    relative = f"{video.id}/images/one.png"; path = tmp_path / relative; path.parent.mkdir(parents=True); path.write_bytes(create_solid_png(16, 16, 1, 1, 1))
    images.output = {"images": {"items": [{"id": "b", "beat_id": "b", "index": 1, "status": "ok", "file": relative, "prompt": "original", "prompt_hash": "ph"}], "complete": True}}
    images.status = "done"; db.commit()
    def override_db(): yield db
    def owned(video_id: uuid.UUID):
        obj = db.get(Video, video_id)
        if not obj: raise HTTPException(404, "Video not found")
        return obj
    app.dependency_overrides[get_db] = override_db; app.dependency_overrides[get_owned_video] = owned
    try:
        with TestClient(app) as client:
            response = client.post(f"/videos/{video.id}/images/beats/b/edit", json={"feedback": "Face toward the window", "expected_image_revision": "legacy", "disable_retries": True})
            assert response.status_code == 202, response.text
            assert response.json()["operation_kind"] == "image_edit"
            assert response.json()["target_beat_id"] == "b"
            queued = db.query(PipelineJob).filter_by(video_id=video.id, step_name="images").one()
            assert queued.request_payload["feedback"] == "Face toward the window"
            assert queued.request_payload["source_file"] == relative
            assert queued.request_payload["expected_image_revision"] == hashlib.sha256(path.read_bytes()).hexdigest()
            assert queued.request_payload["source_content_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
            assert queued.request_payload["visual_style_snapshot_hash"]
            assert queued.request_payload["disable_retries"] is True
            assert queued.max_attempts == 1
    finally:
        app.dependency_overrides.clear(); db.close(); engine.dispose()


def test_target_revision_compare_and_swap_and_render_queue_gate():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        user = User(email="cas-test@example.com", password_hash="hash"); db.add(user); db.flush()
        channel = Channel(user_id=user.id, name="CAS", settings={"require_approval": False}); db.add(channel); db.flush()
        video = Video(channel_id=channel.id, topic="cas", status="completed"); db.add(video); db.flush(); init_steps(db, video, steps=LEGACY_STEPS)
        images = next(s for s in video.steps if s.name == "images"); images.status = "done"; images.output = {"images": {"items": [{"id": "b", "beat_id": "b", "status": "ok", "file": "old", "image_revision_id": "r1"}]}}
        db.commit()
        job = enqueue_step_job(db, video.id, "images", allow_self_awaiting_approval=True, request_payload={"kind": "image_edit", "target_beat_id": "b", "source_file": "old", "expected_image_revision": "r1", "previous_images_status": "done", "previous_video_status": "completed"})
        with pytest.raises(PipelineError, match="Cannot render"):
            enqueue_step_job(db, video.id, "render")
        job, lease = claim_next_job(db, "cas-worker")
        images.output = {"images": {"items": [{"id": "b", "beat_id": "b", "status": "ok", "file": "newer", "image_revision_id": "r2"}]}}
        db.commit()
        assert complete_job(db, job.id, lease, {"_image_edit_result": {"item": {"file": "candidate", "image_revision_id": "r3"}}}) is False
        assert images.output["images"]["items"][0]["image_revision_id"] == "r2"
        assert images.status == "done"
    engine.dispose()


def test_atomic_render_promotion_rejects_image_revision_change(tmp_path):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        user = User(email="render-fence@example.com", password_hash="hash"); db.add(user); db.flush()
        channel = Channel(user_id=user.id, name="Fence", settings={}); db.add(channel); db.flush()
        video = Video(channel_id=channel.id, topic="fence", output_path="approved.mp4"); db.add(video); db.flush(); init_steps(db, video, steps=LEGACY_STEPS)
        images = next(s for s in video.steps if s.name == "images"); images.output = {"images": {"items": [{"id": "b", "beat_id": "b", "image_revision_id": "r1", "file": "one.png"}]}}
        render = next(s for s in video.steps if s.name == "render"); render.status = "running"; render.output = {}
        db.commit()
        stale_fingerprint = _image_revision_fingerprint(video)
        images.output = {"images": {"items": [{"id": "b", "beat_id": "b", "image_revision_id": "r2", "file": "two.png"}]}}
        db.commit()
        temp = tmp_path / "render.tmp"; temp.write_bytes(b"candidate video")
        with pytest.raises(RenderPipelineError, match="image revision change"):
            atomic_promote_file(temp_path=temp, final_path=tmp_path / "final.mp4", session=db, video_id=video.id, expected_hash=None, expected_style_id=None, step_name="render", expected_image_revision_fingerprint=stale_fingerprint)
        db.refresh(video)
        assert video.output_path == "approved.mp4"
        assert not temp.exists()
        assert not list((tmp_path / "generations").glob("render_*.mp4"))
    engine.dispose()


def test_render_completion_checks_image_revision_fingerprint_without_scope_error():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        user = User(email="render-complete-fence@example.com", password_hash="hash"); db.add(user); db.flush()
        channel = Channel(user_id=user.id, name="Render completion fence", settings={"require_approval": False}); db.add(channel); db.flush()
        video = Video(channel_id=channel.id, topic="render fence", status="in_progress"); db.add(video); db.flush()
        init_steps(db, video, steps=LEGACY_STEPS)
        images = next(s for s in video.steps if s.name == "images")
        images.status = "done"
        images.output = {"images": {"items": [{"id": "b", "beat_id": "b", "status": "ok", "file": "one.png", "image_revision_id": "r1"}]}}
        db.commit()

        job = enqueue_step_job(db, video.id, "render")
        job, lease = claim_next_job(db, "render-fingerprint-worker")
        fingerprint = _image_revision_fingerprint(video)
        assert complete_job(
            db,
            job.id,
            lease,
            {"render": {"video_file": "rendered.mp4"}, "meta": {"image_revision_fingerprint": fingerprint}},
        ) is True
        db.refresh(video)
        render = next(s for s in video.steps if s.name == "render")
        assert render.output["render"]["video_file"] == "rendered.mp4"
        assert render.status == "done"
    engine.dispose()
