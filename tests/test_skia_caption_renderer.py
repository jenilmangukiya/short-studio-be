"""Integration points for the opt-in Skia caption renderer."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import uuid

import pytest
from app.config import Settings, settings
from app.steps import subtitles as subtitles_step
from app.subtitles.mock import MockSubtitleProvider
from app.voiceover.mock import create_mock_wav


class _Video:
    def __init__(self, video_id, output_path):
        self.id = video_id
        self.output_path = output_path
        self.topic = "A short caption renderer test"
        self.steps = []
        self.visual_style_id = None
        self.visual_style_snapshot = None


def test_skia_renderer_is_opt_in_and_legacy_remains_default():
    assert Settings.model_fields["subtitle_renderer"].default == "ffmpeg_ass"


def test_subtitles_step_can_use_skia_without_realigning_or_mutating_source(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    monkeypatch.setattr(settings, "subtitle_renderer", "skia_canvas")
    video_id = uuid.uuid4()
    source = tmp_path / "rendered.mp4"
    source.write_bytes(b"unchanged source video")
    source_hash = source.read_bytes()
    video = _Video(video_id, str(source))

    narration = tmp_path / str(video_id) / "audio" / "narration.wav"
    narration.parent.mkdir(parents=True)
    narration.write_bytes(create_mock_wav(2.0))
    previous = {
        "render": {"video_path": str(source), "duration_seconds": 2.0},
        "voiceover": {
            "audio_file": f"{video_id}/audio/narration.wav",
            "narration_script": "Why does a short subtitle test render?",
            "voiceover": {
                "audio_file": f"{video_id}/audio/narration.wav",
                "items": [{"index": 1, "status": "ok", "narration": "Why does a short subtitle test render?"}],
            },
        },
    }
    calls = []

    def fake_skia_renderer(*, input_video, captions_json, output_video, metrics_path, timeout_seconds):
        captions = json.loads(captions_json.read_text(encoding="utf-8"))
        assert input_video == source
        assert captions["style"] == "clean_cinematic"
        assert timeout_seconds >= 300
        output_video.write_bytes(b"isolated Skia caption render")
        calls.append(captions)
        return {"renderer": "@napi-rs/canvas Skia", "frames": 60, "reusedFrames": 20}

    monkeypatch.setattr(subtitles_step, "_render_skia_captions", fake_skia_renderer)
    result = subtitles_step.generate_subtitles_step(
        video, previous, subtitle_provider=MockSubtitleProvider()
    )

    assert len(calls) == 1
    assert source.read_bytes() == source_hash
    assert result["meta"]["caption_renderer"] == "skia_canvas"
    assert result["meta"]["caption_render_metrics"]["frames"] == 60
    assert result["meta"]["captioned_burned"] is True
    assert Path(result["captioned_video_path"]).read_bytes() == b"isolated Skia caption render"
    assert not list((tmp_path / str(video_id)).glob("tmp_caption*.json"))


@pytest.mark.parametrize("style", ["clean_cinematic", "remotion_neon", "dynamic_highlight", "big_story"])
def test_native_renderer_outputs_each_style_and_copies_audio(tmp_path, style):
    node = shutil.which("node")
    ffmpeg = shutil.which("ffmpeg")
    if not node or not ffmpeg:
        pytest.skip("Skia renderer integration requires Node.js and FFmpeg")
    package_check = subprocess.run(
        [node, "-e", "import('@napi-rs/canvas')"],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
    )
    if package_check.returncode:
        pytest.skip("Install backend npm dependencies with npm ci to exercise Skia")

    repo = Path(__file__).resolve().parents[1]
    source = tmp_path / "source.mp4"
    subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc=size=360x640:rate=30",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
         "-t", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(source)],
        check=True, capture_output=True,
    )
    captions = {
        "style": style, "total_duration_seconds": 2.0,
        "segments": [{"index": 1, "start": 0.1, "end": 1.9, "text": "Words animate cleanly.",
                       "words": [{"text": "Words", "start": 0.2, "end": 0.65},
                                 {"text": "animate", "start": 0.66, "end": 1.2},
                                 {"text": "cleanly.", "start": 1.21, "end": 1.7}]}],
    }
    captions_path = tmp_path / "captions.json"
    output = tmp_path / "captioned.mp4"
    metrics_path = tmp_path / "metrics.json"
    captions_path.write_text(json.dumps(captions), encoding="utf-8")
    metrics = subtitles_step._render_skia_captions(
        input_video=source,
        captions_json=captions_path,
        output_video=output,
        metrics_path=metrics_path,
        timeout_seconds=60,
    )
    assert metrics["style"] == style
    assert metrics["frames"] == 60
    assert metrics["renderedStates"] + metrics["reusedFrames"] == 60
    assert metrics["layoutCacheEntries"] > 0
    assert output.is_file() and output.stat().st_size > 0

    def audio_stream_hash(path: Path) -> str:
        return subprocess.check_output(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(path),
             "-map", "0:a:0", "-c", "copy", "-f", "streamhash", "-hash", "sha256", "-"],
            text=True,
        ).strip()

    assert audio_stream_hash(output) == audio_stream_hash(source)
