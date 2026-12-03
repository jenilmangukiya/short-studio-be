"""Comprehensive Phase 3D.2 tests for Non-Destructive FFmpeg Audio Processing."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
import soundfile as sf

from app.audio.catalog import AudioLibraryCatalog
from app.audio.inspector import compute_file_checksum
from app.audio.planning import (
    AudioIntention,
    AudioPlaybackIntent,
    AudioTimingAnchor,
    ResolvedAudioItem,
    ResolvedAudioPlan,
    ResolvedPlaybackPlan,
    SourceRegionSelection,
)
from app.audio.processor import (
    AudioProcessor,
    CANONICAL_CHANNELS,
    CANONICAL_PCM_CODEC,
    CANONICAL_SAMPLE_RATE,
    MAX_LOOP_CYCLES,
    build_crossfade_loop_filter_chain,
    seconds_to_samples,
)
from app.audio.timeline import (
    AlignedWordTiming,
    AudioTimelineResolver,
    AudioTimingContext,
    BeatTimingInterval,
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
    AudioTimeRegion,
)
from app.config import settings


# ---------------------------------------------------------------------------
# Helpers: Synthetic Signal Generators & Isolated Test Catalog
# ---------------------------------------------------------------------------


def _write_signal_wav(
    path: Path,
    samples: np.ndarray,
    sample_rate: int = 44100,
    subtype: str = "PCM_16",
) -> tuple[str, int]:
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(path, samples, sample_rate, subtype=subtype)
    return compute_file_checksum(path), path.stat().st_size


def _register_asset(
    catalog: AudioLibraryCatalog,
    *,
    asset_id: str,
    asset_type: str,
    rel_path: str,
    samples: np.ndarray,
    sample_rate: int = 44100,
    subtype: str = "PCM_16",
    loop_suitable: bool = False,
    loop_verified: bool = False,
    usable_regions: list[AudioTimeRegion] | None = None,
    eligible: bool = True,
) -> AudioAsset:
    abs_path = catalog.library_dir / rel_path
    sha, size_bytes = _write_signal_wav(abs_path, samples, sample_rate=sample_rate, subtype=subtype)
    ch = 1 if samples.ndim == 1 else int(samples.shape[1])
    dur = round(len(samples) / float(sample_rate), 4)
    asset = AudioAsset(
        id=asset_id,
        name=asset_id.replace("_", " ").title(),
        asset_type=asset_type,  # type: ignore[arg-type]
        description=f"Synthetic processor test asset {asset_id}",
        tags=[asset_type, "test"],
        moods=["neutral"],
        technical=AudioTechnicalMetadata(
            path=rel_path,
            format="wav",
            duration_seconds=dur,
            sample_rate=sample_rate,
            channels=ch,
            file_size_bytes=size_bytes,
            checksum=sha,
            loudness=AudioLoudness(
                integrated_lufs=-20.0,
                rms_dbfs=-21.0,
                sample_peak_dbfs=-3.0,
                true_peak_dbtp=-3.0,
            ),
            loop_suitable=loop_suitable,
            loop_verified=loop_verified,
            usable_regions=usable_regions or [],
        ),
        license=AudioLicense(
            acquisition_method="manual",
            source_provider="synthetic_test",
            license_id="CC0-1.0",
            commercial_use_allowed=eligible,
            attribution_required=False,
            verification_status="verified" if eligible else "ineligible",
            verification_date="2026-12-02",
        ),
    )
    catalog.register_asset(asset, check_file_on_disk=True)
    return asset


def _make_placement(
    *,
    intention_id: str,
    asset: AudioAsset,
    source_start: float,
    source_end: float,
    tl_start: float,
    tl_end: float,
    behavior: str = "one_shot",
    loop_plan: LoopExecutionPlan | None = None,
    fade_in: float = 0.0,
    fade_out: float = 0.0,
    prominence: str = "moderate",
    occurrence_id: str | None = None,
    occurrence_index: int | None = None,
    end_boundary_truncated: bool = False,
    original_source_end_sec: float | None = None,
) -> ExecutableAudioPlacement:
    play_dur = round(tl_end - tl_start, 4)
    seg_dur = round(source_end - source_start, 4)
    lp = loop_plan or LoopExecutionPlan(
        strategy="none",
        loop_verified=asset.technical.loop_verified,
        cycle_count=1,
        source_segment_seconds=seg_dur,
        crossfade_seconds=0.0,
        effective_cycle_duration_seconds=seg_dur,
        final_trim_seconds=play_dur,
    )
    return ExecutableAudioPlacement(
        intention_id=intention_id,
        occurrence_id=occurrence_id,
        occurrence_index=occurrence_index,
        asset_id=asset.id,
        asset_path=asset.technical.path,
        asset_checksum=asset.technical.checksum,
        asset_type=asset.asset_type,
        playback_behavior=behavior,  # type: ignore[arg-type]
        source_start_sec=source_start,
        source_end_sec=source_end,
        timeline_start_sec=tl_start,
        timeline_end_sec=tl_end,
        loop_plan=lp,
        fade_in_seconds=fade_in,
        fade_out_seconds=fade_out,
        prominence=prominence,  # type: ignore[arg-type]
        source_loudness=asset.technical.loudness,
        end_boundary_truncated=end_boundary_truncated,
        original_source_end_sec=original_source_end_sec,
    )


def _wrap_timeline(
    placements: list[ExecutableAudioPlacement],
    *,
    duration: float = 30.0,
    omitted_cues: list | None = None,
) -> ExecutableAudioTimeline:
    return ExecutableAudioTimeline(
        narration_duration_seconds=duration,
        output_video_duration_seconds=duration,
        timing_source="aligned",
        placements=placements,
        omitted_cues=omitted_cues or [],
    )


@pytest.fixture()
def proc_catalog(tmp_path: Path) -> AudioLibraryCatalog:
    """Isolated temp audio library with deterministic diagnostic signals."""
    cat = AudioLibraryCatalog(tmp_path / "lib")
    sr = 44100

    # 1. 30-second footsteps-like signal with 220 Hz in 0..7s, 880 Hz in 7..15s, 330 Hz in 15..30s
    t30 = np.arange(30 * sr) / sr
    s30 = np.zeros(30 * sr, dtype=np.float32)
    s30[: 7 * sr] = 0.25 * np.sin(2 * np.pi * 220 * t30[: 7 * sr])
    s30[7 * sr : 15 * sr] = 0.40 * np.sin(2 * np.pi * 880 * t30[7 * sr : 15 * sr])
    s30[15 * sr :] = 0.20 * np.sin(2 * np.pi * 330 * t30[15 * sr :])
    _register_asset(
        cat,
        asset_id="sfx_30s_banded",
        asset_type="sfx",
        rel_path="sfx/sfx_30s_banded.wav",
        samples=np.column_stack([s30, s30]),
        sample_rate=sr,
        usable_regions=[AudioTimeRegion(start_sec=7.0, end_sec=15.0, description="880Hz band", event_identity="footsteps", verification_status="verified")],
    )

    # 2. 0.25s crisp 1-sample impulse at sample 0 (for exact sample-level onset testing!)
    imp = np.zeros((int(0.25 * sr), 2), dtype=np.float32)
    imp[0] = 0.75
    imp[1:200] = (0.3 * np.exp(-np.arange(199) / 30.0))[:, None]
    _register_asset(
        cat,
        asset_id="sfx_impulse_click",
        asset_type="sfx",
        rel_path="sfx/sfx_impulse_click.wav",
        samples=imp,
        sample_rate=sr,
    )

    # 3. 10.0s steady mono 48kHz tone (tests mono->stereo + 48k->44.1k resampling + crossfade looping!)
    sr48 = 48000
    t10 = np.arange(10 * sr48) / sr48
    s10 = (0.25 * np.sin(2 * np.pi * 220 * t10)).astype(np.float32)
    _register_asset(
        cat,
        asset_id="amb_10s_mono48k",
        asset_type="ambience",
        rel_path="ambience/amb_10s_mono48k.wav",
        samples=s10,
        sample_rate=sr48,
        loop_suitable=True,
        loop_verified=False,
    )

    # 4. 2.0s one-shot with loud decaying first 1.0s and ultra-quiet tail 1.0..2.0s (safe end truncation)
    t2 = np.arange(2 * sr) / sr
    quiet_tail = (0.60 * np.exp(-t2 / 0.22) * np.sin(2 * np.pi * 440 * t2)).astype(np.float32)
    _register_asset(
        cat,
        asset_id="sfx_quiet_tail_2s",
        asset_type="sfx",
        rel_path="sfx/sfx_quiet_tail_2s.wav",
        samples=np.column_stack([quiet_tail, quiet_tail]),
        sample_rate=sr,
    )

    # 5. 2.0s one-shot whose main loud crescendo hits in the final 0.3s (1.7..2.0s -> UNSAFE end truncation!)
    late_hit = np.zeros(2 * sr, dtype=np.float32)
    late_hit[: int(1.7 * sr)] = 0.05 * np.sin(2 * np.pi * 300 * t2[: int(1.7 * sr)])
    late_hit[int(1.7 * sr) :] = 0.70 * np.sin(2 * np.pi * 500 * t2[int(1.7 * sr) :])
    _register_asset(
        cat,
        asset_id="sfx_late_crescendo_2s",
        asset_type="sfx",
        rel_path="sfx/sfx_late_crescendo_2s.wav",
        samples=np.column_stack([late_hit, late_hit]),
        sample_rate=sr,
    )

    # 6. 12.0s continuous music pad
    t12 = np.arange(12 * sr) / sr
    mus12 = (0.18 * np.sin(2 * np.pi * 165 * t12)).astype(np.float32)
    _register_asset(
        cat,
        asset_id="music_12s_pad",
        asset_type="music",
        rel_path="music/music_12s_pad.wav",
        samples=np.column_stack([mus12, mus12]),
        sample_rate=sr,
    )

    return cat


# ---------------------------------------------------------------------------
# 1 & 2. Sample-Accurate Source Extraction & Spectral Content Verification
# ---------------------------------------------------------------------------


def test_sample_accurate_source_extraction_from_30s_recording(proc_catalog: AudioLibraryCatalog):
    asset = proc_catalog.get("sfx_30s_banded")
    assert asset is not None
    pl = _make_placement(
        intention_id="extract_4s",
        asset=asset,
        source_start=7.0,
        source_end=11.0,
        tl_start=12.0,
        tl_end=16.0,
        behavior="partial_excerpt",
    )
    tl = _wrap_timeline([pl], duration=20.0)
    proc = AudioProcessor(catalog=proc_catalog)

    with proc.process_timeline(tl) as res:
        assert res.omissions == []
        assert len(res.contributions) == 1
        c = res.contributions[0]
        assert c.processed_sample_count == 4 * CANONICAL_SAMPLE_RATE
        assert c.measurements.decoded_duration_seconds == 4.0
        assert c.measurements.duration_error_samples == 0
        assert c.source_start_sample == 7 * CANONICAL_SAMPLE_RATE
        assert c.source_end_sample == 11 * CANONICAL_SAMPLE_RATE
        assert c.timeline_start_sample == 12 * CANONICAL_SAMPLE_RATE
        assert c.timeline_end_sample == 16 * CANONICAL_SAMPLE_RATE

        # Verify actual extracted audio is the 880 Hz band (7..11s), NOT 220 Hz (0..4s)!
        data, sr = sf.read(res.resolve_clip_path(c), dtype="float32")
        assert sr == CANONICAL_SAMPLE_RATE
        assert data.shape == (4 * CANONICAL_SAMPLE_RATE, 2)
        spectrum = np.abs(np.fft.rfft(data[:44100, 0]))
        freqs = np.fft.rfftfreq(44100, d=1.0 / sr)
        dom_freq = float(freqs[int(np.argmax(spectrum))])
        assert abs(dom_freq - 880.0) < 2.0


# ---------------------------------------------------------------------------
# 3. Sample-Accurate Impulse Placement & Leading Silence
# ---------------------------------------------------------------------------


def test_sample_accurate_impulse_placement_zero_sample_drift(
    proc_catalog: AudioLibraryCatalog,
    tmp_path: Path,
):
    imp = proc_catalog.get("sfx_impulse_click")
    assert imp is not None
    t_onset = 1.2345  # Exact non-round timestamp
    pl = _make_placement(
        intention_id="imp_exact",
        asset=imp,
        source_start=0.0,
        source_end=0.25,
        tl_start=t_onset,
        tl_end=round(t_onset + 0.25, 4),
        behavior="one_shot",
    )
    tl = _wrap_timeline([pl], duration=3.0)
    proc = AudioProcessor(catalog=proc_catalog)

    with proc.process_timeline(tl, measure_loudness=False) as res:
        out_wav = tmp_path / "placed_impulse.wav"
        info = proc.materialize_placed_track(res, out_wav)
        expected_total = seconds_to_samples(3.0, CANONICAL_SAMPLE_RATE)
        expected_onset = seconds_to_samples(t_onset, CANONICAL_SAMPLE_RATE)

        assert info["sample_count"] == expected_total
        data, sr = sf.read(out_wav, dtype="float32")
        assert sr == CANONICAL_SAMPLE_RATE
        assert len(data) == expected_total
        # Leading silence before onset is strictly zero
        assert float(np.max(np.abs(data[:expected_onset]))) == 0.0
        # Impulse peak lands at the EXACT target sample (0-sample drift!)
        peak_idx = int(np.argmax(np.abs(data[:, 0])))
        assert peak_idx == expected_onset


# ---------------------------------------------------------------------------
# 4. Crossfade Loop Execution (10s, 1s xfade, 4 cycles = 37s -> exact 29s) & O(log N) Graph
# ---------------------------------------------------------------------------


def test_crossfade_loop_execution_exact_29s_and_binary_filtergraph(proc_catalog: AudioLibraryCatalog):
    amb = proc_catalog.get("amb_10s_mono48k")  # Also exercises mono 48kHz -> stereo 44.1kHz conversion!
    assert amb is not None

    # Verify O(log N) binary filtergraph builds cleanly for odd & even cycle counts
    for n_cyc in (2, 3, 4, 5, 7, 13):
        fg = build_crossfade_loop_filter_chain(
            input_label="seg", output_label="looped", cycle_count=n_cyc, crossfade_samples=44100
        )
        assert "[looped]" in fg
        # Must use far fewer acrossfade nodes than linear N-1 for large N
        assert fg.count("acrossfade=") <= 2 * n_cyc.bit_length()

    lp = LoopExecutionPlan(
        strategy="crossfade_loop",
        loop_verified=False,
        cycle_count=4,
        source_segment_seconds=10.0,
        crossfade_seconds=1.0,
        effective_cycle_duration_seconds=37.0,
        final_trim_seconds=29.0,
    )
    pl = _make_placement(
        intention_id="loop_29s",
        asset=amb,
        source_start=0.0,
        source_end=10.0,
        tl_start=0.0,
        tl_end=29.0,
        behavior="loop_or_extend",
        loop_plan=lp,
        fade_in=1.0,
        fade_out=1.5,
    )
    tl = _wrap_timeline([pl], duration=29.0)
    proc = AudioProcessor(catalog=proc_catalog)

    with proc.process_timeline(tl) as res:
        assert res.omissions == []
        c = res.contributions[0]
        assert c.loop_applied is True
        assert c.loop_cycles == 4
        assert c.loop_verified is False  # Never falsely marked verified!
        assert c.processed_sample_count == 29 * CANONICAL_SAMPLE_RATE
        assert c.measurements.decoded_duration_seconds == 29.0
        assert c.measurements.duration_error_samples == 0
        assert c.measurements.sample_rate == CANONICAL_SAMPLE_RATE
        assert c.measurements.channels == CANONICAL_CHANNELS
        assert c.measurements.loop_boundary_max_step is not None


# ---------------------------------------------------------------------------
# 5. Repeated Individual Events (Deduplication + 3 Independent Impulse Onsets)
# ---------------------------------------------------------------------------


def test_repeated_events_deduplicates_segment_and_places_independently(
    proc_catalog: AudioLibraryCatalog,
    tmp_path: Path,
):
    imp = proc_catalog.get("sfx_impulse_click")
    assert imp is not None
    onsets = [0.50, 1.75, 3.10]
    placements = [
        _make_placement(
            intention_id="three_clicks",
            occurrence_id=f"three_clicks_occ_{i}",
            occurrence_index=i,
            asset=imp,
            source_start=0.0,
            source_end=0.25,
            tl_start=t0,
            tl_end=round(t0 + 0.25, 4),
            behavior="repeated_events",
        )
        for i, t0 in enumerate(onsets, start=1)
    ]
    tl = _wrap_timeline(placements, duration=4.0)
    proc = AudioProcessor(catalog=proc_catalog)

    with proc.process_timeline(tl, measure_loudness=False) as res:
        assert res.unique_clips_processed == 1
        assert res.reused_clip_count == 2
        assert [c.reused_processed_segment for c in res.contributions] == [False, True, True]
        assert all(not c.loop_applied and c.loop_cycles == 1 for c in res.contributions)

        out_wav = tmp_path / "three_impulses.wav"
        proc.materialize_placed_track(res, out_wav)
        data, _ = sf.read(out_wav, dtype="float32")
        for t0 in onsets:
            idx = seconds_to_samples(t0, CANONICAL_SAMPLE_RATE)
            assert abs(data[idx, 0]) > 0.70
            assert abs(data[idx - 1, 0]) < 1e-4


# ---------------------------------------------------------------------------
# 6. Fade Processing (Fade-In, Fade-Out, Zero-Duration Fades)
# ---------------------------------------------------------------------------


def test_fade_processing_and_zero_fade_preservation(proc_catalog: AudioLibraryCatalog):
    mus = proc_catalog.get("music_12s_pad")
    assert mus is not None

    pl_faded = _make_placement(
        intention_id="faded_4s",
        asset=mus,
        source_start=0.0,
        source_end=4.0,
        tl_start=0.0,
        tl_end=4.0,
        behavior="continuous",
        fade_in=1.0,
        fade_out=1.0,
    )
    pl_raw = _make_placement(
        intention_id="raw_4s",
        asset=mus,
        source_start=0.0,
        source_end=4.0,
        tl_start=0.0,
        tl_end=4.0,
        behavior="continuous",
        fade_in=0.0,
        fade_out=0.0,
    )
    tl = _wrap_timeline([pl_faded, pl_raw], duration=4.0)
    proc = AudioProcessor(catalog=proc_catalog)

    with proc.process_timeline(tl, measure_loudness=False) as res:
        by_id = {c.intention_id: c for c in res.contributions}
        faded, _ = sf.read(res.resolve_clip_path(by_id["faded_4s"]), dtype="float32")
        raw, _ = sf.read(res.resolve_clip_path(by_id["raw_4s"]), dtype="float32")

        # Faded clip starts near zero, reaches full body in middle, ends near zero
        assert float(np.max(np.abs(faded[:44]))) < 0.005
        assert float(np.max(np.abs(faded[-44:]))) < 0.005
        assert float(np.max(np.abs(faded[88200:90000]))) > 0.15

        # Zero-fade clip preserves full amplitude right at start and end
        assert float(np.max(np.abs(raw[:220]))) > 0.15
        assert float(np.max(np.abs(raw[-220:]))) > 0.15


# ---------------------------------------------------------------------------
# 7. End-Boundary Decoded Tail-Energy Safety Check (Section 5)
# ---------------------------------------------------------------------------


def test_end_boundary_decoded_tail_energy_accepts_quiet_tail_and_rejects_active_crescendo(
    proc_catalog: AudioLibraryCatalog,
):
    quiet_tail = proc_catalog.get("sfx_quiet_tail_2s")
    late_hit = proc_catalog.get("sfx_late_crescendo_2s")
    assert quiet_tail and late_hit

    # Both have 1.7s remaining out of 2.0s (85% -> passes static timeline ratio!)
    # Decoded waveform check must ACCEPT quiet_tail and REJECT late_hit!
    pl_safe = _make_placement(
        intention_id="safe_tail_cut",
        asset=quiet_tail,
        source_start=0.0,
        source_end=1.7,
        tl_start=8.3,
        tl_end=10.0,
        behavior="one_shot",
        fade_out=0.15,
        end_boundary_truncated=True,
        original_source_end_sec=2.0,
    )
    pl_unsafe = _make_placement(
        intention_id="unsafe_crescendo_cut",
        asset=late_hit,
        source_start=0.0,
        source_end=1.7,
        tl_start=8.3,
        tl_end=10.0,
        behavior="one_shot",
        fade_out=0.15,
        end_boundary_truncated=True,
        original_source_end_sec=2.0,
    )
    tl = _wrap_timeline([pl_safe, pl_unsafe], duration=10.0)
    proc = AudioProcessor(catalog=proc_catalog)

    with proc.process_timeline(tl, measure_loudness=False) as res:
        assert [c.intention_id for c in res.contributions] == ["safe_tail_cut"]
        assert any("Verified end-boundary tail truncation safe" in w for w in res.contributions[0].warnings)

        om_map = {o.intention_id: o for o in res.omissions}
        assert "unsafe_crescendo_cut" in om_map
        assert om_map["unsafe_crescendo_cut"].reason_code == "transient_unsafe_end_truncation"


# ---------------------------------------------------------------------------
# 8. Overlapping Independent Contributions & Bus Separation
# ---------------------------------------------------------------------------


def test_overlapping_independent_contributions_and_bus_separation(
    proc_catalog: AudioLibraryCatalog,
    tmp_path: Path,
):
    mus = proc_catalog.get("music_12s_pad")
    amb = proc_catalog.get("amb_10s_mono48k")
    imp = proc_catalog.get("sfx_impulse_click")
    assert mus and amb and imp

    tl = _wrap_timeline(
        [
            _make_placement(intention_id="m_bed", asset=mus, source_start=0.0, source_end=5.0, tl_start=0.0, tl_end=5.0, behavior="continuous"),
            _make_placement(intention_id="a_bed", asset=amb, source_start=0.0, source_end=5.0, tl_start=0.0, tl_end=5.0, behavior="continuous"),
            _make_placement(intention_id="s_hit", asset=imp, source_start=0.0, source_end=0.25, tl_start=2.0, tl_end=2.25, behavior="one_shot"),
        ],
        duration=5.0,
    )
    proc = AudioProcessor(catalog=proc_catalog)
    with proc.process_timeline(tl, measure_loudness=False) as res:
        assert len(res.contributions_for_bus("music")) == 1
        assert len(res.contributions_for_bus("ambience")) == 1
        assert len(res.contributions_for_bus("sfx")) == 1
        # Short 0.25s SFX clip is stored at 0.25s (NOT bloated to 5.0s!)
        sfx_c = res.contributions_for_bus("sfx")[0]
        assert sfx_c.processed_sample_count == seconds_to_samples(0.25, CANONICAL_SAMPLE_RATE)

        combined = tmp_path / "overlapping_unity.wav"
        info = proc.materialize_placed_track(res, combined)
        assert info["placed_count"] == 3
        assert info["sample_count"] == 5 * CANONICAL_SAMPLE_RATE


# ---------------------------------------------------------------------------
# 9. Security, Integrity, Symlink Escape, Corrupted File & Sibling Isolation
# ---------------------------------------------------------------------------


def test_missing_tampered_ineligible_symlink_corrupted_and_invalid_loop_isolated(
    proc_catalog: AudioLibraryCatalog,
    tmp_path: Path,
):
    mus = proc_catalog.get("music_12s_pad")
    imp = proc_catalog.get("sfx_impulse_click")
    amb = proc_catalog.get("amb_10s_mono48k")
    quiet = proc_catalog.get("sfx_quiet_tail_2s")
    late = proc_catalog.get("sfx_late_crescendo_2s")
    assert mus and imp and amb and quiet and late

    # Good sibling placement must succeed despite all bad siblings!
    pl_good = _make_placement(intention_id="good_sibling", asset=mus, source_start=0.0, source_end=2.0, tl_start=0.0, tl_end=2.0, behavior="continuous")
    pl_missing = _make_placement(intention_id="bad_missing", asset=imp, source_start=0.0, source_end=0.25, tl_start=1.0, tl_end=1.25)
    pl_tampered = _make_placement(intention_id="bad_tampered", asset=quiet, source_start=0.0, source_end=1.0, tl_start=1.0, tl_end=2.0)
    pl_ineligible = _make_placement(intention_id="bad_ineligible", asset=amb, source_start=0.0, source_end=2.0, tl_start=0.0, tl_end=2.0, behavior="continuous")
    pl_corrupt = _make_placement(intention_id="bad_corrupt", asset=late, source_start=0.0, source_end=1.0, tl_start=2.0, tl_end=3.0)
    pl_bad_loop = _make_placement(
        intention_id="bad_loop_cycles",
        asset=mus,
        source_start=0.0,
        source_end=1.0,
        tl_start=0.0,
        tl_end=10.0,
        behavior="loop_or_extend",
        loop_plan=LoopExecutionPlan(
            strategy="crossfade_loop",
            cycle_count=MAX_LOOP_CYCLES + 5,
            source_segment_seconds=1.0,
            crossfade_seconds=0.1,
            effective_cycle_duration_seconds=60.0,
            final_trim_seconds=10.0,
        ),
    )

    # 1. Delete imp file
    (proc_catalog.library_dir / imp.technical.path).unlink()

    # 2. Tamper quiet file preserving exact byte size
    q_abs = proc_catalog.library_dir / quiet.technical.path
    qb = bytearray(q_abs.read_bytes())
    qb[-5] ^= 0xFF
    q_abs.write_bytes(bytes(qb))

    # 3. Mark amb ineligible
    proc_catalog.update_asset_metadata(
        amb.id,
        license_updates={"verification_status": "ineligible", "commercial_use_allowed": False},
    )

    # 4. Replace late file with valid-checksum garbage bytes so ffprobe catches corrupted audio!
    late_abs = proc_catalog.library_dir / late.technical.path
    garbage = b"NOT_A_VALID_WAV_HEADER" * 200
    late_abs.write_bytes(garbage)
    # Update catalog metadata directly to match garbage checksum so integrity check passes and ffprobe catches corruption
    cat_obj = proc_catalog.load_catalog()
    for a in cat_obj.assets:
        if a.id == late.id:
            a.technical.file_size_bytes = len(garbage)
            a.technical.checksum = compute_file_checksum(late_abs)
            pl_corrupt.asset_checksum = a.technical.checksum
    proc_catalog._save_catalog(cat_obj)

    tl = _wrap_timeline([pl_good, pl_missing, pl_tampered, pl_ineligible, pl_corrupt, pl_bad_loop], duration=10.0)
    proc = AudioProcessor(catalog=proc_catalog)

    with proc.process_timeline(tl, measure_loudness=False) as res:
        # Good sibling survived untouched!
        assert [c.intention_id for c in res.contributions] == ["good_sibling"]
        om = {o.intention_id: o.reason_code for o in res.omissions}
        assert om["bad_missing"] == "asset_integrity_failed"
        assert om["bad_tampered"] == "asset_integrity_failed"
        assert om["bad_ineligible"] == "asset_ineligible"
        assert om["bad_corrupt"] == "corrupted_or_unsupported_audio"
        assert om["bad_loop_cycles"] == "invalid_loop_plan"


def test_symlink_escape_rejected(proc_catalog: AudioLibraryCatalog, tmp_path: Path):
    outside = tmp_path / "outside_secret.wav"
    outside.write_bytes(b"RIFF0000WAVE")
    imp = proc_catalog.get("sfx_impulse_click")
    assert imp is not None
    imp_abs = proc_catalog.library_dir / imp.technical.path
    imp_abs.unlink()
    os.symlink(outside, imp_abs)

    pl = _make_placement(intention_id="symlink_escape", asset=imp, source_start=0.0, source_end=0.25, tl_start=0.0, tl_end=0.25)
    proc = AudioProcessor(catalog=proc_catalog)
    with proc.process_timeline(_wrap_timeline([pl], duration=2.0), measure_loudness=False) as res:
        assert res.contributions == []
        assert res.omissions[0].reason_code == "unsafe_path"


# ---------------------------------------------------------------------------
# 10. Subprocess Failure, Timeout Handling & Temporary Workspace Cleanup
# ---------------------------------------------------------------------------


def test_subprocess_failure_timeout_and_temp_workspace_cleanup(proc_catalog: AudioLibraryCatalog):
    mus = proc_catalog.get("music_12s_pad")
    assert mus is not None
    pl = _make_placement(intention_id="m1", asset=mus, source_start=0.0, source_end=2.0, tl_start=0.0, tl_end=2.0, behavior="continuous")
    tl = _wrap_timeline([pl], duration=4.0)
    proc = AudioProcessor(catalog=proc_catalog, ffmpeg_timeout_seconds=5.0)

    # 1. Subprocess failure
    with patch.object(AudioProcessor, "_run_ffmpeg", side_effect=RuntimeError("mock ffmpeg error")):
        with proc.process_timeline(tl, measure_loudness=False) as res:
            ws_path = res.workspace_dir
            assert ws_path is not None and ws_path.exists()
            assert res.contributions == []
            assert res.omissions[0].reason_code == "ffmpeg_processing_failed"
            # Ephemeral workspace_dir must NEVER appear in serialized JSON!
            assert "workspace_dir" not in res.model_dump()
        # Cleaned up automatically on context exit!
        assert not ws_path.exists()

    # 2. Timeout handling
    with patch.object(AudioProcessor, "_run_ffmpeg", side_effect=subprocess.TimeoutExpired(cmd=["ffmpeg"], timeout=5.0)):
        with proc.process_timeline(tl, measure_loudness=False) as res:
            ws_path2 = res.workspace_dir
            assert res.omissions[0].reason_code == "ffmpeg_timeout"
        assert ws_path2 is not None and not ws_path2.exists()


# ---------------------------------------------------------------------------
# 11. Deterministic Execution & Silent Plan
# ---------------------------------------------------------------------------


def test_deterministic_execution_and_silent_timeline(proc_catalog: AudioLibraryCatalog, tmp_path: Path):
    mus = proc_catalog.get("music_12s_pad")
    assert mus is not None
    pl = _make_placement(intention_id="det_m", asset=mus, source_start=0.0, source_end=2.0, tl_start=0.0, tl_end=2.0, behavior="continuous", fade_in=0.2, fade_out=0.3)
    tl = _wrap_timeline([pl], duration=2.0)
    proc = AudioProcessor(catalog=proc_catalog)

    with proc.process_timeline(tl, measure_loudness=False) as r1, proc.process_timeline(tl, measure_loudness=False) as r2:
        d1 = r1.model_dump()
        d2 = r2.model_dump()
        d1.pop("processing_elapsed_seconds")
        d2.pop("processing_elapsed_seconds")
        assert d1 == d2
        assert r1.contributions[0].clip_sha256 == r2.contributions[0].clip_sha256

    # Silent timeline -> 0 clips, exact silence WAV when materialized
    empty_tl = _wrap_timeline([], duration=1.5)
    with proc.process_timeline(empty_tl) as r_empty:
        assert r_empty.contributions == []
        assert r_empty.unique_clips_processed == 0
        assert r_empty.workspace_dir is None
        sil_wav = tmp_path / "silence.wav"
        info = proc.materialize_placed_track(r_empty, sil_wav)
        assert info["sample_count"] == seconds_to_samples(1.5, CANONICAL_SAMPLE_RATE)
        data, _ = sf.read(sil_wav, dtype="float32")
        assert float(np.max(np.abs(data))) == 0.0


# ---------------------------------------------------------------------------
# 12. Real Local Library Multi-Format Conversion (WAV, FLAC, OGG, MP3) & Checksum Integrity
# ---------------------------------------------------------------------------


def test_real_library_multiformat_conversion_and_zero_source_modification():
    real_cat = AudioLibraryCatalog(settings.resolved_audio_library_dir)
    eligible = real_cat.search(eligible_only=True)
    if len(eligible) < 10:
        pytest.skip("Real local audio library not populated.")

    # Pick one eligible asset of each format present (wav, flac, ogg, mp3)
    by_fmt: dict[str, AudioAsset] = {}
    for a in eligible:
        fmt = a.technical.format.lower()
        if fmt in ("wav", "flac", "ogg", "mp3") and fmt not in by_fmt and a.technical.duration_seconds >= 1.5:
            by_fmt[fmt] = a
    assert {"wav", "flac", "ogg", "mp3"}.issubset(by_fmt.keys())

    before_shas = {fmt: compute_file_checksum(real_cat.library_dir / a.technical.path) for fmt, a in by_fmt.items()}

    placements = [
        _make_placement(
            intention_id=f"fmt_{fmt}",
            asset=a,
            source_start=0.0,
            source_end=1.0,
            tl_start=0.0,
            tl_end=1.0,
            behavior="partial_excerpt",
        )
        for fmt, a in sorted(by_fmt.items())
    ]
    tl = _wrap_timeline(placements, duration=2.0)
    proc = AudioProcessor(catalog=real_cat)

    with proc.process_timeline(tl) as res:
        assert res.omissions == []
        assert len(res.contributions) == 4
        for c in res.contributions:
            assert c.processed_sample_count == CANONICAL_SAMPLE_RATE
            assert c.measurements.sample_rate == CANONICAL_SAMPLE_RATE
            assert c.measurements.channels == CANONICAL_CHANNELS
            assert c.audio_format.codec == CANONICAL_PCM_CODEC
            assert c.measurements.duration_error_samples == 0
            # True peak invariant: never lower than all-channel sample peak
            if c.measurements.loudness.sample_peak_dbfs is not None and c.measurements.loudness.true_peak_dbtp is not None:
                assert c.measurements.loudness.true_peak_dbtp >= c.measurements.loudness.sample_peak_dbfs

    # Verify original library files were NEVER modified
    after_shas = {fmt: compute_file_checksum(real_cat.library_dir / a.technical.path) for fmt, a in by_fmt.items()}
    assert before_shas == after_shas
