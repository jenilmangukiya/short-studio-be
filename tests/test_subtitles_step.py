"""Unit and integration tests for the subtitles step (app/steps/subtitles.py).

Tests:
1. Data structures and export formats (WordTimestamp, SubtitleSegment, SubtitleResult, SRT, VTT).
2. Mock and Acoustic subtitle provider timestamp precision and monotonic progression.
3. Pipeline step preconditions (missing render step, missing voiceover step).
4. Full execution of generate_subtitles_step with filesystem artifact generation (.json, .vtt, .srt).
5. Pipeline ordering and rerun behavior (preserving video.output_path and upstream status).
6. FastAPI router endpoint (/videos/{video_id}/subtitles).
"""

from datetime import datetime, timezone
import json
from pathlib import Path
import uuid
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.config import settings
from app.db import Base
from app.models import Channel, User, Video, VideoStep
from app.pipeline import LEGACY_STEPS, STEPS, HANDLERS, init_steps, rerun_step
from app.schemas import CreativeDirectionOutput, ProtagonistConfig
from app.steps.script import ScriptOutput
from app.steps.subtitles import PipelineError, generate_subtitles_step
from app.subtitles import (
    BaseSubtitleProvider,
    SubtitleResult,
    SubtitleSegment,
    WordTimestamp,
    get_subtitle_provider,
)
from app.subtitles.acoustic import AcousticSubtitleProvider
from app.subtitles.mock import MockSubtitleProvider
from app.voiceover.mock import create_mock_wav


class DummyVideo:
    """Lightweight test video mock."""

    def __init__(self, video_id=None, output_path="/tmp/final.mp4"):
        self.id = video_id or uuid.uuid4()
        self.topic = "Why airplane windows have tiny holes"
        self.output_path = output_path


# ==============================================================================
# 1. Subtitle Data Structures & Exporters
# ==============================================================================


def test_word_timestamp_and_segment_serialization():
    w1 = WordTimestamp(text="Why", start=0.04, end=0.25, confidence=0.98)
    w2 = WordTimestamp(text="do", start=0.25, end=0.42, confidence=0.98)
    seg = SubtitleSegment(
        index=1,
        text="Why do",
        start=0.0,
        end=0.5,
        words=[w1, w2],
    )

    seg_dict = seg.to_dict()
    assert seg_dict["index"] == 1
    assert seg_dict["text"] == "Why do"
    assert seg_dict["start"] == 0.0
    assert seg_dict["end"] == 0.5
    assert len(seg_dict["words"]) == 2
    assert seg_dict["words"][0]["text"] == "Why"
    assert seg_dict["words"][0]["start"] == 0.04
    assert seg_dict["words"][0]["end"] == 0.25


def test_subtitle_result_srt_and_vtt_formatting():
    w1 = WordTimestamp(text="Why", start=1.5, end=1.8)
    seg1 = SubtitleSegment(
        index=1, text="Why airplane windows have holes.", start=1.0, end=3.5, words=[w1]
    )
    res = SubtitleResult(
        segments=[seg1],
        total_words=5,
        total_duration_seconds=3.5,
        provider="test",
        model="test-model",
    )

    srt = res.to_srt()
    assert "1" in srt
    assert "00:00:01,000 --> 00:00:03,500" in srt
    assert "Why airplane windows have holes." in srt

    vtt = res.to_vtt()
    assert vtt.startswith("WEBVTT")
    assert "00:00:01.000 --> 00:00:03.500" in vtt
    assert "Why airplane windows have holes." in vtt


# ==============================================================================
# 2. Providers: Mock & Acoustic Timing Precision
# ==============================================================================


def test_mock_subtitle_provider_generates_valid_timestamps():
    provider = MockSubtitleProvider()
    scenes = [
        {
            "index": 1,
            "narration": "Why do airplane windows need a tiny hole?",
            "duration_seconds": 3.0,
        },
        {
            "index": 2,
            "narration": "They balance the cabin pressure.",
            "duration_seconds": 2.5,
        },
    ]
    res = provider.generate(scenes)

    assert res.provider == "mock"
    assert len(res.segments) == 2
    assert res.total_words == 13
    assert res.total_duration_seconds == 5.5

    # Check strictly increasing timestamps
    for seg in res.segments:
        assert seg.start < seg.end
        prev_end = seg.start
        for w in seg.words:
            assert w.start >= prev_end
            assert w.end > w.start
            prev_end = w.end


def test_acoustic_subtitle_provider_with_continuous_audio(tmp_path, monkeypatch):
    import app.subtitles.acoustic as acoustic_mod

    cont_wav = tmp_path / "narration.wav"
    cont_wav.write_bytes(create_mock_wav(duration_seconds=3.5))

    def fake_vosk_align(audio_path, script_tokens, model_path=None):
        words = []
        t = 0.0
        step_dur = 3.5 / max(1, len(script_tokens))
        for tok in script_tokens:
            words.append(
                WordTimestamp(
                    text=tok,
                    start=round(t, 3),
                    end=round(t + step_dur * 0.9, 3),
                    confidence=0.99,
                )
            )
            t += step_dur
        return 3.5, words

    monkeypatch.setattr(acoustic_mod, "align_script_with_vosk", fake_vosk_align)

    scenes = [
        {
            "index": 1,
            "narration": "Why do airplane windows need a tiny hole?",
            "duration_seconds": 2.0,
        },
        {
            "index": 2,
            "narration": "They balance cabin pressure.",
            "duration_seconds": 1.5,
        },
    ]

    provider = AcousticSubtitleProvider()
    res = provider.generate(
        scenes, storage_root=tmp_path, continuous_audio_path=cont_wav
    )

    assert res.provider == "acoustic"
    assert res.timing_source == "forced_alignment"
    assert len(res.segments) == 2
    assert res.segments[0].start == 0.0
    assert res.segments[1].end <= 3.5

    # Word timestamps inside each segment must be strictly non-overlapping
    for seg in res.segments:
        for i in range(len(seg.words) - 1):
            assert seg.words[i].start < seg.words[i].end
            assert seg.words[i].end <= seg.words[i + 1].start + 0.001


def test_acoustic_subtitle_provider_rejects_missing_continuous_audio():
    """Provider explicitly rejects calls without continuous_audio_path (legacy per-scene alignment removed)."""
    from app.subtitles.base import SubtitleError

    scenes = [
        {
            "index": 1,
            "narration": "Pockets on jeans tore completely off.",
            "duration_seconds": 2.4,
        }
    ]
    provider = AcousticSubtitleProvider()
    with pytest.raises(SubtitleError) as exc_info:
        provider.generate(scenes, storage_root=Path("/nonexistent"))
    assert "Continuous narration WAV path is required" in str(exc_info.value)


# ==============================================================================
# 3. Pipeline Step Preconditions & Failure Handling
# ==============================================================================


def test_subtitles_step_requires_render_step():
    video = DummyVideo(output_path=None)
    prev = {
        "voiceover": {
            "audio_file": "vid/audio/narration.wav",
            "voiceover": {
                "audio_file": "vid/audio/narration.wav",
                "items": [{"index": 1, "status": "ok", "narration": "Test"}],
            },
        }
    }
    with pytest.raises(PipelineError) as exc_info:
        generate_subtitles_step(video, prev)
    assert "Video render step must be completed" in str(exc_info.value)


def test_subtitles_step_requires_voiceover_step():
    video = DummyVideo(output_path="/tmp/final.mp4")
    prev = {"render": {"video_path": "/tmp/final.mp4", "duration_seconds": 10.0}}
    with pytest.raises(PipelineError) as exc_info:
        generate_subtitles_step(video, prev)
    assert "Voiceover step must be completed" in str(exc_info.value)


def test_subtitles_step_requires_continuous_audio_file():
    video = DummyVideo(output_path="/tmp/final.mp4")
    prev = {
        "render": {"video_path": "/tmp/final.mp4", "duration_seconds": 2.0},
        "voiceover": {
            "voiceover": {
                "items": [
                    {
                        "index": 1,
                        "status": "ok",
                        "narration": "Missing audio_file",
                        "duration_seconds": 2.0,
                    }
                ]
            }
        },
    }
    with pytest.raises(PipelineError) as exc_info:
        generate_subtitles_step(video, prev)
    assert "Voiceover step must include continuous narration audio" in str(
        exc_info.value
    )


# ==============================================================================
# 4. Step Execution & Artifact Generation
# ==============================================================================


def test_generate_subtitles_step_full_execution(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    video_id = uuid.uuid4()
    video = DummyVideo(video_id=video_id, output_path=str(tmp_path / "final.mp4"))

    # Prepare continuous narration audio
    audio_dir = tmp_path / str(video_id) / "audio"
    audio_dir.mkdir(parents=True)
    narration_wav = audio_dir / "narration_12345678.wav"
    narration_wav.write_bytes(create_mock_wav(2.0))

    prev = {
        "render": {"video_path": str(tmp_path / "final.mp4"), "duration_seconds": 2.0},
        "voiceover": {
            "audio_file": f"{video_id}/audio/narration_12345678.wav",
            "voiceover": {
                "continuous": True,
                "audio_file": f"{video_id}/audio/narration_12345678.wav",
                "items": [
                    {
                        "index": 1,
                        "status": "ok",
                        "narration": "Why do airplane windows need a tiny hole?",
                        "duration_seconds": 2.0,
                    }
                ],
            },
        },
    }

    step = VideoStep(video_id=video_id, name="subtitles", position=5, status="running")
    result = generate_subtitles_step(
        video, prev, step=step, subtitle_provider=MockSubtitleProvider()
    )

    assert "subtitles" in result
    assert result["subtitles"]["total_words"] == 8
    assert result["subtitles"]["total_duration_seconds"] == 2.0
    assert len(result["subtitles"]["segments"]) == 1
    assert result["meta"]["task"] == "subtitles"

    # Verify artifacts on disk
    json_path = tmp_path / str(video_id) / "subtitles.json"
    vtt_path = tmp_path / str(video_id) / "subtitles.vtt"
    srt_path = tmp_path / str(video_id) / "subtitles.srt"

    assert json_path.is_file()
    assert vtt_path.is_file()
    assert srt_path.is_file()

    saved_json = json.loads(json_path.read_text(encoding="utf-8"))
    assert saved_json["total_words"] == 8
    assert "WEBVTT" in vtt_path.read_text(encoding="utf-8")


# ==============================================================================
# 5. Pipeline Ordering & Retry / Rerun Behavior
# ==============================================================================


def test_pipeline_steps_includes_subtitles_at_correct_position():
    assert "subtitles" in STEPS
    assert STEPS[-1] == "subtitles"
    assert "subtitles" in HANDLERS
    assert "subtitle" in HANDLERS


def test_rerun_subtitles_preserves_video_output_path():
    """Rerunning the subtitles step resets subtitles to pending without wiping video.output_path."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)

    with Session(engine) as session:
        user = User(email="test_sub@example.com", password_hash="hash")
        session.add(user)
        session.flush()

        channel = Channel(user_id=user.id, name="Everyday Mysteries")
        session.add(channel)
        session.flush()

        video = Video(
            channel_id=channel.id,
            topic="Submarine Cables",
            output_path="/storage/test_video.mp4",
            status="completed",
        )
        session.add(video)
        session.flush()

        # Initialize all 6 legacy steps
        init_steps(session, video, steps=LEGACY_STEPS)
        assert len(video.steps) == 6
        assert video.steps[4].name == "render"
        assert video.steps[5].name == "subtitles"

        # Mark all steps done
        for s in video.steps:
            s.status = "done"
        video.output_path = "/storage/test_video.mp4"
        session.commit()

        # Rerun subtitles step
        rerun_step(
            session, video, "subtitles", prompt="Regenerate timing with high precision"
        )

        # Check: subtitles is pending, upstream steps remain done, output_path is preserved!
        assert video.steps[5].status == "pending"
        assert video.steps[5].user_prompt == "Regenerate timing with high precision"
        assert video.steps[4].status == "done"  # render remains done!
        assert video.steps[3].status == "done"  # voiceover remains done!
        assert video.output_path == "/storage/test_video.mp4"  # preserved!


def test_rerun_render_invalidates_subtitles_and_video_output_path():
    """Rerunning render step invalidates output_path and marks downstream subtitles stale."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)

    with Session(engine) as session:
        user = User(email="test_render_rerun@example.com", password_hash="hash")
        session.add(user)
        session.flush()

        channel = Channel(user_id=user.id, name="Tech Facts")
        session.add(channel)
        session.flush()

        video = Video(
            channel_id=channel.id,
            topic="Airplane Windows",
            output_path="/storage/test_airplane.mp4",
            status="completed",
        )
        session.add(video)
        session.flush()

        init_steps(session, video, steps=LEGACY_STEPS)
        for s in video.steps:
            s.status = "done"
        video.output_path = "/storage/test_airplane.mp4"
        session.commit()

        # Rerun render
        rerun_step(session, video, "render", prompt=None)

        assert video.steps[4].status == "pending"  # render is pending
        assert video.steps[5].status == "stale"  # subtitles becomes stale
        assert (
            video.output_path is None
        )  # video output is invalidated because render is rerunning


def test_subtitle_result_ass_format():
    w1 = WordTimestamp(text="Why", start=0.04, end=0.25, confidence=0.98)
    w2 = WordTimestamp(text="do", start=0.25, end=0.42, confidence=0.98)
    w3 = WordTimestamp(text="airplanes", start=0.42, end=1.10, confidence=0.98)
    seg = SubtitleSegment(
        index=1,
        text="Why do airplanes",
        start=0.0,
        end=1.2,
        words=[w1, w2, w3],
    )
    res = SubtitleResult(
        segments=[seg],
        total_words=3,
        total_duration_seconds=1.2,
        provider="test",
        model="test",
    )

    ass_text = res.to_ass()
    assert "[Script Info]" in ass_text
    assert "PlayResX: 1080" in ass_text
    assert "PlayResY: 1920" in ass_text
    assert "[V4+ Styles]" in ass_text
    assert "[Events]" in ass_text
    assert r"{\c&H004DD3FC&}Why{\c&H00FFFFFF&} do airplanes" in ass_text
    assert r"Why {\c&H004DD3FC&}do{\c&H00FFFFFF&} airplanes" in ass_text
    assert r"Why do {\c&H004DD3FC&}airplanes{\c&H00FFFFFF&}" in ass_text
    assert "\\fscx" not in ass_text


def test_generate_subtitles_step_burns_captioned_video(tmp_path, monkeypatch):
    import subprocess

    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    video_id = uuid.uuid4()
    video_dir = tmp_path / str(video_id)
    video_dir.mkdir(parents=True)
    raw_mp4 = video_dir / "final_video.mp4"

    # Create a tiny 1-second silent MP4 test file using ffmpeg testsrc
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc=duration=1:size=1080x1920:rate=30",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=44100:cl=stereo",
        "-t",
        "1",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        str(raw_mp4),
    ]
    subprocess.run(
        cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    assert raw_mp4.is_file()

    video = DummyVideo(video_id=video_id, output_path=str(raw_mp4))

    audio_dir = video_dir / "audio"
    audio_dir.mkdir(parents=True)
    narration_wav = audio_dir / "narration_12345678.wav"
    narration_wav.write_bytes(create_mock_wav(1.0))

    prev = {
        "render": {"video_path": str(raw_mp4), "duration_seconds": 1.0},
        "voiceover": {
            "audio_file": f"{video_id}/audio/narration_12345678.wav",
            "voiceover": {
                "continuous": True,
                "audio_file": f"{video_id}/audio/narration_12345678.wav",
                "items": [
                    {
                        "index": 1,
                        "status": "ok",
                        "narration": "Why airplane windows?",
                        "duration_seconds": 1.0,
                    }
                ],
            },
        },
    }

    step = VideoStep(video_id=video_id, name="subtitles", position=5, status="running")
    result = generate_subtitles_step(
        video, prev, step=step, subtitle_provider=MockSubtitleProvider()
    )

    # Captioned video must exist and be recorded in output
    captioned_mp4 = video_dir / "final_video_captioned.mp4"
    assert captioned_mp4.is_file()
    assert captioned_mp4.stat().st_size > 0
    assert result["subtitles"]["captioned_video_path"] == str(captioned_mp4)
    assert result["captioned_video_path"] == str(captioned_mp4)
    # Original video is untouched
    assert raw_mp4.is_file()


def test_download_endpoint_captioned_and_original(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from app.routers.videos import download

    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    video_id = uuid.uuid4()
    video_dir = tmp_path / str(video_id)
    video_dir.mkdir(parents=True)

    raw_mp4 = video_dir / "final_video.mp4"
    raw_mp4.write_bytes(b"RAW_MP4_CONTENT")

    captioned_mp4 = video_dir / "final_video_captioned.mp4"
    captioned_mp4.write_bytes(b"CAPTIONED_MP4_CONTENT")

    video = DummyVideo(video_id=video_id, output_path=str(raw_mp4))

    # 1. Download captioned (default)
    resp_cap = download(video=video, captioned=True)
    assert resp_cap.path == str(captioned_mp4)
    assert "captioned" in resp_cap.filename

    # 2. Download original
    resp_orig = download(video=video, captioned=False)
    assert resp_orig.path == str(raw_mp4)
    assert "original" in resp_orig.filename

    # 3. Missing captioned MP4 raises 404 instead of silently serving uncaptioned MP4
    captioned_mp4.unlink()
    with pytest.raises(HTTPException) as exc_info:
        download(video=video, captioned=True)
    assert exc_info.value.status_code == 404
    assert "not available yet" in str(exc_info.value.detail).lower()


def test_download_endpoint_rejects_stale_or_regenerating_captioned_output(
    tmp_path, monkeypatch
):
    """Ensure download(captioned=True) never serves a stale final_video_captioned.mp4 after narration or subtitle changes."""
    from fastapi import HTTPException
    from app.pipeline import update_step_content
    from app.routers.videos import download

    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)

    with Session(engine) as session:
        user = User(email="test_stale_dl@example.com", password_hash="hash")
        session.add(user)
        session.flush()

        channel = Channel(user_id=user.id, name="Stale Check Channel")
        session.add(channel)
        session.flush()

        video = Video(
            channel_id=channel.id,
            topic="Stale Caption Guard",
            status="completed",
            duration_mode="manual",
            target_duration=60,
        )
        session.add(video)
        session.flush()

        video_dir = tmp_path / str(video.id)
        video_dir.mkdir(parents=True)
        raw_mp4 = video_dir / "final_video.mp4"
        raw_mp4.write_bytes(b"RAW_MP4_CONTENT")
        captioned_mp4 = video_dir / "final_video_captioned.mp4"
        captioned_mp4.write_bytes(b"OLD_CAPTIONED_MP4_CONTENT")
        video.output_path = str(raw_mp4)

        init_steps(session, video, steps=STEPS)
        for s in video.steps:
            s.status = "done"
            s.output = {"ok": True}
        old_narration = "Original narration. " + " ".join(["A clear detail changes what happens next." for _ in range(32)])
        script = ScriptOutput(
            title="Stale Caption Guard",
            hook="Original narration.",
            narration=old_narration,
        )
        direction = CreativeDirectionOutput(
            format_archetype="narrative_story",
            storytelling_angle="A small discovery changes the next decision.",
            central_thesis="A discovery changes what the character believes.",
            tone="curious",
            protagonist_config=ProtagonistConfig(
                human_presence="single", archetype_summary="A witness to the discovery."
            ),
            recommended_duration_seconds=60,
            resolved_target_duration=60,
            duration_rationale="Manual target fixture.",
        )
        video.steps[0].output = {
            "script": script.model_dump(),
            "creative_direction": direction.model_dump(),
            "warnings": [],
            "meta": {"provider": "mock", "model": "fixture"},
        }
        video.steps[6].output = {
            "subtitles": {
                "segments": [
                    {
                        "index": 1,
                        "text": "Original narration",
                        "start": 0.0,
                        "end": 1.0,
                        "words": [],
                    }
                ]
            },
            "captioned_video_path": str(captioned_mp4),
            "meta": {"captioned_burned": True},
        }
        session.commit()

        # When all steps are done, captioned download succeeds
        resp_ok = download(video=video, captioned=True)
        assert resp_ok.path == str(captioned_mp4)

        # Edit the unified package -> all downstream stages, including subtitles, become stale.
        new_narration = "Original narration. " + " ".join(["A new clue changes the outcome." for _ in range(34)])
        update_step_content(
            session,
            video,
            "creative",
            {
                "script": {"narration": new_narration},
                "creative_direction": {"storytelling_angle": "A new clue changes the outcome."},
            },
            "Revise narration",
        )
        assert video.steps[6].status == "stale"

        # Old captioned_mp4 still exists on disk, but download(captioned=True) must reject it as outdated (409)
        with pytest.raises(HTTPException) as exc_stale:
            download(video=video, captioned=True)
        assert exc_stale.value.status_code == 409
        assert "outdated" in str(exc_stale.value.detail).lower()

        # Reset all upstream steps to done, and test inline-editing subtitles directly
        for s in video.steps[:6]:
            s.status = "done"
        video.output_path = str(raw_mp4)
        video.steps[6].status = "done"
        video.steps[6].output["meta"]["captioned_burned"] = True
        session.commit()

        update_step_content(
            session,
            video,
            "subtitles",
            {
                "subtitles": {
                    "segments": [
                        {
                            "index": 1,
                            "text": "Edited subtitle text",
                            "start": 0.0,
                            "end": 1.0,
                            "words": [],
                        }
                    ]
                }
            },
            "Edit subtitle text",
        )
        assert video.steps[6].status == "stale"
        assert video.steps[6].output["meta"]["captioned_burned"] is False

        with pytest.raises(HTTPException) as exc_sub_stale:
            download(video=video, captioned=True)
        assert exc_sub_stale.value.status_code == 409

        # While subtitles is actively regenerating (status='running'), download returns 404 not available yet
        video.steps[5].status = "running"
        session.commit()
        with pytest.raises(HTTPException) as exc_running:
            download(video=video, captioned=True)
        assert exc_running.value.status_code == 404
        assert "not available yet" in str(exc_running.value.detail).lower()


# ==============================================================================
# 6. Continuous Narration Forced Alignment, Caching, & Caption Grouping Tests
# ==============================================================================


def test_word_alignment_output_and_monotonic_timestamps():
    """Verify map_recognized_words_to_script preserves exact punctuation and produces monotonic timestamps."""
    from app.subtitles.acoustic import (
        _extract_display_tokens,
        map_recognized_words_to_script,
    )

    narration = "Why does watching someone yawn, make you yawn? It's a social cue!"
    tokens = _extract_display_tokens(narration)
    assert tokens == [
        "Why",
        "does",
        "watching",
        "someone",
        "yawn,",
        "make",
        "you",
        "yawn?",
        "It's",
        "a",
        "social",
        "cue!",
    ]

    # Simulate recognized words including a morphological diff ('yawn' vs 'yawns') and homophone ('queue' vs 'cue')
    recognized = [
        {"word": "why", "start": 0.03, "end": 0.18, "conf": 1.0},
        {"word": "does", "start": 0.18, "end": 0.33, "conf": 1.0},
        {"word": "watching", "start": 0.33, "end": 0.75, "conf": 1.0},
        {"word": "someone", "start": 0.75, "end": 1.05, "conf": 1.0},
        {"word": "yawn", "start": 1.05, "end": 1.35, "conf": 1.0},
        {"word": "make", "start": 1.35, "end": 1.59, "conf": 1.0},
        {"word": "you", "start": 1.59, "end": 1.71, "conf": 1.0},
        {"word": "yawn", "start": 1.71, "end": 2.13, "conf": 1.0},
        {"word": "it's", "start": 2.40, "end": 2.60, "conf": 1.0},
        {"word": "a", "start": 2.60, "end": 2.70, "conf": 1.0},
        {"word": "social", "start": 2.70, "end": 3.10, "conf": 1.0},
        {"word": "queue", "start": 3.10, "end": 3.55, "conf": 0.96},
    ]

    aligned = map_recognized_words_to_script(tokens, recognized, audio_duration=3.65)
    assert len(aligned) == len(tokens)
    # Original words and punctuation are preserved
    assert [w.text for w in aligned] == tokens
    # Exact acoustic timestamps transferred
    assert aligned[4].text == "yawn,"
    assert aligned[4].start == 1.05
    assert aligned[4].end == 1.35
    assert aligned[7].text == "yawn?"
    assert aligned[7].start == 1.71
    assert aligned[7].end == 2.13
    assert aligned[-1].text == "cue!"
    assert aligned[-1].start == 3.10
    assert aligned[-1].end == 3.55

    # Strictly monotonic and valid start/end bounds
    prev_end = 0.0
    for w in aligned:
        assert w.start >= prev_end
        assert w.end > w.start
        assert w.end <= 3.65
        prev_end = w.end


def test_caption_grouping_respects_sentence_boundaries_and_pauses():
    """Verify _partition_words_into_captions splits on sentence punctuation and acoustic pauses."""
    from app.subtitles.types import _partition_words_into_captions

    words = [
        WordTimestamp("that", 8.00, 8.20),
        WordTimestamp("spreads", 8.20, 8.55),
        WordTimestamp("this", 8.55, 8.75),
        WordTimestamp("way.", 8.75, 9.10),
        # Sentence boundary + pause before "The"
        WordTimestamp("The", 9.45, 9.60),
        WordTimestamp("effect", 9.60, 9.95),
        WordTimestamp("is", 9.95, 10.10),
        WordTimestamp("called", 10.10, 10.45),
        WordTimestamp("contagious", 10.45, 11.05),
        WordTimestamp("yawning.", 11.05, 11.55),
    ]

    groups = _partition_words_into_captions(
        words, max_words=4, max_chars=28, pause_threshold=0.28
    )
    group_texts = [" ".join(w.text for w in g) for g in groups]

    # Must break right after "way." so "way. The effect is" never happens!
    assert group_texts[0] == "that spreads this way."
    assert not any("way. The" in gt for gt in group_texts)

    # Check ASS output never overlaps dialogue events
    seg = SubtitleSegment(
        index=1, text=" ".join(w.text for w in words), start=8.0, end=11.6, words=words
    )
    res = SubtitleResult(
        segments=[seg],
        total_words=len(words),
        total_duration_seconds=11.6,
        provider="acoustic",
        model="test",
    )
    ass_lines = [
        line for line in res.to_ass().splitlines() if line.startswith("Dialogue: 1,")
    ]
    assert len(ass_lines) == len(words)


def test_continuous_narration_forced_alignment_and_caching(tmp_path, monkeypatch):
    """Test continuous narration alignment, cache reuse, and cache invalidation when script changes."""
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    video_id = uuid.uuid4()
    video_dir = tmp_path / str(video_id)
    audio_dir = video_dir / "audio"
    audio_dir.mkdir(parents=True)

    cont_wav = audio_dir / "narration_abc12345.wav"
    cont_wav.write_bytes(create_mock_wav(3.0))

    raw_mp4 = video_dir / "final_video.mp4"
    raw_mp4.write_bytes(b"DUMMY")
    video = DummyVideo(video_id=video_id, output_path=None)

    call_counter = {"count": 0}

    def fake_vosk_align(audio_path, script_tokens, model_path=None):
        call_counter["count"] += 1
        words = []
        t = 0.05
        step_dur = 2.8 / max(1, len(script_tokens))
        for tok in script_tokens:
            words.append(
                WordTimestamp(
                    text=tok,
                    start=round(t, 3),
                    end=round(t + step_dur * 0.85, 3),
                    confidence=0.99,
                )
            )
            t += step_dur
        return 3.0, words

    import app.subtitles.acoustic as acoustic_mod

    monkeypatch.setattr(acoustic_mod, "align_script_with_vosk", fake_vosk_align)

    prev = {
        "render": {"video_path": str(raw_mp4), "duration_seconds": 3.0},
        "voiceover": {
            "audio_file": f"{video_id}/audio/narration_abc12345.wav",
            "narration_script": "Why do we yawn? Because others yawn.",
            "audio_hash": "abc12345",
            "voiceover": {
                "continuous": True,
                "audio_file": f"{video_id}/audio/narration_abc12345.wav",
                "narration_script": "Why do we yawn? Because others yawn.",
                "audio_hash": "abc12345",
                "items": [
                    {
                        "index": 1,
                        "status": "ok",
                        "narration": "Why do we yawn?",
                        "duration_seconds": 1.0,
                    },
                    {
                        "index": 2,
                        "status": "ok",
                        "narration": "Because others yawn.",
                        "duration_seconds": 2.0,
                    },
                ],
            },
        },
    }

    provider = AcousticSubtitleProvider()
    out1 = generate_subtitles_step(video, prev, subtitle_provider=provider)
    assert call_counter["count"] == 1
    assert out1["subtitles"]["timing_source"] == "forced_alignment"
    assert out1["subtitles"]["reused"] is False
    assert out1["subtitles"]["total_words"] == 7

    # Second run with identical narration and audio must reuse cached alignment without calling Vosk
    out2 = generate_subtitles_step(video, prev, subtitle_provider=provider)
    assert call_counter["count"] == 1
    assert out2["subtitles"]["reused"] is True
    assert out2["subtitles"]["alignment_hash"] == out1["subtitles"]["alignment_hash"]

    # Third run after narration text changes must invalidate cache and re-align
    prev["voiceover"]["narration_script"] = "Why do we yawn? It is contagious."
    prev["voiceover"]["voiceover"]["items"][1]["narration"] = "It is contagious."
    out3 = generate_subtitles_step(video, prev, subtitle_provider=provider)
    assert call_counter["count"] == 2
    assert out3["subtitles"]["reused"] is False
    assert out3["subtitles"]["alignment_hash"] != out1["subtitles"]["alignment_hash"]


def test_continuous_alignment_failure_handled_explicitly(tmp_path, monkeypatch):
    """If continuous audio is missing or alignment fails, raise PipelineError explicitly without fake proportional labeling."""
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    video_id = uuid.uuid4()
    video = DummyVideo(video_id=video_id, output_path="/tmp/final.mp4")

    prev = {
        "render": {"video_path": "/tmp/final.mp4", "duration_seconds": 3.0},
        "voiceover": {
            "audio_file": f"{video_id}/audio/missing_narration.wav",
            "voiceover": {
                "items": [
                    {
                        "index": 1,
                        "status": "ok",
                        "narration": "Hello world.",
                        "duration_seconds": 3.0,
                    }
                ]
            },
        },
    }

    with pytest.raises(PipelineError) as exc_info:
        generate_subtitles_step(
            video, prev, subtitle_provider=AcousticSubtitleProvider()
        )
    assert "Continuous narration WAV" in str(exc_info.value)


def test_real_continuous_wav_vosk_alignment_integration():
    """Integration test aligning the existing real Kokoro-generated continuous WAV with local Vosk."""
    wav_path = Path(
        "storage/032a2c95-0052-4efa-9423-fe7fbbfe5fc5/audio/narration_f1166385.wav"
    )
    if not wav_path.is_file():
        pytest.skip("Real continuous narration WAV not present in storage")

    scenes = [
        {"index": 1, "narration": "Why does watching someone yawn make you yawn?"},
        {
            "index": 2,
            "narration": "Your brain can automatically copy a movement it sees, and yawning is one action",
        },
    ]
    provider = AcousticSubtitleProvider()
    res = provider.generate(scenes=scenes, continuous_audio_path=wav_path)

    assert res.timing_source == "forced_alignment"
    assert res.total_words == 22
    # In actual audio, "yawn?" at end of scene 1 finishes around 2.13s (not 2.786s estimated)
    s1_end = res.segments[0].words[-1].end
    assert 1.8 <= s1_end <= 2.35
    # Scene 2 "Your" starts around 2.55s after the natural sentence pause
    s2_start = res.segments[1].words[0].start
    assert 2.4 <= s2_start <= 2.7


@pytest.mark.parametrize(
    "narration, expected",
    [
        ("It cost $5 and 50% more.", ["It", "cost", "$5", "and", "50%", "more."]),
        (
            "He ran 3.5 miles in 1,000 days.",
            ["He", "ran", "3.5", "miles", "in", "1,000", "days."],
        ),
        ("Meet at 5 p.m. today.", ["Meet", "at", "5", "p.m.", "today."]),
        ("A well-known U.S. town", ["A", "well-known", "U.S.", "town"]),
        ("“Stop!” she said (twice).", ["Stop!", "she", "said", "twice."]),
        ('He said "go", then left.', ["He", "said", "go,", "then", "left."]),
        ("It’s late — very late", ["It's", "late—", "very", "late"]),
        ("One word—next word", ["One", "word—", "next", "word"]),
        ("From 1939–1945 only", ["From", "1939–1945", "only"]),
        ("Wait...what", ["Wait...", "what"]),
    ],
)
def test_display_tokens_keep_numbers_symbols_and_short_forms(narration, expected):
    from app.subtitles.acoustic import _extract_display_tokens

    assert _extract_display_tokens(narration) == expected


def test_decimal_number_covers_all_its_spoken_words():
    from app.subtitles.acoustic import map_recognized_words_to_script

    spoken = ["he", "ran", "three", "point", "five", "miles", "today"]
    recognized = [
        {"word": w, "start": i * 0.3, "end": (i + 1) * 0.3} for i, w in enumerate(spoken)
    ]
    aligned = map_recognized_words_to_script(
        ["He", "ran", "3.5", "miles", "today."], recognized, audio_duration=2.2
    )
    assert aligned[2].text == "3.5"
    assert (aligned[2].start, aligned[2].end) == (0.6, 1.5)


_CAPTION_CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "caption_grouping.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("case", _CAPTION_CASES, ids=lambda case: case["name"])
def test_caption_grouping_matches_shared_cases(case):
    """The frontend and Skia tests check the same file, so the preview matches the final video."""
    from app.subtitles.styles import get_subtitle_style
    from app.subtitles.types import build_timed_captions

    segments = [
        SubtitleSegment(
            index=i,
            text=" ".join(w[0] for w in words),
            start=words[0][1],
            end=words[-1][2],
            words=[WordTimestamp(*w) for w in words],
        )
        for i, words in enumerate(case["scenes"], 1)
    ]
    captions = build_timed_captions(segments, case["total"], get_subtitle_style(case["style"]))
    actual = [[" ".join(w.text for w in c.words), round(c.start, 3), round(c.end, 3)] for c in captions]
    assert actual == case["expected"]
    assert all(a.end <= b.start for a, b in zip(captions, captions[1:]))
