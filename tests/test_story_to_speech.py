from types import SimpleNamespace
import uuid

import pytest
from fastapi import BackgroundTasks
from pydantic import ValidationError

from app.routers import story_to_speech


def test_story_speech_request_defaults_and_accepts_voice_and_speed():
    defaults = story_to_speech.StorySpeechRequest(text="A short story.")
    assert defaults.voice == "am_adam"
    assert defaults.speed == 0.94

    selected = story_to_speech.StorySpeechRequest(
        text="A short story.", voice="af_heart", speed=1.15
    )
    assert selected.voice == "af_heart"
    assert selected.speed == 1.15


@pytest.mark.parametrize(
    "payload",
    [
        {"text": "Story.", "voice": "unknown_voice"},
        {"text": "Story.", "speed": 0.49},
        {"text": "Story.", "speed": 2.01},
        {"text": "Story.", "speed": float("nan")},
    ],
)
def test_story_speech_request_rejects_unsupported_voice_or_speed(payload):
    with pytest.raises(ValidationError):
        story_to_speech.StorySpeechRequest(**payload)


def test_generate_route_queues_selected_voice_and_speed():
    user = SimpleNamespace(id=uuid.uuid4())
    body = story_to_speech.StorySpeechRequest(
        text="  A short story.  ", voice="bf_emma", speed=1.2
    )
    tasks = BackgroundTasks()

    response = story_to_speech.generate_story_speech(body, tasks, user)

    assert response["status"] == "queued"
    assert len(tasks.tasks) == 1
    assert tasks.tasks[0].func is story_to_speech._generate_story_speech
    assert tasks.tasks[0].args[2:] == ("A short story.", "bf_emma", 1.2)


def test_worker_passes_selected_voice_and_speed_and_reports_them(tmp_path, monkeypatch):
    task_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    story_to_speech._jobs[task_id] = {"user_id": user_id, "status": "queued"}
    monkeypatch.setattr(story_to_speech.settings, "storage_dir", str(tmp_path))
    monkeypatch.setattr(story_to_speech, "get_voiceover_provider", lambda provider: "kokoro-provider")
    calls = {}

    def fake_generate_continuous_audio(**kwargs):
        calls.update(kwargs)
        return SimpleNamespace(audio_bytes=b"test wav", duration_seconds=3.5), 1

    monkeypatch.setattr(story_to_speech, "generate_continuous_audio", fake_generate_continuous_audio)
    try:
        story_to_speech._generate_story_speech(
            task_id, user_id, "Story text.", voice="af_heart", speed=1.15
        )
        assert calls["voice"] == "af_heart"
        assert calls["speed"] == 1.15
        status = story_to_speech.get_story_speech_job(
            uuid.UUID(task_id), SimpleNamespace(id=uuid.UUID(user_id))
        )
        assert status["status"] == "completed"
        assert status["voice"] == "af_heart"
        assert status["speed"] == 1.15
        assert (tmp_path / "story_to_speech" / user_id / f"{story_to_speech._jobs[task_id]['audio_id']}.wav").read_bytes() == b"test wav"
    finally:
        story_to_speech._jobs.pop(task_id, None)
