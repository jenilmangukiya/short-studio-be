"""Real-FFmpeg regression suite for Phase 3G.2B.1: Lossless Audio Remux Correction.

Covers:
1. Real FFmpeg dual remux (uncaptioned + captioned) across multiple 30 FPS frame counts spanning
   AAC-LC 1024-sample quantization boundaries (30, 31, 32, 61, 91 frames — equal and AAC-slightly-shorter).
2. Explicit verification of AAC slightly shorter (-19ms) and slightly longer (+30ms) than video.
3. Exact reproduction of the Endurance 3,106-frame / 103.5333s final-frame truncation with `-shortest`
   vs bit-exact preservation with corrected `AudioRemuxService` (strictly read-only in tmp_path).
4. Strict rejection of significant audio duration mismatches (underflow > 35ms, overflow > 50ms)
   and proof that failed verification leaves existing authoritative artifacts completely untouched.
"""

from __future__ import annotations

import math
from pathlib import Path
import subprocess
import wave

import numpy as np
import pytest

from app.audio.catalog import AudioLibraryCatalog
from app.audio.inspector import compute_file_checksum
from app.audio.planning import (
    AudioIntention,
    AudioPlaybackIntent,
    AudioTimingAnchor,
    ResolvedAudioPlan,
)
from app.audio.remux import (
    AudioRemuxService,
    REMUX_AUDIO_MAX_OVERFLOW_SECONDS,
    REMUX_AUDIO_MAX_UNDERFLOW_SECONDS,
    REMUX_AV_START_TOLERANCE_SECONDS,
    REMUX_VIDEO_DURATION_TOLERANCE_SECONDS,
    build_render_visual_provenance,
    build_subtitle_visual_provenance,
    compute_encoded_stream_hash,
    compute_video_packet_timing_hash,
    compute_visual_render_identities,
    evaluate_audio_remux_eligibility,
    probe_mp4_streams,
)
from app.audio.resolver import AudioResolver
from app.audio.timeline import BeatTimingInterval, SceneTimingInterval
from app.audio.types import (
    AudioAsset,
    AudioLicense,
    AudioLoudness,
    AudioTechnicalMetadata,
)


def _write_tone_wav(path: Path, *, duration: float, freq: float = 220.0, amp: float = 0.18, sr: int = 44100, channels: int = 2) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(round(duration * sr))
    t = np.arange(n, dtype=np.float64) / sr
    pcm = np.clip((amp * np.sin(2.0 * math.pi * freq * t)) * 32767.0, -32767, 32767).astype(np.int16)
    frames = np.column_stack([pcm, pcm]).ravel() if channels == 2 else pcm
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(frames.tobytes())
    return path


def _make_catalog(tmp_path: Path) -> AudioLibraryCatalog:
    lib_dir = tmp_path / "audio_lib"
    cat = AudioLibraryCatalog(lib_dir)
    rel = "music/mus_bed.wav"
    wav_p = _write_tone_wav(lib_dir / rel, duration=8.0, freq=140.0, amp=0.14)
    cat.register_asset(
        AudioAsset(
            id="mus_bed",
            name="Minimal Ambient Bed",
            asset_type="music",
            description="Minimal ambient underscore.",
            tags=["ambient", "minimal", "dark", "instrumental"],
            moods=["tense", "dark"],
            energy="low",
            technical=AudioTechnicalMetadata(
                path=rel,
                format="wav",
                duration_seconds=8.0,
                sample_rate=44100,
                channels=2,
                file_size_bytes=wav_p.stat().st_size,
                checksum=compute_file_checksum(wav_p),
                loudness=AudioLoudness(integrated_lufs=-19.0, true_peak_dbtp=-6.0, sample_peak_dbfs=-6.0, rms_dbfs=-22.0),
                loop_suitable=True,
                loop_verified=False,
            ),
            license=AudioLicense(
                license_id="CC0-1.0",
                source_provider="test",
                source_url="https://example.test/mus",
                provider_asset_id="mus_bed",
                creator="Test",
                commercial_use_allowed=True,
                attribution_required=False,
                verification_status="verified",
            ),
        )
    )
    return cat


def _make_dual_source_mp4s(tmp_path: Path, n_frames: int, fps: int = 30) -> tuple[Path, Path, Path, Path, dict]:
    dur = round(n_frames / float(fps), 4)
    uncap_mp4 = tmp_path / f"src_uncap_{n_frames}.mp4"
    cap_mp4 = tmp_path / f"src_cap_{n_frames}.mp4"
    narr_wav = _write_tone_wav(tmp_path / f"narr_{n_frames}.wav", duration=max(0.5, dur - 0.015), freq=260.0, amp=0.18, sr=24000, channels=1)
    ass_file = tmp_path / f"sub_{n_frames}.ass"
    ass_file.write_text("[Script Info]\nTitle: Test\n", encoding="utf-8")

    # Build real H.264 uncaptioned and visually distinct captioned MP4s with exact n_frames
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color=c=navy:s=160x240:r={fps}",
            "-i", str(narr_wav),
            "-frames:v", str(n_frames),
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
            str(uncap_mp4),
        ],
        check=True,
    )
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color=c=teal:s=160x240:r={fps}",
            "-i", str(narr_wav),
            "-frames:v", str(n_frames),
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
            str(cap_mp4),
        ],
        check=True,
    )

    scenes = [SceneTimingInterval(scene_index=1, start_time=0.0, end_time=dur)]
    beats = [BeatTimingInterval(beat_id="b1", scene_index=1, order=1, start_time=0.0, end_time=dur)]
    ids = compute_visual_render_identities(
        visual_style_id="stylized_2d_narrative",
        visual_style_snapshot_hash="snap",
        target_width=160,
        target_height=240,
        target_fps=fps,
        motion_scale=0.8,
        beat_visual_descriptors=[{"beat_id": "b1", "frames": n_frames}],
        narration_rel_path=narr_wav.name,
        narration_file_sha256=compute_file_checksum(narr_wav),
        narration_duration_seconds=max(0.5, dur - 0.015),
        alignment_hash=None,
        scene_intervals=scenes,
        beat_intervals=beats,
        total_frames=n_frames,
        expected_video_duration_seconds=dur,
    )
    r_prov = build_render_visual_provenance(
        mp4_path=uncap_mp4,
        identities=ids,
        scene_intervals=scenes,
        beat_intervals=beats,
        target_fps=fps,
        expected_video_duration_seconds=dur,
    )
    s_prov = build_subtitle_visual_provenance(
        captioned_mp4_path=cap_mp4,
        visual_render_identity_hash=ids["visual_render_identity_hash"],
        subtitle_style="clean_cinematic",
        alignment_hash=None,
        ass_abs_path=ass_file,
    )
    elig = evaluate_audio_remux_eligibility(
        previous_render_output={"render": {"visual_provenance": r_prov}},
        previous_subtitles_output={
            "subtitles": {
                "style": "clean_cinematic",
                "ass_file": ass_file.name,
                "visual_provenance": s_prov,
            }
        },
        current_identities=ids,
        current_alignment_hash=None,
        storage_root=tmp_path,
    )
    assert elig.eligible and elig.captioned_eligible
    return uncap_mp4, cap_mp4, narr_wav, ass_file, {"elig": elig, "dur": dur}


@pytest.mark.parametrize("n_frames", [30, 31, 32, 61, 91])
def test_dual_lossless_remux_preserves_frames_hashes_and_packet_timing_across_aac_boundaries(tmp_path: Path, n_frames: int):
    """Real FFmpeg dual remux across equal & AAC-quantization-boundary 30 FPS frame counts."""
    cat = _make_catalog(tmp_path)
    uncap_src, cap_src, narr_wav, _, meta = _make_dual_source_mp4s(tmp_path, n_frames=n_frames, fps=30)
    elig = meta["elig"]
    dur = meta["dur"]

    plan = AudioResolver(cat).resolve_plan([
        AudioIntention(
            intention_id="mus_1",
            asset_type="music",
            description="Minimal dark ambient underscore.",
            identity_tags=["ambient", "minimal", "dark"],
            moods=["tense", "dark"],
            energy="low",
            anchor=AudioTimingAnchor(kind="entire_video"),
            playback=AudioPlaybackIntent(behavior="loop_or_extend", duration_mode="match_anchor"),
            prominence="subtle",
        )
    ])
    assert len(plan.resolved_items) == 1

    out_uncap = tmp_path / f"out_uncap_{n_frames}.mp4"
    out_cap = tmp_path / f"out_cap_{n_frames}.mp4"
    svc = AudioRemuxService(catalog=cat)
    res = svc.remux_audio_only(
        eligibility=elig,
        resolved_audio_plan=plan,
        audio_plan_identity_hash=f"hash_{n_frames}",
        narration_wav_path=narr_wav,
        narration_duration_seconds=max(0.5, dur - 0.015),
        alignment=None,
        output_uncaptioned_path=out_uncap,
        output_captioned_path=out_cap,
        strict_optional_audio=True,
    )

    assert res.reused_captioned is True
    assert res.video_stream_preserved is True
    assert res.captioned_video_stream_preserved is True
    assert res.captioned_audio_stream_identical is True

    # Independently verify frame counts, raw H.264 stream hashes, packet timing hashes, and shared AAC
    for src, out in ((uncap_src, out_uncap), (cap_src, out_cap)):
        s_src = probe_mp4_streams(src)
        s_out = probe_mp4_streams(out)
        assert s_out.frame_count == n_frames == s_src.frame_count
        assert abs(s_out.video_duration_seconds - s_src.video_duration_seconds) <= REMUX_VIDEO_DURATION_TOLERANCE_SECONDS
        assert abs(s_out.audio_start_time_seconds - s_out.video_start_time_seconds) <= REMUX_AV_START_TOLERANCE_SECONDS
        delta = s_out.audio_duration_seconds - s_out.video_duration_seconds
        assert -REMUX_AUDIO_MAX_UNDERFLOW_SECONDS <= delta <= REMUX_AUDIO_MAX_OVERFLOW_SECONDS
        assert compute_encoded_stream_hash(out, stream_kind="video") == compute_encoded_stream_hash(src, stream_kind="video")
        assert compute_video_packet_timing_hash(out) == compute_video_packet_timing_hash(src)

    assert compute_encoded_stream_hash(out_uncap, stream_kind="audio") == compute_encoded_stream_hash(out_cap, stream_kind="audio")


def test_remux_accepts_small_aac_shorter_and_longer_deltas_and_rejects_large_mismatches(tmp_path: Path):
    """Explicitly test AAC slightly shorter (-19ms), slightly longer (+30ms), and large mismatches (-0.5s, +0.5s)."""
    uncap_src, _, _, _, _ = _make_dual_source_mp4s(tmp_path, n_frames=61, fps=30)  # 2.0333s
    src_sum = probe_mp4_streams(uncap_src)
    src_v_sha = compute_encoded_stream_hash(uncap_src, stream_kind="video")
    src_pkt = compute_video_packet_timing_hash(uncap_src)
    svc = AudioRemuxService()

    def _encode_m4a(name: str, dur_sec: float) -> Path:
        w = _write_tone_wav(tmp_path / f"{name}.wav", duration=dur_sec, freq=220.0, amp=0.15)
        m = tmp_path / f"{name}.m4a"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(w), "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2", str(m)],
            check=True,
        )
        return m

    # 1. Slightly shorter AAC (~2.014s vs 2.0333s -> -19ms, within 35ms) MUST succeed & preserve all 61 frames
    m4a_short_ok = _encode_m4a("short_ok", 2.014)
    out_short_ok = tmp_path / "remux_short_ok.mp4"
    svc._remux_single_mp4(source_mp4=uncap_src, encoded_audio_m4a=m4a_short_ok, output_mp4=out_short_ok, context="short_ok")
    s_ok, v_ok, _ = svc._verify_remuxed_mp4(
        output_mp4=out_short_ok,
        source_summary=src_sum,
        expected_video_stream_hash=src_v_sha,
        expected_video_packet_timing_hash=src_pkt,
        label="short_ok",
    )
    assert s_ok.frame_count == 61
    assert v_ok == src_v_sha

    # 2. Slightly longer AAC (~2.060s vs 2.0333s -> +27ms, within 50ms) MUST succeed & preserve all 61 frames
    m4a_long_ok = _encode_m4a("long_ok", 2.060)
    out_long_ok = tmp_path / "remux_long_ok.mp4"
    svc._remux_single_mp4(source_mp4=uncap_src, encoded_audio_m4a=m4a_long_ok, output_mp4=out_long_ok, context="long_ok")
    s_lok, v_lok, _ = svc._verify_remuxed_mp4(
        output_mp4=out_long_ok,
        source_summary=src_sum,
        expected_video_stream_hash=src_v_sha,
        expected_video_packet_timing_hash=src_pkt,
        label="long_ok",
    )
    assert s_lok.frame_count == 61
    assert v_lok == src_v_sha

    # 3. Significant underflow (-0.50s) MUST be rejected loudly
    m4a_too_short = _encode_m4a("too_short", 1.50)
    out_too_short = tmp_path / "remux_too_short.mp4"
    svc._remux_single_mp4(source_mp4=uncap_src, encoded_audio_m4a=m4a_too_short, output_mp4=out_too_short, context="too_short")
    with pytest.raises(RuntimeError, match="audio/video end duration mismatch exceeded tolerance"):
        svc._verify_remuxed_mp4(
            output_mp4=out_too_short,
            source_summary=src_sum,
            expected_video_stream_hash=src_v_sha,
            expected_video_packet_timing_hash=src_pkt,
            label="too_short",
        )

    # 4. Significant overflow (+0.50s) MUST be rejected loudly
    m4a_too_long = _encode_m4a("too_long", 2.55)
    out_too_long = tmp_path / "remux_too_long.mp4"
    svc._remux_single_mp4(source_mp4=uncap_src, encoded_audio_m4a=m4a_too_long, output_mp4=out_too_long, context="too_long")
    with pytest.raises(RuntimeError, match="audio/video end duration mismatch exceeded tolerance"):
        svc._verify_remuxed_mp4(
            output_mp4=out_too_long,
            source_summary=src_sum,
            expected_video_stream_hash=src_v_sha,
            expected_video_packet_timing_hash=src_pkt,
            label="too_long",
        )


def test_failed_remux_verification_preserves_existing_authoritative_outputs(tmp_path: Path, monkeypatch):
    """If post-remux verification fails, pre-existing authoritative target files MUST remain untouched."""
    cat = _make_catalog(tmp_path)
    uncap_src, cap_src, narr_wav, _, meta = _make_dual_source_mp4s(tmp_path, n_frames=31, fps=30)
    elig = meta["elig"]
    dur = meta["dur"]

    plan = AudioResolver(cat).resolve_plan([
        AudioIntention(
            intention_id="mus_1",
            asset_type="music",
            description="Minimal dark ambient underscore.",
            identity_tags=["ambient", "minimal", "dark"],
            moods=["tense", "dark"],
            energy="low",
            anchor=AudioTimingAnchor(kind="entire_video"),
            playback=AudioPlaybackIntent(behavior="loop_or_extend", duration_mode="match_anchor"),
        )
    ])

    existing_uncap = tmp_path / "published_uncap.mp4"
    existing_cap = tmp_path / "published_cap.mp4"
    existing_uncap.write_bytes(b"AUTHORITATIVE_UNCAP_BYTES")
    existing_cap.write_bytes(b"AUTHORITATIVE_CAP_BYTES")

    svc = AudioRemuxService(catalog=cat)
    # Force an intentional verification failure inside _verify_remuxed_mp4
    monkeypatch.setattr(svc, "_verify_remuxed_mp4", lambda **kw: (_ for _ in ()).throw(RuntimeError("Simulated verification failure")))

    with pytest.raises(RuntimeError, match="Simulated verification failure"):
        svc.remux_audio_only(
            eligibility=elig,
            resolved_audio_plan=plan,
            audio_plan_identity_hash="fail_test",
            narration_wav_path=narr_wav,
            narration_duration_seconds=max(0.5, dur - 0.015),
            alignment=None,
            output_uncaptioned_path=existing_uncap,
            output_captioned_path=existing_cap,
            strict_optional_audio=True,
        )

    assert existing_uncap.read_bytes() == b"AUTHORITATIVE_UNCAP_BYTES"
    assert existing_cap.read_bytes() == b"AUTHORITATIVE_CAP_BYTES"


def test_endurance_baseline_reproduction_old_shortest_drops_frame_new_remux_preserves_3106_frames(tmp_path: Path):
    """Read-only isolated reproduction using preserved Endurance 3,106-frame / 103.5333s baseline MP4s."""
    bak_dir = Path("/Users/jenilmangukiya/.gemini/antigravity/brain/117df11d-f044-4e83-a874-fe81bfd41b17/scratch/endurance_baseline_3g2a")
    uncap_bak = bak_dir / "final_video_final_video.mp4"
    cap_bak = bak_dir / "final_video_captioned_final_video_captioned.mp4"
    if not (uncap_bak.is_file() and cap_bak.is_file()):
        pytest.skip("Local Endurance baseline backup not present in scratch directory.")

    src_u_sum = probe_mp4_streams(uncap_bak)
    src_c_sum = probe_mp4_streams(cap_bak)
    assert src_u_sum.frame_count == 3106
    assert src_c_sum.frame_count == 3106
    src_u_vh = compute_encoded_stream_hash(uncap_bak, stream_kind="video")
    src_c_vh = compute_encoded_stream_hash(cap_bak, stream_kind="video")
    src_u_pkt = compute_video_packet_timing_hash(uncap_bak)
    src_c_pkt = compute_video_packet_timing_hash(cap_bak)

    # Extract baseline AAC (103.514s < 103.5333s) into tmp_path
    m4a = tmp_path / "endurance_103514.m4a"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(uncap_bak), "-vn", "-c:a", "copy", str(m4a)], check=True)

    # 1. Confirm old `-shortest` reproduces the exact 1-frame truncation (3106 -> 3105) and fails verifier
    bad_out = tmp_path / "old_shortest_truncated.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-i", str(uncap_bak), "-i", str(m4a),
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy", "-c:a", "copy",
            "-shortest", "-movflags", "+faststart",
            str(bad_out),
        ],
        check=True,
    )
    assert probe_mp4_streams(bad_out).frame_count == 3105
    svc = AudioRemuxService()
    with pytest.raises(RuntimeError, match="video frame count mismatch"):
        svc._verify_remuxed_mp4(
            output_mp4=bad_out,
            source_summary=src_u_sum,
            expected_video_stream_hash=src_u_vh,
            expected_video_packet_timing_hash=src_u_pkt,
            label="uncaptioned",
        )

    # 2. Confirm corrected `_remux_single_mp4` + `_verify_remuxed_mp4` preserves all 3,106 frames on BOTH MP4s
    good_u = tmp_path / "good_uncap.mp4"
    good_c = tmp_path / "good_cap.mp4"
    svc._remux_single_mp4(source_mp4=uncap_bak, encoded_audio_m4a=m4a, output_mp4=good_u, context="endurance_u")
    svc._remux_single_mp4(source_mp4=cap_bak, encoded_audio_m4a=m4a, output_mp4=good_c, context="endurance_c")

    su, vu, au = svc._verify_remuxed_mp4(
        output_mp4=good_u,
        source_summary=src_u_sum,
        expected_video_stream_hash=src_u_vh,
        expected_video_packet_timing_hash=src_u_pkt,
        label="uncaptioned",
    )
    sc, vc, ac = svc._verify_remuxed_mp4(
        output_mp4=good_c,
        source_summary=src_c_sum,
        expected_video_stream_hash=src_c_vh,
        expected_video_packet_timing_hash=src_c_pkt,
        label="captioned",
    )
    assert su.frame_count == 3106 and sc.frame_count == 3106
    assert vu == src_u_vh and vc == src_c_vh
    assert au == ac
