"""Comprehensive Phase 3D.1 tests for Deterministic Audio Timeline Resolution."""

from __future__ import annotations

import hashlib
import json
import struct
import wave
from pathlib import Path

import pytest

from app.audio.catalog import AudioLibraryCatalog
from app.audio.planning import (
    AudioIntention,
    AudioPlaybackIntent,
    AudioTimingAnchor,
    ResolvedAudioItem,
    ResolvedAudioPlan,
    ResolvedPlaybackPlan,
    SourceRegionSelection,
)
from app.audio.resolver import AudioResolver
from app.audio.timeline import (
    AlignedWordTiming,
    AudioTimelineResolver,
    AudioTimingContext,
    BeatTimingInterval,
    ExecutableAudioPlacement,
    LoopExecutionPlan,
    SceneTimingInterval,
    build_timing_context_from_alignment,
    build_timing_context_from_render_allocations,
    compute_crossfade_loop_plan,
)
from app.audio.types import (
    AudioAsset,
    AudioLicense,
    AudioLoudness,
    AudioTechnicalMetadata,
    AudioTimeRegion,
)
from app.config import settings
from app.subtitles.types import SubtitleResult, SubtitleSegment, WordTimestamp


# ---------------------------------------------------------------------------
# Helpers: Temp Synthetic Catalog & Authoritative Timing Fixtures
# ---------------------------------------------------------------------------


def _write_test_wav(path: Path, duration_seconds: float, sample_rate: int = 8000, amp: int = 250) -> tuple[str, int]:
    """Write a minimal valid mono PCM WAV file and return (sha256, file_size_bytes)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = max(1, int(round(duration_seconds * sample_rate)))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        sample = struct.pack("<h", amp)
        wf.writeframes(sample * n_frames)
    raw = path.read_bytes()
    return hashlib.sha256(raw).hexdigest(), len(raw)


def _register_synthetic_asset(
    catalog: AudioLibraryCatalog,
    *,
    asset_id: str,
    asset_type: str,
    rel_path: str,
    duration_seconds: float,
    tags: list[str],
    mood: list[str] | None = None,
    intensity: str = "medium",
    loopable: bool = False,
    loop_verified: bool = False,
    regions: list[AudioTimeRegion] | None = None,
    eligible: bool = True,
    integrated_lufs: float = -22.0,
) -> AudioAsset:
    abs_path = catalog.library_dir / rel_path
    amp = 200 + (abs(hash(asset_id)) % 1000)
    checksum, size_bytes = _write_test_wav(abs_path, duration_seconds=duration_seconds, amp=amp)
    asset = AudioAsset(
        id=asset_id,
        name=asset_id.replace("_", " ").title(),
        asset_type=asset_type,  # type: ignore[arg-type]
        description=f"Synthetic test audio {asset_id}",
        tags=tags,
        moods=mood or ["neutral"],
        energy=intensity,
        technical=AudioTechnicalMetadata(
            path=rel_path,
            format="wav",
            duration_seconds=round(duration_seconds, 4),
            sample_rate=8000,
            channels=1,
            file_size_bytes=size_bytes,
            checksum=checksum,
            loudness=AudioLoudness(
                integrated_lufs=integrated_lufs,
                rms_dbfs=integrated_lufs - 1.5,
                sample_peak_dbfs=-2.5,
                true_peak_dbtp=-2.0,
            ),
            loop_suitable=loopable,
            loop_verified=loop_verified,
            usable_regions=regions or [],
        ),
        license=AudioLicense(
            acquisition_method="manual",
            source_provider="synthetic_test",
            source_url="https://example.invalid/test",
            creator="Test Fixture",
            license_id="CC0-1.0",
            license_url="https://creativecommons.org/publicdomain/zero/1.0/",
            commercial_use_allowed=eligible,
            attribution_required=False,
            verification_status="verified" if eligible else "ineligible",
            verification_date="2026-12-01",
            license_evidence="Synthetic test fixture",
        ),
    )
    catalog.register_asset(asset, check_file_on_disk=True)
    return asset


@pytest.fixture()
def synthetic_catalog(tmp_path: Path) -> AudioLibraryCatalog:
    """Isolated temp audio library with verified files for timeline math & integrity tests."""
    lib_dir = tmp_path / "audio_library"
    catalog = AudioLibraryCatalog(lib_dir)

    _register_synthetic_asset(
        catalog,
        asset_id="music_long_score",
        asset_type="music",
        rel_path="music/music_long_score.wav",
        duration_seconds=153.6,
        tags=["orchestral", "mystery", "historical"],
        mood=["suspenseful", "mysterious"],
        intensity="low",
        loopable=False,
        loop_verified=False,
        integrated_lufs=-24.5,
    )
    _register_synthetic_asset(
        catalog,
        asset_id="amb_short_wind",
        asset_type="ambience",
        rel_path="ambience/amb_short_wind.wav",
        duration_seconds=10.0,
        tags=["wind", "coastal", "exterior"],
        mood=["ominous", "cold"],
        intensity="low",
        loopable=True,
        loop_verified=False,
        integrated_lufs=-31.0,
    )
    _register_synthetic_asset(
        catalog,
        asset_id="amb_short_nonloop",
        asset_type="ambience",
        rel_path="ambience/amb_short_nonloop.wav",
        duration_seconds=11.45,
        tags=["wind", "harbor"],
        mood=["calm"],
        intensity="low",
        loopable=False,
        loop_verified=False,
        integrated_lufs=-29.2,
    )
    _register_synthetic_asset(
        catalog,
        asset_id="sfx_footsteps_30s",
        asset_type="sfx",
        rel_path="sfx/sfx_footsteps_30s.wav",
        duration_seconds=30.0,
        tags=["footsteps", "gravel", "walking"],
        mood=["tense"],
        intensity="medium",
        regions=[
            AudioTimeRegion(
                start_sec=7.0,
                end_sec=15.0,
                description="Verified clean steady footsteps on gravel.",
                event_identity="steady_gravel_walk",
                verification_status="verified",
            )
        ],
        integrated_lufs=-21.0,
    )
    _register_synthetic_asset(
        catalog,
        asset_id="sfx_mech_click",
        asset_type="sfx",
        rel_path="sfx/sfx_mech_click.wav",
        duration_seconds=0.45,
        tags=["click", "mechanical", "switch"],
        mood=["clinical"],
        intensity="medium",
        integrated_lufs=-18.5,
    )
    _register_synthetic_asset(
        catalog,
        asset_id="sfx_page_turn_decay",
        asset_type="sfx",
        rel_path="sfx/sfx_page_turn_decay.wav",
        duration_seconds=3.37,
        tags=["paper", "page_turn", "document"],
        mood=["historical"],
        intensity="low",
        integrated_lufs=-25.0,
    )
    _register_synthetic_asset(
        catalog,
        asset_id="sfx_heavy_creak_3s",
        asset_type="sfx",
        rel_path="sfx/sfx_heavy_creak_3s.wav",
        duration_seconds=3.0,
        tags=["wood", "creak", "door"],
        mood=["eerie"],
        intensity="medium",
        integrated_lufs=-19.0,
    )
    return catalog


def _make_timing_context() -> AudioTimingContext:
    """Authoritative 60.0s narration / 60.0333s frame-snapped timing context with 3 scenes, 6 beats, words."""
    return AudioTimingContext(
        narration_duration_seconds=60.0,
        output_video_duration_seconds=60.0333,
        timing_source="render_frame_snapped",
        alignment_hash="test_align_hash_001",
        scenes=[
            SceneTimingInterval(scene_index=1, start_time=0.0, end_time=20.0, speech_start_time=0.75, speech_end_time=19.6),
            SceneTimingInterval(scene_index=2, start_time=20.0, end_time=42.0, speech_start_time=20.2, speech_end_time=41.5),
            SceneTimingInterval(scene_index=3, start_time=42.0, end_time=60.0333, speech_start_time=42.3, speech_end_time=59.0),
        ],
        beats=[
            BeatTimingInterval(beat_id="b1_1", scene_index=1, order=1, start_time=0.0, end_time=10.0, start_word_index=0, end_word_index=4),
            BeatTimingInterval(beat_id="b1_2", scene_index=1, order=2, start_time=10.0, end_time=20.0, start_word_index=5, end_word_index=9),
            BeatTimingInterval(beat_id="b2_1", scene_index=2, order=1, start_time=20.0, end_time=31.0, start_word_index=0, end_word_index=5),
            BeatTimingInterval(beat_id="b2_2", scene_index=2, order=2, start_time=31.0, end_time=42.0, start_word_index=6, end_word_index=10),
            BeatTimingInterval(beat_id="b3_1", scene_index=3, order=1, start_time=42.0, end_time=51.0, start_word_index=0, end_word_index=4),
            BeatTimingInterval(beat_id="b3_2", scene_index=3, order=2, start_time=51.0, end_time=60.0333, start_word_index=5, end_word_index=9),
        ],
        scene_words={
            1: [
                AlignedWordTiming(text="At", start=0.75, end=0.90),
                AlignedWordTiming(text="midnight,", start=0.92, end=1.40),
                AlignedWordTiming(text="the", start=1.45, end=1.60),
                AlignedWordTiming(text="door", start=1.62, end=2.05),
                AlignedWordTiming(text="creaked—", start=2.08, end=2.65),
                AlignedWordTiming(text="and", start=10.20, end=10.45),
                AlignedWordTiming(text="the", start=10.48, end=10.65),
                AlignedWordTiming(text="door", start=10.70, end=11.15),
                AlignedWordTiming(text="creaked", start=11.20, end=11.75),
                AlignedWordTiming(text="again.", start=11.80, end=12.30),
            ],
            2: [
                AlignedWordTiming(text="First", start=20.50, end=20.90),
                AlignedWordTiming(text="click,", start=20.95, end=21.35),
                AlignedWordTiming(text="then", start=24.00, end=24.30),
                AlignedWordTiming(text="second", start=24.35, end=24.80),
                AlignedWordTiming(text="click,", start=24.85, end=25.25),
                AlignedWordTiming(text="quietly.", start=25.30, end=25.90),
                AlignedWordTiming(text="Third", start=33.10, end=33.50),
                AlignedWordTiming(text="click", start=33.55, end=33.95),
                AlignedWordTiming(text="unlocked", start=34.00, end=34.55),
                AlignedWordTiming(text="the", start=34.60, end=34.75),
                AlignedWordTiming(text="vault.", start=34.80, end=35.30),
            ],
            3: [
                AlignedWordTiming(text="Silence", start=42.50, end=43.10),
                AlignedWordTiming(text="fell", start=43.15, end=43.55),
                AlignedWordTiming(text="over", start=43.60, end=43.95),
                AlignedWordTiming(text="the", start=44.00, end=44.15),
                AlignedWordTiming(text="dock.", start=44.20, end=44.75),
                AlignedWordTiming(text="Finally", start=57.20, end=57.70),
                AlignedWordTiming(text="the", start=57.75, end=57.90),
                AlignedWordTiming(text="latch", start=57.95, end=58.35),
                AlignedWordTiming(text="snapped", start=58.40, end=58.95),
                AlignedWordTiming(text="shut.", start=59.50, end=59.85),
            ],
        },
    )


def _make_resolved_item(
    *,
    intention_id: str,
    asset: AudioAsset,
    anchor: AudioTimingAnchor,
    behavior: str,
    duration_mode: str = "natural",
    intended_duration_seconds: float | None = None,
    loop_strategy: str = "none",
    loop_verified: bool = False,
    crossfade_seconds: float | None = None,
    source_region: SourceRegionSelection | None = None,
    fade_in_seconds: float = 0.0,
    fade_out_seconds: float = 0.0,
    prominence: str = "subtle",
    preserve_transient_decay: bool = True,
    repeat_anchors: list[AudioTimingAnchor] | None = None,
    repeat_count: int | None = None,
) -> ResolvedAudioItem:
    eff_repeat_count = repeat_count
    if behavior == "repeated_events" and not repeat_anchors and eff_repeat_count is None:
        eff_repeat_count = 3
    playback_intent = AudioPlaybackIntent(
        behavior=behavior,  # type: ignore[arg-type]
        duration_mode=duration_mode,  # type: ignore[arg-type]
        target_duration_seconds=intended_duration_seconds if duration_mode == "bounded_seconds" else None,
        allow_looping=(loop_strategy == "crossfade_loop"),
        fade_in_seconds=fade_in_seconds if fade_in_seconds <= 10.0 else None,
        fade_out_seconds=fade_out_seconds if fade_out_seconds <= 10.0 else None,
        preserve_transient_decay=preserve_transient_decay,
        repeat_count=eff_repeat_count,
        repeat_anchors=repeat_anchors or [],
    )
    intention = AudioIntention(
        intention_id=intention_id,
        asset_type=asset.asset_type,
        description=f"Test cue {intention_id}",
        anchor=anchor,
        playback=playback_intent,
        prominence=prominence,  # type: ignore[arg-type]
    )
    playback_plan = ResolvedPlaybackPlan(
        behavior=behavior,  # type: ignore[arg-type]
        duration_mode=duration_mode,  # type: ignore[arg-type]
        intended_duration_seconds=intended_duration_seconds,
        source_region=source_region,
        loop_strategy=loop_strategy,  # type: ignore[arg-type]
        loop_verified=loop_verified,
        crossfade_seconds=crossfade_seconds,
        fade_in_seconds=fade_in_seconds,
        fade_out_seconds=fade_out_seconds,
        prominence=prominence,  # type: ignore[arg-type]
        preserve_transient_decay=preserve_transient_decay,
        repeat_count=eff_repeat_count,
        repeat_anchors=repeat_anchors or [],
    )
    return ResolvedAudioItem(
        intention=intention,
        status="resolved",
        selected_asset_id=asset.id,
        selected_asset_path=asset.technical.path,
        selected_asset_checksum=asset.technical.checksum,
        selected_asset_duration_seconds=asset.technical.duration_seconds,
        playback_plan=playback_plan,
        match_score=0.95,
    )


def _wrap_plan(items: list[ResolvedAudioItem]) -> ResolvedAudioPlan:
    return ResolvedAudioPlan(
        context_constraints=["historical_19th_century"],
        items=items,
    )


# ---------------------------------------------------------------------------
# 1. All 7 Symbolic Anchor Kinds
# ---------------------------------------------------------------------------


def test_all_seven_symbolic_anchor_kinds(synthetic_catalog: AudioLibraryCatalog):
    timing = _make_timing_context()
    music = synthetic_catalog.get("music_long_score")
    wind = synthetic_catalog.get("amb_short_wind")
    click = synthetic_catalog.get("sfx_mech_click")
    assert music and wind and click

    items = [
        _make_resolved_item(
            intention_id="a_entire",
            asset=music,
            anchor=AudioTimingAnchor(kind="entire_video"),
            behavior="continuous",
            duration_mode="match_anchor",
        ),
        _make_resolved_item(
            intention_id="a_section",
            asset=wind,
            anchor=AudioTimingAnchor(kind="narrative_section", scene_index=1, end_scene_index=2),
            behavior="loop_or_extend",
            duration_mode="match_anchor",
            loop_strategy="crossfade_loop",
            crossfade_seconds=1.0,
        ),
        _make_resolved_item(
            intention_id="a_scene_start",
            asset=click,
            anchor=AudioTimingAnchor(kind="scene_start", scene_index=2),
            behavior="one_shot",
        ),
        _make_resolved_item(
            intention_id="a_scene_dur",
            asset=wind,
            anchor=AudioTimingAnchor(kind="scene_duration", scene_index=3),
            behavior="loop_or_extend",
            duration_mode="match_anchor",
            loop_strategy="crossfade_loop",
            crossfade_seconds=1.0,
        ),
        _make_resolved_item(
            intention_id="a_beat_start",
            asset=click,
            anchor=AudioTimingAnchor(kind="beat_start", scene_index=1, beat_id="b1_2"),
            behavior="one_shot",
        ),
        _make_resolved_item(
            intention_id="a_beat_dur",
            asset=wind,
            anchor=AudioTimingAnchor(kind="beat_duration", scene_index=2, beat_id="b2_1"),
            behavior="loop_or_extend",
            duration_mode="match_anchor",
            loop_strategy="crossfade_loop",
            crossfade_seconds=1.0,
        ),
        _make_resolved_item(
            intention_id="a_phrase",
            asset=click,
            anchor=AudioTimingAnchor(kind="narration_phrase", scene_index=2, narration_phrase="unlocked the vault"),
            behavior="one_shot",
        ),
    ]

    resolver = AudioTimelineResolver(catalog=synthetic_catalog)
    tl = resolver.resolve_timeline(_wrap_plan(items), timing)
    by_id = {p.intention_id: p for p in tl.placements}

    assert tl.omitted_cues == []
    assert by_id["a_entire"].timeline_start_sec == 0.0
    assert by_id["a_entire"].timeline_end_sec == 60.0333
    assert by_id["a_section"].timeline_start_sec == 0.0
    assert by_id["a_section"].timeline_end_sec == 42.0
    assert by_id["a_scene_start"].timeline_start_sec == 20.0
    assert by_id["a_scene_start"].timeline_end_sec == 20.45
    assert by_id["a_scene_dur"].timeline_start_sec == 42.0
    assert by_id["a_scene_dur"].timeline_end_sec == 60.0333
    assert by_id["a_beat_start"].timeline_start_sec == 10.0
    assert by_id["a_beat_start"].timeline_end_sec == 10.45
    assert by_id["a_beat_dur"].timeline_start_sec == 20.0
    assert by_id["a_beat_dur"].timeline_end_sec == 31.0
    assert by_id["a_phrase"].timeline_start_sec == 34.0
    assert by_id["a_phrase"].timeline_end_sec == 34.45


# ---------------------------------------------------------------------------
# 2 & 3. Exact Narration Phrase Alignment, Punctuation, Repeated Occurrences
# ---------------------------------------------------------------------------


def test_narration_phrase_exact_matching_and_repeated_occurrences(synthetic_catalog: AudioLibraryCatalog):
    timing = _make_timing_context()
    creak = synthetic_catalog.get("sfx_heavy_creak_3s")
    assert creak

    items = [
        # Occurrence #1 matches across trailing em-dash "creaked—"
        _make_resolved_item(
            intention_id="occ_1",
            asset=creak,
            anchor=AudioTimingAnchor(kind="narration_phrase", scene_index=1, narration_phrase="door creaked", phrase_occurrence=1),
            behavior="one_shot",
        ),
        # Occurrence #2 matches second "door creaked" at 10.70s
        _make_resolved_item(
            intention_id="occ_2",
            asset=creak,
            anchor=AudioTimingAnchor(kind="narration_phrase", scene_index=1, narration_phrase="door creaked", phrase_occurrence=2),
            behavior="one_shot",
        ),
        # Occurrence #3 does not exist -> explicit omission (never silently falls back to #1 or #2)
        _make_resolved_item(
            intention_id="occ_3_missing",
            asset=creak,
            anchor=AudioTimingAnchor(kind="narration_phrase", scene_index=1, narration_phrase="door creaked", phrase_occurrence=3),
            behavior="one_shot",
        ),
        # Partial substring "creak" must NOT approximate-match "creaked"
        _make_resolved_item(
            intention_id="approx_rejected",
            asset=creak,
            anchor=AudioTimingAnchor(kind="narration_phrase", scene_index=1, narration_phrase="door creak", phrase_occurrence=1),
            behavior="one_shot",
        ),
        # Beat-scoped match on b1_2 sees "door creaked" as occurrence #1 within b1_2
        _make_resolved_item(
            intention_id="beat_scoped_occ_1",
            asset=creak,
            anchor=AudioTimingAnchor(kind="narration_phrase", scene_index=1, beat_id="b1_2", narration_phrase="door creaked", phrase_occurrence=1),
            behavior="one_shot",
        ),
    ]

    tl = AudioTimelineResolver(catalog=synthetic_catalog).resolve_timeline(_wrap_plan(items), timing)
    by_id = {p.intention_id: p for p in tl.placements}
    omitted_by_id = {o.intention_id: o for o in tl.omitted_cues}

    assert by_id["occ_1"].timeline_start_sec == 1.62
    assert by_id["occ_1"].timeline_end_sec == 4.62
    assert by_id["occ_2"].timeline_start_sec == 10.70
    assert by_id["occ_2"].timeline_end_sec == 13.70
    assert by_id["beat_scoped_occ_1"].timeline_start_sec == 10.70

    assert omitted_by_id["occ_3_missing"].reason_code == "phrase_occurrence_not_found"
    assert omitted_by_id["approx_rejected"].reason_code == "phrase_occurrence_not_found"


# ---------------------------------------------------------------------------
# 4. Missing Alignment Handling
# ---------------------------------------------------------------------------


def test_missing_alignment_omits_narration_phrase_cleanly(synthetic_catalog: AudioLibraryCatalog):
    timing = _make_timing_context()
    timing.scene_words = {}  # No Vosk word alignment available
    click = synthetic_catalog.get("sfx_mech_click")
    assert click

    item = _make_resolved_item(
        intention_id="phrase_no_align",
        asset=click,
        anchor=AudioTimingAnchor(kind="narration_phrase", scene_index=1, narration_phrase="door creaked"),
        behavior="one_shot",
    )
    tl = AudioTimelineResolver(catalog=synthetic_catalog).resolve_timeline(_wrap_plan([item]), timing)
    assert tl.placements == []
    assert len(tl.omitted_cues) == 1
    assert tl.omitted_cues[0].reason_code == "missing_alignment"


# ---------------------------------------------------------------------------
# 5. Positive and Negative Offsets
# ---------------------------------------------------------------------------


def test_positive_and_negative_offsets(synthetic_catalog: AudioLibraryCatalog):
    timing = _make_timing_context()
    click = synthetic_catalog.get("sfx_mech_click")
    assert click

    items = [
        # Valid negative pre-roll into opening silence: 0.75 - 0.25 = 0.50s
        _make_resolved_item(
            intention_id="valid_preroll",
            asset=click,
            anchor=AudioTimingAnchor(kind="narration_phrase", scene_index=1, narration_phrase="At midnight", offset_seconds=-0.25),
            behavior="one_shot",
        ),
        # Positive offset: 20.0 + 1.50 = 21.50s
        _make_resolved_item(
            intention_id="positive_offset",
            asset=click,
            anchor=AudioTimingAnchor(kind="scene_start", scene_index=2, offset_seconds=1.50),
            behavior="one_shot",
        ),
        # Tiny negative offset past 0.0 (-0.10s) safely clamped to 0.0 with warning
        _make_resolved_item(
            intention_id="tiny_neg_clamp",
            asset=click,
            anchor=AudioTimingAnchor(kind="scene_start", scene_index=1, offset_seconds=-0.10),
            behavior="one_shot",
        ),
        # Large negative offset (-1.5s) -> out_of_timeline_bounds omission
        _make_resolved_item(
            intention_id="large_neg_omit",
            asset=click,
            anchor=AudioTimingAnchor(kind="scene_start", scene_index=1, offset_seconds=-1.50),
            behavior="one_shot",
        ),
        # Offset past video end (42.0 + 25.0 = 67.0 > 60.0333) -> out_of_timeline_bounds omission
        _make_resolved_item(
            intention_id="past_end_omit",
            asset=click,
            anchor=AudioTimingAnchor(kind="scene_start", scene_index=3, offset_seconds=25.0),
            behavior="one_shot",
        ),
    ]

    tl = AudioTimelineResolver(catalog=synthetic_catalog).resolve_timeline(_wrap_plan(items), timing)
    by_id = {p.intention_id: p for p in tl.placements}
    omitted_by_id = {o.intention_id: o for o in tl.omitted_cues}

    assert by_id["valid_preroll"].timeline_start_sec == 0.50
    assert by_id["positive_offset"].timeline_start_sec == 21.50
    assert by_id["tiny_neg_clamp"].timeline_start_sec == 0.0
    assert any("clamped safely to 0.0s" in w for w in by_id["tiny_neg_clamp"].quality_warnings)
    assert omitted_by_id["large_neg_omit"].reason_code == "out_of_timeline_bounds"
    assert omitted_by_id["past_end_omit"].reason_code == "out_of_timeline_bounds"


# ---------------------------------------------------------------------------
# 6. Authoritative Scene & Beat Timing Builders (Alignment & Render Allocations)
# ---------------------------------------------------------------------------


def test_timing_context_builders_reuse_authoritative_timings():
    scenes = [
        {
            "index": 1,
            "narration": "Cold wind blew across the old pier.",
            "visual_beats": [
                {"id": "s1_b1", "order": 1, "narration_segment": "Cold wind blew"},
                {"id": "s1_b2", "order": 2, "narration_segment": "across the old pier."},
            ],
        },
        {
            "index": 2,
            "narration": "Nobody knew what waited inside.",
            "visual_beats": [
                {"id": "s2_b1", "order": 1, "narration_segment": "Nobody knew what waited inside."},
            ],
        },
    ]
    alignment = SubtitleResult(
        segments=[
            SubtitleSegment(
                index=1,
                start=0.75,
                end=4.20,
                text="Cold wind blew across the old pier.",
                words=[
                    WordTimestamp(text="Cold", start=0.75, end=1.10),
                    WordTimestamp(text="wind", start=1.12, end=1.50),
                    WordTimestamp(text="blew", start=1.55, end=1.95),
                    WordTimestamp(text="across", start=2.00, end=2.50),
                    WordTimestamp(text="the", start=2.55, end=2.70),
                    WordTimestamp(text="old", start=2.75, end=3.10),
                    WordTimestamp(text="pier.", start=3.15, end=4.20),
                ],
            ),
            SubtitleSegment(
                index=2,
                start=4.80,
                end=8.20,
                text="Nobody knew what waited inside.",
                words=[
                    WordTimestamp(text="Nobody", start=4.80, end=5.40),
                    WordTimestamp(text="knew", start=5.45, end=5.85),
                    WordTimestamp(text="what", start=5.90, end=6.20),
                    WordTimestamp(text="waited", start=6.25, end=6.90),
                    WordTimestamp(text="inside.", start=6.95, end=8.20),
                ],
            ),
        ],
        total_words=12,
        total_duration_seconds=9.20,
        provider="vosk",
        model="vosk-test",
        alignment_hash="abc123def456",
    )

    ctx = build_timing_context_from_alignment(
        scenes=scenes,
        alignment=alignment,
        narration_duration_seconds=9.20,
        output_video_duration_seconds=9.2333,
    )
    assert ctx.timing_source == "aligned"
    assert ctx.alignment_hash == "abc123def456"
    assert ctx.effective_duration_seconds == 9.2333
    assert len(ctx.scenes) == 2
    assert ctx.scenes[0].start_time == 0.0
    assert ctx.scenes[1].end_time == 9.20
    assert len(ctx.beats) == 3
    assert [b.beat_id for b in ctx.beats] == ["s1_b1", "s1_b2", "s2_b1"]

    render_ctx = build_timing_context_from_render_allocations(
        narration_duration_seconds=9.20,
        output_video_duration_seconds=9.2333,
        scene_intervals=ctx.scenes,
        beat_intervals=ctx.beats,
        alignment=alignment,
    )
    assert render_ctx.timing_source == "render_frame_snapped"
    assert render_ctx.effective_duration_seconds == 9.2333
    assert len(render_ctx.scene_words[1]) == 7


# ---------------------------------------------------------------------------
# 7. 30s Footsteps Recording -> 4s Excerpt from Verified Region 7..15s
# ---------------------------------------------------------------------------


def test_partial_excerpt_extracts_4s_from_30s_recording_with_independent_coordinates(
    synthetic_catalog: AudioLibraryCatalog,
):
    timing = _make_timing_context()
    footsteps = synthetic_catalog.get("sfx_footsteps_30s")
    assert footsteps

    item = _make_resolved_item(
        intention_id="footsteps_excerpt_4s",
        asset=footsteps,
        anchor=AudioTimingAnchor(kind="scene_start", scene_index=2),  # timeline 20.0s
        behavior="partial_excerpt",
        duration_mode="bounded_seconds",
        intended_duration_seconds=4.0,
        source_region=SourceRegionSelection(
            start_sec=7.0,
            end_sec=15.0,
            region_kind="verified_region",
            verification_status="verified",
            notes="steady_gravel_walk",
        ),
        fade_in_seconds=0.15,
        fade_out_seconds=0.35,
        prominence="moderate",
    )

    tl = AudioTimelineResolver(catalog=synthetic_catalog).resolve_timeline(_wrap_plan([item]), timing)
    assert len(tl.placements) == 1
    p = tl.placements[0]

    # Source coordinates (7.0..11.0s) are strictly independent of timeline coordinates (20.0..24.0s)
    assert p.source_start_sec == 7.0
    assert p.source_end_sec == 11.0
    assert p.source_duration_seconds == 4.0
    assert p.timeline_start_sec == 20.0
    assert p.timeline_end_sec == 24.0
    assert p.playback_duration_seconds == 4.0
    assert p.loop_plan.strategy == "none"
    assert p.loop_plan.cycle_count == 1
    assert p.fade_in_seconds == 0.15
    assert p.fade_out_seconds == 0.35


# ---------------------------------------------------------------------------
# 8. Long Music Trimmed to Actual Video Duration
# ---------------------------------------------------------------------------


def test_long_music_trimmed_to_actual_video_duration(synthetic_catalog: AudioLibraryCatalog):
    timing = _make_timing_context()
    music = synthetic_catalog.get("music_long_score")
    assert music

    item = _make_resolved_item(
        intention_id="score_bg",
        asset=music,
        anchor=AudioTimingAnchor(kind="entire_video"),
        behavior="continuous",
        duration_mode="match_anchor",
        fade_in_seconds=1.5,
        fade_out_seconds=2.5,
        prominence="subtle",
    )

    tl = AudioTimelineResolver(catalog=synthetic_catalog).resolve_timeline(_wrap_plan([item]), timing)
    assert len(tl.placements) == 1
    p = tl.placements[0]
    assert p.source_start_sec == 0.0
    assert p.source_end_sec == 60.0333
    assert p.timeline_start_sec == 0.0
    assert p.timeline_end_sec == 60.0333
    assert p.loop_plan.strategy == "none"
    assert p.loop_plan.cycle_count == 1
    assert p.source_loudness is not None
    assert p.source_loudness.integrated_lufs == -24.5


# ---------------------------------------------------------------------------
# 9. Short Continuous Ambience Played Shorter Without Forced Looping
# ---------------------------------------------------------------------------


def test_short_continuous_ambience_plays_shorter_without_forced_looping(synthetic_catalog: AudioLibraryCatalog):
    timing = _make_timing_context()
    amb = synthetic_catalog.get("amb_short_nonloop")
    assert amb

    item = _make_resolved_item(
        intention_id="harbor_no_loop",
        asset=amb,
        anchor=AudioTimingAnchor(kind="entire_video"),
        behavior="continuous",
        duration_mode="match_anchor",
        loop_strategy="shorter_playback",
        fade_in_seconds=0.8,
        fade_out_seconds=1.2,
    )

    tl = AudioTimelineResolver(catalog=synthetic_catalog).resolve_timeline(_wrap_plan([item]), timing)
    assert len(tl.placements) == 1
    p = tl.placements[0]
    assert p.source_start_sec == 0.0
    assert p.source_end_sec == 11.45
    assert p.timeline_start_sec == 0.0
    assert p.timeline_end_sec == 11.45
    assert p.loop_plan.strategy == "shorter_playback"
    assert p.loop_plan.cycle_count == 1
    assert any("playing shorter without forced looping" in w for w in p.quality_warnings)


# ---------------------------------------------------------------------------
# 10. Crossfade Loop Overlap Math: D(N) = N * seg - (N - 1) * xfade
# ---------------------------------------------------------------------------


def test_crossfade_loop_overlap_math_exact_formula(synthetic_catalog: AudioLibraryCatalog):
    # Direct unit test: 3 cycles of 10.0s with 1.0s crossfade = 28.0s (NOT 30.0s!)
    plan_28, notes_28 = compute_crossfade_loop_plan(
        source_segment_seconds=10.0,
        required_duration_seconds=28.0,
        requested_crossfade_seconds=1.0,
        loop_verified=False,
    )
    assert notes_28 == []
    assert plan_28.strategy == "crossfade_loop"
    assert plan_28.cycle_count == 3
    assert plan_28.crossfade_seconds == 1.0
    assert plan_28.effective_cycle_duration_seconds == 28.0
    assert plan_28.final_trim_seconds == 28.0
    assert plan_28.loop_verified is False

    # 29.0s exceeds 3 overlapped cycles (28.0s), so it MUST compute 4 cycles = 37.0s effective, trimmed to 29.0s!
    plan_29, _ = compute_crossfade_loop_plan(
        source_segment_seconds=10.0,
        required_duration_seconds=29.0,
        requested_crossfade_seconds=1.0,
        loop_verified=False,
    )
    assert plan_29.cycle_count == 4
    assert plan_29.effective_cycle_duration_seconds == 37.0
    assert plan_29.final_trim_seconds == 29.0

    # End-to-end through AudioTimelineResolver over 42.0s narrative_section (scenes 1..2)
    timing = _make_timing_context()
    wind = synthetic_catalog.get("amb_short_wind")
    assert wind
    item = _make_resolved_item(
        intention_id="wind_42s",
        asset=wind,
        anchor=AudioTimingAnchor(kind="narrative_section", scene_index=1, end_scene_index=2),
        behavior="loop_or_extend",
        duration_mode="match_anchor",
        loop_strategy="crossfade_loop",
        loop_verified=False,
        crossfade_seconds=1.0,
        fade_in_seconds=1.0,
        fade_out_seconds=1.5,
    )
    tl = AudioTimelineResolver(catalog=synthetic_catalog).resolve_timeline(_wrap_plan([item]), timing)
    p = tl.placements[0]
    # 5 cycles of 10s with 1s crossfade = 50 - 4 = 46.0s >= 42.0s (4 cycles = 37.0s < 42.0s)
    assert p.loop_plan.cycle_count == 5
    assert p.loop_plan.effective_cycle_duration_seconds == 46.0
    assert p.loop_plan.final_trim_seconds == 42.0
    assert p.loop_plan.loop_verified is False
    assert p.source_start_sec == 0.0
    assert p.source_end_sec == 10.0
    assert p.timeline_start_sec == 0.0
    assert p.timeline_end_sec == 42.0


# ---------------------------------------------------------------------------
# 11. Repeated Individual Mechanical Clicks (Independent Placements, No Looping)
# ---------------------------------------------------------------------------


def test_repeated_events_discrete_occurrences_and_partial_omission(synthetic_catalog: AudioLibraryCatalog):
    timing = _make_timing_context()
    click = synthetic_catalog.get("sfx_mech_click")
    assert click

    # 3 explicit narration phrase anchors for 3 clicks
    anchors = [
        AudioTimingAnchor(kind="narration_phrase", scene_index=2, narration_phrase="First click"),
        AudioTimingAnchor(kind="narration_phrase", scene_index=2, narration_phrase="second click"),
        AudioTimingAnchor(kind="narration_phrase", scene_index=2, narration_phrase="Third click"),
    ]
    item = _make_resolved_item(
        intention_id="three_clicks",
        asset=click,
        anchor=anchors[0],
        behavior="repeated_events",
        repeat_anchors=anchors,
        prominence="moderate",
    )

    tl = AudioTimelineResolver(catalog=synthetic_catalog).resolve_timeline(_wrap_plan([item]), timing)
    assert tl.omitted_cues == []
    assert len(tl.placements) == 3
    assert [p.occurrence_id for p in tl.placements] == ["three_clicks_occ_1", "three_clicks_occ_2", "three_clicks_occ_3"]
    assert [p.occurrence_index for p in tl.placements] == [1, 2, 3]
    assert [p.timeline_start_sec for p in tl.placements] == [20.50, 24.35, 33.10]
    assert all(p.playback_duration_seconds == 0.45 for p in tl.placements)
    assert all(p.loop_plan.strategy == "none" and p.loop_plan.cycle_count == 1 for p in tl.placements)

    # Partial failure: 2nd anchor does not exist -> occurrences 1 and 3 resolve, 2nd is explicitly omitted
    partial_anchors = [
        AudioTimingAnchor(kind="narration_phrase", scene_index=2, narration_phrase="First click"),
        AudioTimingAnchor(kind="narration_phrase", scene_index=2, narration_phrase="nonexistent click"),
        AudioTimingAnchor(kind="narration_phrase", scene_index=2, narration_phrase="Third click"),
    ]
    item_partial = _make_resolved_item(
        intention_id="partial_clicks",
        asset=click,
        anchor=partial_anchors[0],
        behavior="repeated_events",
        repeat_anchors=partial_anchors,
    )
    tl_partial = AudioTimelineResolver(catalog=synthetic_catalog).resolve_timeline(_wrap_plan([item_partial]), timing)
    assert len(tl_partial.placements) == 2
    assert [p.occurrence_index for p in tl_partial.placements] == [1, 3]
    assert len(tl_partial.omitted_cues) == 1
    assert tl_partial.omitted_cues[0].occurrence_id == "partial_clicks_occ_2"
    assert tl_partial.omitted_cues[0].reason_code == "phrase_occurrence_not_found"

    # Missing repeat_anchors -> refuses arbitrary spacing (ambiguous_repeat_anchors)
    item_ambiguous = _make_resolved_item(
        intention_id="ambig_clicks",
        asset=click,
        anchor=AudioTimingAnchor(kind="scene_duration", scene_index=2),
        behavior="repeated_events",
        repeat_anchors=[],
        repeat_count=3,
    )
    tl_ambig = AudioTimelineResolver(catalog=synthetic_catalog).resolve_timeline(_wrap_plan([item_ambiguous]), timing)
    assert tl_ambig.placements == []
    assert tl_ambig.omitted_cues[0].reason_code == "ambiguous_repeat_anchors"


# ---------------------------------------------------------------------------
# 12 & 13. Short One-Shot in Long Scene & Natural Decay Crossing a Visual Cut
# ---------------------------------------------------------------------------


def test_short_one_shot_in_long_scene_and_decay_crossing_visual_cut(synthetic_catalog: AudioLibraryCatalog):
    timing = _make_timing_context()
    click = synthetic_catalog.get("sfx_mech_click")
    page_turn = synthetic_catalog.get("sfx_page_turn_decay")
    assert click and page_turn

    # Short 0.45s one-shot inside 22s Scene 2 preserves natural 0.45s (not stretched)
    short_item = _make_resolved_item(
        intention_id="short_click_in_long_scene",
        asset=click,
        anchor=AudioTimingAnchor(kind="scene_start", scene_index=2, offset_seconds=2.0),
        behavior="one_shot",
    )
    # 3.37s page turn starting at 8.5s (1.5s before beat cut b1_1 -> b1_2 at 10.0s) decays cleanly to 11.87s
    decay_item = _make_resolved_item(
        intention_id="decay_crosses_cut",
        asset=page_turn,
        anchor=AudioTimingAnchor(kind="beat_start", scene_index=1, beat_id="b1_1", offset_seconds=8.5),
        behavior="one_shot",
        preserve_transient_decay=True,
    )

    tl = AudioTimelineResolver(catalog=synthetic_catalog).resolve_timeline(
        _wrap_plan([short_item, decay_item]), timing
    )
    by_id = {p.intention_id: p for p in tl.placements}

    assert by_id["short_click_in_long_scene"].timeline_start_sec == 22.0
    assert by_id["short_click_in_long_scene"].timeline_end_sec == 22.45
    assert by_id["short_click_in_long_scene"].playback_duration_seconds == 0.45

    # Natural decay crosses the 10.0s beat cut cleanly without truncation!
    assert by_id["decay_crosses_cut"].timeline_start_sec == 8.5
    assert by_id["decay_crosses_cut"].timeline_end_sec == 11.87
    assert by_id["decay_crosses_cut"].playback_duration_seconds == 3.37


# ---------------------------------------------------------------------------
# 14. Events Near Final Video Boundary
# ---------------------------------------------------------------------------


def test_events_near_final_video_boundary(synthetic_catalog: AudioLibraryCatalog):
    timing = _make_timing_context()  # effective_duration = 60.0333s
    creak = synthetic_catalog.get("sfx_heavy_creak_3s")  # 3.0s
    assert creak

    # Case A: Onset at 59.50s ("shut.") leaves only 0.5333s (17.8%) for a 3.0s transient -> omitted!
    too_late = _make_resolved_item(
        intention_id="late_transient_omit",
        asset=creak,
        anchor=AudioTimingAnchor(kind="narration_phrase", scene_index=3, narration_phrase="shut"),
        behavior="one_shot",
        preserve_transient_decay=True,
    )
    # Case B: Onset at 57.95s ("latch") leaves 2.0833s (69.4% of 3.0s -> >30% chopped) -> omitted under tightened 80% guard!
    heavy_trunc = _make_resolved_item(
        intention_id="heavy_trunc_omit",
        asset=creak,
        anchor=AudioTimingAnchor(kind="narration_phrase", scene_index=3, narration_phrase="latch"),
        behavior="one_shot",
        preserve_transient_decay=True,
    )
    # Case C: Onset at 57.20s ("Finally") leaves 2.8333s (94.4% of 3.0s) -> clamped to 60.0333s with safety fade-out
    mostly_fits = _make_resolved_item(
        intention_id="near_end_clamped",
        asset=creak,
        anchor=AudioTimingAnchor(kind="narration_phrase", scene_index=3, narration_phrase="Finally"),
        behavior="one_shot",
        preserve_transient_decay=True,
    )

    tl = AudioTimelineResolver(catalog=synthetic_catalog).resolve_timeline(
        _wrap_plan([too_late, heavy_trunc, mostly_fits]), timing
    )
    omitted_ids = {o.intention_id: o.reason_code for o in tl.omitted_cues}
    assert omitted_ids["late_transient_omit"] == "transient_clipped_by_end_boundary"
    assert omitted_ids["heavy_trunc_omit"] == "transient_clipped_by_end_boundary"

    assert len(tl.placements) == 1
    p = tl.placements[0]
    assert p.intention_id == "near_end_clamped"
    assert p.timeline_start_sec == 57.20
    assert p.timeline_end_sec == 60.0333  # Never extends video duration!
    assert p.end_boundary_truncated is True
    assert p.original_source_end_sec == 3.0
    assert p.fade_out_seconds >= 0.15
    assert any("clamped to video end" in w for w in p.quality_warnings)


# ---------------------------------------------------------------------------
# 15 & 16. Invalid Source Extraction Bounds & Invalid Fade / Crossfade Clamping
# ---------------------------------------------------------------------------


def test_invalid_source_bounds_and_fade_crossfade_clamping(synthetic_catalog: AudioLibraryCatalog):
    timing = _make_timing_context()
    click = synthetic_catalog.get("sfx_mech_click")  # 0.45s
    wind = synthetic_catalog.get("amb_short_wind")  # 10.0s
    assert click and wind

    # Invalid source region end (5.0s > 0.45s) -> invalid_source_region omission
    bad_region = _make_resolved_item(
        intention_id="bad_src_region",
        asset=click,
        anchor=AudioTimingAnchor(kind="scene_start", scene_index=1),
        behavior="one_shot",
        source_region=SourceRegionSelection(
            start_sec=0.0,
            end_sec=5.0,
            region_kind="continuous_excerpt",
            verification_status="unverified",
        ),
    )

    # Excessive fades on short 0.45s click (fade_in=0.3s, fade_out=0.4s) -> attack protected + scaled <= 80%
    excessive_fades = _make_resolved_item(
        intention_id="clamped_click_fades",
        asset=click,
        anchor=AudioTimingAnchor(kind="scene_start", scene_index=2),
        behavior="one_shot",
        fade_in_seconds=0.30,
        fade_out_seconds=0.40,
        preserve_transient_decay=True,
    )

    # Excessive crossfade on 10.0s wind (requested 6.0s > 40% of 10.0s) -> clamped to 4.0s
    # Excessive fades on 20.0s scene (12.0s + 12.0s = 24.0s > 16.0s) -> scaled to (8.0s, 8.0s)
    excessive_xfade = _make_resolved_item(
        intention_id="clamped_wind_xfade",
        asset=wind,
        anchor=AudioTimingAnchor(kind="scene_duration", scene_index=1),  # 20.0s
        behavior="loop_or_extend",
        duration_mode="match_anchor",
        loop_strategy="crossfade_loop",
        crossfade_seconds=6.0,
        fade_in_seconds=12.0,
        fade_out_seconds=12.0,
    )

    tl = AudioTimelineResolver(catalog=synthetic_catalog).resolve_timeline(
        _wrap_plan([bad_region, excessive_fades, excessive_xfade]), timing
    )
    omitted_by_id = {o.intention_id: o for o in tl.omitted_cues}
    by_id = {p.intention_id: p for p in tl.placements}

    assert omitted_by_id["bad_src_region"].reason_code == "invalid_source_region"

    c_pl = by_id["clamped_click_fades"]
    assert c_pl.fade_in_seconds <= 0.02
    assert c_pl.fade_in_seconds + c_pl.fade_out_seconds <= c_pl.playback_duration_seconds * 0.80 + 0.001
    assert any("preserve natural attack" in w for w in c_pl.quality_warnings)

    w_pl = by_id["clamped_wind_xfade"]
    assert w_pl.loop_plan.crossfade_seconds == 4.0
    assert w_pl.fade_in_seconds + w_pl.fade_out_seconds <= w_pl.playback_duration_seconds * 0.80 + 0.001
    assert any("Clamped crossfade_seconds" in w for w in w_pl.quality_warnings)


# ---------------------------------------------------------------------------
# 17 & 18. Overlapping Independent Layers & Intentionally Silent Plans
# ---------------------------------------------------------------------------


def test_overlapping_independent_layers_and_silent_plans(synthetic_catalog: AudioLibraryCatalog):
    timing = _make_timing_context()
    music = synthetic_catalog.get("music_long_score")
    wind = synthetic_catalog.get("amb_short_wind")
    creak = synthetic_catalog.get("sfx_heavy_creak_3s")
    assert music and wind and creak

    # Overlapping music (0..60.0333), ambience (0..42.0), SFX (1.62..4.62) + intentional silence item
    items = [
        _make_resolved_item(
            intention_id="sfx_creak",
            asset=creak,
            anchor=AudioTimingAnchor(kind="narration_phrase", scene_index=1, narration_phrase="door creaked"),
            behavior="one_shot",
        ),
        _make_resolved_item(
            intention_id="amb_wind",
            asset=wind,
            anchor=AudioTimingAnchor(kind="narrative_section", scene_index=1, end_scene_index=2),
            behavior="loop_or_extend",
            duration_mode="match_anchor",
            loop_strategy="crossfade_loop",
            crossfade_seconds=1.0,
        ),
        _make_resolved_item(
            intention_id="music_bed",
            asset=music,
            anchor=AudioTimingAnchor(kind="entire_video"),
            behavior="continuous",
            duration_mode="match_anchor",
        ),
        ResolvedAudioItem(
            intention=AudioIntention(
                intention_id="scene3_silence",
                asset_type="music",
                description="Deliberate pause in music",
                anchor=AudioTimingAnchor(kind="scene_duration", scene_index=3),
                playback=AudioPlaybackIntent(behavior="silence"),
            ),
            status="omitted_silence",
            unresolved_reason="Intentional silence.",
        ),
    ]

    tl = AudioTimelineResolver(catalog=synthetic_catalog).resolve_timeline(_wrap_plan(items), timing)
    # Deterministic sort: timeline_start asc, then music -> ambience -> sfx
    assert [p.intention_id for p in tl.placements] == ["music_bed", "amb_wind", "sfx_creak"]
    assert len(tl.omitted_cues) == 1
    assert tl.omitted_cues[0].intention_id == "scene3_silence"
    assert tl.omitted_cues[0].reason_code == "intentionally_silent"

    # Purely silent plan yields zero placements
    silent_only = _wrap_plan([items[3]])
    tl_silent = AudioTimelineResolver(catalog=synthetic_catalog).resolve_timeline(silent_only, timing)
    assert tl_silent.placements == []
    assert len(tl_silent.omitted_cues) == 1
    assert tl_silent.omitted_cues[0].reason_code == "intentionally_silent"


# ---------------------------------------------------------------------------
# 19. Missing, Modified (Same-Size SHA-256 Tamper), and Newly Ineligible Assets
# ---------------------------------------------------------------------------


def test_missing_modified_and_ineligible_assets_are_rejected(synthetic_catalog: AudioLibraryCatalog):
    timing = _make_timing_context()
    click = synthetic_catalog.get("sfx_mech_click")
    creak = synthetic_catalog.get("sfx_heavy_creak_3s")
    wind = synthetic_catalog.get("amb_short_wind")
    assert click and creak and wind

    item_missing = _make_resolved_item(
        intention_id="missing_file",
        asset=click,
        anchor=AudioTimingAnchor(kind="scene_start", scene_index=1),
        behavior="one_shot",
    )
    item_tampered = _make_resolved_item(
        intention_id="tampered_file",
        asset=creak,
        anchor=AudioTimingAnchor(kind="scene_start", scene_index=2),
        behavior="one_shot",
    )
    item_ineligible = _make_resolved_item(
        intention_id="newly_ineligible",
        asset=wind,
        anchor=AudioTimingAnchor(kind="scene_duration", scene_index=3),
        behavior="continuous",
    )

    # 1. Delete click file from disk
    (synthetic_catalog.library_dir / click.technical.path).unlink()

    # 2. Tamper with creak file in-place preserving exact byte size (catches SHA-256 mismatch!)
    creak_abs = synthetic_catalog.library_dir / creak.technical.path
    orig_bytes = bytearray(creak_abs.read_bytes())
    orig_bytes[-1] ^= 0xFF
    creak_abs.write_bytes(bytes(orig_bytes))

    # 3. Mark wind asset ineligible in catalog
    synthetic_catalog.update_asset_metadata(
        wind.id,
        license_updates={"verification_status": "ineligible", "commercial_use_allowed": False},
    )

    tl = AudioTimelineResolver(catalog=synthetic_catalog).resolve_timeline(
        _wrap_plan([item_missing, item_tampered, item_ineligible]), timing
    )
    assert tl.placements == []
    omitted_by_id = {o.intention_id: o for o in tl.omitted_cues}
    assert omitted_by_id["missing_file"].reason_code == "asset_integrity_failed"
    assert omitted_by_id["tampered_file"].reason_code == "asset_integrity_failed"
    assert omitted_by_id["newly_ineligible"].reason_code == "asset_ineligible"


# ---------------------------------------------------------------------------
# 20. Deterministic Reproduction & Contract Safety Guards
# ---------------------------------------------------------------------------


def test_deterministic_timeline_reproduction_and_no_fixed_gain(synthetic_catalog: AudioLibraryCatalog):
    timing = _make_timing_context()
    music = synthetic_catalog.get("music_long_score")
    click = synthetic_catalog.get("sfx_mech_click")
    assert music and click

    plan = _wrap_plan([
        _make_resolved_item(
            intention_id="m1",
            asset=music,
            anchor=AudioTimingAnchor(kind="entire_video"),
            behavior="continuous",
            duration_mode="match_anchor",
        ),
        _make_resolved_item(
            intention_id="s1",
            asset=click,
            anchor=AudioTimingAnchor(kind="narration_phrase", scene_index=2, narration_phrase="First click"),
            behavior="one_shot",
        ),
    ])

    resolver = AudioTimelineResolver(catalog=synthetic_catalog)
    tl_1 = resolver.resolve_timeline(plan, timing)
    tl_2 = resolver.resolve_timeline(plan, timing)

    assert tl_1.model_dump() == tl_2.model_dump()
    for p in tl_1.placements:
        dumped = p.model_dump()
        # No fixed gain_db guesses anywhere in Phase 3D.1 contract
        assert "gain_db" not in dumped
        assert "target_gain_db" not in dumped
        assert "prominence" in dumped
        assert "source_loudness" in dumped

    # Security guard: absolute paths and parent traversal rejected by schema
    with pytest.raises(ValueError, match="must be relative"):
        ExecutableAudioPlacement(
            intention_id="bad_abs",
            asset_id="x",
            asset_path="/etc/passwd",
            asset_checksum="0" * 64,
            asset_type="sfx",
            playback_behavior="one_shot",
            source_start_sec=0.0,
            source_end_sec=1.0,
            timeline_start_sec=0.0,
            timeline_end_sec=1.0,
            loop_plan=LoopExecutionPlan(
                strategy="none",
                cycle_count=1,
                source_segment_seconds=1.0,
                effective_cycle_duration_seconds=1.0,
                final_trim_seconds=1.0,
            ),
        )


# ---------------------------------------------------------------------------
# 21. Real Local Library + Read-Only Phase 2F Vosk Alignment Verification
# ---------------------------------------------------------------------------


def test_real_catalog_and_readonly_phase2f_alignment_artifact():
    """Verify exact phrase resolution & timing preservation against real local library and Phase 2F alignment."""
    alignment_path = (
        Path(settings.storage_dir)
        / "fb87c8cf-f8ad-47e3-bbc3-4860e4929eee"
        / "audio"
        / "alignment_df9d2d1a843c.json"
    )
    if not alignment_path.exists():
        pytest.skip("Phase 2F read-only alignment fixture not present in local storage.")

    raw = json.loads(alignment_path.read_text(encoding="utf-8"))
    alignment = SubtitleResult(
        segments=[
            SubtitleSegment(
                index=int(seg["index"]),
                text=str(seg["text"]),
                start=float(seg["start"]),
                end=float(seg["end"]),
                words=[
                    WordTimestamp(
                        text=str(w["text"]),
                        start=float(w["start"]),
                        end=float(w["end"]),
                        confidence=float(w.get("confidence", 1.0)),
                    )
                    for w in (seg.get("words") or [])
                ],
                timing_source=str(seg.get("timing_source", "forced_alignment")),
            )
            for seg in raw.get("segments", [])
        ],
        total_words=int(raw.get("total_words", 0)),
        total_duration_seconds=float(raw["total_duration_seconds"]),
        provider=str(raw.get("provider", "vosk")),
        model=str(raw.get("model", "vosk")),
        timing_source=str(raw.get("timing_source", "forced_alignment")),
        alignment_hash=raw.get("alignment_hash"),
    )
    original_alignment_dump = alignment.to_dict()

    scenes = [
        {"index": seg.index, "narration": seg.text, "visual_beats": []}
        for seg in alignment.segments
    ]
    timing = build_timing_context_from_alignment(
        scenes=scenes,
        alignment=alignment,
        narration_duration_seconds=alignment.total_duration_seconds,
    )

    real_catalog = AudioLibraryCatalog(settings.resolved_audio_library_dir)
    if len(real_catalog.search(eligible_only=True)) < 10:
        pytest.skip("Real local audio library not populated.")

    intentions = [
        AudioIntention(
            intention_id="molasses_music",
            asset_type="music",
            description="Dark tense dramatic historical orchestral underscore",
            identity_tags=["dramatic", "dark", "suspense", "orchestral"],
            moods=["tense", "suspenseful"],
            anchor=AudioTimingAnchor(kind="entire_video"),
            playback=AudioPlaybackIntent(
                behavior="loop_or_extend",
                duration_mode="match_anchor",
                allow_looping=True,
                fade_in_seconds=1.5,
                fade_out_seconds=2.5,
            ),
            prominence="subtle",
        ),
        AudioIntention(
            intention_id="tank_burst_impact",
            asset_type="sfx",
            description="Heavy resonant impact when the molasses storage tank bursts",
            identity_tags=["impact", "boom", "metallic"],
            moods=["dramatic"],
            anchor=AudioTimingAnchor(
                kind="narration_phrase",
                scene_index=1,
                narration_phrase="storage tank burst",
                phrase_occurrence=1,
            ),
            playback=AudioPlaybackIntent(
                behavior="one_shot",
                duration_mode="natural",
                preserve_transient_decay=True,
            ),
            prominence="featured",
        ),
    ]

    resolved = AudioResolver(catalog=real_catalog).resolve_plan(
        intentions=intentions,
        global_constraints=["historical_early_20th_century"],
    )
    tl = AudioTimelineResolver(catalog=real_catalog).resolve_timeline(resolved, timing)

    # Alignment object was never mutated and duration matches authoritative alignment
    assert alignment.to_dict() == original_alignment_dump
    assert tl.narration_duration_seconds == round(alignment.total_duration_seconds, 4)
    assert tl.output_video_duration_seconds == round(alignment.total_duration_seconds, 4)

    by_id = {p.intention_id: p for p in tl.placements}
    assert "molasses_music" in by_id
    assert by_id["molasses_music"].timeline_start_sec == 0.0
    assert by_id["molasses_music"].timeline_end_sec == round(alignment.total_duration_seconds, 4)

    # Exact Vosk alignment in alignment_df9d2d1a843c.json:
    # "storage" starts at 2.85s, "burst—" ends at 4.23s!
    assert "tank_burst_impact" in by_id
    assert by_id["tank_burst_impact"].timeline_start_sec == 2.85
