"""Automated unit and integration tests for Stage 4.9: Audio Pacing & Atmosphere.

Tests:
1. Configurable Kokoro speech speed with backward-compatible 1.0 fallback.
2. Speed validation and safe handling of invalid/out-of-range configurations.
3. Optional background music resolution, format validation (.mp3 and .wav), and error handling.
4. FFmpeg sidechain ducking command construction, filter graph signal flow, and peak limiter.
5. Audio mix preservation between master and captioned outputs (-c:a copy).
6. Backward compatibility for videos without background music.
"""

from pathlib import Path
import subprocess
from unittest.mock import MagicMock, patch
import uuid
import pytest

from app.audio.catalog import AudioLibraryCatalog
from app.audio.inspector import compute_file_checksum
from app.audio.planning import (
    AudioIntention,
    AudioPlaybackIntent,
    AudioTimingAnchor,
    ResolvedAudioItem,
    ResolvedAudioPlan,
    ResolvedPlaybackPlan,
)
from app.audio.types import (
    AudioAsset,
    AudioLicense,
    AudioLoudness,
    AudioTechnicalMetadata,
)
from app.config import settings
from app.images.mock import create_solid_png
from app.models import Channel, Video, VideoStep
from app.pipeline import h_render, h_voiceover
from app.steps.render import (
    PipelineError as RenderPipelineError,
    build_audio_mux_command,
    generate_render_step,
)
from app.steps.voiceover import (
    PipelineError as VoiceoverPipelineError,
    generate_voiceover_step,
)
from app.voiceover import (
    MockVoiceoverProvider,
    create_mock_wav,
    validate_voiceover_speed,
)


# ==============================================================================
# Test Fixtures & Dummies
# ==============================================================================

class DummyChannel:
    def __init__(self, voice=None, voice_speed=None, settings_dict=None):
        self.settings = dict(settings_dict or {})
        if voice:
            self.settings["voice"] = voice
        if voice_speed is not None:
            self.settings["voice_speed"] = voice_speed


class DummyVideo:
    def __init__(self, video_id=None, channel=None):
        self.id = video_id or uuid.uuid4()
        self.topic = "Why Airplane Windows Have Tiny Holes"
        self.channel = channel
        self.output_path = None


class DummyStep:
    def __init__(self, name="voiceover", user_prompt=None, output=None, status="pending"):
        self.name = name
        self.user_prompt = user_prompt
        self.output = output
        self.status = status


def _make_storyboard_prev(scene_count: int = 2) -> dict:
    scenes = []
    for i in range(1, scene_count + 1):
        scenes.append({
            "index": i,
            "scene_id": f"scene_{i}",
            "narration": f"This is scene {i} narration explaining how pressure shifts in the air.",
            "est_seconds": 2.5,
        })
    return {"storyboard": {"storyboard": {"scenes": scenes}}}


# ==============================================================================
# 1. Narration Speed Tests
# ==============================================================================

def test_validate_voiceover_speed_helper():
    """Verify validation helper handles normal, boundary, and invalid inputs."""
    # Normal values
    assert validate_voiceover_speed(1.0) == 1.0
    assert validate_voiceover_speed(0.94) == 0.94
    assert validate_voiceover_speed(0.5) == 0.5
    assert validate_voiceover_speed(2.0) == 2.0
    assert validate_voiceover_speed("0.94") == 0.94

    # None falls back to provided default
    assert validate_voiceover_speed(None, fallback=1.0) == 1.0
    assert validate_voiceover_speed(None, fallback=None) is None

    # Out of range (< 0.5 or > 2.0) falls back
    assert validate_voiceover_speed(0.2, fallback=1.0) == 1.0
    assert validate_voiceover_speed(2.5, fallback=1.0) == 1.0
    assert validate_voiceover_speed(-1.0, fallback=1.0) == 1.0

    # Non-numeric or non-finite inputs fall back
    assert validate_voiceover_speed("fast", fallback=1.0) == 1.0
    assert validate_voiceover_speed(float("nan"), fallback=1.0) == 1.0
    assert validate_voiceover_speed(float("inf"), fallback=1.0) == 1.0


def test_default_speed_is_1_0_when_not_configured(tmp_path, monkeypatch):
    """Default speech speed remains 1.0 when not explicitly set."""
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    monkeypatch.setattr(settings, "voiceover_default_speed", 1.0)

    video = DummyVideo(channel=DummyChannel())
    prev = _make_storyboard_prev()
    provider = MockVoiceoverProvider()

    res = generate_voiceover_step(video, prev, step=None, voiceover_provider=provider)

    assert res["meta"]["speed"] == 1.0
    assert res["voiceover"]["speed"] == 1.0


def test_configured_speed_0_94_reaches_voiceover_step_and_metadata(tmp_path, monkeypatch):
    """Configuring voice_speed=0.94 reaches voiceover step and is recorded in metadata."""
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))

    # Test via channel settings
    video = DummyVideo(channel=DummyChannel(voice_speed=0.94))
    prev = _make_storyboard_prev()
    provider = MockVoiceoverProvider()

    res = generate_voiceover_step(video, prev, step=None, voiceover_provider=provider)

    assert res["meta"]["speed"] == 0.94
    assert res["voiceover"]["speed"] == 0.94
    assert res["warnings"] == []


def test_configured_speed_via_global_settings(tmp_path, monkeypatch):
    """Configuring voiceover_default_speed in settings acts as the fallback default."""
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    monkeypatch.setattr(settings, "voiceover_default_speed", 0.94)

    video = DummyVideo(channel=DummyChannel())
    prev = _make_storyboard_prev()
    provider = MockVoiceoverProvider()

    res = generate_voiceover_step(video, prev, step=None, voiceover_provider=provider)

    assert res["meta"]["speed"] == 0.94
    assert res["voiceover"]["speed"] == 0.94


def test_invalid_channel_speed_falls_back_safely_with_warning(tmp_path, monkeypatch):
    """Invalid speed string or out-of-range value in channel settings safely falls back with a warning."""
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    monkeypatch.setattr(settings, "voiceover_default_speed", 1.0)

    video = DummyVideo(channel=DummyChannel(voice_speed="unrealistic_speed"))
    prev = _make_storyboard_prev()
    provider = MockVoiceoverProvider()

    res = generate_voiceover_step(video, prev, step=None, voiceover_provider=provider)

    assert res["meta"]["speed"] == 1.0
    assert any("Invalid voice_speed" in w for w in res["warnings"])


# ==============================================================================
# 2. Canonical Audio Muxing & Legacy Removal Verification
# ==============================================================================

def test_legacy_single_track_music_settings_removed():
    """Obsolete single-track background music config fields are removed in Phase 3D.3."""
    for legacy_attr in (
        "render_music_enabled",
        "render_music_path",
        "render_music_idle_volume",
        "render_music_duck_ratio",
        "render_music_duck_threshold",
        "render_music_attack_ms",
        "render_music_release_ms",
    ):
        assert not hasattr(settings, legacy_attr)


def test_ffmpeg_mux_command_construction():
    """Canonical mux command pairs video copy with 44.1 kHz stereo 192k AAC audio."""
    temp_vid = Path("/tmp/temp_video.mp4")
    audio_wav = Path("/tmp/soundtrack.wav")
    final_mp4 = Path("/tmp/final.mp4")

    cmd = build_audio_mux_command(
        temp_video_mp4=temp_vid,
        continuous_audio_abs=audio_wav,
        temp_final_mp4=final_mp4,
    )

    assert "-i" in cmd
    assert cmd[cmd.index("-i") + 1] == str(temp_vid)
    assert cmd[cmd.index("-i", cmd.index(str(temp_vid)) + 1) + 1] == str(audio_wav)
    assert "-stream_loop" not in cmd
    assert "-map" in cmd
    assert "0:v" in cmd
    assert "1:a" in cmd
    assert "-c:v" in cmd and "copy" in cmd
    assert "-c:a" in cmd and "aac" in cmd
    assert "-ar" in cmd and "44100" in cmd
    assert "-ac" in cmd and "2" in cmd
    assert "-af" in cmd and "apad" in cmd
    assert "-shortest" in cmd
    assert "-movflags" in cmd and "+faststart" in cmd


# ==============================================================================
# 3. End-to-End Render Integration (Canonical Multi-Bus Soundtrack via ResolvedAudioPlan)
# ==============================================================================

def test_render_step_with_canonical_resolved_audio_plan_integration(tmp_path, monkeypatch):
    """Run local FFmpeg integration test rendering a mini video with canonical Phase 3D.3 mixed audio."""
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    monkeypatch.setattr(settings, "render_fps", 30)

    video = DummyVideo()
    video_dir = tmp_path / str(video.id)
    video_dir.mkdir(parents=True, exist_ok=True)

    # 1. Create synthetic scene image & narration WAV (1.5s)
    img1_rel = f"{video.id}/scene_01.png"
    (tmp_path / img1_rel).write_bytes(create_solid_png(1080, 1920, 30, 40, 50))
    narr_rel = f"{video.id}/narration.wav"
    (tmp_path / narr_rel).write_bytes(create_mock_wav(1.5, 24000))

    # 2. Register an eligible music track in an isolated temp audio catalog
    lib_dir = tmp_path / "audio_lib"
    cat = AudioLibraryCatalog(lib_dir)
    music_rel = "music/test_pad.wav"
    music_abs = lib_dir / music_rel
    music_abs.parent.mkdir(parents=True, exist_ok=True)
    music_abs.write_bytes(create_mock_wav(2.0, 44100, frequency=220.0))
    music_asset = AudioAsset(
        id="music_test_pad",
        name="Test Pad",
        asset_type="music",
        description="Synthetic background pad",
        tags=["ambient", "music"],
        moods=["calm"],
        technical=AudioTechnicalMetadata(
            path=music_rel,
            format="wav",
            duration_seconds=2.0,
            sample_rate=44100,
            channels=1,
            file_size_bytes=music_abs.stat().st_size,
            checksum=compute_file_checksum(music_abs),
            loudness=AudioLoudness(integrated_lufs=-18.0, rms_dbfs=-19.0, sample_peak_dbfs=-6.0, true_peak_dbtp=-6.0),
        ),
        license=AudioLicense(
            acquisition_method="manual",
            source_provider="test_fixture",
            license_id="CC0-1.0",
            commercial_use_allowed=True,
            attribution_required=False,
            verification_status="verified",
            verification_date="2026-12-02",
        ),
    )
    cat.register_asset(music_asset, check_file_on_disk=True)

    resolved_plan = ResolvedAudioPlan(
        items=[
            ResolvedAudioItem(
                intention=AudioIntention(
                    intention_id="bg_music",
                    asset_type="music",
                    description="Calm background pad",
                    anchor=AudioTimingAnchor(kind="entire_video"),
                    playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor", fade_in_seconds=0.1, fade_out_seconds=0.2),
                    prominence="subtle",
                ),
                status="resolved",
                selected_asset_id=music_asset.id,
                selected_asset_path=music_asset.technical.path,
                selected_asset_checksum=music_asset.technical.checksum,
                selected_asset_duration_seconds=2.0,
                playback_plan=ResolvedPlaybackPlan(
                    behavior="continuous",
                    duration_mode="match_anchor",
                    fade_in_seconds=0.1,
                    fade_out_seconds=0.2,
                    prominence="subtle",
                ),
            )
        ]
    )

    prev = {
        "storyboard": {
            "storyboard": {
                "scenes": [
                    {
                        "index": 1,
                        "shot_type": "medium",
                        "visual_beats": [
                            {"id": "beat_1_1", "order": 1, "motion": {"movement": "push_in", "intensity": "subtle"}}
                        ],
                    }
                ],
                "resolved_audio_plan": resolved_plan.model_dump(),
            }
        },
        "images": {
            "images": {
                "items": [{"index": 1, "status": "ok", "file": img1_rel}]
            }
        },
        "voiceover": {
            "audio_file": narr_rel,
            "voiceover": {
                "items": [
                    {
                        "index": 1,
                        "status": "ok",
                        "duration_seconds": 1.5,
                        "visual_beats": [
                            {"id": "beat_1_1", "order": 1, "start_time": 0.0, "end_time": 1.5}
                        ],
                    }
                ]
            },
        },
    }

    res = generate_render_step(
        video=video,
        prev=prev,
        step=None,
        audio_catalog=cat,
    )

    final_video = Path(res["video_path"])
    assert final_video.is_file()
    assert res["render"]["audio_source"] == "mixed_soundtrack"
    assert res["render"]["audio_mix"]["status"] == "mixed"
    assert res["render"]["audio_mix"]["mixed_count"] == 1
    assert res["render"]["audio_mix"]["final_encoded_measurements"] is not None
    assert res["meta"]["audio_mix"]["status"] == "mixed"

    import json
    probe = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "stream=codec_type,codec_name,channels,sample_rate:format=duration",
            "-of", "json",
            str(final_video),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    data = json.loads(probe.stdout)

    v_stream = next((s for s in data["streams"] if s["codec_type"] == "video"), None)
    a_stream = next((s for s in data["streams"] if s["codec_type"] == "audio"), None)
    assert v_stream is not None and v_stream["codec_name"] == "h264"
    assert a_stream is not None and a_stream["codec_name"] == "aac"
    assert a_stream["channels"] == 2
    assert a_stream["sample_rate"] == "44100"

    dur = float(data["format"]["duration"])
    assert 1.4 <= dur <= 1.7

