"""Standalone story narration using the local Kokoro voice."""

from __future__ import annotations

import uuid
import logging
import threading
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..config import settings
from ..deps import current_user
from ..models import User
from ..voiceover import generate_continuous_audio, get_voiceover_provider

router = APIRouter(prefix="/story-to-speech", tags=["story-to-speech"])
MAX_STORY_CHARACTERS = 20_000
StorySpeechVoice = Literal[
    "af_alloy", "af_aoede", "af_bella", "af_heart", "af_jessica", "af_kore",
    "af_nicole", "af_nova", "af_river", "af_sarah", "af_sky",
    "am_adam", "am_echo", "am_eric", "am_fenrir", "am_liam", "am_michael",
    "am_onyx", "am_puck", "am_santa",
    "bf_alice", "bf_emma", "bf_isabella", "bf_lily",
    "bm_daniel", "bm_fable", "bm_george", "bm_lewis",
]
DEFAULT_STORY_VOICE = "am_adam"
DEFAULT_STORY_SPEED = 0.94
logger = logging.getLogger(__name__)
_jobs: dict[str, dict[str, str | float | int]] = {}
_jobs_lock = threading.Lock()


class StorySpeechRequest(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_STORY_CHARACTERS)
    voice: StorySpeechVoice = DEFAULT_STORY_VOICE
    speed: float = Field(default=DEFAULT_STORY_SPEED, ge=0.5, le=2.0, allow_inf_nan=False)


@router.post("/generate")
def generate_story_speech(
    body: StorySpeechRequest,
    background_tasks: BackgroundTasks,
    _user: User = Depends(current_user),
):
    story = body.text.strip()
    if not story:
        raise HTTPException(400, "Paste a story before generating audio.")
    if len(story) > MAX_STORY_CHARACTERS:
        raise HTTPException(413, f"Stories must be {MAX_STORY_CHARACTERS:,} characters or fewer.")

    task_id = str(uuid.uuid4())
    with _jobs_lock:
        _jobs[task_id] = {"user_id": str(_user.id), "status": "queued"}
    background_tasks.add_task(
        _generate_story_speech, task_id, str(_user.id), story, body.voice, body.speed
    )
    return {"task_id": task_id, "status": "queued"}


def _generate_story_speech(
    task_id: str,
    user_id: str,
    story: str,
    voice: str = DEFAULT_STORY_VOICE,
    speed: float = DEFAULT_STORY_SPEED,
) -> None:
    with _jobs_lock:
        if task_id not in _jobs:
            return
        _jobs[task_id]["status"] = "generating"
    try:
        provider = get_voiceover_provider(provider="kokoro")
        result, chunks_count = generate_continuous_audio(
            narration_script=story,
            provider=provider,
            voice=voice,
            speed=speed,
            start_silence_seconds=0,
            opening_hook_pause_seconds=0.35,
            end_silence_seconds=0,
            isolate_hook=False,
        )
        audio_id = str(uuid.uuid4())
        output_dir = (Path(settings.storage_dir) / "story_to_speech" / user_id).resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        output_path = (output_dir / f"{audio_id}.wav").resolve()
        if output_path.parent != output_dir:
            raise ValueError("Generated audio path escaped its user folder")
        output_path.write_bytes(result.audio_bytes)
        with _jobs_lock:
            _jobs[task_id].update({
                "status": "completed",
                "audio_id": audio_id,
                "duration_seconds": result.duration_seconds,
                "chunks_count": chunks_count,
                "voice": voice,
                "speed": speed,
            })
    except Exception as exc:
        logger.exception("Story to Speech Kokoro synthesis failed")
        with _jobs_lock:
            _jobs[task_id].update({
                "status": "failed",
                "error": "Local Kokoro narration failed. Check that the Kokoro model and voice files are available.",
            })


@router.get("/jobs/{task_id}")
def get_story_speech_job(task_id: uuid.UUID, _user: User = Depends(current_user)):
    with _jobs_lock:
        job = _jobs.get(str(task_id))
        if not job or job.get("user_id") != str(_user.id):
            raise HTTPException(404, "Story narration task was not found.")
        result = dict(job)
    if result["status"] == "completed":
        return {
            "task_id": str(task_id),
            "status": "completed",
            "audio_url": f"/story-to-speech/audio/{result['audio_id']}",
            "duration_seconds": result["duration_seconds"],
            "chunks_count": result["chunks_count"],
            "voice": result["voice"],
            "speed": result["speed"],
        }
    return {"task_id": str(task_id), "status": result["status"], "error": result.get("error")}


@router.get("/audio/{audio_id}")
def get_story_speech_audio(audio_id: uuid.UUID, _user: User = Depends(current_user)):
    output_dir = (Path(settings.storage_dir) / "story_to_speech" / str(_user.id)).resolve()
    path = (output_dir / f"{audio_id}.wav").resolve()
    if path.parent != output_dir or not path.is_file():
        raise HTTPException(404, "Generated story audio was not found.")
    return FileResponse(
        path=str(path),
        media_type="audio/wav",
        filename="story-narration.wav",
        headers={"Cache-Control": "private, no-store", "Accept-Ranges": "bytes"},
    )
