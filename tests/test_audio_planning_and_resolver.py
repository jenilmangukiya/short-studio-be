"""Comprehensive Phase 3C tests: Intelligent Audio Planning, Asset Resolution & Playback Intent.

Covers:
- Canonical Video Bible AudioDirection & Storyboard AudioIntention schemas
- Symbolic timing anchors & repeated narration phrase validation (without modifying narration)
- All playback behaviors (one_shot, partial_excerpt, continuous, loop_or_extend, repeated_events, silence)
- Non-destructive source regions independent of final timeline placement & conservative complex-recording handling
- Contextual suitability gating (historical era, voices, indoor/outdoor, scale mismatch)
- Deterministic asset reuse, tampered/missing/ineligible asset detection, force_refresh
- Discovery boundary (disabled vs enabled with no provider, zero external requests)
- Storyboard step integration, legacy schema removal, audio-only selective invalidation
- Dynamic library expansion without hardcoded production asset counts
"""

from __future__ import annotations

import copy
import math
import struct
import uuid
import wave
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.audio.catalog import AudioLibraryCatalog
from app.audio.inspector import compute_file_checksum
from app.audio.planning import (
    AudioDirection,
    AudioIntention,
    AudioPlaybackIntent,
    AudioTimingAnchor,
    MusicCueDirection,
    ResolvedAudioPlan,
    SourceRegionSelection,
    build_effective_audio_intentions,
    validate_audio_intentions,
)
from app.audio.resolver import AudioResolver, check_contextual_suitability, classify_recording_structure
from app.audio.types import AudioAsset, AudioLicense, AudioTimeRegion
from app.config import settings
from app.db import Base
from app.models import Channel, PipelineJob, User, Video
from app.pipeline import LEGACY_EIGHT_STEPS, PipelineError, init_steps, rollback_step, update_step_content
from app.schemas import StoryboardBeat, VideoBibleOutput
from app.steps.storyboard import (
    SceneInput,
    StoryboardLLMOutput,
    VisualBeat,
    classify_storyboard_changes,
    generate_storyboard_step,
)


def _create_wav(path: Path, duration_sec: float = 1.0, freq: float = 440.0, sr: int = 44100, amp: float = 0.2) -> None:
    """Create a clean synthetic mono 16-bit PCM WAV file quickly for isolated fixture testing."""
    path.parent.mkdir(parents=True, exist_ok=True)
    n_samples = max(1, int(sr * duration_sec))
    chunk_len = min(n_samples, sr // 10)  # 0.1s cycle tiled cleanly
    chunk = bytearray()
    for i in range(chunk_len):
        val = int(32767 * amp * math.sin(2.0 * math.pi * freq * i / sr))
        chunk.extend(struct.pack("<h", val))
    repeats, rem = divmod(n_samples, chunk_len)
    data = bytes(chunk) * repeats + bytes(chunk[: rem * 2])
    with wave.open(str(path), "w") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(data)


def _register_synthetic_asset(
    catalog: AudioLibraryCatalog,
    lib_dir: Path,
    *,
    asset_id: str,
    name: str,
    asset_type: str,
    duration_sec: float,
    freq: float,
    description: str = "",
    tags: list[str] | None = None,
    moods: list[str] | None = None,
    energy: str | None = "low",
    environments: list[str] | None = None,
    events: list[str] | None = None,
    creative_uses: list[str] | None = None,
    license_id: str = "CC0-1.0",
    verification_status: str = "verified",
    commercial_use_allowed: bool = True,
    attribution_required: bool = False,
    loop_suitable: bool = False,
    loop_verified: bool = False,
    usable_region: AudioTimeRegion | None = None,
    usable_regions: list[AudioTimeRegion] | None = None,
    quality_notes: list[str] | None = None,
) -> AudioAsset:
    wav_path = lib_dir / f"{asset_type}/{asset_id}.wav"
    _create_wav(wav_path, duration_sec=duration_sec, freq=freq)
    tech = catalog.inspector.inspect_file(wav_path, relative_to=lib_dir, measure_loudness=False)
    tech.loop_suitable = loop_suitable
    tech.loop_verified = loop_verified
    tech.usable_region = usable_region
    tech.usable_regions = list(usable_regions or [])
    tech.quality_notes = list(quality_notes or [])
    asset = AudioAsset(
        id=asset_id,
        name=name,
        asset_type=asset_type,
        description=description,
        tags=tags or [],
        moods=moods or [],
        energy=energy,
        environments=environments or [],
        events=events or [],
        creative_uses=creative_uses or [],
        technical=tech,
        license=AudioLicense(
            source_provider="synthetic_fixture",
            original_asset_id=f"orig_{asset_id}",
            license_id=license_id,
            commercial_use_allowed=commercial_use_allowed,
            attribution_required=attribution_required,
            verification_status=verification_status,
        ),
    )
    return catalog.register_asset(asset, check_file_on_disk=True)


def _build_fixture_catalog(tmp_path: Path) -> tuple[AudioLibraryCatalog, Path]:
    """Create an isolated synthetic audio library covering all Phase 3C resolver test cases."""
    lib_dir = tmp_path / "audio_lib"
    cat = AudioLibraryCatalog(library_dir=lib_dir)

    # Music
    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="music_dark_mystery",
        name="Dark Mystery Ambient Drone",
        asset_type="music",
        duration_sec=12.0,
        freq=110.0,
        description="Minimal dark mysterious ambient synthesizer drone.",
        tags=["dark", "ambient", "drone", "mysterious", "instrumental"],
        moods=["mysterious", "dark", "suspenseful"],
        energy="low",
        creative_uses=["mysterious_cinematic_bed"],
        loop_suitable=True,
        loop_verified=False,
    )
    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="music_calm_piano",
        name="Calm Reflective Piano",
        asset_type="music",
        duration_sec=10.0,
        freq=261.6,
        description="Restrained calm piano ambient bed for explanation.",
        tags=["calm", "piano", "ambient", "reflective", "instrumental"],
        moods=["calm", "reflective", "curious"],
        energy="low",
        creative_uses=["scientific_documentary_bed"],
    )
    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="music_unverified_epic",
        name="Epic Mystery Choir",
        asset_type="music",
        duration_sec=10.0,
        freq=196.0,
        description="Unverified classical choir recording.",
        tags=["mysterious", "choir", "epic"],
        moods=["mysterious", "dramatic"],
        license_id="CC-BY-SA-4.0",
        verification_status="ineligible",
        commercial_use_allowed=False,
    )

    # Ambience
    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="amb_ocean_waves",
        name="Ocean Waves on Coastal Shore",
        asset_type="ambience",
        duration_sec=8.0,
        freq=130.0,
        description="Continuous ocean waves lapping a coastal shore.",
        tags=["ocean", "waves", "coastal", "sea", "shore", "water"],
        moods=["calm", "atmospheric"],
        environments=["ocean", "coast", "maritime", "beach"],
        events=["waves"],
        loop_suitable=True,
        loop_verified=False,
    )
    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="amb_steady_wind",
        name="Continuous Coastal Wind",
        asset_type="ambience",
        duration_sec=6.0,
        freq=165.0,
        description="Steady continuous outdoor wind airflow.",
        tags=["wind", "breeze", "air", "outdoor"],
        moods=["lonely", "atmospheric"],
        environments=["ocean", "coast", "outdoor"],
        events=["wind"],
        loop_suitable=True,
        loop_verified=False,
    )
    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="amb_city_traffic",
        name="Modern City Street Traffic",
        asset_type="ambience",
        duration_sec=10.0,
        freq=220.0,
        description="Modern urban street with passing cars, vans, and mopeds.",
        tags=["urban", "city", "street", "traffic", "cars", "coastal"],
        moods=["busy"],
        environments=["city", "street", "urban", "coast"],
        events=["traffic"],
    )
    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="amb_fridge_hum",
        name="Indoor Store Refrigerator Room Hum",
        asset_type="ambience",
        duration_sec=8.0,
        freq=120.0,
        description="Continuous convenience store refrigerator electrical drone.",
        tags=["indoor", "room", "hum", "refrigerator", "fridge", "interior", "cabin"],
        moods=["quiet", "neutral"],
        environments=["indoor", "room", "interior"],
        events=["electrical_hum"],
    )
    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="amb_forest_birds",
        name="Forest Birdsong Ambience",
        asset_type="ambience",
        duration_sec=9.0,
        freq=520.0,
        description="Outdoor woodland forest with birdsong and breeze.",
        tags=["forest", "birds", "birdsong", "nature", "woodland"],
        moods=["peaceful", "calm"],
        environments=["forest", "outdoor", "nature"],
        events=["birdsong"],
    )
    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="amb_harbor_voices",
        name="Harbor Boat Wharf With Voices",
        asset_type="ambience",
        duration_sec=10.0,
        freq=185.0,
        description="Boat at harbor wharf with people talking in background.",
        tags=["harbor", "wharf", "boat", "dock", "water"],
        moods=["atmospheric"],
        environments=["harbor", "wharf", "dock"],
        events=["boat_water"],
        quality_notes=["Contains background people talking per recording notes."],
    )

    # SFX
    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="sfx_footstep_wood_single",
        name="Single Footstep on Wood",
        asset_type="sfx",
        duration_sec=0.35,
        freq=310.0,
        description="Isolated crisp single footstep on wooden planks.",
        tags=["footstep", "footsteps", "wood", "wooden", "step", "walking"],
        moods=["neutral"],
        environments=["indoor", "wood_floor"],
        events=["footstep", "walking"],
        creative_uses=["wooden_deck_footstep"],
    )
    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="sfx_footsteps_long_continuous",
        name="Continuous Footsteps Walking on Hall Floor",
        asset_type="sfx",
        duration_sec=30.0,
        freq=290.0,
        description="Thirty-second continuous recording of steady walking footsteps on hard wooden corridor floor.",
        tags=["footstep", "footsteps", "walking", "corridor", "wood", "hall", "steps"],
        moods=["quiet"],
        environments=["corridor", "hall", "indoor"],
        events=["footsteps", "walking"],
        usable_region=AudioTimeRegion(
            start_sec=7.0,
            end_sec=15.0,
            description="Steady uninterrupted walking stride section",
            event_identity="walking_footsteps",
            verification_status="verified",
        ),
    )
    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="sfx_mechanical_click",
        name="Crisp Mechanical Metal Click",
        asset_type="sfx",
        duration_sec=0.45,
        freq=880.0,
        description="Clean isolated small mechanical metal latch click.",
        tags=["mechanical", "metal", "click", "latch", "switch", "small"],
        moods=["crisp", "precise"],
        environments=["indoor", "workshop", "laboratory"],
        events=["mechanical_click", "latch"],
    )
    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="sfx_wood_creak_heavy",
        name="Heavy Wood Timber Creaking",
        asset_type="sfx",
        duration_sec=5.5,
        freq=150.0,
        description="Heavy strained natural wood timber creaking.",
        tags=["wood", "wooden", "creak", "creaking", "heavy", "timber", "groan"],
        moods=["tense", "ominous"],
        environments=["ship", "wooden_structure", "forest"],
        events=["creaking", "wood_strain"],
        creative_uses=["ship_hull_groan"],
    )
    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="sfx_multitake_unverified_bells",
        name="Assorted Multi-Take Bell Strikes Compilation",
        asset_type="sfx",
        duration_sec=24.0,
        freq=400.0,
        description="Compilation of multiple separate bell strikes with long silence gaps.",
        tags=["bell", "chime", "toll", "strike"],
        moods=["solemn"],
        environments=["church", "tower"],
        events=["bell_strike"],
        quality_notes=["Multi-take compilation with 4 separate bell strikes and internal silence gaps."],
    )

    return cat, lib_dir


def _sample_scenes() -> tuple[list[dict[str, Any]], str]:
    scenes = [
        {
            "index": 1,
            "narration": "In 1872, a silent ship drifted across the Atlantic. Silent waves struck its wooden hull.",
            "visual_beats": [
                {
                    "id": "beat_1_1",
                    "narration_text": "In 1872, a silent ship drifted across the Atlantic.",
                    "motion": {"movement": "pull_out", "intensity": "subtle"},
                },
                {
                    "id": "beat_1_2",
                    "narration_text": "Silent waves struck its wooden hull.",
                    "motion": {"movement": "drift", "intensity": "subtle"},
                },
            ],
        },
        {
            "index": 2,
            "narration": "Steps echoed down the empty deck. Click by click, the compass needle froze.",
            "visual_beats": [
                {
                    "id": "beat_2_1",
                    "narration_text": "Steps echoed down the empty deck.",
                    "motion": {"movement": "push_in", "intensity": "subtle"},
                },
                {
                    "id": "beat_2_2",
                    "narration_text": "Click by click, the compass needle froze.",
                    "motion": {"movement": "static", "intensity": "subtle"},
                },
            ],
        },
    ]
    full_narration = " ".join(s["narration"] for s in scenes)
    return scenes, full_narration


# ===========================================================================
# 1. PLANNING AND TIMING TESTS
# ===========================================================================


def test_valid_canonical_audio_intentions_and_anchors():
    scenes, full_narration = _sample_scenes()
    intentions = [
        AudioIntention(
            intention_id="music_main",
            asset_type="music",
            description="Dark mysterious ambient drone",
            moods=["mysterious", "dark"],
            anchor=AudioTimingAnchor(kind="entire_video"),
            playback=AudioPlaybackIntent(behavior="loop_or_extend", duration_mode="match_anchor", allow_looping=True),
            prominence="background",
        ),
        AudioIntention(
            intention_id="amb_ocean_s1_s2",
            asset_type="ambience",
            description="Ocean waves on coastal shore",
            identity_tags=["ocean", "waves"],
            anchor=AudioTimingAnchor(kind="narrative_section", scene_index=1, end_scene_index=2),
            playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
        ),
        AudioIntention(
            intention_id="sfx_hull_creak",
            asset_type="sfx",
            description="Heavy wooden creak",
            identity_tags=["wood", "creak"],
            anchor=AudioTimingAnchor(kind="beat_start", scene_index=1, beat_id="beat_1_2", offset_seconds=0.3),
            playback=AudioPlaybackIntent(behavior="one_shot"),
        ),
        AudioIntention(
            intention_id="sfx_second_silent_phrase",
            asset_type="sfx",
            description="Subtle wave swell on second occurrence of 'silent'",
            identity_tags=["wave"],
            anchor=AudioTimingAnchor(
                kind="narration_phrase",
                scene_index=1,
                narration_phrase="silent",
                phrase_occurrence=2,
            ),
            playback=AudioPlaybackIntent(behavior="one_shot"),
        ),
    ]
    errors = validate_audio_intentions(intentions, scenes=scenes, script_narration=full_narration)
    assert errors == []


def test_videos_with_no_audio_intentions_and_intentional_silence():
    vb = VideoBibleOutput(
        bible_id="vb_silent",
        topic_summary="Minimal unadorned narration",
        audio_direction=AudioDirection(
            use_background_music=False,
            music_cues=[],
            ambience_approach="none",
            sound_design_preferences="Preserve unadorned spoken narration silence.",
        ),
    )
    effective, constraints = build_effective_audio_intentions([], vb.audio_direction)
    assert effective == []
    assert constraints == []

    # Explicit silence intention resolves to omitted_silence with no asset attached
    silence_intent = AudioIntention(
        intention_id="silence_climax",
        asset_type="sfx",
        description="Complete dramatic silence before reveal",
        anchor=AudioTimingAnchor(kind="beat_duration", beat_id="beat_2_2"),
        playback=AudioPlaybackIntent(behavior="silence", duration_mode="match_anchor"),
    )
    resolver = AudioResolver()
    plan = resolver.resolve_plan([silence_intent])
    assert len(plan.items) == 1
    assert plan.items[0].status == "omitted_silence"
    assert plan.items[0].selected_asset_id is None


def test_music_only_ambience_only_sfx_only_and_combined_plans(tmp_path):
    cat, _ = _build_fixture_catalog(tmp_path)
    resolver = AudioResolver(catalog=cat, auto_discovery_enabled=False)

    music_intent = AudioIntention(
        intention_id="m1",
        asset_type="music",
        description="Calm reflective piano underscore",
        moods=["calm", "reflective"],
        anchor=AudioTimingAnchor(kind="entire_video"),
        playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
    )
    amb_intent = AudioIntention(
        intention_id="a1",
        asset_type="ambience",
        description="Ocean waves on shore",
        identity_tags=["ocean", "waves"],
        environments=["ocean"],
        anchor=AudioTimingAnchor(kind="scene_duration", scene_index=1),
        playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
    )
    sfx_intent = AudioIntention(
        intention_id="s1",
        asset_type="sfx",
        description="Crisp mechanical metal click",
        identity_tags=["mechanical", "metal", "click"],
        events=["mechanical_click"],
        anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_2_2"),
        playback=AudioPlaybackIntent(behavior="one_shot"),
    )

    p_music = resolver.resolve_plan([music_intent])
    assert [i.selected_asset_id for i in p_music.resolved_items] == ["music_calm_piano"]

    p_amb = resolver.resolve_plan([amb_intent])
    assert [i.selected_asset_id for i in p_amb.resolved_items] == ["amb_ocean_waves"]

    p_sfx = resolver.resolve_plan([sfx_intent])
    assert [i.selected_asset_id for i in p_sfx.resolved_items] == ["sfx_mechanical_click"]
    sfx_item = p_sfx.items[0]
    assert 1 <= len(sfx_item.candidate_diagnostics) <= 5
    assert sfx_item.candidate_diagnostics[0].asset_id == sfx_item.selected_asset_id
    assert sfx_item.candidate_diagnostics[0].status == "selected"
    assert sfx_item.candidate_diagnostics[0].matched_terms

    p_all = resolver.resolve_plan([music_intent, amb_intent, sfx_intent])
    assert [i.selected_asset_id for i in p_all.resolved_items] == [
        "music_calm_piano",
        "amb_ocean_waves",
        "sfx_mechanical_click",
    ]


def test_explicit_asset_id_bypasses_lexical_overlap_threshold(tmp_path, monkeypatch):
    cat, _ = _build_fixture_catalog(tmp_path)
    resolver = AudioResolver(catalog=cat, auto_discovery_enabled=False)
    monkeypatch.setattr(resolver, "_score_candidate", lambda asset, intention: None)
    intent = AudioIntention(
        intention_id="sfx_selected_click",
        asset_type="sfx",
        description="A crisp spring-loaded control tap placed as a tiny tactile emphasis.",
        identity_tags=["spring-loaded", "control", "tap"],
        events=["button_press"],
        preferred_asset_id="sfx_mechanical_click",
        anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_2_2"),
        playback=AudioPlaybackIntent(behavior="one_shot"),
    )
    item = resolver.resolve_plan([intent]).items[0]
    assert item.status == "resolved"
    assert item.selected_asset_id == "sfx_mechanical_click"
    assert item.candidate_diagnostics[0].status == "selected"
    assert item.candidate_diagnostics[0].matched_terms == []
    assert item.match_score is None


def test_explicit_asset_action_conflict_is_rejected_and_uses_lexical_fallback(tmp_path):
    cat, lib_dir = _build_fixture_catalog(tmp_path)
    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="sfx_glass_vial_open",
        name="Opening a Glass Vial",
        asset_type="sfx",
        duration_sec=0.6,
        freq=550.0,
        description="Twisting open a small glass vial.",
        tags=["glass", "vial", "opening"],
        events=["vial_open"],
    )
    resolver = AudioResolver(catalog=cat, auto_discovery_enabled=False)
    intent = AudioIntention(
        intention_id="sfx_bottle_grasp",
        asset_type="sfx",
        description="A quiet hand grasp as someone takes a glass bottle.",
        identity_tags=["glass", "bottle", "grasp"],
        events=["grasp bottle"],
        preferred_asset_id="sfx_glass_vial_open",
        anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_2_2"),
        playback=AudioPlaybackIntent(behavior="one_shot"),
    )
    item = resolver.resolve_plan([intent]).items[0]
    assert item.selected_asset_id != "sfx_glass_vial_open"
    assert any(
        d.asset_id == "sfx_glass_vial_open"
        and d.status == "rejected_context"
        and "grasp" in (d.rejection_reason or "")
        for d in item.candidate_diagnostics
    ), item.candidate_diagnostics


def test_catalog_aware_prompt_contains_eligible_local_asset_metadata_only(tmp_path):
    from app.audio.ai_planner import (
        AudioPlanningLLMOutput,
        build_audio_plan_prompt,
        get_eligible_audio_asset_descriptors,
    )

    cat, _ = _build_fixture_catalog(tmp_path)
    descriptors, snapshot = get_eligible_audio_asset_descriptors(cat)
    prompt, version = build_audio_plan_prompt(
        topic="A small sound-design test",
        script_narration="The switch clicks once.",
        scenes=[{
            "index": 1,
            "narration": "The switch clicks once.",
            "visual_beats": [{"id": "beat_1_1", "narration_text": "The switch clicks once.", "visual_description": "A hand touches a metal switch."}],
        }],
        video_bible_data=None,
        creative_direction_data=None,
        voiceover_data=None,
        catalog_aware=True,
        audio_catalog=cat,
    )
    ids = {asset["asset_id"] for asset in descriptors}
    assert "sfx_mechanical_click" in ids
    assert "music_unverified_epic" not in ids
    assert "sfx_mechanical_click" in prompt
    assert "duration_seconds" in prompt
    assert snapshot in version
    assert AudioPlanningLLMOutput(audio_intentions=[]).unmatched_sound_opportunities == []


def test_music_substitution_cannot_replace_explicit_piano_but_dark_drone_still_matches(tmp_path):
    cat, _ = _build_fixture_catalog(tmp_path)
    resolver = AudioResolver(catalog=cat, auto_discovery_enabled=False)

    piano_intent = AudioIntention(
        intention_id="music_soft_piano",
        asset_type="music",
        description="A sparse, curious instrumental texture; soft piano, delicate sustained tones.",
        identity_tags=["soft piano", "delicate", "sustain", "instrumental"],
        moods=["mysterious", "intimate"],
        energy="low",
        anchor=AudioTimingAnchor(kind="entire_video"),
        playback=AudioPlaybackIntent(behavior="loop_or_extend", duration_mode="match_anchor", allow_looping=True),
        allow_creative_substitution=True,
    )
    piano_result = resolver.resolve_plan([piano_intent]).items[0]
    assert piano_result.status == "unresolved_no_match"
    assert piano_result.selected_asset_id is None

    drone_intent = AudioIntention(
        intention_id="music_dark_drone",
        asset_type="music",
        description="A dark mysterious ambient synthesizer drone.",
        identity_tags=["dark", "ambient", "drone", "synthesizer", "instrumental"],
        moods=["mysterious", "dark", "suspenseful"],
        energy="low",
        anchor=AudioTimingAnchor(kind="entire_video"),
        playback=AudioPlaybackIntent(behavior="loop_or_extend", duration_mode="match_anchor", allow_looping=True),
        allow_creative_substitution=True,
    )
    drone_result = resolver.resolve_plan([drone_intent]).items[0]
    assert drone_result.status == "resolved"
    assert drone_result.selected_asset_id == "music_dark_mystery"


def test_scribble_dirt_slide_does_not_match_gravel_footstep_by_material_overlap(tmp_path):
    """Use the saved Scribble slide intention against an isolated, temporary catalog."""
    cat, lib_dir = _build_fixture_catalog(tmp_path)
    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="sfx_footstep_gravel_scribble_fixture",
        name="Single Footstep on Gravel",
        asset_type="sfx",
        duration_sec=0.7,
        freq=210.0,
        description="Clean isolated footstep crunching on loose gravel.",
        tags=["footstep", "footsteps", "gravel", "crunch", "path", "step", "walking"],
        environments=["trail", "outdoor", "road", "courtyard"],
        events=["footstep", "walking"],
        creative_uses=["dirt_road_step", "railroad_ballast_step"],
    )

    # Relevant identity, events, and context copied from the saved beat_7_2 intention.
    dirt_slide = AudioIntention(
        intention_id="sfx_scribble_dirt_slide",
        asset_type="sfx",
        description="A short scrape and cascade of loose dirt as someone slides down a slope.",
        identity_tags=["dirt", "gravel", "sliding"],
        events=["sliding"],
        environments=["earthen slope"],
        anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_7_2", scene_index=7),
        playback=AudioPlaybackIntent(behavior="one_shot"),
        allow_creative_substitution=True,
    )
    resolver = AudioResolver(catalog=cat, auto_discovery_enabled=False)

    # Shared dirt/gravel vocabulary and the footstep's curated dirt-road use are not
    # enough to convert a walking transient into a sliding cascade.
    footstep_only = resolver.resolve_plan([dirt_slide]).items[0]
    assert footstep_only.status == "unresolved_no_match"
    assert footstep_only.selected_asset_id is None

    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="sfx_soil_slide_scribble_fixture",
        name="Loose Soil Sliding Down a Slope",
        asset_type="sfx",
        duration_sec=2.5,
        freq=125.0,
        description="Short scrape and cascade of soil, dirt, and gravel sliding down an earthen slope.",
        tags=["soil", "dirt", "gravel", "slide", "sliding", "cascade", "scrape"],
        environments=["earthen slope", "outdoor"],
        events=["soil_slide", "sliding"],
    )
    with_slide_asset = resolver.resolve_plan([dirt_slide]).items[0]
    assert with_slide_asset.status == "resolved"
    assert with_slide_asset.selected_asset_id == "sfx_soil_slide_scribble_fixture"


def test_scribble_missing_action_intentions_choose_action_specific_assets(tmp_path):
    """Saved Scribble SFX intentions resolve by action, not just shared material words."""
    cat, lib_dir = _build_fixture_catalog(tmp_path)
    candidates = [
        (
            "sfx_scribble_pencil_fixture", "Pencil Rapid Scribble",
            "Short pencil strokes scratching and drawing on paper.",
            ["pencil", "paper", "scratching", "drawing"], ["drawing", "pencil_scribble"], [],
        ),
        (
            "sfx_scribble_eraser_fixture", "Rubber Eraser Rubbing on Paper",
            "Dry rubber eraser strokes rubbing pencil marks from paper.",
            ["eraser", "rubber", "paper", "rubbing"], ["erasing"], [],
        ),
        (
            "sfx_scribble_collapse_fixture", "Pavement Fracture and Falling Debris",
            "Sharp pavement cracking followed by a brief crumble of road and earth debris.",
            ["pavement", "earth", "cracking", "rubble", "road", "debris"],
            ["road_collapse", "falling_debris"], ["street"],
        ),
        (
            "sfx_scribble_slide_fixture", "Loose Dirt and Gravel Sliding Down a Slope",
            "Short scrape and cascade of loose dirt and gravel sliding down an earthen slope.",
            ["dirt", "gravel", "loose", "sliding", "scrape", "cascade"],
            ["soil_slide", "sliding"], ["earthen_slope"],
        ),
        (
            "sfx_scribble_rope_fixture", "Braided Rope Tightening Under Strain",
            "Fiber rope slides against rough bark and tightens with a soft strain.",
            ["fiber_rope", "bark", "friction", "tightening", "strain"],
            ["tying_rope", "pulling_rope_taut"], ["outdoors"],
        ),
        (
            "sfx_scribble_bus_move_fixture", "Bus Chassis Creak and Body Rattle",
            "A strained metal creak and low bus-body rattle as the vehicle slips over loose dirt.",
            ["vehicle_metal", "creak", "body_rattle", "dirt", "bus"],
            ["bus_slipping", "dirt_sliding"], ["sinkhole"],
        ),
        (
            "sfx_scribble_bus_door_fixture", "Bus Drops and Door Swings Open",
            "A bus-body thud into earth followed by a short metal door swing and rattle.",
            ["vehicle_metal", "earth", "thud", "door_rattle", "bus"],
            ["bus_drops", "door_swings_open"], ["sinkhole"],
        ),
    ]
    for index, (asset_id, name, description, tags, events, environments) in enumerate(candidates):
        _register_synthetic_asset(
            cat, lib_dir,
            asset_id=asset_id,
            name=name,
            asset_type="sfx",
            duration_sec=1.2,
            freq=230.0 + 35.0 * index,
            description=description,
            tags=tags,
            events=events,
            environments=environments,
        )

    # The intentionally unsuitable alternative shares the exact dirt/gravel terms
    # and the existing curated road-step use, but it remains a walking transient.
    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="sfx_scribble_gravel_footstep_distractor",
        name="Single Footstep on Gravel",
        asset_type="sfx",
        duration_sec=0.7,
        freq=205.0,
        description="Clean isolated footstep crunching on loose dirt and gravel.",
        tags=["footstep", "footsteps", "dirt", "gravel", "crunch", "step", "walking"],
        environments=["outdoor", "road"],
        events=["footstep", "walking"],
        creative_uses=["dirt_road_step", "railroad_ballast_step"],
    )
    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="sfx_scribble_generic_metal_creak_distractor",
        name="Generic Metal Door Creak",
        asset_type="sfx",
        duration_sec=1.2,
        freq=155.0,
        description="A metal door creaks and rattles on its hinge.",
        tags=["metal", "door", "creak", "rattle"],
        events=["door_creak"],
    )

    saved_core = [
        (
            "sfx_pencil_drawing", "Short, uneven pencil strokes scratching across paper.",
            ["pencil", "paper", "scratching"], ["drawing"], [], True,
        ),
        (
            "sfx_eraser_friction", "A few close, dry rubber eraser strokes against paper.",
            ["eraser", "paper", "rubbing"], ["erasing"], [], False,
        ),
        (
            "sfx_road_collapse", "A sharp pavement fracture followed by a heavy, brief crumble of road and earth.",
            ["pavement", "earth", "cracking", "rubble"], ["road collapse", "falling debris"], ["street"], True,
        ),
        (
            "sfx_scribble_dirt_slide", "A short scrape and cascade of loose dirt as someone slides down a slope.",
            ["dirt", "gravel", "sliding"], ["sliding"], ["earthen slope"], True,
        ),
        (
            "sfx_rope_tree", "Braided fiber rope sliding against rough bark and tightening with a soft strain.",
            ["fiber rope", "bark", "friction"], ["tying rope", "pulling rope taut"], ["outdoors"], True,
        ),
        (
            "sfx_bus_slips", "A strained metal creak and low body rattle over a brief slide of loose dirt.",
            ["vehicle metal", "creak", "dirt"], ["bus slipping", "dirt sliding"], ["sinkhole"], True,
        ),
        (
            "sfx_bus_drop_door", "A heavy bus-body thud into earth followed by a short metal door swing and rattle.",
            ["vehicle metal", "earth", "thud", "door rattle"], ["bus drops", "door swings open"], ["sinkhole"], True,
        ),
    ]
    intentions = [
        AudioIntention(
            intention_id=intention_id,
            asset_type="sfx",
            description=description,
            identity_tags=identity_tags,
            events=events,
            environments=environments,
            anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_7_2", scene_index=7),
            playback=AudioPlaybackIntent(behavior="one_shot"),
            allow_creative_substitution=allow_creative,
        )
        for intention_id, description, identity_tags, events, environments, allow_creative in saved_core
    ]
    plan = AudioResolver(catalog=cat, auto_discovery_enabled=False).resolve_plan(intentions)
    selected = {item.intention.intention_id: item.selected_asset_id for item in plan.items}
    assert selected == {
        "sfx_pencil_drawing": "sfx_scribble_pencil_fixture",
        "sfx_eraser_friction": "sfx_scribble_eraser_fixture",
        "sfx_road_collapse": "sfx_scribble_collapse_fixture",
        "sfx_scribble_dirt_slide": "sfx_scribble_slide_fixture",
        "sfx_rope_tree": "sfx_scribble_rope_fixture",
        "sfx_bus_slips": "sfx_scribble_bus_move_fixture",
        "sfx_bus_drop_door": "sfx_scribble_bus_door_fixture",
    }


def test_curated_scribble_substitutions_and_exact_footsteps_remain_resolvable(tmp_path):
    """The action guard preserves normal steps and an explicit hull-groan creative use."""
    cat, lib_dir = _build_fixture_catalog(tmp_path)
    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="sfx_footstep_gravel_creative_fixture",
        name="Single Footstep on Gravel",
        asset_type="sfx",
        duration_sec=0.7,
        freq=210.0,
        description="Clean isolated footstep crunching on loose gravel.",
        tags=["footstep", "footsteps", "gravel", "crunch", "step", "walking"],
        environments=["outdoor", "road"],
        events=["footstep", "walking"],
        creative_uses=["dirt_road_step"],
    )
    resolver = AudioResolver(catalog=cat, auto_discovery_enabled=False)

    dirt_road_step = AudioIntention(
        intention_id="sfx_dirt_road_step",
        asset_type="sfx",
        description="Footstep crunching on a dirt road.",
        identity_tags=["footstep", "dirt", "road"],
        events=["footstep"],
        environments=["outdoor", "road"],
        anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_1_1"),
        playback=AudioPlaybackIntent(behavior="one_shot"),
        allow_creative_substitution=True,
    )
    step_result = resolver.resolve_plan([dirt_road_step]).items[0]
    assert step_result.status == "resolved"
    assert step_result.selected_asset_id == "sfx_footstep_gravel_creative_fixture"

    ship_hull_groan = AudioIntention(
        intention_id="sfx_ship_hull_groan",
        asset_type="sfx",
        description="A heavy wooden ship hull groaning under strain.",
        identity_tags=["ship", "hull", "groan"],
        events=["ship_hull_groan"],
        environments=["ship"],
        anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_1_2"),
        playback=AudioPlaybackIntent(behavior="one_shot"),
        allow_creative_substitution=True,
    )
    groan_result = resolver.resolve_plan([ship_hull_groan]).items[0]
    assert groan_result.status == "resolved"
    assert groan_result.selected_asset_id == "sfx_wood_creak_heavy"


def test_video_bible_music_cues_merge_without_duplication():
    vb_dir = AudioDirection(
        use_background_music=True,
        music_cues=[
            MusicCueDirection(
                section="entire_video",
                description="Dark mysterious ambient drone",
                moods=["mysterious", "dark"],
                energy="low",
                musical_characteristics=["ambient", "drone"],
            )
        ],
        context_constraints=["historical_19th_century"],
    )
    amb_only = [
        AudioIntention(
            intention_id="amb_1",
            asset_type="ambience",
            description="Ocean waves",
            identity_tags=["ocean", "waves"],
            anchor=AudioTimingAnchor(kind="scene_duration", scene_index=1),
        )
    ]
    eff1, global_c = build_effective_audio_intentions(amb_only, vb_dir)
    assert len(eff1) == 2
    assert eff1[0].asset_type == "music"
    assert eff1[0].intention_id == "music_entire_video"
    assert global_c == ["historical_19th_century"]

    # If Storyboard defines explicit music, Video Bible music_cues are NOT duplicated
    sb_with_music = [
        AudioIntention(
            intention_id="music_custom_s1",
            asset_type="music",
            description="Calm piano opening",
            moods=["calm"],
            anchor=AudioTimingAnchor(kind="narrative_section", scene_index=1, end_scene_index=2),
        )
    ] + amb_only
    eff2, _ = build_effective_audio_intentions(sb_with_music, vb_dir)
    assert [it.intention_id for it in eff2] == ["music_custom_s1", "amb_1"]


def test_invalid_timing_anchors_and_missing_or_repeated_narration_phrases():
    scenes, full_narration = _sample_scenes()
    original_narration = copy.deepcopy(full_narration)

    # Schema-level invalid anchor structures
    with pytest.raises(ValidationError):
        AudioTimingAnchor(kind="scene_start")  # missing scene_index
    with pytest.raises(ValidationError):
        AudioTimingAnchor(kind="narrative_section", scene_index=3, end_scene_index=1)  # end < start
    with pytest.raises(ValidationError):
        AudioTimingAnchor(kind="beat_start")  # missing beat_id
    with pytest.raises(ValidationError):
        AudioTimingAnchor(kind="narration_phrase", narration_phrase="   ")  # empty phrase

    # Storyboard-level anchor validation errors
    bad_intentions = [
        AudioIntention(
            intention_id="bad_scene",
            asset_type="ambience",
            description="Wind",
            anchor=AudioTimingAnchor(kind="scene_duration", scene_index=99),
        ),
        AudioIntention(
            intention_id="bad_beat",
            asset_type="sfx",
            description="Click",
            anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_9_9"),
        ),
        AudioIntention(
            intention_id="mismatched_beat_scene",
            asset_type="sfx",
            description="Click",
            anchor=AudioTimingAnchor(kind="beat_start", scene_index=2, beat_id="beat_1_1"),
        ),
        AudioIntention(
            intention_id="missing_phrase",
            asset_type="sfx",
            description="Explosion",
            anchor=AudioTimingAnchor(kind="narration_phrase", scene_index=1, narration_phrase="volcanic eruption"),
        ),
        AudioIntention(
            intention_id="repeated_phrase_oob",
            asset_type="sfx",
            description="Click",
            anchor=AudioTimingAnchor(
                kind="narration_phrase",
                beat_id="beat_2_2",
                narration_phrase="click",
                phrase_occurrence=3,  # 'Click by click' has only 2 occurrences
            ),
        ),
    ]
    errors = validate_audio_intentions(bad_intentions, scenes=scenes, script_narration=full_narration)
    assert len(errors) == 5
    assert any("scene_index 99" in e for e in errors)
    assert any("beat_9_9" in e for e in errors)
    assert any("belongs to scene 1, not scene 2" in e for e in errors)
    assert any("volcanic eruption" in e for e in errors)
    assert any("occurrence 3 exceeds actual occurrences (2)" in e for e in errors)
    # Approved narration must never be modified
    assert full_narration == original_narration

    # 2nd occurrence of 'click' in beat_2_2 ('Click by click') IS valid
    valid_repeat = AudioIntention(
        intention_id="valid_second_click",
        asset_type="sfx",
        description="Second click",
        anchor=AudioTimingAnchor(
            kind="narration_phrase",
            beat_id="beat_2_2",
            narration_phrase="click",
            phrase_occurrence=2,
        ),
    )
    assert validate_audio_intentions([valid_repeat], scenes=scenes, script_narration=full_narration) == []


# ===========================================================================
# 2. PLAYBACK BEHAVIOR & USABLE REGION TESTS
# ===========================================================================


def test_one_shot_preserves_transient_decay_and_accepts_short_asset_in_long_scene(tmp_path):
    cat, lib_dir = _build_fixture_catalog(tmp_path)
    resolver = AudioResolver(catalog=cat, auto_discovery_enabled=False)

    # Short 0.45s click selected cleanly even when anchored inside a longer scene
    intent = AudioIntention(
        intention_id="sfx_click_once",
        asset_type="sfx",
        description="Single crisp mechanical metal click",
        identity_tags=["mechanical", "metal", "click"],
        events=["mechanical_click"],
        anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_2_2"),
        playback=AudioPlaybackIntent(behavior="one_shot", duration_mode="natural", preserve_transient_decay=True),
    )
    wav_file = lib_dir / "sfx/sfx_mechanical_click.wav"
    checksum_before = compute_file_checksum(wav_file)

    plan = resolver.resolve_plan([intent])
    item = plan.items[0]
    assert item.status == "resolved"
    assert item.selected_asset_id == "sfx_mechanical_click"
    assert item.playback_plan is not None
    assert item.playback_plan.behavior == "one_shot"
    assert item.playback_plan.preserve_transient_decay is True
    assert item.playback_plan.loop_strategy == "none"
    # Preserves full natural duration (0.45s), never arbitrarily truncated
    assert item.playback_plan.source_region is not None
    assert item.playback_plan.source_region.start_sec == 0.0
    assert abs(item.playback_plan.source_region.end_sec - 0.45) < 0.02
    assert item.playback_plan.fade_in_seconds == 0.0
    # Zero destructive modification of original library file
    assert compute_file_checksum(wav_file) == checksum_before


def test_partial_excerpt_of_30s_footsteps_used_for_4s_independent_of_timeline(tmp_path):
    cat, lib_dir = _build_fixture_catalog(tmp_path)
    resolver = AudioResolver(catalog=cat, auto_discovery_enabled=False)

    # 30s footsteps recording with verified region 7.0-15.0s -> excerpt 7.0-11.0s (4s)
    # Independent of final video placement (scene 2 / beat_2_1)
    intent = AudioIntention(
        intention_id="sfx_corridor_walk_4s",
        asset_type="sfx",
        description="Continuous walking footsteps in corridor hall",
        identity_tags=["footsteps", "walking", "corridor", "hall"],
        environments=["corridor", "hall"],
        events=["footsteps", "walking"],
        anchor=AudioTimingAnchor(kind="beat_duration", scene_index=2, beat_id="beat_2_1"),
        playback=AudioPlaybackIntent(
            behavior="partial_excerpt",
            duration_mode="bounded_seconds",
            target_duration_seconds=4.0,
        ),
    )
    wav_file = lib_dir / "sfx/sfx_footsteps_long_continuous.wav"
    checksum_before = compute_file_checksum(wav_file)

    plan = resolver.resolve_plan([intent])
    item = plan.items[0]
    assert item.status == "resolved"
    assert item.selected_asset_id == "sfx_footsteps_long_continuous"
    assert item.selected_asset_duration_seconds == pytest.approx(30.0, abs=0.05)
    assert item.playback_plan is not None
    sr = item.playback_plan.source_region
    assert sr is not None
    assert sr.region_kind == "verified_region"
    assert sr.verification_status == "verified"
    assert sr.start_sec == 7.0
    assert sr.end_sec == 11.0
    assert sr.duration_seconds == 4.0
    # Final timeline placement remains symbolic anchor (not fabricated timestamps)
    assert item.intention.anchor.beat_id == "beat_2_1"
    # Original 30s file remains untouched on disk
    assert compute_file_checksum(wav_file) == checksum_before


def test_short_ambience_loop_or_extend_honestly_flags_unverified_loop(tmp_path):
    cat, _ = _build_fixture_catalog(tmp_path)
    resolver = AudioResolver(catalog=cat, auto_discovery_enabled=False)

    # 8s ocean waves extended across a 24s section
    intent = AudioIntention(
        intention_id="amb_ocean_extended",
        asset_type="ambience",
        description="Continuous ocean waves on coastal shore",
        identity_tags=["ocean", "waves", "shore"],
        environments=["ocean", "coast"],
        anchor=AudioTimingAnchor(kind="narrative_section", scene_index=1, end_scene_index=2),
        playback=AudioPlaybackIntent(
            behavior="loop_or_extend",
            duration_mode="bounded_seconds",
            target_duration_seconds=24.0,
            allow_looping=True,
        ),
    )
    plan = resolver.resolve_plan([intent])
    item = plan.items[0]
    assert item.status == "resolved"
    assert item.selected_asset_id == "amb_ocean_waves"
    assert item.playback_plan is not None
    assert item.playback_plan.loop_strategy == "crossfade_loop"
    # Creator-labeled loop_suitable=True MUST NOT be treated as verified seamless looping
    assert item.playback_plan.loop_verified is False
    assert item.playback_plan.crossfade_seconds is not None and item.playback_plan.crossfade_seconds > 0.0
    assert any("not been verified for seamless looping" in w for w in item.quality_warnings)


def test_repeated_individual_sound_effects_with_discrete_anchors(tmp_path):
    cat, _ = _build_fixture_catalog(tmp_path)
    resolver = AudioResolver(catalog=cat, auto_discovery_enabled=False)

    # Cannot combine repeated_events with continuous looping
    with pytest.raises(ValidationError):
        AudioPlaybackIntent(behavior="repeated_events", repeat_count=3, allow_looping=True)
    with pytest.raises(ValidationError):
        AudioPlaybackIntent(behavior="one_shot", allow_looping=True)

    intent = AudioIntention(
        intention_id="sfx_compass_clicks",
        asset_type="sfx",
        description="Crisp mechanical metal click on each compass tick",
        identity_tags=["mechanical", "metal", "click"],
        events=["mechanical_click"],
        anchor=AudioTimingAnchor(kind="narration_phrase", beat_id="beat_2_2", narration_phrase="click", phrase_occurrence=1),
        playback=AudioPlaybackIntent(
            behavior="repeated_events",
            repeat_count=2,
            repeat_motivation="Matches 'Click by click' compass needle movement",
            repeat_anchors=[
                AudioTimingAnchor(kind="narration_phrase", beat_id="beat_2_2", narration_phrase="click", phrase_occurrence=1),
                AudioTimingAnchor(kind="narration_phrase", beat_id="beat_2_2", narration_phrase="click", phrase_occurrence=2),
            ],
        ),
    )
    plan = resolver.resolve_plan([intent])
    item = plan.items[0]
    assert item.status == "resolved"
    assert item.selected_asset_id == "sfx_mechanical_click"
    assert item.playback_plan is not None
    assert item.playback_plan.behavior == "repeated_events"
    assert item.playback_plan.loop_strategy == "none"
    assert item.playback_plan.repeat_count == 2
    assert len(item.playback_plan.repeat_anchors) == 2


def test_complex_multitake_recording_without_verified_region_returns_unresolved(tmp_path):
    cat, _ = _build_fixture_catalog(tmp_path)
    resolver = AudioResolver(catalog=cat, auto_discovery_enabled=False)

    # Only bell recording in fixture catalog is an unverified 24s multi-take compilation
    intent = AudioIntention(
        intention_id="sfx_single_bell",
        asset_type="sfx",
        description="Single solemn bell toll strike",
        identity_tags=["bell", "toll", "strike"],
        events=["bell_strike"],
        anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_1_1"),
        playback=AudioPlaybackIntent(behavior="one_shot"),
    )
    plan = resolver.resolve_plan([intent])
    item = plan.items[0]
    assert item.status == "unresolved_no_verified_region"
    assert item.selected_asset_id is None
    assert "no verified usable region" in (item.unresolved_reason or "").lower()
    assert len(item.candidate_diagnostics) <= 5
    assert any(
        d.status == "rejected_playback" and "no verified usable region" in (d.rejection_reason or "").lower()
        for d in item.candidate_diagnostics
    )


def test_invalid_or_out_of_bounds_source_regions_rejected(tmp_path):
    with pytest.raises(ValidationError):
        SourceRegionSelection(start_sec=5.0, end_sec=3.0)
    with pytest.raises(ValidationError):
        SourceRegionSelection(start_sec=2.0, end_sec=2.0)

    lib_dir = tmp_path / "audio_lib_bounds"
    cat = AudioLibraryCatalog(library_dir=lib_dir)
    wav = lib_dir / "sfx/test_clip.wav"
    _create_wav(wav, duration_sec=2.0, freq=440.0)
    tech = cat.inspector.inspect_file(wav, relative_to=lib_dir, measure_loudness=False)
    tech.usable_regions = [AudioTimeRegion(start_sec=0.5, end_sec=5.0, verification_status="verified")]
    bad_asset = AudioAsset(
        id="sfx_bad_regions",
        name="Bad Regions",
        asset_type="sfx",
        technical=tech,
        license=AudioLicense(source_provider="custom", license_id="CC0-1.0"),
    )
    res = cat.validator.validate_asset(bad_asset, check_file_on_disk=True)
    assert res.is_valid is False
    assert any("Usable region[0] end_sec" in e for e in res.errors)


# ===========================================================================
# 3. ASSET RESOLUTION, CONTEXTUAL SUITABILITY, REUSE & DISCOVERY BOUNDARY
# ===========================================================================


def test_ineligible_assets_excluded_and_contextual_suitability_enforced(tmp_path):
    cat, _ = _build_fixture_catalog(tmp_path)
    resolver = AudioResolver(catalog=cat, auto_discovery_enabled=False)

    # 1. Unverified/ineligible choir track is never selected
    music_intent = AudioIntention(
        intention_id="m_choir",
        asset_type="music",
        description="Epic mysterious choir",
        identity_tags=["choir", "epic"],
        moods=["mysterious"],
        anchor=AudioTimingAnchor(kind="entire_video"),
    )
    res_m = resolver.resolve_plan([music_intent])
    assert res_m.items[0].selected_asset_id != "music_unverified_epic"

    # 2. Modern city traffic rejected in historical 19th-century sailing ship context
    traffic_in_1872 = AudioIntention(
        intention_id="amb_street_1872",
        asset_type="ambience",
        description="City street traffic ambience",
        identity_tags=["city", "street", "traffic"],
        environments=["city", "street"],
        anchor=AudioTimingAnchor(kind="scene_duration", scene_index=1),
        context_constraints=["historical_19th_century", "sailing", "no_modern_traffic"],
    )
    res_traffic = resolver.resolve_plan([traffic_in_1872])
    assert res_traffic.items[0].status == "unresolved_context_incompatible"
    assert res_traffic.items[0].selected_asset_id is None

    # 3. Refrigerator hum rejected inside 18th-century wooden cabin
    fridge_in_1700s = AudioIntention(
        intention_id="amb_wooden_cabin",
        asset_type="ambience",
        description="Quiet indoor wooden cabin room hum",
        identity_tags=["indoor", "room", "hum", "cabin"],
        environments=["indoor", "cabin"],
        anchor=AudioTimingAnchor(kind="scene_duration", scene_index=1),
        context_constraints=["historical", "18th_century", "wooden_cabin"],
    )
    res_fridge = resolver.resolve_plan([fridge_in_1700s])
    assert res_fridge.items[0].status == "unresolved_context_incompatible"

    # 4. Forest birds rejected inside enclosed industrial room
    birds_in_factory = AudioIntention(
        intention_id="amb_industrial_room",
        asset_type="ambience",
        description="Calm forest birds inside enclosed industrial room",
        identity_tags=["forest", "birds"],
        environments=["indoor_enclosed", "factory"],
        anchor=AudioTimingAnchor(kind="scene_duration", scene_index=1),
        context_constraints=["indoor_enclosed"],
    )
    # Verify check_contextual_suitability catches birds when user didn't want outdoor wildlife
    amb_birds = cat.get("amb_forest_birds")
    indoor_only_intent = AudioIntention(
        intention_id="amb_factory_quiet",
        asset_type="ambience",
        description="Quiet enclosed factory room atmosphere",
        identity_tags=["calm", "room"],
        environments=["factory", "indoor_enclosed"],
        anchor=AudioTimingAnchor(kind="scene_duration", scene_index=1),
        context_constraints=["indoor_enclosed"],
    )
    ok_birds, reason_birds = check_contextual_suitability(amb_birds, indoor_only_intent, ["indoor_enclosed"])
    assert ok_birds is False
    assert "outdoor wildlife" in (reason_birds or "").lower()

    # 5. Human conversations rejected in abandoned harbor scene
    abandoned_harbor = AudioIntention(
        intention_id="amb_abandoned_wharf",
        asset_type="ambience",
        description="Deserted harbor boat wharf water",
        identity_tags=["harbor", "wharf", "boat"],
        environments=["harbor", "wharf"],
        anchor=AudioTimingAnchor(kind="scene_duration", scene_index=1),
        context_constraints=["abandoned", "no_voices"],
    )
    res_harbor = resolver.resolve_plan([abandoned_harbor])
    assert res_harbor.items[0].status == "unresolved_context_incompatible"

    # 6. Small metal click rejected for massive structural collapse
    big_collapse = AudioIntention(
        intention_id="sfx_collapse",
        asset_type="sfx",
        description="Massive metallic structural collapse crash",
        identity_tags=["metal", "collapse", "crash"],
        events=["structural_collapse"],
        anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_1_1"),
    )
    res_collapse = resolver.resolve_plan([big_collapse])
    assert res_collapse.items[0].selected_asset_id != "sfx_mechanical_click"


def test_composite_environment_and_missing_unavailable_sound(tmp_path):
    cat, _ = _build_fixture_catalog(tmp_path)
    resolver = AudioResolver(catalog=cat, auto_discovery_enabled=False)

    composite = [
        AudioIntention(
            intention_id="amb_sea",
            asset_type="ambience",
            description="Ocean waves",
            identity_tags=["ocean", "waves"],
            environments=["ocean"],
            anchor=AudioTimingAnchor(kind="narrative_section", scene_index=1, end_scene_index=2),
            playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
        ),
        AudioIntention(
            intention_id="amb_wind",
            asset_type="ambience",
            description="Steady coastal wind",
            identity_tags=["wind", "breeze"],
            environments=["coast"],
            anchor=AudioTimingAnchor(kind="narrative_section", scene_index=1, end_scene_index=2),
            playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
        ),
        AudioIntention(
            intention_id="sfx_hull",
            asset_type="sfx",
            description="Heavy wooden timber creak",
            identity_tags=["wood", "creak", "heavy"],
            events=["creaking"],
            anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_1_2"),
            playback=AudioPlaybackIntent(behavior="one_shot"),
        ),
        AudioIntention(
            intention_id="sfx_alien",
            asset_type="sfx",
            description="Alien laser plasma teleportation",
            identity_tags=["alien", "laser", "plasma", "teleportation"],
            anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_2_1"),
            playback=AudioPlaybackIntent(behavior="one_shot"),
        ),
    ]
    plan = resolver.resolve_plan(composite, global_constraints=["historical_19th_century"])
    by_id = {it.intention.intention_id: it for it in plan.items}
    assert by_id["amb_sea"].selected_asset_id == "amb_ocean_waves"
    assert by_id["amb_wind"].selected_asset_id == "amb_steady_wind"
    assert by_id["sfx_hull"].selected_asset_id == "sfx_wood_creak_heavy"
    assert by_id["sfx_alien"].status == "unresolved_no_match"
    assert by_id["sfx_alien"].selected_asset_id is None
    assert by_id["sfx_alien"].discovery_attempted is False


def test_deterministic_reuse_across_library_expansion_and_tampered_or_missing_detection(tmp_path):
    cat, lib_dir = _build_fixture_catalog(tmp_path)
    resolver = AudioResolver(catalog=cat, auto_discovery_enabled=False)

    intent = AudioIntention(
        intention_id="sfx_wood_step",
        asset_type="sfx",
        description="Single footstep on wood",
        identity_tags=["footstep", "wood"],
        events=["footstep"],
        anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_2_1"),
        playback=AudioPlaybackIntent(behavior="one_shot"),
    )

    plan1 = resolver.resolve_plan([intent])
    assert plan1.items[0].selected_asset_id == "sfx_footstep_wood_single"
    assert plan1.items[0].reused_previous_selection is False

    # Expand library dynamically with a brand-new even-more-specific wood footstep asset
    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="sfx_footstep_wood_premium",
        name="Single Footstep on Wood Plank",
        asset_type="sfx",
        duration_sec=0.30,
        freq=330.0,
        description="Single footstep on wood plank.",
        tags=["footstep", "wood", "plank", "single"],
        events=["footstep"],
    )

    # Without force_refresh, deterministic reuse keeps the original verified selection!
    plan2 = resolver.resolve_plan([intent], previous_plan=plan1, force_refresh=False)
    assert plan2.items[0].selected_asset_id == "sfx_footstep_wood_single"
    assert plan2.items[0].reused_previous_selection is True

    # With force_refresh=True, fresh selection runs cleanly
    plan_refreshed = resolver.resolve_plan([intent], previous_plan=plan1, force_refresh=True)
    assert plan_refreshed.items[0].reused_previous_selection is False

    # Tamper with previously selected file on disk -> MUST NOT silently reuse stale/modified audio!
    orig_file = lib_dir / "sfx/sfx_footstep_wood_single.wav"
    orig_file.write_bytes(b"corrupted_audio_bytes_tampered")
    plan_after_tamper = resolver.resolve_plan([intent], previous_plan=plan1, force_refresh=False)
    assert plan_after_tamper.items[0].selected_asset_id == "sfx_footstep_wood_premium"
    assert plan_after_tamper.items[0].reused_previous_selection is False
    assert any("failed disk/checksum validation" in w for w in plan_after_tamper.warnings)

    # Delete a unique previously selected asset with no replacement -> explicit unresolved_asset_unavailable
    click_intent = AudioIntention(
        intention_id="sfx_unique_click",
        asset_type="sfx",
        description="Crisp mechanical metal click",
        identity_tags=["mechanical", "metal", "click"],
        events=["mechanical_click"],
        anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_2_2"),
        playback=AudioPlaybackIntent(behavior="one_shot"),
    )
    click_plan1 = resolver.resolve_plan([click_intent])
    assert click_plan1.items[0].selected_asset_id == "sfx_mechanical_click"
    (lib_dir / "sfx/sfx_mechanical_click.wav").unlink()
    click_plan_missing = resolver.resolve_plan([click_intent], previous_plan=click_plan1, force_refresh=False)
    assert click_plan_missing.items[0].status == "unresolved_asset_unavailable"
    assert click_plan_missing.items[0].selected_asset_id is None


def test_discovery_enabled_without_provider_makes_no_external_requests(tmp_path, monkeypatch):
    cat, _ = _build_fixture_catalog(tmp_path)

    # Fail test immediately if anything tries to open an external socket/URL
    import urllib.request
    def _forbid_network(*args, **kwargs):
        raise AssertionError("External network request attempted during local-first resolution!")
    monkeypatch.setattr(urllib.request, "urlopen", _forbid_network)

    resolver = AudioResolver(catalog=cat, auto_discovery_enabled=True, discovery_provider=None)
    missing_intent = AudioIntention(
        intention_id="sfx_spaceship_warp",
        asset_type="sfx",
        description="Spaceship hyperdrive warp jump",
        identity_tags=["spaceship", "hyperdrive", "warp"],
        anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_1_1"),
    )
    plan = resolver.resolve_plan([missing_intent])
    assert plan.auto_discovery_enabled is True
    assert plan.resolution_mode == "local_first_no_provider"
    assert len(plan.warnings) >= 1
    item = plan.items[0]
    assert item.status == "unresolved_no_match"
    assert item.discovery_attempted is False
    assert item.discovery_note is not None and "no online discovery provider" in item.discovery_note.lower()


# ===========================================================================
# 4. PIPELINE INTEGRATION, REAL CATALOG FIXTURES & SELECTIVE INVALIDATION
# ===========================================================================


def test_storyboard_step_integrates_audio_intentions_and_resolves_plan(monkeypatch, tmp_path):
    cat, _ = _build_fixture_catalog(tmp_path)
    monkeypatch.setattr(settings, "audio_library_dir", str(tmp_path / "audio_lib"))
    monkeypatch.setattr(settings, "audio_auto_discovery_enabled", False)

    narration = (
        "In 1872 a silent ship drifted across the Atlantic. "
        "Waves struck its wooden hull in the mist. "
        "Footsteps echoed across the empty deck. "
        "Click by click the brass compass froze."
    )
    mock_sb = StoryboardLLMOutput(
        subject_anchor="A weathered 19th-century wooden sailing ship.",
        environment_anchor="Misty open Atlantic ocean under overcast skies.",
        scenes=[
            SceneInput(
                narration="In 1872 a silent ship drifted across the Atlantic. Waves struck its wooden hull in the mist.",
                visual_intent="establishing",
                visual_purpose="Establish maritime mystery",
                environment="Atlantic ocean",
                uses_anchor=True,
                visual_beats=[
                    VisualBeat(
                        id="beat_1_1",
                        order=1,
                        narration_text="In 1872 a silent ship drifted across the Atlantic.",
                        visual_description="Wide view of a sailing brigantine drifting on foggy gray Atlantic waters.",
                        visual_intent="establishing",
                        shot_type="wide",
                        motion={"movement": "pull_out", "intensity": "subtle"},
                    ),
                    VisualBeat(
                        id="beat_1_2",
                        order=2,
                        narration_text="Waves struck its wooden hull in the mist.",
                        visual_description="Low angle on dark waves lapping against timber hull planks.",
                        visual_intent="environmental_context",
                        shot_type="medium",
                        motion={"movement": "drift", "intensity": "subtle"},
                    ),
                ],
            ),
            SceneInput(
                narration="Footsteps echoed across the empty deck. Click by click the brass compass froze.",
                visual_intent="detail_focus",
                visual_purpose="Build suspense on abandoned deck",
                environment="Wooden ship deck",
                uses_anchor=True,
                visual_beats=[
                    VisualBeat(
                        id="beat_2_1",
                        order=1,
                        narration_text="Footsteps echoed across the empty deck.",
                        visual_description="Weathered wet wooden deck planks stretching into fog.",
                        visual_intent="detail_focus",
                        shot_type="medium",
                        motion={"movement": "push_in", "intensity": "subtle"},
                    ),
                    VisualBeat(
                        id="beat_2_2",
                        order=2,
                        narration_text="Click by click the brass compass froze.",
                        visual_description="Macro close-up of an antique brass compass needle shivering.",
                        visual_intent="detail_focus",
                        shot_type="close-up",
                        motion={"movement": "static", "intensity": "subtle"},
                    ),
                ],
            ),
        ],
    )
    from app.audio.ai_planner import AudioPlanningLLMOutput

    mock_audio_plan = AudioPlanningLLMOutput(
        music_decision="use_video_bible_music",
        sound_design_decision="planned_cues",
        audio_intentions=[
            AudioIntention(
                intention_id="amb_ocean",
                asset_type="ambience",
                description="Ocean waves on shore",
                identity_tags=["ocean", "waves"],
                environments=["ocean"],
                anchor=AudioTimingAnchor(kind="narrative_section", scene_index=1, end_scene_index=2),
                playback=AudioPlaybackIntent(behavior="loop_or_extend", duration_mode="match_anchor", allow_looping=True),
            ),
            AudioIntention(
                intention_id="sfx_deck_step",
                asset_type="sfx",
                description="Footstep on wooden planks",
                identity_tags=["footstep", "wood"],
                events=["footstep"],
                anchor=AudioTimingAnchor(kind="beat_start", scene_index=2, beat_id="beat_2_1"),
                playback=AudioPlaybackIntent(behavior="one_shot"),
                allow_creative_substitution=True,
            ),
            AudioIntention(
                intention_id="sfx_compass_clicks",
                asset_type="sfx",
                description="Crisp mechanical metal click",
                identity_tags=["mechanical", "metal", "click"],
                events=["mechanical_click"],
                anchor=AudioTimingAnchor(kind="narration_phrase", beat_id="beat_2_2", narration_phrase="click", phrase_occurrence=1),
                playback=AudioPlaybackIntent(
                    behavior="repeated_events",
                    repeat_count=2,
                    repeat_motivation="Matches 'Click by click'",
                    repeat_anchors=[
                        AudioTimingAnchor(kind="narration_phrase", beat_id="beat_2_2", narration_phrase="click", phrase_occurrence=1),
                        AudioTimingAnchor(kind="narration_phrase", beat_id="beat_2_2", narration_phrase="click", phrase_occurrence=2),
                    ],
                ),
            ),
        ],
    )

    class _FakeLLMResult:
        def __init__(self, out_val):
            self.output = out_val
            self.input_tokens = 120
            self.output_tokens = 250
            self.thinking_tokens = None
            self.latency_seconds = 0.05

    class _FakeLLM:
        provider_name = "fake_test"
        model = "fake-model"
        def generate_structured(self, prompt, response_model, task):
            if response_model is AudioPlanningLLMOutput:
                assert "Authoritative Video Bible Audio Direction" in prompt
                return _FakeLLMResult(mock_audio_plan)
            assert "Audio Direction (from Video Bible):" not in prompt
            return _FakeLLMResult(mock_sb)

    monkeypatch.setattr("app.steps.storyboard.get_llm", lambda task=None: _FakeLLM())

    class _DummyVideo:
        id = uuid.uuid4()
        topic = "The Mary Celeste Mystery"
        title = "The Ghost Ship of 1872"
        channel = None
        duration_mode = "manual"
        target_duration = 60
        visual_style_id = None
        visual_style_version = None
        visual_style_snapshot = None

    class _DummyStep:
        name = "storyboard"
        user_prompt = None
        output = None

    vb_dict = VideoBibleOutput(
        bible_id="vb_mary_celeste",
        topic_summary="Mystery of the Mary Celeste",
        audio_direction=AudioDirection(
            use_background_music=True,
            music_cues=[
                MusicCueDirection(
                    section="entire_video",
                    description="Dark mysterious ambient drone",
                    moods=["mysterious", "dark"],
                    energy="low",
                    musical_characteristics=["ambient", "drone"],
                )
            ],
            ambience_approach="Ocean waves and coastal wind",
            context_constraints=["historical_19th_century", "abandoned", "no_voices"],
        ),
    ).model_dump()

    out = generate_storyboard_step(
        _DummyVideo(),
        prev={"script": {"script": {"narration": narration}}, "video_bible": {"video_bible": vb_dict}},
        step=_DummyStep(),
    )

    sb = out["storyboard"]
    assert "audio_intentions" in sb
    assert "resolved_audio_plan" in sb
    # 1 merged music cue from Video Bible + 3 Storyboard intentions = 4 total
    assert len(sb["audio_intentions"]) == 4
    resolved_plan = ResolvedAudioPlan.model_validate(sb["resolved_audio_plan"])
    resolved_ids = {it.intention.intention_id: it.selected_asset_id for it in resolved_plan.items}
    assert resolved_ids == {
        "music_entire_video": "music_dark_mystery",
        "amb_ocean": "amb_ocean_waves",
        "sfx_deck_step": "sfx_footstep_wood_single",
        "sfx_compass_clicks": "sfx_mechanical_click",
    }
    # Verify legacy foley_cues field is completely absent from scenes and beats
    assert "foley_cues" not in sb["scenes"][0]
    assert "foley_cues" not in sb["scenes"][0]["visual_beats"][0]
    assert "foley_cues" not in sb["beats"][0]


def test_audio_only_storyboard_edit_and_rollback_preserve_images_voiceover_and_motion():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)

    with Session(engine) as db:
        user = User(email="audio3c@test.local", password_hash="x")
        db.add(user)
        db.flush()
        channel = Channel(name="Test", niche="history", user_id=user.id)
        db.add(channel)
        db.flush()
        video = Video(channel_id=channel.id, topic="History", status="completed", output_path="final.mp4")
        db.add(video)
        db.flush()
        init_steps(db, video, steps=LEGACY_EIGHT_STEPS)

        narration = "Waves struck the wooden hull."
        base_sb_output = {
            "storyboard": {
                "scenes": [
                    {
                        "index": 1,
                        "narration": narration,
                        "visual_beats": [
                            {
                                "id": "beat_1_1",
                                "scene_id": "1",
                                "order": 1,
                                "narration_text": narration,
                                "visual_description": "Waves hitting hull.",
                                "final_prompt": "Cinematic waves hitting wooden hull",
                                "motion": {"movement": "push_in", "intensity": "subtle"},
                            }
                        ],
                    }
                ],
                "audio_intentions": [],
                "resolved_audio_plan": ResolvedAudioPlan().model_dump(mode="json"),
            }
        }

        for s in video.steps:
            s.status = "done"
            if s.name == "script":
                s.output = {"script": {"narration": narration}}
            elif s.name == "storyboard":
                s.output = copy.deepcopy(base_sb_output)
            elif s.name in ("images", "voiceover", "render", "subtitles"):
                s.output = {s.name: {"ok": True}}
        db.commit()

        # Perform an audio-only inline edit on storyboard
        edited = copy.deepcopy(base_sb_output)
        edited["storyboard"]["audio_intentions"] = [
            AudioIntention(
                intention_id="sfx_hull_creak",
                asset_type="sfx",
                description="Heavy wooden creak",
                identity_tags=["wood", "creak"],
                anchor=AudioTimingAnchor(kind="beat_start", scene_index=1, beat_id="beat_1_1"),
            ).model_dump(mode="json")
        ]
        assert classify_storyboard_changes(base_sb_output, edited) == "audio_only"

        update_step_content(db, video, "storyboard", edited, change_summary="Added hull creak cue")
        status_by_step = {s.name: s.status for s in video.steps}
        assert status_by_step["script"] == "done"
        assert status_by_step["storyboard"] == "done"
        assert status_by_step["images"] == "done"
        assert status_by_step["voiceover"] == "done"
        assert status_by_step["render"] == "stale"
        assert status_by_step["subtitles"] == "stale"

        # Invalid audio anchor edit fails closed
        bad_edit = copy.deepcopy(edited)
        bad_edit["storyboard"]["audio_intentions"] = [
            AudioIntention(
                intention_id="bad_anchor",
                asset_type="sfx",
                description="Bad",
                anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_nonexistent"),
            ).model_dump(mode="json")
        ]
        with pytest.raises(PipelineError, match="invalid audio intention"):
            update_step_content(db, video, "storyboard", bad_edit)

        # Rollback audio-only edit also preserves images and voiceover!
        for s in video.steps:
            if s.name in ("render", "subtitles"):
                s.status = "done"
        db.commit()
        rollback_step(db, video, "storyboard", target_version=1)
        status_after_rb = {s.name: s.status for s in video.steps}
        assert status_after_rb["images"] == "done"
        assert status_after_rb["voiceover"] == "done"
        assert status_after_rb["render"] == "stale"
        assert status_after_rb["subtitles"] == "stale"


def test_real_catalog_eight_canonical_scenario_fixtures():
    """Validates Phase 3C resolver behavior against the real shared local library across key scenarios.

    Tests planning & resolution contracts only (not FFmpeg audio mixing).
    """
    real_catalog = AudioLibraryCatalog(settings.resolved_audio_library_dir)
    resolver = AudioResolver(catalog=real_catalog, auto_discovery_enabled=False)

    # Scenario 1: Historical mystery (music + ocean ambience + wind + footsteps)
    # Under explicit historical_19th_century + no_modern_traffic, amb_pebble_beach_ocean (whose
    # quality_notes note a distant motorboat) MUST be rejected as contextually incompatible, while
    # modern-compatible music, steady wind, and wood footsteps resolve cleanly.
    s1 = resolver.resolve_plan(
        [
            AudioIntention(
                intention_id="hist_music",
                asset_type="music",
                description="Dark mysterious ambient music",
                identity_tags=["dark", "ambient"],
                moods=["mysterious", "suspenseful"],
                energy="low",
                anchor=AudioTimingAnchor(kind="entire_video"),
                playback=AudioPlaybackIntent(behavior="loop_or_extend", duration_mode="match_anchor", allow_looping=True),
                allow_creative_substitution=True,
            ),
            AudioIntention(
                intention_id="hist_ocean",
                asset_type="ambience",
                description="Ocean waves lapping shore",
                identity_tags=["ocean", "waves", "shore"],
                environments=["ocean", "coast"],
                anchor=AudioTimingAnchor(kind="narrative_section", scene_index=1, end_scene_index=3),
                playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
            ),
            AudioIntention(
                intention_id="hist_wind",
                asset_type="ambience",
                description="Steady outdoor wind breeze",
                identity_tags=["wind", "breeze"],
                environments=["coast", "outdoor"],
                anchor=AudioTimingAnchor(kind="narrative_section", scene_index=1, end_scene_index=3),
                playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
            ),
            AudioIntention(
                intention_id="hist_steps",
                asset_type="sfx",
                description="Footstep on wood",
                identity_tags=["footstep", "wood"],
                events=["footstep"],
                anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_2_1"),
                playback=AudioPlaybackIntent(behavior="one_shot"),
            ),
        ],
        global_constraints=["historical_19th_century", "no_modern_traffic"],
    )
    by_id = {it.intention.intention_id: it for it in s1.items}
    assert by_id["hist_music"].status == "resolved"
    assert by_id["hist_ocean"].selected_asset_id != "amb_pebble_beach_ocean"
    rejected = {
        d.asset_id: d.rejection_reason or ""
        for d in by_id["hist_ocean"].candidate_diagnostics
        if d.status == "rejected_context"
    }
    assert "motorboat" in rejected["amb_pebble_beach_ocean"].lower()
    assert by_id["hist_wind"].status == "resolved"
    assert by_id["hist_steps"].status == "resolved"

    # Without historical/no_modern_traffic constraints, amb_pebble_beach_ocean remains globally eligible!
    s1_modern = resolver.resolve_plan([by_id["hist_ocean"].intention], global_constraints=[])
    assert s1_modern.items[0].status == "resolved"
    assert s1_modern.items[0].selected_asset_id == "amb_pebble_beach_ocean"

    # Scenario 2: Scientific explanation with restrained calm music
    s2 = resolver.resolve_plan(
        [
            AudioIntention(
                intention_id="sci_music",
                asset_type="music",
                description="Restrained calm ambient piano or synth underscore",
                identity_tags=["calm", "ambient"],
                moods=["calm", "curious", "reflective"],
                energy="low",
                anchor=AudioTimingAnchor(kind="entire_video"),
                playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
                allow_creative_substitution=True,
            ),
        ]
    )
    assert s2.items[0].status == "resolved"

    # Scenario 3: Everyday curiosity with short physical SFX (page turn + metal click)
    s3 = resolver.resolve_plan(
        [
            AudioIntention(
                intention_id="curiosity_page",
                asset_type="sfx",
                description="Book paper page turn",
                identity_tags=["paper", "page", "book"],
                events=["page_turn"],
                anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_1_1"),
                playback=AudioPlaybackIntent(behavior="one_shot"),
            ),
            AudioIntention(
                intention_id="curiosity_click",
                asset_type="sfx",
                description="Mechanical metal click",
                identity_tags=["mechanical", "metal", "click"],
                events=["mechanical_click"],
                anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_2_1"),
                playback=AudioPlaybackIntent(
                    behavior="repeated_events",
                    repeat_count=3,
                    repeat_motivation="Three discrete mechanism clicks",
                ),
            ),
        ]
    )
    assert all(it.status == "resolved" for it in s3.items)

    # Scenario 8: Unavailable sound cleanly returns unresolved_no_match
    s8 = resolver.resolve_plan(
        [
            AudioIntention(
                intention_id="unavailable_laser",
                asset_type="sfx",
                description="Alien laser plasma teleportation",
                identity_tags=["alien", "laser", "plasma", "teleportation"],
                anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_1_1"),
            )
        ]
    )
    assert s8.items[0].status == "unresolved_no_match"
    assert s8.items[0].selected_asset_id is None


# ===========================================================================
# 5. PHASE 3C.1 INTEGRITY CORRECTION REGRESSION TESTS
# ===========================================================================


def test_playback_structure_classification_independent_of_duration_cutoffs(tmp_path):
    """Long continuous SFX are NOT wrongly marked multi-take; short multi-take SFX ARE caught."""
    lib_dir = tmp_path / "audio_lib_struct"
    cat = AudioLibraryCatalog(library_dir=lib_dir)

    # 30s continuous walking footsteps WITHOUT verified region -> classified as repeated_action,
    # valid for conservative partial_excerpt (not wrongly flagged as multi_take_compilation!)
    long_walk = _register_synthetic_asset(
        cat, lib_dir,
        asset_id="sfx_continuous_walk_30s",
        name="Continuous Footsteps Walking on Stone Corridor",
        asset_type="sfx",
        duration_sec=30.0,
        freq=280.0,
        description="Continuous steady walking footsteps on a stone corridor floor.",
        tags=["footsteps", "walking", "stone", "corridor"],
        events=["walking", "footsteps"],
    )
    assert classify_recording_structure(long_walk) == "repeated_action"

    # Short 4.1s recording with multiple separate strikes -> MUST classify as multi_take_compilation
    short_multi = _register_synthetic_asset(
        cat, lib_dir,
        asset_id="sfx_short_pole_strikes",
        name="Wooden Pole Strikes",
        asset_type="sfx",
        duration_sec=4.1,
        freq=220.0,
        description="Multiple wooden pole strikes.",
        tags=["wood", "pole", "strike", "impact"],
        events=["wood_impact"],
        quality_notes=["50% silence between multiple separate strikes."],
    )
    assert classify_recording_structure(short_multi) == "multi_take_compilation"

    resolver = AudioResolver(catalog=cat, auto_discovery_enabled=False)

    # 30s continuous walking resolves cleanly for 4s partial_excerpt with technical_candidate status
    walk_plan = resolver.resolve_plan([
        AudioIntention(
            intention_id="walk_4s",
            asset_type="sfx",
            description="Walking footsteps on stone corridor",
            identity_tags=["footsteps", "walking", "stone"],
            events=["walking"],
            anchor=AudioTimingAnchor(kind="beat_duration", beat_id="beat_1_1"),
            playback=AudioPlaybackIntent(behavior="partial_excerpt", duration_mode="bounded_seconds", target_duration_seconds=4.0),
        )
    ])
    w_item = walk_plan.items[0]
    assert w_item.status == "resolved"
    assert w_item.selected_asset_id == "sfx_continuous_walk_30s"
    assert w_item.playback_plan.source_region.duration_seconds == 4.0
    assert w_item.playback_plan.source_region.verification_status == "technical_candidate"

    # Short 4.1s multi-take compilation without verified region is rejected conservatively
    pole_plan = resolver.resolve_plan([
        AudioIntention(
            intention_id="single_pole_hit",
            asset_type="sfx",
            description="Single wooden pole impact strike",
            identity_tags=["wood", "pole", "impact"],
            events=["wood_impact"],
            anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_1_1"),
            playback=AudioPlaybackIntent(behavior="one_shot"),
        )
    ])
    assert pole_plan.items[0].status == "unresolved_no_verified_region"


def test_verified_region_identity_matching_honest_status_and_match_anchor_deferral(tmp_path):
    """Verifies region event_identity matching, honest verification_status, and match_anchor non-truncation."""
    lib_dir = tmp_path / "audio_lib_regions"
    cat = AudioLibraryCatalog(library_dir=lib_dir)

    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="sfx_door_sequence",
        name="Wooden Cellar Door Sequence",
        asset_type="sfx",
        duration_sec=14.0,
        freq=240.0,
        description="Opening and slamming a wooden cellar door.",
        tags=["door", "wood", "latch", "slam"],
        events=["door_latch", "door_slam"],
        quality_notes=["Multi-take door sequence containing latch and slam takes."],
        usable_regions=[
            AudioTimeRegion(
                start_sec=1.0,
                end_sec=2.5,
                event_identity="door_latch",
                description="Metal latch click opening",
                verification_status="verified",
            ),
            AudioTimeRegion(
                start_sec=8.0,
                end_sec=9.8,
                event_identity="door_slam",
                description="Heavy wooden door slam shut",
                verification_status="verified",
            ),
        ],
    )
    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="amb_long_rain",
        name="Continuous Rain Ambience",
        asset_type="ambience",
        duration_sec=45.0,
        freq=190.0,
        description="Steady continuous rain ambience.",
        tags=["rain", "weather", "storm"],
        environments=["outdoor", "rain"],
    )

    resolver = AudioResolver(catalog=cat, auto_discovery_enabled=False)

    # Requesting door_slam picks region[1] (8.0..9.8s), NOT region[0] (door_latch)!
    slam_res = resolver.resolve_plan([
        AudioIntention(
            intention_id="sfx_slam",
            asset_type="sfx",
            description="Heavy wooden door slam",
            identity_tags=["door", "wood", "slam"],
            events=["door_slam"],
            anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_1_1"),
            playback=AudioPlaybackIntent(behavior="one_shot"),
        )
    ])
    assert slam_res.items[0].status == "resolved"
    sr_slam = slam_res.items[0].playback_plan.source_region
    assert sr_slam.start_sec == 8.0 and sr_slam.end_sec == 9.8
    assert sr_slam.verification_status == "verified"

    # Requesting an event identity not present in any verified region fails conservatively
    squeak_res = resolver.resolve_plan([
        AudioIntention(
            intention_id="sfx_door_creak",
            asset_type="sfx",
            description="Door hinge screech",
            identity_tags=["door", "wood", "screech"],
            events=["hinge_screech"],
            anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_1_1"),
            playback=AudioPlaybackIntent(behavior="one_shot"),
        )
    ])
    assert squeak_res.items[0].status == "unresolved_no_verified_region"

    # match_anchor MUST NOT prematurely commit to an estimated source excerpt length,
    # and unannotated full_asset MUST NOT claim verification_status='verified'
    rain_res = resolver.resolve_plan([
        AudioIntention(
            intention_id="amb_rain_s1",
            asset_type="ambience",
            description="Continuous rain ambience",
            identity_tags=["rain", "weather"],
            environments=["rain"],
            anchor=AudioTimingAnchor(kind="scene_duration", scene_index=1),
            playback=AudioPlaybackIntent(
                behavior="continuous",
                duration_mode="match_anchor",
                target_duration_seconds=5.0,  # even if an estimate is passed, match_anchor defers to Phase 3D
            ),
            prominence="subtle",
        )
    ])
    pb_rain = rain_res.items[0].playback_plan
    assert pb_rain.duration_mode == "match_anchor"
    assert pb_rain.intended_duration_seconds is None
    assert pb_rain.source_region.start_sec == 0.0
    assert pb_rain.source_region.end_sec == pytest.approx(45.0, abs=0.05)
    assert pb_rain.source_region.verification_status == "technical_candidate"
    # Fixed gain_db is completely removed in favor of prominence
    assert pb_rain.prominence == "subtle"
    assert not hasattr(pb_rain, "recommended_gain_db")


def test_timing_anchor_contradictions_repeat_validation_and_relative_path_guard():
    """Rejects contradictory anchors, mismatched repeat counts, duplicate repeat anchors, and absolute paths."""
    # Contradictory timing anchors
    with pytest.raises(ValidationError):
        AudioTimingAnchor(kind="entire_video", scene_index=1)
    with pytest.raises(ValidationError):
        AudioTimingAnchor(kind="entire_video", offset_seconds=-1.0)
    with pytest.raises(ValidationError):
        AudioTimingAnchor(kind="scene_duration", scene_index=1, beat_id="beat_1_1")
    with pytest.raises(ValidationError):
        AudioTimingAnchor(kind="narrative_section", scene_index=1)  # missing end_scene_index
    with pytest.raises(ValidationError):
        AudioTimingAnchor(kind="beat_start", beat_id="beat_1_1", narration_phrase="waves")

    # Contradictory repeat_count vs repeat_anchors
    a1 = AudioTimingAnchor(kind="beat_start", beat_id="beat_1_1")
    a2 = AudioTimingAnchor(kind="beat_start", beat_id="beat_1_2")
    with pytest.raises(ValidationError, match="contradicts"):
        AudioPlaybackIntent(behavior="repeated_events", repeat_count=3, repeat_anchors=[a1, a2])

    # Duplicate indistinguishable repeat anchors
    with pytest.raises(ValidationError, match="duplicates"):
        AudioPlaybackIntent(behavior="repeated_events", repeat_count=2, repeat_anchors=[a1, a1])

    # repeat_count disallowed on one_shot
    with pytest.raises(ValidationError):
        AudioPlaybackIntent(behavior="one_shot", repeat_count=2)

    # Auto-fills repeat_count cleanly from valid distinct repeat_anchors
    pb_ok = AudioPlaybackIntent(behavior="repeated_events", repeat_anchors=[a1, a2])
    assert pb_ok.repeat_count == 2

    # Absolute path and traversal rejected on ResolvedAudioItem
    from app.audio.planning import ResolvedAudioItem
    intent = AudioIntention(
        intention_id="test_rel",
        asset_type="sfx",
        description="Click",
        anchor=a1,
    )
    with pytest.raises(ValidationError, match="relative library path"):
        ResolvedAudioItem(intention=intent, status="resolved", selected_asset_path="/Users/alice/click.wav")
    with pytest.raises(ValidationError, match="parent traversal"):
        ResolvedAudioItem(intention=intent, status="resolved", selected_asset_path="../outside/click.wav")


def test_same_size_tampered_file_rejected_on_initial_selection_with_intact_fallback(tmp_path):
    """A same-size modified file must fail SHA-256 check on initial selection and fall back to next intact asset."""
    lib_dir = tmp_path / "audio_lib_tamper"
    cat = AudioLibraryCatalog(library_dir=lib_dir)

    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="sfx_click_a",
        name="Mechanical Metal Click Primary",
        asset_type="sfx",
        duration_sec=0.4,
        freq=880.0,
        description="Crisp mechanical metal click.",
        tags=["mechanical", "metal", "click"],
        events=["mechanical_click"],
    )
    _register_synthetic_asset(
        cat, lib_dir,
        asset_id="sfx_click_b",
        name="Mechanical Metal Click Secondary",
        asset_type="sfx",
        duration_sec=0.4,
        freq=660.0,
        description="Crisp mechanical metal click.",
        tags=["mechanical", "metal", "click"],
        events=["mechanical_click"],
    )

    # Tamper with sfx_click_a using EXACT SAME BYTE LENGTH so st_size check still passes!
    file_a = lib_dir / "sfx/sfx_click_a.wav"
    orig_bytes = file_a.read_bytes()
    tampered_bytes = orig_bytes[:-16] + bytes([b ^ 0xFF for b in orig_bytes[-16:]])
    assert len(tampered_bytes) == len(orig_bytes)
    file_a.write_bytes(tampered_bytes)

    resolver = AudioResolver(catalog=cat, auto_discovery_enabled=False)
    intent = AudioIntention(
        intention_id="sfx_click",
        asset_type="sfx",
        description="Crisp mechanical metal click",
        identity_tags=["mechanical", "metal", "click"],
        events=["mechanical_click"],
        anchor=AudioTimingAnchor(kind="beat_start", beat_id="beat_1_1"),
    )
    plan = resolver.resolve_plan([intent])
    assert plan.items[0].status == "resolved"
    assert plan.items[0].selected_asset_id == "sfx_click_b"
    assert any("sfx_click_a" in w and "integrity check" in w for w in plan.warnings)

    # Tamper with sfx_click_b with same byte size too -> MUST fail closed as unresolved_asset_unavailable
    file_b = lib_dir / "sfx/sfx_click_b.wav"
    b_bytes = file_b.read_bytes()
    file_b.write_bytes(b_bytes[:-16] + bytes([b ^ 0xFF for b in b_bytes[-16:]]))
    plan2 = resolver.resolve_plan([intent])
    assert plan2.items[0].status == "unresolved_asset_unavailable"
    assert plan2.items[0].selected_asset_id is None


def test_storyboard_edit_rebuilds_plan_blocks_spoofing_and_supports_combined_motion_audio_invalidation(tmp_path, monkeypatch):
    """Verifies server-side plan rebuild on add/edit/remove, anti-spoofing, no-op stability, and motion+audio selective invalidation."""
    cat, lib_dir = _build_fixture_catalog(tmp_path)
    monkeypatch.setattr(settings, "audio_library_dir", str(lib_dir))
    monkeypatch.setattr(settings, "audio_auto_discovery_enabled", False)

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)

    with Session(engine) as db:
        user = User(email="audio3c1@test.local", password_hash="x")
        db.add(user)
        db.flush()
        channel = Channel(name="Test", niche="history", user_id=user.id)
        db.add(channel)
        db.flush()
        video = Video(channel_id=channel.id, topic="History", status="completed", output_path="final.mp4")
        db.add(video)
        db.flush()
        init_steps(db, video, steps=LEGACY_EIGHT_STEPS)

        narration = "Waves struck the wooden hull."
        step_intent = AudioIntention(
            intention_id="sfx_step",
            asset_type="sfx",
            description="Single footstep on wood",
            identity_tags=["footstep", "wood"],
            events=["footstep"],
            anchor=AudioTimingAnchor(kind="beat_start", scene_index=1, beat_id="beat_1_1"),
        )
        initial_plan = AudioResolver(catalog=cat, auto_discovery_enabled=False).resolve_plan([step_intent])
        base_sb_output = {
            "storyboard": {
                "scenes": [
                    {
                        "index": 1,
                        "narration": narration,
                        "visual_beats": [
                            {
                                "id": "beat_1_1",
                                "scene_id": "1",
                                "order": 1,
                                "narration_text": narration,
                                "visual_description": "Waves hitting hull.",
                                "final_prompt": "Cinematic waves hitting wooden hull",
                                "motion": {"movement": "push_in", "intensity": "subtle"},
                            }
                        ],
                    }
                ],
                "audio_intentions": [step_intent.model_dump(mode="json")],
                "resolved_audio_plan": initial_plan.model_dump(mode="json"),
            }
        }

        for s in video.steps:
            s.status = "done"
            if s.name == "script":
                s.output = {"script": {"narration": narration}}
            elif s.name == "storyboard":
                s.output = copy.deepcopy(base_sb_output)
            elif s.name in ("images", "voiceover", "render", "subtitles"):
                s.output = {s.name: {"ok": True}}
        db.commit()

        # 1. Client-spoofed resolved_audio_plan with unchanged intention MUST be ignored & classify as no_op
        spoofed = copy.deepcopy(base_sb_output)
        spoofed["storyboard"]["resolved_audio_plan"] = {
            "schema_version": 1,
            "items": [
                {
                    "intention": step_intent.model_dump(mode="json"),
                    "status": "resolved",
                    "selected_asset_id": "music_unverified_epic",
                    "selected_asset_path": "/etc/passwd",
                }
            ],
        }
        sb_step = update_step_content(db, video, "storyboard", spoofed, change_summary="Spoof attempt")
        rebuilt_1 = ResolvedAudioPlan.model_validate(sb_step.output["storyboard"]["resolved_audio_plan"])
        assert rebuilt_1.items[0].selected_asset_id == "sfx_footstep_wood_single"
        assert rebuilt_1.items[0].reused_previous_selection is True
        # No-op because real server-side selection did not change -> render & subtitles stay done!
        assert {s.name: s.status for s in video.steps}["render"] == "done"
        assert {s.name: s.status for s in video.steps}["subtitles"] == "done"

        # 2. Add a new audio intention -> server resolves new item while preserving unchanged item!
        click_intent = AudioIntention(
            intention_id="sfx_click",
            asset_type="sfx",
            description="Crisp mechanical metal click",
            identity_tags=["mechanical", "metal", "click"],
            events=["mechanical_click"],
            anchor=AudioTimingAnchor(kind="beat_start", scene_index=1, beat_id="beat_1_1"),
        )
        added = copy.deepcopy(sb_step.output)
        added["storyboard"]["audio_intentions"].append(click_intent.model_dump(mode="json"))
        sb_step = update_step_content(db, video, "storyboard", added, change_summary="Added click")
        rebuilt_2 = ResolvedAudioPlan.model_validate(sb_step.output["storyboard"]["resolved_audio_plan"])
        by_iid = {it.intention.intention_id: it for it in rebuilt_2.items}
        assert by_iid["sfx_step"].reused_previous_selection is True
        assert by_iid["sfx_click"].selected_asset_id == "sfx_mechanical_click"
        st2 = {s.name: s.status for s in video.steps}
        assert st2["images"] == "done" and st2["voiceover"] == "done"
        assert st2["render"] == "stale" and st2["subtitles"] == "stale"

        # 3. Combined motion + audio edit -> classifies as motion_and_audio_only, preserves images & voiceover!
        for s in video.steps:
            if s.name in ("render", "subtitles"):
                s.status = "done"
        db.commit()

        combined_edit = copy.deepcopy(sb_step.output)
        combined_edit["storyboard"]["scenes"][0]["visual_beats"][0]["motion"] = {
            "movement": "drift",
            "intensity": "moderate",
        }
        # Remove sfx_step, keep only sfx_click
        combined_edit["storyboard"]["audio_intentions"] = [click_intent.model_dump(mode="json")]
        assert classify_storyboard_changes(sb_step.output, combined_edit) == "motion_and_audio_only"

        sb_step = update_step_content(db, video, "storyboard", combined_edit, change_summary="Motion + remove step")
        rebuilt_3 = ResolvedAudioPlan.model_validate(sb_step.output["storyboard"]["resolved_audio_plan"])
        assert [it.intention.intention_id for it in rebuilt_3.items] == ["sfx_click"]
        st3 = {s.name: s.status for s in video.steps}
        assert st3["images"] == "done" and st3["voiceover"] == "done"
        assert st3["render"] == "stale" and st3["subtitles"] == "stale"

