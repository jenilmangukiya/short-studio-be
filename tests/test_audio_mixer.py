"""Comprehensive Phase 3D.3 tests for Multi-Bus Audio Mixing & Render Integration."""

from __future__ import annotations

import math
import subprocess
import uuid
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
import soundfile as sf

from app.audio.catalog import AudioLibraryCatalog
from app.audio.exceptions import CorruptedAudioError
from app.audio.inspector import compute_file_checksum, measure_stereo_audio
from app.audio.mixer import (
    AudioMixConfig,
    AudioMixer,
    compute_clip_gain_decision,
    compute_max_concurrent_overlaps,
)
from app.audio.planning import (
    AudioIntention,
    AudioPlaybackIntent,
    AudioTimingAnchor,
    ResolvedAudioItem,
    ResolvedAudioPlan,
    ResolvedPlaybackPlan,
)
from app.audio.processor import (
    AudioProcessor,
    CANONICAL_SAMPLE_RATE,
    seconds_to_samples,
)
from app.audio.timeline import (
    AudioTimelineResolver,
    AudioTimingContext,
    ExecutableAudioPlacement,
    ExecutableAudioTimeline,
    LoopExecutionPlan,
    SceneTimingInterval,
)
from app.audio.types import (
    AudioAsset,
    AudioLicense,
    AudioLoudness,
    AudioTechnicalMetadata,
)
from app.config import settings
from app.db import atomic_promote_file
from app.images.mock import create_solid_png
from app.steps.render import PipelineError as RenderPipelineError, generate_render_step
from app.steps.subtitles import generate_subtitles_step
from app.subtitles import get_subtitle_provider


# ---------------------------------------------------------------------------
# Helpers: Synthetic Signals & Isolated Fixtures
# ---------------------------------------------------------------------------


def _register_synth(
    catalog: AudioLibraryCatalog,
    *,
    asset_id: str,
    asset_type: str,
    rel_path: str,
    samples: np.ndarray,
    sample_rate: int = CANONICAL_SAMPLE_RATE,
) -> AudioAsset:
    abs_path = catalog.library_dir / rel_path
    abs_path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(abs_path, samples, sample_rate, subtype="FLOAT")
    dur = round(len(samples) / float(sample_rate), 4)
    ch = 1 if samples.ndim == 1 else int(samples.shape[1])
    meas = measure_stereo_audio(abs_path, target_sample_rate=sample_rate)
    asset = AudioAsset(
        id=asset_id,
        name=asset_id.replace("_", " ").title(),
        asset_type=asset_type,  # type: ignore[arg-type]
        description=f"Synthetic mix test asset {asset_id}",
        tags=[asset_type],
        moods=["neutral"],
        technical=AudioTechnicalMetadata(
            path=rel_path,
            format="wav",
            duration_seconds=dur,
            sample_rate=sample_rate,
            channels=ch,
            file_size_bytes=abs_path.stat().st_size,
            checksum=compute_file_checksum(abs_path),
            loudness=AudioLoudness(
                integrated_lufs=meas.integrated_lufs,
                rms_dbfs=meas.rms_dbfs,
                sample_peak_dbfs=meas.sample_peak_dbfs,
                true_peak_dbtp=meas.true_peak_dbtp,
            ),
        ),
        license=AudioLicense(
            acquisition_method="manual",
            source_provider="synthetic_test",
            license_id="CC0-1.0",
            commercial_use_allowed=True,
            attribution_required=False,
            verification_status="verified",
            verification_date="2026-12-02",
        ),
    )
    catalog.register_asset(asset, check_file_on_disk=True)
    return asset


def _make_resolved_item(
    *,
    intention_id: str,
    asset: AudioAsset,
    anchor: AudioTimingAnchor,
    behavior: str = "continuous",
    duration_mode: str = "match_anchor",
    prominence: str = "subtle",
    fade_in: float = 0.0,
    fade_out: float = 0.0,
) -> ResolvedAudioItem:
    return ResolvedAudioItem(
        intention=AudioIntention(
            intention_id=intention_id,
            asset_type=asset.asset_type,
            description=f"Test cue {intention_id}",
            anchor=anchor,
            playback=AudioPlaybackIntent(
                behavior=behavior,  # type: ignore[arg-type]
                duration_mode=duration_mode,  # type: ignore[arg-type]
                fade_in_seconds=fade_in,
                fade_out_seconds=fade_out,
            ),
            prominence=prominence,  # type: ignore[arg-type]
        ),
        status="resolved",
        selected_asset_id=asset.id,
        selected_asset_path=asset.technical.path,
        selected_asset_checksum=asset.technical.checksum,
        selected_asset_duration_seconds=asset.technical.duration_seconds,
        playback_plan=ResolvedPlaybackPlan(
            behavior=behavior,  # type: ignore[arg-type]
            duration_mode=duration_mode,  # type: ignore[arg-type]
            fade_in_seconds=fade_in,
            fade_out_seconds=fade_out,
            prominence=prominence,  # type: ignore[arg-type]
        ),
    )


@pytest.fixture()
def mix_env(tmp_path: Path):
    """Isolated audio catalog + synthetic narration (4.0s with pause 0..1s, speech 1..3s, pause 3..4s)."""
    sr = CANONICAL_SAMPLE_RATE
    cat = AudioLibraryCatalog(tmp_path / "mix_lib")

    # Narration: 4.0s stereo-compatible mono WAV, speech active 1.0..3.0s at ~ -18 LUFS
    t4 = np.arange(4 * sr) / sr
    nar = np.zeros(4 * sr, dtype=np.float32)
    nar[1 * sr : 3 * sr] = 0.18 * np.sin(2 * np.pi * 260 * t4[1 * sr : 3 * sr])
    nar_wav = tmp_path / "narration_4s.wav"
    sf.write(nar_wav, nar, sr, subtype="PCM_16")

    # Loud music bed (~ -10 LUFS)
    mus = (0.35 * np.sin(2 * np.pi * 130 * t4)).astype(np.float32)
    a_mus = _register_synth(cat, asset_id="mus_loud", asset_type="music", rel_path="music/mus_loud.wav", samples=np.column_stack([mus, mus]))

    # Quiet ambience bed 1 (~ -38 LUFS)
    amb1 = (0.015 * np.sin(2 * np.pi * 180 * t4)).astype(np.float32)
    a_amb1 = _register_synth(cat, asset_id="amb_quiet_1", asset_type="ambience", rel_path="ambience/amb_quiet_1.wav", samples=np.column_stack([amb1, amb1]))

    # Quiet ambience bed 2 (~ -36 LUFS)
    amb2 = (0.020 * np.sin(2 * np.pi * 210 * t4)).astype(np.float32)
    a_amb2 = _register_synth(cat, asset_id="amb_quiet_2", asset_type="ambience", rel_path="ambience/amb_quiet_2.wav", samples=np.column_stack([amb2, amb2]))

    # Short sub-400ms SFX (0.20s -> integrated_lufs=None, uses processed_rms!)
    t_short = np.arange(int(0.20 * sr)) / sr
    sfx_short = (0.35 * np.exp(-t_short / 0.04) * np.sin(2 * np.pi * 900 * t_short)).astype(np.float32)
    a_sfx_short = _register_synth(cat, asset_id="sfx_short_click", asset_type="sfx", rel_path="sfx/sfx_short_click.wav", samples=np.column_stack([sfx_short, sfx_short]))

    # Longer 1.0s SFX
    t_1s = np.arange(sr) / sr
    sfx_1s = (0.25 * np.exp(-t_1s / 0.3) * np.sin(2 * np.pi * 320 * t_1s)).astype(np.float32)
    a_sfx_1s = _register_synth(cat, asset_id="sfx_long_creak", asset_type="sfx", rel_path="sfx/sfx_long_creak.wav", samples=np.column_stack([sfx_1s, sfx_1s]))

    timing = AudioTimingContext(
        narration_duration_seconds=4.0,
        output_video_duration_seconds=4.0,
        timing_source="aligned",
        scenes=[SceneTimingInterval(scene_index=1, start_time=0.0, end_time=4.0)],
    )
    return {
        "tmp_path": tmp_path,
        "catalog": cat,
        "nar_wav": nar_wav,
        "timing": timing,
        "mus": a_mus,
        "amb1": a_amb1,
        "amb2": a_amb2,
        "sfx_short": a_sfx_short,
        "sfx_1s": a_sfx_1s,
    }


# ---------------------------------------------------------------------------
# 1. Stereo Peak & Independent 4x Oversampled True-Peak Measurement (Section 10)
# ---------------------------------------------------------------------------


def test_asymmetric_stereo_peak_and_independent_4x_true_peak(tmp_path: Path):
    sr = CANONICAL_SAMPLE_RATE
    t = np.arange(sr)
    # Channel 0: quiet -13.98 dBFS sine; Channel 1: Fs/4 inter-sample peak signal (SPK=-4.42 dBFS, TP~-1.31 dBTP)
    ch0 = (0.20 * np.sin(2 * np.pi * 440 * t / sr)).astype(np.float32)
    ch1 = (0.85 * np.sin(np.pi / 4 + t * np.pi / 2)).astype(np.float32)
    wav = tmp_path / "asym_isp.wav"
    sf.write(wav, np.column_stack([ch0, ch1]), sr, subtype="FLOAT")

    meas = measure_stereo_audio(wav, target_sample_rate=sr)
    assert len(meas.sample_peak_per_channel_dbfs) == 2
    assert len(meas.true_peak_per_channel_dbtp) == 2
    # Channel 0 and Channel 1 are measured independently (NOT conflated as in FFmpeg 8.0 ebur128!)
    assert abs((meas.sample_peak_per_channel_dbfs[0] or 0.0) - (-13.98)) < 0.2
    assert abs((meas.sample_peak_per_channel_dbfs[1] or 0.0) - (-4.42)) < 0.2
    assert abs((meas.sample_peak_dbfs or 0.0) - (-4.42)) < 0.2
    # True peak on Channel 1 detects the +3.1 dB inter-sample overshoot (distinct from sample peak!)
    assert (meas.true_peak_dbtp or -99.0) > (meas.sample_peak_dbfs or 0.0) + 2.5
    assert abs((meas.true_peak_per_channel_dbtp[1] or 0.0) - (-1.31)) < 0.3


# ---------------------------------------------------------------------------
# 2. Multi-Bus 4-Bus Mixing, Loudness-Aware Gain, Short SFX RMS & AAC Overshoot
# ---------------------------------------------------------------------------


def test_four_bus_mixing_loudness_aware_gain_short_sfx_and_aac_overshoot(mix_env):
    cat = mix_env["catalog"]
    plan = ResolvedAudioPlan(
        items=[
            _make_resolved_item(intention_id="m1", asset=mix_env["mus"], anchor=AudioTimingAnchor(kind="entire_video"), prominence="subtle"),
            _make_resolved_item(intention_id="a1", asset=mix_env["amb1"], anchor=AudioTimingAnchor(kind="entire_video"), prominence="background"),
            _make_resolved_item(intention_id="s_short", asset=mix_env["sfx_short"], anchor=AudioTimingAnchor(kind="scene_start", scene_index=1, offset_seconds=0.5), behavior="one_shot", duration_mode="natural", prominence="moderate"),
            _make_resolved_item(intention_id="s_long", asset=mix_env["sfx_1s"], anchor=AudioTimingAnchor(kind="scene_start", scene_index=1, offset_seconds=2.5), behavior="one_shot", duration_mode="natural", prominence="featured"),
        ]
    )
    tl = AudioTimelineResolver(catalog=cat).resolve_timeline(plan, mix_env["timing"])
    out_wav = mix_env["tmp_path"] / "mixed_4bus.wav"
    with AudioProcessor(catalog=cat).process_timeline(tl) as pres:
        res = AudioMixer().mix_soundtrack(narration_path=mix_env["nar_wav"], processing_result=pres, output_path=out_wav)

    assert res.status == "mixed"
    assert res.mixed_count == 4
    assert res.sample_count_verified is True
    assert res.duration_error_samples == 0
    assert set(res.bus_measurements.keys()) == {"narration", "music", "ambience", "sfx"}

    gains = {g.placement_id: g for g in res.clip_gains}
    # Loud music (-10 LUFS) attenuated significantly; quiet ambience (-38 LUFS) boosted gently within cap
    assert gains["m1"].applied_gain_db < -10.0
    assert 0.0 < gains["a1"].applied_gain_db <= 6.0
    # Short sub-400ms click used processed_rms (not LUFS!)
    assert gains["s_short"].level_metric == "processed_rms"
    assert gains["s_long"].level_metric == "processed_lufs"
    # Final PCM respects conservative true-peak ceiling
    assert (res.final_pcm_measurements.true_peak_dbtp or 0.0) <= -1.0

    # Encode to 192k AAC and measure decoded AAC overshoot
    aac_out = mix_env["tmp_path"] / "mixed_4bus.m4a"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(out_wav), "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2", str(aac_out)], check=True)
    aac_meas = measure_stereo_audio(aac_out)
    assert aac_meas.true_peak_dbtp is not None
    assert aac_meas.true_peak_dbtp <= -0.8  # Safe headroom margin below 0 dBTP even after AAC encoding!


# ---------------------------------------------------------------------------
# 3. Narration Priority (Quiet Narration + Loud Source Music)
# ---------------------------------------------------------------------------


def test_narration_priority_quiet_narration_and_loud_music(mix_env):
    cat = mix_env["catalog"]
    quiet_nar = mix_env["tmp_path"] / "quiet_nar.wav"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(mix_env["nar_wav"]), "-af", "volume=-14dB", "-c:a", "pcm_f32le", str(quiet_nar)], check=True)

    plan = ResolvedAudioPlan(
        items=[_make_resolved_item(intention_id="loud_m", asset=mix_env["mus"], anchor=AudioTimingAnchor(kind="entire_video"), prominence="subtle")]
    )
    tl = AudioTimelineResolver(catalog=cat).resolve_timeline(plan, mix_env["timing"])
    out_wav = mix_env["tmp_path"] / "quiet_mixed.wav"
    with AudioProcessor(catalog=cat).process_timeline(tl) as pres:
        res = AudioMixer().mix_soundtrack(narration_path=quiet_nar, processing_result=pres, output_path=out_wav)

    # Narration boost capped at +4.5 dB and master trim refused to crank noise floor to -14 LUFS!
    assert res.narration_gain_db <= 4.5
    assert res.master_trim_db == 0.0
    assert (res.final_pcm_measurements.integrated_lufs or 0.0) < -20.0
    # Loud music was heavily attenuated relative to quiet narration
    assert res.clip_gains[0].applied_gain_db < -20.0


# ---------------------------------------------------------------------------
# 4. Ducking Behavior & Concurrent Layer Overlap Headroom
# ---------------------------------------------------------------------------


def test_ducking_and_concurrent_overlap_attenuation(mix_env):
    cat = mix_env["catalog"]
    plan = ResolvedAudioPlan(
        items=[
            _make_resolved_item(intention_id="m_duck", asset=mix_env["mus"], anchor=AudioTimingAnchor(kind="entire_video"), prominence="moderate"),
            _make_resolved_item(intention_id="amb_ov_1", asset=mix_env["amb1"], anchor=AudioTimingAnchor(kind="entire_video"), prominence="background"),
            _make_resolved_item(intention_id="amb_ov_2", asset=mix_env["amb2"], anchor=AudioTimingAnchor(kind="entire_video"), prominence="background"),
            _make_resolved_item(intention_id="sfx_ov_1", asset=mix_env["sfx_1s"], anchor=AudioTimingAnchor(kind="scene_start", scene_index=1, offset_seconds=1.5), behavior="one_shot", duration_mode="natural", prominence="moderate"),
            _make_resolved_item(intention_id="sfx_ov_2", asset=mix_env["sfx_short"], anchor=AudioTimingAnchor(kind="scene_start", scene_index=1, offset_seconds=1.6), behavior="one_shot", duration_mode="natural", prominence="moderate"),
        ]
    )
    tl = AudioTimelineResolver(catalog=cat).resolve_timeline(plan, mix_env["timing"])
    out_wav = mix_env["tmp_path"] / "duck_overlap.wav"
    with AudioProcessor(catalog=cat).process_timeline(tl) as pres:
        res = AudioMixer().mix_soundtrack(narration_path=mix_env["nar_wav"], processing_result=pres, output_path=out_wav)

    # Music bus ducked smoothly during speech
    m_bus = res.bus_measurements["music"]
    assert m_bus.pre_duck_measurements and m_bus.post_duck_measurements
    assert (m_bus.post_duck_measurements.rms_dbfs or 0.0) < (m_bus.pre_duck_measurements.rms_dbfs or -99.0) - 0.5

    # Concurrent overlap attenuation applied (-3.01 dB for 2 overlapping layers on both ambience & sfx!)
    gains = {g.placement_id: g for g in res.clip_gains}
    assert gains["amb_ov_1"].max_concurrent_on_bus == 2
    assert gains["amb_ov_1"].overlap_attenuation_db == -3.01
    assert gains["amb_ov_2"].overlap_attenuation_db == -3.01
    assert gains["sfx_ov_1"].max_concurrent_on_bus == 2
    assert gains["sfx_ov_1"].overlap_attenuation_db == -3.01


# ---------------------------------------------------------------------------
# 5. Zero-Latency Filter Compensation (Sample-Accurate Impulse Sync After Mastering)
# ---------------------------------------------------------------------------


def test_zero_latency_impulse_sync_after_full_mastering(tmp_path: Path):
    sr = CANONICAL_SAMPLE_RATE
    cat = AudioLibraryCatalog(tmp_path / "sync_lib")
    total_s = 3 * sr

    nar = np.zeros((total_s, 2), dtype=np.float32)
    nar_idx = seconds_to_samples(0.50, sr)
    nar[nar_idx] = 0.50
    nar_wav = tmp_path / "nar_imp.wav"
    sf.write(nar_wav, nar, sr, subtype="FLOAT")

    sfx_arr = np.zeros((int(0.20 * sr), 2), dtype=np.float32)
    sfx_arr[0] = 0.60
    a_sfx = _register_synth(cat, asset_id="sfx_imp", asset_type="sfx", rel_path="sfx/sfx_imp.wav", samples=sfx_arr)

    plan = ResolvedAudioPlan(
        items=[_make_resolved_item(intention_id="imp_sfx", asset=a_sfx, anchor=AudioTimingAnchor(kind="scene_start", scene_index=1, offset_seconds=1.75), behavior="one_shot", duration_mode="natural", prominence="featured")]
    )
    timing = AudioTimingContext(narration_duration_seconds=3.0, output_video_duration_seconds=3.0, scenes=[SceneTimingInterval(scene_index=1, start_time=0.0, end_time=3.0)])
    tl = AudioTimelineResolver(catalog=cat).resolve_timeline(plan, timing)
    out_wav = tmp_path / "synced_master.wav"
    with AudioProcessor(catalog=cat).process_timeline(tl, measure_loudness=False) as pres:
        res = AudioMixer().mix_soundtrack(narration_path=nar_wav, processing_result=pres, output_path=out_wav)

    data, _ = sf.read(out_wav, dtype="float32")
    assert len(data) == total_s
    assert res.duration_error_samples == 0
    assert int(np.argmax(np.abs(data[:sr, 0]))) == nar_idx
    assert sr + int(np.argmax(np.abs(data[sr:, 0]))) == seconds_to_samples(1.75, sr)


# ---------------------------------------------------------------------------
# 6. Narration-Only, Missing Narration Failure, Partial Optional Failure & Cleanup
# ---------------------------------------------------------------------------


def test_narration_only_missing_narration_and_partial_optional_failure(mix_env):
    cat = mix_env["catalog"]
    mixer = AudioMixer()

    # 1. Missing primary narration MUST raise CorruptedAudioError (never silently fall back!)
    empty_tl = ExecutableAudioTimeline(narration_duration_seconds=4.0, output_video_duration_seconds=4.0, placements=[])
    with AudioProcessor(catalog=cat).process_timeline(empty_tl) as pres_empty:
        with pytest.raises(CorruptedAudioError):
            mixer.mix_soundtrack(
                narration_path=mix_env["tmp_path"] / "nonexistent.wav",
                processing_result=pres_empty,
                output_path=mix_env["tmp_path"] / "fail.wav",
            )

        # 2. Valid narration with empty optional plan -> narration_only preserved untouched
        out_nar = mix_env["tmp_path"] / "nar_only.wav"
        res_nar = mixer.mix_soundtrack(narration_path=mix_env["nar_wav"], processing_result=pres_empty, output_path=out_nar)
        assert res_nar.status == "narration_only"
        assert res_nar.mixed_count == 0
        assert res_nar.narration_gain_db == 0.0
        # Zero temporary paths in serialized telemetry
        assert "shorts_audio_mix_" not in str(res_nar.model_dump())

    # 3. Partial optional failure: music valid + SFX tampered -> music mixes, SFX omitted
    plan = ResolvedAudioPlan(
        items=[
            _make_resolved_item(intention_id="good_m", asset=mix_env["mus"], anchor=AudioTimingAnchor(kind="entire_video")),
            _make_resolved_item(intention_id="bad_s", asset=mix_env["sfx_short"], anchor=AudioTimingAnchor(kind="scene_start", scene_index=1, offset_seconds=1.0), behavior="one_shot", duration_mode="natural"),
        ]
    )
    tl = AudioTimelineResolver(catalog=cat).resolve_timeline(plan, mix_env["timing"])
    # Tamper SFX file after timeline resolution
    sfx_abs = cat.library_dir / mix_env["sfx_short"].technical.path
    b = bytearray(sfx_abs.read_bytes())
    b[-12] ^= 0xFF
    sfx_abs.write_bytes(bytes(b))

    with AudioProcessor(catalog=cat).process_timeline(tl) as pres_part:
        out_part = mix_env["tmp_path"] / "partial.wav"
        res_part = mixer.mix_soundtrack(narration_path=mix_env["nar_wav"], processing_result=pres_part, output_path=out_part, planned_count=2)
        assert res_part.status == "mixed"
        assert res_part.mixed_count == 1
        assert res_part.omitted_count == 1
        assert res_part.omissions[0].reason_code == "asset_integrity_failed"


# ---------------------------------------------------------------------------
# 7. Production Render Explicit Fallback, Subtitle Audio Copy & Stale Fence
# ---------------------------------------------------------------------------


class _DummyVideo:
    def __init__(self, vid=None):
        self.id = vid or uuid.uuid4()
        self.topic = "Test Topic"
        self.channel = None
        self.output_path = None
        self.visual_style_id = None
        self.visual_style_snapshot = None


def test_render_explicit_fallback_on_mixer_error_and_subtitle_preserves_mixed_audio(
    mix_env,
    monkeypatch,
):
    tmp_path = mix_env["tmp_path"]
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    monkeypatch.setattr(settings, "render_fps", 30)

    vid = _DummyVideo()
    vdir = tmp_path / str(vid.id)
    vdir.mkdir(parents=True, exist_ok=True)
    img_rel = f"{vid.id}/s1.png"
    (tmp_path / img_rel).write_bytes(create_solid_png(1080, 1920, 25, 35, 45))
    nar_rel = f"{vid.id}/narration.wav"
    (tmp_path / nar_rel).write_bytes(mix_env["nar_wav"].read_bytes())

    plan = ResolvedAudioPlan(
        items=[_make_resolved_item(intention_id="m_ok", asset=mix_env["mus"], anchor=AudioTimingAnchor(kind="entire_video"), prominence="subtle")]
    )
    prev = {
        "storyboard": {
            "storyboard": {
                "scenes": [
                    {
                        "index": 1,
                        "narration": "Testing mixed soundtrack preservation.",
                        "shot_type": "medium",
                        "visual_beats": [{"id": "b1", "order": 1, "motion": {"movement": "push_in", "intensity": "subtle"}}],
                    }
                ],
                "resolved_audio_plan": plan.model_dump(),
            }
        },
        "images": {"images": {"items": [{"index": 1, "status": "ok", "file": img_rel}]}},
        "voiceover": {
            "audio_file": nar_rel,
            "voiceover": {
                "items": [
                    {
                        "index": 1,
                        "status": "ok",
                        "narration": "Testing mixed soundtrack preservation.",
                        "duration_seconds": 4.0,
                        "visual_beats": [{"id": "b1", "order": 1, "start_time": 0.0, "end_time": 4.0}],
                    }
                ]
            },
        },
    }

    # A. Forced AudioMixer failure -> explicit fallback_narration_only (video still succeeds honestly!)
    with patch.object(AudioMixer, "mix_soundtrack", side_effect=RuntimeError("simulated mixer crash")):
        res_fb = generate_render_step(video=vid, prev=prev, step=None, audio_catalog=mix_env["catalog"])
        assert Path(res_fb["video_path"]).is_file()
        assert res_fb["render"]["audio_source"] == "continuous"
        assert res_fb["render"]["audio_mix"]["status"] == "fallback_narration_only"
        assert res_fb["render"]["audio_mix"]["fallback_used"] is True
        assert "simulated mixer crash" in res_fb["render"]["audio_mix"]["fallback_reason"]

    # B. Normal mixed render -> then run subtitles burn-in and verify mixed soundtrack is preserved (-c:a copy)!
    res_mix = generate_render_step(video=vid, prev=prev, step=None, audio_catalog=mix_env["catalog"])
    assert res_mix["render"]["audio_source"] == "mixed_soundtrack"
    assert res_mix["render"]["audio_mix"]["status"] == "mixed"
    mixed_mp4 = Path(res_mix["video_path"])
    mixed_aac_meas = measure_stereo_audio(mixed_mp4)

    vid.output_path = str(mixed_mp4)
    prev_sub = {**prev, "render": res_mix["render"]}
    sub_res = generate_subtitles_step(video=vid, prev=prev_sub, step=None, subtitle_provider=get_subtitle_provider("mock"))
    captioned_mp4 = Path(sub_res["captioned_video_path"])
    assert captioned_mp4.is_file()
    cap_aac_meas = measure_stereo_audio(captioned_mp4)

    # Captioned MP4 preserved the exact mixed soundtrack (identical LUFS & RMS within 0.05 dB, NOT raw narration!)
    assert abs((cap_aac_meas.integrated_lufs or 0.0) - (mixed_aac_meas.integrated_lufs or 0.0)) < 0.05
    assert abs((cap_aac_meas.rms_dbfs or 0.0) - (mixed_aac_meas.rms_dbfs or 0.0)) < 0.05


def test_stale_render_publication_protection_preserved(tmp_path: Path):
    """Verify atomic_promote_file rejects superseded render outputs when visual/audio state changes."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.models import Base, Channel, User, Video, VideoStep

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    sess = Session()
    try:
        u = User(id=uuid.uuid4(), email="fence@test.invalid", password_hash="x")
        ch = Channel(id=uuid.uuid4(), user_id=u.id, name="Fence Channel")
        v = Video(id=uuid.uuid4(), channel_id=ch.id, topic="Stale Fence Test", visual_style_id="style_a")
        st = VideoStep(id=uuid.uuid4(), video_id=v.id, name="render", position=7, status="stale")
        sess.add_all([u, ch, v, st])
        sess.commit()

        temp_mp4 = tmp_path / "temp.mp4"
        temp_mp4.write_bytes(b"fake_mixed_mp4")
        final_mp4 = tmp_path / "final.mp4"

        with pytest.raises(RenderPipelineError, match="superseded"):
            atomic_promote_file(
                temp_path=temp_mp4,
                final_path=final_mp4,
                session=sess,
                video_id=v.id,
                expected_hash=None,
                expected_style_id="style_a",
                expected_execution_id="exec_old",
                step_name="render",
            )
        assert not final_mp4.exists()
    finally:
        sess.close()


# ---------------------------------------------------------------------------
# 8. Real Local Library Checksum Preservation Under Mixing
# ---------------------------------------------------------------------------


def test_real_library_checksums_unchanged_after_mixing(tmp_path: Path):
    real_cat = AudioLibraryCatalog(settings.resolved_audio_library_dir)
    eligible = real_cat.search(asset_type="music", eligible_only=True)
    if not eligible:
        pytest.skip("Real local audio library not populated.")

    asset = eligible[0]
    asset_abs = real_cat.library_dir / asset.technical.path
    before_sha = compute_file_checksum(asset_abs)

    sr = CANONICAL_SAMPLE_RATE
    t2 = np.arange(2 * sr) / sr
    nar = (0.18 * np.sin(2 * np.pi * 240 * t2)).astype(np.float32)
    nar_wav = tmp_path / "nar2s.wav"
    sf.write(nar_wav, nar, sr, subtype="PCM_16")

    plan = ResolvedAudioPlan(
        items=[_make_resolved_item(intention_id="real_m", asset=asset, anchor=AudioTimingAnchor(kind="entire_video"), prominence="subtle")]
    )
    timing = AudioTimingContext(narration_duration_seconds=2.0, output_video_duration_seconds=2.0, scenes=[SceneTimingInterval(scene_index=1, start_time=0.0, end_time=2.0)])
    tl = AudioTimelineResolver(catalog=real_cat).resolve_timeline(plan, timing)

    with AudioProcessor(catalog=real_cat).process_timeline(tl) as pres:
        res = AudioMixer().mix_soundtrack(narration_path=nar_wav, processing_result=pres, output_path=tmp_path / "real_mix.wav")
        assert res.status == "mixed"

    assert compute_file_checksum(asset_abs) == before_sha
